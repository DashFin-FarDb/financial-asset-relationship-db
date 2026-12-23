"""Tenant admission, public compatibility and failure-boundary regressions."""

import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import psycopg2
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy.exc import OperationalError

from api import auth
from api.middleware.tenant_quota import InstitutionalIPLimitMiddleware, TenantQuotaMiddleware
from api.models import UserInDB
from api.rate_limit import build_limiter
from api.routers import assets, relationships
from api.tenant_quota_store import QuotaDecision, QuotaUnavailable, RedisTenantQuota
from src.config.settings import Settings
from src.data.resource_authority import bind_tenant_identity_authority
from src.data.tenant_identity_authority import insert_transition
from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

pytestmark = pytest.mark.unit
INSTITUTION_TID = "tid_" + "1" * 32
OTHER_TID = "tid_" + "2" * 32


class FakeQuota:
    """A deterministic unit fixture; real concurrency is checked against Redis separately."""

    def __init__(self):
        """Keep an independent count per tenant for one fixed unit-test window."""
        self.counts = {}
        self.rejections = {}
        self.unavailable = False
        self.closed = False

    def check(self, tenant, limit):
        """Check exhaustion without charging an account."""
        if self.unavailable:
            raise QuotaUnavailable
        if self.counts.get(tenant, 0) >= limit:
            return QuotaDecision(False, 700)
        return QuotaDecision(True, 0)

    def admit(self, tenant, limit):
        """Simulate the store contract without using the wall clock."""
        if self.unavailable:
            raise QuotaUnavailable
        count = self.counts.get(tenant, 0)
        if count >= limit:
            return QuotaDecision(False, 700)
        self.counts[tenant] = count + 1
        return QuotaDecision(True, 0)

    def rejected_account(self, tenant, actor):
        """Return a deterministic negative-account fixture result."""
        if self.unavailable:
            raise QuotaUnavailable
        return self.rejections.get((tenant, actor))

    def reject_account(self, tenant, actor, status):
        """Record a negative result without consuming the tenant's budget."""
        self.rejections[tenant, actor] = status

    def close(self):
        """Record lifecycle cleanup."""
        self.closed = True


@pytest.fixture
def admission_app(monkeypatch, request, tmp_path):
    """Use actual public graph routers, JWT validation, and live T1 registry + custody."""
    harness = T1CustodyHarness(tmp_path / "t1_quota")
    with harness.engine.begin() as db:
        insert_transition(
            db, "tenant_identity_registry", {"tenant_id": INSTITUTION_TID, "registration_ref": "institution"}
        )
        insert_transition(db, "tenant_identity_registry", {"tenant_id": OTHER_TID, "registration_ref": "other"})
    _, p_alice = harness.register_human("alice")
    _, p_bob = harness.register_human("bob")
    _, p_carol = harness.register_human("carol")
    g_alice = harness.grant(INSTITUTION_TID, p_alice, ref="g-alice")
    harness.grant(INSTITUTION_TID, p_bob, ref="g-bob")
    harness.grant(OTHER_TID, p_carol, ref="g-carol")
    harness.publish_checkpoint()
    auth._TOKEN_REVOCATION_STORE.clear()
    settings = Settings(
        tenant_quota_enabled=getattr(request, "param", True),
        tenant_quota_redis_url="redis://127.0.0.1:6379/15",
        tenant_quota_limits={INSTITUTION_TID: 50, OTHER_TID: 50},
    )
    store = FakeQuota()
    lookup = Mock(side_effect=lambda username: UserInDB(username=username, hashed_password="unused", disabled=False))
    graph = Mock(return_value=SimpleNamespace(assets={}, relationships={}))
    monkeypatch.setattr(auth, "get_user", lookup)
    monkeypatch.setattr(assets, "get_graph", graph)
    monkeypatch.setattr(relationships, "get_graph", graph)
    monkeypatch.setattr(relationships, "load_governed_relationship_index", lambda g: {})
    app = FastAPI()
    app.state.t1_harness = harness
    app.state.t1_alice_grant = g_alice
    app.state.limiter = build_limiter(default_limits=["2/minute"], storage_uri="memory://")
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.add_middleware(InstitutionalIPLimitMiddleware)
    app.add_middleware(TenantQuotaMiddleware, settings=settings, store=store)
    app.include_router(assets.router)
    app.include_router(relationships.router)
    with bind_tenant_identity_authority(harness.config()):
        yield app, store, lookup, graph
    app.state.limiter.reset()
    auth._TOKEN_REVOCATION_STORE.clear()
    harness.close()


def bearer(actor="alice", tenant=INSTITUTION_TID):
    """Create an issuer-signed credential using the existing auth implementation."""
    return {"Authorization": "Bearer " + auth.create_access_token({"sub": actor, "tenant_id": tenant})}


def test_signed_null_exp_uses_public_ip_limit(admission_app):
    """A malformed signed expiry cannot bypass public IP accounting or crash admission."""
    import jwt

    app, store, lookup, _ = admission_app
    token = jwt.encode(
        {"sub": "alice", "tenant_id": INSTITUTION_TID, "jti": "null-exp", "exp": None},
        auth.SECRET_KEY,
        algorithm=auth.ALGORITHM,
    )
    with TestClient(app) as client:
        for expected in (200, 200, 429):
            assert client.get("/api/assets", headers={"Authorization": f"Bearer {token}"}).status_code == expected
    assert not store.counts
    lookup.assert_not_called()


def test_issuer_normalized_username_binding(admission_app):
    """A token for a username with surrounding spaces keeps its issuer tenant binding."""
    app, store, lookup, _ = admission_app
    with TestClient(app) as client:
        assert client.get("/api/assets", headers=bearer(" alice ")).status_code == 200
    assert store.counts[INSTITUTION_TID] == 1
    lookup.assert_called_once_with(" alice ")


@pytest.mark.parametrize(
    "error",
    [
        OperationalError("account lookup", {}, Exception("offline")),
        sqlite3.OperationalError("offline"),
        psycopg2.OperationalError("offline"),
    ],
)
def test_account_store_failure_uses_ip_limit(admission_app, error):
    """A failed account lookup returns a bounded error and remains IP accounted."""
    app, store, lookup, graph = admission_app
    lookup.side_effect = error
    with TestClient(app) as client:
        for expected in (503, 503, 429):
            assert client.get("/api/assets", headers=bearer()).status_code == expected
    assert not store.counts
    graph.assert_not_called()


def test_institutional_budget_shared_by_accounts_and_routes(admission_app):
    """Default IP caps do not shadow 50 admitted requests; request 51 reaches no work."""
    app, store, lookup, graph = admission_app
    with TestClient(app) as client:
        for index in range(50):
            path = "/api/assets" if index % 2 else "/api/relationships"
            headers = bearer("alice" if index % 2 else "bob")
            assert client.get(path, headers=headers).status_code == 200
        lookup.reset_mock()
        graph.reset_mock()
        response = client.get("/api/assets", headers=bearer())
        assert response.status_code == 429
        assert response.headers["Retry-After"] == "1"
        assert response.headers["Cache-Control"] == "no-store"
        lookup.assert_not_called()
        graph.assert_not_called()
        assert client.get("/api/assets", headers=bearer("carol", OTHER_TID)).status_code == 200
    assert store.closed is True


def test_anonymous_header_cannot_bypass_ip_limits(admission_app):
    """An unverified tenant header remains public traffic on the original IP gate."""
    app, store, _, _ = admission_app
    with TestClient(app) as client:
        headers = {"X-Tenant-ID": INSTITUTION_TID}
        assert client.get("/api/assets", headers=headers).status_code == 200
        assert client.get("/api/assets", headers=headers).status_code == 200
        assert client.get("/api/assets", headers=headers).status_code == 429
    assert not store.counts


def test_duplicate_authorization_cannot_bypass_tenant_quota(admission_app):
    """An enrolled token plus a second header cannot fall back to the public gate."""
    app, store, lookup, graph = admission_app
    store.counts[INSTITUTION_TID] = 50
    headers = [("Authorization", bearer()["Authorization"]), ("Authorization", "Bearer another-token")]
    with TestClient(app) as client:
        for expected in (400, 400, 429):
            assert client.get("/api/assets", headers=headers).status_code == expected
    lookup.assert_not_called()
    graph.assert_not_called()


def test_quota_failure_is_503_without_lookup_or_graph_work(admission_app):
    """Unavailable authority is neither a quota 429 nor a memory fallback."""
    app, store, lookup, graph = admission_app
    store.unavailable = True
    with TestClient(app) as client:
        response = client.get("/api/assets", headers=bearer())
        assert response.status_code == 503
    lookup.assert_not_called()
    graph.assert_not_called()


@pytest.mark.parametrize("kind,status", [("stale", 403), ("header", 403)])
def test_invalid_identity_never_charges_another_tenant(admission_app, kind, status):
    """Only current T1-verified identities can select a shared quota key."""
    app, store, lookup, graph = admission_app
    headers = bearer()
    if kind == "stale":
        app.state.t1_harness.revoke(app.state.t1_alice_grant, ref="revoke-alice-quota")
        app.state.t1_harness.publish_checkpoint()
    else:
        headers["X-Tenant-ID"] = OTHER_TID
    with TestClient(app) as client:
        assert client.get("/api/assets", headers=headers).status_code == status
    assert not store.counts
    lookup.assert_not_called()
    graph.assert_not_called()


def test_inactive_user_still_denied_after_admission(admission_app):
    """The throughput entitlement cannot bypass active-account checks."""
    app, store, lookup, graph = admission_app
    lookup.side_effect = None
    lookup.return_value = UserInDB(username="alice", hashed_password="unused", disabled=True)
    with TestClient(app) as client:
        assert client.get("/api/assets", headers=bearer()).status_code == 400
    graph.assert_not_called()
    assert not store.counts


@pytest.mark.parametrize("policy", ['{"a":50,"a":60}', '{"a":true}', '{"a":0}', '{"A":50}', "[]"])
def test_invalid_policies_fail_configuration(policy):
    """Contradictory, unbounded or ambiguous enrollment never silently takes effect."""
    with pytest.raises(ValueError):
        Settings(tenant_quota_limits=policy)


@pytest.mark.parametrize(
    "uri", ["memory://", "redis://cache.internal:6379", "rediss://", "redis://localhost?ssl_cert_reqs=none"]
)
def test_enabled_quota_requires_explicit_shared_secure_store(uri):
    """Only loopback can use plaintext; URI query options cannot disable TLS checks."""
    with pytest.raises(ValueError):
        Settings(tenant_quota_enabled=True, tenant_quota_redis_url=uri, tenant_quota_limits={"institution": 50})


@pytest.mark.parametrize("reply", [[1, 0, 1000], [0, 17, 1000], [-1, 0, 1000], [True, 0, 1000], [0, 0, 1000]])
def test_store_decisions_are_bounded_and_collision_fails_closed(reply):
    """Malformed or collision decisions never authorize work or become quota exhaustion."""
    store = RedisTenantQuota("redis://127.0.0.1:6379", "unit")
    store.client = Mock(eval=Mock(return_value=reply))
    if reply[0] == 1 and type(reply[0]) is int or reply == [0, 17, 1000]:
        decision = store.admit("institution", 50)
        assert decision.allowed is (reply[0] == 1)
    else:
        with pytest.raises(QuotaUnavailable):
            store.admit("institution", 50)


@pytest.mark.parametrize("admission_app", [False], indirect=True)
def test_disabled_feature_keeps_public_ip_gate_without_store(admission_app):
    """Disabling enrollment leaves ordinary reads and their IP limit intact."""
    app, store, lookup, _ = admission_app
    with TestClient(app) as client:
        for expected in (200, 200, 429):
            assert client.get("/api/assets", headers=bearer()).status_code == expected
    assert not store.counts
    lookup.assert_not_called()


def test_non_enrolled_identity_stays_on_public_ip_budget(admission_app):
    """A valid token alone is not an institutional entitlement."""
    app, store, lookup, _ = admission_app
    with TestClient(app) as client:
        for expected in (200, 200, 429):
            assert client.get("/api/assets", headers=bearer("outside", "outside")).status_code == expected
    assert not store.counts
    lookup.assert_not_called()


def test_explicit_route_limit_survives_institutional_admission(admission_app):
    """Admission replaces default IP limits without bypassing route decorators."""
    app, store, _, _ = admission_app

    async def endpoint(request: Request):
        """Return a successful explicitly limited core response."""
        return {"ok": True}

    endpoint.__module__ = "api.routers.assets"
    app.get("/explicit")(app.state.limiter.limit("1/minute")(endpoint))
    with TestClient(app) as client:
        assert client.get("/explicit", headers=bearer()).status_code == 200
        assert client.get("/explicit", headers=bearer()).status_code == 429
    assert store.counts[INSTITUTION_TID] == 2


@pytest.mark.asyncio
async def test_rejected_post_does_not_consume_body(admission_app):
    """Exhaustion rejects before downstream request parsing or graph execution."""
    app, store, _, _ = admission_app
    store.counts[INSTITUTION_TID] = 50

    async def endpoint(request: Request):
        """Fail if the rejected write reaches application work."""
        raise AssertionError("Rejected request reached endpoint")

    endpoint.__module__ = "api.routers.assets"
    app.post("/write")(endpoint)
    messages = []

    async def receive():
        """Fail if admission consumes the rejected body."""
        raise AssertionError("Rejected request consumed body")

    async def send(message):
        """Collect the rejection response."""
        messages.append(message)

    headers = [(b"authorization", bearer()["Authorization"].encode())]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/write",
        "raw_path": b"/write",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
        "app": app,
    }
    gate = TenantQuotaMiddleware(
        app,
        Settings(
            tenant_quota_enabled=True,
            tenant_quota_redis_url="redis://127.0.0.1:6379",
            tenant_quota_limits={INSTITUTION_TID: 50},
        ),
        store,
    )
    await gate(scope, receive, send)
    assert messages[0]["status"] == 429


@pytest.mark.parametrize("scheme", ["rediss", "REDISS", "ReDiSs"])
def test_tls_scheme_normalized_with_required_verification(scheme, monkeypatch):
    """Accept URI scheme casing without weakening certificate or hostname checks."""
    factory = Mock()
    monkeypatch.setattr("api.tenant_quota_store.Redis.from_url", factory)
    RedisTenantQuota(scheme + "://cache.internal:6379/0", "unit")
    assert factory.call_args.args[0] == "rediss://cache.internal:6379/0"
    assert factory.call_args.kwargs["ssl_cert_reqs"] == "required"
    assert factory.call_args.kwargs["ssl_check_hostname"] is True


@pytest.mark.parametrize("kind", ["forged", "revoked", "expired"])
def test_unverifiable_identity_keeps_public_access_and_ip_limit(admission_app, kind):
    """Unusable credentials grant no entitlement and cannot remove public throttling."""
    app, store, lookup, _ = admission_app
    headers = bearer()
    if kind == "forged":
        headers["Authorization"] += "tampered"
    elif kind == "revoked":
        auth.revoke_access_token(headers["Authorization"].split(" ", 1)[1])
    else:
        from datetime import timedelta

        headers = {
            "Authorization": "Bearer "
            + auth.create_access_token(
                {"sub": "alice", "tenant_id": "institution"}, expires_delta=timedelta(seconds=-1)
            )
        }
    with TestClient(app) as client:
        for expected in (200, 200, 429):
            assert client.get("/api/assets", headers=headers).status_code == expected
    assert not store.counts
    lookup.assert_not_called()


def test_early_authority_failure_still_charges_ip_budget(admission_app):
    """A failed Redis authority cannot remove IP protection from early responses."""
    app, store, _, _ = admission_app
    store.unavailable = True
    with TestClient(app) as client:
        for expected in (503, 503, 429):
            assert client.get("/api/assets", headers=bearer()).status_code == expected


@pytest.mark.asyncio
async def test_admission_independent_of_default_thread_capacity(admission_app):
    """Exhaustion stays responsive when all default worker tokens are borrowed."""
    from anyio import fail_after, to_thread

    app, store, lookup, _ = admission_app
    store.counts[INSTITUTION_TID] = 50
    gate = TenantQuotaMiddleware(
        app,
        Settings(
            tenant_quota_enabled=True,
            tenant_quota_redis_url="redis://127.0.0.1:6379",
            tenant_quota_limits={INSTITUTION_TID: 50},
        ),
        store,
    )
    request = Request({"type": "http", "app": app, "headers": [(b"authorization", bearer()["Authorization"].encode())]})
    default = to_thread.current_default_thread_limiter()
    previous = default.total_tokens
    default.total_tokens = 1
    await default.acquire()
    try:
        with fail_after(1):
            response = await gate._admission_response(request)
        assert response.status_code == 429
        lookup.assert_not_called()
    finally:
        default.release()
        default.total_tokens = previous


@pytest.mark.parametrize("failure", [429, 503])
def test_rejections_keep_cors_and_correlation_headers(admission_app, failure):
    """Outer response middleware also wraps admission failures."""
    from fastapi.middleware.cors import CORSMiddleware

    from api.middleware.correlation import CorrelationMiddleware

    app, store, _, _ = admission_app
    if failure == 429:
        store.counts[INSTITUTION_TID] = 50
    else:
        store.unavailable = True
    app.add_middleware(CORSMiddleware, allow_origins=["https://client.example"])
    app.add_middleware(CorrelationMiddleware)
    with TestClient(app) as client:
        response = client.get("/api/assets", headers={**bearer(), "Origin": "https://client.example"})
    assert response.status_code == failure
    assert response.headers["access-control-allow-origin"] == "https://client.example"
    assert response.headers["x-correlation-id"]


@pytest.mark.parametrize("disabled", [True, False])
def test_rejected_account_replay_avoids_sql_without_consuming_quota(admission_app, disabled):
    """A shared negative account result bounds SQL work and leaves other users usable."""
    app, store, lookup, graph = admission_app
    lookup.side_effect = None
    lookup.return_value = UserInDB(username="alice", hashed_password="unused", disabled=True) if disabled else None
    with TestClient(app) as client:
        expected = 400 if disabled else 401
        assert client.get("/api/assets", headers=bearer()).status_code == expected
        assert client.get("/api/assets", headers=bearer()).status_code == expected
        assert client.get("/api/assets", headers=bearer()).status_code == 429
        assert lookup.call_count == 1
        assert not store.counts
        graph.assert_not_called()
        lookup.return_value = UserInDB(username="bob", hashed_password="unused", disabled=False)
        assert client.get("/api/assets", headers=bearer("bob")).status_code == 200


@pytest.mark.parametrize("raw", ["", " ", " false "])
def test_blank_quota_configuration_is_disabled_by_default(monkeypatch, raw):
    """Unset optional policy fields cannot break startup when the feature is off."""
    from src.config.settings import load_settings

    monkeypatch.setenv("TENANT_QUOTA_ENABLED", raw)
    monkeypatch.setenv("TENANT_QUOTA_LIMITS", " ")
    monkeypatch.setenv("TENANT_QUOTA_NAMESPACE", " ")
    settings = load_settings()
    assert settings.tenant_quota_enabled is False
    assert settings.tenant_quota_limits == {}
    assert settings.tenant_quota_namespace == "fardb"
