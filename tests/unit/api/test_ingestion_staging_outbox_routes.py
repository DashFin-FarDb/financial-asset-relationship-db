# ruff: noqa: S101
"""Route tests for ADR 0014 Airlock Staging & Two-Step Outbox Emission endpoints."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api.auth import create_access_token
from api.main import app
from api.routers import ingestion as ingestion_router
from api.routers.ingestion import get_airlock_staging_repository, reset_ingestion_runtime_state
from src.config.settings import get_settings
from src.data.database import create_engine_from_url
from src.ingestion.outbox_emitter import derive_deterministic_assertion_id
from src.ingestion.staging_repository import AirlockStagingRepository

# Import shared assertion/ingestion test fixtures locally so autouse stays scoped to this module.
from tests.unit.api_assertion_test_support import (
    _headers,
    configure_graph_persistence,
    initialize_assertion_store,
    seed_users,
)

_ = (configure_graph_persistence, initialize_assertion_store, seed_users)

UTC = timezone.utc
_SAMPLE_SHA256 = "a" * 64
_OTHER_SHA256 = "b" * 64


def _tenant_headers(username: str, tenant_id: str) -> dict[str, str]:
    """Build Authorization + X-Tenant-ID headers bound to a specific tenant."""
    token = create_access_token({"sub": username, "tenant_id": tenant_id})
    return {**_headers(token), "X-Tenant-ID": tenant_id}


def _stage_payload(
    *,
    delivery_key: str,
    raw_packet_sha256: str = _SAMPLE_SHA256,
    source_id: str = "feed_alpha",
    payload_metadata: dict[str, object] | None = None,
    envelope_digest_sha256: str | None = None,
) -> dict[str, object]:
    """Build a valid metadata-only AirlockStageItemRequest payload."""
    body: dict[str, object] = {
        "delivery_key": delivery_key,
        "raw_packet_sha256": raw_packet_sha256,
        "source_id": source_id,
        "payload_metadata": (
            payload_metadata
            if payload_metadata is not None
            else {
                "predicate_id": "financial.bond.issuer_reference@1",
                "subject_id": "AAPL_BOND_2030",
                "object_id": "AAPL",
                "method_id": "bond.issuer_id.resolution@1",
            }
        ),
    }
    if envelope_digest_sha256 is not None:
        body["envelope_digest_sha256"] = envelope_digest_sha256
    return body


def _emit_payload(*, expected_digest_sha256: str | None = None) -> dict[str, object]:
    """Build a valid AirlockStagingEmitRequest payload."""
    body: dict[str, object] = {
        "predicate_id": "financial.bond.issuer_reference@1",
        "subject_id": "AAPL_BOND_2030",
        "object_id": "AAPL",
        "method_id": "bond.issuer_id.resolution@1",
        "proposition": "Bond AAPL_BOND_2030 references issuer AAPL",
        "effective_from": datetime(2026, 12, 1, 0, 0, tzinfo=UTC).isoformat(),
        "confidence_status": "assessed",
        "confidence_bp": 9500,
        "confidence_type": "calibrated",
        "confidence_method": "airlock_staging_v1",
    }
    if expected_digest_sha256 is not None:
        body["expected_digest_sha256"] = expected_digest_sha256
    return body


@pytest.fixture
def staging_repo(tmp_path: Path) -> Iterator[AirlockStagingRepository]:
    """Provide an isolated SQLite AirlockStagingRepository and bind via dependency override."""
    db_path = tmp_path / "airlock_staging.db"
    engine = create_engine_from_url(f"sqlite:///{db_path.as_posix()}")
    repo = AirlockStagingRepository(engine)
    repo.ensure_sqlite_schema()
    app.dependency_overrides[get_airlock_staging_repository] = lambda: repo
    try:
        yield repo
    finally:
        app.dependency_overrides.pop(get_airlock_staging_repository, None)
        engine.dispose()


@pytest.fixture
def client(staging_repo: AirlockStagingRepository) -> TestClient:
    """Return a FastAPI TestClient wired to the isolated staging repository."""
    _ = staging_repo
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_state_and_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Reset singleton ingestion state and settings cache around every test."""
    reset_ingestion_runtime_state()
    monkeypatch.setenv("REBUILD_OPERATOR_USERNAMES", "admin")
    monkeypatch.setenv("TENANT_ISOLATION_ENFORCED", "true")
    get_settings.cache_clear()
    yield
    reset_ingestion_runtime_state()
    get_settings.cache_clear()


class TestAirlockStagingLifecycle:
    """End-to-end lifecycle tests: stage -> list/get -> decide -> emit -> idempotent replay."""

    @staticmethod
    def test_full_lifecycle_stage_list_get_approve_emit_and_replay(client: TestClient) -> None:
        """Stage an item, inspect via list/get, approve as distinct reviewer, emit to GRAC, and replay idempotently."""
        proposer_headers = _tenant_headers("proposer_a", "tenant-alpha")
        reviewer_headers = _tenant_headers("admin", "tenant-alpha")
        delivery_key = "dk-lifecycle-001"

        # 1. Stage item
        stage_resp = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(delivery_key=delivery_key),
            headers=proposer_headers,
        )
        assert stage_resp.status_code == 200
        staged = stage_resp.json()
        staging_id = staged["staging_id"]
        envelope_digest = staged["envelope_digest_sha256"]
        assert staged["tenant_id"] == "tenant-alpha"
        assert staged["actor_id"] == "proposer_a"
        assert staged["state"] == "PROPOSED"
        assert staged["emitted_assertion_id"] is None

        # Idempotent stage replay returns the same staging item
        stage_replay = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(delivery_key=delivery_key),
            headers=proposer_headers,
        )
        assert stage_replay.status_code == 200
        assert stage_replay.json()["staging_id"] == staging_id

        # 2. List & Get
        list_resp = client.get("/api/ingestion/staging?state=PROPOSED", headers=proposer_headers)
        assert list_resp.status_code == 200
        listed = list_resp.json()
        assert listed["total"] == 1
        assert listed["items"][0]["staging_id"] == staging_id

        get_resp = client.get(f"/api/ingestion/staging/{staging_id}", headers=proposer_headers)
        assert get_resp.status_code == 200
        assert get_resp.json()["delivery_key"] == delivery_key

        # 3. Approve as distinct reviewer
        approve_resp = client.post(
            f"/api/ingestion/staging/{staging_id}/decision",
            json={"decision": "approve", "rationale": "Verified issuer reference metadata"},
            headers=reviewer_headers,
        )
        assert approve_resp.status_code == 200
        approved = approve_resp.json()
        assert approved["state"] == "APPROVED_PENDING_EMIT"
        assert approved["reviewer_id"] == "admin"

        # 4. Emit into GRAC
        emit_resp = client.post(
            f"/api/ingestion/staging/{delivery_key}/emit",
            json=_emit_payload(expected_digest_sha256=envelope_digest),
            headers=proposer_headers,
        )
        assert emit_resp.status_code == 200
        emitted = emit_resp.json()
        expected_assertion_id = derive_deterministic_assertion_id("tenant-alpha", delivery_key)
        assert emitted["assertion_id"] == expected_assertion_id
        assert emitted["assertion_state"] == "Proposed"
        assert emitted["idempotent_replay"] is False
        assert emitted["staging_item"]["state"] == "EMITTED"
        assert emitted["staging_item"]["emitted_assertion_id"] == expected_assertion_id
        assert emitted["staging_item"]["emitted_event_id"] == emitted["event_id"]

        # Verify assertion is durably readable in GRAC
        grac_resp = client.get(f"/api/assertions/{expected_assertion_id}")
        assert grac_resp.status_code == 200
        assert grac_resp.json()["state"] == "Proposed"

        # 5. Idempotent replay of emit returns same assertion & event
        replay_resp = client.post(
            f"/api/ingestion/staging/{delivery_key}/emit",
            json=_emit_payload(expected_digest_sha256=envelope_digest),
            headers=proposer_headers,
        )
        assert replay_resp.status_code == 200
        replayed = replay_resp.json()
        assert replayed["assertion_id"] == expected_assertion_id
        assert replayed["event_id"] == emitted["event_id"]
        assert replayed["idempotent_replay"] is True
        assert replayed["staging_item"]["state"] == "EMITTED"

    @staticmethod
    @pytest.mark.parametrize(
        ("decision", "expected_state"),
        [
            ("reject", "REJECTED"),
            ("revoke", "REVOKED_STAGING"),
            ("supersede", "SUPERSEDED_STAGING"),
        ],
    )
    def test_reviewer_non_approval_decisions_and_terminal_conflict(
        client: TestClient,
        decision: str,
        expected_state: str,
    ) -> None:
        """Reviewer reject/revoke/supersede transitions succeed and subsequent decisions conflict (409)."""
        proposer_headers = _tenant_headers("proposer_a", "tenant-alpha")
        reviewer_headers = _tenant_headers("admin", "tenant-alpha")

        stage_resp = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(delivery_key=f"dk-decision-{decision}"),
            headers=proposer_headers,
        )
        assert stage_resp.status_code == 200
        staging_id = stage_resp.json()["staging_id"]

        decide_resp = client.post(
            f"/api/ingestion/staging/{staging_id}/decision",
            json={"decision": decision, "rationale": f"Applying {decision}"},
            headers=reviewer_headers,
        )
        assert decide_resp.status_code == 200
        assert decide_resp.json()["state"] == expected_state

        # Second transition out of terminal state must return 409 Conflict
        second_resp = client.post(
            f"/api/ingestion/staging/{staging_id}/decision",
            json={"decision": "approve", "rationale": "Late approval attempt"},
            headers=reviewer_headers,
        )
        assert second_resp.status_code == 409


class TestAirlockStagingTenantIsolation:
    """Verify strict tenant isolation across read, decision, and emit routes."""

    @staticmethod
    def test_tenant_b_cannot_read_decide_or_emit_tenant_a_item(client: TestClient) -> None:
        """Tenant B receives 404 on get/decide/emit and empty list for tenant A's staged item."""
        proposer_a = _tenant_headers("proposer_a", "tenant-alpha")
        reviewer_a = _tenant_headers("admin", "tenant-alpha")
        proposer_b = _tenant_headers("proposer_b", "tenant-beta")
        reviewer_b = _tenant_headers("admin", "tenant-beta")
        delivery_key = "dk-tenant-isolated-001"

        stage_resp = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(delivery_key=delivery_key),
            headers=proposer_a,
        )
        assert stage_resp.status_code == 200
        staging_id = stage_resp.json()["staging_id"]

        # Tenant B list is empty
        list_b = client.get("/api/ingestion/staging", headers=proposer_b)
        assert list_b.status_code == 200
        assert list_b.json()["total"] == 0
        assert list_b.json()["items"] == []

        # Tenant B get -> 404
        get_b = client.get(f"/api/ingestion/staging/{staging_id}", headers=proposer_b)
        assert get_b.status_code == 404

        # Tenant B decide -> 404
        decide_b = client.post(
            f"/api/ingestion/staging/{staging_id}/decision",
            json={"decision": "approve", "rationale": "Cross-tenant decision attempt"},
            headers=reviewer_b,
        )
        assert decide_b.status_code == 404

        # Approve legitimately in tenant A, then verify tenant B still cannot emit -> 404
        approve_a = client.post(
            f"/api/ingestion/staging/{staging_id}/decision",
            json={"decision": "approve", "rationale": "Legitimate tenant-alpha approval"},
            headers=reviewer_a,
        )
        assert approve_a.status_code == 200

        emit_b = client.post(
            f"/api/ingestion/staging/{delivery_key}/emit",
            json=_emit_payload(),
            headers=proposer_b,
        )
        assert emit_b.status_code == 404


class TestAirlockStagingSeparationOfDutiesAndRBAC:
    """Verify proposer/reviewer separation of duty and operator RBAC enforcement."""

    @staticmethod
    def test_same_proposer_attempting_to_approve_returns_403(client: TestClient) -> None:
        """An operator who stages an item cannot approve their own staged item (403)."""
        admin_headers = _tenant_headers("admin", "tenant-alpha")

        stage_resp = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(delivery_key="dk-self-approve-001"),
            headers=admin_headers,
        )
        assert stage_resp.status_code == 200
        staging_id = stage_resp.json()["staging_id"]

        self_approve = client.post(
            f"/api/ingestion/staging/{staging_id}/decision",
            json={"decision": "approve", "rationale": "Attempting self-approval"},
            headers=admin_headers,
        )
        assert self_approve.status_code == 403

    @staticmethod
    def test_non_operator_cannot_decide_staged_item(client: TestClient) -> None:
        """A regular proposer without operator privileges receives 403 on decision route."""
        proposer_a = _tenant_headers("proposer_a", "tenant-alpha")
        proposer_b = _tenant_headers("proposer_b", "tenant-alpha")

        stage_resp = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(delivery_key="dk-non-operator-001"),
            headers=proposer_a,
        )
        assert stage_resp.status_code == 200
        staging_id = stage_resp.json()["staging_id"]

        decide_resp = client.post(
            f"/api/ingestion/staging/{staging_id}/decision",
            json={"decision": "approve", "rationale": "Unauthorized reviewer"},
            headers=proposer_b,
        )
        assert decide_resp.status_code == 403


class TestAirlockStagingFailClosedValidation:
    """Verify fail-closed metadata allowlist, strict Pydantic extra-forbid, and digest conflict checks."""

    @staticmethod
    def test_raw_evidence_or_non_canonical_metadata_rejected_with_422(client: TestClient) -> None:
        """Raw evidence keys and non-canonical metadata keys fail closed with 422."""
        proposer_headers = _tenant_headers("proposer_a", "tenant-alpha")

        raw_body_resp = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(
                delivery_key="dk-raw-evidence-001",
                payload_metadata={"raw_body": "secret raw document text"},
            ),
            headers=proposer_headers,
        )
        assert raw_body_resp.status_code == 422

        non_canonical_resp = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(
                delivery_key="dk-non-canonical-001",
                payload_metadata={"Subject_ID": "AAPL_BOND_2030"},
            ),
            headers=proposer_headers,
        )
        assert non_canonical_resp.status_code == 422

        # Extra unknown top-level field rejected by ConfigDict(extra="forbid")
        extra_field_payload = {**_stage_payload(delivery_key="dk-extra-001"), "unexpected": True}
        extra_resp = client.post(
            "/api/ingestion/staging",
            json=extra_field_payload,
            headers=proposer_headers,
        )
        assert extra_resp.status_code == 422

    @staticmethod
    def test_digest_mismatch_rejected_with_409(client: TestClient) -> None:
        """Digest mismatch on stage replay, supplied envelope digest, or emit returns 409 Conflict."""
        proposer_headers = _tenant_headers("proposer_a", "tenant-alpha")
        reviewer_headers = _tenant_headers("admin", "tenant-alpha")
        delivery_key = "dk-digest-mismatch-001"

        # Mismatched supplied envelope_digest_sha256 on initial stage -> 409
        bad_stage = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(delivery_key=delivery_key, envelope_digest_sha256=_OTHER_SHA256),
            headers=proposer_headers,
        )
        assert bad_stage.status_code == 409

        # Stage legitimately
        ok_stage = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(delivery_key=delivery_key),
            headers=proposer_headers,
        )
        assert ok_stage.status_code == 200
        staging_id = ok_stage.json()["staging_id"]

        # Conflicting replay with different raw_packet_sha256 -> 409
        conflict_replay = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(delivery_key=delivery_key, raw_packet_sha256=_OTHER_SHA256),
            headers=proposer_headers,
        )
        assert conflict_replay.status_code == 409

        # Approve, then emit with mismatched expected_digest_sha256 -> 409
        approve_resp = client.post(
            f"/api/ingestion/staging/{staging_id}/decision",
            json={"decision": "approve", "rationale": "Approved for digest mismatch test"},
            headers=reviewer_headers,
        )
        assert approve_resp.status_code == 200

        bad_emit = client.post(
            f"/api/ingestion/staging/{delivery_key}/emit",
            json=_emit_payload(expected_digest_sha256=_OTHER_SHA256),
            headers=proposer_headers,
        )
        assert bad_emit.status_code == 409


class TestAirlockStagingDialectWiring:
    """Verify SQLite bootstrap vs PostgreSQL verify-only repository initialization."""

    @staticmethod
    def test_default_dependency_bootstraps_sqlite_and_skips_ddl_for_postgresql(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """SQLite URL bootstraps schema automatically; PostgreSQL URL never runs local DDL."""
        sqlite_path = tmp_path / "coord_sqlite.db"
        sqlite_url = f"sqlite:///{sqlite_path.as_posix()}"
        monkeypatch.setattr(
            ingestion_router,
            "get_graph_lifecycle_settings",
            lambda: SimpleNamespace(
                coordination_database_url=sqlite_url,
                asset_graph_database_url=None,
                database_url=None,
                env="development",
                vercel_env=None,
            ),
        )
        repo = ingestion_router.get_airlock_staging_repository()
        items, total = repo.list_items(tenant_id="tenant-alpha")
        assert items == []
        assert total == 0

        # Verify PostgreSQL path does NOT invoke ensure_sqlite_schema
        ddl_called = False

        def _forbid_ddl(_self: AirlockStagingRepository) -> None:
            nonlocal ddl_called
            ddl_called = True

        fake_pg_engine = SimpleNamespace(
            url="postgresql+psycopg://user:pass@localhost:5432/coord",
            dispose=lambda: None,
        )
        monkeypatch.setattr(ingestion_router, "create_engine_from_url", lambda _url: fake_pg_engine)
        monkeypatch.setattr(AirlockStagingRepository, "ensure_sqlite_schema", _forbid_ddl)
        monkeypatch.setattr(
            ingestion_router,
            "get_graph_lifecycle_settings",
            lambda: SimpleNamespace(
                coordination_database_url="postgresql+psycopg://user:pass@localhost:5432/coord",
                asset_graph_database_url=None,
                database_url=None,
                env="production",
                vercel_env=None,
            ),
        )
        pg_repo = ingestion_router.get_airlock_staging_repository()
        assert isinstance(pg_repo, AirlockStagingRepository)
        assert ddl_called is False
