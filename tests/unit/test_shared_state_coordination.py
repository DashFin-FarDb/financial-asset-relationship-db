"""Cross-replica shared state tests for idempotency fencing and webhook nonce replay (Objective 11)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest

from api import rate_limit as rate_limit_module
from api.idempotency import (
    IdempotencyConflictError,
    IdempotencyStore,
    fingerprint_request,
    rebuild_idempotency_store,
)
from api.routers import ingestion as ingestion_router_module
from api.shared_state import (
    InMemorySharedKeyValueBackend,
    RedisSharedKeyValueBackend,
    SharedStateConfigurationError,
    SharedStateUnavailableError,
    configure_runtime_shared_state,
    validate_shared_state_posture,
)
from src.ingestion.security import (
    NonceReplayCache,
    SignatureVerificationError,
    SignedPacketVerificationRequest,
    compute_packet_hmac_sha256,
    verify_hmac_envelope,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _restore_runtime_shared_state_backends() -> Iterator[None]:
    """Ensure runtime module singletons are cleanly restored after every test."""
    orig_rebuild = rebuild_idempotency_store._shared_backend
    orig_ingest = ingestion_router_module.ingestion_idempotency_store._shared_backend
    orig_replay = ingestion_router_module._shared_replay_cache._shared_backend
    orig_limiter = rate_limit_module.limiter
    yield
    rebuild_idempotency_store.set_shared_backend(orig_rebuild)
    ingestion_router_module.ingestion_idempotency_store.set_shared_backend(orig_ingest)
    ingestion_router_module._shared_replay_cache.set_shared_backend(orig_replay)
    rate_limit_module.limiter = orig_limiter


def test_shared_idempotency_enforces_fencing_and_replay_across_replicas() -> None:
    """Two replicas sharing one backend enforce in-flight exclusion, fencing, and cross-replica replay."""
    backend = InMemorySharedKeyValueBackend()
    replica_a = IdempotencyStore(ttl_seconds=60.0, shared_backend=backend, namespace="rebuild")
    replica_b = IdempotencyStore(ttl_seconds=60.0, shared_backend=backend, namespace="rebuild")
    assert replica_a.is_shared and replica_b.is_shared

    fp = fingerprint_request("/api/graph/rebuild", "False")
    wrong_fp = fingerprint_request("/api/graph/rebuild", "True")

    res_a = replica_a.begin_reservation(scope="rebuild", actor="tenant-a:admin", key="req-shared-1", fingerprint=fp)
    assert res_a.is_replay is False and res_a.reservation_id is not None
    assert res_a.reservation_id.startswith(f"res-{os.getpid()}-")

    # Replica B sees live reservation from Replica A -> 409 conflict.
    with pytest.raises(IdempotencyConflictError, match="already in progress"):
        replica_b.begin_reservation(scope="rebuild", actor="tenant-a:admin", key="req-shared-1", fingerprint=fp)

    # Stale/wrong token or fingerprint from Replica B cannot mutate Replica A's reservation.
    assert (
        replica_b.complete(
            scope="rebuild",
            actor="tenant-a:admin",
            key="req-shared-1",
            fingerprint=fp,
            response={"job": "forged"},
            reservation_id="res-wrong",
        )
        is False
    )
    assert (
        replica_b.complete(
            scope="rebuild",
            actor="tenant-a:admin",
            key="req-shared-1",
            fingerprint=wrong_fp,
            response={"job": "wrong-fp"},
            reservation_id=res_a.reservation_id,
        )
        is False
    )
    assert (
        replica_b.abort(scope="rebuild", actor="tenant-a:admin", key="req-shared-1", reservation_id="res-wrong")
        is False
    )

    # Replica A completes -> Replica B replays exact response.
    assert (
        replica_a.complete(
            scope="rebuild",
            actor="tenant-a:admin",
            key="req-shared-1",
            fingerprint=fp,
            response={"job": "real-1"},
            reservation_id=res_a.reservation_id,
        )
        is True
    )
    replay_b = replica_b.begin_reservation(scope="rebuild", actor="tenant-a:admin", key="req-shared-1", fingerprint=fp)
    assert replay_b.is_replay is True
    assert replay_b.response == {"job": "real-1"}


def test_shared_namespace_isolation_and_process_loss_recovery() -> None:
    """Distinct namespaces never collide and orphaned reservations recover safely after lease expiry."""
    now = [100.0]
    backend = InMemorySharedKeyValueBackend(monotonic_clock=lambda: now[0])
    rebuild_store = IdempotencyStore(
        ttl_seconds=5.0,
        in_progress_lease_seconds=30.0,
        shared_backend=backend,
        namespace="rebuild",
    )
    ingest_store = IdempotencyStore(
        ttl_seconds=5.0,
        in_progress_lease_seconds=30.0,
        shared_backend=backend,
        namespace="ingestion",
    )

    fp = fingerprint_request("shared-key")
    res_rebuild = rebuild_store.begin_reservation(scope="s", actor="a", key="k1", fingerprint=fp)
    # Same (scope, actor, key) in a different namespace must not collide.
    res_ingest = ingest_store.begin_reservation(scope="s", actor="a", key="k1", fingerprint=fp)
    assert res_rebuild.reservation_id != res_ingest.reservation_id

    # Advance past completed TTL (5s) but still within in-progress lease (30s): live reservation MUST NOT be evicted.
    now[0] += 10.0
    with pytest.raises(IdempotencyConflictError, match="already in progress"):
        rebuild_store.begin_reservation(scope="s", actor="a", key="k1", fingerprint=fp)

    # Simulate process loss: advance past the bounded in-progress lease (30s).
    now[0] += 25.0
    recovered = rebuild_store.begin_reservation(scope="s", actor="a", key="k1", fingerprint=fp)
    assert recovered.is_replay is False
    assert recovered.reservation_id is not None
    assert recovered.reservation_id != res_rebuild.reservation_id

    # Resurrected stale worker with old reservation_id is fenced out by CAS.
    assert (
        rebuild_store.complete(
            scope="s",
            actor="a",
            key="k1",
            fingerprint=fp,
            response={"stale": True},
            reservation_id=res_rebuild.reservation_id or "",
        )
        is False
    )
    assert (
        rebuild_store.complete(
            scope="s",
            actor="a",
            key="k1",
            fingerprint=fp,
            response={"recovered": True},
            reservation_id=recovered.reservation_id,
        )
        is True
    )


def test_shared_nonce_replay_cache_denies_cross_replica_and_concurrent_replay() -> None:
    """Two replicas sharing one backend admit a signed webhook nonce once across both reserve() and check_and_record()."""
    backend = InMemorySharedKeyValueBackend()
    cache_a = NonceReplayCache(ttl_seconds=120.0, shared_backend=backend, namespace="webhook_replay")
    cache_b = NonceReplayCache(ttl_seconds=120.0, shared_backend=backend, namespace="webhook_replay")
    assert cache_a.is_shared and cache_b.is_shared

    secret = "cross-replica-webhook-secret-0123456789abcdef012345"
    payload = b'[{"subj":"AAPL_BOND_2030","issr":"AAPL","pred":"bond_issuer"}]'
    ts = int(time.time())
    nonce = "cross-replica-nonce-001"
    sig = compute_packet_hmac_sha256(secret, timestamp=ts, nonce=nonce, payload_bytes=payload)

    barrier = threading.Barrier(6)

    def _attempt(idx: int) -> str:
        barrier.wait(timeout=5.0)
        cache = cache_a if idx % 2 == 0 else cache_b
        try:
            verify_hmac_envelope(
                SignedPacketVerificationRequest(
                    source_id="bloomberg_wh",
                    signature_header=f"sha256={sig}",
                    timestamp_raw=str(ts),
                    nonce=nonce,
                    payload_bytes=payload,
                    secrets_by_id={"bloomberg_wh": secret},
                    replay_cache=cache,
                )
            )
            return "admitted"
        except SignatureVerificationError as exc:
            return exc.reason_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_attempt, range(6)))

    assert results.count("admitted") == 1
    assert results.count("packet_nonce_replayed") == 5

    # Shared reserve() also enforces cross-replica exclusion and releases on uncommitted exit.
    with cache_a.reserve("src-r", "nonce-r-1") as commit_a:
        assert commit_a is not None
        with cache_b.reserve("src-r", "nonce-r-1") as commit_b:
            assert commit_b is None
        commit_a()
    with cache_b.reserve("src-r", "nonce-r-1") as commit_after:
        assert commit_after is None


def test_runtime_wiring_injects_shared_backend_and_fails_closed_when_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """configure_runtime_shared_state injects Redis into all stores and fails closed when missing under required mode."""
    for env_var in (
        "REQUIRE_SHARED_STATE",
        "REQUIRE_SHARED_RATE_LIMIT_STORE",
        "SHARED_STATE_REDIS_URL",
        "RATE_LIMIT_STORAGE_URI",
        "UPSTASH_REDIS_URL",
        "REDIS_URL",
    ):
        monkeypatch.delenv(env_var, raising=False)

    # Required-shared mode with no Redis URL must fail closed (never silently fall back to memory).
    monkeypatch.setenv("REQUIRE_SHARED_STATE", "true")
    with pytest.raises(SharedStateConfigurationError):
        configure_runtime_shared_state()

    # With a Redis URL configured, all live runtime boundaries receive the shared backend.
    monkeypatch.setenv("SHARED_STATE_REDIS_URL", "redis://127.0.0.1:6399/0")
    backend = configure_runtime_shared_state(verify_connectivity=False)
    assert isinstance(backend, RedisSharedKeyValueBackend)
    assert rebuild_idempotency_store.is_shared is True
    assert ingestion_router_module.ingestion_idempotency_store.is_shared is True
    assert ingestion_router_module._shared_replay_cache.is_shared is True
    assert rate_limit_module.classify_rate_limit_backend() == "redis"


def test_shared_state_backend_outage_and_posture_check_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Backend outages and process-local stores under REQUIRE_SHARED_STATE=true both fail closed."""

    class _OutageBackend:
        def get(self, key: str) -> str | None:
            raise SharedStateUnavailableError("redis down")

        def set_if_absent(self, key: str, value: str, *, ttl_seconds: float | None = None) -> bool:
            raise SharedStateUnavailableError("redis down")

        def compare_and_swap(
            self, key: str, *, expected: str, new_value: str, ttl_seconds: float | None = None
        ) -> bool:
            raise SharedStateUnavailableError("redis down")

        def compare_and_delete(self, key: str, *, expected: str) -> bool:
            raise SharedStateUnavailableError("redis down")

    outage_store = IdempotencyStore(shared_backend=_OutageBackend())
    with pytest.raises(SharedStateUnavailableError):
        outage_store.begin_reservation(scope="rebuild", actor="a", key="k1", fingerprint="fp1")

    outage_cache = NonceReplayCache(shared_backend=_OutageBackend())
    with pytest.raises(SignatureVerificationError) as exc:
        outage_cache.check_and_record("src1", "nonce-outage-1")
    assert exc.value.reason_code == "replay_backend_unavailable"

    with pytest.raises(SignatureVerificationError) as reserve_exc:
        with outage_cache.reserve("src1", "nonce-outage-2"):
            pass
    assert reserve_exc.value.reason_code == "replay_backend_unavailable"

    monkeypatch.setenv("REQUIRE_SHARED_STATE", "true")
    with pytest.raises(SharedStateConfigurationError):
        validate_shared_state_posture(idempotency_shared=False, replay_cache_shared=True, rate_limiter_shared=True)
    with pytest.raises(SharedStateConfigurationError):
        validate_shared_state_posture(idempotency_shared=True, replay_cache_shared=False, rate_limiter_shared=True)
    with pytest.raises(SharedStateConfigurationError):
        validate_shared_state_posture(idempotency_shared=True, replay_cache_shared=True, rate_limiter_shared=False)
    validate_shared_state_posture(idempotency_shared=True, replay_cache_shared=True, rate_limiter_shared=True)


def test_real_disposable_redis_multiprocess_coordination_and_fail_closed() -> None:
    """Opt-in real disposable Redis test using independent OS processes for fencing, replay, recovery, and outage."""
    redis_url = os.getenv("FARDB_OBJ11_DISPOSABLE_REDIS_URL", "").strip()
    opt_in = os.getenv("FARDB_OBJ11_DISPOSABLE_REDIS_OPT_IN", "").strip().lower() in {"1", "true", "yes"}
    if not (redis_url and opt_in):
        pytest.skip(
            "Set FARDB_OBJ11_DISPOSABLE_REDIS_URL and FARDB_OBJ11_DISPOSABLE_REDIS_OPT_IN=1 for real Redis test"
        )

    worker_script = """
import json, os, sys
from api.shared_state import RedisSharedKeyValueBackend
from api.idempotency import IdempotencyStore, IdempotencyConflictError
from src.ingestion.security import NonceReplayCache

action, url, prefix = sys.argv[1], sys.argv[2], sys.argv[3]
backend = RedisSharedKeyValueBackend(url, key_prefix=prefix)
store = IdempotencyStore(
    ttl_seconds=30.0,
    in_progress_lease_seconds=2.5,
    shared_backend=backend,
    namespace="rebuild",
)
cache = NonceReplayCache(ttl_seconds=30.0, shared_backend=backend, namespace="webhook_replay")
if action == "begin":
    r = store.begin_reservation(scope="s", actor="a", key="k-mp", fingerprint="fp1")
    print(json.dumps({"pid": os.getpid(), "is_replay": r.is_replay, "reservation_id": r.reservation_id, "response": r.response}))
elif action == "begin_conflict":
    try:
        store.begin_reservation(scope="s", actor="a", key="k-mp", fingerprint="fp1")
        print(json.dumps({"conflict": False}))
    except IdempotencyConflictError:
        print(json.dumps({"conflict": True}))
elif action == "complete":
    res_id, label = sys.argv[4], sys.argv[5]
    ok = store.complete(scope="s", actor="a", key="k-mp", fingerprint="fp1", response={"by": label}, reservation_id=res_id)
    print(json.dumps({"completed": ok}))
elif action == "nonce":
    ok = cache.check_and_record("wh-src", "nonce-mp-1")
    print(json.dumps({"admitted": ok}))
"""

    prefix = f"fardb:obj11:mp:{os.getpid()}:{int(time.time() * 1000)}:"

    def _run_proc(*args: str) -> dict[str, object]:
        out = subprocess.check_output([sys.executable, "-c", worker_script, *args], text=True, timeout=10)
        return json.loads(out.strip())

    # 1. Independent Process A acquires live reservation (and exits without completing -> simulates process loss later).
    proc_a = _run_proc("begin", redis_url, prefix)
    assert proc_a["is_replay"] is False
    res_a = str(proc_a["reservation_id"])
    assert res_a.startswith(f"res-{proc_a['pid']}-")

    # 2. Independent Process B immediately conflicts on live reservation and cannot complete with forged token.
    proc_b_conflict = _run_proc("begin_conflict", redis_url, prefix)
    assert proc_b_conflict["conflict"] is True
    proc_b_forged = _run_proc("complete", redis_url, prefix, "res-forged-0", "forger")
    assert proc_b_forged["completed"] is False

    # 3. After bounded lease expiry (2.5s), independent Process C recovers safely with a new PID+UUID reservation ID.
    time.sleep(2.7)
    proc_c = _run_proc("begin", redis_url, prefix)
    assert proc_c["is_replay"] is False
    res_c = str(proc_c["reservation_id"])
    assert res_c != res_a
    assert proc_c["pid"] != proc_a["pid"]

    # 4. Resurrected stale Process A token is fenced out by Redis Lua CAS; Process C completes and Process D replays.
    proc_a_stale = _run_proc("complete", redis_url, prefix, res_a, "stale-a")
    assert proc_a_stale["completed"] is False
    proc_c_done = _run_proc("complete", redis_url, prefix, res_c, "proc-c")
    assert proc_c_done["completed"] is True
    proc_d_replay = _run_proc("begin", redis_url, prefix)
    assert proc_d_replay["is_replay"] is True
    assert proc_d_replay["response"] == {"by": "proc-c"}

    # 5. Cross-process webhook nonce replay denial on real Redis.
    nonce_1 = _run_proc("nonce", redis_url, prefix)
    nonce_2 = _run_proc("nonce", redis_url, prefix)
    assert nonce_1["admitted"] is True
    assert nonce_2["admitted"] is False

    # 6. Outage against unreachable Redis port fails closed.
    down_backend = RedisSharedKeyValueBackend("redis://127.0.0.1:1/0", socket_timeout=0.3)
    with pytest.raises(SharedStateUnavailableError):
        down_backend.ping()
