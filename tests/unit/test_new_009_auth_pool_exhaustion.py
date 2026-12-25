"""Regression tests for NEW-009: auth connection-pool capacity reconciliation and bounded failure."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from unittest.mock import MagicMock

import httpx
import psycopg2.pool
import pytest
from fastapi import FastAPI
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from api import auth
from api import database as api_db
from api.models import UserInDB
from api.rate_limit import build_limiter
from api.routers.auth import router as auth_router

pytestmark = pytest.mark.unit


def _build_auth_app() -> FastAPI:
    app = FastAPI()
    app.state.limiter = build_limiter(default_limits=["100/minute"], storage_uri="memory://")
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.include_router(auth_router)
    return app


@pytest.fixture(autouse=True)
def _reset_auth_gate_and_pools() -> Iterator[None]:
    auth._reset_auth_db_concurrency_gate()
    api_db.close_postgres_pool()
    yield
    auth._reset_auth_db_concurrency_gate()
    api_db.close_postgres_pool()


def test_postgres_pool_exhaustion_maps_to_database_pool_exhausted_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """api.database.get_connection enforces bounded checkout and raises DatabasePoolExhaustedError."""
    fake_conn = MagicMock()
    fake_conn.closed = 0
    fake_pool = MagicMock()
    fake_pool.closed = False
    fake_pool.getconn.return_value = fake_conn

    monkeypatch.setattr("psycopg2.pool.ThreadedConnectionPool", MagicMock(return_value=fake_pool))
    monkeypatch.setattr(api_db, "DATABASE_TYPE", "postgresql")
    monkeypatch.setattr(api_db, "DATABASE_URL", "postgresql://user:pass@127.0.0.1:5432/authdb")
    monkeypatch.setenv("API_DB_POOL_ENABLED", "true")
    monkeypatch.setenv("API_DB_POOL_MAX_CONN", "1")
    monkeypatch.setenv("API_DB_POOL_ACQUIRE_TIMEOUT_SECONDS", "0.02")

    with api_db.get_connection() as conn:
        assert conn is fake_conn
        with pytest.raises(api_db.DatabasePoolExhaustedError):
            with api_db.get_connection():
                pass

    # After release, checkout succeeds again.
    with api_db.get_connection() as conn2:
        assert conn2 is fake_conn

    # Even if pool.getconn() raises PoolError directly, it maps to DatabasePoolExhaustedError.
    fake_pool.getconn.side_effect = psycopg2.pool.PoolError("connection pool exhausted")
    with pytest.raises(api_db.DatabasePoolExhaustedError):
        with api_db.get_connection():
            pass


@pytest.mark.asyncio
async def test_auth_me_reconciles_worker_capacity_with_pool_and_returns_503_on_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /api/users/me bounds concurrent DB lookups to API_DB_POOL_MAX_CONN and returns sanitized 503."""
    monkeypatch.setenv("API_DB_POOL_MAX_CONN", "2")
    auth._reset_auth_db_concurrency_gate()

    entered_all = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    active = 0
    peak_active = 0

    def _gated_get_user(username: str) -> UserInDB:
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
            if active >= 2:
                entered_all.set()
        try:
            release.wait(timeout=5.0)
            return UserInDB(
                username=username, email="a@example.com", full_name="Alice", hashed_password="h", disabled=False
            )
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(auth, "get_user", _gated_get_user)
    token = auth.create_access_token({"sub": "alice"})
    app = _build_auth_app()

    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            headers = {"Authorization": f"Bearer {token}"}
            t1 = asyncio.create_task(client.get("/api/users/me", headers=headers))
            t2 = asyncio.create_task(client.get("/api/users/me", headers=headers))
            assert await asyncio.to_thread(entered_all.wait, 5.0)

            # 3rd concurrent request exceeds API_DB_POOL_MAX_CONN=2 -> deterministic sanitized 503!
            overflow = await client.get("/api/users/me", headers=headers)
            assert overflow.status_code == 503
            assert overflow.headers.get("cache-control") == "no-store"
            assert overflow.json() == {"detail": "Authentication service capacity unavailable"}
            assert peak_active == 2

            release.set()
            r1, r2 = await asyncio.gather(t1, t2)
            assert r1.status_code == 200
            assert r2.status_code == 200

            # Capacity recovers cleanly after workers exit.
            r3 = await client.get("/api/users/me", headers=headers)
            assert r3.status_code == 200
    finally:
        release.set()


@pytest.mark.asyncio
async def test_auth_cancellation_does_not_release_capacity_while_worker_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling a blocked auth request must not abandon the worker or release its slot early."""
    monkeypatch.setenv("API_DB_POOL_MAX_CONN", "1")
    auth._reset_auth_db_concurrency_gate()

    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()
    should_block = True

    def _blocking_get_user(username: str) -> UserInDB:
        if should_block:
            entered.set()
            try:
                release.wait(timeout=5.0)
            finally:
                exited.set()
        return UserInDB(
            username=username, email="a@example.com", full_name="Alice", hashed_password="h", disabled=False
        )

    monkeypatch.setattr(auth, "get_user", _blocking_get_user)
    token = auth.create_access_token({"sub": "alice"})
    app = _build_auth_app()

    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            headers = {"Authorization": f"Bearer {token}"}
            blocked_task = asyncio.create_task(client.get("/api/users/me", headers=headers))
            assert await asyncio.to_thread(entered.wait, 5.0)

            blocked_task.cancel()
            await asyncio.sleep(0.03)

            # Worker is STILL blocked -> capacity must NOT be released yet!
            during_cancel = await client.get("/api/users/me", headers=headers)
            assert during_cancel.status_code == 503

            release.set()
            assert await asyncio.to_thread(exited.wait, 5.0)
            with pytest.raises(asyncio.CancelledError):
                await blocked_task

            # Once worker exits, slot is released and next request succeeds.
            should_block = False
            recovered = await client.get("/api/users/me", headers=headers)
            assert recovered.status_code == 200
    finally:
        release.set()


@pytest.mark.asyncio
async def test_auth_endpoints_map_database_pool_exhausted_to_sanitized_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct DatabasePoolExhaustedError from the DB layer returns sanitized 503 on /api/users/me and /token."""
    monkeypatch.setattr(
        auth,
        "get_user",
        lambda _username, **_kwargs: (_ for _ in ()).throw(api_db.DatabasePoolExhaustedError("pool exhausted")),
    )
    token = auth.create_access_token({"sub": "alice"})
    app = _build_auth_app()

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        me_resp = await client.get("/api/users/me", headers={"Authorization": f"Bearer {token}"})
        login_resp = await client.post("/token", data={"username": "alice", "password": "secret"})

    assert me_resp.status_code == 503
    assert me_resp.headers.get("cache-control") == "no-store"
    assert me_resp.json() == {"detail": "Authentication service temporarily unavailable"}

    assert login_resp.status_code == 503
    assert login_resp.headers.get("cache-control") == "no-store"
    assert login_resp.json() == {"detail": "Authentication service temporarily unavailable"}
