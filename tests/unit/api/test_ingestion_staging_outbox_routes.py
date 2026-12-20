# ruff: noqa: S101
"""Route tests for ADR 0014 Airlock Staging & Two-Step Outbox Emission endpoints."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from api.auth import UserRepository, create_access_token, get_password_hash
from api.database import execute
from api.main import app
from api.routers import ingestion as ingestion_router
from api.routers.assertions import _assertion_repository_session
from api.routers.ingestion import get_airlock_staging_repository, reset_ingestion_runtime_state
from src.config.settings import get_settings
from src.data.database import create_engine_from_url
from src.data.relationship_assertion_repository import RelationshipAssertionRepository
from src.governance.relationship_assertion import AssertionProposal, UnauthorizedTransition
from src.ingestion.outbox_emitter import derive_deterministic_assertion_id
from src.ingestion.pipeline import build_proposer_authority_context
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
def _reset_state_and_settings(
    configure_graph_persistence: None,
    seed_users: None,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Reset singleton ingestion state, settings cache, and real server tenant bindings around every test."""
    _ = (configure_graph_persistence, seed_users)
    reset_ingestion_runtime_state()
    repo = UserRepository()
    repo.create_or_update_user(
        username="beta_admin",
        hashed_password=get_password_hash("beta_admin-pw"),
        user_profile={"is_disabled": False},
    )
    monkeypatch.setenv("REBUILD_OPERATOR_USERNAMES", "admin,beta_admin")
    monkeypatch.setenv("TENANT_ISOLATION_ENFORCED", "true")
    monkeypatch.setenv(
        "TENANT_USER_BINDINGS",
        "proposer_a:tenant-alpha,admin:tenant-alpha,proposer_b:tenant-beta,beta_admin:tenant-beta",
    )
    get_settings.cache_clear()
    try:
        yield
    finally:
        execute("DELETE FROM user_credentials WHERE username = ?", ("beta_admin",))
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

        # Verify assertion is durably readable in GRAC by owning tenant (and hidden from anonymous/foreign)
        assert emit_resp.headers.get("cache-control") == "no-store"
        assert "Authorization" in (emit_resp.headers.get("vary") or "")
        assert client.get(f"/api/assertions/{expected_assertion_id}").status_code == 404
        assert (
            client.get(
                f"/api/assertions/{expected_assertion_id}",
                headers=_tenant_headers("proposer_b", "tenant-beta"),
            ).status_code
            == 404
        )
        grac_resp = client.get(f"/api/assertions/{expected_assertion_id}", headers=proposer_headers)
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
        reviewer_b = _tenant_headers("beta_admin", "tenant-beta")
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
    def test_non_operator_cannot_decide_staged_item(
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A regular proposer without operator privileges receives 403 on decision route."""
        monkeypatch.setenv("TENANT_USER_BINDINGS", "proposer_a:tenant-alpha,proposer_b:tenant-alpha,admin:tenant-alpha")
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

    @staticmethod
    def test_list_and_get_enforce_proposer_rbac_under_strict_mode(
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Under strict proposer RBAC, unauthorized users receive 403 on staging list and get."""
        monkeypatch.setenv("STRICT_ASSERTION_PROPOSER_RBAC", "true")
        monkeypatch.setenv("ANALYST_USERNAMES", "proposer_a")
        monkeypatch.setenv("TENANT_USER_BINDINGS", "proposer_a:tenant-alpha,proposer_b:tenant-alpha,admin:tenant-alpha")
        get_settings.cache_clear()

        proposer_a = _tenant_headers("proposer_a", "tenant-alpha")
        proposer_b = _tenant_headers("proposer_b", "tenant-alpha")
        reviewer_a = _tenant_headers("admin", "tenant-alpha")

        stage_resp = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(delivery_key="dk-strict-rbac-001"),
            headers=proposer_a,
        )
        assert stage_resp.status_code == 200
        staging_id = stage_resp.json()["staging_id"]

        assert client.get("/api/ingestion/staging", headers=proposer_b).status_code == 403
        assert client.get(f"/api/ingestion/staging/{staging_id}", headers=proposer_b).status_code == 403
        assert client.get("/api/ingestion/staging", headers=proposer_a).status_code == 200
        assert client.get(f"/api/ingestion/staging/{staging_id}", headers=reviewer_a).status_code == 200

    @staticmethod
    def test_unauthorized_transition_maps_to_403() -> None:
        """UnauthorizedTransition maps to HTTP 403 Forbidden, not 409 Conflict."""
        assert ingestion_router._AIRLOCK_ERROR_STATUSES[UnauthorizedTransition] == 403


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

    @staticmethod
    def test_emit_rejects_metadata_substitution_with_409(client: TestClient) -> None:
        """Emit rejects any proposal field that contradicts approved staging metadata (409)."""
        proposer_headers = _tenant_headers("proposer_a", "tenant-alpha")
        reviewer_headers = _tenant_headers("admin", "tenant-alpha")
        delivery_key = "dk-metadata-binding-001"

        stage_resp = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(delivery_key=delivery_key),
            headers=proposer_headers,
        )
        assert stage_resp.status_code == 200
        staging_id = stage_resp.json()["staging_id"]

        approve_resp = client.post(
            f"/api/ingestion/staging/{staging_id}/decision",
            json={"decision": "approve", "rationale": "Approved AAPL_BOND_2030 -> AAPL"},
            headers=reviewer_headers,
        )
        assert approve_resp.status_code == 200

        tampered = {**_emit_payload(), "object_id": "MSFT"}
        emit_resp = client.post(
            f"/api/ingestion/staging/{delivery_key}/emit",
            json=tampered,
            headers=proposer_headers,
        )
        assert emit_resp.status_code == 409
        assert "object_id" in emit_resp.json()["detail"]

    @staticmethod
    def test_emit_replay_rejects_mismatched_proposition_and_reports_live_state(client: TestClient) -> None:
        """Emit replay rejects mismatched propositions (409) and reports current GRAC assertion state."""
        proposer_headers = _tenant_headers("proposer_a", "tenant-alpha")
        reviewer_headers = _tenant_headers("admin", "tenant-alpha")
        delivery_key = "dk-replay-verify-001"

        stage_resp = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(delivery_key=delivery_key),
            headers=proposer_headers,
        )
        assert stage_resp.status_code == 200
        staging_id = stage_resp.json()["staging_id"]

        approve_resp = client.post(
            f"/api/ingestion/staging/{staging_id}/decision",
            json={"decision": "approve", "rationale": "Approved for replay verification"},
            headers=reviewer_headers,
        )
        assert approve_resp.status_code == 200

        first_emit = client.post(
            f"/api/ingestion/staging/{delivery_key}/emit",
            json=_emit_payload(),
            headers=proposer_headers,
        )
        assert first_emit.status_code == 200
        assertion_id = first_emit.json()["assertion_id"]
        assert first_emit.json()["idempotent_replay"] is False
        assert first_emit.json()["assertion_state"] == "Proposed"

        # Mismatched proposition on replay must fail closed with 409.
        mismatched_replay = client.post(
            f"/api/ingestion/staging/{delivery_key}/emit",
            json={**_emit_payload(), "proposition": "Different proposition text"},
            headers=proposer_headers,
        )
        assert mismatched_replay.status_code == 409

        # Accept the assertion in GRAC, then verify replay reports live "Accepted" state.
        accept_resp = client.post(
            f"/api/assertions/{assertion_id}/decisions",
            json={"to_state": "Accepted", "expected_sequence": 1, "rationale": "Accepted in GRAC"},
            headers=reviewer_headers,
        )
        assert accept_resp.status_code == 200

        live_replay = client.post(
            f"/api/ingestion/staging/{delivery_key}/emit",
            json=_emit_payload(),
            headers=proposer_headers,
        )
        assert live_replay.status_code == 200
        assert live_replay.json()["idempotent_replay"] is True
        assert live_replay.json()["assertion_state"] == "Accepted"

    @staticmethod
    def test_emit_rejects_naive_and_non_utc_effective_from_with_422(client: TestClient) -> None:
        """Emit request rejects naive and non-UTC effective_from datetimes at the Pydantic boundary."""
        proposer_headers = _tenant_headers("proposer_a", "tenant-alpha")

        naive_resp = client.post(
            "/api/ingestion/staging/dk-utc-check/emit",
            json={**_emit_payload(), "effective_from": "2026-12-01T00:00:00"},
            headers=proposer_headers,
        )
        assert naive_resp.status_code == 422

        non_utc_tz = timezone(timedelta(hours=2))
        non_utc_resp = client.post(
            "/api/ingestion/staging/dk-utc-check/emit",
            json={**_emit_payload(), "effective_from": datetime(2026, 12, 1, 2, 0, tzinfo=non_utc_tz).isoformat()},
            headers=proposer_headers,
        )
        assert non_utc_resp.status_code == 422

    @staticmethod
    def test_stage_rejects_path_unsafe_identifiers_with_422(client: TestClient) -> None:
        """Path separators in delivery_key or staging_id fail closed with 422."""
        proposer_headers = _tenant_headers("proposer_a", "tenant-alpha")

        slash_dk = client.post(
            "/api/ingestion/staging",
            json=_stage_payload(delivery_key="bad/delivery/key"),
            headers=proposer_headers,
        )
        assert slash_dk.status_code == 422

        slash_sid = client.post(
            "/api/ingestion/staging",
            json={**_stage_payload(delivery_key="dk-ok-001"), "staging_id": "bad/staging"},
            headers=proposer_headers,
        )
        assert slash_sid.status_code == 422

    @staticmethod
    def test_staging_routes_enforce_server_bindings_reject_default_and_block_unresolved_graph_collision(
        client: TestClient,
        staging_repo: AirlockStagingRepository,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Staging/outbox routes reject stale bindings, reserved default tenant, and unresolved graph collisions."""
        # Reserved "default" tenant fails closed even when TENANT_ISOLATION_ENFORCED=false.
        monkeypatch.setenv("TENANT_ISOLATION_ENFORCED", "false")
        monkeypatch.setenv("TENANT_USER_BINDINGS", "proposer_a:default")
        get_settings.cache_clear()
        default_headers = _tenant_headers("proposer_a", "default")
        assert (
            client.post(
                "/api/ingestion/staging", json=_stage_payload(delivery_key="dk-def"), headers=default_headers
            ).status_code
            == 403
        )
        assert client.get("/api/ingestion/staging", headers=default_headers).status_code == 403

        # Restore valid bindings and stage + approve an item whose target deterministic ID already exists UNRESOLVED.
        monkeypatch.setenv("TENANT_USER_BINDINGS", "proposer_a:tenant-alpha,admin:tenant-alpha")
        get_settings.cache_clear()
        proposer_headers = _tenant_headers("proposer_a", "tenant-alpha")
        reviewer_headers = _tenant_headers("admin", "tenant-alpha")
        delivery_key = "dk-unresolved-collision-001"
        target_id = derive_deterministic_assertion_id("tenant-alpha", delivery_key)

        with _assertion_repository_session() as graph_session:
            RelationshipAssertionRepository(graph_session).propose(
                AssertionProposal(
                    assertion_id=target_id,
                    predicate_id="financial.bond.issuer_reference@1",
                    subject_id="AAPL_BOND_2030",
                    object_id="AAPL",
                    method_id="bond.issuer_id.resolution@1",
                    proposition="Unresolved legacy assertion",
                    effective_from=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
                    confidence_status="assessed",
                    confidence_bp=9500,
                    confidence_type="calibrated",
                    confidence_method="airlock_staging_v1",
                ),
                build_proposer_authority_context("proposer_a"),
            )
            graph_session.commit()

        stage_resp = client.post(
            "/api/ingestion/staging", json=_stage_payload(delivery_key=delivery_key), headers=proposer_headers
        )
        assert stage_resp.status_code == 200
        assert stage_resp.headers.get("cache-control") == "no-store"
        staging_id = stage_resp.json()["staging_id"]
        assert (
            client.post(
                f"/api/ingestion/staging/{staging_id}/decision",
                json={"decision": "approve", "rationale": "Approved before collision check"},
                headers=reviewer_headers,
            ).status_code
            == 200
        )

        emit_collision = client.post(
            f"/api/ingestion/staging/{delivery_key}/emit",
            json=_emit_payload(),
            headers=proposer_headers,
        )
        assert emit_collision.status_code == 409
        assert "Unresolved legacy assertion" not in emit_collision.text
        # Staging item MUST remain APPROVED_PENDING_EMIT without acknowledgement.
        after = staging_repo.get_by_delivery_key(tenant_id="tenant-alpha", delivery_key=delivery_key)
        assert after is not None
        assert after.state == "APPROVED_PENDING_EMIT"
        assert after.emitted_assertion_id is None

        # Stale tenant binding on staging emit/get must fail closed with 403.
        monkeypatch.setenv("TENANT_USER_BINDINGS", "proposer_a:tenant-gamma,admin:tenant-alpha")
        assert client.get(f"/api/ingestion/staging/{staging_id}", headers=proposer_headers).status_code == 403
        assert (
            client.post(
                f"/api/ingestion/staging/{delivery_key}/emit",
                json=_emit_payload(),
                headers=proposer_headers,
            ).status_code
            == 403
        )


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
            """Record an unexpected SQLite schema-DDL call on a PostgreSQL engine."""
            nonlocal ddl_called
            ddl_called = True

        fake_pg_engine = SimpleNamespace(
            url=make_url("postgresql+psycopg://user:pass@localhost:5432/coord"),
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

    @staticmethod
    def test_sqlite_fallback_isolates_staging_url_from_graph_file(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When staging falls back to a SQLite graph file, URL resolution isolates it to a sibling file."""
        graph_path = tmp_path / "shared_graph.db"
        graph_url = f"sqlite:///{graph_path.as_posix()}"
        monkeypatch.delenv("COORDINATION_DATABASE_URL", raising=False)
        monkeypatch.setattr(
            ingestion_router,
            "get_graph_lifecycle_settings",
            lambda: SimpleNamespace(
                coordination_database_url=None,
                asset_graph_database_url=graph_url,
                database_url=None,
                env="development",
                vercel_env=None,
            ),
        )
        resolved_staging = ingestion_router._resolve_airlock_staging_persistence_url()
        assert resolved_staging != graph_url
        assert resolved_staging.endswith("shared_graph_airlock_staging.db")

        # Also verify when coordination_database_url equals database_url (settings.py default fallback),
        # staging prefers asset_graph_database_url (isolated to sibling) rather than auth DATABASE_URL.
        auth_url = f"sqlite:///{(tmp_path / 'auth.db').as_posix()}"
        monkeypatch.setattr(
            ingestion_router,
            "get_graph_lifecycle_settings",
            lambda: SimpleNamespace(
                coordination_database_url=auth_url,
                asset_graph_database_url=graph_url,
                database_url=auth_url,
                env="development",
                vercel_env=None,
            ),
        )
        resolved_with_auth_fallback = ingestion_router._resolve_airlock_staging_persistence_url()
        assert resolved_with_auth_fallback.endswith("shared_graph_airlock_staging.db")


def test_historical_staging_binding_propagates_through_production_routes(client, staging_repo, monkeypatch):
    """Use a verified server key for read, authorized retry, review and idempotent drain."""
    from src.ingestion.staging_models import AirlockStagingCreate
    from tests.unit.ingestion.test_airlock_staging_outbox import seed_historical_staging_item

    payload = _stage_payload(delivery_key="historic-route-key")
    digest = seed_historical_staging_item(
        staging_repo,
        AirlockStagingCreate(
            **payload, tenant_id="tenant-alpha", actor_id="proposer_a", staging_id="historic-route-id"
        ),
        "Tenant-Alpha",
    )
    monkeypatch.setenv(
        "TENANT_USER_BINDINGS",
        "proposer_a:Tenant-Alpha,admin:Tenant-Alpha,proposer_b:tenant-beta,beta_admin:tenant-beta",
    )
    proposer = _tenant_headers("proposer_a", "tenant-alpha")
    reviewer = _tenant_headers("admin", "tenant-alpha")
    foreign = _tenant_headers("proposer_b", "tenant-beta")
    base = "/api/ingestion/staging"
    detail = f"{base}/historic-route-id"
    assert client.get(detail, headers=foreign).status_code == 404
    fetched = client.get(detail, headers=proposer)
    assert fetched.status_code == 200
    assert fetched.json()["tenant_id"] == "Tenant-Alpha"
    retry = client.post(base, json={**payload, "envelope_digest_sha256": digest}, headers=proposer)
    assert retry.status_code == 200
    assert retry.json()["staging_id"] == "historic-route-id"
    assert retry.json()["envelope_digest_sha256"] == digest
    assert client.get(base, headers=proposer).json()["total"] == 1
    approved = client.post(
        f"{detail}/decision",
        json={"decision": "approve", "rationale": "verified historical input"},
        headers=reviewer,
    )
    assert approved.status_code == 200
    emitted_results = []
    for _ in range(2):
        emitted = client.post(
            f"{base}/historic-route-key/emit",
            json=_emit_payload(expected_digest_sha256=digest),
            headers=proposer,
        )
        assert emitted.status_code == 200
        emitted_results.append(emitted.json())
    first, replay = emitted_results
    assert first["assertion_id"] == derive_deterministic_assertion_id("Tenant-Alpha", "historic-route-key")
    assert replay["assertion_id"] == first["assertion_id"]
    assert replay["event_id"] == first["event_id"]
    assert first["idempotent_replay"] is False
    assert replay["idempotent_replay"] is True
    monkeypatch.setenv("TENANT_USER_BINDINGS", "proposer_a:Tenant-Alpha,proposer_b:tenant-alpha")
    assert client.get(detail, headers=proposer).status_code == 403


def test_mixed_case_server_binding_denies_canonical_only_history(client, staging_repo, monkeypatch):
    """Production routes never disclose or retry a row solely on folded spelling."""
    from src.ingestion.staging_models import AirlockStagingCreate
    from tests.unit.ingestion.test_airlock_staging_outbox import seed_historical_staging_item

    payload = _stage_payload(delivery_key="canonical-only-delivery")
    digest = seed_historical_staging_item(
        staging_repo,
        AirlockStagingCreate(
            **payload, tenant_id="tenant-alpha", actor_id="proposer_a", staging_id="canonical-only-id"
        ),
        "tenant-alpha",
    )
    monkeypatch.setenv("TENANT_USER_BINDINGS", "proposer_a:Tenant-Alpha")
    headers = _tenant_headers("proposer_a", "tenant-alpha")
    base = "/api/ingestion/staging"
    responses = (
        client.get(base, headers=headers),
        client.get(f"{base}/canonical-only-id", headers=headers),
        client.post(base, json={**payload, "envelope_digest_sha256": digest}, headers=headers),
    )
    for response in responses:
        assert response.status_code == 403
        assert "canonical-only-id" not in response.text
        assert digest not in response.text
    rows, total = staging_repo.list_items(tenant_id="tenant-alpha")
    assert total == 1
    assert rows[0].delivery_key == "canonical-only-delivery"
    assert rows[0].envelope_digest_sha256 == digest
