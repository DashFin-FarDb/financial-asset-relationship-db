"""Concurrent PostgreSQL 15/16 qualification for Audit Objective 6 (heartbeat locking, fencing & recovery)."""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from uuid import uuid4

import pytest
from sqlalchemy import text

from api.routers import graph_admin
from src.data.database import create_engine_from_url, create_session_factory
from src.data.db_models import Base, DistributedLockORM, RebuildJobORM, RebuildJobStatus
from src.data.distributed_lock import DistributedLock
from src.data.repository import (
    AssetGraphRepository,
    CoordinationLockRepository,
    session_scope,
)
from src.logic.recovery_gate import ExecutionBlockedError, RecoveryGate

UTC = timezone.utc

_PG_URL_ENV = "FARDB_OBJ6_DISPOSABLE_PG_URL"
_PG_OPT_IN_ENV = "FARDB_OBJ6_DISPOSABLE_PG_OPT_IN"


def _require_disposable_pg_url() -> str:
    """Return a validated loopback disposable PostgreSQL URL or skip cleanly."""
    url = os.getenv(_PG_URL_ENV, "").strip()
    if not url:
        pytest.skip(f"Set {_PG_URL_ENV} and {_PG_OPT_IN_ENV}=1 to run Objective 6 PostgreSQL qualification")
    if os.getenv(_PG_OPT_IN_ENV, "").strip() != "1":
        pytest.skip(f"Set {_PG_OPT_IN_ENV}=1 to opt in to disposable PostgreSQL DDL")
    host = (urlparse(url).hostname or "").strip().lower()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError(f"Refusing non-loopback PostgreSQL host for disposable test: {host!r}")
    return url


def _wait_for_event(event: threading.Event, *, timeout: float = 5.0, label: str = "event") -> None:
    """Wait for a threading.Event with a bounded monotonic deadline."""
    deadline = time.monotonic() + timeout
    while not event.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"Timed out waiting for {label}")
        event.wait(min(0.05, remaining))


@pytest.mark.integration
def test_objective6_concurrent_postgresql_fencing_refresh_quiescence_and_cancel_recovery() -> None:
    """Qualify Objective 6 invariants across separate real concurrent PostgreSQL sessions."""
    pg_url = _require_disposable_pg_url()
    engine = create_engine_from_url(pg_url)
    session_factory = create_session_factory(engine)
    lock_name = f"obj6_lock_{uuid4().hex[:12]}"
    job_id_stranded = f"obj6-cancel-stranded-{uuid4().hex[:12]}"
    job_id_fresh = f"obj6-cancel-fresh-{uuid4().hex[:12]}"

    try:
        Base.metadata.create_all(engine)

        # 1. Separate real PostgreSQL sessions: stale-owner refresh denial on expired own lease
        with session_scope(session_factory) as s1:
            repo1 = CoordinationLockRepository(s1)
            acq_a = repo1.acquire_lock(lock_name=lock_name, holder_id="holder-A", ttl_seconds=60)
            assert acq_a.success is True
            assert acq_a.fencing_token is not None
            token_a1 = acq_a.fencing_token

        # Backdate expires_at in an independent session to simulate lease expiry
        past = datetime.now(UTC) - timedelta(seconds=10)
        with session_scope(session_factory) as s_admin:
            s_admin.execute(
                text("UPDATE distributed_locks SET expires_at = :past WHERE lock_name = :name"),
                {"past": past, "name": lock_name},
            )

        with session_scope(session_factory) as s2:
            repo2 = CoordinationLockRepository(s2)
            assert repo2.refresh_lock(lock_name=lock_name, holder_id="holder-A", ttl_seconds=60).success is False
            assert (
                repo2.refresh_lock(
                    lock_name=lock_name,
                    holder_id="holder-A",
                    ttl_seconds=60,
                    expected_fencing_token=token_a1,
                ).success
                is False
            )

        # 2. Takeover by holder-B on separate session; stale holder-A refresh denied
        with session_scope(session_factory) as s_takeover:
            repo_b = CoordinationLockRepository(s_takeover)
            acq_b = repo_b.acquire_lock(lock_name=lock_name, holder_id="holder-B", ttl_seconds=60)
            assert acq_b.success is True
            assert acq_b.fencing_token is not None
            token_b1 = acq_b.fencing_token
            assert token_b1 > token_a1

        with session_scope(session_factory) as s_stale:
            repo_stale = CoordinationLockRepository(s_stale)
            assert repo_stale.refresh_lock(lock_name=lock_name, holder_id="holder-A", ttl_seconds=60).success is False

        # 3. Fencing-token monotonicity & exact integer microsecond CAS mismatch rejection
        with session_scope(session_factory) as s_mono:
            repo_mono = CoordinationLockRepository(s_mono)
            assert (
                repo_mono.refresh_lock(
                    lock_name=lock_name,
                    holder_id="holder-B",
                    ttl_seconds=60,
                    expected_fencing_token=token_b1 - 1,
                ).success
                is False
            )
            ref_b2 = repo_mono.refresh_lock(
                lock_name=lock_name,
                holder_id="holder-B",
                ttl_seconds=60,
                expected_fencing_token=token_b1,
            )
            assert ref_b2.success is True
            assert ref_b2.fencing_token is not None
            assert ref_b2.fencing_token > token_b1
            # Old fencing token must now be rejected
            assert (
                repo_mono.refresh_lock(
                    lock_name=lock_name,
                    holder_id="holder-B",
                    ttl_seconds=60,
                    expected_fencing_token=token_b1,
                ).success
                is False
            )

        # 4. Delete/release lock row; stale holder-B refresh must NOT re-insert the row
        with session_scope(session_factory) as s_rel:
            repo_rel = CoordinationLockRepository(s_rel)
            assert repo_rel.release_lock(lock_name=lock_name, holder_id="holder-B") is True

        with session_scope(session_factory) as s_reinsert:
            repo_reinsert = CoordinationLockRepository(s_reinsert)
            assert (
                repo_reinsert.refresh_lock(lock_name=lock_name, holder_id="holder-B", ttl_seconds=60).success is False
            )
            snap = repo_reinsert.get_lock_state(lock_name=lock_name, holder_id="holder-B")
            assert snap.exists is False

        # 5. Concurrent heartbeat quiescence vs publication fencing & lease expiry on real PostgreSQL
        dist_lock = DistributedLock(
            session_factory=session_factory,
            lock_name=lock_name,
            ttl_seconds=30,
        )
        lease = dist_lock.acquire(max_retries=5, timeout_seconds=5.0)
        assert lease.fencing_token is not None
        stop_event = threading.Event()
        started_event = threading.Event()
        stopped_event = threading.Event()
        lock_lost_event = threading.Event()
        cancel_event = threading.Event()

        def _run_hb() -> None:
            started_event.set()
            graph_admin._heartbeat_keeper(  # pylint: disable=protected-access
                session_factory=session_factory,
                dist_lock=dist_lock,
                job_id=f"hb-job-{uuid4().hex[:8]}",
                execution_id="exec-hb-1",
                worker_id=dist_lock.holder_id,
                stop_event=stop_event,
                lock_lost_event=lock_lost_event,
                cancel_event=cancel_event,
                interval_seconds=0.05,
                stopped_event=stopped_event,
            )

        hb_thread = threading.Thread(target=_run_hb, daemon=True)
        hb_thread.start()
        _wait_for_event(started_event, label="heartbeat start")

        # Quiesce heartbeat before reading fencing token and committing publication renewal
        graph_admin._quiesce_heartbeat(  # pylint: disable=protected-access
            stop_event,
            started_event,
            stopped_event,
            timeout_seconds=5.0,
        )
        assert not lock_lost_event.is_set()
        hb_thread.join(timeout=2.0)

        with session_scope(session_factory) as s_pub:
            pub_repo = CoordinationLockRepository(s_pub)
            pub_state = pub_repo.get_lock_state(lock_name=lock_name, holder_id=dist_lock.holder_id)
            assert pub_state.exists is True
            assert pub_state.valid is True
            assert pub_state.fencing_token is not None
            # Exact CAS renewal succeeds with zero self-fencing once heartbeat is quiesced
            renewed = pub_repo.renew_owned_lock(
                lock_name=lock_name,
                holder_id=dist_lock.holder_id,
                ttl_seconds=30,
                expected_fencing_token=pub_state.fencing_token,
            )
            assert renewed is True
            after_renew = pub_repo.get_lock_state(lock_name=lock_name, holder_id=dist_lock.holder_id)
            assert after_renew.valid is True
            assert after_renew.fencing_token is not None
            assert after_renew.fencing_token > pub_state.fencing_token
            renewed_token = after_renew.fencing_token

        # Now expire lease externally; renew_owned_lock must fail closed (returns False)
        with session_scope(session_factory) as s_exp:
            s_exp.execute(
                text("UPDATE distributed_locks SET expires_at = :past WHERE lock_name = :name"),
                {"past": datetime.now(UTC) - timedelta(seconds=5), "name": lock_name},
            )
        with session_scope(session_factory) as s_pub_expired:
            pub_repo_exp = CoordinationLockRepository(s_pub_expired)
            expired_res = pub_repo_exp.renew_owned_lock(
                lock_name=lock_name,
                holder_id=dist_lock.holder_id,
                ttl_seconds=30,
                expected_fencing_token=renewed_token,
            )
            assert expired_res is False

        # Clean up lock before RecoveryGate test
        with session_scope(session_factory) as s_clean:
            s_clean.query(DistributedLockORM).filter(DistributedLockORM.lock_name == lock_name).delete()

        # 6a. Stranded CANCEL_REQUESTED job with stale heartbeat -> RecoveryGate transitions to CANCELLED
        stale_hb = datetime.now(UTC) - timedelta(seconds=600)
        with session_scope(session_factory) as s_seed:
            s_seed.add(
                RebuildJobORM(
                    job_id=job_id_stranded,
                    execution_id="exec-stranded-1",
                    tenant_id="tenant-obj6-pg",
                    requested_by="admin",
                    status=RebuildJobStatus.CANCEL_REQUESTED,
                    active_worker_id="dead-worker-1",
                    last_heartbeat_at=stale_hb,
                    created_at=stale_hb,
                    updated_at=stale_hb,
                )
            )

        recovery_lock = DistributedLock(
            session_factory=session_factory,
            lock_name=lock_name,
            ttl_seconds=30,
        )
        gate = RecoveryGate(
            session_factory=session_factory,
            lock=recovery_lock,
            lock_ttl_seconds=30,
            enable_automatic_recovery=True,
        )
        gate.ensure_safe_to_execute()

        with session_scope(session_factory) as s_check:
            recovered = s_check.get(RebuildJobORM, job_id_stranded)
            assert recovered is not None
            assert recovered.status == RebuildJobStatus.CANCELLED
            assert recovered.completed_at is not None
            assert AssetGraphRepository(s_check).get_active_rebuild_state() is None

        recovery_lock.release()

        # 6b. Active CANCEL_REQUESTED job with FRESH heartbeat must NOT be prematurely recovered
        fresh_now = datetime.now(UTC)
        with session_scope(session_factory) as s_seed2:
            s_seed2.add(
                RebuildJobORM(
                    job_id=job_id_fresh,
                    execution_id="exec-fresh-1",
                    tenant_id="tenant-obj6-pg",
                    requested_by="admin",
                    status=RebuildJobStatus.CANCEL_REQUESTED,
                    active_worker_id="live-worker-2",
                    last_heartbeat_at=fresh_now,
                    created_at=fresh_now,
                    updated_at=fresh_now,
                )
            )

        live_lock = DistributedLock(
            session_factory=session_factory,
            lock_name=lock_name,
            ttl_seconds=30,
        )
        gate2 = RecoveryGate(
            session_factory=session_factory,
            lock=live_lock,
            lock_ttl_seconds=30,
            enable_automatic_recovery=True,
        )
        with pytest.raises(ExecutionBlockedError):
            gate2.ensure_safe_to_execute()

        with session_scope(session_factory) as s_check2:
            still_active = s_check2.get(RebuildJobORM, job_id_fresh)
            assert still_active is not None
            assert still_active.status == RebuildJobStatus.CANCEL_REQUESTED
    finally:
        with session_scope(session_factory) as s_teardown:
            s_teardown.query(DistributedLockORM).filter(DistributedLockORM.lock_name == lock_name).delete()
            s_teardown.query(RebuildJobORM).filter(RebuildJobORM.job_id.in_((job_id_stranded, job_id_fresh))).delete(
                synchronize_session=False
            )
        engine.dispose()
