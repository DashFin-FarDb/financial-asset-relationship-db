"""Deterministic tests for Objective 7 in-flight idempotency reservation hardening."""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from api.api_models import GraphRebuildResponse
from api.idempotency import (
    IdempotencyConflictError,
    IdempotencyStore,
    IdempotencyStoreSaturatedError,
    fingerprint_request,
)
from api.models import User
from api.routers import graph_admin
from api.tenant_context import TenantContext

UTC = timezone.utc


class _MutableClock:
    """Deterministic UTC clock for TTL expiry tests."""

    def __init__(self, initial: datetime) -> None:
        self._now = initial
        self._lock = threading.Lock()

    def __call__(self) -> datetime:
        with self._lock:
            return self._now

    def advance(self, *, seconds: float) -> datetime:
        with self._lock:
            self._now = self._now + timedelta(seconds=seconds)
            return self._now


@pytest.mark.asyncio
async def test_ttl_expiry_never_evicts_live_reservation_while_shielded_worker_is_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Advancing past TTL while a real shielded rebuild worker is paused must not evict its reservation."""
    clock = _MutableClock(datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC))
    store = IdempotencyStore(ttl_seconds=30.0, max_entries=8, clock=clock)
    monkeypatch.setattr(graph_admin, "rebuild_idempotency_store", store)

    worker_started = threading.Event()
    release_worker = threading.Event()
    worker_calls = 0

    def _paused_rebuild_sync(_settings, *, user_ref: str, execution_id: str) -> GraphRebuildResponse:
        nonlocal worker_calls
        worker_calls += 1
        call_num = worker_calls
        if call_num == 1:
            worker_started.set()
            assert release_worker.wait(timeout=5.0)
        return GraphRebuildResponse(
            source="real_data",
            asset_count=10 + call_num,
            relationship_count=20 + call_num,
            regulatory_event_count=call_num,
        )

    monkeypatch.setattr(graph_admin, "_perform_rebuild_and_persist_sync", _paused_rebuild_sync)

    user = User(username="operator", disabled=False)
    tenant = TenantContext(tenant_id="tenant-ttl", actor_id="operator", isolation_enforced=True)

    task = asyncio.create_task(
        graph_admin.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key="inflight-ttl-001",
        )
    )
    try:
        assert await asyncio.to_thread(worker_started.wait, 5.0)

        # Advance synthetic clock well past ttl_seconds while the real shielded worker is paused.
        clock.advance(seconds=120.0)

        # Retry with the same key must still see the live reservation (409 Conflict), not start a second run.
        with pytest.raises(HTTPException) as exc_info:
            await graph_admin.rebuild_graph(
                current_user=user,
                tenant_ctx=tenant,
                idempotency_key="inflight-ttl-001",
            )
        assert exc_info.value.status_code == 409
        assert "already in progress" in str(exc_info.value.detail)
        assert worker_calls == 1

        # Release the shielded worker and verify completion.
        release_worker.set()
        first_response = await asyncio.wait_for(task, timeout=5.0)
        assert first_response.asset_count == 11
        assert worker_calls == 1

        # Retry after completion replays the cached response without executing the worker again.
        replayed = await graph_admin.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key="inflight-ttl-001",
        )
        assert replayed == first_response
        assert worker_calls == 1

        # Once completed AND expired past TTL, the completed entry is pruned and a new execution runs.
        clock.advance(seconds=31.0)
        fresh_response = await graph_admin.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key="inflight-ttl-001",
        )
        assert fresh_response.asset_count == 12
        assert worker_calls == 2
    finally:
        release_worker.set()
        if not task.done():
            await asyncio.wait_for(task, timeout=5.0)
        graph_admin.shutdown_rebuild_executor_sync()


@pytest.mark.asyncio
async def test_capacity_pressure_fails_closed_without_evicting_live_shielded_worker_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When all slots hold live reservations, new distinct keys fail closed (HTTP 503) without eviction."""
    clock = _MutableClock(datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC))
    store = IdempotencyStore(ttl_seconds=60.0, max_entries=1, clock=clock)
    monkeypatch.setattr(graph_admin, "rebuild_idempotency_store", store)

    worker_started = threading.Event()
    release_worker = threading.Event()
    worker_calls = 0

    def _paused_rebuild_sync(_settings, *, user_ref: str, execution_id: str) -> GraphRebuildResponse:
        nonlocal worker_calls
        worker_calls += 1
        call_num = worker_calls
        if call_num == 1:
            worker_started.set()
            assert release_worker.wait(timeout=5.0)
        return GraphRebuildResponse(
            source="real_data",
            asset_count=100 + call_num,
            relationship_count=200 + call_num,
            regulatory_event_count=call_num,
        )

    monkeypatch.setattr(graph_admin, "_perform_rebuild_and_persist_sync", _paused_rebuild_sync)

    user = User(username="operator", disabled=False)
    tenant = TenantContext(tenant_id="tenant-cap", actor_id="operator", isolation_enforced=True)

    task = asyncio.create_task(
        graph_admin.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key="live-cap-key-1",
        )
    )
    try:
        assert await asyncio.to_thread(worker_started.wait, 5.0)

        # Distinct key under max_entries=1 saturation must fail closed with 503 Service Unavailable.
        with pytest.raises(HTTPException) as saturated_exc:
            await graph_admin.rebuild_graph(
                current_user=user,
                tenant_ctx=tenant,
                idempotency_key="distinct-cap-key-2",
            )
        assert saturated_exc.value.status_code == 503

        # Live reservation must still be intact (same key still receives 409 Conflict).
        with pytest.raises(HTTPException) as conflict_exc:
            await graph_admin.rebuild_graph(
                current_user=user,
                tenant_ctx=tenant,
                idempotency_key="live-cap-key-1",
            )
        assert conflict_exc.value.status_code == 409
        assert "already in progress" in str(conflict_exc.value.detail)
        assert worker_calls == 1

        # Release the shielded worker and verify replay succeeds before eviction.
        release_worker.set()
        first_response = await asyncio.wait_for(task, timeout=5.0)
        assert first_response.asset_count == 101

        replayed = await graph_admin.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key="live-cap-key-1",
        )
        assert replayed == first_response
        assert worker_calls == 1

        # Now that live-cap-key-1 is completed, a new distinct key can evict it and proceed.
        second_response = await graph_admin.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key="distinct-cap-key-2",
        )
        assert second_response.asset_count == 102
        assert worker_calls == 2
    finally:
        release_worker.set()
        if not task.done():
            await asyncio.wait_for(task, timeout=5.0)
        graph_admin.shutdown_rebuild_executor_sync()


def test_capacity_pressure_evicts_oldest_completed_before_failing_closed() -> None:
    """Capacity eviction removes oldest completed entries first and never evicts live reservations."""
    clock = _MutableClock(datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC))
    store = IdempotencyStore(ttl_seconds=60.0, max_entries=2, clock=clock)
    fp = fingerprint_request("/api/graph/rebuild", "False")

    res_completed = store.begin_reservation(scope="rebuild", actor="a", key="completed-1", fingerprint=fp)
    assert store.complete(
        scope="rebuild",
        actor="a",
        key="completed-1",
        fingerprint=fp,
        response={"job": 1},
        reservation_id=res_completed.reservation_id,
    )

    res_live_1 = store.begin_reservation(scope="rebuild", actor="a", key="live-1", fingerprint=fp)
    assert not res_live_1.is_replay

    # At max_entries=2 (1 completed + 1 live), a new live reservation evicts completed-1 and keeps live-1.
    res_live_2 = store.begin_reservation(scope="rebuild", actor="a", key="live-2", fingerprint=fp)
    assert not res_live_2.is_replay

    # Now both slots are occupied by live reservations -> new distinct key must fail closed.
    with pytest.raises(IdempotencyStoreSaturatedError):
        store.begin_reservation(scope="rebuild", actor="a", key="live-3", fingerprint=fp)

    # Both live reservations remain protected against concurrent reuse.
    with pytest.raises(IdempotencyConflictError, match="already in progress"):
        store.begin_reservation(scope="rebuild", actor="a", key="live-1", fingerprint=fp)
    with pytest.raises(IdempotencyConflictError, match="already in progress"):
        store.begin_reservation(scope="rebuild", actor="a", key="live-2", fingerprint=fp)


def test_stale_complete_and_abort_cannot_mutate_newer_reservation_for_same_key() -> None:
    """Stale reservation_id tokens must not mutate or delete a newer reservation or completed result."""
    clock = _MutableClock(datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC))
    store = IdempotencyStore(ttl_seconds=60.0, max_entries=4, clock=clock)
    fp = fingerprint_request("/api/graph/rebuild", "False")

    first = store.begin_reservation(scope="rebuild", actor="admin", key="shared-key", fingerprint=fp)
    assert not first.is_replay
    assert first.reservation_id is not None

    # Release first reservation so a newer reservation can legitimately claim the same key.
    assert store.abort(scope="rebuild", actor="admin", key="shared-key", reservation_id=first.reservation_id) is True

    second = store.begin_reservation(scope="rebuild", actor="admin", key="shared-key", fingerprint=fp)
    assert not second.is_replay
    assert second.reservation_id is not None
    assert second.reservation_id != first.reservation_id

    # Stale abort using the first reservation token must NOT delete the second live reservation.
    assert store.abort(scope="rebuild", actor="admin", key="shared-key", reservation_id=first.reservation_id) is False
    with pytest.raises(IdempotencyConflictError, match="already in progress"):
        store.begin_reservation(scope="rebuild", actor="admin", key="shared-key", fingerprint=fp)

    # Stale complete using the first reservation token must NOT overwrite or complete the second reservation.
    assert (
        store.complete(
            scope="rebuild",
            actor="admin",
            key="shared-key",
            fingerprint=fp,
            response={"job_id": "stale-1"},
            reservation_id=first.reservation_id,
        )
        is False
    )
    with pytest.raises(IdempotencyConflictError, match="already in progress"):
        store.begin_reservation(scope="rebuild", actor="admin", key="shared-key", fingerprint=fp)

    # Active reservation completes cleanly with its own token.
    assert (
        store.complete(
            scope="rebuild",
            actor="admin",
            key="shared-key",
            fingerprint=fp,
            response={"job_id": "fresh-2"},
            reservation_id=second.reservation_id,
        )
        is True
    )

    # Subsequent stale/duplicate complete or abort calls cannot mutate the completed response.
    assert (
        store.complete(
            scope="rebuild",
            actor="admin",
            key="shared-key",
            fingerprint=fp,
            response={"job_id": "overwrite-attempt"},
            reservation_id=first.reservation_id,
        )
        is False
    )
    assert (
        store.complete(
            scope="rebuild",
            actor="admin",
            key="shared-key",
            fingerprint=fp,
            response={"job_id": "duplicate-complete"},
            reservation_id=second.reservation_id,
        )
        is False
    )
    assert store.abort(scope="rebuild", actor="admin", key="shared-key", reservation_id=first.reservation_id) is False
    assert store.abort(scope="rebuild", actor="admin", key="shared-key", reservation_id=second.reservation_id) is False

    replay = store.begin_reservation(scope="rebuild", actor="admin", key="shared-key", fingerprint=fp)
    assert replay.is_replay is True
    assert replay.response == {"job_id": "fresh-2"}
