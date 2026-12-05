"""Tenant admission, public compatibility and failure-boundary regressions."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from api import auth
from api.middleware.tenant_quota import InstitutionalIPLimitMiddleware, TenantQuotaMiddleware
from api.models import UserInDB
from api.rate_limit import build_limiter
from api.routers import assets, relationships
from api.tenant_quota_store import QuotaDecision, QuotaUnavailable, RedisTenantQuota
from src.config.settings import Settings

pytestmark = pytest.mark.unit


class FakeQuota:
    """A deterministic unit fixture; real concurrency is checked against Redis separately."""

    def __init__(self):
        """Keep an independent count per tenant for one fixed unit-test window."""
        self.counts = {}
        self.unavailable = False
        self.closed = False

    def admit(self, tenant, limit):
        """Simulate the store contract without using the wall clock."""
        if self.unavailable:
            raise QuotaUnavailable
        count = self.counts.get(tenant, 0)
        if count >= limit:
            return QuotaDecision(False, 700)
        self.counts[tenant] = count + 1
        return QuotaDecision(True, 0)

    def close(self):
        """Record lifecycle cleanup."""
        self.closed = True


@pytest.fixture
def admission_app(monkeypatch):
    """Use actual public graph routers and actual JWT validation with a fake account store."""
    monkeypatch.setenv("TENANT_USER_BINDINGS", "alice:institution,bob:institution,carol:other")
    auth._TOKEN_REVOCATION_STORE.clear()
    settings = Settings(
        tenant_quota_enabled=True,
        tenant_quota_redis_url="redis://127.0.0.1:6379/15",
        tenant_quota_limits={"institution": 50, "other": 50},
    )
    store = FakeQuota()
    lookup = Mock(side_effect=lambda username: UserInDB(username=username, hashed_password="unused", disabled=False))
    graph = Mock(return_value=SimpleNamespace(assets={}, relationships={}))
    monkeypatch.setattr(auth, "get_user", lookup)
    monkeypatch.setattr(assets, "get_graph", graph)
    monkeypatch.setattr(relationships, "get_graph", graph)
    monkeypatch.setattr(relationships, "load_governed_relationship_index", lambda g: {})
    app = FastAPI()
    app.state.limiter = build_limiter(default_limits=["2/minute"], storage_uri="memory://")
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.add_middleware(InstitutionalIPLimitMiddleware)
    app.add_middleware(TenantQuotaMiddleware, settings=settings, store=store)
    app.include_router(assets.router)
    app.include_router(relationships.router)
    yield app, store, lookup, graph
    app.state.limiter.reset()
    auth._TOKEN_REVOCATION_STORE.clear()


def bearer(actor="alice", tenant="institution"):
    """Create an issuer-signed credential using the existing auth implementation."""
    return {"Authorization": "Bearer " + auth.create_access_token({"sub": actor, "tenant_id": tenant})}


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
        assert client.get("/api/assets", headers=bearer("carol", "other")).status_code == 200
    assert store.closed is True


def test_anonymous_header_cannot_bypass_ip_limits(admission_app):
    """An unverified tenant header remains public traffic on the original IP gate."""
    app, store, _, _ = admission_app
    with TestClient(app) as client:
        headers = {"X-Tenant-ID": "institution"}
        assert client.get("/api/assets", headers=headers).status_code == 200
        assert client.get("/api/assets", headers=headers).status_code == 200
        assert client.get("/api/assets", headers=headers).status_code == 429
    assert not store.counts


def test_quota_failure_is_503_without_lookup_or_graph_work(admission_app):
    """Unavailable authority is neither a quota 429 nor a memory fallback."""
    app, store, lookup, graph = admission_app
    store.unavailable = True
    with TestClient(app) as client:
        response = client.get("/api/assets", headers=bearer())
        assert response.status_code == 503
    lookup.assert_not_called()
    graph.assert_not_called()


@pytest.mark.parametrize("kind,status", [("forged", 401), ("revoked", 401), ("stale", 403), ("header", 403)])
def test_invalid_identity_never_charges_another_tenant(admission_app, monkeypatch, kind, status):
    """Only current issuer-verified identities can select a shared quota key."""
    app, store, lookup, graph = admission_app
    headers = bearer()
    if kind == "forged":
        headers["Authorization"] += "tampered"
    elif kind == "revoked":
        auth.revoke_access_token(headers["Authorization"].split(" ", 1)[1])
    elif kind == "stale":
        monkeypatch.setenv("TENANT_USER_BINDINGS", "alice:other")
    else:
        headers["X-Tenant-ID"] = "other"
    with TestClient(app) as client:
        assert client.get("/api/assets", headers=headers).status_code == status
    assert not store.counts
    lookup.assert_not_called()
    graph.assert_not_called()


def test_inactive_user_still_denied_after_admission(admission_app):
    """The throughput entitlement cannot bypass active-account checks."""
    app, _, lookup, graph = admission_app
    lookup.side_effect = None
    lookup.return_value = UserInDB(username="alice", hashed_password="unused", disabled=True)
    with TestClient(app) as client:
        assert client.get("/api/assets", headers=bearer()).status_code == 400
    graph.assert_not_called()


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


def test_disabled_feature_keeps_public_ip_gate_without_store(admission_app):
    """Disabling enrollment leaves ordinary reads and their IP limit intact."""
    app, store, lookup, _ = admission_app
    app.user_middleware[0].kwargs["settings"] = Settings()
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
        return {"ok": True}

    endpoint.__module__ = "api.routers.assets"
    app.get("/explicit")(app.state.limiter.limit("1/minute")(endpoint))
    with TestClient(app) as client:
        assert client.get("/explicit", headers=bearer()).status_code == 200
        assert client.get("/explicit", headers=bearer()).status_code == 429
    assert store.counts["institution"] == 2


@pytest.mark.asyncio
async def test_rejected_post_does_not_consume_body(admission_app):
    """Exhaustion rejects before downstream request parsing or graph execution."""
    app, store, _, _ = admission_app
    store.counts["institution"] = 50

    async def endpoint(request: Request):
        raise AssertionError("Rejected request reached endpoint")

    endpoint.__module__ = "api.routers.assets"
    app.post("/write")(endpoint)
    messages = []

    async def receive():
        raise AssertionError("Rejected request consumed body")

    async def send(message):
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
            tenant_quota_limits={"institution": 50},
        ),
        store,
    )
    await gate(scope, receive, send)
    assert messages[0]["status"] == 429
