"""Regression tests for NEW-004: readiness (/api/ready) reflects required shared state within a bounded deadline."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from api.api_models import DatabaseHealthResponse, GraphHealthResponse
from api.routers import system as system_router
from api.routers.system import detailed_health_check, readiness_check

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for var in (
        "DATABASE_URL",
        "ASSET_GRAPH_DATABASE_URL",
        "COORDINATION_DATABASE_URL",
        "POSTGRES_URL",
        "REQUIRE_SHARED_STATE",
        "REQUIRE_SHARED_RATE_LIMIT_STORE",
        "SHARED_STATE_REDIS_URL",
        "RATE_LIMIT_STORAGE_URI",
        "UPSTASH_REDIS_URL",
        "REDIS_URL",
        "TENANT_QUOTA_ENABLED",
        "TENANT_QUOTA_REDIS_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    try:
        yield
    finally:
        system_router._dispose_probe_engines()


def _healthy_core_patches():
    graph_ok = GraphHealthResponse(available=True, lifecycle_state="READY", asset_count=10, relationship_count=15)
    db_ok = DatabaseHealthResponse(configured=True, type="sqlite", reachable=True)
    return (
        patch(
            "api.routers.system.graph_lifecycle.get_runtime_lifecycle_state",
            return_value=SimpleNamespace(value="READY"),
        ),
        patch("api.routers.system._get_graph_health", return_value=graph_ok),
        patch("api.routers.system._get_database_health", return_value=db_ok),
        patch("api.routers.system._check_graph_database_reachable", return_value=(False, True)),
        patch("api.routers.system._check_coordination_database_reachable", return_value=(False, True)),
    )


@pytest.mark.asyncio
async def test_readiness_optional_shared_state_returns_200(monkeypatch: pytest.MonkeyPatch) -> None:
    """Optional mode (REQUIRE_SHARED_STATE=false, tenant_quota_enabled=false) returns 200 without probing Redis."""
    monkeypatch.setenv("REQUIRE_SHARED_STATE", "false")
    monkeypatch.setattr(system_router, "get_settings", lambda: SimpleNamespace(tenant_quota_enabled=False))

    p1, p2, p3, p4, p5 = _healthy_core_patches()
    with p1, p2, p3, p4, p5:
        resp = await readiness_check()

    assert resp.status_code == 200
    body = json.loads(resp.body.decode("utf-8"))
    assert body["status"] == "ready"
    assert body["checks"]["shared_state"] == {"required": False, "configured": False, "reachable": True}


@pytest.mark.asyncio
async def test_readiness_required_shared_state_missing_and_unreachable_returns_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Required mode fails closed with 503 when Redis is missing or unreachable, and recovers when reachable."""
    monkeypatch.setenv("REQUIRE_SHARED_STATE", "true")
    monkeypatch.setattr(system_router, "get_settings", lambda: SimpleNamespace(tenant_quota_enabled=False))

    p1, p2, p3, p4, p5 = _healthy_core_patches()
    with p1, p2, p3, p4, p5:
        # 1. Missing Redis URL -> 503.
        missing_resp = await readiness_check()
        assert missing_resp.status_code == 503
        missing_body = json.loads(missing_resp.body.decode("utf-8"))
        assert missing_body["status"] == "not_ready"
        assert missing_body["checks"]["shared_state"] == {"required": True, "configured": False, "reachable": False}

        # 2. Configured Redis URL unreachable -> 503.
        monkeypatch.setenv("SHARED_STATE_REDIS_URL", "redis://127.0.0.1:6399/0")
        with patch("api.routers.system._probe_redis_url", return_value=False):
            down_resp = await readiness_check()
        assert down_resp.status_code == 503
        down_body = json.loads(down_resp.body.decode("utf-8"))
        assert down_body["status"] == "not_ready"
        assert down_body["checks"]["shared_state"] == {"required": True, "configured": True, "reachable": False}

        # 3. Recovery -> 200.
        with patch("api.routers.system._probe_redis_url", return_value=True):
            up_resp = await readiness_check()
        assert up_resp.status_code == 200
        up_body = json.loads(up_resp.body.decode("utf-8"))
        assert up_body["status"] == "ready"
        assert up_body["checks"]["shared_state"] == {"required": True, "configured": True, "reachable": True}


@pytest.mark.asyncio
async def test_readiness_required_tenant_quota_redis_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    """When tenant_quota_enabled=True, readiness probes tenant_quota_redis_url and reflects availability."""
    monkeypatch.setattr(
        system_router,
        "get_settings",
        lambda: SimpleNamespace(tenant_quota_enabled=True, tenant_quota_redis_url="redis://127.0.0.1:6379/15"),
    )

    p1, p2, p3, p4, p5 = _healthy_core_patches()
    with p1, p2, p3, p4, p5:
        with patch("api.routers.system._probe_redis_url", return_value=False) as probe_mock:
            down_resp = await readiness_check()
        assert down_resp.status_code == 503
        assert probe_mock.call_count == 1
        assert json.loads(down_resp.body.decode("utf-8"))["checks"]["shared_state"] == {
            "required": True,
            "configured": True,
            "reachable": False,
        }


@pytest.mark.asyncio
async def test_readiness_slow_redis_respects_deadline_concurrency_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slow Redis honors the bounded readiness deadline, saturates cleanly under concurrency, and recovers."""
    monkeypatch.setenv("REQUIRE_SHARED_STATE", "true")
    monkeypatch.setenv("SHARED_STATE_REDIS_URL", "redis://127.0.0.1:6379/0")
    monkeypatch.setattr(system_router, "get_settings", lambda: SimpleNamespace(tenant_quota_enabled=False))
    monkeypatch.setattr(system_router, "_READINESS_PROBE_TIMEOUT_SECONDS", 0.12)

    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()
    count_lock = threading.Lock()
    entered_count = 0
    exited_count = 0

    def _slow_redis_probe(_url: str, *, event_prefix: str, deadline: float) -> bool:
        del event_prefix, deadline
        nonlocal entered_count, exited_count
        with count_lock:
            entered_count += 1
            if entered_count >= 2:
                entered.set()
        try:
            release.wait(timeout=5.0)
            return True
        finally:
            with count_lock:
                exited_count += 1
                if exited_count >= 2:
                    exited.set()

    p1, p2, p3, p4, p5 = _healthy_core_patches()
    with p1, p2, p3, p4, p5, patch("api.routers.system._probe_redis_url", side_effect=_slow_redis_probe):
        started = time.monotonic()
        t1 = asyncio.create_task(readiness_check())
        t2 = asyncio.create_task(readiness_check())
        assert await asyncio.to_thread(entered.wait, 5.0)

        # 3rd concurrent probe fails closed immediately with saturation.
        sat = await readiness_check()
        assert sat.status_code == 503
        assert json.loads(sat.body.decode("utf-8"))["reason"] == "readiness_probe_saturated"

        # First two time out within the bounded deadline.
        r1, r2 = await asyncio.gather(t1, t2)
        elapsed = time.monotonic() - started
        assert r1.status_code == 503
        assert r2.status_code == 503
        assert json.loads(r1.body.decode("utf-8"))["reason"] == "readiness_probe_timeout"
        assert elapsed < 1.0

        release.set()
        assert await asyncio.to_thread(exited.wait, 5.0)

    # Recovery after slow Redis heals.
    monkeypatch.setattr(system_router, "_READINESS_PROBE_TIMEOUT_SECONDS", 2.0)
    p1, p2, p3, p4, p5 = _healthy_core_patches()
    with p1, p2, p3, p4, p5, patch("api.routers.system._probe_redis_url", return_value=True):
        recovered = None
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            resp = await readiness_check()
            if resp.status_code == 200:
                recovered = resp
                break
            await asyncio.sleep(0.01)
    assert recovered is not None and recovered.status_code == 200


def test_detailed_health_diagnostic_contract_preserved() -> None:
    """GET /api/health/detailed preserves its DetailedHealthResponse diagnostic contract."""
    graph_ok = GraphHealthResponse(available=True, lifecycle_state="READY", asset_count=5, relationship_count=7)
    db_ok = DatabaseHealthResponse(configured=True, type="sqlite", reachable=True)
    with (
        patch("api.routers.system._get_graph_health", return_value=graph_ok),
        patch("api.routers.system._get_database_health", return_value=db_ok),
        patch("api.routers.system._get_graph_persistence_configured", return_value=True),
    ):
        resp = detailed_health_check()

    assert resp.status == "healthy"
    assert resp.graph_persistence_configured is True
    assert resp.graph.asset_count == 5
    assert resp.database.reachable is True
