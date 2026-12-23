"""Isolated disposable DR qualification for graph/combined logical restore and GRAC-AGC evidence (Objective 12).

Closes the remaining local logical-restore (`pg_dump`/`pg_restore`) catalog parity gap on
`graph` and `combined` profiles and verifies post-restore GRAC-AGC evidence/attestation
integrity on real disposable PostgreSQL 15 and 16 containers.
Provider-managed recovery remains a separate hosted operational gate.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import psycopg2
import pytest

from scripts.check_restore_boundary_skew import evaluate_restore_boundary_skew
from scripts.postgresql_drift import (
    canonicalize_check_constraint_roundtrip,
    normalize_logical_restore_catalog,
    verify_logical_restore_parity,
)
from scripts.postgresql_ledger import load_and_validate_manifest
from src.data.database import create_engine_from_url, create_session_factory
from src.data.db_models import AssetORM, RebuildJobORM, RebuildJobStatus
from src.data.repository import AssetGraphRepository
from src.logic.snapshot_attestation import compute_repository_snapshot_hash
from src.models.financial_models import AssetClass
from src.regulatory_audit.r1_artifact import write_assertion_artifact
from src.regulatory_audit.r1_evidence import NoticeObservation
from src.regulatory_audit.r1_extraction import extract_applicant_notice

UTC = timezone.utc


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

    # Owner-only default sequence ACL normalizes to [], while any non-owner grant is preserved.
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
    """Opt-in real disposable PostgreSQL 15/16 logical restore + GRAC-AGC evidence integrity qualification."""
    container_id = os.getenv("FARDB_OBJ12_PG_CONTAINER", "").strip()
    pg_port = os.getenv("FARDB_OBJ12_PG_PORT", "").strip()
    opt_in = os.getenv("FARDB_OBJ12_DISPOSABLE_PG_OPT_IN", "").strip().lower() in {"1", "true", "yes"}
    if not (container_id and pg_port and opt_in):
        pytest.skip("Set FARDB_OBJ12_PG_CONTAINER, FARDB_OBJ12_PG_PORT, and FARDB_OBJ12_DISPOSABLE_PG_OPT_IN=1")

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
    with psycopg2.connect(src_url) as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            for migration in migrations:
                cur.execute(migration.path.read_text(encoding="utf-8"))

    # Seed published graph snapshot + GRAC evidence artifact digest into source DB.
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

    src_engine = create_engine_from_url(src_url)
    try:
        with create_session_factory(src_engine)() as session:
            session.add(
                AssetORM(
                    id="DR_EQUITY_1",
                    symbol="DR1",
                    name=f"DR Qualified Asset ({expected_artifact_digest[:16]})",
                    asset_class=AssetClass.EQUITY.value,
                    sector="Financials",
                    price=101.25,
                    currency="USD",
                )
            )
            session.add(
                RebuildJobORM(
                    job_id="dr-job-1",
                    requested_by="dr-operator",
                    status=RebuildJobStatus.SUCCEEDED.value,
                    created_at=assessed_at,
                    updated_at=assessed_at,
                )
            )
            session.commit()
            src_snapshot_hash = compute_repository_snapshot_hash(AssetGraphRepository(session))
    finally:
        src_engine.dispose()

    # Run isolated pg_dump -Fc -> pg_restore into fresh dst_db.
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

    # 1. Exact logical-restore catalog parity on graph and combined.
    with psycopg2.connect(src_url) as c1, psycopg2.connect(dst_url) as c2:
        with c1.cursor() as cur1, c2.cursor() as cur2:
            matched, src_dig, dst_dig, diffs = verify_logical_restore_parity(cur1, cur2, profile)
            assert matched is True, f"Logical restore catalog drift on {profile}: {diffs} ({src_dig} != {dst_dig})"

    # 2. Restored snapshot attestation digest and GRAC-AGC artifact digest match verbatim.
    dst_engine = create_engine_from_url(dst_url)
    try:
        with create_session_factory(dst_engine)() as session:
            dst_snapshot_hash = compute_repository_snapshot_hash(AssetGraphRepository(session))
            assert dst_snapshot_hash == src_snapshot_hash
            restored_asset = session.get(AssetORM, "DR_EQUITY_1")
            assert restored_asset is not None
            assert expected_artifact_digest[:16] in restored_asset.name
            recomputed_artifact_digest = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
            assert recomputed_artifact_digest == expected_artifact_digest
    finally:
        dst_engine.dispose()

    # 3. Restore boundary skew check passes on combined (has distributed_locks + rebuild_jobs + assets).
    if profile == "combined":
        skew = evaluate_restore_boundary_skew(dst_url, dst_url, require_published_graph=True)
        assert skew.status == "PASS"
        assert skew.persisted_assets_count == 1
        assert skew.succeeded_jobs_count == 1

    # 4. Negative tamper control: unauthorized privilege grant on restored DB fails logical-restore parity.
    with psycopg2.connect(dst_url) as c_tamper:
        c_tamper.autocommit = True
        with c_tamper.cursor() as cur_t:
            cur_t.execute("GRANT SELECT ON TABLE public.assets TO PUBLIC;")
    with psycopg2.connect(src_url) as c1, psycopg2.connect(dst_url) as c2:
        with c1.cursor() as cur1, c2.cursor() as cur2:
            matched_after, _, _, diffs_after = verify_logical_restore_parity(cur1, cur2, profile)
            assert matched_after is False
            assert "tables" in diffs_after or "privileges" in diffs_after
