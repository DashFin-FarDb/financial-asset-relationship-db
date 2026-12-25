"""Regression tests for NEW-002: bounded, sanitized IP-limit Redis boundary in both quota middleware paths."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import anyio
import httpx
import pytest
import redis.exceptions
from fastapi import FastAPI
from limits.errors import StorageError
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from api import auth
from api.middleware import tenant_quota as tenant_quota_module
from api.middleware.tenant_quota import InstitutionalIPLimitMiddleware, TenantQuotaMiddleware
from api.models import UserInDB
from api.rate_limit import build_limiter
from api.routers import assets as assets_router_module
from api.tenant_quota_identity import InstitutionalIdentity
from api.tenant_quota_store import QuotaDecision, QuotaUnavailable
from src.config.settings import Settings

pytestmark = pytest.mark.unit
_TENANT_ID = "tid_" + "a" * 32


class _UnavailableQuotaStore:
    """Quota store that triggers TenantQuotaMiddleware._limit_failure via QuotaUnavailable."""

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


def _build_ip_limit_app(
    *,
    default_limits: list[str] | None = None,
    ip_limit_threads: anyio.CapacityLimiter | None = None,
    ip_limit_slots: anyio.Semaphore | None = None,
) -> FastAPI:
    app = FastAPI()
    app.state.limiter = build_limiter(default_limits=default_limits or ["2/minute"], storage_uri="memory://")
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.add_middleware(
        InstitutionalIPLimitMiddleware,
        ip_limit_threads=ip_limit_threads,
        ip_limit_slots=ip_limit_slots,
    )

    @app.get("/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    return app


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: redis.exceptions.ConnectionError("redis://secret-pass@127.0.0.1:6379 refused"),
        lambda: StorageError("redis://secret-pass@127.0.0.1:6379 storage down"),
    ],
)
async def test_ip_limit_middleware_redis_outage_returns_sanitized_503(monkeypatch, exc_factory) -> None:
    """InstitutionalIPLimitMiddleware must return sanitized 503 (never 500/AttributeError) on Redis outage."""
    app = _build_ip_limit_app()

    def _failing_check(_request, _func, _in_middleware: bool) -> None:
        raise exc_factory()

    monkeypatch.setattr(app.state.limiter, "_check_request_limit", _failing_check)

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/ping")

    assert resp.status_code == 503
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.json() == {"detail": "Shared coordination state unavailable."}
    assert "secret-pass" not in resp.text


@pytest.mark.asyncio
async def test_tenant_quota_limit_failure_redis_outage_returns_sanitized_503(monkeypatch) -> None:
    """TenantQuotaMiddleware._limit_failure must also fail closed with sanitized 503 on IP-limiter Redis outage."""
    monkeypatch.setattr(
        tenant_quota_module,
        "resolve_institutional_identity",
        lambda _req, _limits: InstitutionalIdentity(actor="alice", tenant=_TENANT_ID, jti="jti-outage"),
    )
    monkeypatch.setattr(auth, "get_user", lambda u: UserInDB(username=u, hashed_password="x", disabled=False))
    monkeypatch.setattr(assets_router_module, "get_graph", lambda: SimpleNamespace(assets={}, relationships={}))

    settings = Settings(
        tenant_quota_enabled=True,
        tenant_quota_redis_url="redis://127.0.0.1:6379/15",
        tenant_quota_limits={_TENANT_ID: 50},
    )
    app = FastAPI()
    app.state.limiter = build_limiter(default_limits=["5/minute"], storage_uri="memory://")
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    def _failing_check(_request, _func, _in_middleware: bool) -> None:
        raise redis.exceptions.ConnectionError("redis://secret-token@redis.internal:6379 down")

    monkeypatch.setattr(app.state.limiter, "_check_request_limit", _failing_check)
    app.add_middleware(InstitutionalIPLimitMiddleware)
    app.add_middleware(TenantQuotaMiddleware, settings=settings, store=_UnavailableQuotaStore())
    app.include_router(assets_router_module.router)

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/api/assets", headers={"Authorization": "Bearer dummy-token"})

    assert resp.status_code == 503
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.json() == {"detail": "Shared coordination state unavailable."}
    assert "secret-token" not in resp.text


@pytest.mark.asyncio
async def test_ip_limit_middleware_capacity_exhaustion_contention_and_recovery(monkeypatch) -> None:
    """Saturated IP-limit slots return deterministic 503 without queuing, and recover when the worker exits."""
    entered = threading.Event()
    release = threading.Event()
    should_block = True

    app = _build_ip_limit_app(
        default_limits=["10/minute"],
        ip_limit_threads=anyio.CapacityLimiter(1),
        ip_limit_slots=anyio.Semaphore(1),
    )
    original_check = app.state.limiter._check_request_limit

    def _gated_check(request, func, in_middleware: bool) -> None:
        if should_block:
            entered.set()
            release.wait(timeout=5.0)
        return original_check(request, func, in_middleware)

    monkeypatch.setattr(app.state.limiter, "_check_request_limit", _gated_check)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        in_flight = asyncio.create_task(client.get("/ping"))
        assert await asyncio.to_thread(entered.wait, 5.0)

        # Second concurrent request fails fast with sanitized 503 capacity exhaustion.
        contended = await client.get("/ping")
        assert contended.status_code == 503
        assert contended.headers.get("cache-control") == "no-store"
        assert contended.json() == {"detail": "Rate limit admission capacity unavailable"}

        release.set()
        first = await in_flight
        assert first.status_code == 200

        # After worker exits, capacity is recovered.
        should_block = False
        recovered = await client.get("/ping")
        assert recovered.status_code == 200


@pytest.mark.asyncio
async def test_ip_limit_middleware_cancellation_retains_slot_until_worker_exits(monkeypatch) -> None:
    """Cancelling an in-flight IP-limit check must not release its slot while the worker is still blocked."""
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()
    should_block = True

    slots = anyio.Semaphore(1)
    threads = anyio.CapacityLimiter(1)
    app = _build_ip_limit_app(default_limits=["10/minute"], ip_limit_threads=threads, ip_limit_slots=slots)
    original_check = app.state.limiter._check_request_limit

    def _blocking_check(request, func, in_middleware: bool) -> None:
        if should_block:
            entered.set()
            try:
                release.wait(timeout=5.0)
            finally:
                exited.set()
        return original_check(request, func, in_middleware)

    monkeypatch.setattr(app.state.limiter, "_check_request_limit", _blocking_check)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        task = asyncio.create_task(client.get("/ping"))
        assert await asyncio.to_thread(entered.wait, 5.0)
        assert slots.value == 0

        task.cancel()
        await asyncio.sleep(0.03)
        # Worker is still blocked -> slot must NOT have been released prematurely!
        assert slots.value == 0
        saturated = await client.get("/ping")
        assert saturated.status_code == 503

        release.set()
        assert await asyncio.to_thread(exited.wait, 5.0)
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.01)

        assert slots.value == 1
        should_block = False
        recovered = await client.get("/ping")
        assert recovered.status_code == 200


@pytest.mark.asyncio
async def test_ip_limit_middleware_preserves_429_rate_limit_exceeded() -> None:
    """Normal RateLimitExceeded still produces 429 on InstitutionalIPLimitMiddleware."""
    app = _build_ip_limit_app(default_limits=["1/minute"])
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        first = await client.get("/ping")
        second = await client.get("/ping")
    assert first.status_code == 200
    assert second.status_code == 429
