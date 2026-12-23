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
from datetime import datetime, timezone
from pathlib import Path

import psycopg2
import pytest
from sqlalchemy import select

from scripts.check_restore_boundary_skew import evaluate_restore_boundary_skew
from scripts.postgresql_drift import (
    canonicalize_check_constraint_roundtrip,
    normalize_logical_restore_catalog,
    verify_logical_restore_parity,
)
from scripts.postgresql_ledger import load_and_validate_manifest
from src.data.database import create_engine_from_url, create_session_factory
from src.data.db_models import AssetORM, RebuildJobORM, RebuildJobStatus
from src.data.relationship_assertion_db_models import (
    RelationshipAssertionEventORM,
    RelationshipAssertionEvidenceORM,
    RelationshipAssertionORM,
    RelationshipEvidenceORM,
    RelationshipProjectionEdgeORM,
    RelationshipProjectionPublicationORM,
    RelationshipProjectionRevisionORM,
)
from src.data.repository import AssetGraphRepository
from src.ingestion.staging_models import AirlockStagingAuthorityORM, AirlockStagingItemORM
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


@pytest.mark.parametrize("profile", ["graph", "combined"])
def test_disposable_postgres_logical_restore_and_grac_agc_evidence_recovery(profile: str, tmp_path: Path) -> None:
    """Real disposable PG 15/16 DR test: pre-backup GRAC lifecycle + preserved AGC cert -> restore -> verify."""
    container_id = os.getenv("FARDB_OBJ12_PG_CONTAINER", "").strip()
    pg_port = os.getenv("FARDB_OBJ12_PG_PORT", "").strip()
    opt_in = os.getenv("FARDB_OBJ12_DISPOSABLE_PG_OPT_IN", "").strip().lower() in {"1", "true", "yes"}
    if not (container_id and pg_port and opt_in):
        pytest.skip("Set FARDB_OBJ12_PG_CONTAINER, FARDB_OBJ12_PG_PORT, and FARDB_OBJ12_DISPOSABLE_PG_OPT_IN=1")

    # 0. Explicitly verify disposable container and loopback identity before any destructive setup.
    _verify_disposable_postgres_target(container_id, pg_port)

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

    manifest = load_and_validate_manifest()
    migrations = manifest.migrations_for_profile(profile)
    with contextlib.closing(psycopg2.connect(src_url)) as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            for migration in migrations:
                cur.execute(migration.path.read_text(encoding="utf-8"))

    # 1. Produce pre-backup GRAC evidence artifact, archive it, and issue+preserve AGC cert BEFORE backup.
    assessed_at = datetime(2040, 1, 15, tzinfo=UTC)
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

    # Archive evidence bytes for separate backup/restore verification, then remove original source file.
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

    # 2. Seed actual pre-backup GRAC assertion lifecycle, projection, publication, and (on combined) outbox/staging.
    assertion_id = "00000000-0000-8000-8000-000000000001"
    tenant_id = "tid_" + ("1" * 32)
    principal_id = "a" * 32
    grant_id = "b" * 32
    envelope_digest = hashlib.sha256(b'{"subj":"DR_BOND_1","issr":"DR_ISSUER_1"}').hexdigest()
    src_engine = create_engine_from_url(src_url)
    try:
        with create_session_factory(src_engine)() as session:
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
                        job_id="dr-job-1",
                        requested_by="dr-operator",
                        status=RebuildJobStatus.SUCCEEDED.value,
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
                        predicate_id="bond_issuer",
                        subject_id="DR_BOND_1",
                        object_id="DR_ISSUER_1",
                        method_id="manual_curation",
                        proposition="DR_BOND_1 issued by DR_ISSUER_1",
                        confidence_status="not_assessed",
                        effective_from=assessed_at,
                        recorded_at=assessed_at,
                    ),
                    RelationshipProjectionRevisionORM(
                        id="dr-rev-1",
                        purpose="governed_graph",
                        effective_at=assessed_at,
                        known_at=assessed_at,
                        contract_version="grac-v1",
                        projector_version="1.0.0",
                        edge_set_hash=hashlib.sha256(b"dr-edges-1").hexdigest(),
                        projection_hash=hashlib.sha256(b"dr-proj-1").hexdigest(),
                        governed_scopes="platform_shared",
                        created_at=assessed_at,
                    ),
                ]
            )
            session.flush()
            session.add_all(
                [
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
                        recorded_at=assessed_at,
                    ),
                    RelationshipAssertionEventORM(
                        id="dr-evt-2",
                        assertion_id=assertion_id,
                        sequence=2,
                        from_state="Proposed",
                        to_state="Accepted",
                        authority="determiner",
                        actor_id="dr-determiner",
                        rationale="verified acceptance",
                        policy_version="grac-v1",
                        recorded_at=assessed_at,
                    ),
                    RelationshipProjectionEdgeORM(
                        id="dr-edge-1",
                        revision_id="dr-rev-1",
                        source_id="DR_BOND_1",
                        target_id="DR_ISSUER_1",
                        edge_type="corporate_link",
                        strength="1.0",
                        direction="subject_to_object",
                        assertion_id=assertion_id,
                    ),
                    RelationshipProjectionPublicationORM(
                        id="dr-pub-1",
                        revision_id="dr-rev-1",
                        rebuild_job_id="dr-job-1",
                        published_at=assessed_at,
                        snapshot_attestation_version="v2",
                    ),
                ]
            )
            if profile == "combined":
                session.add(
                    AirlockStagingItemORM(
                        tenant_id=tenant_id,
                        staging_id="stg-dr-1",
                        delivery_key="deliv-dr-1",
                        state="EMITTED",
                        envelope_digest_sha256=envelope_digest,
                        raw_packet_sha256=envelope_digest,
                        source_id="rest_api",
                        actor_id="dr-proposer",
                        payload_metadata_json=json.dumps({"correlation_id": assertion_id}),
                        emitted_assertion_id=assertion_id,
                        emitted_event_id="dr-evt-1",
                        emitted_at=assessed_at,
                        created_at=assessed_at,
                        updated_at=assessed_at,
                    )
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
            session.commit()
            src_snapshot_hash = compute_repository_snapshot_hash(AssetGraphRepository(session))
    finally:
        src_engine.dispose()

    # 3. Backup (pg_dump -Fc) and restore (pg_restore) into separate target dst_db.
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
            src_db,
            "-f",
            dump_file,
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["docker", "exec", container_id, "pg_restore", "-h", "127.0.0.1", "-U", "postgres", "-d", dst_db, dump_file],
        check=True,
        capture_output=True,
    )

    # 4. Verify exact logical-restore catalog parity on graph and combined.
    with contextlib.closing(psycopg2.connect(src_url)) as c1, contextlib.closing(psycopg2.connect(dst_url)) as c2:
        with c1.cursor() as cur1, c2.cursor() as cur2:
            matched, src_dig, dst_dig, diffs = verify_logical_restore_parity(cur1, cur2, profile)
            assert matched is True, f"Logical restore catalog drift on {profile}: {diffs} ({src_dig} != {dst_dig})"

    # Restore evidence artifact bytes into a separate target directory and recompute SHA-256 from restored bytes.
    restored_evidence_dir = tmp_path / f"restored_evidence_{profile}"
    restored_evidence_dir.mkdir(parents=True, exist_ok=True)
    restored_artifact_path = restored_evidence_dir / artifact_path.name
    with tarfile.open(evidence_backup_tar, "r") as tf:
        extracted = tf.extractfile(artifact_path.name)
        assert extracted is not None
        restored_artifact_path.write_bytes(extracted.read())
    restored_file_digest = hashlib.sha256(restored_artifact_path.read_bytes()).hexdigest()
    assert restored_file_digest == expected_artifact_digest

    # 5. Verify restored GRAC lifecycle, projection, outbox/staging, and ORIGINAL preserved AGC certificate (no reissue).
    dst_engine = create_engine_from_url(dst_url)
    try:
        with create_session_factory(dst_engine)() as session:
            assert compute_repository_snapshot_hash(AssetGraphRepository(session)) == src_snapshot_hash
            restored_evid = session.get(RelationshipEvidenceORM, "dr-evid-1")
            assert restored_evid is not None
            restored_digest = restored_evid.content_sha256
            assert restored_digest == restored_file_digest == expected_artifact_digest
            restored_assertion = session.get(RelationshipAssertionORM, assertion_id)
            assert restored_assertion is not None
            assert restored_assertion.predicate_id == "bond_issuer"
            assert restored_assertion.subject_id == "DR_BOND_1"
            assert restored_assertion.object_id == "DR_ISSUER_1"
            restored_events = list(
                session.execute(
                    select(RelationshipAssertionEventORM)
                    .where(RelationshipAssertionEventORM.assertion_id == assertion_id)
                    .order_by(RelationshipAssertionEventORM.sequence.asc())
                )
                .scalars()
                .all()
            )
            assert [(e.sequence, e.from_state, e.to_state, e.authority) for e in restored_events] == [
                (1, None, "Proposed", "proposer"),
                (2, "Proposed", "Accepted", "determiner"),
            ]
            restored_rev = session.get(RelationshipProjectionRevisionORM, "dr-rev-1")
            restored_edge = session.get(RelationshipProjectionEdgeORM, "dr-edge-1")
            restored_pub = session.get(RelationshipProjectionPublicationORM, "dr-pub-1")
            assert restored_rev is not None and restored_edge is not None and restored_pub is not None
            assert restored_edge.revision_id == restored_rev.id
            assert restored_edge.assertion_id == restored_assertion.id
            assert (restored_edge.source_id, restored_edge.target_id) == ("DR_BOND_1", "DR_ISSUER_1")
            assert restored_pub.revision_id == restored_rev.id and restored_pub.rebuild_job_id == "dr-job-1"
            # Missing-evidence negative control.
            assert session.get(RelationshipEvidenceORM, "dr-evid-missing") is None

            if profile == "combined":
                stg_item = session.get(AirlockStagingItemORM, (tenant_id, "stg-dr-1"))
                stg_auth = session.get(AirlockStagingAuthorityORM, (tenant_id, "stg-dr-1"))
                assert stg_item is not None and stg_auth is not None
                assert stg_item.state == "EMITTED"
                assert stg_item.emitted_assertion_id == restored_assertion.id
                assert stg_item.emitted_event_id == restored_events[0].id
                assert stg_item.delivery_key == stg_auth.delivery_key == "deliv-dr-1"
                assert stg_item.envelope_digest_sha256 == stg_auth.envelope_digest_sha256 == envelope_digest
    finally:
        dst_engine.dispose()

    # Verify ORIGINAL pre-backup certificate against separately restored evidence bytes without reissuing.
    verified = _verify_against_preserved_agc_certificate(
        agc_root=agc_root,
        presented_digest=restored_file_digest,
        orig_lock_bytes=preserved_lock,
        orig_cert_bytes=preserved_cert,
    )
    assert verified.returncode == 0 and verified.stdout.startswith("PASS sha256:"), verified.stdout + verified.stderr

    # Negative tampered-evidence control against ORIGINAL preserved certificate.
    tampered_digest = hashlib.sha256(b"tampered-restored-evidence").hexdigest()
    rejected = _verify_against_preserved_agc_certificate(
        agc_root=agc_root,
        presented_digest=tampered_digest,
        orig_lock_bytes=preserved_lock,
        orig_cert_bytes=preserved_cert,
    )
    assert rejected.returncode != 0
    assert "input_hash_mismatch" in (rejected.stdout + rejected.stderr)

    if profile == "combined":
        skew = evaluate_restore_boundary_skew(dst_url, dst_url, require_published_graph=True)
        assert skew.status == "PASS"
        assert skew.persisted_assets_count == 2
        assert skew.succeeded_jobs_count == 1

    # 6. Negative privilege-tamper control on restored DB fails logical-restore parity.
    with contextlib.closing(psycopg2.connect(dst_url)) as c_tamper:
        c_tamper.autocommit = True
        with c_tamper.cursor() as cur_t:
            cur_t.execute("GRANT SELECT ON TABLE public.assets TO PUBLIC;")
    with contextlib.closing(psycopg2.connect(src_url)) as c1, contextlib.closing(psycopg2.connect(dst_url)) as c2:
        with c1.cursor() as cur1, c2.cursor() as cur2:
            matched_after, _, _, diffs_after = verify_logical_restore_parity(cur1, cur2, profile)
            assert matched_after is False
            assert "tables" in diffs_after or "privileges" in diffs_after
