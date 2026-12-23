"""Unit and disposable PostgreSQL qualification tests for GET /api/ready (Audit Objective 10)."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

import pytest

from api.api_models import DatabaseHealthResponse, GraphHealthResponse
from api.routers import system as system_router
from api.routers.system import readiness_check


@pytest.fixture(autouse=True)
def _isolate_readiness_env_and_engines(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Scrub hosted DB env vars so unit tests never accidentally connect externally; dispose probe engines."""
    for var in (
        "DATABASE_URL",
        "ASSET_GRAPH_DATABASE_URL",
        "COORDINATION_DATABASE_URL",
        "POSTGRES_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    try:
        yield
    finally:
        system_router._dispose_probe_engines()


@pytest.mark.asyncio
async def test_readiness_returns_200_when_graph_and_db_healthy() -> None:
    """Readiness returns 200 with status='ready' and no-store when serving state and all DBs are healthy."""
    graph_ok = GraphHealthResponse(available=True, lifecycle_state="READY", asset_count=13, relationship_count=19)
    db_ok = DatabaseHealthResponse(configured=True, type="sqlite", reachable=True)

    with (
        patch("api.routers.system.graph_lifecycle.get_runtime_lifecycle_state") as mock_state,
        patch("api.routers.system._get_graph_health", return_value=graph_ok),
        patch("api.routers.system._get_database_health", return_value=db_ok),
        patch("api.routers.system._check_graph_database_reachable", return_value=(False, True)),
        patch("api.routers.system._check_coordination_database_reachable", return_value=(False, True)),
    ):
        mock_state.return_value.value = "READY"
        response = await readiness_check()

    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-store"
    body = json.loads(response.body.decode("utf-8"))
    assert body["status"] == "ready"
    assert body["checks"]["graph"]["available"] is True
    assert body["checks"]["graph"]["asset_count"] == 13
    assert body["checks"]["database"]["reachable"] is True


@pytest.mark.asyncio
async def test_readiness_returns_503_when_graph_unavailable() -> None:
    """Readiness returns 503 with status='not_ready' when no published graph is loaded."""
    graph_down = GraphHealthResponse(
        available=False, lifecycle_state="INITIALIZING", asset_count=0, relationship_count=0
    )
    db_ok = DatabaseHealthResponse(configured=True, type="postgresql", reachable=True)

    with (
        patch("api.routers.system.graph_lifecycle.get_runtime_lifecycle_state") as mock_state,
        patch("api.routers.system._get_graph_health", return_value=graph_down),
        patch("api.routers.system._get_database_health", return_value=db_ok),
    ):
        mock_state.return_value.value = "INITIALIZING"
        response = await readiness_check()

    assert response.status_code == 503
    assert response.headers.get("cache-control") == "no-store"
    body = json.loads(response.body.decode("utf-8"))
    assert body["status"] == "not_ready"
    assert body["checks"]["graph"]["available"] is False


@pytest.mark.asyncio
async def test_readiness_returns_503_when_database_unreachable() -> None:
    """Readiness returns 503 with status='not_ready' when the auth database check fails."""
    graph_ok = GraphHealthResponse(available=True, lifecycle_state="READY", asset_count=13, relationship_count=19)
    db_down = DatabaseHealthResponse(configured=True, type="postgresql", reachable=False)

    with (
        patch("api.routers.system.graph_lifecycle.get_runtime_lifecycle_state") as mock_state,
        patch("api.routers.system._get_graph_health", return_value=graph_ok),
        patch("api.routers.system._get_database_health", return_value=db_down),
        patch("api.routers.system._check_graph_database_reachable", return_value=(False, True)),
        patch("api.routers.system._check_coordination_database_reachable", return_value=(False, True)),
    ):
        mock_state.return_value.value = "READY"
        response = await readiness_check()

    assert response.status_code == 503
    assert response.headers.get("cache-control") == "no-store"
    body = json.loads(response.body.decode("utf-8"))
    assert body["status"] == "not_ready"
    assert body["checks"]["database"]["reachable"] is False


@pytest.mark.asyncio
async def test_readiness_rejects_non_serving_states_and_all_db_boundaries() -> None:
    """Rejects INITIALIZING/UNINITIALIZED/FAILED/SHUTTING_DOWN/STOPPED/unknown and split graph/coord DB failures."""
    db_ok = DatabaseHealthResponse(configured=True, type="postgresql", reachable=True)

    for bad_state in ("INITIALIZING", "UNINITIALIZED", "FAILED", "SHUTTING_DOWN", "STOPPED", "UNKNOWN_BOGUS"):
        with patch("api.routers.system.graph_lifecycle.get_runtime_lifecycle_state") as mock_state:
            mock_state.return_value.value = bad_state
            resp = await readiness_check()
        assert resp.status_code == 503
        assert resp.headers.get("cache-control") == "no-store"
        body = json.loads(resp.body.decode("utf-8"))
        assert body["status"] == "not_ready"
        assert body["checks"]["graph"]["lifecycle_state"] == bad_state

    graph_ok = GraphHealthResponse(available=True, lifecycle_state="READY", asset_count=13, relationship_count=19)
    with (
        patch("api.routers.system.graph_lifecycle.get_runtime_lifecycle_state") as mock_state,
        patch("api.routers.system._get_graph_health", return_value=graph_ok),
        patch("api.routers.system._get_database_health", return_value=db_ok),
        patch("api.routers.system._check_graph_database_reachable", return_value=(True, False)),
        patch("api.routers.system._check_coordination_database_reachable", return_value=(True, True)),
    ):
        mock_state.return_value.value = "READY"
        resp_graph_db_down = await readiness_check()
    assert resp_graph_db_down.status_code == 503
    assert json.loads(resp_graph_db_down.body.decode("utf-8"))["checks"]["graph_database"] == {
        "configured": True,
        "reachable": False,
    }

    with (
        patch("api.routers.system.graph_lifecycle.get_runtime_lifecycle_state") as mock_state,
        patch("api.routers.system._get_graph_health", return_value=graph_ok),
        patch("api.routers.system._get_database_health", return_value=db_ok),
        patch("api.routers.system._check_graph_database_reachable", return_value=(True, True)),
        patch("api.routers.system._check_coordination_database_reachable", return_value=(True, False)),
    ):
        mock_state.return_value.value = "READY"
        resp_coord_down = await readiness_check()
    assert resp_coord_down.status_code == 503
    assert json.loads(resp_coord_down.body.decode("utf-8"))["checks"]["coordination_database"] == {
        "configured": True,
        "reachable": False,
    }


@pytest.mark.asyncio
async def test_readiness_deadline_budget_exhaustion_sanitized_errors_and_mid_probe_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exhausted deadline stops launching further probes; unexpected errors return sanitized 503; mid-probe drain 503s."""
    graph_ok = GraphHealthResponse(available=True, lifecycle_state="READY", asset_count=13, relationship_count=19)
    db_ok = DatabaseHealthResponse(configured=True, type="postgresql", reachable=True)

    # 1. Mid-probe shutdown transition deterministically returns 503.
    state_seq = iter([SimpleNamespace(value="READY"), SimpleNamespace(value="SHUTTING_DOWN")])
    with (
        patch("api.routers.system.graph_lifecycle.get_runtime_lifecycle_state", side_effect=lambda: next(state_seq)),
        patch("api.routers.system._get_graph_health", return_value=graph_ok),
        patch("api.routers.system._get_database_health", return_value=db_ok),
        patch("api.routers.system._check_graph_database_reachable", return_value=(False, True)),
        patch("api.routers.system._check_coordination_database_reachable", return_value=(False, True)),
    ):
        resp_drain = await readiness_check()
    assert resp_drain.status_code == 503
    assert json.loads(resp_drain.body.decode("utf-8"))["checks"]["graph"]["lifecycle_state"] == "SHUTTING_DOWN"

    # 2. When auth DB probe exhausts the shared deadline, graph & coordination probes are NOT launched.
    graph_probe_called = False
    coord_probe_called = False

    def _slow_auth_db(*, deadline: float | None = None) -> DatabaseHealthResponse:
        time.sleep(0.08)
        return db_ok

    def _graph_probe(*, deadline: float | None = None) -> tuple[bool, bool]:
        nonlocal graph_probe_called
        graph_probe_called = True
        return True, True

    def _coord_probe(*, deadline: float | None = None) -> tuple[bool, bool]:
        nonlocal coord_probe_called
        coord_probe_called = True
        return True, True

    with (
        patch("api.routers.system.graph_lifecycle.get_runtime_lifecycle_state") as mock_state,
        patch("api.routers.system._get_graph_health", return_value=graph_ok),
        patch("api.routers.system._get_database_health", side_effect=_slow_auth_db),
        patch("api.routers.system._check_graph_database_reachable", side_effect=_graph_probe),
        patch("api.routers.system._check_coordination_database_reachable", side_effect=_coord_probe),
    ):
        mock_state.return_value.value = "READY"
        is_ready, payload = system_router._evaluate_readiness_sync(timeout_seconds=0.05)
    assert is_ready is False
    assert payload["reason"] == "readiness_probe_timeout"
    assert graph_probe_called is False
    assert coord_probe_called is False

    # 3. Unexpected probe exception returns sanitized 503 with no-store (never leaks traceback/details).
    monkeypatch.setattr(
        system_router,
        "_evaluate_readiness_sync",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("secret_dsn_leak_guard")),
    )
    resp_err = await readiness_check()
    assert resp_err.status_code == 503
    assert resp_err.headers.get("cache-control") == "no-store"
    err_body = json.loads(resp_err.body.decode("utf-8"))
    assert err_body == {"status": "not_ready", "reason": "readiness_probe_error"}
    assert "secret_dsn_leak_guard" not in resp_err.body.decode("utf-8")


@pytest.mark.asyncio
async def test_readiness_bounded_concurrency_cancellation_slot_recovery_and_liveness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocked workers retain slots until exit; cancellation/timeout saturate cleanly and recover deterministically."""
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()
    entered_count = 0
    exited_count = 0
    lock = threading.Lock()

    def _blocking_eval(*, timeout_seconds: float = 2.0):
        nonlocal entered_count, exited_count
        with lock:
            entered_count += 1
            if entered_count >= 2:
                entered.set()
        try:
            release.wait(timeout=5.0)
            return True, {"status": "ready"}
        finally:
            with lock:
                exited_count += 1
                if exited_count >= 2:
                    exited.set()

    monkeypatch.setattr(system_router, "_evaluate_readiness_sync", _blocking_eval)
    monkeypatch.setattr(system_router, "_READINESS_PROBE_TIMEOUT_SECONDS", 0.1)

    t1 = asyncio.create_task(readiness_check())
    t2 = asyncio.create_task(readiness_check())
    assert await asyncio.to_thread(entered.wait, 5.0)

    # 3rd concurrent probe fails closed immediately with saturation while both workers are blocked.
    resp_sat = await readiness_check()
    assert resp_sat.status_code == 503
    assert json.loads(resp_sat.body.decode("utf-8"))["reason"] == "readiness_probe_saturated"

    # Cancel t1 while blocked; t2 hits timeout. Workers STILL own the 2 slots until release.set()!
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1
    r2 = await t2
    assert r2.status_code == 503
    assert json.loads(r2.body.decode("utf-8"))["reason"] == "readiness_probe_timeout"

    # Still saturated because underlying blocked workers have not exited yet (concurrency bound preserved!).
    resp_still_sat = await readiness_check()
    assert resp_still_sat.status_code == 503
    assert json.loads(resp_still_sat.body.decode("utf-8"))["reason"] == "readiness_probe_saturated"

    # Unblock workers and wait deterministically for both to exit and release their slots.
    release.set()
    assert await asyncio.to_thread(exited.wait, 5.0)

    # Poll briefly until worker finally releases semaphore, then verify slot recovery succeeds!
    monkeypatch.setattr(system_router, "_evaluate_readiness_sync", lambda **_kw: (True, {"status": "ready"}))
    monkeypatch.setattr(system_router, "_READINESS_PROBE_TIMEOUT_SECONDS", 2.0)
    recovered = None
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        resp_after = await readiness_check()
        if resp_after.status_code == 200:
            recovered = resp_after
            break
        await asyncio.sleep(0.01)
    assert recovered is not None and recovered.status_code == 200

    # Liveness (/api/health) stays strictly distinct.
    liveness = await system_router.health_check()
    assert liveness["status"] == "healthy"


@pytest.mark.asyncio
async def test_readiness_real_postgresql_statement_timeout_and_slot_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opt-in disposable PostgreSQL 15/16 test proving real statement_timeout enforcement and slot recovery."""
    pg_url = os.getenv("FARDB_OBJ10_DISPOSABLE_PG_URL", "").strip()
    if not pg_url or os.getenv("FARDB_OBJ10_DISPOSABLE_PG_OPT_IN", "").strip() != "1":
        pytest.skip("Set FARDB_OBJ10_DISPOSABLE_PG_URL and FARDB_OBJ10_DISPOSABLE_PG_OPT_IN=1 for PG timeout test")
    host = (urlparse(pg_url).hostname or "").strip().lower()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError(f"Refusing non-loopback PostgreSQL host: {host!r}")

    # 1. Normal fast SELECT 1 succeeds against real PostgreSQL.
    assert system_router._probe_sqlalchemy_url(pg_url, event_prefix="pg_test", deadline=time.monotonic() + 2.0) is True

    # 2. Slow pg_sleep(5) hits PostgreSQL SET LOCAL statement_timeout promptly (< 1.5s) and returns False!
    started = time.monotonic()
    ok = system_router._probe_sqlalchemy_url(
        pg_url,
        event_prefix="pg_timeout",
        deadline=time.monotonic() + 0.25,
        probe_sql="SELECT pg_sleep(5)",
    )
    elapsed = time.monotonic() - started
    assert ok is False
    assert elapsed < 1.5

    # 3. Subsequent fast probe against the cached engine succeeds cleanly (slot & pool recovered).
    assert (
        system_router._probe_sqlalchemy_url(pg_url, event_prefix="pg_recover", deadline=time.monotonic() + 2.0) is True
    )
