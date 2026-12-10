# ruff: noqa: S101
"""Cross-tenant isolation tests for Ingestion Airlock and GRAC Assertion command routes."""

from __future__ import annotations

from collections.abc import Iterator
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from api.auth import create_access_token
from api.main import app
from api.metrics import AUTH_ACCESS_DENIED_TOTAL
from api.routers.ingestion import reset_ingestion_runtime_state
from src.config.settings import get_settings

# Import shared assertion/ingestion test fixtures locally so autouse stays scoped to this module.
from tests.unit.api_assertion_test_support import (
    _decision_payload,
    _headers,
    _proposal_payload,
    _supersession_headers,
    configure_graph_persistence,
    initialize_assertion_store,
    seed_users,
)

_ = (configure_graph_persistence, initialize_assertion_store, seed_users)


@pytest.fixture
def client() -> TestClient:
    """Return a FastAPI test client."""
    return TestClient(app)


def _tenant_token(username: str, tenant_id: str) -> str:
    """Create a JWT bearer token bound to a specific tenant_id."""
    return create_access_token({"sub": username, "tenant_id": tenant_id})


@pytest.fixture(autouse=True)
def _reset_state_and_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Reset singleton ingestion state and settings cache around every test."""
    reset_ingestion_runtime_state()
    monkeypatch.setenv("REBUILD_OPERATOR_USERNAMES", "admin")
    monkeypatch.setenv("TENANT_ISOLATION_ENFORCED", "true")
    get_settings.cache_clear()
    assert get_settings().tenant_isolation_enforced is True
    yield
    reset_ingestion_runtime_state()
    get_settings.cache_clear()


class TestIngestionTenantIsolation:
    """Verify TenantContext enforcement and idempotency scoping across ingestion routes."""

    @staticmethod
    def test_batch_route_rejects_cross_tenant_and_malformed_headers(client) -> None:
        """POST /api/ingestion/batches allows matching tenant, rejects cross-tenant (403) and malformed (400)."""
        alpha_token = _tenant_token("proposer_a", "tenant-alpha")
        payload = [
            {
                "subject": "AAPL_BOND_2030",
                "object": "AAPL",
                "predicate": "bond_issuer",
                "effective_from": "2026-12-01T00:00:00Z",
            }
        ]

        ok_resp = client.post(
            "/api/ingestion/batches?source_id=tenant_batch&dry_run=true",
            json=payload,
            headers={**_headers(alpha_token), "X-Tenant-ID": "tenant-alpha"},
        )
        assert ok_resp.status_code == 200

        bad_resp = client.post(
            "/api/ingestion/batches?source_id=tenant_batch&dry_run=true",
            json=payload,
            headers={**_headers(alpha_token), "X-Tenant-ID": "invalid tenant!!"},
        )
        assert bad_resp.status_code == 400

        before = AUTH_ACCESS_DENIED_TOTAL.labels(required_role="tenant_boundary")._value.get()
        denied_resp = client.post(
            "/api/ingestion/batches?source_id=tenant_batch&dry_run=true",
            json=payload,
            headers={**_headers(alpha_token), "X-Tenant-ID": "tenant-beta"},
        )
        after = AUTH_ACCESS_DENIED_TOTAL.labels(required_role="tenant_boundary")._value.get()
        assert denied_resp.status_code == 403
        assert denied_resp.json()["detail"] == "Cross-tenant access denied."
        assert after == before + 1

    @staticmethod
    def test_batch_idempotency_key_is_scoped_by_tenant_and_actor(client) -> None:
        """Identical Idempotency-Key values from distinct tenants never collide."""
        alpha_token = _tenant_token("proposer_a", "tenant-alpha")
        beta_token = _tenant_token("proposer_a", "tenant-beta")
        shared_key = "shared-idem-key-001"

        alpha_payload = [
            {
                "subject": "AAPL_BOND_2030",
                "object": "AAPL",
                "predicate": "bond_issuer",
                "effective_from": "2026-12-01T00:00:00Z",
            }
        ]
        beta_payload = [
            {
                "subject": "AAPL_BOND_2030",
                "object": "AAPL",
                "predicate": "bond_issuer",
                "effective_from": "2026-12-02T00:00:00Z",
            }
        ]

        alpha_resp = client.post(
            "/api/ingestion/batches?source_id=idem_scope&dry_run=true",
            json=alpha_payload,
            headers={**_headers(alpha_token), "X-Tenant-ID": "tenant-alpha", "Idempotency-Key": shared_key},
        )
        assert alpha_resp.status_code == 200

        # Same username and same Idempotency-Key under a different tenant with a different payload must succeed.
        beta_resp = client.post(
            "/api/ingestion/batches?source_id=idem_scope&dry_run=true",
            json=beta_payload,
            headers={**_headers(beta_token), "X-Tenant-ID": "tenant-beta", "Idempotency-Key": shared_key},
        )
        assert beta_resp.status_code == 200

        # Same tenant + same username + same Idempotency-Key + different payload must still conflict (409).
        conflict_resp = client.post(
            "/api/ingestion/batches?source_id=idem_scope&dry_run=true",
            json=beta_payload,
            headers={**_headers(alpha_token), "X-Tenant-ID": "tenant-alpha", "Idempotency-Key": shared_key},
        )
        assert conflict_resp.status_code == 409

    @staticmethod
    def test_ndjson_stream_enforces_tenant_boundary(client) -> None:
        """POST /api/ingestion/packets/stream allows matching tenant and denies cross-tenant with 403."""
        alpha_token = _tenant_token("proposer_a", "tenant-alpha")
        body = (
            b'{"subject": "AAPL_BOND_2030", "object": "AAPL", '
            b'"predicate": "bond_issuer", "effective_from": "2026-12-01T00:00:00Z"}\n'
        )

        ok_resp = client.post(
            "/api/ingestion/packets/stream?source_id=tenant_stream&dry_run=true",
            content=body,
            headers={
                **_headers(alpha_token),
                "X-Tenant-ID": "tenant-alpha",
                "Content-Type": "application/x-ndjson",
            },
        )
        assert ok_resp.status_code == 200

        denied_resp = client.post(
            "/api/ingestion/packets/stream?source_id=tenant_stream&dry_run=true",
            content=body,
            headers={
                **_headers(alpha_token),
                "X-Tenant-ID": "tenant-beta",
                "Content-Type": "application/x-ndjson",
            },
        )
        assert denied_resp.status_code == 403

    @staticmethod
    def test_quarantine_route_enforces_tenant_boundary(client) -> None:
        """GET /api/ingestion/quarantine allows matching tenant operator and rejects cross-tenant with 403."""
        admin_alpha = _tenant_token("admin", "tenant-alpha")

        ok_resp = client.get(
            "/api/ingestion/quarantine",
            headers={**_headers(admin_alpha), "X-Tenant-ID": "tenant-alpha"},
        )
        assert ok_resp.status_code == 200

        denied_resp = client.get(
            "/api/ingestion/quarantine",
            headers={**_headers(admin_alpha), "X-Tenant-ID": "tenant-beta"},
        )
        assert denied_resp.status_code == 403

    @staticmethod
    def test_websocket_enforces_tenant_header_match(client) -> None:
        """WebSocket ingestion accepts matching X-Tenant-ID and closes with 1008 on cross-tenant/malformed headers."""
        alpha_token = _tenant_token("proposer_a", "tenant-alpha")

        with (
            pytest.raises(WebSocketDisconnect) as cross_exc,
            client.websocket_connect(
                "/api/ingestion/ws/packets?source_id=ws_tenant",
                headers={**_headers(alpha_token), "X-Tenant-ID": "tenant-beta"},
            ),
        ):
            pass
        assert cross_exc.value.code == 1008

        with (
            pytest.raises(WebSocketDisconnect) as malformed_exc,
            client.websocket_connect(
                "/api/ingestion/ws/packets?source_id=ws_tenant",
                headers={**_headers(alpha_token), "X-Tenant-ID": "bad tenant!!"},
            ),
        ):
            pass
        assert malformed_exc.value.code == 1008

        # Malformed blank tenant_id claim in JWT must fail closed (1008) rather than falling back to default.
        blank_claim_token = create_access_token({"sub": "proposer_a", "tenant_id": "   "})
        with (
            pytest.raises(WebSocketDisconnect) as blank_claim_exc,
            client.websocket_connect(
                "/api/ingestion/ws/packets?source_id=ws_tenant",
                headers={**_headers(blank_claim_token), "X-Tenant-ID": "default"},
            ),
        ):
            pass
        assert blank_claim_exc.value.code == 1008

        with client.websocket_connect(
            "/api/ingestion/ws/packets?source_id=ws_tenant",
            headers={**_headers(alpha_token), "X-Tenant-ID": "tenant-alpha"},
        ) as ws:
            ws.send_text('{"subj":"AAPL_BOND_2030","issr":"AAPL","pred":"bond_issuer","as_of":"2026-09-01T00:00:00Z"}')
            ack = ws.receive_json()
            assert ack["outcome"] in {"proposed", "idempotent_reuse"}


class TestAssertionCommandTenantIsolation:
    """Verify TenantContext enforcement on authenticated GRAC assertion command routes."""

    @staticmethod
    def test_create_decide_and_supersede_enforce_tenant_boundaries(client) -> None:
        """All three authenticated assertion command routes fail closed with 403 on cross-tenant requests."""
        proposer_alpha = _tenant_token("proposer_a", "tenant-alpha")
        proposer_beta = _tenant_token("proposer_b", "tenant-beta")
        reviewer_alpha = _tenant_token("admin", "tenant-alpha")

        pred_id = str(uuid4())
        succ_id = str(uuid4())

        # 1. POST /api/assertions: cross-tenant rejected with 403; matching tenant succeeds.
        denied_create = client.post(
            "/api/assertions",
            json=_proposal_payload(pred_id),
            headers={**_headers(proposer_alpha), "X-Tenant-ID": "tenant-beta"},
        )
        assert denied_create.status_code == 403

        ok_create = client.post(
            "/api/assertions",
            json=_proposal_payload(pred_id),
            headers={**_headers(proposer_alpha), "X-Tenant-ID": "tenant-alpha"},
        )
        assert ok_create.status_code == 200

        # 2. POST /api/assertions/{id}/decisions: cross-tenant rejected with 403; matching tenant succeeds.
        denied_decide = client.post(
            f"/api/assertions/{pred_id}/decisions",
            json=_decision_payload("Accepted", 1, "Cross-tenant attempt"),
            headers={**_headers(reviewer_alpha), "X-Tenant-ID": "tenant-beta"},
        )
        assert denied_decide.status_code == 403

        ok_decide = client.post(
            f"/api/assertions/{pred_id}/decisions",
            json=_decision_payload("Accepted", 1, "Same-tenant acceptance"),
            headers={**_headers(reviewer_alpha), "X-Tenant-ID": "tenant-alpha"},
        )
        assert ok_decide.status_code == 200

        # 3. POST /api/assertions/{id}/supersessions: cross-tenant header OR cross-tenant proposer rejected with 403.
        supersession_body = {
            "successor_proposal": _proposal_payload(succ_id),
            "expected_sequence": 2,
            "rationale": "Superseded by updated evidence",
            "accept_rationale": "Accepted successor",
        }

        denied_header_supersede = client.post(
            f"/api/assertions/{pred_id}/supersessions",
            json=supersession_body,
            headers={**_supersession_headers(reviewer_alpha, proposer_alpha), "X-Tenant-ID": "tenant-beta"},
        )
        assert denied_header_supersede.status_code == 403

        denied_proposer_supersede = client.post(
            f"/api/assertions/{pred_id}/supersessions",
            json=supersession_body,
            headers={**_supersession_headers(reviewer_alpha, proposer_beta), "X-Tenant-ID": "tenant-alpha"},
        )
        assert denied_proposer_supersede.status_code == 403

        ok_supersede = client.post(
            f"/api/assertions/{pred_id}/supersessions",
            json=supersession_body,
            headers={**_supersession_headers(reviewer_alpha, proposer_alpha), "X-Tenant-ID": "tenant-alpha"},
        )
        assert ok_supersede.status_code == 200
        assert ok_supersede.json()["state"] == "Superseded"

    @staticmethod
    def test_enforcement_disabled_preserves_default_behavior_and_still_blocks_mismatch(
        client,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When TENANT_ISOLATION_ENFORCED=false, omitted X-Tenant-ID works while mismatched X-Tenant-ID still 403s."""
        monkeypatch.setenv("TENANT_ISOLATION_ENFORCED", "false")
        get_settings.cache_clear()
        assert get_settings().tenant_isolation_enforced is False

        default_token = create_access_token({"sub": "proposer_a"})
        admin_default_token = create_access_token({"sub": "admin"})
        assertion_id = str(uuid4())

        ok_resp = client.post(
            "/api/assertions",
            json=_proposal_payload(assertion_id),
            headers=_headers(default_token),
        )
        assert ok_resp.status_code == 200

        denied_resp = client.post(
            "/api/assertions",
            json=_proposal_payload(str(uuid4())),
            headers={**_headers(default_token), "X-Tenant-ID": "tenant-beta"},
        )
        assert denied_resp.status_code == 403

        # Ingestion routes also preserve default-tenant behavior (including idempotency replay) when disabled.
        batch_payload = [
            {
                "subject": "AAPL_BOND_2030",
                "object": "AAPL",
                "predicate": "bond_issuer",
                "effective_from": "2026-12-01T00:00:00Z",
            }
        ]
        idem_headers = {**_headers(default_token), "Idempotency-Key": "default-tenant-idem-001"}
        batch_ok = client.post(
            "/api/ingestion/batches?source_id=default_batch&dry_run=true",
            json=batch_payload,
            headers=idem_headers,
        )
        assert batch_ok.status_code == 200
        batch_replay = client.post(
            "/api/ingestion/batches?source_id=default_batch&dry_run=true",
            json=batch_payload,
            headers=idem_headers,
        )
        assert batch_replay.status_code == 200
        assert batch_replay.json() == batch_ok.json()
        batch_denied = client.post(
            "/api/ingestion/batches?source_id=default_batch&dry_run=true",
            json=batch_payload,
            headers={**_headers(default_token), "X-Tenant-ID": "tenant-beta"},
        )
        assert batch_denied.status_code == 403

        stream_body = (
            b'{"subject": "AAPL_BOND_2030", "object": "AAPL", '
            b'"predicate": "bond_issuer", "effective_from": "2026-12-01T00:00:00Z"}\n'
        )
        stream_ok = client.post(
            "/api/ingestion/packets/stream?source_id=default_stream&dry_run=true",
            content=stream_body,
            headers={**_headers(default_token), "Content-Type": "application/x-ndjson"},
        )
        assert stream_ok.status_code == 200
        stream_denied = client.post(
            "/api/ingestion/packets/stream?source_id=default_stream&dry_run=true",
            content=stream_body,
            headers={**_headers(default_token), "X-Tenant-ID": "tenant-beta", "Content-Type": "application/x-ndjson"},
        )
        assert stream_denied.status_code == 403

        quarantine_ok = client.get("/api/ingestion/quarantine", headers=_headers(admin_default_token))
        assert quarantine_ok.status_code == 200
        quarantine_denied = client.get(
            "/api/ingestion/quarantine",
            headers={**_headers(admin_default_token), "X-Tenant-ID": "tenant-beta"},
        )
        assert quarantine_denied.status_code == 403
