# ruff: noqa: S101
"""Unit tests for row-level tenant_id ownership on Rebuild Jobs and Quarantine Ledger."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect

from api.auth import create_access_token
from api.graph_lifecycle_providers import clear_graph_lifecycle_settings_cache
from api.main import app
from api.metrics import AUTH_ACCESS_DENIED_TOTAL
from api.routers import graph_admin
from src.config.settings import get_settings
from src.data.database import create_session_factory, init_db
from src.data.db_models import RebuildJobStatus
from src.data.migrations import apply_migrations
from src.data.repository import AssetGraphRepository, session_scope
from src.ingestion.quarantine import (
    GENESIS_PREV_HASH,
    QUARANTINE_SCHEMA_VERSION,
    QuarantineLedger,
    compute_quarantine_receipt_hash,
    verify_quarantine_spool_file,
)
from src.ingestion.security import compute_raw_sha256
from src.logic.asset_graph import AssetRelationshipGraph
from tests.unit.api_assertion_test_support import seed_users

_ = seed_users


def _tenant_headers(username: str, tenant_id: str) -> dict[str, str]:
    """Build Authorization and X-Tenant-ID headers bound to a tenant."""
    token = create_access_token({"sub": username, "tenant_id": tenant_id})
    return {
        "Authorization": f"Bearer {token}",
        "X-Tenant-ID": tenant_id,
    }


@pytest.fixture
def rebuild_repo_factory(tmp_path: Path) -> Iterator[Callable[[], AssetGraphRepository]]:
    """Create a fresh SQLite-backed AssetGraphRepository factory."""
    db_path = tmp_path / "rebuild_tenant_ownership.db"
    engine = create_engine(f"sqlite:///{db_path}")
    init_db(engine)
    session_factory = create_session_factory(engine)
    sessions = []

    def _make_repo() -> AssetGraphRepository:
        session = session_factory()
        sessions.append(session)
        return AssetGraphRepository(session)

    yield _make_repo

    for session in sessions:
        session.close()
    engine.dispose()


@pytest.fixture
def router_db_setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, Callable[[], object]]]:
    """Configure isolated SQLite persistence and strict tenant isolation for graph_admin router tests."""
    db_path = tmp_path / "router_rebuild_tenant.db"
    db_url = f"sqlite:///{db_path}"
    monkeypatch.setenv("ENV", "development")
    monkeypatch.setenv("USE_REAL_DATA_FETCHER", "false")
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("ASSET_GRAPH_DATABASE_URL", db_url)
    monkeypatch.setenv("REBUILD_OPERATOR_USERNAMES", "admin")
    monkeypatch.setenv("TENANT_ISOLATION_ENFORCED", "true")
    get_settings.cache_clear()
    clear_graph_lifecycle_settings_cache()

    engine = create_engine(db_url)
    init_db(engine)
    session_factory = create_session_factory(engine)

    monkeypatch.setattr(
        graph_admin,
        "build_rebuild_graph",
        lambda *_args, **_kwargs: (AssetRelationshipGraph(), "cache"),
    )

    with TestClient(app) as client:
        yield client, session_factory

    graph_admin.shutdown_rebuild_executor_sync()
    if graph_admin._REBUILD_RUNTIME.is_busy():  # pylint: disable=protected-access
        graph_admin._REBUILD_RUNTIME.mark_idle(succeeded=True)  # pylint: disable=protected-access
    engine.dispose()
    get_settings.cache_clear()
    clear_graph_lifecycle_settings_cache()


@pytest.mark.unit
class TestRebuildJobTenantOwnershipRepository:
    """Verify row-level tenant_id persistence, filtering, migration, and Stage 5C safety on rebuild jobs."""

    @staticmethod
    def test_create_get_list_count_and_cancel_are_tenant_scoped(
        rebuild_repo_factory: Callable[[], AssetGraphRepository],
    ) -> None:
        """Repository stamps normalized tenant_id and filters get/list/count/cancel when supplied."""
        repo = rebuild_repo_factory()
        default_job_id = repo.create_rebuild_job(requested_by="op_default")
        alpha_job_id = repo.create_rebuild_job(requested_by="op_a", tenant_id="  Tenant-Alpha  ")
        beta_job_id = repo.create_rebuild_job(requested_by="op_b", tenant_id="tenant-beta")
        repo.session.commit()

        reader = rebuild_repo_factory()
        assert reader.get_rebuild_job(default_job_id) is not None
        assert reader.get_rebuild_job(default_job_id).tenant_id == "default"  # type: ignore[union-attr]
        assert reader.get_rebuild_job(alpha_job_id, tenant_id="tenant-alpha") is not None
        assert reader.get_rebuild_job(alpha_job_id, tenant_id="tenant-beta") is None

        alpha_jobs = reader.list_rebuild_jobs(tenant_id="tenant-alpha")
        assert [job.job_id for job in alpha_jobs] == [alpha_job_id]
        assert reader.count_rebuild_jobs(tenant_id="tenant-alpha") == 1
        assert reader.count_rebuild_jobs(tenant_id="tenant-beta") == 1
        assert reader.count_rebuild_jobs() == 3

        # Cross-tenant cancel at repository layer fails closed without mutating the row
        with pytest.raises(ValueError, match="not found"):
            reader.mark_rebuild_job_cancel_requested(alpha_job_id, tenant_id="tenant-beta")
        assert reader.get_rebuild_job(alpha_job_id).status == RebuildJobStatus.PENDING  # type: ignore[union-attr]

        # Same-tenant cancel succeeds
        reader.mark_rebuild_job_cancel_requested(alpha_job_id, tenant_id="tenant-alpha")
        reader.session.commit()
        assert reader.get_rebuild_job(alpha_job_id).status == RebuildJobStatus.CANCEL_REQUESTED  # type: ignore[union-attr]

        # Stage 5C safety: execution_id check remains enforced on state mutations
        reader.mark_rebuild_job_running(beta_job_id, "exec-1")
        reader.session.commit()
        with pytest.raises(ValueError, match="Execution identity mismatch"):
            reader.update_rebuild_checkpoint(beta_job_id, "wrong-exec", '{"step": 1}')

    @staticmethod
    def test_create_rejects_empty_or_oversized_tenant_id(
        rebuild_repo_factory: Callable[[], AssetGraphRepository],
    ) -> None:
        """Empty or >128 character tenant_id values are rejected."""
        repo = rebuild_repo_factory()
        with pytest.raises(ValueError, match="must not be empty"):
            repo.create_rebuild_job(requested_by="op", tenant_id="   ")
        with pytest.raises(ValueError, match="must not exceed 128 characters"):
            repo.create_rebuild_job(requested_by="op", tenant_id="t" * 129)

    @staticmethod
    def test_sqlite_migration_adds_tenant_id_column_and_index_idempotently(tmp_path: Path) -> None:
        """Applying SQLite migrations upgrades a legacy DB without tenant_id safely and idempotently."""
        db_path = tmp_path / "legacy_rebuild.db"
        apply_migrations(db_path)
        # Re-running must be idempotent
        apply_migrations(db_path)

        with sqlite3.connect(db_path) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(rebuild_jobs)")}
            indexes = {row[1] for row in conn.execute("PRAGMA index_list(rebuild_jobs)")}
        assert "tenant_id" in columns
        assert "ix_rebuild_jobs_tenant_id" in indexes

        engine = create_engine(f"sqlite:///{db_path}")
        try:
            col_map = {col["name"]: col for col in inspect(engine).get_columns("rebuild_jobs")}
            assert "tenant_id" in col_map
        finally:
            engine.dispose()


@pytest.mark.unit
class TestRebuildJobRouterTenantOwnership:
    """Verify HTTP-layer tenant_id stamping and 403/filtering enforcement on graph_admin routes."""

    @staticmethod
    def test_rebuild_trigger_stamps_tenant_id_and_enforces_cross_tenant_boundaries(
        router_db_setup: tuple[TestClient, Callable[[], object]],
    ) -> None:
        """POST /api/graph/rebuild stamps tenant_id; status/list/cancel enforce strict tenant isolation."""
        client, session_factory = router_db_setup

        # Trigger a real rebuild as tenant-alpha
        rebuild_resp = client.post(
            "/api/graph/rebuild",
            headers=_tenant_headers("admin", "tenant-alpha"),
        )
        assert rebuild_resp.status_code == 200

        with session_scope(session_factory) as session:
            repo = AssetGraphRepository(session)
            alpha_jobs = repo.list_rebuild_jobs(tenant_id="tenant-alpha")
            assert len(alpha_jobs) == 1
            alpha_completed_job_id = alpha_jobs[0].job_id
            assert alpha_jobs[0].tenant_id == "tenant-alpha"

            # Seed an active/pending job for tenant-alpha and one for tenant-beta
            alpha_pending_id = repo.create_rebuild_job(requested_by="admin", tenant_id="tenant-alpha")
            beta_pending_id = repo.create_rebuild_job(requested_by="admin", tenant_id="tenant-beta")

        # Same-tenant GET status succeeds
        ok_status = client.get(
            f"/api/graph/rebuild/jobs/{alpha_completed_job_id}",
            headers=_tenant_headers("admin", "tenant-alpha"),
        )
        assert ok_status.status_code == 200
        assert ok_status.json()["job_id"] == alpha_completed_job_id

        # Cross-tenant GET status returns 403 and increments denial metric
        before = AUTH_ACCESS_DENIED_TOTAL.labels(required_role="tenant_boundary")._value.get()
        cross_status = client.get(
            f"/api/graph/rebuild/jobs/{alpha_completed_job_id}",
            headers=_tenant_headers("admin", "tenant-beta"),
        )
        after = AUTH_ACCESS_DENIED_TOTAL.labels(required_role="tenant_boundary")._value.get()
        assert cross_status.status_code == 403
        assert cross_status.json()["detail"] == "Cross-tenant access denied."
        assert after == before + 1

        # Cross-tenant POST cancel returns 403 and leaves job untouched
        cross_cancel = client.post(
            f"/api/graph/rebuild/jobs/{alpha_pending_id}/cancel",
            headers=_tenant_headers("admin", "tenant-beta"),
        )
        assert cross_cancel.status_code == 403
        with session_scope(session_factory) as session:
            job = AssetGraphRepository(session).get_rebuild_job(alpha_pending_id)
            assert job is not None
            assert job.status == RebuildJobStatus.PENDING

        # Same-tenant POST cancel succeeds
        ok_cancel = client.post(
            f"/api/graph/rebuild/jobs/{alpha_pending_id}/cancel",
            headers=_tenant_headers("admin", "tenant-alpha"),
        )
        assert ok_cancel.status_code == 200

        # GET list strictly excludes other tenants' jobs and computes tenant-scoped totals
        alpha_list = client.get(
            "/api/graph/rebuild/jobs",
            headers=_tenant_headers("admin", "tenant-alpha"),
        )
        assert alpha_list.status_code == 200
        alpha_payload = alpha_list.json()
        assert alpha_payload["total"] == 2
        assert alpha_payload["count"] == 2
        assert {item["job_id"] for item in alpha_payload["jobs"]} == {alpha_completed_job_id, alpha_pending_id}

        beta_list = client.get(
            "/api/graph/rebuild/jobs",
            headers=_tenant_headers("admin", "tenant-beta"),
        )
        assert beta_list.status_code == 200
        beta_payload = beta_list.json()
        assert beta_payload["total"] == 1
        assert beta_payload["count"] == 1
        assert [item["job_id"] for item in beta_payload["jobs"]] == [beta_pending_id]


@pytest.mark.unit
class TestQuarantineLedgerTenantOwnership:
    """Verify QuarantineReceipt tenant_id recording, hash-chain tamper detection, legacy compat, and filtering."""

    @staticmethod
    def test_record_tenant_id_hash_chain_and_tamper_detection(tmp_path: Path) -> None:
        """Receipts stamp normalized tenant_id into the hash chain and detect tenant_id tampering."""
        spool = tmp_path / "tenant_quarantine.ndjson"
        ledger = QuarantineLedger(spool_path=spool)

        r1 = ledger.record(
            source_id="feed_a",
            transport="webhook",
            raw_packet_sha256=compute_raw_sha256(b'{"a":1}'),
            reason_code="invalid_packet",
            tenant_id="  Tenant-Alpha ",
        )
        r2 = ledger.record(
            source_id="feed_b",
            transport="webhook",
            raw_packet_sha256=compute_raw_sha256(b'{"b":2}'),
            reason_code="missing_predicate",
            tenant_id="tenant-beta",
        )
        assert r1.tenant_id == "tenant-alpha"
        assert r2.tenant_id == "tenant-beta"
        assert verify_quarantine_spool_file(spool) == (True, 2, None)
        assert ledger.verify_integrity() == (True, 2, None)

        # Tenant-filtered queries strictly isolate entries
        alpha_receipts = ledger.recent_receipts(tenant_id="tenant-alpha")
        beta_receipts = ledger.recent_receipts(tenant_id="tenant-beta")
        assert [r.receipt_id for r in alpha_receipts] == [r1.receipt_id]
        assert [r.receipt_id for r in beta_receipts] == [r2.receipt_id]
        assert ledger.count_receipts(tenant_id="tenant-alpha") == 1
        assert ledger.count_receipts(tenant_id="tenant-beta") == 1
        assert ledger.count_receipts() == 2

        # Tampering with tenant_id in spool must be caught by hash-chain verification
        lines = spool.read_text(encoding="utf-8").splitlines()
        tampered = json.loads(lines[0])
        tampered["tenant_id"] = "tenant-beta"
        lines[0] = json.dumps(tampered, sort_keys=True)
        spool.write_text("\n".join(lines) + "\n", encoding="utf-8")

        assert verify_quarantine_spool_file(spool) == (False, 1, "receipt_hash_tampered_at_seq_1")

        # Stripping tenant_id from a newly recorded receipt must also fail hash verification
        del tampered["tenant_id"]
        lines[0] = json.dumps(tampered, sort_keys=True)
        spool.write_text("\n".join(lines) + "\n", encoding="utf-8")
        assert verify_quarantine_spool_file(spool) == (False, 1, "receipt_hash_tampered_at_seq_1")

    @staticmethod
    def test_legacy_spool_entry_without_tenant_id_loads_as_default_and_preserves_chain(tmp_path: Path) -> None:
        """Legacy spool receipts lacking a tenant_id key load as 'default' without breaking chain verification."""
        spool = tmp_path / "legacy_quarantine.ndjson"
        legacy_payload = {
            "candidates": [],
            "diagnostics": ["slot:subject"],
            "prev_receipt_sha256": GENESIS_PREV_HASH,
            "raw_packet_sha256": compute_raw_sha256(b'{"legacy":true}'),
            "reason_code": "invalid_packet",
            "receipt_id": "11111111-1111-4111-8111-111111111111",
            "recorded_at_utc": "2026-10-01T00:00:00.000000Z",
            "schema_version": QUARANTINE_SCHEMA_VERSION,
            "sequence": 1,
            "source_id": "legacy_feed",
            "transport": "webhook",
        }
        legacy_record = dict(legacy_payload)
        legacy_record["receipt_sha256"] = compute_quarantine_receipt_hash(legacy_payload)
        spool.write_text(json.dumps(legacy_record, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")

        assert verify_quarantine_spool_file(spool) == (True, 1, None)

        ledger = QuarantineLedger(spool_path=spool)
        loaded = ledger.recent_receipts()
        assert len(loaded) == 1
        assert loaded[0].tenant_id == "default"
        assert len(ledger.recent_receipts(tenant_id="default")) == 1
        assert len(ledger.recent_receipts(tenant_id="tenant-alpha")) == 0

        # Appending a new tenant-scoped receipt onto the legacy spool preserves full chain validity
        new_receipt = ledger.record(
            source_id="modern_feed",
            transport="webhook",
            raw_packet_sha256=compute_raw_sha256(b'{"modern":true}'),
            reason_code="missing_predicate",
            tenant_id="tenant-alpha",
        )
        assert new_receipt.sequence == 2
        assert new_receipt.prev_receipt_sha256 == legacy_record["receipt_sha256"]
        assert new_receipt.tenant_id == "tenant-alpha"
        assert verify_quarantine_spool_file(spool) == (True, 2, None)
        assert ledger.count_receipts(tenant_id="default") == 1
        assert ledger.count_receipts(tenant_id="tenant-alpha") == 1

    @staticmethod
    def test_invalid_tenant_id_rejected() -> None:
        """Blank, malformed, or secret-shaped tenant IDs are rejected."""
        ledger = QuarantineLedger()
        raw_sha = compute_raw_sha256(b"{}")
        for bad_tenant in ("", "   ", "bad tenant!", "ghp_" + ("A" * 36)):
            with pytest.raises(ValueError, match="Invalid tenant_id"):
                ledger.record(
                    source_id="feed",
                    transport="webhook",
                    raw_packet_sha256=raw_sha,
                    reason_code="invalid_packet",
                    tenant_id=bad_tenant,
                )
