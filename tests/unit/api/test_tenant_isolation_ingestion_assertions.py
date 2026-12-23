# ruff: noqa: S101
"""Cross-tenant isolation tests for Ingestion Airlock and GRAC Assertion command routes."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from api.auth import UserRepository, create_access_token, get_password_hash
from api.database import execute
from api.main import app
from api.metrics import AUTH_ACCESS_DENIED_TOTAL
from api.rate_limit import limiter
from api.routers.assertions import _assertion_repository_session
from api.routers.ingestion import reset_ingestion_runtime_state
from src.config.settings import get_settings
from src.data.relationship_assertion_db_models import GRAC_TABLE_NAMES, RelationshipAssertionORM
from src.data.resource_authority import bind_tenant_identity_authority
from src.data.tenant_identity_authority import insert_transition
from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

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

TENANT_ALPHA = "tid_" + "a" * 32
TENANT_BETA = "tid_" + "b" * 32


@pytest.fixture
def client() -> TestClient:
    """Return a FastAPI test client."""
    return TestClient(app)


def _tenant_token(username: str, tenant_id: str) -> str:
    """Create a JWT bearer token bound to a specific tenant_id."""
    return create_access_token({"sub": username, "tenant_id": tenant_id})


@pytest.fixture(autouse=True)
def _reset_state_and_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Reset singleton ingestion state, settings cache, and T1 authority harness around every test."""
    reset_ingestion_runtime_state()
    harness = T1CustodyHarness(tmp_path / "t1_isolation")
    with harness.engine.begin() as db:
        insert_transition(db, "tenant_identity_registry", {"tenant_id": TENANT_ALPHA, "registration_ref": "alpha"})
        insert_transition(db, "tenant_identity_registry", {"tenant_id": TENANT_BETA, "registration_ref": "beta"})
    _, p_proposer_a = harness.register_human("proposer_a")
    _, p_admin = harness.register_human("admin")
    _, p_proposer_b = harness.register_human("proposer_b")
    g_proposer_a = harness.grant(TENANT_ALPHA, p_proposer_a, ref="g-proposer-a")
    g_admin = harness.grant(TENANT_ALPHA, p_admin, ref="g-admin")
    g_proposer_b = harness.grant(TENANT_BETA, p_proposer_b, ref="g-proposer-b")
    harness.publish_checkpoint()
    app.state.t4_harness = harness
    app.state.t4_principals = {
        "proposer_a": p_proposer_a,
        "admin": p_admin,
        "proposer_b": p_proposer_b,
    }
    app.state.t4_grants = {
        "proposer_a": g_proposer_a,
        "admin": g_admin,
        "proposer_b": g_proposer_b,
    }
    monkeypatch.setenv("REBUILD_OPERATOR_USERNAMES", "admin")
    monkeypatch.setenv("TENANT_ISOLATION_ENFORCED", "true")
    get_settings.cache_clear()
    assert get_settings().tenant_isolation_enforced is True
    try:
        with bind_tenant_identity_authority(harness.config()):
            yield
    finally:
        harness.close()
        reset_ingestion_runtime_state()
        get_settings.cache_clear()


class TestIngestionTenantIsolation:
    """Verify server-owned tenant authority and idempotency scoping across ingestion routes."""

    @staticmethod
    def test_batch_route_rejects_cross_tenant_and_malformed_headers(
        client,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """POST /api/ingestion/batches allows matching tenant, rejects cross-tenant (403) and malformed (400)."""
        _ = monkeypatch
        alpha_token = _tenant_token("proposer_a", TENANT_ALPHA)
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
            headers={**_headers(alpha_token), "X-Tenant-ID": TENANT_ALPHA},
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
            headers={**_headers(alpha_token), "X-Tenant-ID": TENANT_BETA},
        )
        after = AUTH_ACCESS_DENIED_TOTAL.labels(required_role="tenant_boundary")._value.get()
        assert denied_resp.status_code == 403
        assert denied_resp.json()["detail"] == "Cross-tenant access denied."
        assert after == before + 1

    @staticmethod
    def test_batch_idempotency_key_is_scoped_by_tenant_and_actor(
        client,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Identical Idempotency-Key values from distinct server-bound tenants never collide."""
        _ = monkeypatch
        harness = app.state.t4_harness
        alpha_token = _tenant_token("proposer_a", TENANT_ALPHA)
        beta_token = _tenant_token("proposer_b", TENANT_BETA)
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
            headers={**_headers(alpha_token), "X-Tenant-ID": TENANT_ALPHA, "Idempotency-Key": shared_key},
        )
        assert alpha_resp.status_code == 200

        # Distinct bound tenant using the same Idempotency-Key with a different payload must succeed.
        beta_resp = client.post(
            "/api/ingestion/batches?source_id=idem_scope&dry_run=true",
            json=beta_payload,
            headers={**_headers(beta_token), "X-Tenant-ID": TENANT_BETA, "Idempotency-Key": shared_key},
        )
        assert beta_resp.status_code == 200

        # Same actor rebound to a second tenant using the same Idempotency-Key + different payload must not collide.
        harness.revoke(app.state.t4_grants["proposer_a"], ref="rebind-to-beta")
        g_rebound = harness.grant(TENANT_BETA, app.state.t4_principals["proposer_a"], ref="rebind-grant-beta")
        harness.publish_checkpoint()
        rebound_same_actor_token = _tenant_token("proposer_a", TENANT_BETA)
        rebound_resp = client.post(
            "/api/ingestion/batches?source_id=idem_scope&dry_run=true",
            json=beta_payload,
            headers={**_headers(rebound_same_actor_token), "X-Tenant-ID": TENANT_BETA, "Idempotency-Key": shared_key},
        )
        assert rebound_resp.status_code == 200

        # Restore proposer_a to TENANT_ALPHA and confirm same-tenant conflict still returns 409.
        harness.revoke(g_rebound, ref="restore-to-alpha")
        harness.grant(TENANT_ALPHA, app.state.t4_principals["proposer_a"], ref="restore-grant-alpha")
        harness.publish_checkpoint()

        # Same tenant + same username + same Idempotency-Key + different payload must still conflict (409).
        conflict_resp = client.post(
            "/api/ingestion/batches?source_id=idem_scope&dry_run=true",
            json=beta_payload,
            headers={**_headers(alpha_token), "X-Tenant-ID": TENANT_ALPHA, "Idempotency-Key": shared_key},
        )
        assert conflict_resp.status_code == 409

    @staticmethod
    def test_ndjson_stream_enforces_tenant_boundary(
        client,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """POST /api/ingestion/packets/stream allows matching tenant and denies cross-tenant with 403."""
        _ = monkeypatch
        alpha_token = _tenant_token("proposer_a", TENANT_ALPHA)
        body = (
            b'{"subject": "AAPL_BOND_2030", "object": "AAPL", '
            b'"predicate": "bond_issuer", "effective_from": "2026-12-01T00:00:00Z"}\n'
        )

        ok_resp = client.post(
            "/api/ingestion/packets/stream?source_id=tenant_stream&dry_run=true",
            content=body,
            headers={
                **_headers(alpha_token),
                "X-Tenant-ID": TENANT_ALPHA,
                "Content-Type": "application/x-ndjson",
            },
        )
        assert ok_resp.status_code == 200

        denied_resp = client.post(
            "/api/ingestion/packets/stream?source_id=tenant_stream&dry_run=true",
            content=body,
            headers={
                **_headers(alpha_token),
                "X-Tenant-ID": TENANT_BETA,
                "Content-Type": "application/x-ndjson",
            },
        )
        assert denied_resp.status_code == 403

    @staticmethod
    def test_quarantine_route_enforces_tenant_boundary(
        client,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """GET /api/ingestion/quarantine allows matching tenant operator and rejects cross-tenant with 403."""
        _ = monkeypatch
        admin_alpha = _tenant_token("admin", TENANT_ALPHA)

        ok_resp = client.get(
            "/api/ingestion/quarantine",
            headers={**_headers(admin_alpha), "X-Tenant-ID": TENANT_ALPHA},
        )
        assert ok_resp.status_code == 200

        denied_resp = client.get(
            "/api/ingestion/quarantine",
            headers={**_headers(admin_alpha), "X-Tenant-ID": TENANT_BETA},
        )
        assert denied_resp.status_code == 403

    @staticmethod
    def test_websocket_enforces_tenant_header_match(
        client,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """WebSocket ingestion accepts matching X-Tenant-ID and closes with 1008 on cross-tenant/malformed headers."""
        _ = monkeypatch
        alpha_token = _tenant_token("proposer_a", TENANT_ALPHA)

        with (
            pytest.raises(WebSocketDisconnect) as cross_exc,
            client.websocket_connect(
                "/api/ingestion/ws/packets?source_id=ws_tenant",
                headers={**_headers(alpha_token), "X-Tenant-ID": TENANT_BETA},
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
            headers={**_headers(alpha_token), "X-Tenant-ID": TENANT_ALPHA},
        ) as ws:
            ws.send_text('{"subj":"AAPL_BOND_2030","issr":"AAPL","pred":"bond_issuer","as_of":"2026-09-01T00:00:00Z"}')
            ack = ws.receive_json()
            assert ack["outcome"] in {"proposed", "idempotent_reuse"}


class TestAssertionCommandTenantIsolation:
    """Verify TenantContext enforcement on authenticated GRAC assertion command routes."""

    @staticmethod
    def test_create_decide_and_supersede_enforce_tenant_boundaries(
        client,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """All three authenticated assertion command routes fail closed with 403 on cross-tenant requests."""
        monkeypatch.setenv("ANALYST_USERNAMES", "proposer_a,proposer_b")
        proposer_alpha = _tenant_token("proposer_a", TENANT_ALPHA)
        proposer_beta = _tenant_token("proposer_b", TENANT_BETA)
        reviewer_alpha = _tenant_token("admin", TENANT_ALPHA)

        pred_id = str(uuid4())
        succ_id = str(uuid4())

        # 1. POST /api/assertions: cross-tenant rejected with 403; matching tenant succeeds.
        denied_create = client.post(
            "/api/assertions",
            json=_proposal_payload(pred_id),
            headers={**_headers(proposer_alpha), "X-Tenant-ID": TENANT_BETA},
        )
        assert denied_create.status_code == 403

        ok_create = client.post(
            "/api/assertions",
            json=_proposal_payload(pred_id),
            headers={**_headers(proposer_alpha), "X-Tenant-ID": TENANT_ALPHA},
        )
        assert ok_create.status_code == 200

        # 2. POST /api/assertions/{id}/decisions: cross-tenant rejected with 403; matching tenant succeeds.
        denied_decide = client.post(
            f"/api/assertions/{pred_id}/decisions",
            json=_decision_payload("Accepted", 1, "Cross-tenant attempt"),
            headers={**_headers(reviewer_alpha), "X-Tenant-ID": TENANT_BETA},
        )
        assert denied_decide.status_code == 403

        ok_decide = client.post(
            f"/api/assertions/{pred_id}/decisions",
            json=_decision_payload("Accepted", 1, "Same-tenant acceptance"),
            headers={**_headers(reviewer_alpha), "X-Tenant-ID": TENANT_ALPHA},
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
            headers={**_supersession_headers(reviewer_alpha, proposer_alpha), "X-Tenant-ID": TENANT_BETA},
        )
        assert denied_header_supersede.status_code == 403

        denied_proposer_supersede = client.post(
            f"/api/assertions/{pred_id}/supersessions",
            json=supersession_body,
            headers={**_supersession_headers(reviewer_alpha, proposer_beta), "X-Tenant-ID": TENANT_ALPHA},
        )
        assert denied_proposer_supersede.status_code == 403

        ok_supersede = client.post(
            f"/api/assertions/{pred_id}/supersessions",
            json=supersession_body,
            headers={**_supersession_headers(reviewer_alpha, proposer_alpha), "X-Tenant-ID": TENANT_ALPHA},
        )
        assert ok_supersede.status_code == 200
        assert ok_supersede.json()["state"] == "Superseded"

    @staticmethod
    def test_enforcement_disabled_preserves_default_behavior_and_still_blocks_mismatch(
        client,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When TENANT_ISOLATION_ENFORCED=false, unbound assertion & ingestion routes fail closed (403)."""
        monkeypatch.setenv("TENANT_ISOLATION_ENFORCED", "false")
        monkeypatch.delenv("TENANT_USER_BINDINGS", raising=False)
        get_settings.cache_clear()
        assert get_settings().tenant_isolation_enforced is False

        # Revoke proposer_a and admin temporarily to verify unbound principals fail closed even when flag=false.
        harness = app.state.t4_harness
        harness.revoke(app.state.t4_grants["proposer_a"], ref="revoke-unbound-proposer")
        harness.revoke(app.state.t4_grants["admin"], ref="revoke-unbound-admin")
        harness.publish_checkpoint()

        default_token = create_access_token({"sub": "proposer_a"})
        admin_default_token = create_access_token({"sub": "admin"})
        assertion_id = str(uuid4())

        # Per C3-2 / C5-1 / T2, missing/revoked authority fails closed even when flag=false.
        unbound_resp = client.post(
            "/api/assertions",
            json=_proposal_payload(assertion_id),
            headers=_headers(default_token),
        )
        assert unbound_resp.status_code == 403

        # Re-grant explicitly bound principals -> succeeds with matching X-Tenant-ID and fails closed on mismatch.
        harness.grant(TENANT_ALPHA, app.state.t4_principals["proposer_a"], ref="regrant-alpha-proposer")
        harness.grant(TENANT_ALPHA, app.state.t4_principals["admin"], ref="regrant-alpha-admin")
        harness.publish_checkpoint()

        bound_alpha_token = _tenant_token("proposer_a", TENANT_ALPHA)
        bound_admin_token = _tenant_token("admin", TENANT_ALPHA)
        matched_assertion_id = str(uuid4())
        matched_resp = client.post(
            "/api/assertions",
            json=_proposal_payload(matched_assertion_id),
            headers={**_headers(bound_alpha_token), "X-Tenant-ID": TENANT_ALPHA},
        )
        assert matched_resp.status_code == 200
        assert matched_resp.json()["assertion_id"] == matched_assertion_id

        mismatched_assertion_id = str(uuid4())
        denied_resp = client.post(
            "/api/assertions",
            json=_proposal_payload(mismatched_assertion_id),
            headers={**_headers(bound_alpha_token), "X-Tenant-ID": TENANT_BETA},
        )
        assert denied_resp.status_code == 403
        assert denied_resp.json()["detail"] == "Cross-tenant access denied."

        # Ingestion routes also fail closed on mismatched/unbound callers and succeed only for bound principals.
        batch_payload = [
            {
                "subject": "AAPL_BOND_2030",
                "object": "AAPL",
                "predicate": "bond_issuer",
                "effective_from": "2026-12-01T00:00:00Z",
            }
        ]
        idem_headers = {**_headers(bound_alpha_token), "Idempotency-Key": "bound-tenant-idem-001"}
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
            headers={**_headers(bound_alpha_token), "X-Tenant-ID": TENANT_BETA},
        )
        assert batch_denied.status_code == 403

        stream_body = (
            b'{"subject": "AAPL_BOND_2030", "object": "AAPL", '
            b'"predicate": "bond_issuer", "effective_from": "2026-12-01T00:00:00Z"}\n'
        )
        stream_ok = client.post(
            "/api/ingestion/packets/stream?source_id=default_stream&dry_run=true",
            content=stream_body,
            headers={**_headers(bound_alpha_token), "Content-Type": "application/x-ndjson"},
        )
        assert stream_ok.status_code == 200
        stream_denied = client.post(
            "/api/ingestion/packets/stream?source_id=default_stream&dry_run=true",
            content=stream_body,
            headers={
                **_headers(bound_alpha_token),
                "X-Tenant-ID": TENANT_BETA,
                "Content-Type": "application/x-ndjson",
            },
        )
        assert stream_denied.status_code == 403

        quarantine_ok = client.get("/api/ingestion/quarantine", headers=_headers(bound_admin_token))
        assert quarantine_ok.status_code == 200
        quarantine_denied = client.get(
            "/api/ingestion/quarantine",
            headers={**_headers(bound_admin_token), "X-Tenant-ID": TENANT_BETA},
        )
        assert quarantine_denied.status_code == 403

        # Unregistered / ungranted accounts still fail closed (403) on ingestion & quarantine even when flag=false.
        unregistered_token = create_access_token({"sub": "unregistered_user"})
        assert client.post(
            "/api/ingestion/batches?source_id=default_batch&dry_run=true",
            json=batch_payload,
            headers=_headers(unregistered_token),
        ).status_code in {401, 403}
        assert client.get("/api/ingestion/quarantine", headers=_headers(admin_default_token)).status_code == 403


@pytest.fixture
def resource_authority_tokens(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    """Issue real login tokens for distinct, explicitly bound tenant principals."""
    beta_reviewer = f"beta-reviewer-{uuid4().hex}"
    users = {
        "alpha_proposer": "proposer_a",
        "alpha_reviewer": "admin",
        "beta_proposer": "proposer_b",
        "beta_reviewer": beta_reviewer,
    }
    harness = app.state.t4_harness
    _, p_beta_rev = harness.register_human(beta_reviewer)
    harness.grant(TENANT_BETA, p_beta_rev, ref=f"g-{beta_reviewer}")
    harness.publish_checkpoint()

    monkeypatch.setenv("REBUILD_OPERATOR_USERNAMES", f"admin,{beta_reviewer}")
    monkeypatch.setenv("ANALYST_USERNAMES", "proposer_a,proposer_b")
    monkeypatch.setenv("STRICT_ASSERTION_PROPOSER_RBAC", "true")
    # Isolate the resource-authority invariant from the unrelated login rate limit.
    monkeypatch.setattr(limiter, "enabled", False)
    get_settings.cache_clear()
    repository = UserRepository()
    repository.create_or_update_user(
        username=beta_reviewer,
        hashed_password=get_password_hash(f"{beta_reviewer}-pw"),
        user_profile={"is_disabled": False},
    )
    try:
        tokens: dict[str, str] = {}
        for principal, username in users.items():
            response = client.post("/token", data={"username": username, "password": f"{username}-pw"})
            assert response.status_code == 200, f"Login failed for {principal}: {response.status_code}"
            tokens[principal] = response.json()["access_token"]
        yield tokens
    finally:
        execute("DELETE FROM user_credentials WHERE username = ?", (beta_reviewer,))
        get_settings.cache_clear()


def _resource_headers(tokens: dict[str, str], principal: str) -> dict[str, str]:
    """Use the matching tenant header, never a spoofed foreign tenant header."""
    tenant_id = TENANT_ALPHA if principal.startswith("alpha_") else TENANT_BETA
    return {**_headers(tokens[principal]), "X-Tenant-ID": tenant_id}


def _durable_authority_snapshot() -> dict[str, list[tuple[object, ...]]]:
    """Read complete durable GRAC and graph-edge rows from the isolated test store."""
    metadata = RelationshipAssertionORM.metadata
    with _assertion_repository_session() as session:
        return {
            name: [
                tuple(row)
                for row in session.execute(select(metadata.tables[name]).order_by(metadata.tables[name].c.id))
            ]
            for name in (*GRAC_TABLE_NAMES, "asset_relationships")
        }


def _create_alpha_assertion(client: TestClient, tokens: dict[str, str], *, accepted: bool = False) -> str:
    """Create a tenant-originated assertion and optionally accept it in its own tenant."""
    assertion_id = str(uuid4())
    created = client.post(
        "/api/assertions",
        json=_proposal_payload(assertion_id),
        headers=_resource_headers(tokens, "alpha_proposer"),
    )
    assert created.status_code == 200
    if accepted:
        decision = client.post(
            f"/api/assertions/{assertion_id}/decisions",
            json=_decision_payload("Accepted", 1, "Same-tenant setup"),
            headers=_resource_headers(tokens, "alpha_reviewer"),
        )
        assert decision.status_code == 200
    return assertion_id


class TestAssertionResourceAuthority:
    """Specify the approved tenant-private resource boundary with real authenticated identities."""

    @staticmethod
    @pytest.mark.parametrize("foreign", [False, True], ids=["same-tenant", "foreign-tenant"])
    @pytest.mark.parametrize("to_state", ["Accepted", "Retracted"])
    def test_decision_requires_resource_authority(
        client: TestClient, resource_authority_tokens: dict[str, str], foreign: bool, to_state: str
    ) -> None:
        """A valid operator may decide its own tenant's assertion, not a foreign one."""
        accepted = to_state == "Retracted"
        assertion_id = _create_alpha_assertion(client, resource_authority_tokens, accepted=accepted)
        reviewer = "beta_reviewer" if foreign else "alpha_reviewer"
        before = _durable_authority_snapshot()
        response = client.post(
            f"/api/assertions/{assertion_id}/decisions",
            json=_decision_payload(to_state, 2 if accepted else 1, "Resource authority test"),
            headers=_resource_headers(resource_authority_tokens, reviewer),
        )
        after = _durable_authority_snapshot()
        if foreign:
            assert after == before, f"Foreign decision changed durable state (HTTP {response.status_code})"
            assert response.status_code == 403
        else:
            assert response.status_code == 200
            assert response.json()["state"] == to_state
            assert after != before

    @staticmethod
    @pytest.mark.parametrize("foreign", [False, True], ids=["same-tenant", "foreign-tenant"])
    def test_supersession_requires_predecessor_resource_authority(
        client: TestClient, resource_authority_tokens: dict[str, str], foreign: bool
    ) -> None:
        """Two distinct, properly authorized principals cannot supersede a foreign predecessor."""
        assertion_id = _create_alpha_assertion(client, resource_authority_tokens, accepted=True)
        successor_id = str(uuid4())
        tenant = "beta" if foreign else "alpha"
        tenant_id = TENANT_BETA if foreign else TENANT_ALPHA
        headers = {
            **_supersession_headers(
                resource_authority_tokens[f"{tenant}_reviewer"],
                resource_authority_tokens[f"{tenant}_proposer"],
            ),
            "X-Tenant-ID": tenant_id,
        }
        before = _durable_authority_snapshot()
        response = client.post(
            f"/api/assertions/{assertion_id}/supersessions",
            json={
                "successor_proposal": _proposal_payload(successor_id),
                "expected_sequence": 2,
                "rationale": "Resource authority test",
                "accept_rationale": "Independent determination",
            },
            headers=headers,
        )
        after = _durable_authority_snapshot()
        if foreign:
            assert after == before, f"Foreign supersession changed durable state (HTTP {response.status_code})"
            assert response.status_code == 403
        else:
            assert response.status_code == 200
            assert response.json()["state"] == "Superseded"
            assert after != before
