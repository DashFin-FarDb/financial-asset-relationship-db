"""Unit tests for Audit Objective 6: publication / heartbeat locking & fencing invariants."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy import update

import api.routers.graph_admin as graph_admin
from api.api_models import GraphRebuildResponse
from api.graph_lifecycle_providers import GraphLifecycleSettings
from src.data.database import create_engine_from_url, create_session_factory, init_db
from src.data.db_models import DistributedLockORM
from src.data.distributed_lock import DistributedLock, LockLease, LockLifecycleState
from src.data.repository import AssetGraphRepository, CoordinationLockRepository
from src.logic.asset_graph import AssetRelationshipGraph

UTC = timezone.utc

pytestmark = pytest.mark.unit


def _make_session_factory(tmp_path: Path, name: str = "obj6.db"):
    engine = create_engine_from_url(f"sqlite:///{tmp_path / name}")
    init_db(engine)
    return engine, create_session_factory(engine)


def test_refresh_lock_advances_active_lease_and_fencing_token(tmp_path: Path) -> None:
    """refresh_lock refreshes an active unexpired lease and advances its fencing token monotonically."""
    engine, session_factory = _make_session_factory(tmp_path, "refresh_ok.db")
    try:
        with session_factory() as session:
            repo = CoordinationLockRepository(session)
            acq = repo.acquire_lock(lock_name="graph_rebuild", holder_id="worker-a", ttl_seconds=60)
            session.commit()
            assert acq.success

            refreshed = repo.refresh_lock(
                lock_name="graph_rebuild",
                holder_id="worker-a",
                ttl_seconds=60,
                expected_fencing_token=acq.fencing_token,
            )
            session.commit()
            assert refreshed.success is True
            assert refreshed.contention is False
            assert refreshed.fencing_token > acq.fencing_token

            # Replaying the previous fencing token fails atomically
            stale = repo.refresh_lock(
                lock_name="graph_rebuild",
                holder_id="worker-a",
                ttl_seconds=60,
                expected_fencing_token=acq.fencing_token,
            )
            assert stale.success is False
            assert stale.contention is True
            assert stale.fencing_token == refreshed.fencing_token
    finally:
        engine.dispose()


def test_refresh_lock_rejects_expired_own_lease_and_other_expired_lease(tmp_path: Path) -> None:
    """refresh_lock must never revive an expired own lease or steal another holder's expired lease."""
    engine, session_factory = _make_session_factory(tmp_path, "refresh_expired.db")
    try:
        with session_factory() as session:
            repo = CoordinationLockRepository(session)
            now = datetime.now(UTC)
            session.add(
                DistributedLockORM(
                    lock_name="graph_rebuild",
                    holder_id="worker-a",
                    expires_at=now - timedelta(seconds=1),
                    created_at=now - timedelta(seconds=60),
                    updated_at=now - timedelta(seconds=60),
                )
            )
            session.commit()

            # Same holder cannot revive its own expired lease via refresh_lock
            own_res = repo.refresh_lock(lock_name="graph_rebuild", holder_id="worker-a", ttl_seconds=60)
            assert own_res.success is False
            assert own_res.contention is True

            # Another holder cannot steal an expired lease via refresh_lock
            other_res = repo.refresh_lock(lock_name="graph_rebuild", holder_id="worker-b", ttl_seconds=60)
            assert other_res.success is False
            assert other_res.contention is True
    finally:
        engine.dispose()


def test_refresh_lock_does_not_reinsert_deleted_lock_row(tmp_path: Path) -> None:
    """refresh_lock must fail with contention and leave the table empty when the lock row was released."""
    engine, session_factory = _make_session_factory(tmp_path, "refresh_missing.db")
    try:
        with session_factory() as session:
            repo = CoordinationLockRepository(session)
            acq = repo.acquire_lock(lock_name="graph_rebuild", holder_id="worker-a", ttl_seconds=60)
            session.commit()
            assert repo.release_lock(lock_name="graph_rebuild", holder_id="worker-a") is True
            session.commit()

            res = repo.refresh_lock(
                lock_name="graph_rebuild",
                holder_id="worker-a",
                ttl_seconds=60,
                expected_fencing_token=acq.fencing_token,
            )
            session.commit()
            assert res.success is False
            assert res.contention is True
            assert res.fencing_token == 0

            # Verify no row was silently inserted
            snapshot = repo.get_lock_state(lock_name="graph_rebuild", holder_id="worker-a")
            assert snapshot.exists is False
    finally:
        engine.dispose()


def test_distributed_lock_refresh_enforces_fencing_token_and_rejects_expired(tmp_path: Path) -> None:
    """DistributedLock.refresh forwards its active fencing token and detects expiry/supersession."""
    engine, session_factory = _make_session_factory(tmp_path, "dist_refresh_fencing.db")
    try:
        lock = DistributedLock(
            coordination_session_factory=session_factory,
            lock_name="graph_rebuild",
            holder_id="worker-a",
            ttl_seconds=60,
        )
        lease1 = lock.acquire()
        lease2 = lock.refresh(max_retries=0, expected_fencing_token=lease1.fencing_token)
        assert isinstance(lease2, LockLease)
        assert lease2.fencing_token > lease1.fencing_token
        assert lock.fencing_token == lease2.fencing_token

        # Stale expected_fencing_token is rejected atomically
        assert lock.refresh(max_retries=0, expected_fencing_token=lease1.fencing_token) is False
        assert lock.state == LockLifecycleState.CONTENTED

        # Simulate lock expiring in DB while worker-a stalled
        with session_factory() as session:
            session.execute(
                update(DistributedLockORM)
                .where(DistributedLockORM.lock_name == "graph_rebuild")
                .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )
            session.commit()

        assert lock.refresh(max_retries=0) is False
        assert lock.state == LockLifecycleState.CONTENTED
    finally:
        engine.dispose()


def test_distributed_lock_init_rejects_non_positive_ttl() -> None:
    """DistributedLock must reject ttl_seconds <= 0 at initialization."""
    with pytest.raises(ValueError, match="ttl_seconds must be greater than 0"):
        DistributedLock(lambda: None, "graph_rebuild", ttl_seconds=0)  # type: ignore[arg-type,return-value]
    with pytest.raises(ValueError, match="ttl_seconds must be greater than 0"):
        DistributedLock(lambda: None, "graph_rebuild", ttl_seconds=-10)  # type: ignore[arg-type,return-value]


def test_fencing_token_exact_integer_roundtrip_post_2038() -> None:
    """Fencing token conversion must preserve exact microseconds without float64 truncation."""
    for us in (3, 4, 5, 13, 14, 999_999):
        ts = datetime.fromtimestamp(2_147_483_649, tz=UTC).replace(microsecond=us)
        token = CoordinationLockRepository._fencing_token_from_timestamp(ts)  # pylint: disable=protected-access
        reconstructed = CoordinationLockRepository._timestamp_from_fencing_token(  # pylint: disable=protected-access
            token
        )
        assert reconstructed == ts
        assert token == 2_147_483_649 * 1_000_000 + us


def test_run_rebuild_pipeline_quiesces_heartbeat_before_reading_fencing_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Heartbeat keeper must be quiesced before fencing_token_getter and _finalize_rebuild_success run."""
    engine, session_factory = _make_session_factory(tmp_path, "quiesce_order.db")
    try:
        with session_factory() as session:
            repo = AssetGraphRepository(session)
            job_id = repo.create_rebuild_job(requested_by="operator")
            repo.mark_rebuild_job_running(job_id, "exec-1")
            session.commit()

        events: list[str] = []

        def quiesce() -> None:
            events.append("quiesce_heartbeat")

        def get_token() -> int:
            events.append("read_fencing_token")
            return 42

        def fake_finalize(**kwargs: object) -> GraphRebuildResponse:
            events.append(f"finalize:{kwargs['fencing_token']}")
            return GraphRebuildResponse(
                status="persisted",
                source="real_data",
                asset_count=0,
                relationship_count=0,
                regulatory_event_count=0,
            )

        monkeypatch.setattr(
            graph_admin,
            "build_rebuild_graph",
            lambda *_args, **_kwargs: (AssetRelationshipGraph(), "real_data"),
        )
        monkeypatch.setattr(graph_admin, "_finalize_rebuild_success", fake_finalize)

        response = graph_admin._run_rebuild_pipeline(  # pylint: disable=protected-access
            session_factory,
            GraphLifecycleSettings(asset_graph_database_url=f"sqlite:///{tmp_path / 'quiesce_order.db'}"),
            f"sqlite:///{tmp_path / 'quiesce_order.db'}",
            job_id,
            "exec-1",
            time.perf_counter(),
            threading.Event(),
            threading.Event(),
            fencing_token_getter=get_token,
            quiesce_heartbeat=quiesce,
        )
        assert response.status == "persisted"
        assert events == ["quiesce_heartbeat", "read_fencing_token", "finalize:42"]
    finally:
        engine.dispose()


def test_quiesce_heartbeat_fails_closed_when_thread_does_not_stop() -> None:
    """_quiesce_heartbeat raises _DistributedLockLostError when a started heartbeat fails to stop in time."""
    stop_event = threading.Event()
    started_event = threading.Event()
    stopped_event = threading.Event()
    started_event.set()

    with pytest.raises(
        graph_admin._DistributedLockLostError, match="did not quiesce"
    ):  # pylint: disable=protected-access
        graph_admin._quiesce_heartbeat(  # pylint: disable=protected-access
            stop_event,
            started_event,
            stopped_event,
            timeout_seconds=0.01,
        )
    assert stop_event.is_set()


def test_release_rebuild_lock_safe_skips_contented_and_lost_locks() -> None:
    """_release_rebuild_lock_safe must not call release() when lock state is CONTENTED or LOST."""
    for state in (LockLifecycleState.CONTENTED, LockLifecycleState.LOST):
        mock_lock = MagicMock(spec=DistributedLock)
        mock_lock.state = state
        graph_admin._release_rebuild_lock_safe(mock_lock, lock_acquired=True)  # pylint: disable=protected-access
        mock_lock.release.assert_not_called()


def test_recovery_gate_recovers_stranded_cancel_requested_job_to_cancelled(tmp_path: Path) -> None:
    """RecoveryGate sees stranded CANCEL_REQUESTED jobs and transitions them to CANCELLED (never FAILED)."""
    from src.data.db_models import Base, RebuildJobORM, RebuildJobStatus
    from src.data.repository import AssetGraphRepository, session_scope
    from src.logic.recovery_gate import ExecutionBlockedError, RecoveryGate

    engine = create_engine_from_url(f"sqlite:///{tmp_path / 'cancel_recovery.db'}")
    session_factory = create_session_factory(engine)
    transitions: list[tuple[str, str]] = []
    try:
        Base.metadata.create_all(engine)
        now = datetime.now(UTC)
        stale_hb = now - timedelta(seconds=600)
        with session_scope(session_factory) as session:
            session.add(
                RebuildJobORM(
                    job_id="job-cancel-stranded",
                    execution_id="exec-cancel-1",
                    tenant_id="tenant-obj6",
                    requested_by="admin",
                    status=RebuildJobStatus.CANCEL_REQUESTED,
                    active_worker_id="dead-worker",
                    last_heartbeat_at=stale_hb,
                    created_at=stale_hb,
                    updated_at=stale_hb,
                )
            )
            session.add(
                RebuildJobORM(
                    job_id="job-cancel-stranded-2",
                    execution_id="exec-cancel-1b",
                    tenant_id="tenant-obj6",
                    requested_by="admin",
                    status=RebuildJobStatus.CANCEL_REQUESTED,
                    active_worker_id="dead-worker-2",
                    last_heartbeat_at=stale_hb,
                    created_at=stale_hb,
                    updated_at=stale_hb,
                )
            )

        lock = DistributedLock(session_factory=session_factory, lock_name="rebuild_lock", ttl_seconds=30)
        gate = RecoveryGate(
            session_factory=session_factory,
            lock=lock,
            lock_ttl_seconds=30,
            enable_automatic_recovery=True,
            record_state_transition=lambda frm, to: transitions.append((frm, to)),
        )
        gate.ensure_safe_to_execute()

        with session_scope(session_factory) as session:
            for jid in ("job-cancel-stranded", "job-cancel-stranded-2"):
                job = session.get(RebuildJobORM, jid)
                assert job is not None
                assert job.status == RebuildJobStatus.CANCELLED
                assert job.completed_at is not None
            assert AssetGraphRepository(session).get_active_rebuild_state() is None
        assert transitions == [("cancel_requested", "cancelled"), ("cancel_requested", "cancelled")]
        lock.release()

        # Live CANCEL_REQUESTED job with a fresh heartbeat must NOT be reset.
        fresh_now = datetime.now(UTC)
        with session_scope(session_factory) as session:
            session.add(
                RebuildJobORM(
                    job_id="job-cancel-fresh",
                    execution_id="exec-cancel-2",
                    tenant_id="tenant-obj6",
                    requested_by="admin",
                    status=RebuildJobStatus.CANCEL_REQUESTED,
                    active_worker_id="live-worker",
                    last_heartbeat_at=fresh_now,
                    created_at=fresh_now,
                    updated_at=fresh_now,
                )
            )

        lock2 = DistributedLock(session_factory=session_factory, lock_name="rebuild_lock", ttl_seconds=30)
        gate2 = RecoveryGate(
            session_factory=session_factory,
            lock=lock2,
            lock_ttl_seconds=30,
            enable_automatic_recovery=True,
        )
        with pytest.raises(ExecutionBlockedError):
            gate2.ensure_safe_to_execute()
        with session_scope(session_factory) as session:
            still_active = session.get(RebuildJobORM, "job-cancel-fresh")
            assert still_active is not None
            assert still_active.status == RebuildJobStatus.CANCEL_REQUESTED
    finally:
        engine.dispose()


def test_heartbeat_quiesce_timeout_defers_cleanup_and_blocks_post_refresh_db_work() -> None:
    """When heartbeat quiesce times out, cleanup waits for keeper exit and blocked refresh does zero DB work."""
    refresh_entered = threading.Event()
    release_refresh = threading.Event()
    cleanup_done = threading.Event()
    cleanup_calls = 0
    session_calls = 0

    class _BlockingLock:
        holder_id = "worker-blocked"

        def refresh(self) -> bool:
            refresh_entered.set()
            assert release_refresh.wait(timeout=5.0)
            return True

    def _counting_session_factory():
        nonlocal session_calls
        session_calls += 1
        raise AssertionError("session_factory must never be called after stop_event is set")

    def _cleanup() -> None:
        nonlocal cleanup_calls
        cleanup_calls += 1
        cleanup_done.set()

    deferred = graph_admin._DeferredResourceCleanup(_cleanup)
    stop_event = threading.Event()
    started_event = threading.Event()
    stopped_event = threading.Event()

    with graph_admin._orchestrate_heartbeat(
        _counting_session_factory,
        _BlockingLock(),  # type: ignore[arg-type]
        "job-blocked-refresh",
        "exec-blocked-refresh",
        lock_ttl=1,
        stop_event=stop_event,
        started_event=started_event,
        stopped_event=stopped_event,
        quiesce_timeout_seconds=0.05,
        on_quiesce_timeout=deferred.mark_quiesce_timeout,
        on_keeper_exit=deferred.on_keeper_exit,
    ) as (lock_lost, _cancel_event):
        assert refresh_entered.wait(timeout=5.0)

    # Quiesce timed out while keeper is still blocked inside refresh():
    # lock_lost is set, and outer finally must NOT release/dispose while keeper is alive.
    assert lock_lost.is_set()
    assert deferred.run_if_quiesced() is False
    assert cleanup_calls == 0
    assert not stopped_event.is_set()

    # Unblock refresh() -> keeper checks stop_event, skips session_factory, and runs deferred cleanup once.
    release_refresh.set()
    assert stopped_event.wait(timeout=5.0)
    assert cleanup_done.wait(timeout=5.0)
    assert session_calls == 0
    assert cleanup_calls == 1
    # Repeated run_if_quiesced is an idempotent no-op.
    assert deferred.run_if_quiesced() is False
    assert cleanup_calls == 1
