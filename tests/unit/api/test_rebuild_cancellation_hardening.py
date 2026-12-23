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
from fastapi import status
from sqlalchemy import select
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
        graph_admin._finalize_cancellation_safe(MagicMock(), "job-1", "exec-1")  # pylint: disable=protected-access
        mock_repo_cls.return_value.mark_rebuild_job_cancelled.assert_called_once_with("job-1", execution_id="exec-1")

    transition_mock.assert_not_called()
    cancelled_mock.assert_not_called()
    state_metric_mock.assert_not_called()

    @contextmanager
    def succeeding_commit_scope(_factory) -> Generator[MagicMock, None, None]:
        yield MagicMock()

    monkeypatch.setattr(graph_admin, "session_scope", succeeding_commit_scope)
    with patch.object(graph_admin, "AssetGraphRepository"):
        graph_admin._finalize_cancellation_safe(MagicMock(), "job-1", "exec-1")  # pylint: disable=protected-access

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
            await loop.run_in_executor(None, thread_reached.wait)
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


async def test_rebuild_graph_aborts_idempotency_key_and_preserves_busy_state_on_task_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /api/graph/rebuild task cancellation must abort in-flight idempotency key and keep busy until done."""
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
            asset_count=2,
            relationship_count=1,
            regulatory_event_count=0,
        )

    monkeypatch.setattr(graph_admin, "_perform_rebuild_and_persist_sync", blocking_sync_rebuild)
    graph_admin.rebuild_idempotency_store.clear()
    reset_graph()

    user = User(username="admin", disabled=False)
    tenant = TenantContext(tenant_id="tenant-a", actor_id="admin", isolation_enforced=True)
    idem_key = "cancel-hardening-idem-key-1"

    try:
        task = asyncio.create_task(
            graph_admin.rebuild_graph(
                current_user=user,
                tenant_ctx=tenant,
                idempotency_key=idem_key,
            )
        )
        await loop.run_in_executor(None, thread_reached.wait)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        # Shielded worker is still active -> runtime remains busy (rejecting concurrent rebuilds).
        assert graph_admin._REBUILD_RUNTIME.is_busy()  # pylint: disable=protected-access

        # In-flight idempotency entry was aborted cleanly (no stuck in-flight conflict).
        is_replay, cached = graph_admin.rebuild_idempotency_store.begin(
            scope="/api/graph/rebuild",
            actor="tenant-a:admin",
            key=idem_key,
            fingerprint=graph_admin.fingerprint_request(
                "/api/graph/rebuild", str(graph_admin.get_graph_lifecycle_settings().use_real_data_fetcher)
            ),
        )
        assert is_replay is False
        assert cached is None
        graph_admin.rebuild_idempotency_store.abort(scope="/api/graph/rebuild", actor="tenant-a:admin", key=idem_key)

        release_thread.set()
        await asyncio.wait_for(done_logged.wait(), timeout=3.0)
        assert not graph_admin._REBUILD_RUNTIME.is_busy()  # pylint: disable=protected-access
    finally:
        release_thread.set()
        graph_admin.rebuild_idempotency_store.clear()
        graph_admin.shutdown_rebuild_executor_sync()
        reset_graph()
