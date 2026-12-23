"""Unit and integration tests for Audit Objective 5 (PR 5/14): rebuild cancellation hardening."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from api.auth import User
from api.graph_lifecycle import GraphRuntimeLifecycleState, get_runtime_lifecycle_state, reset_graph, set_graph
from api.graph_lifecycle_providers import GraphLifecycleSettings
from api.routers import graph_admin
from api.tenant_context import TenantContext
from src.data.database import create_engine_from_url, init_db
from src.data.db_models import RebuildJobStatus
from src.data.relationship_assertion_db_models import RelationshipProjectionPublicationORM
from src.data.repository import AssetGraphRepository, session_scope
from src.data.sample_data import create_sample_database
from src.logic.reconciliation_engine import RebuildCancelledError

pytestmark = pytest.mark.unit


def _make_session_factory(tmp_path: Path, name: str = "cancel_hardening.db") -> tuple[str, sessionmaker[Session]]:
    """Create and initialize a durable SQLite database and session factory."""
    db_path = tmp_path / name
    url = f"sqlite:///{db_path}"
    engine = create_engine_from_url(url)
    init_db(engine)
    return url, sessionmaker(bind=engine, expire_on_commit=False)


def _dummy_settings(db_url: str) -> GraphLifecycleSettings:
    """Build minimal GraphLifecycleSettings pointing at a test SQLite DB."""
    return GraphLifecycleSettings(
        use_real_data_fetcher=False,
        graph_cache_path=None,
        real_data_cache_path=None,
        asset_graph_database_url=db_url,
        coordination_database_url=None,
        rebuild_lock_ttl_seconds=60,
        database_url=db_url,
    )


async def _wait_for_thread_event(event: threading.Event, *, timeout: float = 5.0) -> None:
    """Wait for a threading.Event with a bounded monotonic deadline."""
    loop = asyncio.get_running_loop()
    deadline = time.monotonic() + timeout
    remaining = max(0.01, deadline - time.monotonic())
    signaled = await asyncio.wait_for(loop.run_in_executor(None, event.wait, remaining), timeout=remaining + 1.0)
    assert signaled, f"Timed out after {timeout}s waiting for worker synchronization event"


def test_publication_race_with_cancel_requested_finalizes_cancelled_and_maps_409(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CANCEL_REQUESTED transition racing with publication must finalize CANCELLED and raise RebuildCancelledError."""
    db_url, session_factory = _make_session_factory(tmp_path, "race_pub.db")
    execution_id = "exec-race-pub-1"

    with session_scope(session_factory) as session:
        repo = AssetGraphRepository(session)
        job_id = repo.create_rebuild_job(requested_by="admin")
        repo.mark_rebuild_job_running(job_id, execution_id=execution_id)

    sample_graph = create_sample_database()

    def build_then_cancel(*_args, **_kwargs):
        """Simulate POST /cancel transitioning RUNNING -> CANCEL_REQUESTED between heartbeats."""
        with session_scope(session_factory) as cancel_session:
            AssetGraphRepository(cancel_session).mark_rebuild_job_cancel_requested(
                job_id,
                expected_execution_id=execution_id,
            )
        return sample_graph, "cache"

    monkeypatch.setattr(graph_admin, "build_rebuild_graph", build_then_cancel)

    lock_lost = threading.Event()
    cancel_event = threading.Event()

    with pytest.raises(RebuildCancelledError) as exc_info:
        graph_admin._run_rebuild_pipeline(  # pylint: disable=protected-access
            session_factory=session_factory,
            settings=_dummy_settings(db_url),
            _resolved_url=db_url,
            job_id=job_id,
            execution_id=execution_id,
            job_started_at=time.perf_counter(),
            lock_lost=lock_lost,
            cancel_event=cancel_event,
        )

    assert cancel_event.is_set()
    mapped = graph_admin._map_rebuild_error(exc_info.value)  # pylint: disable=protected-access
    assert mapped.status_code == status.HTTP_409_CONFLICT
    assert mapped.detail == "Rebuild execution was cancelled."

    with session_factory() as verify_session:
        job = AssetGraphRepository(verify_session).get_rebuild_job(job_id)
        assert job is not None
        assert job.status == RebuildJobStatus.CANCELLED
        assert job.completed_at is not None
        publications = list(verify_session.execute(select(RelationshipProjectionPublicationORM)).scalars().all())
        assert publications == []


def test_non_cancel_error_after_cancel_requested_finalizes_cancelled_not_stranded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If an error occurs after DB status is already CANCEL_REQUESTED, finalize CANCELLED instead of stranding."""
    db_url, session_factory = _make_session_factory(tmp_path, "error_after_cancel.db")
    execution_id = "exec-err-cancel-1"

    with session_scope(session_factory) as session:
        repo = AssetGraphRepository(session)
        job_id = repo.create_rebuild_job(requested_by="admin")
        repo.mark_rebuild_job_running(job_id, execution_id=execution_id)

    def cancel_then_fail(*_args, **_kwargs):
        with session_scope(session_factory) as cancel_session:
            AssetGraphRepository(cancel_session).mark_rebuild_job_cancel_requested(
                job_id,
                expected_execution_id=execution_id,
            )
        raise RuntimeError("transient build error after cancel request")

    monkeypatch.setattr(graph_admin, "build_rebuild_graph", cancel_then_fail)

    lock_lost = threading.Event()
    cancel_event = threading.Event()

    with pytest.raises(RebuildCancelledError):
        graph_admin._run_rebuild_pipeline(  # pylint: disable=protected-access
            session_factory=session_factory,
            settings=_dummy_settings(db_url),
            _resolved_url=db_url,
            job_id=job_id,
            execution_id=execution_id,
            job_started_at=time.perf_counter(),
            lock_lost=lock_lost,
            cancel_event=cancel_event,
        )

    assert cancel_event.is_set()
    with session_factory() as verify_session:
        job = AssetGraphRepository(verify_session).get_rebuild_job(job_id)
        assert job is not None
        assert job.status == RebuildJobStatus.CANCELLED


def test_stale_execution_cannot_finalize_another_owners_cancel_requested_job(
    tmp_path: Path,
) -> None:
    """A stale worker with mismatched execution_id must not finalize another owner's CANCEL_REQUESTED job."""
    _db_url, session_factory = _make_session_factory(tmp_path, "stale_owner.db")
    owner_exec = "exec-owner-2"
    stale_exec = "exec-stale-1"

    with session_scope(session_factory) as session:
        repo = AssetGraphRepository(session)
        job_id = repo.create_rebuild_job(requested_by="admin")
        repo.mark_rebuild_job_running(job_id, execution_id=owner_exec)
        repo.mark_rebuild_job_cancel_requested(job_id, expected_execution_id=owner_exec)

    assert not graph_admin._is_job_cancel_requested(  # pylint: disable=protected-access
        session_factory, job_id, stale_exec
    )
    assert graph_admin._is_job_cancel_requested(session_factory, job_id, owner_exec)  # pylint: disable=protected-access

    with pytest.raises(graph_admin.GraphPersistenceSaveError):
        graph_admin._handle_rebuild_failure(  # pylint: disable=protected-access
            session_factory=session_factory,
            job_id=job_id,
            execution_id=stale_exec,
            exc=RuntimeError("stale failure"),
            job_started_at=time.perf_counter(),
            success_persisted=False,
            source=None,
            cancel_event=threading.Event(),
        )

    with session_factory() as verify_session:
        job = AssetGraphRepository(verify_session).get_rebuild_job(job_id)
        assert job is not None
        assert job.status == RebuildJobStatus.CANCEL_REQUESTED
        assert job.execution_id == owner_exec


def test_finalize_cancellation_safe_emits_metrics_only_after_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation metrics must not be emitted when the cancellation commit fails."""
    transition_mock = MagicMock()
    cancelled_mock = MagicMock()
    state_metric_mock = MagicMock()
    monkeypatch.setattr(graph_admin, "record_rebuild_state_transition", transition_mock)
    monkeypatch.setattr(graph_admin, "record_rebuild_cancelled", cancelled_mock)
    monkeypatch.setattr(graph_admin, "update_rebuild_state_metric", state_metric_mock)

    @contextmanager
    def failing_commit_scope(_factory) -> Generator[MagicMock, None, None]:
        yield MagicMock()
        raise RuntimeError("commit failed")

    monkeypatch.setattr(graph_admin, "session_scope", failing_commit_scope)
    with patch.object(graph_admin, "AssetGraphRepository") as mock_repo_cls:
        finalized = graph_admin._finalize_cancellation_safe(  # pylint: disable=protected-access
            MagicMock(), "job-1", "exec-1"
        )
        assert finalized is False
        mock_repo_cls.return_value.mark_rebuild_job_cancelled.assert_called_once_with("job-1", execution_id="exec-1")

    transition_mock.assert_not_called()
    cancelled_mock.assert_not_called()
    state_metric_mock.assert_not_called()

    @contextmanager
    def succeeding_commit_scope(_factory) -> Generator[MagicMock, None, None]:
        yield MagicMock()

    monkeypatch.setattr(graph_admin, "session_scope", succeeding_commit_scope)
    with patch.object(graph_admin, "AssetGraphRepository"):
        finalized = graph_admin._finalize_cancellation_safe(  # pylint: disable=protected-access
            MagicMock(), "job-1", "exec-1"
        )
        assert finalized is True

    transition_mock.assert_called_once_with("cancel_requested", "cancelled")
    cancelled_mock.assert_called_once_with()
    state_metric_mock.assert_called_once_with("cancelled")


def test_on_checkpoint_detects_cancel_requested_immediately(tmp_path: Path) -> None:
    """Checkpoint callback must set cancel_event immediately when DB status is CANCEL_REQUESTED."""
    _db_url, session_factory = _make_session_factory(tmp_path, "checkpoint_cancel.db")
    execution_id = "exec-cp-1"

    with session_scope(session_factory) as session:
        repo = AssetGraphRepository(session)
        job_id = repo.create_rebuild_job(requested_by="admin")
        repo.mark_rebuild_job_running(job_id, execution_id=execution_id)
        repo.mark_rebuild_job_cancel_requested(job_id, expected_execution_id=execution_id)

    lock_lost = threading.Event()
    cancel_event = threading.Event()
    on_checkpoint = graph_admin._create_on_checkpoint_callback(  # pylint: disable=protected-access
        session_factory, job_id, execution_id, lock_lost, cancel_event
    )

    before_failures = graph_admin.REBUILD_CHECKPOINTS_TOTAL.labels(status="failure")._value.get()
    on_checkpoint({"processed_count": 50})
    after_failures = graph_admin.REBUILD_CHECKPOINTS_TOTAL.labels(status="failure")._value.get()

    assert cancel_event.is_set()
    assert after_failures == before_failures


def test_on_checkpoint_ordinary_error_does_not_set_cancel_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ordinary checkpoint write failure on a RUNNING job must increment failure metric without setting cancel_event."""
    _db_url, session_factory = _make_session_factory(tmp_path, "checkpoint_err.db")
    execution_id = "exec-cp-err-1"

    with session_scope(session_factory) as session:
        repo = AssetGraphRepository(session)
        job_id = repo.create_rebuild_job(requested_by="admin")
        repo.mark_rebuild_job_running(job_id, execution_id=execution_id)

    monkeypatch.setattr(
        graph_admin,
        "_update_job_checkpoint_safe",
        MagicMock(side_effect=RuntimeError("transient checkpoint db error")),
    )

    lock_lost = threading.Event()
    cancel_event = threading.Event()
    on_checkpoint = graph_admin._create_on_checkpoint_callback(  # pylint: disable=protected-access
        session_factory, job_id, execution_id, lock_lost, cancel_event
    )

    before_failures = graph_admin.REBUILD_CHECKPOINTS_TOTAL.labels(status="failure")._value.get()
    on_checkpoint({"processed_count": 50})
    after_failures = graph_admin.REBUILD_CHECKPOINTS_TOTAL.labels(status="failure")._value.get()

    assert not cancel_event.is_set()
    assert after_failures == before_failures + 1


async def test_execute_rebuild_propagates_asyncio_cancelled_error_without_corrupting_runtime_state(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cancelling the awaiting request task must propagate CancelledError and keep REBUILDING until worker finishes."""
    loop = asyncio.get_running_loop()
    thread_reached = threading.Event()
    release_thread = threading.Event()
    done_logged = asyncio.Event()

    orig_log_succeeded = graph_admin._log_rebuild_succeeded  # pylint: disable=protected-access

    def track_succeeded(**kwargs):
        orig_log_succeeded(**kwargs)
        loop.call_soon_threadsafe(done_logged.set)

    monkeypatch.setattr(graph_admin, "_log_rebuild_succeeded", track_succeeded)

    def blocking_sync_rebuild(*_args, **_kwargs):
        thread_reached.set()
        release_thread.wait(timeout=5.0)
        return graph_admin.GraphRebuildResponse(
            status="persisted",
            source="cache",
            asset_count=3,
            relationship_count=1,
            regulatory_event_count=0,
        )

    monkeypatch.setattr(graph_admin, "_perform_rebuild_and_persist_sync", blocking_sync_rebuild)

    reset_graph()
    set_graph(create_sample_database())
    graph_admin._REBUILD_RUNTIME.mark_busy()  # pylint: disable=protected-access

    try:
        with caplog.at_level(logging.INFO, logger="api.routers.graph_admin"):
            task = asyncio.create_task(
                graph_admin._execute_rebuild_with_error_handling(  # pylint: disable=protected-access
                    loop,
                    graph_admin.get_graph_lifecycle_settings(),
                    user_ref="admin",
                    started_at=time.perf_counter(),
                    tracking_state={"audit_logged": False},
                )
            )
            await _wait_for_thread_event(thread_reached)
            task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await task

            # Shielded worker is still executing: runtime must stay REBUILDING so concurrent rebuilds are blocked.
            assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.REBUILDING
            assert graph_admin._REBUILD_RUNTIME.is_busy()  # pylint: disable=protected-access

            failed_records = [r for r in caplog.records if getattr(r, "event", None) == "graph_rebuild_failed"]
            assert failed_records == []

            # Let the shielded worker complete and confirm on_done transitions runtime to READY.
            release_thread.set()
            await asyncio.wait_for(done_logged.wait(), timeout=3.0)
            assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.READY
            assert not graph_admin._REBUILD_RUNTIME.is_busy()  # pylint: disable=protected-access
    finally:
        release_thread.set()
        graph_admin.shutdown_rebuild_executor_sync()
        reset_graph()


async def test_rebuild_graph_preserves_idempotency_ownership_on_task_cancel_and_replays_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling the HTTP task while the shielded worker runs must retain idempotency ownership and replay result."""
    loop = asyncio.get_running_loop()
    thread_reached = threading.Event()
    release_thread = threading.Event()
    done_logged = asyncio.Event()
    worker_calls = 0

    orig_log_succeeded = graph_admin._log_rebuild_succeeded  # pylint: disable=protected-access

    def track_succeeded(**kwargs):
        orig_log_succeeded(**kwargs)
        loop.call_soon_threadsafe(done_logged.set)

    monkeypatch.setattr(graph_admin, "_log_rebuild_succeeded", track_succeeded)

    expected_response = graph_admin.GraphRebuildResponse(
        status="persisted",
        source="cache",
        asset_count=2,
        relationship_count=1,
        regulatory_event_count=0,
    )

    def blocking_sync_rebuild(*_args, **_kwargs):
        nonlocal worker_calls
        worker_calls += 1
        thread_reached.set()
        release_thread.wait(timeout=5.0)
        return expected_response

    monkeypatch.setattr(graph_admin, "_perform_rebuild_and_persist_sync", blocking_sync_rebuild)
    graph_admin.rebuild_idempotency_store.clear()
    reset_graph()

    user = User(username="admin", disabled=False)
    tenant = TenantContext(tenant_id="tenant-a", actor_id="admin", isolation_enforced=True)
    idem_key = "cancel-hardening-idem-key-1"

    try:
        # Request 1 starts the rebuild and enters the shielded worker.
        task = asyncio.create_task(
            graph_admin.rebuild_graph(
                current_user=user,
                tenant_ctx=tenant,
                idempotency_key=idem_key,
            )
        )
        await _wait_for_thread_event(thread_reached)
        assert worker_calls == 1

        # Cancel Request 1's HTTP task while the shielded worker is still running.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Shielded worker is still active -> runtime remains busy and idempotency key remains in progress.
        assert graph_admin._REBUILD_RUNTIME.is_busy()  # pylint: disable=protected-access

        # Request 2 with the same Idempotency-Key while worker is still running gets 409 and does NOT start a rebuild.
        with pytest.raises(HTTPException) as conflict_exc:
            await graph_admin.rebuild_graph(
                current_user=user,
                tenant_ctx=tenant,
                idempotency_key=idem_key,
            )
        assert conflict_exc.value.status_code == status.HTTP_409_CONFLICT
        assert "already in progress" in str(conflict_exc.value.detail)
        assert worker_calls == 1

        # Allow the shielded worker to finish.
        release_thread.set()
        await asyncio.wait_for(done_logged.wait(), timeout=3.0)
        assert not graph_admin._REBUILD_RUNTIME.is_busy()  # pylint: disable=protected-access

        # Request 3 with the same Idempotency-Key after worker finishes receives Request 1's eventual result.
        replayed = await graph_admin.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key=idem_key,
        )
        assert replayed == expected_response
        assert worker_calls == 1
    finally:
        release_thread.set()
        graph_admin.rebuild_idempotency_store.clear()
        graph_admin.shutdown_rebuild_executor_sync()
        reset_graph()


async def test_rebuild_graph_aborts_idempotency_key_when_shielded_worker_fails_after_task_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the shielded worker fails/cancels after HTTP task cancellation, the key is aborted so retries can proceed."""
    loop = asyncio.get_running_loop()
    thread_reached = threading.Event()
    release_thread = threading.Event()
    failed_logged = asyncio.Event()
    worker_calls = 0

    orig_log_failed = graph_admin._log_rebuild_failed  # pylint: disable=protected-access

    def track_failed(**kwargs):
        orig_log_failed(**kwargs)
        loop.call_soon_threadsafe(failed_logged.set)

    monkeypatch.setattr(graph_admin, "_log_rebuild_failed", track_failed)

    retry_response = graph_admin.GraphRebuildResponse(
        status="persisted",
        source="cache",
        asset_count=5,
        relationship_count=4,
        regulatory_event_count=1,
    )

    def fail_then_succeed(*_args, **_kwargs):
        nonlocal worker_calls
        worker_calls += 1
        if worker_calls == 1:
            thread_reached.set()
            release_thread.wait(timeout=5.0)
            raise RebuildCancelledError("worker cancelled after HTTP client disconnected")
        return retry_response

    monkeypatch.setattr(graph_admin, "_perform_rebuild_and_persist_sync", fail_then_succeed)
    graph_admin.rebuild_idempotency_store.clear()
    reset_graph()

    user = User(username="admin", disabled=False)
    tenant = TenantContext(tenant_id="tenant-a", actor_id="admin", isolation_enforced=True)
    idem_key = "cancel-hardening-idem-key-fail-1"

    try:
        task = asyncio.create_task(
            graph_admin.rebuild_graph(
                current_user=user,
                tenant_ctx=tenant,
                idempotency_key=idem_key,
            )
        )
        await _wait_for_thread_event(thread_reached)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Still in-flight -> retry returns 409.
        with pytest.raises(HTTPException) as conflict_exc:
            await graph_admin.rebuild_graph(
                current_user=user,
                tenant_ctx=tenant,
                idempotency_key=idem_key,
            )
        assert conflict_exc.value.status_code == status.HTTP_409_CONFLICT
        assert worker_calls == 1

        # Release worker to fail with RebuildCancelledError -> on_done aborts idempotency key.
        release_thread.set()
        await asyncio.wait_for(failed_logged.wait(), timeout=3.0)
        assert not graph_admin._REBUILD_RUNTIME.is_busy()  # pylint: disable=protected-access

        # Retry with the same key can now proceed and succeed.
        result = await graph_admin.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key=idem_key,
        )
        assert result == retry_response
        assert worker_calls == 2
    finally:
        release_thread.set()
        graph_admin.rebuild_idempotency_store.clear()
        graph_admin.shutdown_rebuild_executor_sync()
        reset_graph()


async def test_rebuild_graph_aborts_idempotency_key_when_cancelled_before_worker_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation before the shielded worker is launched must abort the idempotency key immediately."""
    lock_waiting = asyncio.Event()

    class _BlockingLock:
        async def acquire(self) -> None:
            lock_waiting.set()
            await asyncio.Future()

        def release(self) -> None:
            return None

    monkeypatch.setattr(graph_admin, "_claim_rebuild_or_raise", lambda: _BlockingLock())
    graph_admin.rebuild_idempotency_store.clear()
    reset_graph()

    user = User(username="admin", disabled=False)
    tenant = TenantContext(tenant_id="tenant-a", actor_id="admin", isolation_enforced=True)
    idem_key = "cancel-before-worker-key-1"

    try:
        task = asyncio.create_task(
            graph_admin.rebuild_graph(
                current_user=user,
                tenant_ctx=tenant,
                idempotency_key=idem_key,
            )
        )
        await asyncio.wait_for(lock_waiting.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Key was aborted immediately because no worker was ever launched.
        res = graph_admin.rebuild_idempotency_store.begin_reservation(
            scope="/api/graph/rebuild",
            actor="tenant-a:admin",
            key=idem_key,
            fingerprint=graph_admin.fingerprint_request(
                "/api/graph/rebuild", str(graph_admin.get_graph_lifecycle_settings().use_real_data_fetcher)
            ),
        )
        assert res.is_replay is False
        assert res.response is None
        assert res.reservation_id is not None
        assert graph_admin.rebuild_idempotency_store.abort(
            scope="/api/graph/rebuild",
            actor="tenant-a:admin",
            key=idem_key,
            reservation_id=res.reservation_id,
        )
    finally:
        graph_admin.rebuild_idempotency_store.clear()
        reset_graph()


async def test_rebuild_graph_normal_success_completes_idempotency_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Normal shielded-worker success must invoke rebuild_idempotency_store.complete() exactly once."""
    expected_response = graph_admin.GraphRebuildResponse(
        status="persisted",
        source="cache",
        asset_count=4,
        relationship_count=3,
        regulatory_event_count=0,
    )
    worker_calls = 0

    def sync_rebuild(*_args, **_kwargs):
        nonlocal worker_calls
        worker_calls += 1
        return expected_response

    monkeypatch.setattr(graph_admin, "_perform_rebuild_and_persist_sync", sync_rebuild)

    orig_complete = graph_admin.rebuild_idempotency_store.complete
    complete_calls = 0

    def counting_complete(*args, **kwargs):
        nonlocal complete_calls
        complete_calls += 1
        return orig_complete(*args, **kwargs)

    monkeypatch.setattr(graph_admin.rebuild_idempotency_store, "complete", counting_complete)
    graph_admin.rebuild_idempotency_store.clear()
    reset_graph()
    set_graph(create_sample_database())

    user = User(username="admin", disabled=False)
    tenant = TenantContext(tenant_id="tenant-a", actor_id="admin", isolation_enforced=True)
    idem_key = "single-owner-success-key-1"

    try:
        response = await graph_admin.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key=idem_key,
        )
        assert response == expected_response
        assert worker_calls == 1
        assert complete_calls == 1
        assert not graph_admin._REBUILD_RUNTIME.is_busy()  # pylint: disable=protected-access
        assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.READY

        replayed = await graph_admin.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key=idem_key,
        )
        assert replayed == expected_response
        assert worker_calls == 1
        assert complete_calls == 1
    finally:
        graph_admin.rebuild_idempotency_store.clear()
        graph_admin.shutdown_rebuild_executor_sync()
        reset_graph()


async def test_rebuild_graph_complete_callback_failure_does_not_strand_rebuilding_or_lose_outcome(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A RuntimeError in idempotency complete_cb must log, preserve the durable response, and transition to READY."""
    expected_response = graph_admin.GraphRebuildResponse(
        status="persisted",
        source="cache",
        asset_count=6,
        relationship_count=5,
        regulatory_event_count=2,
    )

    monkeypatch.setattr(graph_admin, "_perform_rebuild_and_persist_sync", lambda *_a, **_kw: expected_response)
    monkeypatch.setattr(
        graph_admin.rebuild_idempotency_store,
        "complete",
        MagicMock(side_effect=RuntimeError("idempotency store complete failed")),
    )
    graph_admin.rebuild_idempotency_store.clear()
    reset_graph()
    set_graph(create_sample_database())

    user = User(username="admin", disabled=False)
    tenant = TenantContext(tenant_id="tenant-a", actor_id="admin", isolation_enforced=True)

    try:
        with caplog.at_level(logging.ERROR, logger="api.routers.graph_admin"):
            response = await graph_admin.rebuild_graph(
                current_user=user,
                tenant_ctx=tenant,
                idempotency_key="complete-cb-failure-key-1",
            )

        assert response == expected_response
        assert not graph_admin._REBUILD_RUNTIME.is_busy()  # pylint: disable=protected-access
        assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.READY
        assert any("Idempotency complete callback failed" in rec.getMessage() for rec in caplog.records)
    finally:
        graph_admin.rebuild_idempotency_store.clear()
        graph_admin.shutdown_rebuild_executor_sync()
        reset_graph()


async def test_rebuild_graph_abort_callback_failure_does_not_strand_rebuilding_or_mask_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A RuntimeError in idempotency abort_cb must log, preserve the rebuild error, and transition out of REBUILDING."""

    def failing_sync_rebuild(*_args, **_kwargs):
        raise RebuildCancelledError("worker cancelled durably")

    monkeypatch.setattr(graph_admin, "_perform_rebuild_and_persist_sync", failing_sync_rebuild)
    monkeypatch.setattr(
        graph_admin.rebuild_idempotency_store,
        "abort",
        MagicMock(side_effect=RuntimeError("idempotency store abort failed")),
    )
    graph_admin.rebuild_idempotency_store.clear()
    reset_graph()

    user = User(username="admin", disabled=False)
    tenant = TenantContext(tenant_id="tenant-a", actor_id="admin", isolation_enforced=True)

    try:
        with caplog.at_level(logging.ERROR, logger="api.routers.graph_admin"):
            with pytest.raises(HTTPException) as exc_info:
                await graph_admin.rebuild_graph(
                    current_user=user,
                    tenant_ctx=tenant,
                    idempotency_key="abort-cb-failure-key-1",
                )

        assert exc_info.value.status_code == status.HTTP_409_CONFLICT
        assert not graph_admin._REBUILD_RUNTIME.is_busy()  # pylint: disable=protected-access
        assert get_runtime_lifecycle_state() != GraphRuntimeLifecycleState.REBUILDING
        assert any("Idempotency abort callback failed" in rec.getMessage() for rec in caplog.records)
    finally:
        graph_admin.rebuild_idempotency_store.clear()
        graph_admin.shutdown_rebuild_executor_sync()
        reset_graph()


def test_is_job_cancel_requested_db_read_failure_does_not_infer_cancellation_or_ownership(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed DB status read must return False, log the error, and never infer cancellation or ownership."""

    def failing_session_factory():
        raise OperationalError("SELECT rebuild_jobs", {}, Exception("database locked"))

    with caplog.at_level(logging.WARNING, logger="api.routers.graph_admin"):
        result = graph_admin._is_job_cancel_requested(  # pylint: disable=protected-access
            failing_session_factory,
            "job-read-fail-1",
            "exec-read-fail-1",
        )

    assert result is False
    assert any(getattr(rec, "event", None) == "rebuild_cancellation_status_check_failed" for rec in caplog.records)

    # Checkpoint callback must also not set cancel_event when status check fails.
    monkeypatch.setattr(
        graph_admin,
        "_update_job_checkpoint_safe",
        MagicMock(side_effect=RuntimeError("checkpoint write failed")),
    )
    lock_lost = threading.Event()
    cancel_event = threading.Event()
    on_checkpoint = graph_admin._create_on_checkpoint_callback(  # pylint: disable=protected-access
        failing_session_factory,
        "job-read-fail-1",
        "exec-read-fail-1",
        lock_lost,
        cancel_event,
    )
    before_failures = graph_admin.REBUILD_CHECKPOINTS_TOTAL.labels(status="failure")._value.get()
    on_checkpoint({"processed_count": 10})
    after_failures = graph_admin.REBUILD_CHECKPOINTS_TOTAL.labels(status="failure")._value.get()

    assert not cancel_event.is_set()
    assert after_failures == before_failures + 1

    # _handle_rebuild_failure must not call _finalize_cancellation_safe when status read fails.
    finalize_cancel_mock = MagicMock()
    finalize_failure_mock = MagicMock()
    monkeypatch.setattr(graph_admin, "_finalize_cancellation_safe", finalize_cancel_mock)
    monkeypatch.setattr(graph_admin, "_finalize_rebuild_failure", finalize_failure_mock)

    with pytest.raises(RuntimeError, match="ordinary worker error"):
        graph_admin._handle_rebuild_failure(  # pylint: disable=protected-access
            session_factory=failing_session_factory,
            job_id="job-read-fail-1",
            execution_id="exec-read-fail-1",
            exc=RuntimeError("ordinary worker error"),
            job_started_at=time.perf_counter(),
            success_persisted=False,
            source=None,
            cancel_event=threading.Event(),
        )

    finalize_cancel_mock.assert_not_called()
    finalize_failure_mock.assert_called_once()


async def test_failed_cancellation_finalization_does_not_falsely_report_cancelled_or_strand_rebuilding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When durable CANCEL_REQUESTED -> CANCELLED fails, do not increment cancel metrics, return 409, or strand."""
    db_url, session_factory = _make_session_factory(tmp_path, "cancel_finalize_fail.db")
    execution_id = "exec-cancel-fin-fail-1"

    with session_scope(session_factory) as session:
        repo = AssetGraphRepository(session)
        job_id = repo.create_rebuild_job(requested_by="admin")
        repo.mark_rebuild_job_running(job_id, execution_id=execution_id)

    transition_mock = MagicMock()
    cancelled_mock = MagicMock()
    state_metric_mock = MagicMock()
    monkeypatch.setattr(graph_admin, "record_rebuild_state_transition", transition_mock)
    monkeypatch.setattr(graph_admin, "record_rebuild_cancelled", cancelled_mock)
    monkeypatch.setattr(graph_admin, "update_rebuild_state_metric", state_metric_mock)

    def cancel_then_raise(*_args, **_kwargs):
        with session_scope(session_factory) as cancel_session:
            AssetGraphRepository(cancel_session).mark_rebuild_job_cancel_requested(
                job_id,
                expected_execution_id=execution_id,
            )
        raise RebuildCancelledError("cooperative cancel observed")

    monkeypatch.setattr(graph_admin, "build_rebuild_graph", cancel_then_raise)
    monkeypatch.setattr(
        AssetGraphRepository,
        "mark_rebuild_job_cancelled",
        MagicMock(side_effect=OperationalError("UPDATE rebuild_jobs", {}, Exception("disk io error"))),
    )

    def sync_rebuild_via_pipeline(*_args, **_kwargs):
        return graph_admin._run_rebuild_pipeline(  # pylint: disable=protected-access
            session_factory=session_factory,
            settings=_dummy_settings(db_url),
            _resolved_url=db_url,
            job_id=job_id,
            execution_id=execution_id,
            job_started_at=time.perf_counter(),
            lock_lost=threading.Event(),
            cancel_event=threading.Event(),
        )

    monkeypatch.setattr(graph_admin, "_perform_rebuild_and_persist_sync", sync_rebuild_via_pipeline)
    graph_admin.rebuild_idempotency_store.clear()
    reset_graph()

    user = User(username="admin", disabled=False)
    tenant = TenantContext(tenant_id="tenant-a", actor_id="admin", isolation_enforced=True)

    try:
        with caplog.at_level(logging.ERROR, logger="api.routers.graph_admin"):
            with pytest.raises(HTTPException) as exc_info:
                await graph_admin.rebuild_graph(
                    current_user=user,
                    tenant_ctx=tenant,
                    idempotency_key="cancel-finalize-fail-key-1",
                )

        # Must NOT falsely report 409 durable cancellation.
        assert exc_info.value.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert "Failed to persist durable cancellation" in str(exc_info.value.detail)

        # Cancellation metrics must NOT be falsely incremented.
        transition_mock.assert_not_called()
        cancelled_mock.assert_not_called()
        state_metric_mock.assert_not_called()

        # Failure must be logged clearly and runtime must NOT strand in REBUILDING.
        assert any(getattr(rec, "event", None) == "rebuild_cancellation_finalization_failed" for rec in caplog.records)
        assert not graph_admin._REBUILD_RUNTIME.is_busy()  # pylint: disable=protected-access
        assert get_runtime_lifecycle_state() != GraphRuntimeLifecycleState.REBUILDING

        # Durable DB row remains in CANCEL_REQUESTED so recovery can finalize it.
        with session_factory() as verify_session:
            job = AssetGraphRepository(verify_session).get_rebuild_job(job_id)
            assert job is not None
            assert job.status == RebuildJobStatus.CANCEL_REQUESTED
            assert job.completed_at is None
    finally:
        graph_admin.rebuild_idempotency_store.clear()
        graph_admin.shutdown_rebuild_executor_sync()
        reset_graph()
