"""Deterministic tests for Objective 7 in-flight idempotency reservation hardening."""

from __future__ import annotations

import asyncio
import threading
import time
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

        # While live-cap-key-1 is completed and UNEXPIRED, a new distinct key MUST fail closed (503)
        # without prematurely evicting the unexpired completed replay entry (NEW-010 contract).
        with pytest.raises(HTTPException) as completed_sat_exc:
            await graph_admin.rebuild_graph(
                current_user=user,
                tenant_ctx=tenant,
                idempotency_key="distinct-cap-key-2",
            )
        assert completed_sat_exc.value.status_code == 503
        assert worker_calls == 1

        # live-cap-key-1 was NOT evicted and still replays cleanly within TTL.
        replayed_again = await graph_admin.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key="live-cap-key-1",
        )
        assert replayed_again == first_response
        assert worker_calls == 1

        # Once live-cap-key-1 expires past TTL, it is pruned and distinct-cap-key-2 proceeds.
        clock.advance(seconds=61.0)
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


def test_capacity_pressure_preserves_unexpired_completed_and_prunes_only_after_ttl() -> None:
    """Capacity pressure fails closed without evicting unexpired completed or live entries; TTL expiry frees slots."""
    clock = _MutableClock(datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC))
    store = IdempotencyStore(ttl_seconds=60.0, max_entries=3, clock=clock)
    fp = fingerprint_request("/api/graph/rebuild", "False")

    res_completed_1 = store.begin_reservation(scope="rebuild", actor="a", key="completed-1", fingerprint=fp)
    assert res_completed_1.reservation_id is not None
    assert store.complete(
        scope="rebuild",
        actor="a",
        key="completed-1",
        fingerprint=fp,
        response={"job": 1},
        reservation_id=res_completed_1.reservation_id,
    )

    clock.advance(seconds=10.0)
    res_completed_2 = store.begin_reservation(scope="rebuild", actor="a", key="completed-2", fingerprint=fp)
    assert res_completed_2.reservation_id is not None
    assert store.complete(
        scope="rebuild",
        actor="a",
        key="completed-2",
        fingerprint=fp,
        response={"job": 2},
        reservation_id=res_completed_2.reservation_id,
    )

    res_live_1 = store.begin_reservation(scope="rebuild", actor="a", key="live-1", fingerprint=fp)
    assert not res_live_1.is_replay

    # At max_entries=3 (2 unexpired completed + 1 live), adding live-2 MUST fail closed without eviction.
    with pytest.raises(IdempotencyStoreSaturatedError):
        store.begin_reservation(scope="rebuild", actor="a", key="live-2", fingerprint=fp)

    # Both unexpired completed entries still replay cleanly.
    replay_1 = store.begin_reservation(scope="rebuild", actor="a", key="completed-1", fingerprint=fp)
    assert replay_1.is_replay is True and replay_1.response == {"job": 1}
    replay_2 = store.begin_reservation(scope="rebuild", actor="a", key="completed-2", fingerprint=fp)
    assert replay_2.is_replay is True and replay_2.response == {"job": 2}

    # Advance past completed-1's TTL (t=61s > 60s), while completed-2 (expires t=70s) and live-1 remain valid.
    clock.advance(seconds=51.0)
    res_live_2 = store.begin_reservation(scope="rebuild", actor="a", key="live-2", fingerprint=fp)
    assert not res_live_2.is_replay

    # completed-2 is still unexpired and replays cleanly; live-1 and live-2 are still protected.
    replay_2_still = store.begin_reservation(scope="rebuild", actor="a", key="completed-2", fingerprint=fp)
    assert replay_2_still.is_replay is True and replay_2_still.response == {"job": 2}

    # Store is full again (completed-2 + live-1 + live-2) -> live-3 must fail closed.
    with pytest.raises(IdempotencyStoreSaturatedError):
        store.begin_reservation(scope="rebuild", actor="a", key="live-3", fingerprint=fp)

    # Advance past completed-2's TTL (t=71s > 70s) -> completed-2 is pruned, freeing 1 slot, while live-1/live-2 stay.
    clock.advance(seconds=10.0)
    res_live_3 = store.begin_reservation(scope="rebuild", actor="a", key="live-3", fingerprint=fp)
    assert not res_live_3.is_replay

    # All 3 live reservations remain protected against concurrent reuse even past TTL.
    for live_key in ("live-1", "live-2", "live-3"):
        with pytest.raises(IdempotencyConflictError, match="already in progress"):
            store.begin_reservation(scope="rebuild", actor="a", key=live_key, fingerprint=fp)

    # Byte capacity enforcement in local mode also fails closed without evicting unexpired completed entries.
    byte_store = IdempotencyStore(ttl_seconds=60.0, max_entries=10, max_bytes=260, clock=clock)
    rb1 = byte_store.begin_reservation(scope="rebuild", actor="a", key="b1", fingerprint=fp)
    assert rb1.reservation_id is not None
    assert byte_store.complete(
        scope="rebuild",
        actor="a",
        key="b1",
        fingerprint=fp,
        response={"ok": True},
        reservation_id=rb1.reservation_id,
    )
    with pytest.raises(IdempotencyStoreSaturatedError):
        byte_store.begin_reservation(scope="rebuild", actor="a", key="b2", fingerprint=fp)
    assert byte_store.begin_reservation(scope="rebuild", actor="a", key="b1", fingerprint=fp).is_replay is True


def test_stale_complete_and_abort_cannot_mutate_newer_reservation_for_same_key() -> None:
    """Stale, empty, or mismatched-fingerprint tokens must not mutate a live or completed entry."""
    clock = _MutableClock(datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC))
    store = IdempotencyStore(ttl_seconds=60.0, max_entries=4, clock=clock)
    fp = fingerprint_request("/api/graph/rebuild", "False")
    wrong_fp = fingerprint_request("/api/graph/rebuild", "True")

    first = store.begin_reservation(scope="rebuild", actor="admin", key="shared-key", fingerprint=fp)
    assert not first.is_replay
    assert first.reservation_id is not None

    # Empty reservation_id or mismatched fingerprint is rejected without mutation.
    assert (
        store.complete(
            scope="rebuild",
            actor="admin",
            key="shared-key",
            fingerprint=fp,
            response={"job_id": "empty-token"},
            reservation_id="",
        )
        is False
    )
    assert (
        store.complete(
            scope="rebuild",
            actor="admin",
            key="shared-key",
            fingerprint=wrong_fp,
            response={"job_id": "wrong-fp"},
            reservation_id=first.reservation_id,
        )
        is False
    )
    assert store.abort(scope="rebuild", actor="admin", key="shared-key", reservation_id="") is False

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

    # Active reservation completes cleanly with its own token and matching fingerprint.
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


@pytest.mark.asyncio
async def test_rebuild_pre_dispatch_exception_releases_reservation(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unexpected exception between reservation and worker launch releases only that reservation."""
    store = IdempotencyStore(ttl_seconds=60.0, max_entries=2)
    monkeypatch.setattr(graph_admin, "rebuild_idempotency_store", store)
    monkeypatch.setattr(
        graph_admin,
        "_log_rebuild_requested",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("audit_log_boom")),
    )

    user = User(username="admin", disabled=False)
    tenant = TenantContext(tenant_id="tenant-a", actor_id="admin", isolation_enforced=True)
    with pytest.raises(RuntimeError, match="audit_log_boom"):
        await graph_admin.rebuild_graph(current_user=user, tenant_ctx=tenant, idempotency_key="pre-dispatch-key")

    # Reservation was released so a fresh call with the same key does not conflict.
    fresh = store.begin_reservation(
        scope=graph_admin._REBUILD_PATH,
        actor="tenant-a:admin",
        key="pre-dispatch-key",
        fingerprint=fingerprint_request(
            graph_admin._REBUILD_PATH,
            str(graph_admin.get_graph_lifecycle_settings().use_real_data_fetcher),
        ),
    )
    assert fresh.is_replay is False


@pytest.mark.asyncio
async def test_batch_ingestion_saturation_pre_dispatch_and_inflight_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batch ingestion returns 503 with private headers on saturation, aborts pre-dispatch, and shields in-flight."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    from fastapi import Response

    from api.ingestion_models import IngestionBatchResponse
    from api.routers import ingestion as ingestion_router
    from src.data.resource_authority import ResourceAuthorityScope

    store = IdempotencyStore(ttl_seconds=60.0, max_entries=1)
    monkeypatch.setattr(ingestion_router, "ingestion_idempotency_store", store)
    monkeypatch.setattr(ingestion_router, "enforce_assertion_proposer_rbac", lambda *_a, **_kw: None)

    scope = ResourceAuthorityScope(
        resource_class="tenant_private",
        tenant_id="tenant-a",
        principal_id="proposer_a",
        classification_source="test",
    )
    monkeypatch.setattr(ingestion_router, "resolve_tenant_private_authority", lambda *_a, **_kw: scope)

    class _FakeRequest:
        def __init__(self, body: bytes) -> None:
            self._body = body
            self.headers = SimpleNamespace(getlist=lambda _k: [], get=lambda _k, default=None: default)

        async def stream(self):
            yield self._body

    principal = SimpleNamespace(user=User(username="proposer_a", disabled=False))

    # 1. Pre-dispatch failure releases reservation cleanly.
    orig_build_ctx = ingestion_router.build_proposer_authority_context
    monkeypatch.setattr(
        ingestion_router,
        "build_proposer_authority_context",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("pre_dispatch_boom")),
    )
    with pytest.raises(RuntimeError, match="pre_dispatch_boom"):
        await ingestion_router.ingest_json_batch(
            request=_FakeRequest(b"[]"),  # type: ignore[arg-type]
            response=Response(),
            principal=principal,  # type: ignore[arg-type]
            idempotency_key="batch-pre-dispatch",
        )
    monkeypatch.setattr(ingestion_router, "build_proposer_authority_context", orig_build_ctx)

    # 2. In-flight worker stays sole owner on HTTP cancellation; saturation returns 503 with private headers.
    worker_started = threading.Event()
    allow_finish = threading.Event()
    run_count = 0

    @contextmanager
    def _fake_session():
        yield object()

    class _FakePipeline:
        def ingest_raw_json_batch(self, *_a, **_kw):
            nonlocal run_count
            run_count += 1
            worker_started.set()
            assert allow_finish.wait(timeout=5.0)
            return SimpleNamespace(
                source_id="rest_batch",
                transport="rest_batch",
                total_count=0,
                proposed_count=0,
                idempotent_reuse_count=0,
                dry_run_valid_count=0,
                quarantined_count=0,
                items=(),
            )

    monkeypatch.setattr(ingestion_router, "_assertion_repository_session", _fake_session)
    monkeypatch.setattr(ingestion_router, "build_runtime_pipeline", lambda *_a, **_kw: _FakePipeline())

    in_flight_task = asyncio.create_task(
        ingestion_router.ingest_json_batch(
            request=_FakeRequest(b"[]"),  # type: ignore[arg-type]
            response=Response(),
            principal=principal,  # type: ignore[arg-type]
            idempotency_key="batch-live-1",
        )
    )
    assert await asyncio.to_thread(worker_started.wait, 5.0)

    # Store is now saturated (max_entries=1 occupied by live worker) -> distinct key must get 503 + private headers.
    with pytest.raises(HTTPException) as sat_exc:
        await ingestion_router.ingest_json_batch(
            request=_FakeRequest(b"[]"),  # type: ignore[arg-type]
            response=Response(),
            principal=principal,  # type: ignore[arg-type]
            idempotency_key="batch-saturated-2",
        )
    assert sat_exc.value.status_code == 503
    assert sat_exc.value.headers is not None
    assert sat_exc.value.headers.get("Cache-Control") == "no-store"

    # Cancel HTTP coroutine while worker is still running -> worker retains ownership (same key still 409).
    in_flight_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await in_flight_task

    with pytest.raises(HTTPException) as conflict_exc:
        await ingestion_router.ingest_json_batch(
            request=_FakeRequest(b"[]"),  # type: ignore[arg-type]
            response=Response(),
            principal=principal,  # type: ignore[arg-type]
            idempotency_key="batch-live-1",
        )
    assert conflict_exc.value.status_code == 409

    # Release worker -> completes reservation once; subsequent retry replays cleanly without re-running pipeline.
    allow_finish.set()
    replayed: IngestionBatchResponse | None = None
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            replayed = await ingestion_router.ingest_json_batch(
                request=_FakeRequest(b"[]"),  # type: ignore[arg-type]
                response=Response(),
                principal=principal,  # type: ignore[arg-type]
                idempotency_key="batch-live-1",
            )
            break
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            await asyncio.sleep(0.02)

    assert replayed is not None
    assert replayed.source_id == "rest_batch"
    assert run_count == 1
