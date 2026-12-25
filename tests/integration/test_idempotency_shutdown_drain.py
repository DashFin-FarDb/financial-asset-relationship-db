"""Integration tests for idempotency retention (NEW-010) and shutdown/drain seam (NEW-005)."""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from api.api_models import GraphRebuildResponse
from api.graph_lifecycle import begin_shutdown, reset_graph
from api.idempotency import (
    IdempotencyConflictError,
    IdempotencyStore,
    IdempotencyStoreSaturatedError,
    fingerprint_request,
)
from api.models import User
from api.routers import graph_admin
from api.shared_state import InMemorySharedKeyValueBackend
from api.tenant_context import TenantContext

UTC = timezone.utc

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_inflight_idempotent_rebuild_drains_on_shutdown_and_replays_across_replica(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Graceful shutdown drains the in-flight rebuild worker so completed response replays across replicas."""
    backend = InMemorySharedKeyValueBackend()
    store_a = IdempotencyStore(ttl_seconds=60.0, max_entries=4, shared_backend=backend, namespace="drain-ok")
    store_b = IdempotencyStore(ttl_seconds=60.0, max_entries=4, shared_backend=backend, namespace="drain-ok")
    monkeypatch.setattr(graph_admin, "rebuild_idempotency_store", store_a)

    worker_started = threading.Event()
    allow_finish = threading.Event()
    calls = 0

    def _slow_rebuild(_settings: object, *, user_ref: str, execution_id: str) -> GraphRebuildResponse:
        nonlocal calls
        calls += 1
        worker_started.set()
        assert allow_finish.wait(timeout=5.0)
        return GraphRebuildResponse(
            status="persisted",
            source="cache",
            asset_count=42,
            relationship_count=84,
            regulatory_event_count=5,
        )

    monkeypatch.setattr(graph_admin, "_perform_rebuild_and_persist_sync", _slow_rebuild)
    user = User(username="op-drain", disabled=False)
    tenant = TenantContext(tenant_id="tenant-drain", actor_id="op-drain", isolation_enforced=True)

    rebuild_task = asyncio.create_task(
        graph_admin.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key="drain-key-complete-1",
        )
    )
    try:
        assert await asyncio.to_thread(worker_started.wait, 5.0)

        # Initiate graceful shutdown drain while worker is in-flight.
        shutdown_done = threading.Event()

        def _drain() -> None:
            begin_shutdown()
            graph_admin.shutdown_rebuild_executor_sync()
            shutdown_done.set()

        drain_thread = threading.Thread(target=_drain, daemon=True)
        drain_thread.start()

        # Drain must wait for the active worker rather than abandoning idempotency finalization.
        await asyncio.sleep(0.1)
        assert not shutdown_done.is_set()

        allow_finish.set()
        first_resp = await asyncio.wait_for(rebuild_task, timeout=5.0)
        assert first_resp.asset_count == 42
        assert await asyncio.to_thread(shutdown_done.wait, 5.0)

        # After shutdown drain completes, a second replica sharing the backend replays without re-executing.
        fp = fingerprint_request(
            graph_admin._REBUILD_PATH,
            str(graph_admin.get_graph_lifecycle_settings().use_real_data_fetcher),
        )
        replay = store_b.begin_reservation(
            scope=graph_admin._REBUILD_PATH,
            actor="tenant-drain:op-drain",
            key="drain-key-complete-1",
            fingerprint=fp,
            response_model=GraphRebuildResponse,
        )
        assert replay.is_replay is True
        assert isinstance(replay.response, GraphRebuildResponse)
        assert replay.response.asset_count == 42
        assert replay.response.relationship_count == 84
        assert calls == 1
    finally:
        allow_finish.set()
        if not rebuild_task.done():
            await asyncio.wait_for(rebuild_task, timeout=5.0)
        graph_admin.shutdown_rebuild_executor_sync()
        reset_graph()


@pytest.mark.asyncio
async def test_inflight_idempotent_rebuild_cancelled_during_shutdown_aborts_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-commit RebuildCancelledError during shutdown drain aborts the reservation so retry can run."""
    backend = InMemorySharedKeyValueBackend()
    store = IdempotencyStore(ttl_seconds=60.0, max_entries=4, shared_backend=backend, namespace="drain-cancel")
    monkeypatch.setattr(graph_admin, "rebuild_idempotency_store", store)

    worker_started = threading.Event()
    allow_cancel = threading.Event()

    def _cancelling_rebuild(_settings: object, *, user_ref: str, execution_id: str) -> GraphRebuildResponse:
        worker_started.set()
        assert allow_cancel.wait(timeout=5.0)
        raise graph_admin.RebuildCancelledError("shutdown requested cancellation")

    monkeypatch.setattr(graph_admin, "_perform_rebuild_and_persist_sync", _cancelling_rebuild)
    user = User(username="op-cancel", disabled=False)
    tenant = TenantContext(tenant_id="tenant-cancel", actor_id="op-cancel", isolation_enforced=True)

    rebuild_task = asyncio.create_task(
        graph_admin.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key="drain-key-cancel-1",
        )
    )
    try:
        assert await asyncio.to_thread(worker_started.wait, 5.0)
        begin_shutdown()
        drain_future = asyncio.to_thread(graph_admin.shutdown_rebuild_executor_sync)
        allow_cancel.set()

        with pytest.raises(HTTPException) as exc_info:
            await asyncio.wait_for(rebuild_task, timeout=5.0)
        assert exc_info.value.status_code == 409
        await asyncio.wait_for(drain_future, timeout=5.0)

        # Reservation was cleanly aborted by the worker before executor drain completed.
        fp = fingerprint_request(
            graph_admin._REBUILD_PATH,
            str(graph_admin.get_graph_lifecycle_settings().use_real_data_fetcher),
        )
        fresh = store.begin_reservation(
            scope=graph_admin._REBUILD_PATH,
            actor="tenant-cancel:op-cancel",
            key="drain-key-cancel-1",
            fingerprint=fp,
        )
        assert fresh.is_replay is False
    finally:
        allow_cancel.set()
        graph_admin.shutdown_rebuild_executor_sync()
        reset_graph()


@pytest.mark.asyncio
async def test_inflight_idempotent_rebuild_lock_loss_during_shutdown_preserves_ambiguous_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambiguous lock loss during shutdown drain never auto-aborts the reservation (prevents duplicate commit)."""
    backend = InMemorySharedKeyValueBackend()
    store = IdempotencyStore(ttl_seconds=60.0, max_entries=4, shared_backend=backend, namespace="drain-lockloss")
    monkeypatch.setattr(graph_admin, "rebuild_idempotency_store", store)

    worker_started = threading.Event()
    allow_fail = threading.Event()

    def _lock_lost_rebuild(_settings: object, *, user_ref: str, execution_id: str) -> GraphRebuildResponse:
        worker_started.set()
        assert allow_fail.wait(timeout=5.0)
        raise graph_admin._DistributedLockLostError("lock lost during drain")

    monkeypatch.setattr(graph_admin, "_perform_rebuild_and_persist_sync", _lock_lost_rebuild)
    user = User(username="op-lock", disabled=False)
    tenant = TenantContext(tenant_id="tenant-lock", actor_id="op-lock", isolation_enforced=True)

    rebuild_task = asyncio.create_task(
        graph_admin.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key="drain-key-lockloss-1",
        )
    )
    try:
        assert await asyncio.to_thread(worker_started.wait, 5.0)
        begin_shutdown()
        drain_future = asyncio.to_thread(graph_admin.shutdown_rebuild_executor_sync)
        allow_fail.set()

        with pytest.raises(HTTPException) as exc_info:
            await asyncio.wait_for(rebuild_task, timeout=5.0)
        assert exc_info.value.status_code == 503
        await asyncio.wait_for(drain_future, timeout=5.0)

        # Ambiguous reservation remains in-progress so blind retries fail closed with conflict.
        fp = fingerprint_request(
            graph_admin._REBUILD_PATH,
            str(graph_admin.get_graph_lifecycle_settings().use_real_data_fetcher),
        )
        with pytest.raises(IdempotencyConflictError, match="already in progress"):
            store.begin_reservation(
                scope=graph_admin._REBUILD_PATH,
                actor="tenant-lock:op-lock",
                key="drain-key-lockloss-1",
                fingerprint=fp,
            )
    finally:
        allow_fail.set()
        graph_admin.shutdown_rebuild_executor_sync()
        reset_graph()


def test_shared_and_local_unexpired_completed_saturation_fails_closed_until_ttl_expiry() -> None:
    """Both local and shared IdempotencyStore enforce identical fail-closed retention for unexpired completed entries."""
    now_mono = [500.0]
    now_wall = [datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC)]
    backend = InMemorySharedKeyValueBackend(monotonic_clock=lambda: now_mono[0])

    stores = [
        IdempotencyStore(ttl_seconds=30.0, max_entries=1, clock=lambda: now_wall[0]),
        IdempotencyStore(
            ttl_seconds=30.0,
            max_entries=1,
            shared_backend=backend,
            namespace="parity",
            clock=lambda: now_wall[0],
        ),
    ]
    fp = fingerprint_request("/api/graph/rebuild", "False")

    for store in stores:
        r1 = store.begin_reservation(scope="s", actor="a", key="k1", fingerprint=fp)
        assert r1.reservation_id is not None
        assert store.complete(
            scope="s",
            actor="a",
            key="k1",
            fingerprint=fp,
            response={"v": 1},
            reservation_id=r1.reservation_id,
        )

        # Unexpired completed entry occupies the single slot -> distinct key MUST fail closed.
        with pytest.raises(IdempotencyStoreSaturatedError):
            store.begin_reservation(scope="s", actor="a", key="k2", fingerprint=fp)

        # k1 was NOT evicted and still replays cleanly.
        replay = store.begin_reservation(scope="s", actor="a", key="k1", fingerprint=fp)
        assert replay.is_replay is True and replay.response == {"v": 1}

    # Advance past 30s TTL -> both local and shared prune expired completed entry and admit k2.
    now_mono[0] += 35.0
    now_wall[0] += timedelta(seconds=35)
    for store in stores:
        r2 = store.begin_reservation(scope="s", actor="a", key="k2", fingerprint=fp)
        assert r2.is_replay is False
