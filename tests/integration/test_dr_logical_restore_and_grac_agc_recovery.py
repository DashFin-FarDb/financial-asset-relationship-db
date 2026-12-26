"""Isolated disposable DR qualification for graph/combined logical restore and GRAC-AGC evidence (Objective 12).

Closes the remaining local logical-restore (`pg_dump`/`pg_restore`) catalog parity gap on
`graph` and `combined` profiles and verifies pre-backup GRAC assertion lifecycle, projection,
outbox/staging state, and preserved-certificate pinned AGC verification (without reissuing)
on real disposable PostgreSQL 15 and 16 containers.
Provider-managed recovery remains a separate hosted operational gate.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg2
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from scripts.check_restore_boundary_skew import (
    GracRecoveryOptions,
    _collect_graph_boundary_state,
    compute_agc_verifier_tree_sha256,
    evaluate_restore_boundary_skew,
)
from scripts.postgresql_drift import (
    canonicalize_check_constraint_roundtrip,
    logical_restore_catalog_digest,
    normalize_logical_restore_catalog,
    verify_logical_restore_parity,
)
from scripts.postgresql_ledger import load_and_validate_manifest
from src.data.database import create_engine_from_url, create_session_factory
from src.data.db_models import AssetORM, AssetRelationshipORM, RebuildJobORM, RebuildJobStatus
from src.data.relationship_assertion_db_models import (
    RelationshipAssertionEventORM,
    RelationshipAssertionEvidenceORM,
    RelationshipAssertionORM,
    RelationshipEvidenceORM,
    RelationshipProjectionEdgeORM,
    RelationshipProjectionPublicationORM,
    RelationshipProjectionRevisionORM,
)
from src.data.relationship_assertion_repository import (
    FinalizeProjectionPublicationRequest,
    RelationshipAssertionRepository,
)
from src.data.relationship_projection_persistence import PersistProjectionRequest
from src.data.repository import AssetGraphRepository
from src.data.resource_authority_db_models import (
    RESOURCE_CLASS_SHARED,
    RESOURCE_CLASS_TENANT_PRIVATE,
    AssertionResourceAuthorityORM,
    EvidenceResourceAuthorityORM,
)
from src.data.scoped_assertion_repository import ScopedSharedPublicationRepository
from src.governance.relationship_assertion_contract import load_contract_bundle
from src.ingestion.outbox_emitter import derive_deterministic_assertion_id
from src.ingestion.staging_models import AirlockStagingAuthorityORM, AirlockStagingItemORM
from src.logic.relationship_projection import ProjectRequest, project
from src.logic.snapshot_attestation import compute_repository_snapshot_hash
from src.models.financial_models import AssetClass
from src.regulatory_audit.r1_artifact import write_assertion_artifact
from src.regulatory_audit.r1_evidence import NoticeObservation
from src.regulatory_audit.r1_extraction import extract_applicant_notice

UTC = timezone.utc
AGC_REVISION = "d19774a5e86e928b671c76a92c7cc15983d9ff0e"
AGC_GATE = Path("synthetic/gate3/baseline")
_AGC_BIND_SNAPSHOT = """
import json
import sys
from pathlib import Path
from engine.canonical import Canonicalizer

gate = Path("synthetic/gate3/baseline")
lock_path = gate / "gate3.lock.json"
snapshot_path = gate / "input.snapshot.json"
lock = json.loads(lock_path.read_text())
snapshot = json.loads(snapshot_path.read_text())
contract = json.loads(Path(lock["agc_contract_path"]).read_text())
original = snapshot["evidence"][0]["content_sha256"]
for evidence in snapshot["evidence"]:
    if evidence["content_sha256"] == original:
        evidence["content_sha256"] = sys.argv[1]
snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")
if sys.argv[2] == "issue":
    rules = contract["canonicalization"]
    canonicalizer = Canonicalizer(rules["array_sort_keys"])
    lock["snapshot_id"] = canonicalizer.identifier(rules["domains"]["input_snapshot"], snapshot)
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
"""


def _verify_disposable_postgres_target(container_id: str, pg_port: str) -> None:
    """Verify container, port binding, and PG 15/16 identity are strictly local/disposable before destructive SQL."""
    assert pg_port.isdigit() and 1024 <= int(pg_port) <= 65535, f"Unsafe port: {pg_port}"
    inspect_raw = subprocess.check_output(["docker", "inspect", container_id], text=True, timeout=15)
    info = json.loads(inspect_raw)[0]
    image = str(info.get("Config", {}).get("Image", ""))
    assert image.startswith("postgres:15") or image.startswith("postgres:16"), f"Unexpected image: {image}"
    assert info.get("State", {}).get("Running") is True, "Disposable Postgres container is not running"
    mounts = info.get("Mounts", [])
    assert not any(m.get("Type") == "bind" for m in mounts), "Refusing destructive SQL on bind-mounted container"

    port_bindings = (info.get("NetworkSettings", {}).get("Ports", {}) or {}).get("5432/tcp") or []
    assert any(
        b.get("HostPort") == pg_port and b.get("HostIp") in ("127.0.0.1", "0.0.0.0", "")
        for b in port_bindings
        if isinstance(b, dict)
    ), f"Container {container_id} does not publish 5432/tcp to local port {pg_port}: {port_bindings}"

    admin_url = f"postgresql://postgres:postgres@127.0.0.1:{pg_port}/postgres"
    with contextlib.closing(psycopg2.connect(admin_url)) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT current_database(), inet_server_addr()::text, current_setting('server_version_num')::int"
            )
            row = cur.fetchone()
            assert row is not None and row[0] == "postgres"
            assert 150000 <= int(row[2]) < 170000, f"Expected PostgreSQL 15 or 16, got server_version_num={row[2]}"


def _agc_run(agc_root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    python = os.environ.get("FARDB_R1_AGC_PYTHON", sys.executable)
    cmd_args = (*args, "--lock", str(AGC_GATE / "gate3.lock.json")) if args[0] == "-m" else args
    return subprocess.run([python, *cmd_args], cwd=agc_root, check=check, capture_output=True, text=True, timeout=30)


def _issue_pre_backup_agc_certificate(*, agc_repo: str, digest: str, agc_root: Path) -> tuple[bytes, bytes]:
    """Issue and preserve the AGC bundle/certificate BEFORE backup; return immutable lock and cert bytes."""
    if agc_root.exists():
        shutil.rmtree(agc_root)
    agc_root.mkdir(parents=True)
    archive = subprocess.check_output(["git", "-C", agc_repo, "archive", AGC_REVISION], timeout=30)
    subprocess.run(["tar", "-xf", "-", "-C", str(agc_root)], input=archive, check=True, timeout=30)

    _agc_run(agc_root, "-c", _AGC_BIND_SNAPSHOT, digest, "issue")
    gate = agc_root / AGC_GATE
    for module in ("control", "engine", "reference"):
        out = gate / module
        if out.exists():
            shutil.rmtree(out)
        _agc_run(agc_root, "-m", module, "--output-dir", str(out))
    for module, name in (("reconciliation", "reconciliation.json"), ("certificate", "certificate-manifest.json")):
        out = gate / name
        out.unlink(missing_ok=True)
        _agc_run(agc_root, "-m", module, "--output-path", str(out))

    lock_bytes = (gate / "gate3.lock.json").read_bytes()
    cert_bytes = (gate / "certificate-manifest.json").read_bytes()
    return lock_bytes, cert_bytes


def _verify_against_preserved_agc_certificate(
    *, agc_root: Path, presented_digest: str, orig_lock_bytes: bytes, orig_cert_bytes: bytes
) -> subprocess.CompletedProcess[str]:
    """Verify presented restored evidence against the ORIGINAL pre-backup certificate without reissuing."""
    gate = agc_root / AGC_GATE
    _agc_run(agc_root, "-c", _AGC_BIND_SNAPSHOT, presented_digest, "verify")
    assert (gate / "gate3.lock.json").read_bytes() == orig_lock_bytes
    assert (gate / "certificate-manifest.json").read_bytes() == orig_cert_bytes
    return _agc_run(agc_root, "-m", "verifier", check=False)


def test_logical_restore_canonicalizer_normalizes_only_verified_pg_dump_roundtrips() -> None:
    """Unit check: verified pg_dump CHECK/ACL round-trips match while real semantic drift fails."""
    fresh = (
        "CHECK (((state)::text = ANY ((ARRAY['PROPOSED'::character varying, "
        "'EMITTED'::character varying])::text[])))"
    )
    dumped = (
        "CHECK (((state)::text = ANY (ARRAY[('PROPOSED'::character varying)::text, "
        "('EMITTED'::character varying)::text])))"
    )
    tampered = (
        "CHECK (((state)::text = ANY (ARRAY[('PROPOSED'::character varying)::text, "
        "('FORGED'::character varying)::text])))"
    )
    assert canonicalize_check_constraint_roundtrip(fresh) == canonicalize_check_constraint_roundtrip(dumped)
    assert canonicalize_check_constraint_roundtrip(fresh) != canonicalize_check_constraint_roundtrip(tampered)

    doc_owner_only: dict[str, object] = {
        "sequences": [{"sequence_name": "user_credentials_id_seq", "acl": ["postgres=rwU/postgres"]}]
    }
    doc_extra_grant: dict[str, object] = {
        "sequences": [{"sequence_name": "user_credentials_id_seq", "acl": ["postgres=rwU/postgres", "anon=r/postgres"]}]
    }
    assert normalize_logical_restore_catalog(doc_owner_only)["sequences"] == [
        {"sequence_name": "user_credentials_id_seq", "acl": []}
    ]
    assert normalize_logical_restore_catalog(doc_extra_grant)["sequences"] == doc_extra_grant["sequences"]


@dataclass(frozen=True)
class _SeededDrState:
    """Identifiers and digests produced during pre-backup DR fixture seeding."""

    assertion_id: str
    outbox_assertion_id: str | None
    tenant_id: str
    envelope_digest: str
    src_snapshot_hash: str
    hist_pub_id: str
    latest_pub_id: str


def _prepare_disposable_databases(container_id: str, pg_port: str, profile: str) -> tuple[str, str, str, str, str]:
    """Drop/recreate disposable src/dst databases and apply profile migrations."""
    src_db = f"obj12_src_{profile}"
    dst_db = f"obj12_dst_{profile}"
    dump_file = f"/tmp/obj12_{profile}.dump"
    src_url = f"postgresql://postgres:postgres@127.0.0.1:{pg_port}/{src_db}"
    dst_url = f"postgresql://postgres:postgres@127.0.0.1:{pg_port}/{dst_db}"

    for sql_cmd in (
        f"DROP DATABASE IF EXISTS {src_db};",
        f"DROP DATABASE IF EXISTS {dst_db};",
        f"CREATE DATABASE {src_db};",
        f"CREATE DATABASE {dst_db};",
    ):
        subprocess.run(
            ["docker", "exec", container_id, "psql", "-h", "127.0.0.1", "-U", "postgres", "-c", sql_cmd],
            check=True,
            capture_output=True,
        )

    migrations = load_and_validate_manifest().migrations_for_profile(profile)
    with contextlib.closing(psycopg2.connect(src_url)) as conn, conn.cursor() as cur:
        conn.autocommit = True
        for migration in migrations:
            cur.execute(migration.path.read_text(encoding="utf-8"))
    return src_db, dst_db, dump_file, src_url, dst_url


def _prepare_pre_backup_evidence_and_agc(
    profile: str,
    tmp_path: Path,
    assessed_at: datetime,
) -> tuple[str, Path, Path, str, bytes, bytes]:
    """Produce pre-backup GRAC evidence artifact, archive it, and issue+preserve AGC certificate."""
    r1_record = extract_applicant_notice(
        rule_version="r1-notice-v1",
        assessed_at=assessed_at,
        scope_ref="dr-recovery-v1",
        applies=True,
        applicability_ref="dr-check-001",
        recipients=("applicant-dr-001",),
        observations=(NoticeObservation("applicant-dr-001", "dr-recovery-v1", "notice-dr-001", assessed_at),),
    )
    artifact_path = tmp_path / f"r1-notice-{profile}.json"
    expected_artifact_digest = write_assertion_artifact(r1_record, artifact_path)

    evidence_backup_tar = tmp_path / f"evidence-backup-{profile}.tar"
    with tarfile.open(evidence_backup_tar, "w") as tf:
        tf.add(artifact_path, arcname=artifact_path.name)
    artifact_path.unlink()

    agc_repo = os.getenv("FARDB_R1_AGC_REPOSITORY", "").strip()
    assert agc_repo, "FARDB_R1_AGC_REPOSITORY must be set for non-vacuous GRAC-AGC recovery qualification"
    agc_root = tmp_path / f"agc_preserved_{profile}"
    preserved_lock, preserved_cert = _issue_pre_backup_agc_certificate(
        agc_repo=agc_repo, digest=expected_artifact_digest, agc_root=agc_root
    )
    # Plant stale bytecode in agc_root/verifier/__pycache__ to verify replay copy excludes cached bytecode.
    pycache_dir = agc_root / "verifier" / "__pycache__"
    pycache_dir.mkdir(parents=True, exist_ok=True)
    (pycache_dir / "stale.pyc").write_bytes(b"\x00\x00\x00\x00corrupt-pyc")
    return expected_artifact_digest, evidence_backup_tar, agc_root, artifact_path.name, preserved_lock, preserved_cert


def _seed_combined_outbox_fixture(
    session: Session,
    *,
    outbox_assertion_id: str,
    tenant_id: str,
    envelope_digest: str,
    assessed_at: datetime,
) -> None:
    """Seed a genuine tenant-private assertion, initial Proposed event, and matching airlock outbox rows."""
    principal_id = "a" * 32
    grant_id = "b" * 32
    session.add_all(
        [
            RelationshipEvidenceORM(
                id="dr-outbox-evid-1",
                source_ref="r1:tenant-private-outbox:dr-001",
                content_sha256=envelope_digest,
                media_type="application/json",
                visibility="internal",
                custody_id="custody-dr-outbox-001",
                recorded_at=assessed_at,
            ),
            RelationshipAssertionORM(
                id=outbox_assertion_id,
                predicate_id="financial.bond.issuer_reference@1",
                subject_id="DR_BOND_1",
                object_id="DR_ISSUER_1",
                method_id="bond.issuer_id.resolution@1",
                proposition="Tenant-private intake proposal for DR_BOND_1 -> DR_ISSUER_1",
                confidence_status="not_assessed",
                effective_from=assessed_at,
                recorded_at=assessed_at,
            ),
        ]
    )
    session.flush()
    session.add_all(
        [
            AssertionResourceAuthorityORM(
                assertion_id=outbox_assertion_id,
                resource_class=RESOURCE_CLASS_TENANT_PRIVATE,
                owner_tenant_id=tenant_id,
                created_at=assessed_at,
                classified_by="dr-test-fixture",
                classification_source="dr-tenant-private-outbox-qualification",
            ),
            EvidenceResourceAuthorityORM(
                evidence_id="dr-outbox-evid-1",
                resource_class=RESOURCE_CLASS_TENANT_PRIVATE,
                owner_tenant_id=tenant_id,
                created_at=assessed_at,
                classified_by="dr-test-fixture",
                classification_source="dr-tenant-private-outbox-qualification",
            ),
            RelationshipAssertionEvidenceORM(
                id="dr-outbox-ae-1",
                assertion_id=outbox_assertion_id,
                evidence_id="dr-outbox-evid-1",
                polarity="supporting",
                recorded_at=assessed_at,
            ),
            RelationshipAssertionEventORM(
                id="dr-outbox-evt-1",
                assertion_id=outbox_assertion_id,
                sequence=1,
                from_state=None,
                to_state="Proposed",
                authority="proposer",
                actor_id="dr-proposer",
                rationale="tenant-private airlock proposal",
                policy_version="grac-v1",
                recorded_at=assessed_at - timedelta(seconds=5),
            ),
            AirlockStagingItemORM(
                tenant_id=tenant_id,
                staging_id="stg-dr-1",
                delivery_key="deliv-dr-1",
                state="EMITTED",
                envelope_digest_sha256=envelope_digest,
                raw_packet_sha256=envelope_digest,
                source_id="rest_api",
                actor_id="dr-proposer",
                reviewer_id="dr-reviewer",
                payload_metadata_json=json.dumps({"correlation_id": outbox_assertion_id}),
                emitted_assertion_id=outbox_assertion_id,
                emitted_event_id="dr-outbox-evt-1",
                emitted_at=assessed_at,
                created_at=assessed_at,
                updated_at=assessed_at,
            ),
        ]
    )
    session.flush()
    session.add(
        AirlockStagingAuthorityORM(
            tenant_id=tenant_id,
            staging_id="stg-dr-1",
            delivery_key="deliv-dr-1",
            envelope_digest_sha256=envelope_digest,
            registry_principal_id=principal_id,
            grant_id=grant_id,
            custody_sequence=1,
            custody_digest=hashlib.sha256(b"custody-1").hexdigest(),
            created_at=assessed_at,
        )
    )


def _seed_pre_backup_grac_state(
    src_url: str,
    profile: str,
    assessed_at: datetime,
    expected_artifact_digest: str,
) -> _SeededDrState:
    """Seed historical + latest runtime-compatible v2 sealed publications and optional combined outbox."""
    assertion_id = "00000000-0000-8000-8000-000000000001"
    tenant_id = "tid_" + ("1" * 32)
    outbox_assertion_id = derive_deterministic_assertion_id(tenant_id, "deliv-dr-1") if profile == "combined" else None
    envelope_digest = hashlib.sha256(b'{"subj":"DR_BOND_1","issr":"DR_ISSUER_1"}').hexdigest()
    hist_at = assessed_at - timedelta(hours=1)
    src_engine = create_engine_from_url(src_url)
    try:
        with create_session_factory(src_engine)() as session:
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            # 2a. Historical v2 sealed publication with 1 asset.
            session.add_all(
                [
                    AssetORM(
                        id="DR_ISSUER_1",
                        symbol="DRI1",
                        name="DR Issuer Corp",
                        asset_class=AssetClass.EQUITY.value,
                        sector="Financials",
                        price=101.25,
                        currency="USD",
                    ),
                    RebuildJobORM(
                        job_id="dr-job-hist",
                        requested_by="dr-operator",
                        status=RebuildJobStatus.RUNNING.value,
                        source="dr-test",
                        execution_id="dr-exec-hist",
                        created_at=hist_at,
                        updated_at=hist_at,
                        started_at=hist_at,
                    ),
                ]
            )
            session.flush()
            hist_snapshot_hash = compute_repository_snapshot_hash(
                AssetGraphRepository(session), attestation_version="v2"
            )
            hist_revision = project(
                ProjectRequest(
                    assertions=(),
                    events=(),
                    evidence=(),
                    evidence_links=(),
                    predicate_registry=load_contract_bundle()[1],
                    purpose="financial_graph_current_view",
                    effective_at=hist_at,
                    known_at=hist_at,
                )
            )
            assertion_repo = RelationshipAssertionRepository(session)
            hist_pub = assertion_repo.finalize_projection_publication(
                FinalizeProjectionPublicationRequest(
                    projection=PersistProjectionRequest(
                        revision=hist_revision,
                        revision_id="dr-rev-hist",
                        created_at=hist_at,
                    ),
                    rebuild_job_id="dr-job-hist",
                    execution_id="dr-exec-hist",
                    node_count=1,
                    edge_count=0,
                    duration_ms=5,
                    published_at=hist_at,
                    snapshot_sha256=hist_snapshot_hash,
                    snapshot_attestation_version="v2",
                    asset_ids=("DR_ISSUER_1",),
                ),
                pre_success_check=lambda: None,
                pre_commit_check=lambda: None,
            )

            # 2b. Second asset, shared GRAC assertion, and latest runtime-compatible v2 sealed publication.
            session.add_all(
                [
                    AssetORM(
                        id="DR_BOND_1",
                        symbol="DRB1",
                        name="DR Bond 2030",
                        asset_class=AssetClass.FIXED_INCOME.value,
                        sector="Financials",
                        price=99.5,
                        currency="USD",
                    ),
                    AssetRelationshipORM(
                        source_asset_id="DR_BOND_1",
                        target_asset_id="DR_ISSUER_1",
                        relationship_type="corporate_link",
                        strength=0.8,
                    ),
                    RebuildJobORM(
                        job_id="dr-job-1",
                        requested_by="dr-operator",
                        status=RebuildJobStatus.RUNNING.value,
                        source="dr-test",
                        execution_id="dr-exec-1",
                        created_at=assessed_at,
                        updated_at=assessed_at,
                        started_at=assessed_at,
                    ),
                    RebuildJobORM(
                        job_id="dr-job-cancel-stale",
                        requested_by="dr-operator",
                        status=RebuildJobStatus.CANCEL_REQUESTED.value,
                        active_worker_id="pre-backup-worker",
                        created_at=assessed_at,
                        updated_at=assessed_at,
                    ),
                    RelationshipEvidenceORM(
                        id="dr-evid-1",
                        source_ref="r1:applicant-notice:dr-001",
                        content_sha256=expected_artifact_digest,
                        media_type="application/json",
                        visibility="internal",
                        custody_id="custody-dr-001",
                        recorded_at=assessed_at,
                    ),
                    RelationshipAssertionORM(
                        id=assertion_id,
                        predicate_id="financial.bond.issuer_reference@1",
                        subject_id="DR_BOND_1",
                        object_id="DR_ISSUER_1",
                        method_id="bond.issuer_id.resolution@1",
                        proposition="DR_BOND_1 issued by DR_ISSUER_1",
                        confidence_status="not_assessed",
                        effective_from=assessed_at,
                        recorded_at=assessed_at,
                    ),
                ]
            )
            session.flush()
            session.add_all(
                [
                    AssertionResourceAuthorityORM(
                        assertion_id=assertion_id,
                        resource_class=RESOURCE_CLASS_SHARED,
                        owner_tenant_id=None,
                        created_at=assessed_at,
                        classified_by="dr-test-fixture",
                        classification_source="dr-shared-publication-qualification",
                    ),
                    EvidenceResourceAuthorityORM(
                        evidence_id="dr-evid-1",
                        resource_class=RESOURCE_CLASS_SHARED,
                        owner_tenant_id=None,
                        created_at=assessed_at,
                        classified_by="dr-test-fixture",
                        classification_source="dr-shared-publication-qualification",
                    ),
                    RelationshipAssertionEvidenceORM(
                        id="dr-ae-1",
                        assertion_id=assertion_id,
                        evidence_id="dr-evid-1",
                        polarity="supporting",
                        recorded_at=assessed_at,
                    ),
                    RelationshipAssertionEventORM(
                        id="dr-evt-1",
                        assertion_id=assertion_id,
                        sequence=1,
                        from_state=None,
                        to_state="Proposed",
                        authority="proposer",
                        actor_id="dr-proposer",
                        rationale="initial proposal",
                        policy_version="grac-v1",
                        recorded_at=assessed_at - timedelta(seconds=10),
                    ),
                    RelationshipAssertionEventORM(
                        id="dr-evt-2",
                        assertion_id=assertion_id,
                        sequence=2,
                        from_state="Proposed",
                        to_state="Accepted",
                        authority="acceptor",
                        actor_id="dr-acceptor",
                        rationale="verified acceptance",
                        policy_version="grac-v1",
                        recorded_at=assessed_at,
                    ),
                ]
            )
            session.flush()
            src_snapshot_hash = compute_repository_snapshot_hash(
                AssetGraphRepository(session), attestation_version="v2"
            )
            proj_snap = assertion_repo.load_projection_source_snapshot()
            latest_revision = project(
                ProjectRequest(
                    assertions=proj_snap.assertions,
                    events=proj_snap.events,
                    evidence=proj_snap.evidence,
                    evidence_links=proj_snap.evidence_links,
                    predicate_registry=load_contract_bundle()[1],
                    purpose="financial_graph_current_view",
                    effective_at=assessed_at,
                    known_at=assessed_at,
                )
            )
            latest_pub = assertion_repo.finalize_projection_publication(
                FinalizeProjectionPublicationRequest(
                    projection=PersistProjectionRequest(
                        revision=latest_revision,
                        revision_id="dr-rev-1",
                        created_at=assessed_at,
                    ),
                    rebuild_job_id="dr-job-1",
                    execution_id="dr-exec-1",
                    node_count=2,
                    edge_count=1,
                    duration_ms=10,
                    published_at=assessed_at,
                    snapshot_sha256=src_snapshot_hash,
                    snapshot_attestation_version="v2",
                    asset_ids=("DR_BOND_1", "DR_ISSUER_1"),
                ),
                pre_success_check=lambda: None,
                pre_commit_check=lambda: None,
            )
            assert (
                ScopedSharedPublicationRepository.qualify_shared_publication(
                    session, latest_pub.publication_id, fail_on_corrupt_metadata=True
                )
                is not None
            )
            assert (
                ScopedSharedPublicationRepository.qualify_shared_publication(
                    session, hist_pub.publication_id, persisted_graph=None, fail_on_corrupt_metadata=True
                )
                is not None
            )
            if outbox_assertion_id is not None:
                _seed_combined_outbox_fixture(
                    session,
                    outbox_assertion_id=outbox_assertion_id,
                    tenant_id=tenant_id,
                    envelope_digest=envelope_digest,
                    assessed_at=assessed_at,
                )
            session.commit()
    finally:
        src_engine.dispose()

    return _SeededDrState(
        assertion_id=assertion_id,
        outbox_assertion_id=outbox_assertion_id,
        tenant_id=tenant_id,
        envelope_digest=envelope_digest,
        src_snapshot_hash=src_snapshot_hash,
        hist_pub_id=hist_pub.publication_id,
        latest_pub_id=latest_pub.publication_id,
    )


def _dump_and_restore_database(
    container_id: str,
    src_url: str,
    dst_url: str,
    src_db: str,
    dst_db: str,
    dump_file: str,
    profile: str,
) -> str:
    """Capture pre-backup catalog digest, run ACL-preserving pg_dump/pg_restore, and assert parity."""
    with contextlib.closing(psycopg2.connect(src_url)) as c_pre, c_pre.cursor() as cur_pre:
        pre_backup_catalog_digest, _ = logical_restore_catalog_digest(cur_pre, profile)

    subprocess.run(
        [
            "docker",
            "exec",
            container_id,
            "pg_dump",
            "-h",
            "127.0.0.1",
            "-U",
            "postgres",
            "-Fc",
            "--no-owner",
            src_db,
            "-f",
            dump_file,
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "docker",
            "exec",
            container_id,
            "pg_restore",
            "-h",
            "127.0.0.1",
            "-U",
            "postgres",
            "--no-owner",
            "--single-transaction",
            "-d",
            dst_db,
            dump_file,
        ],
        check=True,
        capture_output=True,
    )
    with (
        contextlib.closing(psycopg2.connect(src_url)) as c1,
        contextlib.closing(psycopg2.connect(dst_url)) as c2,
        c1.cursor() as cur1,
        c2.cursor() as cur2,
    ):
        matched, src_dig, dst_dig, diffs = verify_logical_restore_parity(cur1, cur2, profile)
        assert matched is True, f"Logical restore catalog drift on {profile}: {diffs} ({src_dig} != {dst_dig})"
    return pre_backup_catalog_digest


def _restore_evidence_artifact(
    evidence_backup_tar: Path,
    artifact_name: str,
    expected_artifact_digest: str,
    tmp_path: Path,
    profile: str,
) -> tuple[Path, str]:
    """Extract backed-up evidence artifact into a fresh directory and verify SHA-256."""
    restored_evidence_dir = tmp_path / f"restored_evidence_{profile}"
    restored_evidence_dir.mkdir(parents=True, exist_ok=True)
    restored_artifact_path = restored_evidence_dir / artifact_name
    with tarfile.open(evidence_backup_tar, "r") as tf:
        extracted = tf.extractfile(artifact_name)
        assert extracted is not None
        restored_artifact_path.write_bytes(extracted.read())
    restored_file_digest = hashlib.sha256(restored_artifact_path.read_bytes()).hexdigest()
    assert restored_file_digest == expected_artifact_digest
    return restored_artifact_path, restored_file_digest


def _verify_restored_grac_records(
    dst_url: str,
    profile: str,
    state: _SeededDrState,
    expected_artifact_digest: str,
    restored_file_digest: str,
) -> None:
    """Verify restored GRAC lifecycle, projections, publications, and combined tenant-private outbox."""
    dst_engine = create_engine_from_url(dst_url)
    try:
        with create_session_factory(dst_engine)() as session:
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            assert (
                compute_repository_snapshot_hash(AssetGraphRepository(session), attestation_version="v2")
                == state.src_snapshot_hash
            )
            restored_evid = session.get(RelationshipEvidenceORM, "dr-evid-1")
            assert restored_evid is not None
            assert restored_evid.content_sha256 == restored_file_digest == expected_artifact_digest
            restored_assertion = session.get(RelationshipAssertionORM, state.assertion_id)
            assert restored_assertion is not None
            assert restored_assertion.predicate_id == "financial.bond.issuer_reference@1"
            restored_events = list(
                session.execute(
                    select(RelationshipAssertionEventORM)
                    .where(RelationshipAssertionEventORM.assertion_id == state.assertion_id)
                    .order_by(RelationshipAssertionEventORM.sequence.asc())
                )
                .scalars()
                .all()
            )
            assert [(e.sequence, e.from_state, e.to_state, e.authority) for e in restored_events] == [
                (1, None, "Proposed", "proposer"),
                (2, "Proposed", "Accepted", "acceptor"),
            ]
            restored_edges = list(
                session.execute(
                    select(RelationshipProjectionEdgeORM).where(RelationshipProjectionEdgeORM.revision_id == "dr-rev-1")
                )
                .scalars()
                .all()
            )
            assert len(restored_edges) == 1
            assert restored_edges[0].assertion_id == restored_assertion.id
            assert (
                ScopedSharedPublicationRepository.qualify_shared_publication(
                    session, state.latest_pub_id, fail_on_corrupt_metadata=True
                )
                is not None
            )
            assert (
                ScopedSharedPublicationRepository.qualify_shared_publication(
                    session, state.hist_pub_id, persisted_graph=None, fail_on_corrupt_metadata=True
                )
                is not None
            )
            assert session.get(RelationshipEvidenceORM, "dr-evid-missing") is None
            if profile == "combined":
                stg_item = session.get(AirlockStagingItemORM, (state.tenant_id, "stg-dr-1"))
                stg_auth = session.get(AirlockStagingAuthorityORM, (state.tenant_id, "stg-dr-1"))
                assert stg_item is not None and stg_auth is not None
                assert stg_item.state == "EMITTED"
                assert stg_item.emitted_assertion_id == state.outbox_assertion_id
                assert stg_item.emitted_event_id == "dr-outbox-evt-1"
                assert stg_item.delivery_key == stg_auth.delivery_key == "deliv-dr-1"
                assert stg_item.envelope_digest_sha256 == stg_auth.envelope_digest_sha256 == state.envelope_digest
    finally:
        dst_engine.dispose()


def _verify_pool_size_one_coherent_snapshot(dst_url: str, base_opts: GracRecoveryOptions) -> None:
    """Verify outer REPEATABLE READ graph collection works with pool_size=1 and max_overflow=0."""
    single_conn_engine = create_engine(dst_url, pool_size=1, max_overflow=0, future=True)
    try:
        grac_reasons: list[str] = []
        grac_summary: dict[str, object] = {}
        _collect_graph_boundary_state(
            single_conn_engine,
            base_opts,
            require_grac_recovery=True,
            grac_reasons=grac_reasons,
            grac_summary=grac_summary,
        )
        assert grac_reasons == [], f"Unexpected pool_size=1 failure: {grac_reasons}"
        assert grac_summary["publication_qualification_verified"] is True
        assert grac_summary["pre_backup_data_evidence_verified"] is True
        assert grac_summary["agc_replay_verified"] is True
    finally:
        single_conn_engine.dispose()


def _reconcile_cancel_requested_and_run_positive_checks(
    dst_url: str,
    coord_url: str,
    profile: str,
    base_opts: GracRecoveryOptions,
) -> None:
    """Verify stale CANCEL_REQUESTED blocks, reconcile -> CANCELLED, then run positive recovery checks."""
    pre_cleanup = evaluate_restore_boundary_skew(
        dst_url, coord_url, require_published_graph=True, require_grac_recovery=True, grac_options=base_opts
    )
    assert pre_cleanup.status == "FAIL"
    assert "post_restore_cancel_requested_jobs_present:1" in pre_cleanup.reasons

    with contextlib.closing(psycopg2.connect(dst_url)) as c_clean, c_clean.cursor() as cur_c:
        c_clean.autocommit = True
        cur_c.execute("""
            UPDATE rebuild_jobs
            SET status = 'cancelled',
                active_worker_id = NULL,
                completed_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE status = 'cancel_requested';
            """)
        cur_c.execute("SELECT status, active_worker_id FROM rebuild_jobs WHERE job_id = 'dr-job-cancel-stale';")
        assert cur_c.fetchone() == ("cancelled", None)

    legacy_only = evaluate_restore_boundary_skew(dst_url, coord_url, require_published_graph=True)
    assert legacy_only.status == "PASS"
    assert legacy_only.verification_scope == "legacy_boundary_skew_only"
    assert legacy_only.legacy_skew_passed is True
    assert legacy_only.synthetic_recovery_qualified is False
    assert legacy_only.hosted_recovery_qualified is False

    _verify_pool_size_one_coherent_snapshot(dst_url, base_opts)

    for url_variant in (
        dst_url,
        dst_url.replace("postgresql://", "postgres://", 1),
        dst_url.replace("postgresql://", "postgresql+psycopg2://", 1),
    ):
        skew = evaluate_restore_boundary_skew(
            url_variant,
            coord_url if url_variant == dst_url or profile != "combined" else url_variant,
            require_published_graph=True,
            require_grac_recovery=True,
            grac_options=base_opts,
        )
        assert skew.status == "PASS", f"Expected PASS on {profile} ({url_variant}), got {skew.reasons}"
        assert skew.hosted_recovery_qualified is False
        assert skew.grac_recovery is not None
        assert skew.grac_recovery["catalog_parity_verified"] is True
        assert skew.grac_recovery["database_authorization_verified"] is True
        assert skew.grac_recovery["pre_backup_data_evidence_verified"] is True
        assert skew.grac_recovery["agc_replay_verified"] is True
        assert skew.grac_recovery["agc_certificate_reissued"] is False
        assert skew.grac_recovery["qualification_tier"] == "synthetic_gate3_rehearsal"
        if profile == "combined":
            assert skew.verification_scope == "synthetic_grac_agc_recovery"
            assert skew.synthetic_recovery_qualified is True
            assert skew.grac_recovery["outbox_staging_verified"] is True
        else:
            assert skew.verification_scope == "synthetic_grac_graph_only_outbox_unqualified"
            assert skew.synthetic_recovery_qualified is False
            assert skew.grac_recovery["outbox_staging_status"] == "unqualified_split_profile"


def _assert_privilege_tamper_control(
    src_url: str,
    dst_url: str,
    coord_url: str,
    profile: str,
    base_opts: GracRecoveryOptions,
) -> None:
    """Verify privilege tampering fails logical-restore parity and database authorization."""
    with contextlib.closing(psycopg2.connect(dst_url)) as c_tamper, c_tamper.cursor() as cur_t:
        c_tamper.autocommit = True
        cur_t.execute("GRANT SELECT ON TABLE public.assets TO PUBLIC;")
    with (
        contextlib.closing(psycopg2.connect(src_url)) as c1,
        contextlib.closing(psycopg2.connect(dst_url)) as c2,
        c1.cursor() as cur1,
        c2.cursor() as cur2,
    ):
        matched_after, _, _, diffs_after = verify_logical_restore_parity(cur1, cur2, profile)
        assert matched_after is False
        assert "tables" in diffs_after or "privileges" in diffs_after
    tampered_priv = evaluate_restore_boundary_skew(
        dst_url,
        coord_url,
        require_published_graph=True,
        require_grac_recovery=True,
        grac_options=replace(base_opts, source_graph_url=src_url),
    )
    assert tampered_priv.status == "FAIL"
    assert "grac_catalog_digest_mismatch" in tampered_priv.reasons
    assert any(r.startswith("grac_catalog_parity_mismatch") for r in tampered_priv.reasons)
    assert any(r.startswith("grac_database_authorization_failed") for r in tampered_priv.reasons)


def _build_dr_recovery_options(
    *,
    profile: str,
    dst_url: str,
    tmp_path: Path,
    state: _SeededDrState,
    pre_backup_catalog_digest: str,
    expected_artifact_digest: str,
    agc_root: Path,
    restored_artifact_path: Path,
    preserved_lock: bytes,
    preserved_cert: bytes,
) -> tuple[str, GracRecoveryOptions]:
    """Build coordination URL and complete GracRecoveryOptions for the target DR profile."""
    coord_url = dst_url
    if profile != "combined":
        from src.data.database import init_db

        coord_url = f"sqlite:///{tmp_path / f'coord_{profile}.db'}"
        c_eng = create_engine_from_url(coord_url)
        try:
            init_db(c_eng)
        finally:
            c_eng.dispose()

    expected_counts: dict[str, int] = {
        "assets": 2,
        "assertions": 2 if profile == "combined" else 1,
        "assertion_events": 3 if profile == "combined" else 2,
        "evidence": 2 if profile == "combined" else 1,
        "assertion_evidence_links": 2 if profile == "combined" else 1,
        "projection_revisions": 2,
        "projection_edges": 1,
        "projection_publications": 2,
    }
    assertion_ids = [state.assertion_id]
    evidence_digests = {"dr-evid-1": expected_artifact_digest}
    if state.outbox_assertion_id is not None:
        expected_counts["airlock_staging_items"] = 1
        assertion_ids.append(state.outbox_assertion_id)
        evidence_digests["dr-outbox-evid-1"] = state.envelope_digest

    opts = GracRecoveryOptions(
        profile=profile,
        expected_catalog_digest=pre_backup_catalog_digest,
        expected_data_evidence={
            "snapshot_attestation_sha256": state.src_snapshot_hash,
            "counts": expected_counts,
            "assertion_ids": assertion_ids,
            "evidence_digests": evidence_digests,
        },
        agc_root=agc_root,
        agc_evidence_file=restored_artifact_path,
        agc_evidence_id="dr-evid-1",
        agc_snapshot_evidence_ids=("fin-evidence-001-a", "fin-evidence-001-b"),
        expected_agc_lock_sha256=hashlib.sha256(preserved_lock).hexdigest(),
        expected_agc_cert_sha256=hashlib.sha256(preserved_cert).hexdigest(),
        expected_agc_verifier_sha256=compute_agc_verifier_tree_sha256(agc_root),
        agc_python=os.getenv("FARDB_R1_AGC_PYTHON", "").strip() or sys.executable,
    )
    return coord_url, opts


@pytest.mark.parametrize("profile", ["graph", "combined"])
def test_disposable_postgres_logical_restore_and_grac_agc_evidence_recovery(profile: str, tmp_path: Path) -> None:
    """Real disposable PG 15/16 DR test: pre-backup GRAC lifecycle + preserved AGC cert -> restore -> verify."""
    container_id = os.getenv("FARDB_OBJ12_PG_CONTAINER", "").strip()
    pg_port = os.getenv("FARDB_OBJ12_PG_PORT", "").strip()
    opt_in = os.getenv("FARDB_OBJ12_DISPOSABLE_PG_OPT_IN", "").strip().lower() in {"1", "true", "yes"}
    if not (container_id and pg_port and opt_in):
        pytest.skip("Set FARDB_OBJ12_PG_CONTAINER, FARDB_OBJ12_PG_PORT, and FARDB_OBJ12_DISPOSABLE_PG_OPT_IN=1")

    _verify_disposable_postgres_target(container_id, pg_port)
    src_db, dst_db, dump_file, src_url, dst_url = _prepare_disposable_databases(container_id, pg_port, profile)
    assessed_at = datetime(2040, 1, 15, tzinfo=UTC)

    expected_artifact_digest, evidence_backup_tar, agc_root, artifact_name, preserved_lock, preserved_cert = (
        _prepare_pre_backup_evidence_and_agc(profile, tmp_path, assessed_at)
    )
    state = _seed_pre_backup_grac_state(src_url, profile, assessed_at, expected_artifact_digest)
    pre_backup_catalog_digest = _dump_and_restore_database(
        container_id, src_url, dst_url, src_db, dst_db, dump_file, profile
    )
    restored_artifact_path, restored_file_digest = _restore_evidence_artifact(
        evidence_backup_tar, artifact_name, expected_artifact_digest, tmp_path, profile
    )
    _verify_restored_grac_records(dst_url, profile, state, expected_artifact_digest, restored_file_digest)

    verified = _verify_against_preserved_agc_certificate(
        agc_root=agc_root,
        presented_digest=restored_file_digest,
        orig_lock_bytes=preserved_lock,
        orig_cert_bytes=preserved_cert,
    )
    assert verified.returncode == 0 and verified.stdout.startswith("PASS sha256:"), verified.stdout + verified.stderr
    rejected = _verify_against_preserved_agc_certificate(
        agc_root=agc_root,
        presented_digest=hashlib.sha256(b"tampered-restored-evidence").hexdigest(),
        orig_lock_bytes=preserved_lock,
        orig_cert_bytes=preserved_cert,
    )
    assert rejected.returncode != 0 and "input_hash_mismatch" in (rejected.stdout + rejected.stderr)

    coord_url, base_opts = _build_dr_recovery_options(
        profile=profile,
        dst_url=dst_url,
        tmp_path=tmp_path,
        state=state,
        pre_backup_catalog_digest=pre_backup_catalog_digest,
        expected_artifact_digest=expected_artifact_digest,
        agc_root=agc_root,
        restored_artifact_path=restored_artifact_path,
        preserved_lock=preserved_lock,
        preserved_cert=preserved_cert,
    )

    _reconcile_cancel_requested_and_run_positive_checks(dst_url, coord_url, profile, base_opts)
    _assert_grac_recovery_negative_controls(
        dst_url=dst_url,
        src_url=src_url,
        coord_url=coord_url,
        profile=profile,
        base_opts=base_opts,
        tmp_path=tmp_path,
        tenant_id=state.tenant_id,
        shared_assertion_id=state.assertion_id,
        outbox_assertion_id=state.outbox_assertion_id,
    )
    _assert_privilege_tamper_control(src_url, dst_url, coord_url, profile, base_opts)


def _assert_baseline_and_manifest_negative_controls(
    dst_url: str,
    src_url: str,
    coord_url: str,
    base_opts: GracRecoveryOptions,
) -> None:
    """Assert alias self-comparison, conflicting digests, and incomplete/malformed manifest rejection."""
    alias_self = evaluate_restore_boundary_skew(
        dst_url,
        coord_url,
        require_published_graph=True,
        require_grac_recovery=True,
        grac_options=replace(base_opts, source_graph_url=dst_url.replace("127.0.0.1", "localhost", 1)),
    )
    assert alias_self.status == "FAIL"
    assert "grac_catalog_source_matches_restored_target" in alias_self.reasons

    conflict = evaluate_restore_boundary_skew(
        dst_url,
        coord_url,
        require_published_graph=True,
        require_grac_recovery=True,
        grac_options=replace(base_opts, source_graph_url=src_url, expected_catalog_digest="0" * 64),
    )
    assert conflict.status == "FAIL"
    assert "grac_catalog_digest_mismatch" in conflict.reasons
    assert "grac_catalog_baseline_conflict" in conflict.reasons

    # Missing independently retained pre-backup catalog digest MUST fail even when a valid distinct source URL is given.
    missing_retained_dig = evaluate_restore_boundary_skew(
        dst_url,
        coord_url,
        require_published_graph=True,
        require_grac_recovery=True,
        grac_options=replace(base_opts, source_graph_url=src_url, expected_catalog_digest=None),
    )
    assert missing_retained_dig.status == "FAIL"
    assert "grac_catalog_baseline_missing" in missing_retained_dig.reasons

    no_data_ev = evaluate_restore_boundary_skew(
        dst_url,
        coord_url,
        require_published_graph=True,
        require_grac_recovery=True,
        grac_options=replace(base_opts, expected_data_evidence=None),
    )
    assert no_data_ev.status == "FAIL"
    assert "missing_pre_backup_data_evidence" in no_data_ev.reasons

    assert base_opts.expected_data_evidence is not None
    # Partial counts dict (missing required key) -> FAIL closed.
    partial_counts = dict(base_opts.expected_data_evidence)
    partial_counts["counts"] = {k: v for k, v in base_opts.expected_data_evidence["counts"].items() if k != "evidence"}
    bad_partial = evaluate_restore_boundary_skew(
        dst_url,
        coord_url,
        require_published_graph=True,
        require_grac_recovery=True,
        grac_options=replace(base_opts, expected_data_evidence=partial_counts),
    )
    assert bad_partial.status == "FAIL"
    assert "grac_pre_backup_manifest_incomplete" in bad_partial.reasons

    # Omitted assertion_ids / evidence_digests -> FAIL closed.
    no_ids = {k: v for k, v in base_opts.expected_data_evidence.items() if k != "assertion_ids"}
    bad_no_ids = evaluate_restore_boundary_skew(
        dst_url,
        coord_url,
        require_published_graph=True,
        require_grac_recovery=True,
        grac_options=replace(base_opts, expected_data_evidence=no_ids),
    )
    assert bad_no_ids.status == "FAIL"
    assert "grac_pre_backup_manifest_malformed" in bad_no_ids.reasons

    wrong_counts = dict(base_opts.expected_data_evidence)
    wrong_counts["counts"] = {**base_opts.expected_data_evidence["counts"], "assertions": 99}
    wrong_counts["assertion_ids"] = [f"a-{i}" for i in range(99)]
    bad_counts = evaluate_restore_boundary_skew(
        dst_url,
        coord_url,
        require_published_graph=True,
        require_grac_recovery=True,
        grac_options=replace(base_opts, expected_data_evidence=wrong_counts),
    )
    assert bad_counts.status == "FAIL"
    assert "grac_pre_backup_count_mismatch:assertions" in bad_counts.reasons

    # Duplicate normalized evidence IDs ('dr-evid-1' vs ' dr-evid-1') -> FAIL closed.
    dup_evid = dict(base_opts.expected_data_evidence)
    dig = next(iter(base_opts.expected_data_evidence["evidence_digests"].values()))
    dup_evid["counts"] = {**base_opts.expected_data_evidence["counts"], "evidence": 2}
    dup_evid["evidence_digests"] = {"dr-evid-1": dig, " dr-evid-1": dig}
    bad_dup = evaluate_restore_boundary_skew(
        dst_url,
        coord_url,
        require_published_graph=True,
        require_grac_recovery=True,
        grac_options=replace(base_opts, expected_data_evidence=dup_evid),
    )
    assert bad_dup.status == "FAIL"
    assert "grac_pre_backup_manifest_malformed" in bad_dup.reasons


def _assert_publication_and_boundary_schema_negative_controls(
    dst_url: str,
    coord_url: str,
    base_opts: GracRecoveryOptions,
) -> None:
    """Assert publication attestation (status/execution_id/version/digest) and per-boundary schema override."""
    # Boundary-specific exposed schema override catches an unprotected table in a non-public schema.
    with contextlib.closing(psycopg2.connect(dst_url)) as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("CREATE SCHEMA IF NOT EXISTS dr_boundary_api;")
            cur.execute("CREATE TABLE IF NOT EXISTS dr_boundary_api.exposed_probe (id INT PRIMARY KEY);")
    prev_override = os.environ.get("FARDB_EXPOSED_DATABASE_SCHEMAS_ASSET_GRAPH")
    os.environ["FARDB_EXPOSED_DATABASE_SCHEMAS_ASSET_GRAPH"] = "public,dr_boundary_api"
    try:
        bad_schema = evaluate_restore_boundary_skew(
            dst_url, coord_url, require_published_graph=True, require_grac_recovery=True, grac_options=base_opts
        )
        assert bad_schema.status == "FAIL"
        assert any(r.startswith("grac_database_authorization_failed") for r in bad_schema.reasons)
    finally:
        if prev_override is None:
            os.environ.pop("FARDB_EXPOSED_DATABASE_SCHEMAS_ASSET_GRAPH", None)
        else:
            os.environ["FARDB_EXPOSED_DATABASE_SCHEMAS_ASSET_GRAPH"] = prev_override
        with contextlib.closing(psycopg2.connect(dst_url)) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("DROP SCHEMA IF EXISTS dr_boundary_api CASCADE;")

    # Mutate rebuild_jobs.snapshot_sha256 / snapshot_attestation_version (restore in finally) -> FAIL closed.
    with contextlib.closing(psycopg2.connect(dst_url)) as conn, conn.cursor() as cur:
        conn.autocommit = True
        cur.execute("SELECT snapshot_sha256, snapshot_attestation_version FROM rebuild_jobs WHERE job_id = 'dr-job-1';")
        orig_job_snap, orig_job_ver = cur.fetchone()
    try:
        with contextlib.closing(psycopg2.connect(dst_url)) as conn, conn.cursor() as cur:
            conn.autocommit = True
            cur.execute("UPDATE rebuild_jobs SET snapshot_sha256 = repeat('0', 64) WHERE job_id = 'dr-job-1';")
        bad_job_hash = evaluate_restore_boundary_skew(
            dst_url, coord_url, require_published_graph=True, require_grac_recovery=True, grac_options=base_opts
        )
        assert bad_job_hash.status == "FAIL"
        assert "grac_publication_qualification_failed" in bad_job_hash.reasons

        with contextlib.closing(psycopg2.connect(dst_url)) as conn, conn.cursor() as cur:
            conn.autocommit = True
            cur.execute(
                "UPDATE rebuild_jobs SET snapshot_sha256 = %s, snapshot_attestation_version = 'v1' "
                "WHERE job_id = 'dr-job-1';",
                (orig_job_snap,),
            )
        bad_job_ver = evaluate_restore_boundary_skew(
            dst_url, coord_url, require_published_graph=True, require_grac_recovery=True, grac_options=base_opts
        )
        assert bad_job_ver.status == "FAIL"
        assert "grac_publication_qualification_failed" in bad_job_ver.reasons
    finally:
        with contextlib.closing(psycopg2.connect(dst_url)) as conn, conn.cursor() as cur:
            conn.autocommit = True
            cur.execute(
                "UPDATE rebuild_jobs SET snapshot_sha256 = %s, snapshot_attestation_version = %s "
                "WHERE job_id = 'dr-job-1';",
                (orig_job_snap, orig_job_ver),
            )

    # Append-only forged v2 publication WITHOUT publication_asset_membership seal -> FAIL closed.
    with contextlib.closing(psycopg2.connect(dst_url)) as conn, conn.cursor() as cur:
        conn.autocommit = True
        cur.execute(
            """
            INSERT INTO rebuild_jobs
                (job_id, requested_by, status, source, execution_id, node_count, edge_count,
                 snapshot_sha256, snapshot_attestation_version, created_at, updated_at, completed_at)
            VALUES
                ('dr-job-no-seal', 'dr-operator', 'succeeded', 'dr-test', 'dr-exec-no-seal', 2, 1,
                 %s, 'v2', '2040-01-16T00:00:00Z', '2040-01-16T00:00:00Z', '2040-01-16T00:00:00Z');
            INSERT INTO relationship_projection_publications
                (id, revision_id, rebuild_job_id, published_at, execution_id, snapshot_sha256, snapshot_attestation_version)
            VALUES
                ('dr-pub-no-seal', 'dr-rev-1', 'dr-job-no-seal', '2040-01-16T00:00:00Z',
                 'dr-exec-no-seal', %s, 'v2');
            """,
            (orig_job_snap, orig_job_snap),
        )
    bad_no_seal = evaluate_restore_boundary_skew(
        dst_url, coord_url, require_published_graph=True, require_grac_recovery=True, grac_options=base_opts
    )
    assert bad_no_seal.status == "FAIL"
    assert "grac_publication_qualification_failed" in bad_no_seal.reasons

    # Append-only forged publication with unsupported attestation version -> FAIL closed.
    with contextlib.closing(psycopg2.connect(dst_url)) as conn, conn.cursor() as cur:
        conn.autocommit = True
        cur.execute("""
            INSERT INTO relationship_projection_publications
                (id, revision_id, rebuild_job_id, published_at, execution_id, snapshot_sha256, snapshot_attestation_version)
            VALUES
                ('dr-pub-forged', 'dr-rev-1', 'dr-job-cancel-stale', '2040-01-17T00:00:00Z',
                 'forged-exec', repeat('0', 64), 'v99');
            """)
    bad_pub = evaluate_restore_boundary_skew(
        dst_url, coord_url, require_published_graph=True, require_grac_recovery=True, grac_options=base_opts
    )
    assert bad_pub.status == "FAIL"
    assert "grac_publication_attestation_version_unsupported" in bad_pub.reasons


def _assert_agc_and_outbox_negative_controls(
    dst_url: str,
    coord_url: str,
    profile: str,
    base_opts: GracRecoveryOptions,
    tmp_path: Path,
    tenant_id: str,
    shared_assertion_id: str,
    outbox_assertion_id: str | None,
) -> None:
    """Assert fail-closed AGC hash/slot/verifier identity checks and combined outbox ownership/actor checks."""
    bad_cert = evaluate_restore_boundary_skew(
        dst_url,
        coord_url,
        require_published_graph=True,
        require_grac_recovery=True,
        grac_options=replace(base_opts, expected_agc_cert_sha256="f" * 64),
    )
    assert bad_cert.status == "FAIL"
    assert "agc_cert_hash_mismatch" in bad_cert.reasons

    bad_slot = evaluate_restore_boundary_skew(
        dst_url,
        coord_url,
        require_published_graph=True,
        require_grac_recovery=True,
        grac_options=replace(base_opts, agc_snapshot_evidence_ids=("nonexistent-slot",)),
    )
    assert bad_slot.status == "FAIL"
    assert "agc_snapshot_target_slot_missing" in bad_slot.reasons

    assert base_opts.agc_root is not None
    fake_agc = tmp_path / f"fake_agc_{profile}"
    shutil.copytree(base_opts.agc_root, fake_agc)
    (fake_agc / "verifier" / "__main__.py").write_text('print("PASS sha256:fake")\n', encoding="utf-8")
    fake_verifier = evaluate_restore_boundary_skew(
        dst_url,
        coord_url,
        require_published_graph=True,
        require_grac_recovery=True,
        grac_options=replace(base_opts, agc_root=fake_agc),
    )
    assert fake_verifier.status == "FAIL"
    assert "agc_verifier_hash_mismatch" in fake_verifier.reasons

    if profile == "combined" and outbox_assertion_id is not None:
        # 1. Shared assertion is NOT a valid emitted outbox acknowledgement (must be tenant-private).
        with contextlib.closing(psycopg2.connect(dst_url)) as conn, conn.cursor() as cur:
            conn.autocommit = True
            cur.execute(
                "UPDATE airlock_staging_items SET emitted_assertion_id = %s, emitted_event_id = 'dr-evt-1' "
                "WHERE tenant_id = %s AND staging_id = 'stg-dr-1';",
                (shared_assertion_id, tenant_id),
            )
        try:
            bad_shared_outbox = evaluate_restore_boundary_skew(
                dst_url, coord_url, require_published_graph=True, require_grac_recovery=True, grac_options=base_opts
            )
            assert bad_shared_outbox.status == "FAIL"
            assert "grac_airlock_emitted_invalid_proposal_link:1" in bad_shared_outbox.reasons
        finally:
            with contextlib.closing(psycopg2.connect(dst_url)) as conn, conn.cursor() as cur:
                conn.autocommit = True
                cur.execute(
                    "UPDATE airlock_staging_items SET emitted_assertion_id = %s, emitted_event_id = 'dr-outbox-evt-1' "
                    "WHERE tenant_id = %s AND staging_id = 'stg-dr-1';",
                    (outbox_assertion_id, tenant_id),
                )

        # 2. Mismatched actor_id between staging item and initial Proposed event (append-only insert respecting trigger).
        with contextlib.closing(psycopg2.connect(dst_url)) as conn, conn.cursor() as cur:
            conn.autocommit = True
            cur.execute(
                """
                INSERT INTO airlock_staging_items
                    (tenant_id, staging_id, delivery_key, state, envelope_digest_sha256, raw_packet_sha256,
                     source_id, actor_id, reviewer_id, payload_metadata_json, emitted_assertion_id, emitted_event_id,
                     emitted_at, created_at, updated_at)
                SELECT tenant_id, 'stg-dr-bad-actor', 'deliv-dr-bad-actor', state, envelope_digest_sha256,
                       raw_packet_sha256, source_id, 'other-actor', reviewer_id, payload_metadata_json,
                       emitted_assertion_id, emitted_event_id, emitted_at, created_at, updated_at
                FROM airlock_staging_items
                WHERE tenant_id = %s AND staging_id = 'stg-dr-1';
                INSERT INTO airlock_staging_authority
                    (tenant_id, staging_id, delivery_key, envelope_digest_sha256, registry_principal_id,
                     grant_id, custody_sequence, custody_digest, created_at)
                SELECT tenant_id, 'stg-dr-bad-actor', 'deliv-dr-bad-actor', envelope_digest_sha256,
                       registry_principal_id, grant_id, custody_sequence, custody_digest, created_at
                FROM airlock_staging_authority
                WHERE tenant_id = %s AND staging_id = 'stg-dr-1';
                """,
                (tenant_id, tenant_id),
            )
        bad_actor_outbox = evaluate_restore_boundary_skew(
            dst_url, coord_url, require_published_graph=True, require_grac_recovery=True, grac_options=base_opts
        )
        assert bad_actor_outbox.status == "FAIL"
        assert "grac_airlock_emitted_invalid_proposal_link:1" in bad_actor_outbox.reasons

        # 3. Same-tenant, same-actor tenant-private assertion with WRONG deterministic assertion ID -> FAIL closed.
        wrong_det_id = "00000000-0000-8000-8000-000000000099"
        with contextlib.closing(psycopg2.connect(dst_url)) as conn, conn.cursor() as cur:
            conn.autocommit = True
            cur.execute(
                """
                INSERT INTO relationship_assertions
                    (id, predicate_id, subject_id, object_id, method_id, proposition,
                     confidence_status, effective_from, recorded_at)
                VALUES
                    (%s, 'financial.bond.issuer_reference@1', 'DR_BOND_1', 'DR_ISSUER_1',
                     'bond.issuer_id.resolution@1', 'Wrong deterministic ID test',
                     'not_assessed', '2040-01-15T00:00:00Z', '2040-01-15T00:00:00Z');
                INSERT INTO assertion_resource_authority
                    (assertion_id, resource_class, owner_tenant_id, created_at, classified_by, classification_source)
                VALUES
                    (%s, 'tenant_private', %s, '2040-01-15T00:00:00Z', 'dr-test-fixture', 'dr-wrong-det-id');
                INSERT INTO relationship_assertion_events
                    (id, assertion_id, sequence, from_state, to_state, authority, actor_id,
                     rationale, policy_version, recorded_at)
                VALUES
                    ('dr-outbox-evt-wrong-det', %s, 1, NULL, 'Proposed', 'proposer', 'dr-proposer',
                     'wrong deterministic id', 'grac-v1', '2040-01-15T00:00:00Z');
                INSERT INTO airlock_staging_items
                    (tenant_id, staging_id, delivery_key, state, envelope_digest_sha256, raw_packet_sha256,
                     source_id, actor_id, reviewer_id, payload_metadata_json, emitted_assertion_id, emitted_event_id,
                     emitted_at, created_at, updated_at)
                SELECT tenant_id, 'stg-dr-wrong-det', 'deliv-dr-wrong-det', state, envelope_digest_sha256,
                       raw_packet_sha256, source_id, 'dr-proposer', reviewer_id, payload_metadata_json,
                       %s, 'dr-outbox-evt-wrong-det', emitted_at, created_at, updated_at
                FROM airlock_staging_items
                WHERE tenant_id = %s AND staging_id = 'stg-dr-1';
                INSERT INTO airlock_staging_authority
                    (tenant_id, staging_id, delivery_key, envelope_digest_sha256, registry_principal_id,
                     grant_id, custody_sequence, custody_digest, created_at)
                SELECT tenant_id, 'stg-dr-wrong-det', 'deliv-dr-wrong-det', envelope_digest_sha256,
                       registry_principal_id, grant_id, custody_sequence, custody_digest, created_at
                FROM airlock_staging_authority
                WHERE tenant_id = %s AND staging_id = 'stg-dr-1';
                """,
                (wrong_det_id, wrong_det_id, tenant_id, wrong_det_id, wrong_det_id, tenant_id, tenant_id),
            )
        bad_det_outbox = evaluate_restore_boundary_skew(
            dst_url, coord_url, require_published_graph=True, require_grac_recovery=True, grac_options=base_opts
        )
        assert bad_det_outbox.status == "FAIL"
        assert any(r.startswith("grac_airlock_emitted_assertion_id_mismatch:") for r in bad_det_outbox.reasons)

        # 4. Emitted tenant-private assertion linked to shared evidence (wrong evidence authority) -> FAIL closed.
        with contextlib.closing(psycopg2.connect(dst_url)) as conn, conn.cursor() as cur:
            conn.autocommit = True
            cur.execute(
                """
                INSERT INTO relationship_assertion_evidence
                    (id, assertion_id, evidence_id, polarity, recorded_at)
                VALUES
                    ('dr-outbox-ae-shared-bad', %s, 'dr-evid-1', 'supporting', '2040-01-15T00:00:00Z');
                """,
                (outbox_assertion_id,),
            )
        bad_evid_auth = evaluate_restore_boundary_skew(
            dst_url, coord_url, require_published_graph=True, require_grac_recovery=True, grac_options=base_opts
        )
        assert bad_evid_auth.status == "FAIL"
        assert any(r.startswith("grac_airlock_emitted_invalid_evidence_authority:") for r in bad_evid_auth.reasons)

    # Post-publication broken assertion event sequence (after latest publication known_at) -> FAIL closed.
    with contextlib.closing(psycopg2.connect(dst_url)) as conn, conn.cursor() as cur:
        conn.autocommit = True
        cur.execute(
            """
            INSERT INTO relationship_assertion_events
                (id, assertion_id, sequence, from_state, to_state, authority, actor_id,
                 rationale, policy_version, recorded_at)
            VALUES
                ('dr-evt-postpub-gap', %s, 5, 'Accepted', 'Disputed', 'challenger', 'dr-challenger',
                 'broken sequence gap after publication', 'grac-v1', '2040-01-20T00:00:00Z');
            """,
            (shared_assertion_id,),
        )
    bad_postpub_seq = evaluate_restore_boundary_skew(
        dst_url, coord_url, require_published_graph=True, require_grac_recovery=True, grac_options=base_opts
    )
    assert bad_postpub_seq.status == "FAIL"
    assert any(r.startswith("grac_assertion_lifecycle_invalid:") for r in bad_postpub_seq.reasons)


def _assert_grac_recovery_negative_controls(
    *,
    dst_url: str,
    src_url: str,
    coord_url: str,
    profile: str,
    base_opts: GracRecoveryOptions,
    tmp_path: Path,
    tenant_id: str,
    shared_assertion_id: str,
    outbox_assertion_id: str | None,
) -> None:
    """Run all focused fail-closed negative control groups for GRAC/AGC recovery."""
    _assert_baseline_and_manifest_negative_controls(dst_url, src_url, coord_url, base_opts)
    _assert_agc_and_outbox_negative_controls(
        dst_url, coord_url, profile, base_opts, tmp_path, tenant_id, shared_assertion_id, outbox_assertion_id
    )
    _assert_publication_and_boundary_schema_negative_controls(dst_url, coord_url, base_opts)
