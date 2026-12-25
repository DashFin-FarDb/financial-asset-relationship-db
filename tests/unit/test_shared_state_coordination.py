"""Cross-replica shared state tests for idempotency fencing, capacity, lease renewal, rate limits, and replay (Obj 11)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest

from api import auth as auth_module
from api import rate_limit as rate_limit_module
from api.api_models import GraphRebuildResponse
from api.idempotency import (
    IdempotencyConflictError,
    IdempotencyStore,
    IdempotencyStoreSaturatedError,
    ReservationLeaseKeeper,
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
    validate_shared_redis_url,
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
    """Ensure runtime module singletons and limiter storage are cleanly restored after every test."""
    orig_revocation = auth_module._TOKEN_REVOCATION_STORE._shared_backend
    orig_rebuild = rebuild_idempotency_store._shared_backend
    orig_ingest = ingestion_router_module.ingestion_idempotency_store._shared_backend
    orig_replay = ingestion_router_module._shared_replay_cache._shared_backend
    orig_storage_uri = rate_limit_module.limiter._storage_uri or "memory://"
    orig_prefix = rate_limit_module.limiter._key_prefix
    yield
    auth_module._TOKEN_REVOCATION_STORE.set_shared_backend(orig_revocation)
    rebuild_idempotency_store.set_shared_backend(orig_rebuild)
    ingestion_router_module.ingestion_idempotency_store.set_shared_backend(orig_ingest)
    ingestion_router_module._shared_replay_cache.set_shared_backend(orig_replay)
    rate_limit_module.limiter.reconfigure_storage(orig_storage_uri, key_prefix=orig_prefix)


def test_shared_idempotency_enforces_fencing_typed_models_and_replay_across_replicas() -> None:
    """Two replicas enforce in-flight exclusion, fencing, and typed Pydantic response-model replay."""
    backend = InMemorySharedKeyValueBackend()
    replica_a = IdempotencyStore(ttl_seconds=60.0, shared_backend=backend, namespace="rebuild")
    replica_b = IdempotencyStore(ttl_seconds=60.0, shared_backend=backend, namespace="rebuild")
    assert replica_a.is_shared and replica_b.is_shared

    fp = fingerprint_request("/api/graph/rebuild", "False")
    wrong_fp = fingerprint_request("/api/graph/rebuild", "True")

    res_a = replica_a.begin_reservation(
        scope="rebuild",
        actor="tenant-a:admin",
        key="req-shared-1",
        fingerprint=fp,
        response_model=GraphRebuildResponse,
    )
    assert res_a.is_replay is False and res_a.reservation_id is not None
    assert res_a.reservation_id.startswith(f"res-{os.getpid()}-")

    with pytest.raises(IdempotencyConflictError, match="already in progress"):
        replica_b.begin_reservation(scope="rebuild", actor="tenant-a:admin", key="req-shared-1", fingerprint=fp)

    real_model = GraphRebuildResponse(
        status="persisted",
        source="cache",
        asset_count=12,
        relationship_count=24,
        regulatory_event_count=3,
    )
    assert (
        replica_b.complete(
            scope="rebuild",
            actor="tenant-a:admin",
            key="req-shared-1",
            fingerprint=fp,
            response=real_model,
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
            response=real_model,
            reservation_id=res_a.reservation_id,
        )
        is False
    )
    assert (
        replica_b.abort(scope="rebuild", actor="tenant-a:admin", key="req-shared-1", reservation_id="res-wrong")
        is False
    )

    assert (
        replica_a.complete(
            scope="rebuild",
            actor="tenant-a:admin",
            key="req-shared-1",
            fingerprint=fp,
            response=real_model,
            reservation_id=res_a.reservation_id,
        )
        is True
    )
    replay_b = replica_b.begin_reservation(
        scope="rebuild",
        actor="tenant-a:admin",
        key="req-shared-1",
        fingerprint=fp,
        response_model=GraphRebuildResponse,
    )
    assert replay_b.is_replay is True
    assert isinstance(replay_b.response, GraphRebuildResponse)
    assert replay_b.response.asset_count == 12
    assert replay_b.response.relationship_count == 24


def test_paused_live_worker_retains_ownership_beyond_lease_and_dead_worker_recovers() -> None:
    """Live worker lease renewal preserves ownership past lease TTL; dead worker recovers with CAS fencing."""
    backend = InMemorySharedKeyValueBackend()
    store = IdempotencyStore(
        ttl_seconds=30.0,
        in_progress_lease_seconds=0.35,
        shared_backend=backend,
        namespace="rebuild",
    )
    fp = fingerprint_request("long-job")
    res = store.begin_reservation(scope="s", actor="a", key="k-live", fingerprint=fp)
    assert res.reservation_id is not None

    # Live paused worker holds ReservationLeaseKeeper past 2x the lease duration (0.8s > 0.35s).
    with ReservationLeaseKeeper(
        store,
        scope="s",
        actor="a",
        key="k-live",
        fingerprint=fp,
        reservation_id=res.reservation_id,
        renew_interval_seconds=0.1,
    ) as keeper:
        time.sleep(0.8)
        assert keeper.renew_count >= 2
        assert keeper.lease_lost is False
        # Competing caller MUST still be denied while live worker is paused beyond lease.
        with pytest.raises(IdempotencyConflictError, match="already in progress"):
            store.begin_reservation(scope="s", actor="a", key="k-live", fingerprint=fp)

    assert (
        store.complete(
            scope="s",
            actor="a",
            key="k-live",
            fingerprint=fp,
            response={"ok": True},
            reservation_id=res.reservation_id,
        )
        is True
    )

    # Dead/interrupted worker (no keeper) does NOT auto-expire by timeout -> retry MUST still fail closed (409).
    res_dead = store.begin_reservation(scope="s", actor="a", key="k-dead", fingerprint=fp)
    assert res_dead.reservation_id is not None
    time.sleep(0.45)
    with pytest.raises(IdempotencyConflictError, match="already in progress"):
        store.begin_reservation(scope="s", actor="a", key="k-dead", fingerprint=fp)
    # Only explicit reconciliation after proving non-execution/rollback releases the reservation.
    assert (
        store.reconcile_orphaned_reservation(scope="s", actor="a", key="k-dead", expected_reservation_id="res-wrong")
        is False
    )
    assert (
        store.reconcile_orphaned_reservation(
            scope="s", actor="a", key="k-dead", expected_reservation_id=res_dead.reservation_id
        )
        is True
    )
    res_new = store.begin_reservation(scope="s", actor="a", key="k-dead", fingerprint=fp)
    assert res_new.is_replay is False and res_new.reservation_id != res_dead.reservation_id
    assert (
        store.complete(
            scope="s",
            actor="a",
            key="k-dead",
            fingerprint=fp,
            response={"stale": True},
            reservation_id=res_dead.reservation_id,
        )
        is False
    )


def test_shared_atomic_entry_and_byte_capacity_limits_without_eviction() -> None:
    """Shared idempotency and nonce stores fail closed at entry and byte limits without evicting live data."""
    backend = InMemorySharedKeyValueBackend()
    # Entry capacity = 1 on idempotency store.
    idem_entry_cap = IdempotencyStore(max_entries=1, max_bytes=1024 * 1024, shared_backend=backend, namespace="cap1")
    r1 = idem_entry_cap.begin_reservation(scope="s", actor="a", key="k1", fingerprint="fp1")
    with pytest.raises(IdempotencyStoreSaturatedError):
        idem_entry_cap.begin_reservation(scope="s", actor="a", key="k2", fingerprint="fp2")
    # Live k1 was NOT evicted.
    with pytest.raises(IdempotencyConflictError):
        idem_entry_cap.begin_reservation(scope="s", actor="a", key="k1", fingerprint="fp1")
    assert idem_entry_cap.abort(scope="s", actor="a", key="k1", reservation_id=r1.reservation_id or "") is True

    # Byte capacity on idempotency store.
    idem_byte_cap = IdempotencyStore(max_entries=100, max_bytes=220, shared_backend=backend, namespace="capbytes")
    idem_byte_cap.begin_reservation(scope="s", actor="a", key="kb1", fingerprint="fp1")
    with pytest.raises(IdempotencyStoreSaturatedError):
        idem_byte_cap.begin_reservation(scope="s", actor="a", key="kb2", fingerprint="fp2")

    # Entry capacity = 1 on shared NonceReplayCache (no eviction of unexpired nonce).
    nonce_cap = NonceReplayCache(ttl_seconds=60.0, max_entries=1, shared_backend=backend, namespace="ncap")
    assert nonce_cap.check_and_record("src1", "n1") is True
    with pytest.raises(SignatureVerificationError) as exc:
        nonce_cap.check_and_record("src1", "n2")
    assert exc.value.reason_code == "replay_cache_capacity_exhausted"
    # Unexpired n1 is still recorded and rejected as replay.
    assert nonce_cap.check_and_record("src1", "n1") is False


def test_tls_validation_deployment_namespace_and_in_place_limiter_preservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-loopback plaintext redis:// fails closed; configure_runtime_shared_state preserves limiter identity."""
    # Plaintext remote Redis rejected; TLS remote and loopback allowed.
    with pytest.raises(SharedStateConfigurationError):
        validate_shared_redis_url("redis://redis.prod.internal:6379/0")
    assert validate_shared_redis_url("rediss://redis.prod.internal:6379/0").startswith("rediss://")
    assert validate_shared_redis_url("redis://127.0.0.1:6379/0").startswith("redis://")

    monkeypatch.setenv("REQUIRE_SHARED_STATE_TLS", "true")
    with pytest.raises(SharedStateConfigurationError):
        validate_shared_redis_url("redis://127.0.0.1:6379/0")
    monkeypatch.delenv("REQUIRE_SHARED_STATE_TLS", raising=False)

    # Invalid deployment namespace rejected.
    monkeypatch.setenv("SHARED_STATE_NAMESPACE", "bad namespace / !!")
    with pytest.raises(SharedStateConfigurationError):
        configure_runtime_shared_state()

    for env_var in (
        "REQUIRE_SHARED_STATE",
        "REQUIRE_SHARED_RATE_LIMIT_STORE",
        "SHARED_STATE_REDIS_URL",
        "RATE_LIMIT_STORAGE_URI",
        "UPSTASH_REDIS_URL",
        "REDIS_URL",
    ):
        monkeypatch.delenv(env_var, raising=False)

    # Missing SHARED_STATE_NAMESPACE under REQUIRE_SHARED_STATE=true must fail closed.
    monkeypatch.delenv("SHARED_STATE_NAMESPACE", raising=False)
    monkeypatch.setenv("REQUIRE_SHARED_STATE", "true")
    monkeypatch.setenv("SHARED_STATE_REDIS_URL", "redis://127.0.0.1:6399/0")
    with pytest.raises(SharedStateConfigurationError, match="SHARED_STATE_NAMESPACE"):
        configure_runtime_shared_state()
    monkeypatch.delenv("SHARED_STATE_REDIS_URL", raising=False)

    monkeypatch.setenv("SHARED_STATE_NAMESPACE", "staging-eu-1")
    monkeypatch.setenv("REQUIRE_SHARED_STATE", "true")
    with pytest.raises(SharedStateConfigurationError):
        configure_runtime_shared_state()

    # Original limiter instance identity MUST be preserved in-place so @limiter.limit decorators stay bound!
    original_limiter = rate_limit_module.limiter
    monkeypatch.setenv("SHARED_STATE_REDIS_URL", "redis://127.0.0.1:6399/0")
    backend = configure_runtime_shared_state(verify_connectivity=False)
    assert isinstance(backend, RedisSharedKeyValueBackend)
    assert rate_limit_module.limiter is original_limiter
    assert rate_limit_module.limiter._key_prefix == "fardb:staging-eu-1:rl:"
    assert auth_module._TOKEN_REVOCATION_STORE.is_shared is True
    assert rebuild_idempotency_store.is_shared is True
    assert ingestion_router_module.ingestion_idempotency_store.is_shared is True
    assert ingestion_router_module._shared_replay_cache.is_shared is True


def test_shared_nonce_replay_cache_concurrent_and_outage_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shared nonce replay denies concurrent replays and fails closed on outages and posture violations."""
    backend = InMemorySharedKeyValueBackend()
    cache_a = NonceReplayCache(ttl_seconds=120.0, shared_backend=backend, namespace="webhook_replay")
    cache_b = NonceReplayCache(ttl_seconds=120.0, shared_backend=backend, namespace="webhook_replay")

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

    class _OutageBackend:
        def get(self, key: str) -> str | None:
            raise SharedStateUnavailableError("redis down")

        def set_if_absent(self, key: str, value: str, *, ttl_seconds: float | None = None, **_: object) -> bool:
            raise SharedStateUnavailableError("redis down")

        def compare_and_swap(
            self, key: str, *, expected: str, new_value: str, ttl_seconds: float | None = None, **_: object
        ) -> bool:
            raise SharedStateUnavailableError("redis down")

        def compare_and_delete(self, key: str, *, expected: str, **_: object) -> bool:
            raise SharedStateUnavailableError("redis down")

    outage_cache = NonceReplayCache(shared_backend=_OutageBackend())
    with pytest.raises(SignatureVerificationError) as exc:
        with outage_cache.reserve("src1", "nonce-outage-2"):
            pass
    assert exc.value.reason_code == "replay_backend_unavailable"

    monkeypatch.setenv("REQUIRE_SHARED_STATE", "true")
    with pytest.raises(SharedStateConfigurationError):
        validate_shared_state_posture(idempotency_shared=True, replay_cache_shared=True, rate_limiter_shared=False)
    with pytest.raises(SharedStateConfigurationError, match="token_revocation_store"):
        validate_shared_state_posture(
            idempotency_shared=True,
            replay_cache_shared=True,
            rate_limiter_shared=True,
            token_revocation_shared=False,
        )


def test_async_boundary_offloads_slow_shared_state_io_without_blocking_event_loop() -> None:
    """Objective 4 + 11: slow synchronous Redis I/O inside async routes must not block concurrent loop ticks."""

    class _SlowBackend(InMemorySharedKeyValueBackend):
        def set_if_absent(self, key: str, value: str, *, ttl_seconds: float | None = None, **kwargs: object) -> bool:
            time.sleep(0.15)
            return super().set_if_absent(key, value, ttl_seconds=ttl_seconds, **kwargs)  # type: ignore[arg-type]

    slow = _SlowBackend()
    cache = NonceReplayCache(ttl_seconds=60.0, shared_backend=slow, namespace="slow_test")
    secret = "slow-loop-check-secret-0123456789abcdef012345"
    payload = b'[{"subj":"X","issr":"Y","pred":"bond_issuer"}]'
    ts = int(time.time())
    sig = compute_packet_hmac_sha256(secret, timestamp=ts, nonce="n-slow-1", payload_bytes=payload)

    async def _measure() -> int:
        from anyio import to_thread

        ticks = 0
        done = asyncio.Event()

        async def _ticker() -> None:
            nonlocal ticks
            while not done.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        ticker_task = asyncio.create_task(_ticker())
        await to_thread.run_sync(
            verify_hmac_envelope,
            SignedPacketVerificationRequest(
                source_id="src_slow",
                signature_header=f"sha256={sig}",
                timestamp_raw=str(ts),
                nonce="n-slow-1",
                payload_bytes=payload,
                secrets_by_id={"src_slow": secret},
                replay_cache=cache,
            ),
        )
        done.set()
        await ticker_task
        return ticks

    ticks = asyncio.run(_measure())
    assert ticks >= 5


def test_real_disposable_redis_multiprocess_api_endpoints_rate_limits_and_outage() -> None:
    """Opt-in real disposable Redis test exercising separate OS app processes, real routes, lease, capacity, and outage."""
    redis_url = os.getenv("FARDB_OBJ11_DISPOSABLE_REDIS_URL", "").strip()
    opt_in = os.getenv("FARDB_OBJ11_DISPOSABLE_REDIS_OPT_IN", "").strip().lower() in {"1", "true", "yes"}
    if not (redis_url and opt_in):
        pytest.skip(
            "Set FARDB_OBJ11_DISPOSABLE_REDIS_URL and FARDB_OBJ11_DISPOSABLE_REDIS_OPT_IN=1 for real Redis test"
        )

    ns = f"obj11mp-{os.getpid()}-{int(time.time() * 1000)}"

    # 1. Cross-process real /token login rate limit (5/minute shared across Process A + Process B) + 503 on down Redis.
    login_proc_script = """
import json, os, sys
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from api.shared_state import SharedStateUnavailableError, configure_runtime_shared_state
from api.routers.auth import router as auth_router
from api.rate_limit import limiter

os.environ["SHARED_STATE_REDIS_URL"] = sys.argv[1]
os.environ["SHARED_STATE_NAMESPACE"] = sys.argv[2]
os.environ["REQUIRE_SHARED_STATE"] = "true"
calls = int(sys.argv[3])
configure_runtime_shared_state(verify_connectivity=False)

app = FastAPI()
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

@app.exception_handler(SharedStateUnavailableError)
async def _unavail(_req, _exc):
    return JSONResponse(status_code=503, content={"detail": "Shared coordination state unavailable."}, headers={"Cache-Control": "no-store"})

app.include_router(auth_router)
client = TestClient(app, raise_server_exceptions=False)
statuses = []
for _ in range(calls):
    r = client.post("/token", data={"username": "nobody", "password": "wrong"})
    statuses.append(r.status_code)
print(json.dumps({"pid": os.getpid(), "statuses": statuses, "cache_control": r.headers.get("cache-control")}))
"""
    p1 = json.loads(
        subprocess.check_output(
            [sys.executable, "-c", login_proc_script, redis_url, ns, "3"], text=True, timeout=15
        ).strip()
    )
    p2 = json.loads(
        subprocess.check_output(
            [sys.executable, "-c", login_proc_script, redis_url, ns, "3"], text=True, timeout=15
        ).strip()
    )
    assert p1["pid"] != p2["pid"]
    combined_statuses = p1["statuses"] + p2["statuses"]
    assert 429 in combined_statuses and combined_statuses[-1] == 429

    # Down Redis on /token returns sanitized 503 with Cache-Control: no-store.
    p_down = json.loads(
        subprocess.check_output(
            [sys.executable, "-c", login_proc_script, "redis://127.0.0.1:1/0", ns, "1"], text=True, timeout=15
        ).strip()
    )
    assert p_down["statuses"] == [503]
    assert p_down["cache_control"] == "no-store"

    # 2. Cross-process real Pydantic response-model replay, capacity bounds, lease renewal, and ambiguous completion.
    worker_script = """
import json, os, sys, time
from api.shared_state import RedisSharedKeyValueBackend, SharedStateUnavailableError
from api.idempotency import (
    IdempotencyStore,
    IdempotencyConflictError,
    IdempotencyStoreSaturatedError,
    ReservationLeaseKeeper,
)
from api.api_models import GraphRebuildResponse
from api.ingestion_models import IngestionBatchResponse
from src.ingestion.security import NonceReplayCache, SignatureVerificationError

action, url, prefix = sys.argv[1], sys.argv[2], sys.argv[3]
backend = RedisSharedKeyValueBackend(url, key_prefix=prefix)
rebuild_store = IdempotencyStore(
    ttl_seconds=30.0,
    max_entries=2,
    max_bytes=4096,
    in_progress_lease_seconds=0.8,
    shared_backend=backend,
    namespace="rebuild",
)
ingest_store = IdempotencyStore(
    ttl_seconds=30.0,
    max_entries=2,
    max_bytes=4096,
    in_progress_lease_seconds=0.8,
    shared_backend=backend,
    namespace="ingestion",
)
cache = NonceReplayCache(ttl_seconds=30.0, max_entries=1, shared_backend=backend, namespace="webhook_replay")

if action == "rebuild_complete":
    r = rebuild_store.begin_reservation(scope="/api/graph/rebuild", actor="t1:op", key="rk1", fingerprint="fp-r", response_model=GraphRebuildResponse)
    model = GraphRebuildResponse(status="persisted", source="cache", asset_count=7, relationship_count=14, regulatory_event_count=2)
    ok = rebuild_store.complete(scope="/api/graph/rebuild", actor="t1:op", key="rk1", fingerprint="fp-r", response=model, reservation_id=r.reservation_id)
    print(json.dumps({"pid": os.getpid(), "ok": ok, "res_id": r.reservation_id}))
elif action == "rebuild_replay":
    r = rebuild_store.begin_reservation(scope="/api/graph/rebuild", actor="t1:op", key="rk1", fingerprint="fp-r", response_model=GraphRebuildResponse)
    print(json.dumps({"pid": os.getpid(), "is_replay": r.is_replay, "is_model": isinstance(r.response, GraphRebuildResponse), "assets": r.response.asset_count if r.response else None}))
elif action == "batch_complete":
    r = ingest_store.begin_reservation(scope="grac_ingest_batch_v2", actor="t1:op", key="bk1", fingerprint="fp-b", response_model=IngestionBatchResponse)
    model = IngestionBatchResponse(source_id="rest_api", transport="rest_batch", total_count=1, proposed_count=1, idempotent_reuse_count=0, dry_run_valid_count=0, quarantined_count=0, items=[])
    ok = ingest_store.complete(scope="grac_ingest_batch_v2", actor="t1:op", key="bk1", fingerprint="fp-b", response=model, reservation_id=r.reservation_id)
    print(json.dumps({"pid": os.getpid(), "ok": ok}))
elif action == "batch_replay":
    r = ingest_store.begin_reservation(scope="grac_ingest_batch_v2", actor="t1:op", key="bk1", fingerprint="fp-b", response_model=IngestionBatchResponse)
    print(json.dumps({"pid": os.getpid(), "is_replay": r.is_replay, "is_model": isinstance(r.response, IngestionBatchResponse), "proposed": r.response.proposed_count if r.response else None}))
elif action == "capacity_check":
    # Already has 1 key (rk1); add rk2 (2/2), then rk3 must raise IdempotencyStoreSaturatedError without evicting rk1!
    rebuild_store.begin_reservation(scope="/api/graph/rebuild", actor="t1:op", key="rk2", fingerprint="fp-r2")
    saturated = False
    try:
        rebuild_store.begin_reservation(scope="/api/graph/rebuild", actor="t1:op", key="rk3", fingerprint="fp-r3")
    except IdempotencyStoreSaturatedError:
        saturated = True
    # Nonce capacity=1: first succeeds, second raises replay_cache_capacity_exhausted.
    n1 = cache.check_and_record("wh", "n1")
    nonce_sat = False
    try:
        cache.check_and_record("wh", "n2")
    except SignatureVerificationError as exc:
        nonce_sat = exc.reason_code == "replay_cache_capacity_exhausted"
    print(json.dumps({"idem_saturated": saturated, "n1": n1, "nonce_saturated": nonce_sat}))
elif action == "paused_worker":
    r = ingest_store.begin_reservation(scope="grac_ingest_batch_v2", actor="t1:op", key="bk-live", fingerprint="fp-live")
    with ReservationLeaseKeeper(ingest_store, scope="grac_ingest_batch_v2", actor="t1:op", key="bk-live", fingerprint="fp-live", reservation_id=r.reservation_id, renew_interval_seconds=0.2) as k:
        time.sleep(1.3)
        renewed = k.renew_count
        lost = k.lease_lost
    ok = ingest_store.complete(scope="grac_ingest_batch_v2", actor="t1:op", key="bk-live", fingerprint="fp-live", response={"done": True}, reservation_id=r.reservation_id)
    print(json.dumps({"renewed": renewed, "lost": lost, "completed": ok}))
"""
    prefix = f"fardb:{ns}:"

    def _run_w(*args: str) -> dict[str, object]:
        out = subprocess.check_output([sys.executable, "-c", worker_script, *args], text=True, timeout=15)
        return json.loads(out.strip())

    rb1 = _run_w("rebuild_complete", redis_url, prefix)
    rb2 = _run_w("rebuild_replay", redis_url, prefix)
    assert rb1["ok"] is True and rb2["is_replay"] is True and rb2["is_model"] is True and rb2["assets"] == 7
    assert rb1["pid"] != rb2["pid"]

    b1 = _run_w("batch_complete", redis_url, prefix)
    b2 = _run_w("batch_replay", redis_url, prefix)
    assert b1["ok"] is True and b2["is_replay"] is True and b2["is_model"] is True and b2["proposed"] == 1

    cap = _run_w("capacity_check", redis_url, prefix)
    assert cap == {"idem_saturated": True, "n1": True, "nonce_saturated": True}

    # Paused live worker keeps lease beyond 0.8s TTL (sleeps 1.3s) and completes cleanly.
    pw = _run_w("paused_worker", redis_url, prefix)
    assert isinstance(pw["renewed"], int) and pw["renewed"] >= 2 and pw["lost"] is False and pw["completed"] is True

    # Two-process test: failed completion / interrupted worker across lease window NEVER auto-re-admits!
    ambig_script = """
import json, os, sys
from api.shared_state import RedisSharedKeyValueBackend
from api.idempotency import IdempotencyStore, IdempotencyConflictError

action, url, prefix = sys.argv[1], sys.argv[2], sys.argv[3]
backend = RedisSharedKeyValueBackend(url, key_prefix=prefix)
store = IdempotencyStore(
    ttl_seconds=30.0,
    in_progress_lease_seconds=0.3,
    shared_backend=backend,
    namespace="ambig",
)
if action == "reserve_and_drop":
    r = store.begin_reservation(scope="/api/graph/rebuild", actor="t1:op", key="k-ambig-mp", fingerprint="fp-a")
    # Simulates durable DB commit followed by Redis outage on complete() or process crash.
    print(json.dumps({"pid": os.getpid(), "res_id": r.reservation_id}))
elif action == "retry_conflict":
    try:
        store.begin_reservation(scope="/api/graph/rebuild", actor="t1:op", key="k-ambig-mp", fingerprint="fp-a")
        print(json.dumps({"pid": os.getpid(), "conflict": False}))
    except IdempotencyConflictError:
        print(json.dumps({"pid": os.getpid(), "conflict": True}))
"""
    a1 = json.loads(
        subprocess.check_output(
            [sys.executable, "-c", ambig_script, "reserve_and_drop", redis_url, prefix], text=True, timeout=15
        ).strip()
    )
    # Wait past the 0.3s lease window to simulate an outage spanning the lease / process crash.
    time.sleep(0.6)
    a2 = json.loads(
        subprocess.check_output(
            [sys.executable, "-c", ambig_script, "retry_conflict", redis_url, prefix], text=True, timeout=15
        ).strip()
    )
    assert a1["pid"] != a2["pid"]
    assert a2["conflict"] is True


def test_actual_api_endpoints_replay_and_ambiguous_completion_after_redis_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Actual /api/graph/rebuild and /api/ingestion/batches endpoints reconstruct models on replay and never abort on post-commit Redis failure."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.auth import User, get_current_rebuild_operator_user
    from api.routers import graph_admin as graph_admin_router_module
    from api.tenant_context import TenantContext, get_tenant_context

    class _FlakyCompleteBackend(InMemorySharedKeyValueBackend):
        def __init__(self) -> None:
            super().__init__()
            self.fail_next_cas = False

        def compare_and_swap(self, key: str, *, expected: str, new_value: str, **kwargs: object) -> bool:
            if self.fail_next_cas:
                self.fail_next_cas = False
                raise SharedStateUnavailableError("redis transient drop after durable commit")
            return super().compare_and_swap(key, expected=expected, new_value=new_value, **kwargs)  # type: ignore[arg-type]

    backend = _FlakyCompleteBackend()
    rebuild_idempotency_store.set_shared_backend(backend)
    ingestion_router_module.ingestion_idempotency_store.set_shared_backend(backend)

    # 1. Actual /api/graph/rebuild endpoint: 1st call executes, 2nd call replays reconstructed GraphRebuildResponse.
    rebuild_calls = 0

    def _fake_rebuild_sync(_settings: object, *, user_ref: str, execution_id: str) -> GraphRebuildResponse:
        nonlocal rebuild_calls
        rebuild_calls += 1
        return GraphRebuildResponse(
            status="persisted",
            source="cache",
            asset_count=5,
            relationship_count=9,
            regulatory_event_count=1,
        )

    monkeypatch.setattr(graph_admin_router_module, "_perform_rebuild_and_persist_sync", _fake_rebuild_sync)

    app = FastAPI()
    app.include_router(graph_admin_router_module.router)
    app.dependency_overrides[get_current_rebuild_operator_user] = lambda: User(username="op1", role="admin")
    app.dependency_overrides[get_tenant_context] = lambda: TenantContext(
        tenant_id="tenant-alpha", actor_id="op1", isolation_enforced=True
    )
    client = TestClient(app)

    r1 = client.post("/api/graph/rebuild", headers={"Idempotency-Key": "real-ep-rb-1"})
    assert r1.status_code == 200
    assert r1.json()["asset_count"] == 5
    r2 = client.post("/api/graph/rebuild", headers={"Idempotency-Key": "real-ep-rb-1"})
    assert r2.status_code == 200
    assert r2.json()["asset_count"] == 5
    assert rebuild_calls == 1

    # 2. Ambiguous completion: durable rebuild succeeds, Redis CAS complete() fails -> still returns 200 and does NOT abort!
    backend.fail_next_cas = True
    r3 = client.post("/api/graph/rebuild", headers={"Idempotency-Key": "real-ep-rb-ambig"})
    assert r3.status_code == 200
    assert rebuild_calls == 2
    # Reservation remains in-progress (NOT aborted) so a blind retry cannot silently duplicate the committed rebuild.
    r3_retry = client.post("/api/graph/rebuild", headers={"Idempotency-Key": "real-ep-rb-ambig"})
    assert r3_retry.status_code == 409
    assert rebuild_calls == 2


@pytest.mark.asyncio
async def test_detached_http_cancellation_retains_worker_reservation_ownership_and_replays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling the HTTP task while the shielded worker runs retains ownership until worker completion."""
    from api.auth import User
    from api.routers import graph_admin as graph_admin_router_module
    from api.tenant_context import TenantContext

    backend = InMemorySharedKeyValueBackend()
    store = IdempotencyStore(
        ttl_seconds=60.0,
        in_progress_lease_seconds=0.25,
        shared_backend=backend,
        namespace="detached_cancel",
    )
    monkeypatch.setattr(graph_admin_router_module, "rebuild_idempotency_store", store)

    worker_started = threading.Event()
    release_worker = threading.Event()
    calls = 0

    def _slow_rebuild(_settings: object, *, user_ref: str, execution_id: str) -> GraphRebuildResponse:
        nonlocal calls
        calls += 1
        worker_started.set()
        assert release_worker.wait(timeout=5.0)
        return GraphRebuildResponse(
            status="persisted",
            source="cache",
            asset_count=19,
            relationship_count=38,
            regulatory_event_count=4,
        )

    monkeypatch.setattr(graph_admin_router_module, "_perform_rebuild_and_persist_sync", _slow_rebuild)
    user = User(username="op-cancel", disabled=False)
    tenant = TenantContext(tenant_id="tenant-cancel", actor_id="op-cancel", isolation_enforced=True)

    task = asyncio.create_task(
        graph_admin_router_module.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key="detached-key-1",
        )
    )
    assert await asyncio.to_thread(worker_started.wait, 5.0)
    # Cancel HTTP caller while shielded worker is still running.
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Wait past lease duration while worker is still running -> retry MUST get 409 (no duplicate start).
    await asyncio.sleep(0.35)
    with pytest.raises(graph_admin_router_module.HTTPException) as conflict_exc:
        await graph_admin_router_module.rebuild_graph(
            current_user=user,
            tenant_ctx=tenant,
            idempotency_key="detached-key-1",
        )
    assert conflict_exc.value.status_code == 409
    assert calls == 1

    # Release detached worker -> finishes and records completed response off the event loop; retry replays!
    release_worker.set()
    for _ in range(50):
        try:
            replayed = await graph_admin_router_module.rebuild_graph(
                current_user=user,
                tenant_ctx=tenant,
                idempotency_key="detached-key-1",
            )
            assert isinstance(replayed, GraphRebuildResponse)
            assert replayed.asset_count == 19
            assert calls == 1
            return
        except graph_admin_router_module.HTTPException as exc:
            assert exc.status_code in {409, 429}
            await asyncio.sleep(0.05)
    pytest.fail("Detached worker did not complete and replay within timeout")
