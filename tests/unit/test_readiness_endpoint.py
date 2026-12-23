"""Unit tests for the strict GET /api/ready readiness probe endpoint."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from api.api_models import DatabaseHealthResponse, GraphHealthResponse
from api.routers.system import readiness_check


@pytest.mark.asyncio
async def test_readiness_returns_200_when_graph_and_db_healthy() -> None:
    """Readiness returns 200 with status='ready' when both graph and DB checks pass."""
    graph_ok = GraphHealthResponse(available=True, lifecycle_state="ready", asset_count=13, relationship_count=19)
    db_ok = DatabaseHealthResponse(configured=True, type="sqlite", reachable=True)

    with (
        patch("api.routers.system._get_graph_health", return_value=graph_ok),
        patch("api.routers.system._get_database_health", return_value=db_ok),
    ):
        response = await readiness_check()

    assert response.status_code == 200
    body = json.loads(response.body.decode("utf-8"))
    assert body["status"] == "ready"
    assert body["checks"]["graph"]["available"] is True
    assert body["checks"]["graph"]["asset_count"] == 13
    assert body["checks"]["database"]["reachable"] is True


@pytest.mark.asyncio
async def test_readiness_returns_503_when_graph_unavailable() -> None:
    """Readiness returns 503 with status='not_ready' when no published graph is loaded."""
    graph_down = GraphHealthResponse(
        available=False, lifecycle_state="initializing", asset_count=0, relationship_count=0
    )
    db_ok = DatabaseHealthResponse(configured=True, type="postgresql", reachable=True)

    with (
        patch("api.routers.system._get_graph_health", return_value=graph_down),
        patch("api.routers.system._get_database_health", return_value=db_ok),
    ):
        response = await readiness_check()

    assert response.status_code == 503
    body = json.loads(response.body.decode("utf-8"))
    assert body["status"] == "not_ready"
    assert body["checks"]["graph"]["available"] is False


@pytest.mark.asyncio
async def test_readiness_returns_503_when_database_unreachable() -> None:
    """Readiness returns 503 with status='not_ready' when the database check fails."""
    graph_ok = GraphHealthResponse(available=True, lifecycle_state="ready", asset_count=13, relationship_count=19)
    db_down = DatabaseHealthResponse(configured=True, type="postgresql", reachable=False)

    with (
        patch("api.routers.system._get_graph_health", return_value=graph_ok),
        patch("api.routers.system._get_database_health", return_value=db_down),
    ):
        response = await readiness_check()

    assert response.status_code == 503
    body = json.loads(response.body.decode("utf-8"))
    assert body["status"] == "not_ready"
    assert body["checks"]["database"]["reachable"] is False
    assert response.headers.get("cache-control") == "no-store"


@pytest.mark.asyncio
async def test_readiness_returns_503_for_non_serving_lifecycle_and_unreachable_graph_db() -> None:
    """Readiness rejects non-serving lifecycle states (FAILED/SHUTTING_DOWN) and unreachable graph DB with 503."""
    db_ok = DatabaseHealthResponse(configured=True, type="postgresql", reachable=True)

    for bad_state in ("FAILED", "SHUTTING_DOWN", "INITIALIZING", "STOPPED"):
        graph_bad = GraphHealthResponse(
            available=True, lifecycle_state=bad_state, asset_count=13, relationship_count=19
        )
        with (
            patch("api.routers.system._get_graph_health", return_value=graph_bad),
            patch("api.routers.system._get_database_health", return_value=db_ok),
            patch("api.routers.system._check_graph_database_reachable", return_value=(True, True)),
        ):
            resp = await readiness_check()
        assert resp.status_code == 503
        assert resp.headers.get("cache-control") == "no-store"
        assert json.loads(resp.body.decode("utf-8"))["status"] == "not_ready"

    # Split graph DB unreachable must fail closed with 503 even if auth DB and in-memory graph are up.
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
    body = json.loads(resp_graph_db_down.body.decode("utf-8"))
    assert body["status"] == "not_ready"
    assert body["checks"]["graph_database"] == {"configured": True, "reachable": False}

    # Separate coordination DB unreachable must also fail closed with 503.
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
    coord_body = json.loads(resp_coord_down.body.decode("utf-8"))
    assert coord_body["checks"]["coordination_database"] == {"configured": True, "reachable": False}


@pytest.mark.asyncio
async def test_readiness_draining_mid_probe_saturation_timeout_and_distinct_liveness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mid-probe shutdown drains deterministically; saturation/timeout fail closed 503; liveness stays 200."""
    import asyncio
    import threading
    from types import SimpleNamespace

    from api.routers import system as system_router

    # 1. Shutdown transition occurring mid-probe deterministically returns 503 not_ready.
    state_seq = iter([SimpleNamespace(value="READY"), SimpleNamespace(value="SHUTTING_DOWN")])
    graph_ok = GraphHealthResponse(available=True, lifecycle_state="READY", asset_count=13, relationship_count=19)
    db_ok = DatabaseHealthResponse(configured=True, type="postgresql", reachable=True)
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

    # 2. Bounded concurrency: saturating the 2 probe slots makes a 3rd probe fail closed 503 immediately,
    #    and exceeding the probe deadline returns 503 readiness_probe_timeout.
    entered = threading.Event()
    release = threading.Event()
    entered_count = 0
    entered_lock = threading.Lock()

    def _blocking_eval(*, timeout_seconds: float = 2.0):
        nonlocal entered_count
        with entered_lock:
            entered_count += 1
            if entered_count >= 2:
                entered.set()
        release.wait(timeout=5.0)
        return True, {"status": "ready"}

    monkeypatch.setattr(system_router, "_evaluate_readiness_sync", _blocking_eval)
    monkeypatch.setattr(system_router, "_READINESS_PROBE_TIMEOUT_SECONDS", 0.1)

    t1 = asyncio.create_task(readiness_check())
    t2 = asyncio.create_task(readiness_check())
    assert await asyncio.to_thread(entered.wait, 5.0)

    # 3rd concurrent probe sees saturation immediately without spawning unbounded threads.
    resp_sat = await readiness_check()
    assert resp_sat.status_code == 503
    assert json.loads(resp_sat.body.decode("utf-8"))["reason"] == "readiness_probe_saturated"

    # Blocked probes hit deadline and return 503 readiness_probe_timeout.
    r1, r2 = await asyncio.gather(t1, t2)
    assert r1.status_code == 503 and json.loads(r1.body.decode("utf-8"))["reason"] == "readiness_probe_timeout"
    assert r2.status_code == 503 and json.loads(r2.body.decode("utf-8"))["reason"] == "readiness_probe_timeout"
    release.set()

    # 3. Liveness (/api/health) remains strictly distinct from readiness/DB outages.
    liveness = await system_router.health_check()
    assert liveness["status"] == "healthy"


@pytest.mark.asyncio
async def test_readiness_offloads_blocking_probes_off_event_loop() -> None:
    """Readiness executes blocking DB probes in a worker thread without stalling the asyncio event loop."""
    import asyncio
    import threading

    main_thread_id = threading.get_ident()
    probe_thread_ids: list[int] = []

    def _recording_db_health() -> DatabaseHealthResponse:
        probe_thread_ids.append(threading.get_ident())
        return DatabaseHealthResponse(configured=True, type="sqlite", reachable=True)

    graph_ok = GraphHealthResponse(available=True, lifecycle_state="READY", asset_count=13, relationship_count=19)
    with (
        patch("api.routers.system.graph_lifecycle.get_runtime_lifecycle_state") as mock_state,
        patch("api.routers.system._get_graph_health", return_value=graph_ok),
        patch("api.routers.system._get_database_health", side_effect=_recording_db_health),
        patch("api.routers.system._check_graph_database_reachable", return_value=(False, True)),
        patch("api.routers.system._check_coordination_database_reachable", return_value=(False, True)),
    ):
        mock_state.return_value.value = "READY"
        resp = await asyncio.wait_for(readiness_check(), timeout=5.0)
    assert resp.status_code == 200
    assert probe_thread_ids and probe_thread_ids[0] != main_thread_id
