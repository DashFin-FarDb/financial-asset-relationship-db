"""Exercise the actual atomic admission script against an explicit local Redis."""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from redis.exceptions import RedisError

from api.tenant_quota_store import QuotaUnavailable, RedisTenantQuota

pytestmark = pytest.mark.integration


@pytest.fixture
def stores():
    """Require loopback and isolate keys; never flush a shared database."""
    url = os.getenv("TEST_TENANT_QUOTA_REDIS_URL")
    if not url:
        pytest.skip("Set TEST_TENANT_QUOTA_REDIS_URL for the local Redis integration suite")
    parsed = urlsplit(url)
    if parsed.scheme != "redis" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail("Quota integration tests require a disposable loopback Redis")
    namespace = "test-" + uuid4().hex
    clients = [RedisTenantQuota(url, namespace) for _ in range(2)]
    try:
        try:
            clients[0].client.ping()
        except RedisError:
            raise RuntimeError("Local Redis integration service is unavailable") from None
        yield clients
    finally:
        for client in clients:
            client.close()


def test_concurrent_clients_share_one_rolling_budget(stores):
    """Every half-open server-time second admits at most the configured quota."""

    def attempt(index):
        """Submit one request through alternating independent worker clients."""
        return stores[index % 2].admit("institution", 50)

    with ThreadPoolExecutor(max_workers=8) as pool:
        decisions = list(pool.map(attempt, range(200)))
    accepted = sorted(item.observed_at_ms for item in decisions if item.allowed)
    assert len(accepted) >= 50
    assert any(not item.allowed for item in decisions)
    for index, stamp in enumerate(accepted):
        if index >= 50:
            assert stamp - accepted[index - 50] >= 1000
    assert stores[1].admit("independent", 50).allowed


def test_client_restart_does_not_reset_budget_and_expiry_recovers(stores):
    """Worker lifecycle cannot reset state; server expiry restores admission."""
    first, second = stores
    assert first.admit("institution", 1).allowed
    first.close()
    assert not second.admit("institution", 1).allowed
    deadline = time.monotonic() + 1.75
    while time.monotonic() < deadline:
        decision = second.admit("institution", 1)
        if decision.allowed:
            break
        time.sleep(min(decision.retry_after_ms / 1000, 0.05))
    else:
        pytest.fail("Redis rolling window did not recover after expiry")


def test_live_policy_mismatch_fails_closed(stores):
    """Workers with inconsistent policy cannot silently share incompatible caps."""
    assert stores[0].admit("institution", 50).allowed
    with pytest.raises(QuotaUnavailable):
        stores[1].admit("institution", 51)


def test_duplicate_internal_member_fails_closed(stores, monkeypatch):
    """An accidental UUID collision cannot count two admissions as one."""
    monkeypatch.setattr("api.tenant_quota_store.uuid4", lambda: SimpleNamespace(hex="fixed-member"))
    assert stores[0].admit("institution", 50).allowed
    with pytest.raises(QuotaUnavailable):
        stores[1].admit("institution", 50)


def test_capacity_check_does_not_charge_or_reserve(stores):
    """Account verification can reject without consuming the institution's budget."""
    for _ in range(5):
        assert stores[0].check("institution", 1).allowed
    assert stores[1].admit("institution", 1).allowed
    assert not stores[0].check("institution", 1).allowed


def test_negative_account_result_shared_and_expires(stores):
    """A replay on another worker skips account work for at most one second."""
    first, second = stores
    assert second.rejected_account("institution", "alice") is None
    first.reject_account("institution", "alice", 400)
    assert second.rejected_account("institution", "alice") == 400
    assert second.rejected_account("institution", "bob") is None
    assert second.admit("institution", 1).allowed
    deadline = time.monotonic() + 3
    while second.rejected_account("institution", "alice") is not None:
        if time.monotonic() >= deadline:
            pytest.fail("Negative account result did not expire")
        time.sleep(0.02)
