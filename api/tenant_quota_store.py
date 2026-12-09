"""Atomic shared institutional quotas with one Redis-authoritative rolling second."""

import hashlib
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

# An accepted member must be new even if the generated request identifier collides.
# No application clock, caller identifier, or automatic retry controls admission.
SLIDING_WINDOW_LUA = """
local stamp = redis.call('TIME')
local now = tonumber(stamp[1]) * 1000 + math.floor(tonumber(stamp[2]) / 1000)
local limit = tonumber(ARGV[1])
local configured = redis.call('GET', KEYS[2])
if configured and tonumber(configured) ~= limit then
    return {-2, 0, now}
end
if not configured then
    if redis.call('EXISTS', KEYS[1]) == 1 then return {-2, 0, now} end
end
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - 1000)
if redis.call('ZCARD', KEYS[1]) >= limit then
    local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    return {0, math.max(1, tonumber(oldest[2]) + 1000 - now), now}
end
if ARGV[3] == 'check' then return {1, 0, now} end
if not configured then redis.call('PSETEX', KEYS[2], 1000, limit) end
if redis.call('ZADD', KEYS[1], 'NX', now, ARGV[2]) ~= 1 then
    return {-1, 0, now}
end
redis.call('PEXPIRE', KEYS[1], 1000)
redis.call('PEXPIRE', KEYS[2], 1000)
return {1, 0, now}
"""


class QuotaUnavailable(Exception):
    """Admission could not be established; this is not quota exhaustion."""


@dataclass(frozen=True)
class QuotaDecision:
    """One authoritative decision and its bounded retry interval."""

    allowed: bool
    retry_after_ms: int
    observed_at_ms: int = 0


class RedisTenantQuota:
    """Share the same tenant budget across routes, accounts and worker processes."""

    def __init__(self, url: str, namespace: str) -> None:
        """Create a bounded synchronous pool without opening a connection yet."""
        self.namespace = namespace
        parsed = urlsplit(url)
        url = urlunsplit(parsed._replace(scheme=parsed.scheme.lower()))
        tls = {"ssl_cert_reqs": "required", "ssl_check_hostname": True} if url.startswith("rediss://") else {}
        self.client = Redis.from_url(
            url,
            socket_connect_timeout=0.25,
            socket_timeout=0.25,
            max_connections=32,
            retry=Retry(NoBackoff(), 0),
            retry_on_timeout=False,
            **tls,
        )

    def check(self, tenant: str, limit: int) -> QuotaDecision:
        """Reject an exhausted budget before account work without reserving capacity."""
        return self._evaluate(tenant, limit, charge=False)

    def admit(self, tenant: str, limit: int) -> QuotaDecision:
        """Atomically charge after account verification, rechecking shared capacity."""
        return self._evaluate(tenant, limit, charge=True)

    def _evaluate(self, tenant: str, limit: int, *, charge: bool) -> QuotaDecision:
        """Evaluate the server-time window without exposing credentials."""
        if type(limit) is not int or not 1 <= limit <= 1_000_000:
            raise QuotaUnavailable
        digest = hashlib.sha256(tenant.encode("utf-8")).hexdigest()
        root = f"fardb:tenant-quota:{{{self.namespace}:{digest}}}"
        try:
            result = self.client.eval(
                SLIDING_WINDOW_LUA,
                2,
                root + ":requests",
                root + ":policy",
                limit,
                uuid4().hex if charge else "",
                "charge" if charge else "check",
            )
        except (RedisError, OSError, ValueError):
            raise QuotaUnavailable from None
        return self._decode_decision(result)

    @staticmethod
    def _decode_decision(result: object) -> QuotaDecision:
        """Reject malformed Redis script results before using their policy decision."""
        if not isinstance(result, list) or len(result) != 3 or any(type(value) is not int for value in result):
            raise QuotaUnavailable
        allowed, retry_ms, observed_at_ms = result
        if allowed not in (0, 1) or not 0 <= retry_ms <= 60_000 or not 0 <= observed_at_ms < 2**53:
            raise QuotaUnavailable
        if (allowed == 1 and retry_ms != 0) or (allowed == 0 and retry_ms < 1):
            raise QuotaUnavailable
        return QuotaDecision(allowed=allowed == 1, retry_after_ms=retry_ms, observed_at_ms=observed_at_ms)

    def _account_key(self, tenant: str, actor: str) -> str:
        """Keep rejected-account identifiers out of Redis key text."""
        digest = hashlib.sha256((tenant + "\0" + actor).encode("utf-8")).hexdigest()
        return f"fardb:tenant-quota:rejected:{self.namespace}:{digest}"

    def rejected_account(self, tenant: str, actor: str) -> int | None:
        """Read a shared one-second negative result before another SQL lookup."""
        try:
            result = self.client.get(self._account_key(tenant, actor))
        except (RedisError, OSError, ValueError):
            raise QuotaUnavailable from None
        if result is None:
            return None
        if result not in (b"400", b"401"):
            raise QuotaUnavailable
        return int(result)

    def reject_account(self, tenant: str, actor: str, status: int) -> None:
        """Bound disabled/deleted-account replay work without charging tenant quota."""
        if type(status) is not int or status not in (400, 401):
            raise QuotaUnavailable
        try:
            self.client.set(self._account_key(tenant, actor), status, px=1000)
        except (RedisError, OSError, ValueError):
            raise QuotaUnavailable from None

    def close(self) -> None:
        """Release only this worker's pool; quota state lives in the shared server."""
        self.client.close()
