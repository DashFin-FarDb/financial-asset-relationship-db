"""PostgreSQL 15/16 integration test suite for snapshot attestation recovery.

Validates the complete fail-closed attestation gate and authorized rebuild recovery
lifecycle against real PostgreSQL instances using the approved disposable cluster
harness and Supabase graph ledger.

Scenarios verified:
1. Immutability trigger enforcement & transaction rollback
2. Tampered asset row detection, rejection & recovery
3. Tampered relationship row detection, rejection & recovery
4. Tampered regulatory event detection, rejection & recovery
5. Corrupted publication digest rejection & recovery
6. Mismatched execution_id rejection & recovery
7. Missing publication provenance (legacy state) rejection & recovery
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from secrets import token_urlsafe
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg2 import sql
from sqlalchemy import create_engine, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from api import app_factory, auth, graph_lifecycle, graph_lifecycle_providers
from api.graph_lifecycle_providers import (
    _load_persisted_graph_from_configured_store,
    get_verified_binding_for_loaded_graph,
    load_persisted_graph_if_available,
    stage_graph_snapshot,
)
from api.models import UserInDB
from api.routers import graph_admin
from scripts.postgresql_ledger import (
    LOGICAL_TARGET_ORDER,
    LedgerManifest,
    PlannedTarget,
    apply_profile_to_database,
    assert_profile_write_allowed,
    load_and_validate_manifest,
)
from src.data.database import RUNTIME_CAPABILITY_ROLES, verify_database_schema, verify_runtime_database_authority
from src.data.db_models import (
    AssetORM,
    AssetRelationshipORM,
    RebuildJobORM,
    RegulatoryEventORM,
)
from src.data.distributed_lock import DistributedLock
from src.data.publication_asset_membership import inventory
from src.data.relationship_assertion_db_models import RelationshipProjectionPublicationORM
from src.data.relationship_assertion_repository import (
    FinalizeProjectionPublicationRequest,
    RegisterEvidenceRequest,
    RelationshipAssertionRepository,
)
from src.data.relationship_projection_persistence import PersistProjectionRequest
from src.data.repository import AssetGraphRepository
from src.data.resource_authority import ResourceAuthorityScope
from src.data.sample_data import create_sample_database
from src.data.scoped_assertion_repository import ScopedAssertionRepository
from src.governance.relationship_assertion import EvidenceRecord
from src.governance.relationship_assertion_contract import load_contract_bundle
from src.logic.asset_graph import AssetRelationshipGraph
from src.logic.relationship_projection import GovernedScope, ProjectRequest, project
from src.logic.snapshot_attestation import (
    compute_graph_snapshot_hash,
    compute_repository_snapshot_hash,
)
from src.models.financial_models import (
    AssetClass,
    Equity,
    RegulatoryActivity,
    RegulatoryEvent,
)
from tests.integration.postgresql_disposable_cluster import (
    CONTAINER_RECORD_ENV,
    INVOCATION_ID_ENV,
    SYSTEM_IDENTIFIER_ENV,
    ContainerCliRunner,
    _capture_record,
    _create_harness_container,
    _docker_command,
    _finalize_harness,
    _fresh_storage_volume,
    _inspect_container,
    _read_harness_record,
    _wait_for_owned_postgres,
    attested_connection,
    connect_owned_attested,
    create_attested_engine,
    execute_capability_bootstrap,
    record_created_role,
    verify_applied_profile,
)
from tests.integration.test_financial_relationship_vertical_slice import _accept_issuer_assertion, _authority
from tests.integration.test_postgresql_ledger_profiles import (
    _create_runtime_login,
    _drop_runtime_login,
    _migration_history,
    _runtime_url,
)

pytestmark = pytest.mark.integration
# pylint: disable=redefined-outer-name

_ENABLE_ENV = "FARDB_EPHEMERAL_POSTGRES_LEDGER_TESTS"
_URL_ENV = "FARDB_EPHEMERAL_POSTGRES_URL"
UTC = timezone.utc


def _ephemeral_postgres_url() -> str:
    """Return the verified disposable PostgreSQL service URL or skip offline runs."""
    if os.environ.get(_ENABLE_ENV) != "1":
        pytest.skip(f"Set {_ENABLE_ENV}=1 to run disposable PostgreSQL ledger proofs")
    value = os.environ.get(_URL_ENV)
    if not value:
        pytest.fail(f"{_URL_ENV} is required when {_ENABLE_ENV}=1")
    assert value is not None
    target = PlannedTarget(
        logical_targets=("graph",),
        profile="graph",
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=value,
    )
    assert_profile_write_allowed(target)
    parsed = urlsplit(value)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["sslmode"] = "disable"
    normalized = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))
    assert_profile_write_allowed(replace(target, database_url=normalized))
    with attested_connection(normalized):
        pass
    return normalized


def _database_url(base_url: str, database_name: str) -> str:
    """Select a disposable database name preserving the base authority."""
    parsed = urlsplit(base_url)
    return urlunsplit((parsed.scheme, parsed.netloc, f"/{database_name}", parsed.query, parsed.fragment))


def _bootstrap_roles_and_create_database(base_url: str, database_name: str) -> None:
    """Create capability roles and one empty disposable database."""
    connection = connect_owned_attested(base_url)
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
                (["fardb_runtime_auth", "fardb_runtime_graph", "fardb_runtime_coordination"],),
            )
            preexisting_capabilities = {row[0] for row in cursor.fetchall()}
            execute_capability_bootstrap(cursor)
            cursor.execute(
                "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
                (["fardb_runtime_auth", "fardb_runtime_graph", "fardb_runtime_coordination"],),
            )
            for (name,) in cursor.fetchall():
                if name not in preexisting_capabilities:
                    record_created_role(connection, name, canonical_test_role=True)
            cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))
    finally:
        connection.close()


def _drop_database(base_url: str, database_name: str) -> None:
    """Terminate connections and drop one generated disposable database."""
    connection = connect_owned_attested(base_url)
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (database_name,),
            )
            cursor.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database_name)))
    finally:
        connection.close()


def apply_verified_profile(target: PlannedTarget, manifest: LedgerManifest) -> None:
    """Apply the frozen ledger and capture exact catalog and history before teardown."""
    with ContainerCliRunner(target.database_url) as runner:
        apply_profile_to_database(target, manifest, runner=runner)
    verify_applied_profile(target.database_url, manifest, target.profile)


@contextmanager
def postgres_test_database(
    profile: str = "graph", *, prefix_before: str | None = None
) -> Iterator[tuple[PlannedTarget, LedgerManifest, Engine]]:
    """Create an attested database with the full ledger or an exact historical prefix."""
    base_url = _ephemeral_postgres_url()
    database_name = f"c7_{uuid4().hex[:12]}"
    target_url = _database_url(base_url, database_name)
    manifest = load_and_validate_manifest()
    target = PlannedTarget(
        logical_targets=LOGICAL_TARGET_ORDER if profile == "combined" else (profile,),
        profile=profile,
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=target_url,
    )

    _bootstrap_roles_and_create_database(base_url, database_name)
    try:
        if prefix_before is None:
            apply_verified_profile(target, manifest)
        else:
            prefix = replace(manifest, migrations=tuple(m for m in manifest.migrations if m.timestamp < prefix_before))
            with ContainerCliRunner(target_url) as runner:
                apply_profile_to_database(target, prefix, runner=runner)
            assert _migration_history(target_url) == tuple(
                (entry.timestamp, entry.filename[15:-4]) for entry in prefix.migrations_for_profile(profile)
            )
        engine = create_attested_engine(target_url, future=True)
        try:
            yield target, manifest, engine
        finally:
            engine.dispose()
    finally:
        _drop_database(base_url, database_name)


@contextmanager
def postgres_runtime(target: PlannedTarget) -> Iterator[tuple[str, Engine]]:
    """Use a dedicated restricted login against the already attested database."""
    capabilities = ("graph", "coordination") if target.profile == "combined" else ("graph",)
    login = "fardb_login_graph"
    password = token_urlsafe(32)
    try:
        _create_runtime_login(
            target.database_url, login, tuple(RUNTIME_CAPABILITY_ROLES[c] for c in capabilities), password
        )
        url = _runtime_url(target.database_url, login, password)
        engine = create_engine(url, future=True, isolation_level="REPEATABLE READ")
        try:
            verify_database_schema(engine, required_capabilities=capabilities)
            verify_runtime_database_authority(engine, required_capabilities=capabilities)
            yield url, engine
        finally:
            engine.dispose()
    finally:
        _drop_runtime_login(target.database_url, login)


@pytest.fixture
def disposable_graph_database() -> Iterator[tuple[str, Engine, sessionmaker[Session]]]:
    """Use restricted runtime for publication and operator access for fixture tampering."""
    with postgres_test_database() as (target, _manifest, operator_engine), postgres_runtime(target) as (url, engine):
        yield url, operator_engine, sessionmaker(bind=engine, autoflush=False)


def _create_deterministic_graph(label: str = "V1") -> AssetRelationshipGraph:
    """Construct a deterministic test graph with distinct assets, relationships and events."""
    graph = AssetRelationshipGraph()
    eq1 = Equity(
        id=f"ASSET_{label}_1",
        symbol=f"A{label}1",
        name=f"Asset {label} 1",
        asset_class=AssetClass.EQUITY,
        sector="Technology",
        price=150.0,
        market_cap=1_000_000_000.0,
        currency="USD",
    )
    eq2 = Equity(
        id=f"ASSET_{label}_2",
        symbol=f"A{label}2",
        name=f"Asset {label} 2",
        asset_class=AssetClass.EQUITY,
        sector="Technology",
        price=250.0,
        market_cap=2_000_000_000.0,
        currency="USD",
    )
    graph.add_asset(eq1)
    graph.add_asset(eq2)
    graph.add_relationship(f"ASSET_{label}_1", f"ASSET_{label}_2", "correlates_with", 0.75)
    graph.add_regulatory_event(
        RegulatoryEvent(
            id=f"REG_{label}_1",
            asset_id=f"ASSET_{label}_1",
            event_type=RegulatoryActivity.SEC_FILING,
            date="2026-01-01",
            description=f"Regulatory filing {label}",
            impact_score=0.1,
            related_assets=[f"ASSET_{label}_2"],
        )
    )
    return graph


def _publish_attested_graph(
    session_factory: sessionmaker[Session],
    graph: AssetRelationshipGraph,
    *,
    job_id: str = "job-001",
    execution_id: str = "exec-001",
) -> str:
    """Persist and publish an attested graph snapshot through production assertion boundaries."""
    now = datetime.now(UTC)
    with session_factory() as session:
        job = RebuildJobORM(
            job_id=job_id,
            requested_by="rebuild-operator",
            status="running",
            source="test",
            created_at=now,
            updated_at=now,
            started_at=now,
            execution_id=execution_id,
        )
        session.add(job)
        session.commit()

    with session_factory() as session:
        stage_graph_snapshot(session, graph)
        session.flush()
        digest = compute_repository_snapshot_hash(AssetGraphRepository(session), attestation_version="v2")
        revision = project(
            ProjectRequest(
                assertions=(),
                events=(),
                evidence=(),
                evidence_links=(),
                predicate_registry=load_contract_bundle()[1],
                purpose="financial_graph_current_view",
                effective_at=now,
                known_at=now,
            )
        )
        assertion_repo = RelationshipAssertionRepository(session)
        assertion_repo.finalize_projection_publication(
            FinalizeProjectionPublicationRequest(
                projection=PersistProjectionRequest(
                    revision=revision,
                    revision_id=f"rev-{uuid4().hex[:8]}",
                    created_at=now,
                ),
                rebuild_job_id=job_id,
                execution_id=execution_id,
                node_count=len(graph.assets),
                edge_count=sum(len(edges) for edges in graph.relationships.values()),
                duration_ms=50,
                published_at=now,
                snapshot_sha256=digest,
                snapshot_attestation_version="v2",
                asset_ids=inventory(graph),
            ),
            pre_success_check=lambda: None,
            pre_commit_check=lambda: None,
        )
        session.commit()

    return digest


def _assert_persisted_graph_matches_digest(target_url: str, expected_digest: str) -> AssetRelationshipGraph:
    """Assert that the persisted graph can be loaded and its hash matches the expected digest."""
    loaded = _load_persisted_graph_from_configured_store(target_url)
    assert loaded is not None
    assert compute_graph_snapshot_hash(loaded, attestation_version="v2") == expected_digest
    return loaded


def _publish_and_verify_baseline(
    session_factory: sessionmaker[Session],
    target_url: str,
    label: str,
    job_id: str,
    execution_id: str,
) -> tuple[AssetRelationshipGraph, str]:
    """Publish a baseline graph and verify that initial persistence loads and attestation match."""
    graph = _create_deterministic_graph(label)
    digest = _publish_attested_graph(session_factory, graph, job_id=job_id, execution_id=execution_id)
    loaded = _assert_persisted_graph_matches_digest(target_url, digest)
    binding = get_verified_binding_for_loaded_graph(loaded)
    assert binding is not None
    assert (binding.rebuild_job_id, binding.execution_id) == (job_id, execution_id)
    with session_factory() as session:
        row = session.get(RelationshipProjectionPublicationORM, binding.publication_id)
        assert row is not None
        assert row.revision_id == binding.revision_id
    return graph, digest


def _assert_fail_closed_startup(target_url: str) -> None:
    """Assert that store startup fails closed when attestation or provenance is compromised."""
    assert _load_persisted_graph_from_configured_store(target_url) is None
    assert load_persisted_graph_if_available(target_url) is None


def _rebuild_and_verify_recovered_graph(
    session_factory: sessionmaker[Session],
    target_url: str,
    *,
    label: str,
    job_id: str,
    execution_id: str,
    expected_new_asset_id: str,
    excluded_prior_asset_id: str | None = None,
) -> tuple[AssetRelationshipGraph, str]:
    """Execute an authorized rebuild and verify that the recovered graph loads cleanly."""
    _assert_fail_closed_startup(target_url)

    graph_v2, v2_digest = _publish_and_verify_baseline(session_factory, target_url, label, job_id, execution_id)

    loaded_v2 = _assert_persisted_graph_matches_digest(target_url, v2_digest)
    assert expected_new_asset_id in loaded_v2.assets
    if excluded_prior_asset_id is not None:
        assert excluded_prior_asset_id not in loaded_v2.assets

    return graph_v2, v2_digest


def test_postgres_publication_immutability_and_rollback(
    disposable_graph_database: tuple[str, Engine, sessionmaker[Session]],
) -> None:
    """PostgreSQL triggers must enforce GRAC v1 immutability and roll back mutations cleanly."""
    target_url, operator_engine, session_factory = disposable_graph_database
    _graph_v1, v1_digest = _publish_and_verify_baseline(
        session_factory, target_url, "V1", job_id="job-imm-001", execution_id="exec-imm-001"
    )

    # 1. Attempt unauthorized direct UPDATE on publications table
    update_stmt = update(RelationshipProjectionPublicationORM).values(
        snapshot_sha256="deadbeef" * 8,
    )
    with Session(operator_engine) as session:
        with pytest.raises(IntegrityError) as exc_info:
            session.execute(update_stmt)
        assert "GRAC v1 immutability: UPDATE forbidden on relationship_projection_publications" in str(exc_info.value)
        session.rollback()

    # 2. Verify failed UPDATE rolled back and original publication remains verified
    _assert_persisted_graph_matches_digest(target_url, v1_digest)

    # 3. Attempt unauthorized direct DELETE on publications table
    delete_stmt = text("DELETE FROM public.relationship_projection_publications")
    with Session(operator_engine) as session:
        with pytest.raises(IntegrityError) as exc_info:
            session.execute(delete_stmt)
        assert "GRAC v1 immutability: DELETE forbidden on relationship_projection_publications" in str(exc_info.value)
        session.rollback()

    # 4. Verify failed DELETE rolled back and original publication remains verified
    _assert_persisted_graph_matches_digest(target_url, v1_digest)


def test_postgres_recovery_tampered_asset(
    disposable_graph_database: tuple[str, Engine, sessionmaker[Session]],
) -> None:
    """Mutating asset attributes in PostgreSQL breaks attestation and recovers via rebuild."""
    target_url, operator_engine, session_factory = disposable_graph_database
    _publish_and_verify_baseline(session_factory, target_url, "V1", job_id="job-ast-001", execution_id="exec-ast-001")

    # Out-of-band mutation: alter asset price in database
    with Session(operator_engine) as session:
        session.execute(update(AssetORM).where(AssetORM.id == "ASSET_V1_1").values(price=999999.0))
        session.commit()

    _rebuild_and_verify_recovered_graph(
        session_factory,
        target_url,
        label="V2_AST_RECOVERED",
        job_id="job-ast-002",
        execution_id="exec-ast-002",
        expected_new_asset_id="ASSET_V2_AST_RECOVERED_1",
        excluded_prior_asset_id="ASSET_V1_1",
    )


def test_postgres_recovery_tampered_relationship(
    disposable_graph_database: tuple[str, Engine, sessionmaker[Session]],
) -> None:
    """Mutating edge strength in PostgreSQL breaks attestation and recovers via rebuild."""
    target_url, operator_engine, session_factory = disposable_graph_database
    _publish_and_verify_baseline(session_factory, target_url, "V1", job_id="job-rel-001", execution_id="exec-rel-001")

    # Out-of-band mutation: alter relationship strength
    with Session(operator_engine) as session:
        session.execute(
            update(AssetRelationshipORM)
            .where(AssetRelationshipORM.source_asset_id == "ASSET_V1_1")
            .values(strength=0.9999)
        )
        session.commit()

    _rebuild_and_verify_recovered_graph(
        session_factory,
        target_url,
        label="V2_REL_RECOVERED",
        job_id="job-rel-002",
        execution_id="exec-rel-002",
        expected_new_asset_id="ASSET_V2_REL_RECOVERED_1",
    )


def test_postgres_recovery_tampered_regulatory_event(
    disposable_graph_database: tuple[str, Engine, sessionmaker[Session]],
) -> None:
    """Mutating event description in PostgreSQL breaks attestation and recovers via rebuild."""
    target_url, operator_engine, session_factory = disposable_graph_database
    _publish_and_verify_baseline(session_factory, target_url, "V1", job_id="job-reg-001", execution_id="exec-reg-001")

    # Out-of-band mutation: alter event description
    with Session(operator_engine) as session:
        session.execute(
            update(RegulatoryEventORM)
            .where(RegulatoryEventORM.id == "REG_V1_1")
            .values(description="Illicitly altered regulatory filing")
        )
        session.commit()

    _rebuild_and_verify_recovered_graph(
        session_factory,
        target_url,
        label="V2_REG_RECOVERED",
        job_id="job-reg-002",
        execution_id="exec-reg-002",
        expected_new_asset_id="ASSET_V2_REG_RECOVERED_1",
    )


def test_postgres_recovery_corrupted_publication_digest(
    disposable_graph_database: tuple[str, Engine, sessionmaker[Session]],
) -> None:
    """A publication with mismatched snapshot_sha256 fails closed and recovers via rebuild."""
    target_url, operator_engine, session_factory = disposable_graph_database
    _publish_and_verify_baseline(session_factory, target_url, "V1", "job-dig-001", "exec-dig-001")

    # Inject a stored digest fault with the operator and restore the guard in the same transaction.
    corrupt_digest = "bad" * 21 + "a"
    with operator_engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE public.relationship_projection_publications "
                "DISABLE TRIGGER grac_imm_relationship_projection_publications_u"
            )
        )
        connection.execute(update(RelationshipProjectionPublicationORM).values(snapshot_sha256=corrupt_digest))
        connection.execute(update(RebuildJobORM).values(snapshot_sha256=corrupt_digest))
        connection.execute(
            text(
                "ALTER TABLE public.relationship_projection_publications "
                "ENABLE TRIGGER grac_imm_relationship_projection_publications_u"
            )
        )

    _rebuild_and_verify_recovered_graph(
        session_factory,
        target_url,
        label="V2_DIG_RECOVERED",
        job_id="job-dig-002",
        execution_id="exec-dig-002",
        expected_new_asset_id="ASSET_V2_DIG_RECOVERED_1",
    )


def _docker_inventory(cli):
    return (
        set(_docker_command([cli, "ps", "-aq", "--no-trunc"]).stdout.decode().split()),
        set(_docker_command([cli, "volume", "ls", "-q"]).stdout.decode().split()),
    )


def _capture_backup(source_record, evidence):
    cli, cid = source_record["docker_cli"], source_record["id"]
    run = [cli, "exec", "--user", "postgres", cid]
    path = _docker_command([*run, "mktemp", "-d", "/tmp/c7-base.XXXXXXXX"]).stdout.decode().strip()
    assert re.fullmatch(r"/tmp/c7-base\.[a-zA-Z0-9]+", path)
    try:
        version = _docker_command([*run, "pg_basebackup", "--version"]).stdout.decode().strip()
        assert version.removeprefix("pg_basebackup ") == source_record["version"].removeprefix("postgres ")
        _docker_command(
            [
                *run,
                "pg_basebackup",
                "--username=postgres",
                "--no-password",
                "--format=plain",
                "--wal-method=fetch",
                "--checkpoint=fast",
                "--manifest-checksums=SHA256",
                "--pgdata=" + path,
            ],
            timeout=120,
        )
        manifest = _docker_command([*run, "cat", f"{path}/backup_manifest"]).stdout
        data = json.loads(manifest)
        assert data.get("WAL-Ranges") and data.get("Manifest-Checksum")
        (evidence / "backup_manifest").write_bytes(manifest)
        archive = evidence / "physical-base.tar"
        archive.write_bytes(_docker_command([*run, "tar", "-C", path, "-cf", "-", "."], timeout=120).stdout)
        with tarfile.open(archive) as tar:
            embedded = tar.extractfile("./backup_manifest")
            assert embedded is not None and embedded.read() == manifest
            assert any(re.fullmatch(r"\./pg_wal/[A-F0-9]{24}", name) for name in tar.getnames())
        return archive, hashlib.sha256(manifest).hexdigest()
    finally:
        _docker_command([*run, "rm", "-rf", "--", path])


def _restore_volume(cli, target, image, archive, pgdata, prior):
    # Docker attaches only the stopped scratch container's volume. The verifier has no network.
    helper_invocation = uuid4().hex
    helper = (
        _docker_command(
            [
                cli,
                "create",
                "--interactive",
                "--network",
                "none",
                "--volumes-from",
                target,
                "--label",
                "fardb.test.invocation=" + helper_invocation,
                "--entrypoint",
                "sh",
                image,
                "-ec",
                'test "$PGDATA" = "$1"; test -z "$(ls -A "$PGDATA")"; stage=$(mktemp -d); tar -xf - -C "$stage"; '
                'test ! -e "$stage/standby.signal"; test ! -e "$stage/recovery.signal"; '
                'pg_verifybackup "$stage"; cp -a "$stage/." "$PGDATA/"; '
                'chown -R postgres:postgres "$PGDATA"; chmod 700 "$PGDATA"',
                "c7-physical-restore",
                pgdata,
            ]
        )
        .stdout.decode()
        .strip()
    )
    assert helper not in prior[0] and helper != target
    details = _inspect_container(cli, helper)
    owned = _inspect_container(cli, target)["Mounts"][0]
    try:
        assert details["Config"]["Labels"]["fardb.test.invocation"] == helper_invocation
        assert details["HostConfig"]["NetworkMode"] == "none"
        assert details["Image"] == image
        assert len(details["Mounts"]) == 1 and details["Mounts"][0]["Name"] == owned["Name"]
        with archive.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            stream.seek(0)
            verified = _docker_command([cli, "start", "-ai", helper], stdin=stream, timeout=120).stdout.decode()
            assert "backup successfully verified" in verified.lower()
    finally:
        assert _inspect_container(cli, helper)["Config"]["Labels"]["fardb.test.invocation"] == helper_invocation
        _docker_command([cli, "rm", "--force", helper])
    after = _docker_inventory(cli)
    assert helper not in after[0] and after[1] == prior[1] and prior[0] <= after[0]
    return digest, helper, verified.strip()


@contextmanager
def _open_physical_restore(source, archive, manifest_digest, evidence, monkeypatch):
    cli = source["docker_cli"]
    before = _docker_inventory(cli)
    invocation = uuid4().hex
    clone = None
    volume = None
    report = {}
    try:
        clone = _create_harness_container(cli, source["major"], invocation)
        assert clone not in before[0] and clone != source["id"]
        volume, created = _fresh_storage_volume(cli, clone)
        assert volume not in before[1] and volume != source["volume"]
        assert created["Config"]["Labels"]["fardb.test.invocation"] == invocation
        assert created["Image"] == source["image_id"]
        transfer_hash, helper_id, verification = _restore_volume(
            cli, clone, source["image_id"], archive, source["pgdata"], _docker_inventory(cli)
        )
        with archive.open("rb") as stream:
            assert hashlib.file_digest(stream, "sha256").hexdigest() == transfer_hash
        _docker_command([cli, "start", clone])
        _wait_for_owned_postgres(cli, clone)
        record = _capture_record(cli, clone, source["major"], invocation, "local-created")
        assert record["system_identifier"] == source["system_identifier"]
        assert record["version"] == source["version"] and record["port"] != source["port"]
        assert record["volume"] == volume and record["id"] == clone
        record_file = evidence / "restored-ownership.json"
        record_file.write_text(json.dumps(record, indent=2))
        record_file.chmod(0o600)
        report.update(
            {
                "source": source,
                "restored": record,
                "helper_removed": helper_id,
                "archive_sha256": transfer_hash,
                "manifest_sha256": manifest_digest,
                "independent_volume_verification": verification,
            }
        )
        with monkeypatch.context() as patch:
            patch.setenv(CONTAINER_RECORD_ENV, str(record_file))
            patch.setenv(INVOCATION_ID_ENV, invocation)
            patch.setenv(SYSTEM_IDENTIFIER_ENV, record["system_identifier"])
            url = f"postgresql://postgres:test@127.0.0.1:{record['port']}/test_db?sslmode=disable"
            wrong = f"postgresql://postgres:test@127.0.0.1:{source['port']}/test_db?sslmode=disable"
            with pytest.raises(RuntimeError, match="harness-owned published endpoint"), attested_connection(wrong):
                pytest.fail("source accepted under restored ownership")
            with attested_connection(url) as connection, connection.cursor() as cursor:
                cursor.execute("""SELECT current_database(), pg_is_in_recovery(),
                    current_setting('primary_conninfo'), current_setting('restore_command'),
                    count(*) FROM pg_stat_wal_receiver""")
                assert cursor.fetchone() == ("test_db", False, "", "", 0)
            report["standalone_and_source_endpoint_rejected"] = True
            yield url
    finally:
        cleanup = evidence / "restore-cleanup"
        cleanup.mkdir(exist_ok=True)
        assert _finalize_harness(cli, clone, volume, invocation, *before, report, cleanup, 0) == 0


@contextmanager
def _history_runtime(graph_target, coordination_target, monkeypatch):
    """Connect the production route to the attested least-privilege graph and lock roles."""
    with postgres_runtime(graph_target) as (graph_url, engine), ExitStack() as stack:
        if coordination_target is None:
            coordination_url = graph_url
            coordination_engine = engine
        else:
            login, password = "fardb_login_coordination", token_urlsafe(32)
            _create_runtime_login(
                coordination_target.database_url, login, (RUNTIME_CAPABILITY_ROLES["coordination"],), password
            )
            stack.callback(_drop_runtime_login, coordination_target.database_url, login)
            coordination_url = _runtime_url(coordination_target.database_url, login, password)
            coordination_engine = create_engine(coordination_url)
            stack.callback(coordination_engine.dispose)
            verify_database_schema(coordination_engine, required_capabilities={"coordination"})
            verify_runtime_database_authority(coordination_engine, required_capabilities={"coordination"})
        settings = graph_lifecycle_providers.GraphLifecycleSettings(
            asset_graph_database_url=graph_url, coordination_database_url=coordination_url, rebuild_lock_ttl_seconds=15
        )
        with monkeypatch.context() as patch:
            patch.setenv("REBUILD_OPERATOR_USERNAMES", "c7-rehearsal-operator")
            patch.setattr(graph_admin, "get_graph_lifecycle_settings", lambda: settings)
            patch.setattr(graph_lifecycle_providers, "get_graph_lifecycle_settings", lambda: settings)
            patch.setattr(
                graph_admin, "build_rebuild_graph", lambda *_args, **_kwargs: (create_sample_database(), "real_data")
            )
            patch.setattr(
                auth,
                "get_user",
                lambda username: (
                    UserInDB(username=username, hashed_password="fixture-unused", disabled=False)
                    if username == "c7-rehearsal-operator"
                    else None
                ),
            )
            graph_lifecycle.reset_graph()
            app = app_factory.create_app()
            client = TestClient(app, raise_server_exceptions=False)
            customer = {"Authorization": "Bearer " + auth.create_access_token({"sub": "c7-rehearsal-operator"})}
            try:
                yield graph_url, engine, coordination_engine, client, customer
            finally:
                client.close()
                graph_admin.shutdown_rebuild_executor_sync()
                graph_lifecycle.reset_graph()


def _historical_rows(engine):
    with engine.connect() as connection:
        inventory = {
            table: connection.execute(text(f"SELECT CAST(t AS text) FROM public.{table} AS t ORDER BY 1"))
            .scalars()
            .all()
            for table in (
                "relationship_assertions",
                "relationship_assertion_events",
                "relationship_evidence",
                "relationship_assertion_evidence",
                "relationship_projection_revisions",
                "relationship_projection_edges",
                "relationship_projection_publications",
                "publication_asset_membership",
            )
        }
        inventory["jobs"] = connection.execute(
            text("SELECT job_id, execution_id, status, snapshot_sha256 FROM public.rebuild_jobs ORDER BY job_id")
        ).all()
        return inventory


def _current_binding(url, client, *, restart=False):
    if restart:
        graph_lifecycle.reset_graph()
    assert client.get("/api/graph/metrics").status_code == 200
    graph, info = graph_lifecycle.get_graph_with_startup_source()
    if restart:
        assert info is not None and info.persistence_loaded
    binding = graph_lifecycle_providers.get_verified_binding_for_loaded_graph(graph)
    assert binding is not None
    digest = compute_graph_snapshot_hash(graph, attestation_version="v2")
    loaded = _assert_persisted_graph_matches_digest(url, digest)
    assert graph_lifecycle_providers.get_verified_binding_for_loaded_graph(loaded) == binding
    return binding, digest


def _verified_custody(archive, authority, anchor, proposed):
    """Reject missing authority, altered archives and inconsistent identity before restore."""
    if authority != "c7-rehearsal-operator":
        raise ValueError("explicit recovery authority required")
    if proposed != anchor:
        raise ValueError("independent custody binding differs")
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != anchor["archive_sha256"]:
            raise ValueError("custody archive differs")


def _rebuild_response(client, headers):
    return client.post("/api/graph/rebuild", headers=headers)


def _assert_restart_process(url, binding, digest):
    code = """
import json
from dataclasses import asdict
from api import graph_lifecycle, graph_lifecycle_providers
from src.logic.snapshot_attestation import compute_graph_snapshot_hash, compute_repository_snapshot_hash
from src.logic.relationship_projection import GovernedScope, ProjectRequest, project
from src.governance.relationship_assertion_contract import load_contract_bundle
from src.data.publication_asset_membership import inventory as asset_inventory
from src.data.repository import AssetGraphRepository
from src.data.db_models import RebuildJobORM
from src.data.relationship_assertion_repository import FinalizeProjectionPublicationRequest
from src.data.relationship_projection_persistence import PersistProjectionRequest
from api.graph_lifecycle_providers import stage_graph_snapshot
graph, metadata = graph_lifecycle.get_graph_with_startup_source()
binding = graph_lifecycle_providers.get_verified_binding_for_loaded_graph(graph)
assert metadata is not None and metadata.persistence_loaded
print(json.dumps({"binding": asdict(binding), "digest": compute_graph_snapshot_hash(graph, attestation_version="v2")}))
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "ASSET_GRAPH_DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode == 0, "independent restart process failed"
    assert json.loads(result.stdout.splitlines()[-1]) == {"binding": asdict(binding), "digest": digest}


def _assert_stale_and_fenced_publication(graph_engine, coord_engine, operator, combined, url, client, current):
    graph_factory = sessionmaker(bind=graph_engine)
    lock_factory = sessionmaker(bind=coord_engine)
    lock = DistributedLock(lock_factory, lock_name="graph_rebuild", ttl_seconds=15)
    lock.acquire()
    try:
        job_id, began = graph_admin._create_and_start_rebuild_job(
            graph_factory, "c7-rehearsal-operator", lock.holder_id, "c7-active-owner"
        )
        before = _historical_rows(operator)
        barrier = dict(
            session_factory=graph_factory,
            job_id=job_id,
            graph=create_sample_database(),
            source="real_data",
            job_started_at=began,
            lock_lost=threading.Event(),
            cancel_event=threading.Event(),
            lock_holder_id=lock.holder_id,
            lock_ttl_seconds=15,
            coordination_session_factory=lock_factory,
            coordination_is_domain=combined,
        )
        with pytest.raises(graph_admin._DistributedLockLostError, match="fencing token"):
            graph_admin._finalize_rebuild_success(
                **barrier, execution_id="c7-active-owner", fencing_token=lock.fencing_token + 1
            )
        assert _historical_rows(operator) == before
        with pytest.raises(ValueError, match="Execution identity mismatch"):
            graph_admin._finalize_rebuild_success(
                **barrier, execution_id="c7-stale-owner", fencing_token=lock.fencing_token
            )
        assert _historical_rows(operator) == before
        assert _current_binding(url, client) == current
        graph_admin._finalize_rebuild_failure(
            session_factory=graph_factory,
            job_id=job_id,
            execution_id="c7-active-owner",
            exc=RuntimeError("completed negative control"),
            job_started_at=began,
        )
    finally:
        lock.release()


def _assert_cancellation(monkeypatch, client, headers, operator, url, current):
    ready = threading.Event()

    def wait_for_cancel(*_args, cancel_event, **_kwargs):
        ready.set()
        assert cancel_event.wait(20), "production heartbeat did not observe cancellation"
        return create_sample_database(), "real_data"

    before = _historical_rows(operator)
    with monkeypatch.context() as patch:
        patch.setattr(graph_admin, "build_rebuild_graph", wait_for_cancel)
        with ThreadPoolExecutor(max_workers=1) as executor:
            rebuild = executor.submit(_rebuild_response, client, headers)
            assert ready.wait(15)
            (new_job,) = [row[0] for row in _historical_rows(operator)["jobs"] if row[2] == "running"]
            cancellation = client.post(f"/api/graph/rebuild/jobs/{new_job}/cancel", headers=headers)
            assert cancellation.status_code == 200, cancellation.text
            assert rebuild.result(timeout=25).status_code >= 400
    after = _historical_rows(operator)
    assert {key: rows for key, rows in before.items() if key != "jobs"} == {
        key: rows for key, rows in after.items() if key != "jobs"
    }
    assert any(row[0] == new_job and row[2] == "cancelled" for row in after["jobs"])
    assert _current_binding(url, client, restart=True) == current


def _assert_missing_historical_witness():
    """An otherwise sealed publication cannot attest a declared scope missing its own witness."""
    purpose = "financial_graph_current_view"
    graph = create_sample_database()
    with postgres_test_database() as (target, _, _), postgres_runtime(target) as (url, engine):
        with Session(engine) as session:
            now = session.scalar(text("SELECT CURRENT_TIMESTAMP"))
            session.add(
                RebuildJobORM(
                    job_id="missing-witness",
                    execution_id="missing-witness-owner",
                    requested_by="c7-fixture",
                    status="running",
                    created_at=now,
                    updated_at=now,
                )
            )
            stage_graph_snapshot(session, graph)
            session.flush()
            predicates = load_contract_bundle()[1]
            scope = GovernedScope(purpose=purpose, predicate_id="financial.bond.issuer_reference@1")
            revision = project(
                ProjectRequest(
                    assertions=(),
                    events=(),
                    evidence=(),
                    evidence_links=(),
                    predicate_registry=predicates,
                    purpose=purpose,
                    effective_at=now,
                    known_at=now,
                    previously_published_scopes=(scope,),
                )
            )
            assert revision.governed_scopes == (scope,) and not revision.edges
            RelationshipAssertionRepository(session).finalize_projection_publication(
                FinalizeProjectionPublicationRequest(
                    projection=PersistProjectionRequest(revision=revision, created_at=now),
                    rebuild_job_id="missing-witness",
                    execution_id="missing-witness-owner",
                    node_count=len(graph.assets),
                    edge_count=sum(map(len, graph.relationships.values())),
                    duration_ms=1,
                    published_at=now,
                    snapshot_attestation_version="v2",
                    asset_ids=inventory(graph),
                    snapshot_sha256=compute_repository_snapshot_hash(
                        AssetGraphRepository(session), attestation_version="v2"
                    ),
                ),
                pre_success_check=lambda: None,
                pre_commit_check=lambda: None,
            )
            session.commit()
        with pytest.raises(graph_lifecycle_providers.UnqualifiedPublicationNeedsRebuild):
            graph_lifecycle_providers._load_persisted_graph_from_configured_store(url)


def _register_recovery_evidence(engine: Engine, label: str) -> None:
    """Commit a real shared evidence record and link before each accepted publication."""
    actor = "c7-evidence-custodian"
    authority = ResourceAuthorityScope.for_platform_shared(
        principal_id=actor, classification_source="test:c7:recovery-evidence"
    )
    with Session(engine) as session:
        evidence, link = ScopedAssertionRepository(session, authority).register_evidence(
            RegisterEvidenceRequest(
                assertion_id="assertion-issuer",
                evidence=EvidenceRecord(
                    evidence_id=f"c7-evidence-{label}",
                    source_ref=f"synthetic://issuer/{label}",
                    content_sha256=hashlib.sha256(label.encode()).hexdigest(),
                    media_type="text/plain",
                    visibility="public",
                    custody_id=f"c7-custody-{label}",
                    recorded_at=datetime.now(UTC),
                ),
                polarity="supporting",
                ctx=_authority(actor, "proposer"),
                link_id=f"c7-link-{label}",
            )
        )
        assert link.evidence_id == evidence.evidence_id
        session.commit()


def _capture_custody(source, evidence, baselines):
    """Bind a backup to separately captured source identity and qualified publications."""
    archive, manifest_digest = _capture_backup(source, evidence)
    with archive.open("rb") as stream:
        backup_digest = hashlib.file_digest(stream, "sha256").hexdigest()
    anchor = {
        "source_id": source["id"],
        "system_identifier": source["system_identifier"],
        "manifest_sha256": manifest_digest,
        "archive_sha256": backup_digest,
        "bindings": {profile: asdict(value[0]) for profile, value in baselines.items()},
    }
    (evidence / "custody-binding.json").write_text(json.dumps(anchor, indent=2))
    return archive, manifest_digest, anchor


def _verify_accepted_history(actual, expected):
    """Refuse cutover when any independently recorded accepted history is absent."""
    missing = sorted(table for table, rows in expected.items() if not set(rows) <= set(actual[table]))
    if missing:
        raise ValueError(f"restore omits accepted history in {', '.join(missing)}")


def _reject_valid_older_backup(source, backup, early, latest, profiles, evidence, monkeypatch):
    """An intact, catalog-exact backup still needs complete accepted history."""
    archive, manifest_digest, anchor = backup
    _verified_custody(archive, "c7-rehearsal-operator", anchor, anchor)
    with _open_physical_restore(source, archive, manifest_digest, evidence, monkeypatch) as restored:
        for profile, (_target, manifest, operator) in profiles.items():
            url = _database_url(restored, operator.url.database)
            verify_applied_profile(url, manifest, profile)
            if profile == "coordination":
                continue
            scratch = create_attested_engine(url)
            try:
                rows = _historical_rows(scratch)
                assert rows == early[profile][2]
                with pytest.raises(ValueError, match="restore omits accepted history") as rejected:
                    _verify_accepted_history(rows, latest[profile][2])
                diagnostic = str(rejected.value)
                assert all(
                    table in diagnostic
                    for table in (
                        "relationship_evidence",
                        "relationship_assertion_evidence",
                        "relationship_projection_publications",
                        "jobs",
                    )
                )
                (evidence / f"rejected-{profile}.json").write_text(
                    json.dumps(
                        {
                            "reason": diagnostic,
                            "backup_custody": "verified",
                            "exact_catalog": True,
                            "table_counts_at_restore_point": {table: len(items) for table, items in rows.items()},
                            "accepted_table_counts": {table: len(items) for table, items in latest[profile][2].items()},
                        },
                        indent=2,
                    )
                )
            finally:
                scratch.dispose()


def test_postgres_recovery_mismatched_execution_identity(monkeypatch):
    """Verify original corruption is refused and separately restored history can rebuild and serve."""
    if os.environ.get("FARDB_EPHEMERAL_POSTGRES_LEDGER_TESTS") != "1" or not os.environ.get(
        "FARDB_POSTGRES_EVIDENCE_DIR"
    ):
        pytest.skip(
            "Set FARDB_EPHEMERAL_POSTGRES_LEDGER_TESTS=1 and FARDB_POSTGRES_EVIDENCE_DIR to run disposable PostgreSQL recovery tests"
        )
    evidence = Path(os.environ["FARDB_POSTGRES_EVIDENCE_DIR"])
    source = _read_harness_record()
    with ExitStack() as stack:
        profiles = {p: stack.enter_context(postgres_test_database(p)) for p in ("graph", "coordination", "combined")}
        baselines = {}
        for profile in ("graph", "combined"):
            target, _, operator = profiles[profile]
            coord = profiles["coordination"][0] if profile == "graph" else None
            with _history_runtime(target, coord, monkeypatch) as (url, engine, _, client, auth_headers):
                assert _rebuild_response(client, {}).status_code == 401
                _accept_issuer_assertion(sessionmaker(bind=engine))
                _register_recovery_evidence(engine, "early")
                response = _rebuild_response(client, auth_headers)
                assert response.status_code == 200, response.text
                binding, digest = _current_binding(url, client, restart=True)
                with Session(engine) as session:
                    revision = RelationshipAssertionRepository(session).latest_published_projection(
                        "financial_graph_current_view"
                    )
                    assert revision is not None and revision.revision.edges and revision.revision.governed_scopes
            baselines[profile] = (binding, digest, _historical_rows(operator))
        early = baselines.copy()
        early_evidence = evidence / "earlier-valid-backup"
        early_evidence.mkdir()
        early_backup = _capture_custody(source, early_evidence, early)
        for profile in ("graph", "combined"):
            target, _, operator = profiles[profile]
            coord = profiles["coordination"][0] if profile == "graph" else None
            with _history_runtime(target, coord, monkeypatch) as (url, engine, _, client, headers):
                _register_recovery_evidence(engine, "late")
                response = _rebuild_response(client, headers)
                assert response.status_code == 200, response.text
                binding, digest = _current_binding(url, client, restart=True)
                assert binding.rebuild_job_id != early[profile][0].rebuild_job_id
            history = _historical_rows(operator)
            _verify_accepted_history(history, early[profile][2])
            for table in ("relationship_evidence", "relationship_assertion_evidence"):
                assert len(history[table]) == len(early[profile][2][table]) + 1
            baselines[profile] = (binding, digest, history)

        _reject_valid_older_backup(source, early_backup, early, baselines, profiles, early_evidence, monkeypatch)
        archive, manifest_digest, anchor = _capture_custody(source, evidence, baselines)
        for authority, altered, message in (
            ("unknown", anchor, "explicit recovery authority"),
            ("c7-rehearsal-operator", {**anchor, "source_id": "ambiguous"}, "independent custody binding"),
            ("c7-rehearsal-operator", {**anchor, "bindings": {}}, "independent custody binding"),
        ):
            with pytest.raises(ValueError, match=message):
                _verified_custody(archive, authority, anchor, altered)
        incomplete = evidence / "incomplete-backup.tar"
        incomplete.write_bytes(b"incomplete physical backup")
        with pytest.raises(ValueError, match="custody archive differs"):
            _verified_custody(incomplete, "c7-rehearsal-operator", anchor, anchor)
        _verified_custody(archive, "c7-rehearsal-operator", anchor, anchor)
        (evidence / "custody-binding.json").write_text(json.dumps(anchor, indent=2))

        sources_after_fault = {}
        for profile in ("graph", "combined"):
            target, _, operator = profiles[profile]
            baseline = baselines[profile][0]
            with operator.begin() as connection:
                assert (
                    connection.execute(
                        text("UPDATE public.rebuild_jobs SET execution_id='c7-corrupted-execution' WHERE job_id=:job"),
                        {"job": baseline.rebuild_job_id},
                    ).rowcount
                    == 1
                )
            coord = profiles["coordination"][0] if profile == "graph" else None
            with _history_runtime(target, coord, monkeypatch) as (url, runtime, _, client, auth_headers):
                assert graph_lifecycle_providers._load_persisted_graph_from_configured_store(url) is None
                assert client.get("/api/graph/metrics").status_code == 503
                with Session(runtime) as session:
                    before_digest = compute_repository_snapshot_hash(
                        AssetGraphRepository(session), attestation_version="v2"
                    )
                assert before_digest == baselines[profile][1]
                response = _rebuild_response(client, auth_headers)
                assert response.status_code >= 400
                assert client.get("/api/graph/metrics").status_code == 503
                with Session(runtime) as session:
                    after_digest = compute_repository_snapshot_hash(
                        AssetGraphRepository(session), attestation_version="v2"
                    )
                assert after_digest == before_digest
                failed_state = _historical_rows(operator)
                assert {key: value for key, value in baselines[profile][2].items() if key != "jobs"} == {
                    key: value for key, value in failed_state.items() if key != "jobs"
                }
                assert sum(job[2] == "succeeded" for job in failed_state["jobs"]) == len(baselines[profile][2]["jobs"])
                assert any(job[2] == "failed" for job in failed_state["jobs"])
                sources_after_fault[profile] = failed_state

        (evidence / "corrupted-source-history.json").write_text(
            json.dumps(
                {
                    profile: {**state, "jobs": [tuple(row) for row in state["jobs"]]}
                    for profile, state in sources_after_fault.items()
                },
                indent=2,
            )
        )
        with _open_physical_restore(source, archive, manifest_digest, evidence, monkeypatch) as restored:
            scratch = {}
            for profile, (target, manifest, operator) in profiles.items():
                url = _database_url(restored, operator.url.database)
                verify_applied_profile(url, manifest, profile)
                scratch[profile] = replace(target, database_url=url)
            for profile in ("graph", "combined"):
                target = scratch[profile]
                coord = scratch["coordination"] if profile == "graph" else None
                old_binding, old_digest, old_rows = baselines[profile]
                operator = create_attested_engine(target.database_url)
                try:
                    restored_rows = _historical_rows(operator)
                    _verify_accepted_history(restored_rows, old_rows)
                    assert restored_rows == old_rows
                    with _history_runtime(target, coord, monkeypatch) as (
                        url,
                        engine,
                        coordination_engine,
                        client,
                        headers,
                    ):
                        assert _current_binding(url, client, restart=True) == (old_binding, old_digest)
                        lock = DistributedLock(sessionmaker(bind=coordination_engine), lock_name="graph_rebuild")
                        lock.acquire()
                        try:
                            response = _rebuild_response(client, headers)
                            assert response.status_code in (409, 429, 503), response.text
                            assert _historical_rows(operator) == old_rows
                            assert _current_binding(url, client) == (old_binding, old_digest)
                        finally:
                            lock.release()
                        response = _rebuild_response(client, headers)
                        assert response.status_code == 200, response.text
                        binding, digest = _current_binding(url, client)
                        assert binding.rebuild_job_id != old_binding.rebuild_job_id
                        assert (binding, digest) == _current_binding(url, client, restart=True)
                        _assert_restart_process(url, binding, digest)
                        after = _historical_rows(operator)
                        _verify_accepted_history(after, old_rows)
                        _assert_stale_and_fenced_publication(
                            engine, coordination_engine, operator, profile == "combined", url, client, (binding, digest)
                        )
                        _assert_cancellation(monkeypatch, client, headers, operator, url, (binding, digest))
                        (evidence / f"recovery-{profile}.json").write_text(
                            json.dumps(
                                {
                                    "before": asdict(old_binding),
                                    "after": asdict(binding),
                                    "before_digest": old_digest,
                                    "after_digest": digest,
                                    "historical_rows_preserved": True,
                                    "immediate_and_restart_verified": True,
                                    "concurrent_stale_fence_and_cancellation_controls": True,
                                },
                                indent=2,
                            )
                        )
                finally:
                    operator.dispose()
        for profile, expected in sources_after_fault.items():
            assert _historical_rows(profiles[profile][2]) == expected
    _assert_missing_historical_witness()


def test_postgres_recovery_missing_publication_provenance(
    disposable_graph_database: tuple[str, Engine, sessionmaker[Session]],
) -> None:
    """A database with assets but no publication record fails closed and recovers via rebuild."""
    target_url, _engine, session_factory = disposable_graph_database
    graph_v1 = _create_deterministic_graph("V1")

    # Populate asset rows without any publication (legacy un-attested state)
    with session_factory() as session:
        stage_graph_snapshot(session, graph_v1)
        session.commit()

    _rebuild_and_verify_recovered_graph(
        session_factory,
        target_url,
        label="V2_LEG_RECOVERED",
        job_id="job-leg-002",
        execution_id="exec-leg-002",
        expected_new_asset_id="ASSET_V2_LEG_RECOVERED_1",
    )
