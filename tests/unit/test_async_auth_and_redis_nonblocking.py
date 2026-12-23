"""Regression tests proving async auth, custody, and Redis/rate-limit I/O do not block the event loop."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Coroutine
from types import SimpleNamespace
from typing import Any, TypeVar
from unittest.mock import AsyncMock, MagicMock, Mock

import anyio
import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request, WebSocket, status
from fastapi.security import OAuth2PasswordRequestForm
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from starlette.responses import JSONResponse

from api import auth
from api.middleware import tenant_quota as tenant_quota_module
from api.middleware.tenant_quota import InstitutionalIPLimitMiddleware, TenantQuotaMiddleware
from api.models import UserInDB
from api.rate_limit import NonBlockingLimiter, build_limiter
from api.resource_authority import AuthenticatedCommandPrincipal
from api.routers import assets as assets_router_module
from api.routers import auth as auth_router_module
from api.routers import ingestion as ingestion_router_module
from api.tenant_quota_identity import InstitutionalIdentity
from api.tenant_quota_store import QuotaDecision, QuotaUnavailable
from src.config.settings import Settings
from src.data.resource_authority import (
    ResourceAccessDeniedError,
    ResourceAuthorityScope,
    TenantAuthorityUnavailableError,
)

pytestmark = pytest.mark.unit

_BLOCK_SECONDS = 0.16
_TICK_INTERVAL = 0.01
_MIN_EXPECTED_TICKS = 5
_MAX_ALLOWED_GAP_SECONDS = 0.09
_TENANT_ID = "tid_" + "a" * 32
_T = TypeVar("_T")


async def _measure_event_loop_liveness(coro: Coroutine[Any, Any, _T]) -> tuple[_T, int, float]:
    """Run ``coro`` alongside a 10ms ticker and return ``(result, ticks, max_tick_gap_s)``."""
    ticks = 0
    max_gap = 0.0
    done = False

    async def _ticker() -> None:
        nonlocal ticks, max_gap
        last = time.perf_counter()
        while not done:
            await asyncio.sleep(_TICK_INTERVAL)
            now = time.perf_counter()
            max_gap = max(max_gap, now - last)
            last = now
            ticks += 1

    ticker_task = asyncio.create_task(_ticker())
    try:
        result = await coro
    finally:
        done = True
        await ticker_task
    return result, ticks, max_gap


def _make_user(username: str = "alice") -> UserInDB:
    return UserInDB(
        username=username,
        email="alice@example.com",
        full_name="Alice Analyst",
        disabled=False,
        hashed_password="hashed-password",
    )


def _make_request(
    path: str = "/test",
    headers: list[tuple[bytes, bytes]] | None = None,
    method: str = "POST",
) -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": headers or [],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
    }
    return Request(scope)


@pytest.mark.asyncio
async def test_get_current_user_offloads_blocking_db_lookup(monkeypatch) -> None:
    """``get_current_user`` must offload synchronous ``get_user`` DB lookups off the event loop."""
    auth._TOKEN_REVOCATION_STORE.clear()
    token = auth.create_access_token({"sub": "alice", "tenant_id": _TENANT_ID})

    def _slow_get_user(username: str) -> UserInDB | None:
        time.sleep(_BLOCK_SECONDS)
        return _make_user(username)

    monkeypatch.setattr(auth, "get_user", _slow_get_user)
    user, ticks, max_gap = await _measure_event_loop_liveness(auth.get_current_user(token=token, request=None))

    assert isinstance(user, UserInDB)
    assert user.username == "alice"
    assert user.tenant_id == _TENANT_ID
    assert ticks >= _MIN_EXPECTED_TICKS
    assert max_gap < _MAX_ALLOWED_GAP_SECONDS


@pytest.mark.asyncio
async def test_get_current_user_fails_closed_when_user_missing(monkeypatch) -> None:
    """``get_current_user`` still fails closed with HTTP 401 when ``get_user`` returns ``None``."""
    auth._TOKEN_REVOCATION_STORE.clear()
    token = auth.create_access_token({"sub": "ghost", "tenant_id": _TENANT_ID})
    monkeypatch.setattr(auth, "get_user", lambda _username: None)

    with pytest.raises(HTTPException) as exc_info:
        await auth.get_current_user(token=token, request=None)

    assert exc_info.value.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_login_for_access_token_offloads_password_and_custody_io(monkeypatch) -> None:
    """``POST /token`` must offload ``authenticate_user`` and ``resolve_user_tenant`` off the event loop."""
    auth_router_module.limiter.enabled = False
    try:

        def _slow_authenticate(username: str, _password: str) -> UserInDB:
            time.sleep(_BLOCK_SECONDS)
            return _make_user(username)

        def _slow_resolve_tenant(_username: str, _settings: Settings) -> str:
            time.sleep(_BLOCK_SECONDS)
            return _TENANT_ID

        monkeypatch.setattr(auth_router_module, "authenticate_user", _slow_authenticate)
        monkeypatch.setattr(auth_router_module, "resolve_user_tenant", _slow_resolve_tenant)
        monkeypatch.setattr(auth_router_module, "resolve_user_roles", lambda _u, _s: frozenset({"viewer"}))

        form = OAuth2PasswordRequestForm(username="alice", password="secret-password", scope="")
        token_resp, ticks, max_gap = await _measure_event_loop_liveness(
            auth_router_module.login_for_access_token(request=_make_request("/token"), form_data=form)
        )

        assert token_resp.token_type == "bearer"
        assert token_resp.access_token
        assert ticks >= _MIN_EXPECTED_TICKS * 2
        assert max_gap < _MAX_ALLOWED_GAP_SECONDS
    finally:
        auth_router_module.limiter.enabled = True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_status"),
    [
        (lambda: TenantAuthorityUnavailableError("custody down"), status.HTTP_503_SERVICE_UNAVAILABLE),
        (lambda: ResourceAccessDeniedError("no active grant"), status.HTTP_403_FORBIDDEN),
    ],
)
async def test_login_for_access_token_preserves_fail_closed_custody_errors(
    monkeypatch, exc_factory, expected_status: int
) -> None:
    """``POST /token`` preserves exact 503/403 fail-closed mapping when T1/custody fails."""
    auth_router_module.limiter.enabled = False
    try:
        monkeypatch.setattr(auth_router_module, "authenticate_user", lambda u, _p: _make_user(u))
        monkeypatch.setattr(auth_router_module, "resolve_user_roles", lambda _u, _s: frozenset({"viewer"}))

        def _failing_authorize(_username: str) -> object:
            raise exc_factory()

        monkeypatch.setattr("src.data.resource_authority.authorize_human_principal", _failing_authorize)
        form = OAuth2PasswordRequestForm(username="alice", password="secret-password", scope="")

        with pytest.raises(HTTPException) as exc_info:
            await auth_router_module.login_for_access_token(request=_make_request("/token"), form_data=form)

        assert exc_info.value.status_code == expected_status
    finally:
        auth_router_module.limiter.enabled = True


@pytest.mark.asyncio
async def test_nonblocking_limiter_offloads_slow_redis_check_on_async_route(monkeypatch) -> None:
    """``@limiter.limit`` on an ``async def`` route must not block the event loop on slow Redis storage."""
    test_limiter = build_limiter(default_limits=[], storage_uri="memory://")
    assert isinstance(test_limiter, NonBlockingLimiter)
    original_check = test_limiter._check_request_limit

    def _slow_redis_check(request: Request, endpoint, in_middleware: bool) -> None:
        time.sleep(_BLOCK_SECONDS)
        return original_check(request, endpoint, in_middleware)

    monkeypatch.setattr(test_limiter, "_check_request_limit", _slow_redis_check)

    app = FastAPI()
    app.state.limiter = test_limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    @app.get("/limited")
    @test_limiter.limit("1/minute")
    async def limited_route(request: Request) -> dict[str, bool]:
        del request
        return {"ok": True}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response, ticks, max_gap = await _measure_event_loop_liveness(client.get("/limited"))
        assert response.status_code == 200
        assert ticks >= _MIN_EXPECTED_TICKS
        assert max_gap < _MAX_ALLOWED_GAP_SECONDS

        # Second request still fails closed with HTTP 429.
        blocked = await client.get("/limited")
        assert blocked.status_code == 429


@pytest.mark.asyncio
async def test_ip_limit_middleware_offloads_slow_redis_storage(monkeypatch) -> None:
    """``InstitutionalIPLimitMiddleware`` must offload ``sync_check_limits`` Redis I/O off the event loop."""
    real_sync_check_limits = tenant_quota_module.sync_check_limits

    def _slow_sync_check_limits(limiter, request, handler, app):
        time.sleep(_BLOCK_SECONDS)
        return real_sync_check_limits(limiter, request, handler, app)

    monkeypatch.setattr(tenant_quota_module, "sync_check_limits", _slow_sync_check_limits)

    app = FastAPI()
    app.state.limiter = build_limiter(default_limits=["1/minute"], storage_uri="memory://")
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.add_middleware(InstitutionalIPLimitMiddleware)

    @app.get("/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response, ticks, max_gap = await _measure_event_loop_liveness(client.get("/ping"))
        assert response.status_code == 200
        assert ticks >= _MIN_EXPECTED_TICKS
        assert max_gap < _MAX_ALLOWED_GAP_SECONDS

        # Second request still enforces the 1/minute IP limit.
        blocked = await client.get("/ping")
        assert blocked.status_code == 429


@pytest.mark.asyncio
async def test_tenant_quota_middleware_offloads_identity_custody_and_redis(monkeypatch) -> None:
    """``TenantQuotaMiddleware`` must offload identity/custody resolution and Redis checks off the event loop."""
    auth._TOKEN_REVOCATION_STORE.clear()

    class _SlowQuotaStore:
        def check(self, _tenant: str, _limit: int) -> QuotaDecision:
            time.sleep(_BLOCK_SECONDS)
            return QuotaDecision(True, 0)

        def admit(self, _tenant: str, _limit: int) -> QuotaDecision:
            time.sleep(_BLOCK_SECONDS)
            return QuotaDecision(True, 0)

        def rejected_account(self, _tenant: str, _actor: str) -> int | None:
            time.sleep(_BLOCK_SECONDS)
            return None

        def reject_account(self, _tenant: str, _actor: str, _status: int) -> None:
            return None

        def close(self) -> None:
            return None

    def _slow_resolve_identity(_request: Request, _limits) -> InstitutionalIdentity:
        time.sleep(_BLOCK_SECONDS)
        return InstitutionalIdentity(actor="alice", tenant=_TENANT_ID, jti="jti-1")

    monkeypatch.setattr(tenant_quota_module, "resolve_institutional_identity", _slow_resolve_identity)
    monkeypatch.setattr(auth, "get_user", lambda username: _make_user(username))
    monkeypatch.setattr(assets_router_module, "get_graph", lambda: SimpleNamespace(assets={}, relationships={}))

    settings = Settings(
        tenant_quota_enabled=True,
        tenant_quota_redis_url="redis://127.0.0.1:6379/15",
        tenant_quota_limits={_TENANT_ID: 50},
    )
    app = FastAPI()
    app.state.limiter = build_limiter(default_limits=["2/minute"], storage_uri="memory://")
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.add_middleware(InstitutionalIPLimitMiddleware)
    app.add_middleware(TenantQuotaMiddleware, settings=settings, store=_SlowQuotaStore())
    app.include_router(assets_router_module.router)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response, ticks, max_gap = await _measure_event_loop_liveness(
            client.get("/api/assets", headers={"Authorization": "Bearer dummy-token"})
        )
        assert response.status_code == 200
        assert ticks >= _MIN_EXPECTED_TICKS * 3
        assert max_gap < _MAX_ALLOWED_GAP_SECONDS


@pytest.mark.asyncio
async def test_tenant_quota_middleware_failure_path_offloads_ip_limit_and_fails_closed(monkeypatch) -> None:
    """When Redis quota store raises ``QuotaUnavailable``, middleware returns 503 and offloads ``_limit_failure``."""
    real_sync_check_limits = tenant_quota_module.sync_check_limits

    def _slow_sync_check_limits(limiter, request, handler, app):
        time.sleep(_BLOCK_SECONDS)
        return real_sync_check_limits(limiter, request, handler, app)

    class _UnavailableQuotaStore:
        def check(self, _tenant: str, _limit: int) -> QuotaDecision:
            raise QuotaUnavailable

        def admit(self, _tenant: str, _limit: int) -> QuotaDecision:
            raise QuotaUnavailable

        def rejected_account(self, _tenant: str, _actor: str) -> int | None:
            raise QuotaUnavailable

        def reject_account(self, _tenant: str, _actor: str, _status: int) -> None:
            raise QuotaUnavailable

        def close(self) -> None:
            return None

    monkeypatch.setattr(tenant_quota_module, "sync_check_limits", _slow_sync_check_limits)
    monkeypatch.setattr(
        tenant_quota_module,
        "resolve_institutional_identity",
        lambda _req, _limits: InstitutionalIdentity(actor="alice", tenant=_TENANT_ID, jti="jti-2"),
    )

    settings = Settings(
        tenant_quota_enabled=True,
        tenant_quota_redis_url="redis://127.0.0.1:6379/15",
        tenant_quota_limits={_TENANT_ID: 50},
    )
    app = FastAPI()
    app.state.limiter = build_limiter(default_limits=["5/minute"], storage_uri="memory://")
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.add_middleware(InstitutionalIPLimitMiddleware)
    app.add_middleware(TenantQuotaMiddleware, settings=settings, store=_UnavailableQuotaStore())
    app.include_router(assets_router_module.router)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response, ticks, max_gap = await _measure_event_loop_liveness(
            client.get("/api/assets", headers={"Authorization": "Bearer dummy-token"})
        )
        assert response.status_code == 503
        assert ticks >= _MIN_EXPECTED_TICKS
        assert max_gap < _MAX_ALLOWED_GAP_SECONDS


@pytest.mark.asyncio
async def test_websocket_initial_auth_offloaded_and_fails_closed(monkeypatch) -> None:
    """``ingest_websocket_packets`` must offload initial handshake auth/custody and close with 1008 on denial."""
    websocket = MagicMock()
    websocket.close = AsyncMock()
    websocket.accept = AsyncMock()

    def _slow_denied_auth(_ws, _settings, *, source_id: str):
        del source_id
        time.sleep(_BLOCK_SECONDS)
        return None

    monkeypatch.setattr(ingestion_router_module, "_authenticate_websocket_proposer", _slow_denied_auth)

    _, ticks, max_gap = await _measure_event_loop_liveness(
        ingestion_router_module.ingest_websocket_packets(websocket=websocket, source_id="ws_feed")
    )

    websocket.close.assert_awaited_once_with(code=status.WS_1008_POLICY_VIOLATION)
    websocket.accept.assert_not_awaited()
    assert ticks >= _MIN_EXPECTED_TICKS
    assert max_gap < _MAX_ALLOWED_GAP_SECONDS


@pytest.mark.asyncio
async def test_ingestion_batch_and_stream_offload_tenant_authority_resolution(monkeypatch) -> None:
    """``ingest_json_batch`` and ``ingest_ndjson_packet_stream`` offload ``resolve_tenant_private_authority``."""
    principal = AuthenticatedCommandPrincipal(
        user=_make_user("alice"),
        verified_tenant_claim=_TENANT_ID,
        jti="jti-ingest",
        exp=time.time() + 300,
    )

    def _slow_denied_authority(*_args, **_kwargs) -> ResourceAuthorityScope:
        time.sleep(_BLOCK_SECONDS)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Active tenant membership grant required.")

    monkeypatch.setattr(ingestion_router_module, "resolve_tenant_private_authority", _slow_denied_authority)
    monkeypatch.setattr(ingestion_router_module, "enforce_assertion_proposer_rbac", lambda u, _s, request=None: u)

    async def _call_batch() -> int:
        try:
            await ingestion_router_module.ingest_json_batch(
                request=_make_request("/api/ingestion/batches"),
                response=Mock(headers={}),
                principal=principal,
            )
        except HTTPException as exc:
            return exc.status_code
        raise AssertionError("Expected HTTPException")

    async def _call_stream() -> int:
        try:
            await ingestion_router_module.ingest_ndjson_packet_stream(
                request=_make_request("/api/ingestion/packets/stream"),
                response=Mock(headers={}),
                principal=principal,
            )
        except HTTPException as exc:
            return exc.status_code
        raise AssertionError("Expected HTTPException")

    batch_status, batch_ticks, batch_gap = await _measure_event_loop_liveness(_call_batch())
    assert batch_status == status.HTTP_403_FORBIDDEN
    assert batch_ticks >= _MIN_EXPECTED_TICKS
    assert batch_gap < _MAX_ALLOWED_GAP_SECONDS

    stream_status, stream_ticks, stream_gap = await _measure_event_loop_liveness(_call_stream())
    assert stream_status == status.HTTP_403_FORBIDDEN
    assert stream_ticks >= _MIN_EXPECTED_TICKS
    assert stream_gap < _MAX_ALLOWED_GAP_SECONDS


async def _wait_for_thread_event(event: threading.Event, timeout_s: float = 2.0) -> None:
    """Poll a ``threading.Event`` without blocking the event loop."""
    deadline = time.monotonic() + timeout_s
    while not event.is_set():
        assert time.monotonic() < deadline, "Timed out waiting for worker thread to enter blocking section"
        await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_get_current_user_cancellation_during_offloaded_lookup_keeps_loop_live(monkeypatch) -> None:
    """Cancelling ``get_current_user`` during offloaded DB I/O must not hang the event loop."""
    auth._TOKEN_REVOCATION_STORE.clear()
    token = auth.create_access_token({"sub": "alice", "tenant_id": _TENANT_ID})
    entered = threading.Event()
    release = threading.Event()

    def _blocking_get_user(username: str) -> UserInDB:
        entered.set()
        release.wait(timeout=2.0)
        return _make_user(username)

    monkeypatch.setattr(auth, "get_user", _blocking_get_user)

    task = asyncio.create_task(auth.get_current_user(token=token, request=None))
    try:
        await _wait_for_thread_event(entered)
        task.cancel()

        # Event loop must stay responsive for concurrent coroutines while the cancelled worker finishes.
        concurrent_result, ticks, max_gap = await _measure_event_loop_liveness(asyncio.sleep(0.06, result="alive"))
        assert concurrent_result == "alive"
        assert ticks >= 2
        assert max_gap < _MAX_ALLOWED_GAP_SECONDS
    finally:
        release.set()

    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_tenant_quota_middleware_cancellation_releases_slots_and_preserves_liveness(monkeypatch) -> None:
    """Cancelling an in-flight quota check must release Semaphore slots and keep the event loop live."""
    auth._TOKEN_REVOCATION_STORE.clear()
    entered = threading.Event()
    release = threading.Event()
    should_block = True

    class _CancellableQuotaStore:
        def check(self, _tenant: str, _limit: int) -> QuotaDecision:
            if should_block:
                entered.set()
                release.wait(timeout=2.0)
            return QuotaDecision(True, 0)

        def admit(self, _tenant: str, _limit: int) -> QuotaDecision:
            return QuotaDecision(True, 0)

        def rejected_account(self, _tenant: str, _actor: str) -> int | None:
            return None

        def reject_account(self, _tenant: str, _actor: str, _status: int) -> None:
            return None

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        tenant_quota_module,
        "resolve_institutional_identity",
        lambda _req, _limits: InstitutionalIdentity(actor="alice", tenant=_TENANT_ID, jti="jti-cancel"),
    )
    monkeypatch.setattr(auth, "get_user", lambda username: _make_user(username))

    settings = Settings(
        tenant_quota_enabled=True,
        tenant_quota_redis_url="redis://127.0.0.1:6379/15",
        tenant_quota_limits={_TENANT_ID: 50},
    )

    async def _noop_app(_scope, _receive, _send) -> None:
        return None

    middleware = TenantQuotaMiddleware(_noop_app, settings=settings, store=_CancellableQuotaStore())
    # Bound both semaphores to 1 so any slot leak deterministically causes HTTP 503 on the next request.
    middleware.account_slots = anyio.Semaphore(1)
    middleware.quota_slots = anyio.Semaphore(1)

    req_one = _make_request("/api/assets", headers=[(b"authorization", b"Bearer dummy-token")])
    task = asyncio.create_task(middleware._admission_response(req_one))
    try:
        await _wait_for_thread_event(entered)
        assert middleware.quota_slots.value == 0
        task.cancel()

        # Event loop remains responsive while the cancelled worker thread unwinds.
        concurrent_result, ticks, max_gap = await _measure_event_loop_liveness(asyncio.sleep(0.06, result="alive"))
        assert concurrent_result == "alive"
        assert ticks >= 2
        assert max_gap < _MAX_ALLOWED_GAP_SECONDS
    finally:
        release.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert middleware.account_slots.value == 1
    assert middleware.quota_slots.value == 1

    # Subsequent admission request must succeed without hitting 503 capacity exhaustion.
    should_block = False
    req_two = _make_request("/api/assets", headers=[(b"authorization", b"Bearer dummy-token")])
    response = await middleware._admission_response(req_two)
    assert response is None
    assert middleware.account_slots.value == 1
    assert middleware.quota_slots.value == 1


@pytest.mark.asyncio
async def test_nonblocking_limiter_accepts_websocket_keyword_parameter(monkeypatch) -> None:
    """``NonBlockingLimiter`` must look up a ``websocket`` parameter by name and accept ``WebSocket``."""
    test_limiter = build_limiter(default_limits=[], storage_uri="memory://")
    checked: list[object] = []

    def _slow_check(conn, endpoint, in_middleware: bool) -> None:
        del endpoint, in_middleware
        time.sleep(_BLOCK_SECONDS)
        checked.append(conn)

    monkeypatch.setattr(test_limiter, "_check_request_limit", _slow_check)

    @test_limiter.limit("1/minute")
    async def ws_handler(websocket: WebSocket) -> str:
        return websocket.url.path

    async def _receive() -> dict[str, str]:
        return {"type": "websocket.connect"}

    async def _send(_message: dict[str, Any]) -> None:
        return None

    ws = WebSocket(
        {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": "/ws/test",
            "raw_path": b"/ws/test",
            "query_string": b"",
            "root_path": "",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("test", 80),
        },
        receive=_receive,
        send=_send,
    )

    path, ticks, max_gap = await _measure_event_loop_liveness(ws_handler(websocket=ws))
    assert path == "/ws/test"
    assert checked == [ws]
    assert ticks >= _MIN_EXPECTED_TICKS
    assert max_gap < _MAX_ALLOWED_GAP_SECONDS


@pytest.mark.asyncio
async def test_ip_limit_middleware_uses_dedicated_capacity_limiter(monkeypatch) -> None:
    """``InstitutionalIPLimitMiddleware`` and ``TenantQuotaMiddleware._limit_failure`` use bounded limiters."""
    observed_limiters: list[anyio.CapacityLimiter | None] = []
    real_run_sync = tenant_quota_module.to_thread.run_sync

    async def _recording_run_sync(func, *args, **kwargs):
        observed_limiters.append(kwargs.get("limiter"))
        return await real_run_sync(func, *args, **kwargs)

    monkeypatch.setattr(tenant_quota_module.to_thread, "run_sync", _recording_run_sync)

    app = FastAPI()
    app.state.limiter = build_limiter(default_limits=["5/minute"], storage_uri="memory://")
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    dedicated_ip_limiter = anyio.CapacityLimiter(16)
    app.add_middleware(InstitutionalIPLimitMiddleware, ip_limit_threads=dedicated_ip_limiter)

    @app.get("/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/ping")
        assert resp.status_code == 200

    assert dedicated_ip_limiter in observed_limiters

    settings = Settings(
        tenant_quota_enabled=True,
        tenant_quota_redis_url="redis://127.0.0.1:6379/15",
        tenant_quota_limits={_TENANT_ID: 50},
    )

    async def _noop_app(_scope, _receive, _send) -> None:
        return None

    quota_mw = TenantQuotaMiddleware(_noop_app, settings=settings, store=MagicMock())
    assert isinstance(quota_mw.ip_limit_threads, anyio.CapacityLimiter)
    assert quota_mw.ip_limit_threads.total_tokens == 16
    req = _make_request("/ping", method="GET")
    req.scope["app"] = app
    observed_limiters.clear()
    await quota_mw._limit_failure(req, JSONResponse({"detail": "unavailable"}, status_code=503))
    assert quota_mw.ip_limit_threads in observed_limiters
