"""Concurrent PostgreSQL 15/16 qualification for Audit Objective 6 (heartbeat locking, fencing & recovery)."""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse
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
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _validate_disposable_pg_url(url: str) -> str:
    """Reject non-loopback hosts and libpq query overrides (host, hostaddr, service)."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(f"Refusing non-loopback PostgreSQL host for disposable test: {host!r}")
    query = parse_qs(parsed.query, keep_blank_values=True)
    for key, values in query.items():
        lower_key = key.strip().lower()
        if lower_key == "service":
            raise ValueError("Refusing PostgreSQL service= query parameter in disposable test URL")
        if lower_key in {"host", "hostaddr"}:
            for raw_val in values:
                for entry in raw_val.split(","):
                    if entry.strip().lower() not in _LOOPBACK_HOSTS:
                        raise ValueError(f"Refusing non-loopback PostgreSQL {lower_key}= query override: {raw_val!r}")
    return url


def _require_disposable_pg_url() -> str:
    """Return a validated loopback disposable PostgreSQL URL or skip cleanly."""
    url = os.getenv(_PG_URL_ENV, "").strip()
    if not url:
        pytest.skip(f"Set {_PG_URL_ENV} and {_PG_OPT_IN_ENV}=1 to run Objective 6 PostgreSQL qualification")
    if os.getenv(_PG_OPT_IN_ENV, "").strip() != "1":
        pytest.skip(f"Set {_PG_OPT_IN_ENV}=1 to opt in to disposable PostgreSQL DDL")
    return _validate_disposable_pg_url(url)


def _wait_for_event(event: threading.Event, *, timeout: float = 5.0, label: str = "event") -> None:
    """Wait for a threading.Event with a bounded monotonic deadline."""
    deadline = time.monotonic() + timeout
    while not event.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"Timed out waiting for {label}")
        event.wait(min(0.05, remaining))


def _wait_until(predicate, *, timeout: float = 5.0, label: str = "condition") -> None:
    """Poll predicate until truthy or raise AssertionError after bounded monotonic deadline."""
    deadline = time.monotonic() + timeout
    while not predicate():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"Timed out waiting for {label}")
        time.sleep(min(0.05, remaining))


@pytest.mark.unit
def test_disposable_pg_url_rejects_query_overrides() -> None:
    """Target URL validator rejects host/hostaddr/service query overrides that bypass loopback host."""
    assert _validate_disposable_pg_url("postgresql://postgres:pw@127.0.0.1:5432/postgres")
    assert _validate_disposable_pg_url("postgresql://postgres:pw@localhost:5432/postgres?host=127.0.0.1")
    for bad_url in (
        "postgresql://postgres:pw@10.0.0.5:5432/postgres",
        "postgresql://postgres:pw@127.0.0.1:5432/postgres?host=prod.db.internal",
        "postgresql://postgres:pw@127.0.0.1:5432/postgres?hostaddr=10.0.0.9",
        "postgresql://postgres:pw@127.0.0.1:5432/postgres?host=127.0.0.1,prod.db.internal",
        "postgresql://postgres:pw@127.0.0.1:5432/postgres?service=production",
    ):
        with pytest.raises(ValueError):
            _validate_disposable_pg_url(bad_url)


@pytest.mark.integration
def test_objective6_concurrent_postgresql_fencing_refresh_quiescence_and_cancel_recovery() -> None:
    """Qualify Objective 6 invariants across separate real concurrent PostgreSQL sessions."""
    pg_url = _require_disposable_pg_url()
    engine = create_engine_from_url(pg_url)
    session_factory = create_session_factory(engine)
    lock_name = f"obj6_lock_{uuid4().hex[:12]}"
    hb_job_id = f"obj6-hb-running-{uuid4().hex[:12]}"
    job_id_stranded_1 = f"obj6-cancel-stranded-1-{uuid4().hex[:12]}"
    job_id_stranded_2 = f"obj6-cancel-stranded-2-{uuid4().hex[:12]}"
    job_id_fresh = f"obj6-cancel-fresh-{uuid4().hex[:12]}"

    try:
        Base.metadata.create_all(engine)

        # 1. Lease expiry DURING row-lock wait must NOT revive expired lease (post-lock clock_timestamp())
        with session_scope(session_factory) as s_exp_wait:
            acq_wait = CoordinationLockRepository(s_exp_wait).acquire_lock(
                lock_name=lock_name,
                holder_id="holder-W",
                ttl_seconds=1,
            )
            assert acq_wait.success is True
            assert acq_wait.fencing_token is not None

        blocker_locked = threading.Event()
        blocker_release = threading.Event()
        refresher_started = threading.Event()
        wait_results: list[bool] = []

        def _hold_row_past_expiry() -> None:
            with session_factory() as sb:
                sb.execute(
                    text("SELECT 1 FROM distributed_locks WHERE lock_name = :name FOR UPDATE"),
                    {"name": lock_name},
                )
                blocker_locked.set()
                blocker_release.wait(timeout=5.0)
                sb.rollback()

        def _blocked_refresh() -> None:
            refresher_started.set()
            with session_scope(session_factory) as sr:
                res = CoordinationLockRepository(sr).refresh_lock(
                    lock_name=lock_name,
                    holder_id="holder-W",
                    ttl_seconds=30,
                )
                wait_results.append(res.success)

        t_block = threading.Thread(target=_hold_row_past_expiry, daemon=True)
        t_block.start()
        _wait_for_event(blocker_locked, label="FOR UPDATE blocker lock")

        t_ref = threading.Thread(target=_blocked_refresh, daemon=True)
        t_ref.start()
        _wait_for_event(refresher_started, label="blocked refresher start")

        def _lease_expired_in_db() -> bool:
            with session_factory() as s_poll:
                return bool(
                    s_poll.execute(
                        text("SELECT expires_at <= clock_timestamp() FROM distributed_locks WHERE lock_name = :name"),
                        {"name": lock_name},
                    ).scalar_one()
                )

        # Wait until lease (1s TTL) has strictly expired in DB before releasing blocker
        _wait_until(
            _lease_expired_in_db,
            timeout=5.0,
            label="lease expiry in PostgreSQL",
        )
        blocker_release.set()
        t_block.join(timeout=5.0)
        t_ref.join(timeout=5.0)
        assert wait_results == [False], "Blocked refresh must fail closed when lease expires during row-lock wait"

        # 2. Takeover by holder-B on separate session; stale holder-W refresh denied
        with session_scope(session_factory) as s_takeover:
            repo_b = CoordinationLockRepository(s_takeover)
            acq_b = repo_b.acquire_lock(lock_name=lock_name, holder_id="holder-B", ttl_seconds=60)
            assert acq_b.success is True
            assert acq_b.fencing_token is not None
            token_b1 = acq_b.fencing_token
            assert token_b1 > acq_wait.fencing_token

        with session_scope(session_factory) as s_stale:
            assert (
                CoordinationLockRepository(s_stale)
                .refresh_lock(lock_name=lock_name, holder_id="holder-W", ttl_seconds=60)
                .success
                is False
            )

        # 3. Concurrent same-holder tokenless refresh + clock skew -> strictly distinct monotonic tokens
        future_updated = datetime.now(UTC) + timedelta(seconds=120)
        with session_scope(session_factory) as s_skew:
            s_skew.execute(
                text("UPDATE distributed_locks SET updated_at = :future WHERE lock_name = :name"),
                {"future": future_updated, "name": lock_name},
            )

        barrier = threading.Barrier(2)
        concurrent_tokens: list[int] = []
        concurrent_lock = threading.Lock()

        def _concurrent_tokenless_refresh() -> None:
            barrier.wait(timeout=5.0)
            with session_scope(session_factory) as sc:
                res = CoordinationLockRepository(sc).refresh_lock(
                    lock_name=lock_name,
                    holder_id="holder-B",
                    ttl_seconds=60,
                )
                assert res.success is True
                assert res.fencing_token is not None
                with concurrent_lock:
                    concurrent_tokens.append(res.fencing_token)

        ct1 = threading.Thread(target=_concurrent_tokenless_refresh, daemon=True)
        ct2 = threading.Thread(target=_concurrent_tokenless_refresh, daemon=True)
        ct1.start()
        ct2.start()
        ct1.join(timeout=5.0)
        ct2.join(timeout=5.0)
        assert len(concurrent_tokens) == 2
        assert concurrent_tokens[0] != concurrent_tokens[1]
        skew_base_token = CoordinationLockRepository._fencing_token_from_timestamp(future_updated)
        assert min(concurrent_tokens) > skew_base_token
        latest_b_token = max(concurrent_tokens)

        # Concurrent CAS refresh with same expected token -> exactly 1 wins, 1 loses
        cas_barrier = threading.Barrier(2)
        cas_outcomes: list[bool] = []

        def _concurrent_cas_refresh() -> None:
            cas_barrier.wait(timeout=5.0)
            with session_scope(session_factory) as sc:
                res = CoordinationLockRepository(sc).refresh_lock(
                    lock_name=lock_name,
                    holder_id="holder-B",
                    ttl_seconds=60,
                    expected_fencing_token=latest_b_token,
                )
                with concurrent_lock:
                    cas_outcomes.append(res.success)

        cas1 = threading.Thread(target=_concurrent_cas_refresh, daemon=True)
        cas2 = threading.Thread(target=_concurrent_cas_refresh, daemon=True)
        cas1.start()
        cas2.start()
        cas1.join(timeout=5.0)
        cas2.join(timeout=5.0)
        assert sorted(cas_outcomes) == [False, True]

        # 4. Delete/release lock row; stale holder-B refresh must NOT re-insert the row
        with session_scope(session_factory) as s_rel:
            assert CoordinationLockRepository(s_rel).release_lock(lock_name=lock_name, holder_id="holder-B") is True

        with session_scope(session_factory) as s_reinsert:
            repo_reinsert = CoordinationLockRepository(s_reinsert)
            assert (
                repo_reinsert.refresh_lock(lock_name=lock_name, holder_id="holder-B", ttl_seconds=60).success is False
            )
            assert repo_reinsert.get_lock_state(lock_name=lock_name, holder_id="holder-B").exists is False

        # 5. Seed a genuine RUNNING job, wait for a real heartbeat refresh, then quiesce & fence publication
        dist_lock = DistributedLock(
            session_factory=session_factory,
            lock_name=lock_name,
            ttl_seconds=30,
        )
        lease = dist_lock.acquire(max_retries=5, timeout_seconds=5.0)
        assert lease.fencing_token is not None

        initial_hb = datetime.now(UTC) - timedelta(seconds=5)
        with session_scope(session_factory) as s_job:
            s_job.add(
                RebuildJobORM(
                    job_id=hb_job_id,
                    execution_id="exec-hb-1",
                    tenant_id="tenant-obj6-pg",
                    requested_by="admin",
                    status=RebuildJobStatus.RUNNING,
                    active_worker_id=dist_lock.holder_id,
                    last_heartbeat_at=initial_hb,
                    created_at=initial_hb,
                    updated_at=initial_hb,
                )
            )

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
                job_id=hb_job_id,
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

        def _heartbeat_advanced() -> bool:
            with session_scope(session_factory) as s_poll:
                row = s_poll.get(RebuildJobORM, hb_job_id)
                if row is None or row.last_heartbeat_at is None:
                    return False
                hb_ts = row.last_heartbeat_at
                if hb_ts.tzinfo is None:
                    hb_ts = hb_ts.replace(tzinfo=UTC)
                return hb_ts > initial_hb

        _wait_until(_heartbeat_advanced, timeout=5.0, label="real heartbeat refresh in PostgreSQL")

        graph_admin._quiesce_heartbeat(  # pylint: disable=protected-access
            stop_event,
            started_event,
            stopped_event,
            timeout_seconds=5.0,
        )
        hb_thread.join(timeout=5.0)
        assert stopped_event.is_set()
        assert not hb_thread.is_alive()
        assert not lock_lost_event.is_set()

        with session_scope(session_factory) as s_pub:
            pub_repo = CoordinationLockRepository(s_pub)
            pub_state = pub_repo.get_lock_state(lock_name=lock_name, holder_id=dist_lock.holder_id)
            assert pub_state.exists is True
            assert pub_state.valid is True
            assert pub_state.fencing_token is not None
            assert pub_state.fencing_token > lease.fencing_token
            assert (
                pub_repo.renew_owned_lock(
                    lock_name=lock_name,
                    holder_id=dist_lock.holder_id,
                    ttl_seconds=30,
                    expected_fencing_token=pub_state.fencing_token,
                )
                is True
            )
            after_renew = pub_repo.get_lock_state(lock_name=lock_name, holder_id=dist_lock.holder_id)
            assert after_renew.valid is True
            assert after_renew.fencing_token is not None
            assert after_renew.fencing_token > pub_state.fencing_token
            renewed_token = after_renew.fencing_token

        # Expire lease externally; renew_owned_lock must fail closed
        with session_scope(session_factory) as s_exp:
            s_exp.execute(
                text("UPDATE distributed_locks SET expires_at = :past WHERE lock_name = :name"),
                {"past": datetime.now(UTC) - timedelta(seconds=5), "name": lock_name},
            )
        with session_scope(session_factory) as s_pub_expired:
            assert (
                CoordinationLockRepository(s_pub_expired).renew_owned_lock(
                    lock_name=lock_name,
                    holder_id=dist_lock.holder_id,
                    ttl_seconds=30,
                    expected_fencing_token=renewed_token,
                )
                is False
            )

        # Clean up lock and running job before RecoveryGate multi-CANCEL_REQUESTED test
        with session_scope(session_factory) as s_clean:
            s_clean.query(DistributedLockORM).filter(DistributedLockORM.lock_name == lock_name).delete()
            s_clean.query(RebuildJobORM).filter(RebuildJobORM.job_id == hb_job_id).delete()

        # 6a. MULTIPLE stranded CANCEL_REQUESTED jobs recover independently to CANCELLED
        stale_hb = datetime.now(UTC) - timedelta(seconds=600)
        with session_scope(session_factory) as s_seed:
            for jid, eid in ((job_id_stranded_1, "exec-s1"), (job_id_stranded_2, "exec-s2")):
                s_seed.add(
                    RebuildJobORM(
                        job_id=jid,
                        execution_id=eid,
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
            for jid in (job_id_stranded_1, job_id_stranded_2):
                recovered = s_check.get(RebuildJobORM, jid)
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
            s_teardown.query(RebuildJobORM).filter(
                RebuildJobORM.job_id.in_((hb_job_id, job_id_stranded_1, job_id_stranded_2, job_id_fresh))
            ).delete(synchronize_session=False)
        engine.dispose()
