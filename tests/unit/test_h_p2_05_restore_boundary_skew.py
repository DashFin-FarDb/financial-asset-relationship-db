"""Unit tests for H-P2-05: cross-boundary restore skew check (Graph vs Coordination)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts.check_restore_boundary_skew import (
    CHECK_FAILED,
    SUCCESS,
    USAGE_ERROR,
    GracRecoveryOptions,
    _bind_gate3_snapshot_slots,
    _parse_pre_backup_manifest,
    _resolve_agc_python_interpreter,
    _resolve_boundary_exposed_schemas,
    _resolve_boundary_urls,
    _resolve_verification_scope,
    _verify_grac_data_integrity,
    _verify_preserved_agc_certificate_replay,
    _verify_runtime_publication_qualification,
    compute_agc_verifier_tree_sha256,
    evaluate_restore_boundary_skew,
    main,
)
from src.data.database import create_engine_from_url, create_session_factory, init_db
from src.data.db_models import AssetORM, DistributedLockORM, RebuildJobORM, RebuildJobStatus
from src.data.relationship_assertion_db_models import (
    RelationshipProjectionPublicationORM,
    RelationshipProjectionRevisionORM,
)
from src.data.repository import AssetGraphRepository
from src.governance.relationship_assertion_contract import load_contract_bundle
from src.logic.relationship_projection import ProjectRequest, project
from src.logic.snapshot_attestation import compute_repository_snapshot_hash
from src.models.financial_models import AssetClass
from tests.helpers.snapshot_attestation_fixtures import publish_test_graph_snapshot

UTC = timezone.utc


def _init_sqlite(path: Path) -> str:
    """Create and initialize a SQLite database file and return its URL."""
    url = f"sqlite:///{path}"
    engine = create_engine_from_url(url)
    try:
        init_db(engine)
    finally:
        engine.dispose()
    return url


def test_clean_post_restore_separate_boundaries_passes(tmp_path: Path, capsys) -> None:
    """Clean post-restore Graph and Coordination DBs pass with exit 0 and redacted output."""
    graph_url = _init_sqlite(tmp_path / "graph.db")
    coord_url = _init_sqlite(tmp_path / "coord.db")
    now = datetime.now(UTC)

    graph_engine = create_engine_from_url(graph_url)
    with create_session_factory(graph_engine)() as session:
        session.add(
            RebuildJobORM(
                job_id="job-1",
                requested_by="op",
                status=RebuildJobStatus.SUCCEEDED.value,
                created_at=now - timedelta(seconds=30),
                updated_at=now - timedelta(seconds=10),
            )
        )
        session.commit()
    graph_engine.dispose()

    rc = main(["--graph-url", graph_url, "--coordination-url", coord_url, "--max-skew-seconds", "300"])
    assert rc == SUCCESS
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "PASS"
    assert payload["same_boundary"] is False
    assert payload["running_jobs_count"] == 0
    assert payload["active_locks_count"] == 0


def test_post_restore_leftover_running_job_or_active_lock_fails(tmp_path: Path) -> None:
    """Leftover RUNNING jobs on Graph or active locks on Coordination fail post-restore check."""
    graph_url = _init_sqlite(tmp_path / "graph_dirty.db")
    coord_url = _init_sqlite(tmp_path / "coord_dirty.db")
    now = datetime.now(UTC)

    g_eng = create_engine_from_url(graph_url)
    with create_session_factory(g_eng)() as session:
        session.add(
            RebuildJobORM(
                job_id="job-run",
                requested_by="op",
                status=RebuildJobStatus.RUNNING.value,
                active_worker_id="worker-1",
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
    g_eng.dispose()

    c_eng = create_engine_from_url(coord_url)
    with create_session_factory(c_eng)() as session:
        session.add(
            DistributedLockORM(
                lock_name="graph_rebuild",
                holder_id="worker-1",
                created_at=now,
                updated_at=now,
                expires_at=now + timedelta(seconds=300),
            )
        )
        session.commit()
    c_eng.dispose()

    report = evaluate_restore_boundary_skew(graph_url, coord_url, now=now)
    assert report.status == "FAIL"
    assert any(r.startswith("post_restore_running_jobs_present") for r in report.reasons)
    assert any(r.startswith("post_restore_active_locks_present") for r in report.reasons)

    # With --allow-active, matched worker passes
    live_report = evaluate_restore_boundary_skew(graph_url, coord_url, allow_active=True, now=now)
    assert live_report.status == "PASS"


def test_timestamp_skew_between_graph_and_coordination_fails(tmp_path: Path) -> None:
    """Excessive timestamp skew between Graph and Coordination fails the skew check."""
    graph_url = _init_sqlite(tmp_path / "graph_skew.db")
    coord_url = _init_sqlite(tmp_path / "coord_skew.db")
    now = datetime.now(UTC)

    g_eng = create_engine_from_url(graph_url)
    with create_session_factory(g_eng)() as session:
        session.add(
            RebuildJobORM(
                job_id="job-old",
                requested_by="op",
                status=RebuildJobStatus.SUCCEEDED.value,
                created_at=now - timedelta(hours=2),
                updated_at=now - timedelta(hours=2),
            )
        )
        session.commit()
    g_eng.dispose()

    c_eng = create_engine_from_url(coord_url)
    with create_session_factory(c_eng)() as session:
        session.add(
            DistributedLockORM(
                lock_name="graph_rebuild",
                holder_id="worker-old",
                created_at=now - timedelta(seconds=120),
                updated_at=now - timedelta(seconds=60),
                expires_at=now - timedelta(seconds=10),
            )
        )
        session.commit()
    c_eng.dispose()

    report = evaluate_restore_boundary_skew(graph_url, coord_url, max_skew_seconds=300.0, now=now)
    assert report.status == "FAIL"
    assert report.boundary_skew_seconds is not None and report.boundary_skew_seconds > 300.0
    assert any(r.startswith("boundary_timestamp_skew_exceeded") for r in report.reasons)

    rc = main(["--graph-url", graph_url, "--coordination-url", coord_url, "--max-skew-seconds", "300"])
    assert rc == CHECK_FAILED


def test_missing_graph_url_returns_usage_error(monkeypatch) -> None:
    """Missing ASSET_GRAPH_DATABASE_URL returns exit code 2."""
    monkeypatch.delenv("ASSET_GRAPH_DATABASE_URL", raising=False)
    monkeypatch.delenv("COORDINATION_DATABASE_URL", raising=False)
    assert main([]) == USAGE_ERROR


def test_post_restore_stranded_cancel_requested_job_and_published_graph_gate(tmp_path: Path) -> None:
    """Stranded CANCEL_REQUESTED jobs and missing published graph snapshots fail closed after restore."""
    graph_url = _init_sqlite(tmp_path / "graph_dr.db")
    coord_url = _init_sqlite(tmp_path / "coord_dr.db")
    now = datetime.now(UTC)

    g_eng = create_engine_from_url(graph_url)
    with create_session_factory(g_eng)() as session:
        session.add(
            RebuildJobORM(
                job_id="job-cancel-stranded",
                requested_by="op",
                status=RebuildJobStatus.CANCEL_REQUESTED.value,
                active_worker_id="worker-dead",
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
    g_eng.dispose()

    report = evaluate_restore_boundary_skew(graph_url, coord_url, require_published_graph=True, now=now)
    assert report.status == "FAIL"
    assert report.cancel_requested_jobs_count == 1
    assert any(r.startswith("post_restore_cancel_requested_jobs_present:1") for r in report.reasons)
    assert "restored_graph_missing_assets" in report.reasons
    assert "restored_graph_missing_succeeded_rebuild" in report.reasons

    # Populate a valid restored graph snapshot and resolve the stranded job -> PASS.
    g_eng = create_engine_from_url(graph_url)
    with create_session_factory(g_eng)() as session:
        job = session.get(RebuildJobORM, "job-cancel-stranded")
        assert job is not None
        job.status = RebuildJobStatus.SUCCEEDED.value
        job.active_worker_id = None
        session.add(
            AssetORM(
                id="ASSET_DR_1",
                symbol="DR1",
                name="DR Test Asset",
                asset_class="equity",
                sector="Technology",
                price=100.0,
                currency="USD",
            )
        )
        session.commit()
    g_eng.dispose()

    clean = evaluate_restore_boundary_skew(graph_url, coord_url, require_published_graph=True, now=now)
    assert clean.status == "PASS"
    assert clean.cancel_requested_jobs_count == 0
    assert clean.persisted_assets_count == 1
    assert clean.succeeded_jobs_count == 1


def test_post_restore_cancel_requested_reconciled_to_cancelled_passes(tmp_path: Path) -> None:
    """Reconciling stale CANCEL_REQUESTED to CANCELLED (not FAILED) satisfies post-restore skew gate."""
    graph_url = _init_sqlite(tmp_path / "graph_cancel.db")
    coord_url = _init_sqlite(tmp_path / "coord_cancel.db")
    now = datetime.now(UTC)

    g_eng = create_engine_from_url(graph_url)
    with create_session_factory(g_eng)() as session:
        session.add_all(
            [
                AssetORM(
                    id="ASSET_C_1",
                    symbol="AC1",
                    name="Cancel Test Asset",
                    asset_class="equity",
                    sector="Technology",
                    price=50.0,
                    currency="USD",
                ),
                RebuildJobORM(
                    job_id="job-ok",
                    requested_by="op",
                    status=RebuildJobStatus.SUCCEEDED.value,
                    created_at=now - timedelta(minutes=5),
                    updated_at=now - timedelta(minutes=4),
                ),
                RebuildJobORM(
                    job_id="job-cancel-stale",
                    requested_by="op",
                    status=RebuildJobStatus.CANCEL_REQUESTED.value,
                    active_worker_id="worker-old",
                    created_at=now - timedelta(minutes=2),
                    updated_at=now - timedelta(minutes=1),
                ),
            ]
        )
        session.commit()
    g_eng.dispose()

    blocked = evaluate_restore_boundary_skew(graph_url, coord_url, require_published_graph=True, now=now)
    assert blocked.status == "FAIL"
    assert "post_restore_cancel_requested_jobs_present:1" in blocked.reasons

    g_eng = create_engine_from_url(graph_url)
    with create_session_factory(g_eng)() as session:
        job = session.get(RebuildJobORM, "job-cancel-stale")
        assert job is not None
        job.status = RebuildJobStatus.CANCELLED.value
        job.active_worker_id = None
        job.completed_at = now
        session.commit()
    g_eng.dispose()

    reconciled = evaluate_restore_boundary_skew(graph_url, coord_url, require_published_graph=True, now=now)
    assert reconciled.status == "PASS"
    assert reconciled.cancel_requested_jobs_count == 0
    # Legacy skew PASS must never be mistaken for synthetic or hosted GRAC-AGC recovery qualification.
    assert reconciled.verification_scope == "legacy_boundary_skew_only"
    assert reconciled.legacy_skew_passed is True
    assert reconciled.synthetic_recovery_qualified is False
    assert reconciled.hosted_recovery_qualified is False


def test_non_finite_or_out_of_range_numeric_bounds_fail_closed(tmp_path: Path) -> None:
    """NaN, inf, and out-of-range max_skew_seconds / agc_timeout_seconds are rejected."""
    graph_url = _init_sqlite(tmp_path / "graph_nan.db")
    with pytest.raises(ValueError, match="finite non-negative"):
        evaluate_restore_boundary_skew(graph_url, graph_url, max_skew_seconds=float("nan"))
    with pytest.raises(ValueError, match="finite non-negative"):
        evaluate_restore_boundary_skew(graph_url, graph_url, max_skew_seconds=float("inf"))
    for bad_timeout in (0.0, -5.0, float("nan"), float("inf"), 301.0):
        with pytest.raises(ValueError, match="agc_timeout_seconds"):
            evaluate_restore_boundary_skew(
                graph_url,
                graph_url,
                grac_options=GracRecoveryOptions(agc_timeout_seconds=bad_timeout),
            )


def test_boundary_exposed_schema_resolver_honors_per_boundary_overrides() -> None:
    """Per-boundary schema overrides apply to graph and merge across combined boundaries."""
    env = {
        "FARDB_EXPOSED_DATABASE_SCHEMAS": "public",
        "FARDB_EXPOSED_DATABASE_SCHEMAS_ASSET_GRAPH": "public,graph_api",
        "FARDB_EXPOSED_DATABASE_SCHEMAS_DATABASE": "public,auth_api",
    }
    assert _resolve_boundary_exposed_schemas(env, "graph") == ("public", "graph_api")
    assert _resolve_boundary_exposed_schemas(env, "combined") == ("public", "graph_api", "auth_api")
    assert (
        _resolve_boundary_exposed_schemas({"FARDB_EXPOSED_DATABASE_SCHEMAS_ASSET_GRAPH": "public,bad;drop"}, "graph")
        is None
    )


def test_require_grac_recovery_fails_closed_on_sqlite_and_missing_evidence(tmp_path: Path) -> None:
    """Enabling require_grac_recovery fails closed on non-PostgreSQL URLs and missing GRAC/data/AGC evidence."""
    graph_url = _init_sqlite(tmp_path / "graph_grac_empty.db")
    coord_url = _init_sqlite(tmp_path / "coord_grac_empty.db")
    now = datetime.now(UTC)

    g_eng = create_engine_from_url(graph_url)
    with create_session_factory(g_eng)() as session:
        session.add_all(
            [
                AssetORM(
                    id="ASSET_G_1",
                    symbol="AG1",
                    name="GRAC Empty Test Asset",
                    asset_class="Equity",
                    sector="Technology",
                    price=10.0,
                    currency="USD",
                ),
                RebuildJobORM(
                    job_id="job-g-ok",
                    requested_by="op",
                    status=RebuildJobStatus.SUCCEEDED.value,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        session.commit()
    g_eng.dispose()

    report = evaluate_restore_boundary_skew(
        graph_url,
        coord_url,
        require_published_graph=True,
        require_grac_recovery=True,
        grac_options=GracRecoveryOptions(profile="combined"),
        now=now,
    )
    assert report.status == "FAIL"
    assert report.legacy_skew_passed is True
    assert report.synthetic_recovery_qualified is False
    assert report.hosted_recovery_qualified is False
    assert "grac_catalog_requires_postgresql" in report.reasons
    assert "grac_missing_assertions" in report.reasons
    assert "grac_missing_assertion_events" in report.reasons
    assert "grac_missing_evidence_records" in report.reasons
    assert "grac_missing_assertion_evidence_links" in report.reasons
    assert "grac_missing_projection_publication" in report.reasons
    assert "grac_missing_airlock_staging_items" in report.reasons
    assert "missing_pre_backup_data_evidence" in report.reasons
    assert "missing_agc_certificate_replay_evidence" in report.reasons
    assert report.grac_recovery is not None
    assert report.grac_recovery["agc_certificate_reissued"] is False


def test_dr_runbook_reconciles_cancel_requested_and_grac_agc_verification() -> None:
    """DR runbook must map stale cancel_requested -> cancelled and require ACL-preserving GRAC/RLS/AGC replay."""
    runbook = Path("docs/runbooks/backup-restore-dr.md").read_text(encoding="utf-8")
    update_blocks = re.findall(r"UPDATE\s+rebuild_jobs\b.*?;", runbook, flags=re.IGNORECASE | re.DOTALL)
    assert update_blocks, "Expected UPDATE rebuild_jobs SQL blocks in DR runbook"
    for block in update_blocks:
        if re.search(r"SET\s+status\s*=\s*'failed'", block, flags=re.IGNORECASE):
            assert (
                "cancel_requested" not in block.lower()
            ), f"Stale cancel_requested must not be marked failed:\n{block}"
    assert any(
        "SET status = 'cancelled'" in block and "WHERE status = 'cancel_requested'" in block for block in update_blocks
    )
    assert "scripts/postgresql_drift.py" in runbook
    assert "scripts/check_database_authorization.py" in runbook
    assert "--require-grac-recovery" in runbook
    assert "--expected-data-evidence-file" in runbook
    assert "--expected-agc-lock-sha256" in runbook
    assert "--expected-agc-cert-sha256" in runbook
    assert "--expected-agc-verifier-sha256" in runbook
    assert "omit `--no-acl`" in runbook
    assert "Never reissue an AGC certificate during recovery." in runbook
    # Ensure every executable pg_dump / pg_restore code block in the runbook omits --no-acl.
    bash_blocks = re.findall(r"```bash\n(.*?)```", runbook, flags=re.DOTALL)
    dump_restore_blocks = [b for b in bash_blocks if "pg_dump" in b or "pg_restore" in b]
    assert dump_restore_blocks, "Expected executable pg_dump/pg_restore bash blocks in DR runbook"
    for block in dump_restore_blocks:
        assert "--no-acl" not in block, f"Executable pg_dump/pg_restore block must not strip ACLs:\n{block}"


def test_parse_pre_backup_manifest_rejects_duplicate_normalized_evidence_ids() -> None:
    """Whitespace-colliding evidence IDs like 'e1' and ' e1' fail closed as malformed."""
    digest = "a" * 64
    manifest = {
        "snapshot_attestation_sha256": digest,
        "counts": {
            "assets": 1,
            "assertions": 1,
            "assertion_events": 1,
            "evidence": 2,
            "assertion_evidence_links": 1,
            "projection_revisions": 1,
            "projection_edges": 1,
            "projection_publications": 1,
        },
        "assertion_ids": ["a-1"],
        "evidence_digests": {"e1": digest, " e1": digest},
    }
    reasons: list[str] = []
    assert _parse_pre_backup_manifest(manifest, "graph", reasons) is None
    assert "grac_pre_backup_manifest_malformed" in reasons


def test_agc_replay_separates_missing_root_from_missing_evidence_and_handles_invalid_utf8(tmp_path: Path) -> None:
    """Missing AGC root reports preserved-files error; non-UTF-8 snapshot template fails closed cleanly."""
    evidence_file = tmp_path / "evidence.json"
    evidence_file.write_text('{"ok": true}', encoding="utf-8")
    reasons: list[str] = []
    summary: dict[str, object] = {}
    _verify_preserved_agc_certificate_replay(
        None,
        GracRecoveryOptions(
            agc_root=tmp_path / "missing-agc-root",
            agc_evidence_file=evidence_file,
            agc_evidence_id="ev-1",
            agc_snapshot_evidence_ids=("slot-1",),
            expected_agc_lock_sha256="a" * 64,
            expected_agc_cert_sha256="b" * 64,
            expected_agc_verifier_sha256="c" * 64,
        ),
        reasons,
        summary,
    )
    assert "agc_preserved_certificate_files_missing" in reasons
    assert "agc_evidence_file_missing" not in reasons

    bad_snapshot = tmp_path / "input.snapshot.json"
    bad_snapshot.write_bytes(b"\xff\xfe\xfd")
    assert _bind_gate3_snapshot_slots(bad_snapshot, ("slot-1",), "a" * 64) == "agc_snapshot_template_invalid"


def test_runtime_publication_qualification_v2_historical_and_negative_controls(tmp_path: Path) -> None:
    """Reuse runtime qualification: historical v2 membership preserved; missing seal / wrong job hash fail."""
    from sqlalchemy import text

    graph_url = _init_sqlite(tmp_path / "graph_pub_qual.db")
    engine = create_engine_from_url(graph_url)
    try:
        factory = create_session_factory(engine)
        # 1. Historical v2 sealed publication with 1 asset, then latest v2 sealed publication with 2 assets.
        with factory.begin() as session:
            session.add(
                AssetORM(
                    id="A1",
                    symbol="A1",
                    name="Asset One",
                    asset_class=AssetClass.EQUITY.value,
                    sector="Tech",
                    price=10.0,
                    currency="USD",
                )
            )
            publish_test_graph_snapshot(session, job_id="job-hist", execution_id="exec-hist")
            session.add(
                AssetORM(
                    id="A2",
                    symbol="A2",
                    name="Asset Two",
                    asset_class=AssetClass.EQUITY.value,
                    sector="Tech",
                    price=20.0,
                    currency="USD",
                )
            )
            latest_digest = publish_test_graph_snapshot(session, job_id="job-latest", execution_id="exec-latest")

        # Historical publication has 1 asset while current graph has 2; must STILL pass (persisted_graph=None).
        with factory() as session:
            reasons: list[str] = []
            summary: dict[str, object] = {}
            actual_snap, latest_ver = _verify_runtime_publication_qualification(session, reasons, summary)
            assert reasons == []
            assert summary["publication_qualification_verified"] is True
            assert latest_ver == "v2"
            assert actual_snap == latest_digest

        # Negative: wrong job snapshot_sha256 fails closed.
        with factory.begin() as session:
            job = session.get(RebuildJobORM, "job-latest")
            assert job is not None
            job.snapshot_sha256 = "0" * 64
        with factory() as session:
            reasons_bad_hash: list[str] = []
            summary_bad_hash: dict[str, object] = {}
            _verify_runtime_publication_qualification(session, reasons_bad_hash, summary_bad_hash)
            assert "grac_publication_qualification_failed" in reasons_bad_hash
            assert summary_bad_hash["publication_qualification_verified"] is False
        with factory.begin() as session:
            job = session.get(RebuildJobORM, "job-latest")
            assert job is not None
            job.snapshot_sha256 = latest_digest

        # Negative: wrong job snapshot_attestation_version fails closed.
        with factory.begin() as session:
            job = session.get(RebuildJobORM, "job-latest")
            assert job is not None
            job.snapshot_attestation_version = "v1"
        with factory() as session:
            reasons_bad_ver: list[str] = []
            summary_bad_ver: dict[str, object] = {}
            _verify_runtime_publication_qualification(session, reasons_bad_ver, summary_bad_ver)
            assert "grac_publication_qualification_failed" in reasons_bad_ver
            assert summary_bad_ver["publication_qualification_verified"] is False
        with factory.begin() as session:
            job = session.get(RebuildJobORM, "job-latest")
            assert job is not None
            job.snapshot_attestation_version = "v2"

        # Negative: missing publication_asset_membership row fails closed.
        with factory.begin() as session:
            session.execute(text("DROP TRIGGER fardb_membership_delete"))
            session.execute(text("DELETE FROM publication_asset_membership WHERE rebuild_job_id = 'job-latest'"))
        with factory() as session:
            reasons_no_seal: list[str] = []
            summary_no_seal: dict[str, object] = {}
            _verify_runtime_publication_qualification(session, reasons_no_seal, summary_no_seal)
            assert "grac_publication_qualification_failed" in reasons_no_seal
            assert summary_no_seal["publication_qualification_verified"] is False
            assert summary_no_seal["publication_membership_mode"] == "unknown"
    finally:
        engine.dispose()


def test_runtime_publication_qualification_supports_legitimate_v1_legacy_marker(tmp_path: Path) -> None:
    """Legitimate v1 publication with legacy_marker membership qualifies using v1 attestation hash."""
    from sqlalchemy import text

    from src.data.db_models import Base

    graph_url = f"sqlite:///{tmp_path / 'graph_pub_v1.db'}"
    engine = create_engine_from_url(graph_url)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS publication_asset_membership"))
    now = datetime(2040, 1, 15, tzinfo=UTC)
    try:
        factory = create_session_factory(engine)
        with factory.begin() as session:
            session.add(
                AssetORM(
                    id="V1_A",
                    symbol="V1A",
                    name="Legacy V1 Asset",
                    asset_class=AssetClass.EQUITY.value,
                    sector="Tech",
                    price=15.0,
                    currency="USD",
                )
            )
            session.flush()
            v1_digest = compute_repository_snapshot_hash(AssetGraphRepository(session), attestation_version="v1")
            session.add(
                RebuildJobORM(
                    job_id="job-v1",
                    requested_by="op",
                    status=RebuildJobStatus.SUCCEEDED.value,
                    execution_id="exec-v1",
                    node_count=1,
                    edge_count=0,
                    snapshot_sha256=v1_digest,
                    snapshot_attestation_version="v1",
                    created_at=now,
                    updated_at=now,
                    completed_at=now,
                )
            )
            rev = project(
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
            session.add(
                RelationshipProjectionRevisionORM(
                    id="rev-v1",
                    purpose=rev.purpose,
                    effective_at=now,
                    known_at=now,
                    contract_version=rev.contract_version,
                    projector_version=rev.projector_version,
                    edge_set_hash=rev.edge_set_hash,
                    projection_hash=rev.projection_hash,
                    governed_scopes=json.dumps(list(rev.governed_scopes)),
                    created_at=now,
                )
            )
            session.flush()
            session.add(
                RelationshipProjectionPublicationORM(
                    id="pub-v1",
                    revision_id="rev-v1",
                    rebuild_job_id="job-v1",
                    published_at=now,
                    execution_id="exec-v1",
                    snapshot_sha256=v1_digest,
                    snapshot_attestation_version="v1",
                )
            )
        assert init_db(engine, upgrade_membership=True) == 1
        with factory() as session:
            reasons: list[str] = []
            summary: dict[str, object] = {}
            actual_snap, latest_ver = _verify_runtime_publication_qualification(session, reasons, summary)
            assert reasons == []
            assert summary["publication_qualification_verified"] is True
            assert latest_ver == "v1"
            assert actual_snap == v1_digest
    finally:
        engine.dispose()


def test_latest_publication_digest_mismatch_fails_closed(tmp_path: Path) -> None:
    """Mutating restored graph assets after publication fails latest-digest comparison."""
    graph_url = _init_sqlite(tmp_path / "graph_digest_drift.db")
    engine = create_engine_from_url(graph_url)
    try:
        factory = create_session_factory(engine)
        with factory.begin() as session:
            session.add(
                AssetORM(
                    id="D1",
                    symbol="D1",
                    name="Drift Asset",
                    asset_class=AssetClass.EQUITY.value,
                    sector="Tech",
                    price=10.0,
                    currency="USD",
                )
            )
            publish_test_graph_snapshot(session, job_id="job-d1", execution_id="exec-d1")
        with factory.begin() as session:
            asset = session.get(AssetORM, "D1")
            assert asset is not None
            asset.price = 999.0
        with factory() as session:
            reasons: list[str] = []
            summary: dict[str, object] = {}
            _verify_runtime_publication_qualification(session, reasons, summary)
            assert "grac_publication_snapshot_digest_mismatch" in reasons
            assert summary["publication_qualification_verified"] is False
    finally:
        engine.dispose()


def test_zero_projected_edges_allowed_when_manifest_and_replay_agree(tmp_path: Path) -> None:
    """A valid published graph with zero projected edges passes when manifest counts.projection_edges == 0."""
    from src.data.relationship_assertion_db_models import (
        RelationshipAssertionEventORM,
        RelationshipAssertionEvidenceORM,
        RelationshipAssertionORM,
        RelationshipEvidenceORM,
    )
    from src.data.resource_authority_db_models import (
        RESOURCE_CLASS_SHARED,
        AssertionResourceAuthorityORM,
        EvidenceResourceAuthorityORM,
    )

    graph_url = _init_sqlite(tmp_path / "graph_zero_edges.db")
    engine = create_engine_from_url(graph_url)
    now = datetime(2040, 1, 15, tzinfo=UTC)
    evid_dig = "b" * 64
    try:
        factory = create_session_factory(engine)
        with factory.begin() as session:
            session.add_all(
                [
                    AssetORM(
                        id="Z1",
                        symbol="Z1",
                        name="Isolated Asset",
                        asset_class=AssetClass.EQUITY.value,
                        sector="Tech",
                        price=25.0,
                        currency="USD",
                    ),
                    RelationshipEvidenceORM(
                        id="ze-1",
                        source_ref="unit:zero-edge",
                        content_sha256=evid_dig,
                        media_type="application/json",
                        visibility="internal",
                        custody_id="custody-ze-1",
                        recorded_at=now,
                    ),
                    RelationshipAssertionORM(
                        id="00000000-0000-8000-8000-000000000099",
                        predicate_id="financial.bond.issuer_reference@1",
                        subject_id="Z1",
                        object_id="Z1",
                        method_id="bond.issuer_id.resolution@1",
                        proposition="proposed only assertion",
                        confidence_status="not_assessed",
                        effective_from=now,
                        recorded_at=now,
                    ),
                ]
            )
            session.flush()
            session.add_all(
                [
                    AssertionResourceAuthorityORM(
                        assertion_id="00000000-0000-8000-8000-000000000099",
                        resource_class=RESOURCE_CLASS_SHARED,
                        owner_tenant_id=None,
                        created_at=now,
                        classified_by="unit",
                        classification_source="unit",
                    ),
                    EvidenceResourceAuthorityORM(
                        evidence_id="ze-1",
                        resource_class=RESOURCE_CLASS_SHARED,
                        owner_tenant_id=None,
                        created_at=now,
                        classified_by="unit",
                        classification_source="unit",
                    ),
                    RelationshipAssertionEvidenceORM(
                        id="zae-1",
                        assertion_id="00000000-0000-8000-8000-000000000099",
                        evidence_id="ze-1",
                        polarity="supporting",
                        recorded_at=now,
                    ),
                    RelationshipAssertionEventORM(
                        id="zevt-1",
                        assertion_id="00000000-0000-8000-8000-000000000099",
                        sequence=1,
                        from_state=None,
                        to_state="Proposed",
                        authority="proposer",
                        actor_id="op",
                        rationale="proposal without acceptance",
                        policy_version="grac-v1",
                        recorded_at=now,
                    ),
                ]
            )
            digest = publish_test_graph_snapshot(session, job_id="job-z1", execution_id="exec-z1")

        manifest = {
            "snapshot_attestation_sha256": digest,
            "counts": {
                "assets": 1,
                "assertions": 1,
                "assertion_events": 1,
                "evidence": 1,
                "assertion_evidence_links": 1,
                "projection_revisions": 1,
                "projection_edges": 0,
                "projection_publications": 1,
            },
            "assertion_ids": ["00000000-0000-8000-8000-000000000099"],
            "evidence_digests": {"ze-1": evid_dig},
        }
        with factory() as session:
            reasons: list[str] = []
            summary: dict[str, object] = {}
            _verify_grac_data_integrity(
                session,
                GracRecoveryOptions(profile="graph", expected_data_evidence=manifest),
                reasons,
                summary,
            )
            assert reasons == []
            assert summary["publication_qualification_verified"] is True
            assert summary["pre_backup_data_evidence_verified"] is True
    finally:
        engine.dispose()


def test_coordination_url_settings_fallback_and_relative_venv_interpreter(tmp_path: Path, monkeypatch) -> None:
    """Env-driven legacy fallback honors COORD -> DATABASE -> POSTGRES -> graph; relative python preserves symlink."""
    # Purely env-driven legacy skew mode uses settings fallback.
    assert _resolve_boundary_urls(
        None, None, env={"ASSET_GRAPH_DATABASE_URL": "sqlite:///g.db", "COORDINATION_DATABASE_URL": "sqlite:///c.db"}
    ) == ("sqlite:///g.db", "sqlite:///c.db")
    assert _resolve_boundary_urls(
        None,
        None,
        env={
            "ASSET_GRAPH_DATABASE_URL": "sqlite:///g.db",
            "DATABASE_URL": "sqlite:///d.db",
            "POSTGRES_URL": "sqlite:///p.db",
        },
    ) == ("sqlite:///g.db", "sqlite:///d.db")
    assert _resolve_boundary_urls(
        None, None, env={"ASSET_GRAPH_DATABASE_URL": "sqlite:///g.db", "POSTGRES_URL": "sqlite:///p.db"}
    ) == ("sqlite:///g.db", "sqlite:///p.db")
    assert _resolve_boundary_urls(None, None, env={"ASSET_GRAPH_DATABASE_URL": "sqlite:///g.db"}) == (
        "sqlite:///g.db",
        "sqlite:///g.db",
    )

    # Relative symlink to an executable must become absolute without resolving away the venv symlink.
    target = tmp_path / "real-python"
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o755)
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    symlink = venv_bin / "python"
    symlink.symlink_to(target)
    monkeypatch.chdir(tmp_path)
    resolved = _resolve_agc_python_interpreter("venv/bin/python")
    assert resolved == str(symlink)
    assert resolved != str(target)


def test_target_binding_rejects_ambient_live_env_and_blank_inputs_before_connecting(monkeypatch) -> None:
    """Strict qualification and explicit --graph-url never silently connect to ambient DBs or accept blank inputs."""
    import scripts.check_restore_boundary_skew as mod

    def _forbid_connect(*_args, **_kwargs):
        raise AssertionError("must not open any DB connection on invalid/conflicting target binding")

    monkeypatch.setattr(mod, "create_engine_from_url", _forbid_connect)
    monkeypatch.setenv("ASSET_GRAPH_DATABASE_URL", "postgresql://live-ambient/graph")
    monkeypatch.setenv("DATABASE_URL", "postgresql://live-ambient/auth")
    monkeypatch.setenv("POSTGRES_URL", "postgresql://live-ambient/pg")
    monkeypatch.setenv("COORDINATION_DATABASE_URL", "postgresql://live-ambient/coord")

    # 1. Strict qualification requires explicit --graph-url AND (--coordination-url OR --combined-target).
    assert main(["--require-grac-recovery"]) == USAGE_ERROR
    assert main(["--require-grac-recovery", "--graph-url", "postgresql://restored/graph"]) == USAGE_ERROR

    # 2. Explicit --combined-target binds strictly to --graph-url and ignores ambient live env vars.
    assert _resolve_boundary_urls(
        "postgresql://restored/combined",
        None,
        combined_target=True,
        require_grac_recovery=True,
        env={"DATABASE_URL": "postgresql://live-ambient/auth", "COORDINATION_DATABASE_URL": "postgresql://live/coord"},
    ) == ("postgresql://restored/combined", "postgresql://restored/combined")

    # 3. Conflicting --combined-target + different --coordination-url fails before connecting.
    assert (
        main(
            [
                "--require-grac-recovery",
                "--graph-url",
                "postgresql://restored/graph",
                "--coordination-url",
                "postgresql://restored/coord",
                "--combined-target",
            ]
        )
        == USAGE_ERROR
    )

    # 4. Non-strict explicit --graph-url with conflicting ambient coordination env fails before connecting.
    assert main(["--graph-url", "postgresql://restored/graph"]) == USAGE_ERROR

    # 5. Blank inputs fail closed before opening any connection (CLI and direct API).
    assert main(["--graph-url", "   ", "--coordination-url", "sqlite:///c.db"]) == USAGE_ERROR
    assert main(["--graph-url", "sqlite:///g.db", "--coordination-url", "   "]) == USAGE_ERROR
    with pytest.raises(ValueError, match="non-empty"):
        evaluate_restore_boundary_skew("   ", "sqlite:///c.db")
    with pytest.raises(ValueError, match="non-empty"):
        evaluate_restore_boundary_skew("sqlite:///g.db", "")


def test_unreadable_or_malformed_manifest_file_returns_check_failed(tmp_path: Path) -> None:
    """Unreadable or malformed --expected-data-evidence-file fails closed with exit code 1 (CHECK_FAILED)."""
    missing_file = tmp_path / "missing-manifest.json"
    assert (
        main(
            [
                "--graph-url",
                "sqlite:///g.db",
                "--combined-target",
                "--require-grac-recovery",
                "--expected-data-evidence-file",
                str(missing_file),
            ]
        )
        == CHECK_FAILED
    )
    malformed = tmp_path / "malformed-manifest.json"
    malformed.write_text("{not-json", encoding="utf-8")
    assert (
        main(
            [
                "--graph-url",
                "sqlite:///g.db",
                "--combined-target",
                "--require-grac-recovery",
                "--expected-data-evidence-file",
                str(malformed),
            ]
        )
        == CHECK_FAILED
    )


def test_agc_replay_copy_excludes_bytecode_and_rejects_unpinned_native_module(tmp_path: Path, monkeypatch) -> None:
    """Actual staged replay copy contains zero __pycache__/*.pyc and rejects unpinned native modules."""
    import hashlib
    import subprocess

    import scripts.check_restore_boundary_skew as mod
    from src.data.relationship_assertion_db_models import RelationshipEvidenceORM

    agc_root = tmp_path / "agc"
    gate = agc_root / "synthetic" / "gate3" / "baseline"
    verifier_dir = agc_root / "verifier"
    gate.mkdir(parents=True)
    verifier_dir.mkdir(parents=True)
    lock_bytes = b'{"gate": 3}'
    cert_bytes = b'{"cert": "orig"}'
    (gate / "gate3.lock.json").write_bytes(lock_bytes)
    (gate / "certificate-manifest.json").write_bytes(cert_bytes)
    (gate / "input.snapshot.json").write_text(
        json.dumps({"evidence": [{"evidence_id": "slot-1", "content_sha256": "0" * 64}]}), encoding="utf-8"
    )
    (verifier_dir / "__main__.py").write_text('print("PASS sha256:ok")\n', encoding="utf-8")
    pycache = verifier_dir / "__pycache__"
    pycache.mkdir()
    (pycache / "stale.pyc").write_bytes(b"\x00\x00stale")

    evidence_file = tmp_path / "ev.json"
    evidence_file.write_text('{"notice": true}', encoding="utf-8")
    ev_digest = hashlib.sha256(evidence_file.read_bytes()).hexdigest()

    graph_url = _init_sqlite(tmp_path / "agc_unit.db")
    engine = create_engine_from_url(graph_url)
    now = datetime(2040, 1, 15, tzinfo=UTC)
    try:
        factory = create_session_factory(engine)
        with factory.begin() as session:
            session.add(
                RelationshipEvidenceORM(
                    id="ev-1",
                    source_ref="unit:agc",
                    content_sha256=ev_digest,
                    media_type="application/json",
                    visibility="internal",
                    custody_id="c-1",
                    recorded_at=now,
                )
            )

        observed_replay_files: list[str] = []

        def _inspect_replay_copy(
            python_bin: str, replay_root: Path, timeout_seconds: float, reasons: list[str]
        ) -> subprocess.CompletedProcess[str]:
            assert list(replay_root.rglob("__pycache__")) == []
            assert list(replay_root.rglob("*.pyc")) == []
            observed_replay_files.extend(p.name for p in replay_root.rglob("*.py"))
            return subprocess.CompletedProcess([python_bin], 0, stdout="PASS sha256:verified\n", stderr="")

        monkeypatch.setattr(mod, "_run_agc_verifier_subprocess", _inspect_replay_copy)
        opts = GracRecoveryOptions(
            agc_root=agc_root,
            agc_evidence_file=evidence_file,
            agc_evidence_id="ev-1",
            agc_snapshot_evidence_ids=("slot-1",),
            expected_agc_lock_sha256=hashlib.sha256(lock_bytes).hexdigest(),
            expected_agc_cert_sha256=hashlib.sha256(cert_bytes).hexdigest(),
            expected_agc_verifier_sha256=compute_agc_verifier_tree_sha256(agc_root),
        )
        with factory() as session:
            reasons: list[str] = []
            summary: dict[str, object] = {}
            _verify_preserved_agc_certificate_replay(session, opts, reasons, summary)
            assert reasons == []
            assert summary["agc_replay_verified"] is True
            assert "__main__.py" in observed_replay_files

        # Negative: unpinned native module in AGC tree fails closed.
        (verifier_dir / "_evil.so").write_bytes(b"\x7fELFfake")
        with factory() as session:
            reasons_native: list[str] = []
            summary_native: dict[str, object] = {}
            _verify_preserved_agc_certificate_replay(session, opts, reasons_native, summary_native)
            assert "agc_verifier_unpinned_native_module" in reasons_native
            assert summary_native["agc_replay_verified"] is False
    finally:
        engine.dispose()


def test_historical_legacy_marker_preceding_valid_v2_sealed_rebuild(tmp_path: Path) -> None:
    """Historical v1 legacy_marker superseded by v2 sealed rebuild passes with honest labels; corrupt fails."""
    from sqlalchemy import text

    from src.data.db_models import Base

    graph_url = f"sqlite:///{tmp_path / 'graph_legacy_then_v2.db'}"
    engine = create_engine_from_url(graph_url)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS publication_asset_membership"))
    t1 = datetime(2020, 1, 14, tzinfo=UTC)
    try:
        factory = create_session_factory(engine)
        with factory.begin() as session:
            session.add(
                AssetORM(
                    id="L1",
                    symbol="L1",
                    name="Legacy Asset",
                    asset_class=AssetClass.EQUITY.value,
                    sector="Tech",
                    price=10.0,
                    currency="USD",
                )
            )
            session.flush()
            v1_digest = compute_repository_snapshot_hash(AssetGraphRepository(session), attestation_version="v1")
            session.add(
                RebuildJobORM(
                    job_id="job-legacy-v1",
                    requested_by="op",
                    status=RebuildJobStatus.SUCCEEDED.value,
                    execution_id="exec-legacy-v1",
                    node_count=1,
                    edge_count=0,
                    snapshot_sha256=v1_digest,
                    snapshot_attestation_version="v1",
                    created_at=t1,
                    updated_at=t1,
                    completed_at=t1,
                )
            )
            rev = project(
                ProjectRequest(
                    assertions=(),
                    events=(),
                    evidence=(),
                    evidence_links=(),
                    predicate_registry=load_contract_bundle()[1],
                    purpose="financial_graph_current_view",
                    effective_at=t1,
                    known_at=t1,
                )
            )
            session.add(
                RelationshipProjectionRevisionORM(
                    id="rev-legacy-v1",
                    purpose=rev.purpose,
                    effective_at=t1,
                    known_at=t1,
                    contract_version=rev.contract_version,
                    projector_version=rev.projector_version,
                    edge_set_hash=rev.edge_set_hash,
                    projection_hash=rev.projection_hash,
                    governed_scopes=json.dumps(list(rev.governed_scopes)),
                    created_at=t1,
                )
            )
            session.flush()
            session.add(
                RelationshipProjectionPublicationORM(
                    id="pub-legacy-v1",
                    revision_id="rev-legacy-v1",
                    rebuild_job_id="job-legacy-v1",
                    published_at=t1,
                    execution_id="exec-legacy-v1",
                    snapshot_sha256=v1_digest,
                    snapshot_attestation_version="v1",
                )
            )
        assert init_db(engine, upgrade_membership=True) == 1

        # Legacy-only scope must be labeled honestly (not full sealed-v2 synthetic qualification).
        scope_legacy, qual_legacy = _resolve_verification_scope(
            require_grac_recovery=True,
            opts=GracRecoveryOptions(profile="combined"),
            grac_summary={"publication_membership_mode": "legacy_v1_marker", "outbox_staging_verified": True},
            overall_pass=True,
        )
        assert scope_legacy == "synthetic_grac_legacy_v1_marker"
        assert qual_legacy is False

        # Now add a second asset and publish a valid v2 sealed rebuild after the legacy marker.
        with factory.begin() as session:
            session.add(
                AssetORM(
                    id="L2",
                    symbol="L2",
                    name="New V2 Asset",
                    asset_class=AssetClass.EQUITY.value,
                    sector="Tech",
                    price=20.0,
                    currency="USD",
                )
            )
            v2_digest = publish_test_graph_snapshot(session, job_id="job-sealed-v2", execution_id="exec-sealed-v2")

        with factory() as session:
            reasons: list[str] = []
            summary: dict[str, object] = {}
            actual_snap, latest_ver = _verify_runtime_publication_qualification(session, reasons, summary)
            assert reasons == []
            assert summary["publication_qualification_verified"] is True
            assert summary["legacy_marker_present"] is True
            assert summary["superseded_legacy_markers_count"] == 1
            assert summary["publication_membership_mode"] == "sealed_v2_with_superseded_legacy_history"
            assert latest_ver == "v2"
            assert actual_snap == v2_digest

        # Negative: corrupt historical legacy_marker job digest fails closed.
        with factory.begin() as session:
            legacy_job = session.get(RebuildJobORM, "job-legacy-v1")
            assert legacy_job is not None
            legacy_job.snapshot_sha256 = "0" * 64
        with factory() as session:
            bad_reasons: list[str] = []
            bad_summary: dict[str, object] = {}
            _verify_runtime_publication_qualification(session, bad_reasons, bad_summary)
            assert "grac_publication_qualification_failed" in bad_reasons
            assert bad_summary["publication_qualification_verified"] is False
    finally:
        engine.dispose()


def test_post_publication_broken_assertion_sequence_fails_closed(tmp_path: Path) -> None:
    """Broken post-publication event sequence fails closed via canonical resolve_state even if publication passes."""
    from src.data.relationship_assertion_db_models import (
        RelationshipAssertionEventORM,
        RelationshipAssertionEvidenceORM,
        RelationshipAssertionORM,
        RelationshipEvidenceORM,
    )

    graph_url = _init_sqlite(tmp_path / "graph_post_pub_seq.db")
    engine = create_engine_from_url(graph_url)
    t1 = datetime(2040, 1, 15, tzinfo=UTC)
    t2 = datetime(2040, 1, 16, tzinfo=UTC)
    aid = "00000000-0000-8000-8000-000000000077"
    evid_dig = "c" * 64
    try:
        factory = create_session_factory(engine)
        with factory.begin() as session:
            session.add_all(
                [
                    AssetORM(
                        id="P1",
                        symbol="P1",
                        name="Post Pub Asset",
                        asset_class=AssetClass.EQUITY.value,
                        sector="Tech",
                        price=10.0,
                        currency="USD",
                    ),
                    RelationshipEvidenceORM(
                        id="pe-1",
                        source_ref="unit:post-pub",
                        content_sha256=evid_dig,
                        media_type="application/json",
                        visibility="internal",
                        custody_id="c-pe-1",
                        recorded_at=t1,
                    ),
                    RelationshipAssertionORM(
                        id=aid,
                        predicate_id="financial.bond.issuer_reference@1",
                        subject_id="P1",
                        object_id="P1",
                        method_id="bond.issuer_id.resolution@1",
                        proposition="post-pub sequence test",
                        confidence_status="not_assessed",
                        effective_from=t1,
                        recorded_at=t1,
                    ),
                ]
            )
            session.flush()
            session.add_all(
                [
                    RelationshipAssertionEvidenceORM(
                        id="pae-1",
                        assertion_id=aid,
                        evidence_id="pe-1",
                        polarity="supporting",
                        recorded_at=t1,
                    ),
                    RelationshipAssertionEventORM(
                        id="pevt-1",
                        assertion_id=aid,
                        sequence=1,
                        from_state=None,
                        to_state="Proposed",
                        authority="proposer",
                        actor_id="op",
                        rationale="initial proposal",
                        policy_version="grac-v1",
                        recorded_at=t1,
                    ),
                ]
            )
            digest = publish_test_graph_snapshot(session, job_id="job-p1", execution_id="exec-p1")
            # Append a post-publication event with a broken sequence gap (seq=3 after seq=1).
            session.add(
                RelationshipAssertionEventORM(
                    id="pevt-gap",
                    assertion_id=aid,
                    sequence=3,
                    from_state="Proposed",
                    to_state="Accepted",
                    authority="acceptor",
                    actor_id="op-acc",
                    rationale="broken sequence gap after publication",
                    policy_version="grac-v1",
                    recorded_at=t2,
                )
            )

        manifest = {
            "snapshot_attestation_sha256": digest,
            "counts": {
                "assets": 1,
                "assertions": 1,
                "assertion_events": 2,
                "evidence": 1,
                "assertion_evidence_links": 1,
                "projection_revisions": 1,
                "projection_edges": 0,
                "projection_publications": 1,
            },
            "assertion_ids": [aid],
            "evidence_digests": {"pe-1": evid_dig},
        }
        with factory() as session:
            reasons: list[str] = []
            summary: dict[str, object] = {}
            _verify_grac_data_integrity(
                session,
                GracRecoveryOptions(profile="graph", expected_data_evidence=manifest),
                reasons,
                summary,
            )
            assert "grac_assertion_lifecycle_invalid:1" in reasons
            assert summary["assertion_lifecycle_verified"] is False
    finally:
        engine.dispose()


def test_emitted_outbox_linked_evidence_authority_and_blank_delivery_key_fail_closed(tmp_path: Path) -> None:
    """Emitted assertion linked evidence must match tenant-private authority; blank delivery_key fails closed."""
    from scripts.check_restore_boundary_skew import _verify_grac_combined_staging
    from src.data.relationship_assertion_db_models import (
        RelationshipAssertionEventORM,
        RelationshipAssertionEvidenceORM,
        RelationshipAssertionORM,
        RelationshipEvidenceORM,
    )
    from src.data.resource_authority_db_models import (
        RESOURCE_CLASS_SHARED,
        RESOURCE_CLASS_TENANT_PRIVATE,
        AssertionResourceAuthorityORM,
        EvidenceResourceAuthorityORM,
    )
    from src.ingestion.outbox_emitter import derive_deterministic_assertion_id
    from src.ingestion.staging_models import AirlockStagingAuthorityORM, AirlockStagingItemORM

    graph_url = _init_sqlite(tmp_path / "graph_outbox_evid_auth.db")
    engine = create_engine_from_url(graph_url)
    now = datetime(2040, 1, 15, tzinfo=UTC)
    tid = "tid_" + ("2" * 32)
    other_tid = "tid_" + ("9" * 32)
    dkey = "deliv-unit-1"
    aid = derive_deterministic_assertion_id(tid, dkey)
    dig = "d" * 64
    try:
        factory = create_session_factory(engine)
        with factory.begin() as session:
            session.add_all(
                [
                    AssetORM(
                        id="O1",
                        symbol="O1",
                        name="Outbox Asset",
                        asset_class=AssetClass.EQUITY.value,
                        sector="Tech",
                        price=10.0,
                        currency="USD",
                    ),
                    RelationshipEvidenceORM(
                        id="oe-1",
                        source_ref="unit:outbox",
                        content_sha256=dig,
                        media_type="application/json",
                        visibility="internal",
                        custody_id="c-oe-1",
                        recorded_at=now,
                    ),
                    RelationshipAssertionORM(
                        id=aid,
                        predicate_id="financial.bond.issuer_reference@1",
                        subject_id="O1",
                        object_id="O1",
                        method_id="bond.issuer_id.resolution@1",
                        proposition="outbox evidence authority test",
                        confidence_status="not_assessed",
                        effective_from=now,
                        recorded_at=now,
                    ),
                ]
            )
            session.flush()
            session.add_all(
                [
                    AssertionResourceAuthorityORM(
                        assertion_id=aid,
                        resource_class=RESOURCE_CLASS_TENANT_PRIVATE,
                        owner_tenant_id=tid,
                        created_at=now,
                        classified_by="unit",
                        classification_source="unit",
                    ),
                    RelationshipAssertionEvidenceORM(
                        id="oae-1",
                        assertion_id=aid,
                        evidence_id="oe-1",
                        polarity="supporting",
                        recorded_at=now,
                    ),
                    RelationshipAssertionEventORM(
                        id="oevt-1",
                        assertion_id=aid,
                        sequence=1,
                        from_state=None,
                        to_state="Proposed",
                        authority="proposer",
                        actor_id="op-outbox",
                        rationale="proposal",
                        policy_version="grac-v1",
                        recorded_at=now,
                    ),
                    AirlockStagingItemORM(
                        tenant_id=tid,
                        staging_id="stg-u-1",
                        delivery_key=dkey,
                        state="EMITTED",
                        envelope_digest_sha256=dig,
                        raw_packet_sha256=dig,
                        source_id="rest_api",
                        actor_id="op-outbox",
                        reviewer_id="op-reviewer",
                        payload_metadata_json="{}",
                        emitted_assertion_id=aid,
                        emitted_event_id="oevt-1",
                        emitted_at=now,
                        created_at=now,
                        updated_at=now,
                    ),
                ]
            )
            session.flush()
            session.add(
                AirlockStagingAuthorityORM(
                    tenant_id=tid,
                    staging_id="stg-u-1",
                    delivery_key=dkey,
                    envelope_digest_sha256=dig,
                    registry_principal_id="a" * 32,
                    grant_id="b" * 32,
                    custody_sequence=1,
                    custody_digest=dig,
                    created_at=now,
                )
            )

        # 1. Missing EvidenceResourceAuthorityORM row -> FAIL closed.
        with factory() as session:
            reasons_missing: list[str] = []
            summary_missing: dict[str, object] = {"counts": {}}
            _verify_grac_combined_staging(session, reasons_missing, summary_missing)
            assert "grac_airlock_emitted_invalid_evidence_authority:1" in reasons_missing

        # 2. Matching tenant-private EvidenceResourceAuthorityORM -> PASS.
        with factory.begin() as session:
            session.add(
                EvidenceResourceAuthorityORM(
                    evidence_id="oe-1",
                    resource_class=RESOURCE_CLASS_TENANT_PRIVATE,
                    owner_tenant_id=tid,
                    created_at=now,
                    classified_by="unit",
                    classification_source="unit",
                )
            )
        with factory() as session:
            reasons_ok: list[str] = []
            summary_ok: dict[str, object] = {"counts": {}}
            _verify_grac_combined_staging(session, reasons_ok, summary_ok)
            assert reasons_ok == []
            assert summary_ok["outbox_staging_verified"] is True

        # 2b. Null, blank, and whitespace-padded self-review reviewer_id -> FAIL closed.
        for bad_reviewer in (None, "   ", " op-outbox"):
            with factory.begin() as session:
                item = session.get(AirlockStagingItemORM, (tid, "stg-u-1"))
                assert item is not None
                item.reviewer_id = bad_reviewer
            with factory() as session:
                reasons_rev: list[str] = []
                summary_rev: dict[str, object] = {"counts": {}}
                _verify_grac_combined_staging(session, reasons_rev, summary_rev)
                assert "grac_airlock_emitted_invalid_proposal_link:1" in reasons_rev
        with factory.begin() as session:
            item = session.get(AirlockStagingItemORM, (tid, "stg-u-1"))
            assert item is not None
            item.reviewer_id = "op-reviewer"

        # 3. Linked evidence owned by a DIFFERENT tenant -> FAIL closed.
        with factory.begin() as session:
            session.add(
                RelationshipEvidenceORM(
                    id="oe-other",
                    source_ref="unit:other-tenant",
                    content_sha256="e" * 64,
                    media_type="application/json",
                    visibility="internal",
                    custody_id="c-oe-other",
                    recorded_at=now,
                )
            )
            session.flush()
            session.add_all(
                [
                    EvidenceResourceAuthorityORM(
                        evidence_id="oe-other",
                        resource_class=RESOURCE_CLASS_TENANT_PRIVATE,
                        owner_tenant_id=other_tid,
                        created_at=now,
                        classified_by="unit",
                        classification_source="unit",
                    ),
                    RelationshipAssertionEvidenceORM(
                        id="oae-other",
                        assertion_id=aid,
                        evidence_id="oe-other",
                        polarity="supporting",
                        recorded_at=now,
                    ),
                ]
            )
        with factory() as session:
            reasons_wrong_t: list[str] = []
            summary_wrong_t: dict[str, object] = {"counts": {}}
            _verify_grac_combined_staging(session, reasons_wrong_t, summary_wrong_t)
            assert "grac_airlock_emitted_invalid_evidence_authority:1" in reasons_wrong_t

        # 4. Blank delivery_key on emitted row -> explicit mismatch.
        with factory.begin() as session:
            item = session.get(AirlockStagingItemORM, (tid, "stg-u-1"))
            auth = session.get(AirlockStagingAuthorityORM, (tid, "stg-u-1"))
            assert item is not None and auth is not None
            item.delivery_key = "   "
            auth.delivery_key = "   "
        with factory() as session:
            reasons_blank: list[str] = []
            summary_blank: dict[str, object] = {"counts": {}}
            _verify_grac_combined_staging(session, reasons_blank, summary_blank)
            assert "grac_airlock_emitted_assertion_id_mismatch:1" in reasons_blank
    finally:
        engine.dispose()


def test_successor_authority_and_unauthorized_transition_fail_closed(tmp_path: Path) -> None:
    """Missing/wrong-tenant successor authority and unauthorized lifecycle transitions fail closed."""
    from scripts.check_restore_boundary_skew import _verify_full_assertion_lifecycle_history
    from src.data.relationship_assertion_db_models import (
        RelationshipAssertionEventORM,
        RelationshipAssertionORM,
    )
    from src.data.resource_authority_db_models import (
        RESOURCE_CLASS_TENANT_PRIVATE,
        AssertionResourceAuthorityORM,
    )

    graph_url = _init_sqlite(tmp_path / "graph_succ_auth.db")
    engine = create_engine_from_url(graph_url)
    t1 = datetime(2040, 1, 15, tzinfo=UTC)
    t2 = datetime(2040, 1, 16, tzinfo=UTC)
    t3 = datetime(2040, 1, 17, tzinfo=UTC)
    tid1 = "tid_" + ("1" * 32)
    tid2 = "tid_" + ("2" * 32)
    a_pred = "00000000-0000-8000-8000-000000000101"
    a_succ = "00000000-0000-8000-8000-000000000102"
    a_unauth = "00000000-0000-8000-8000-000000000103"
    try:
        factory = create_session_factory(engine)
        with factory.begin() as session:
            session.add_all(
                [
                    RelationshipAssertionORM(
                        id=a_pred,
                        predicate_id="financial.bond.issuer_reference@1",
                        subject_id="S1",
                        object_id="O1",
                        method_id="bond.issuer_id.resolution@1",
                        proposition="predecessor",
                        confidence_status="not_assessed",
                        effective_from=t1,
                        recorded_at=t1,
                    ),
                    RelationshipAssertionORM(
                        id=a_succ,
                        predicate_id="financial.bond.issuer_reference@1",
                        subject_id="S1",
                        object_id="O2",
                        method_id="bond.issuer_id.resolution@1",
                        proposition="successor",
                        confidence_status="not_assessed",
                        effective_from=t2,
                        recorded_at=t2,
                    ),
                ]
            )
            session.flush()
            session.add_all(
                [
                    AssertionResourceAuthorityORM(
                        assertion_id=a_pred,
                        resource_class=RESOURCE_CLASS_TENANT_PRIVATE,
                        owner_tenant_id=tid1,
                        created_at=t1,
                        classified_by="unit",
                        classification_source="unit",
                    ),
                    RelationshipAssertionEventORM(
                        id="s-evt-1",
                        assertion_id=a_pred,
                        sequence=1,
                        from_state=None,
                        to_state="Proposed",
                        authority="proposer",
                        actor_id="op1",
                        rationale="propose",
                        policy_version="grac-v1",
                        recorded_at=t1,
                    ),
                    RelationshipAssertionEventORM(
                        id="s-evt-2",
                        assertion_id=a_pred,
                        sequence=2,
                        from_state="Proposed",
                        to_state="Accepted",
                        authority="acceptor",
                        actor_id="acc1",
                        rationale="accept",
                        policy_version="grac-v1",
                        recorded_at=t2,
                    ),
                    RelationshipAssertionEventORM(
                        id="s-evt-3",
                        assertion_id=a_pred,
                        sequence=3,
                        from_state="Accepted",
                        to_state="Superseded",
                        authority="acceptor",
                        actor_id="acc1",
                        rationale="supersede",
                        policy_version="grac-v1",
                        recorded_at=t3,
                        successor_assertion_id=a_succ,
                    ),
                    RelationshipAssertionEventORM(
                        id="s-succ-evt-1",
                        assertion_id=a_succ,
                        sequence=1,
                        from_state=None,
                        to_state="Proposed",
                        authority="proposer",
                        actor_id="op1",
                        rationale="successor proposal",
                        policy_version="grac-v1",
                        recorded_at=t2,
                    ),
                ]
            )

        # 1. Missing successor authority binding -> FAIL closed.
        with factory() as session:
            r_miss: list[str] = []
            s_miss: dict[str, object] = {}
            _verify_full_assertion_lifecycle_history(session, r_miss, s_miss)
            assert any(r.startswith("grac_assertion_authority_invalid:") for r in r_miss)
            assert s_miss["assertion_authority_verified"] is False

        # 2. Wrong-tenant successor authority binding -> FAIL closed.
        with factory.begin() as session:
            session.add(
                AssertionResourceAuthorityORM(
                    assertion_id=a_succ,
                    resource_class=RESOURCE_CLASS_TENANT_PRIVATE,
                    owner_tenant_id=tid2,
                    created_at=t2,
                    classified_by="unit",
                    classification_source="unit",
                )
            )
        with factory() as session:
            r_wrong: list[str] = []
            s_wrong: dict[str, object] = {}
            _verify_full_assertion_lifecycle_history(session, r_wrong, s_wrong)
            assert "grac_assertion_authority_invalid:1" in r_wrong
            assert s_wrong["assertion_authority_verified"] is False

        # 3. Unauthorized lifecycle transition (Proposed -> Accepted by proposer) -> FAIL closed.
        with factory.begin() as session:
            session.add(
                RelationshipAssertionORM(
                    id=a_unauth,
                    predicate_id="financial.bond.issuer_reference@1",
                    subject_id="S2",
                    object_id="O2",
                    method_id="bond.issuer_id.resolution@1",
                    proposition="unauthorized transition",
                    confidence_status="not_assessed",
                    effective_from=t1,
                    recorded_at=t1,
                )
            )
            session.flush()
            session.add_all(
                [
                    AssertionResourceAuthorityORM(
                        assertion_id=a_unauth,
                        resource_class=RESOURCE_CLASS_TENANT_PRIVATE,
                        owner_tenant_id=tid1,
                        created_at=t1,
                        classified_by="unit",
                        classification_source="unit",
                    ),
                    RelationshipAssertionEventORM(
                        id="u-evt-1",
                        assertion_id=a_unauth,
                        sequence=1,
                        from_state=None,
                        to_state="Proposed",
                        authority="proposer",
                        actor_id="op1",
                        rationale="propose",
                        policy_version="grac-v1",
                        recorded_at=t1,
                    ),
                    RelationshipAssertionEventORM(
                        id="u-evt-2",
                        assertion_id=a_unauth,
                        sequence=2,
                        from_state="Proposed",
                        to_state="Accepted",
                        authority="proposer",
                        actor_id="op1",
                        rationale="unauthorized self-accept",
                        policy_version="grac-v1",
                        recorded_at=t2,
                    ),
                ]
            )
        with factory() as session:
            r_unauth: list[str] = []
            s_unauth: dict[str, object] = {}
            _verify_full_assertion_lifecycle_history(session, r_unauth, s_unauth)
            assert "grac_assertion_lifecycle_invalid:1" in r_unauth
            assert s_unauth["assertion_lifecycle_verified"] is False
    finally:
        engine.dispose()


def test_malformed_historical_legacy_digest_and_cli_strict_guard_and_replay_io_exit_code(
    tmp_path: Path, monkeypatch
) -> None:
    """Malformed historical digest fails; recovery-only CLI flags need strict mode; replay OSError -> CHECK_FAILED."""
    import scripts.check_restore_boundary_skew as mod
    from scripts.check_restore_boundary_skew import _verify_superseded_legacy_marker

    # 1. Malformed historical legacy digest is rejected even if membership/job rows agree on the bad string.
    graph_url = _init_sqlite(tmp_path / "graph_bad_hist_dig.db")
    engine = create_engine_from_url(graph_url)
    t1 = datetime(2020, 1, 14, tzinfo=UTC)
    try:
        factory = create_session_factory(engine)
        with factory.begin() as session:
            session.add(
                RebuildJobORM(
                    job_id="job-bad-dig",
                    requested_by="op",
                    status=RebuildJobStatus.SUCCEEDED.value,
                    execution_id="exec-bad-dig",
                    node_count=0,
                    edge_count=0,
                    snapshot_sha256="not-a-hex-digest",
                    snapshot_attestation_version="v1",
                    created_at=t1,
                    updated_at=t1,
                    completed_at=t1,
                )
            )
            rev = project(
                ProjectRequest(
                    assertions=(),
                    events=(),
                    evidence=(),
                    evidence_links=(),
                    predicate_registry=load_contract_bundle()[1],
                    purpose="financial_graph_current_view",
                    effective_at=t1,
                    known_at=t1,
                )
            )
            session.add(
                RelationshipProjectionRevisionORM(
                    id="rev-bad-dig",
                    purpose=rev.purpose,
                    effective_at=t1,
                    known_at=t1,
                    contract_version=rev.contract_version,
                    projector_version=rev.projector_version,
                    edge_set_hash=rev.edge_set_hash,
                    projection_hash=rev.projection_hash,
                    governed_scopes=json.dumps(list(rev.governed_scopes)),
                    created_at=t1,
                )
            )
            session.flush()
            session.add(
                RelationshipProjectionPublicationORM(
                    id="pub-bad-dig",
                    revision_id="rev-bad-dig",
                    rebuild_job_id="job-bad-dig",
                    published_at=t1,
                    execution_id="exec-bad-dig",
                    snapshot_sha256="not-a-hex-digest",
                    snapshot_attestation_version="v1",
                )
            )
        with factory() as session:
            fake_membership = {
                "publication_id": "pub-bad-dig",
                "revision_id": "rev-bad-dig",
                "rebuild_job_id": "job-bad-dig",
                "execution_id": "exec-bad-dig",
                "snapshot_attestation_version": "v1",
                "snapshot_sha256": "not-a-hex-digest",
                "purpose": "financial_graph_current_view",
                "manifest_version": None,
                "asset_count": None,
                "asset_ids_json": None,
                "manifest_sha256": None,
            }
            assert _verify_superseded_legacy_marker(session, "pub-bad-dig", fake_membership) is False
    finally:
        engine.dispose()

    # 2. Explicitly supplied recovery-only CLI inputs without --require-grac-recovery fail before connecting.
    def _forbid_connect(*_args, **_kwargs):
        raise AssertionError("must not open any DB connection when recovery flags lack --require-grac-recovery")

    monkeypatch.setattr(mod, "create_engine_from_url", _forbid_connect)
    assert main(["--graph-url", "sqlite:///g.db", "--combined-target", "--profile", "combined"]) == USAGE_ERROR
    assert (
        main(["--graph-url", "sqlite:///g.db", "--combined-target", "--expected-catalog-digest", "a" * 64])
        == USAGE_ERROR
    )
    assert main(["--graph-url", "sqlite:///g.db", "--combined-target", "--agc-timeout-seconds", "30"]) == USAGE_ERROR

    # 3. Replay I/O OSError during evaluate_restore_boundary_skew returns CHECK_FAILED (1), not USAGE_ERROR (2).
    def _raise_io_error(*_args, **_kwargs):
        raise OSError("simulated replay disk failure")

    monkeypatch.setattr(mod, "evaluate_restore_boundary_skew", _raise_io_error)
    assert main(["--graph-url", "sqlite:///g.db", "--combined-target", "--require-grac-recovery"]) == CHECK_FAILED
