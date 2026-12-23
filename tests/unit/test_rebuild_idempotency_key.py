"""Unit tests for Idempotency-Key support on POST /api/graph/rebuild."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from api.idempotency import (
    IdempotencyConflictError,
    IdempotencyStore,
    InvalidIdempotencyKeyError,
    fingerprint_request,
    normalize_idempotency_key,
    rebuild_idempotency_store,
)
from api.models import User
from api.routers import graph_admin
from api.tenant_context import TenantContext

UTC = timezone.utc


def test_idempotency_store_replay_conflict_abort_and_expiry() -> None:
    """IdempotencyStore replays completed responses, detects conflicts, releases aborts, and expires TTL."""
    now = datetime(2026, 11, 27, 8, 0, 0, tzinfo=UTC)
    store = IdempotencyStore(ttl_seconds=60.0, clock=lambda: now)
    fp_a = fingerprint_request("/api/graph/rebuild", "False")
    fp_b = fingerprint_request("/api/graph/rebuild", "True")

    res1 = store.begin_reservation(scope="rebuild", actor="admin", key="req-1", fingerprint=fp_a)
    assert not res1.is_replay
    assert res1.response is None
    assert res1.reservation_id is not None

    # Concurrent duplicate while in-progress raises conflict
    with pytest.raises(IdempotencyConflictError, match="already in progress"):
        store.begin_reservation(scope="rebuild", actor="admin", key="req-1", fingerprint=fp_a)

    assert store.complete(
        scope="rebuild",
        actor="admin",
        key="req-1",
        fingerprint=fp_a,
        response={"job_id": "job-123"},
        reservation_id=res1.reservation_id,
    )

    # Duplicate after completion replays original response
    replay = store.begin_reservation(scope="rebuild", actor="admin", key="req-1", fingerprint=fp_a)
    assert replay.is_replay
    assert replay.response == {"job_id": "job-123"}

    # Reusing same key with different parameters raises conflict
    with pytest.raises(IdempotencyConflictError, match="different request parameters"):
        store.begin_reservation(scope="rebuild", actor="admin", key="req-1", fingerprint=fp_b)

    # Aborted key can be retried cleanly
    res2 = store.begin_reservation(scope="rebuild", actor="admin", key="req-2", fingerprint=fp_a)
    assert res2.reservation_id is not None
    assert store.abort(scope="rebuild", actor="admin", key="req-2", reservation_id=res2.reservation_id)
    res2_retry = store.begin_reservation(scope="rebuild", actor="admin", key="req-2", fingerprint=fp_a)
    assert not res2_retry.is_replay

    # Expired key is pruned and treated as fresh
    now = now + timedelta(seconds=61)
    res1_expired = store.begin_reservation(scope="rebuild", actor="admin", key="req-1", fingerprint=fp_a)
    assert not res1_expired.is_replay


def test_normalize_idempotency_key_rejects_invalid_values() -> None:
    """Malformed or oversized Idempotency-Key values raise InvalidIdempotencyKeyError."""
    assert normalize_idempotency_key(None) is None
    assert normalize_idempotency_key("   ") is None
    assert normalize_idempotency_key("rebuild-2026-11-27:001") == "rebuild-2026-11-27:001"

    with pytest.raises(InvalidIdempotencyKeyError):
        normalize_idempotency_key("x" * 129)
    with pytest.raises(InvalidIdempotencyKeyError):
        normalize_idempotency_key("bad key with spaces!")


@pytest.mark.asyncio
async def test_rebuild_graph_replays_cached_response_for_same_idempotency_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Duplicate POST /api/graph/rebuild with the same Idempotency-Key replays without re-executing."""
    rebuild_idempotency_store.clear()
    calls = 0

    class _DummyLock:
        async def acquire(self) -> None:
            return None

        def release(self) -> None:
            return None

    async def _fake_execute(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return {"status": "rebuilt", "job_id": f"job-{calls}"}

    monkeypatch.setattr(graph_admin, "_claim_rebuild_or_raise", lambda: _DummyLock())
    monkeypatch.setattr(graph_admin, "_execute_rebuild_with_error_handling", _fake_execute)
    user = User(username="admin", disabled=False)
    tenant_context = TenantContext(tenant_id="tenant-alpha", actor_id=user.username, isolation_enforced=False)

    try:
        first = await graph_admin.rebuild_graph(
            current_user=user, tenant_ctx=tenant_context, idempotency_key="idem-rebuild-001"
        )
        second = await graph_admin.rebuild_graph(
            current_user=user, tenant_ctx=tenant_context, idempotency_key="idem-rebuild-001"
        )
        assert first == second == {"status": "rebuilt", "job_id": "job-1"}
        assert calls == 1

        # Same operator and key under a different tenant must NOT replay the first tenant's response
        other_tenant = TenantContext(tenant_id="tenant-beta", actor_id=user.username, isolation_enforced=True)
        third = await graph_admin.rebuild_graph(
            current_user=user, tenant_ctx=other_tenant, idempotency_key="idem-rebuild-001"
        )
        assert third == {"status": "rebuilt", "job_id": "job-2"}
        assert calls == 2

        # Malformed key returns 400
        with pytest.raises(HTTPException) as exc_info:
            await graph_admin.rebuild_graph(
                current_user=user, tenant_ctx=tenant_context, idempotency_key="invalid key!"
            )
        assert exc_info.value.status_code == 400
    finally:
        rebuild_idempotency_store.clear()
