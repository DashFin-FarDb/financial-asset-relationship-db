"""Cross-replica shared key-value backend abstraction and fail-closed posture checks (Objective 11)."""

from __future__ import annotations

import ipaddress
import os
import re
import threading
import time
from collections.abc import Callable
from typing import Protocol, runtime_checkable
from urllib.parse import urlparse

_REDIS_SCHEMES = frozenset({"redis", "rediss", "redis+unix"})
_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_NO_TTL_SCORE = "9999999999999"


class SharedStateConfigurationError(RuntimeError):
    """Raised when multi-replica shared state is required or misconfigured."""


class SharedStateUnavailableError(RuntimeError):
    """Raised when a configured shared state backend is unreachable or errors (fail-closed)."""


class SharedStateCapacityError(RuntimeError):
    """Raised when a shared state bucket hits its entry-count or byte-size limit without eviction."""


@runtime_checkable
class SharedKeyValueBackend(Protocol):
    """Minimal atomic compare-and-swap key-value interface for cross-replica coordination."""

    def get(self, key: str) -> str | None:
        """Return the current string value for ``key``, or ``None`` if absent/expired."""

    def set_if_absent(
        self,
        key: str,
        value: str,
        *,
        ttl_seconds: float | None = None,
        bucket: str | None = None,
        max_entries: int | None = None,
        max_bytes: int | None = None,
    ) -> bool:
        """Atomically store ``value`` at ``key`` only if absent/expired; fail closed on capacity."""

    def compare_and_swap(
        self,
        key: str,
        *,
        expected: str,
        new_value: str,
        ttl_seconds: float | None = None,
        bucket: str | None = None,
        max_bytes: int | None = None,
    ) -> bool:
        """Atomically replace ``key`` with ``new_value`` iff current value equals ``expected``."""

    def compare_and_delete(
        self,
        key: str,
        *,
        expected: str,
        bucket: str | None = None,
    ) -> bool:
        """Atomically delete ``key`` iff current value equals ``expected``."""


def _utf8_len(value: str) -> int:
    return len(value.encode("utf-8"))


class InMemorySharedKeyValueBackend:
    """Thread-safe shared KV backend with atomic entry/byte bounds (never evicts unexpired entries)."""

    def __init__(
        self,
        *,
        monotonic_clock: Callable[[], float] | None = None,
        default_max_entries: int | None = None,
        default_max_bytes: int | None = None,
    ) -> None:
        """Initialize the in-memory shared KV backend."""
        self._clock = monotonic_clock or time.monotonic
        self._default_max_entries = default_max_entries
        self._default_max_bytes = default_max_bytes
        self._lock = threading.RLock()
        # key -> (value, expires_at_monotonic | None, bucket | None)
        self._data: dict[str, tuple[str, float | None, str | None]] = {}

    def _prune_expired_locked(self, *, bucket: str | None = None) -> None:
        now = self._clock()
        expired = [
            k
            for k, (_val, expiry, entry_bucket) in self._data.items()
            if (bucket is None or entry_bucket == bucket) and expiry is not None and expiry <= now
        ]
        for k in expired:
            del self._data[k]

    def _bucket_stats_locked(self, bucket: str | None) -> tuple[int, int]:
        count = 0
        total_bytes = 0
        for val, _expiry, entry_bucket in self._data.values():
            if bucket is None or entry_bucket == bucket:
                count += 1
                total_bytes += _utf8_len(val)
        return count, total_bytes

    def get(self, key: str) -> str | None:
        """Return the current value if present and unexpired."""
        with self._lock:
            entry = self._data.get(key)
            if entry is not None and entry[1] is not None and entry[1] <= self._clock():
                del self._data[key]
                return None
            return entry[0] if entry is not None else None

    def set_if_absent(
        self,
        key: str,
        value: str,
        *,
        ttl_seconds: float | None = None,
        bucket: str | None = None,
        max_entries: int | None = None,
        max_bytes: int | None = None,
    ) -> bool:
        """Atomically set ``key`` only if absent/expired; raise SharedStateCapacityError if full."""
        with self._lock:
            self._prune_expired_locked(bucket=bucket)
            if key in self._data:
                return False
            eff_max_entries = max_entries if max_entries is not None else self._default_max_entries
            eff_max_bytes = max_bytes if max_bytes is not None else self._default_max_bytes
            new_size = _utf8_len(value)
            if eff_max_entries is not None or eff_max_bytes is not None:
                count, total_bytes = self._bucket_stats_locked(bucket)
                if eff_max_entries is not None and count >= eff_max_entries:
                    raise SharedStateCapacityError(f"Shared state entry capacity reached for bucket '{bucket}'.")
                if eff_max_bytes is not None and total_bytes + new_size > eff_max_bytes:
                    raise SharedStateCapacityError(f"Shared state byte capacity reached for bucket '{bucket}'.")
            expiry = self._clock() + float(ttl_seconds) if ttl_seconds is not None else None
            self._data[key] = (value, expiry, bucket)
            return True

    def compare_and_swap(
        self,
        key: str,
        *,
        expected: str,
        new_value: str,
        ttl_seconds: float | None = None,
        bucket: str | None = None,
        max_bytes: int | None = None,
    ) -> bool:
        """Atomically swap ``key`` when current value equals ``expected``."""
        with self._lock:
            self._prune_expired_locked(bucket=bucket)
            entry = self._data.get(key)
            if entry is None or entry[0] != expected:
                return False
            eff_max_bytes = max_bytes if max_bytes is not None else self._default_max_bytes
            if eff_max_bytes is not None:
                _count, total_bytes = self._bucket_stats_locked(entry[2])
                delta = _utf8_len(new_value) - _utf8_len(entry[0])
                if total_bytes + delta > eff_max_bytes:
                    raise SharedStateCapacityError(f"Shared state byte capacity reached for bucket '{entry[2]}'.")
            expiry = self._clock() + float(ttl_seconds) if ttl_seconds is not None else None
            self._data[key] = (new_value, expiry, entry[2] if bucket is None else bucket)
            return True

    def compare_and_delete(
        self,
        key: str,
        *,
        expected: str,
        bucket: str | None = None,
    ) -> bool:
        """Atomically delete ``key`` when current value equals ``expected``."""
        with self._lock:
            self._prune_expired_locked(bucket=bucket)
            entry = self._data.get(key)
            if entry is None or entry[0] != expected:
                return False
            del self._data[key]
            return True

    def clear(self) -> None:
        """Remove all stored keys (for test isolation)."""
        with self._lock:
            self._data.clear()


# Atomic bounded SET NX Lua script:
# KEYS: [1]=data_key, [2]=exp_zset, [3]=size_hash, [4]=bytes_key
# ARGV: [1]=value, [2]=px_ms(0=no_ttl), [3]=now_ms, [4]=max_entries(0=unlimited), [5]=max_bytes(0=unlimited)
# Returns: 1=stored, 0=already_exists, -1=capacity_exceeded
_LUA_SET_NX_BOUNDED = f"""
local now_ms = tonumber(ARGV[3])
local expired = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', now_ms)
for _, ek in ipairs(expired) do
  local esz = tonumber(redis.call('HGET', KEYS[3], ek) or '0')
  redis.call('ZREM', KEYS[2], ek)
  redis.call('HDEL', KEYS[3], ek)
  if esz > 0 then
    local cur = tonumber(redis.call('GET', KEYS[4]) or '0')
    local next_b = cur - esz
    if next_b < 0 then next_b = 0 end
    redis.call('SET', KEYS[4], tostring(next_b))
  end
end
if redis.call('EXISTS', KEYS[1]) == 1 then
  return 0
end
local max_entries = tonumber(ARGV[4])
local max_bytes = tonumber(ARGV[5])
local new_size = string.len(ARGV[1])
if max_entries > 0 then
  if redis.call('ZCARD', KEYS[2]) >= max_entries then
    return -1
  end
end
if max_bytes > 0 then
  local cur_bytes = tonumber(redis.call('GET', KEYS[4]) or '0')
  if cur_bytes + new_size > max_bytes then
    return -1
  end
end
local px = tonumber(ARGV[2])
local exp_score = {_NO_TTL_SCORE}
if px > 0 then
  redis.call('SET', KEYS[1], ARGV[1], 'PX', px)
  exp_score = now_ms + px
else
  redis.call('SET', KEYS[1], ARGV[1])
end
redis.call('ZADD', KEYS[2], exp_score, KEYS[1])
redis.call('HSET', KEYS[3], KEYS[1], tostring(new_size))
redis.call('INCRBY', KEYS[4], new_size)
return 1
"""

# Atomic bounded CAS Lua script:
# KEYS: [1]=data_key, [2]=exp_zset, [3]=size_hash, [4]=bytes_key
# ARGV: [1]=expected, [2]=new_value, [3]=px_ms(0=no_ttl), [4]=now_ms, [5]=max_bytes(0=unlimited)
# Returns: 1=swapped, 0=mismatch, -1=byte_capacity_exceeded
_LUA_CAS_BOUNDED = f"""
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
  return 0
end
local old_size = tonumber(redis.call('HGET', KEYS[3], KEYS[1]) or tostring(string.len(ARGV[1])))
local new_size = string.len(ARGV[2])
local delta = new_size - old_size
local max_bytes = tonumber(ARGV[5])
if max_bytes > 0 and delta > 0 then
  local cur_bytes = tonumber(redis.call('GET', KEYS[4]) or '0')
  if cur_bytes + delta > max_bytes then
    return -1
  end
end
local px = tonumber(ARGV[3])
local now_ms = tonumber(ARGV[4])
local exp_score = {_NO_TTL_SCORE}
if px > 0 then
  redis.call('SET', KEYS[1], ARGV[2], 'PX', px)
  exp_score = now_ms + px
else
  redis.call('SET', KEYS[1], ARGV[2])
end
redis.call('ZADD', KEYS[2], exp_score, KEYS[1])
redis.call('HSET', KEYS[3], KEYS[1], tostring(new_size))
local cur_bytes = tonumber(redis.call('GET', KEYS[4]) or '0')
local next_b = cur_bytes + delta
if next_b < 0 then next_b = 0 end
redis.call('SET', KEYS[4], tostring(next_b))
return 1
"""

# Atomic bounded CAD Lua script:
# KEYS: [1]=data_key, [2]=exp_zset, [3]=size_hash, [4]=bytes_key
# ARGV: [1]=expected
_LUA_CAD_BOUNDED = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
  return 0
end
local old_size = tonumber(redis.call('HGET', KEYS[3], KEYS[1]) or '0')
redis.call('DEL', KEYS[1])
redis.call('ZREM', KEYS[2], KEYS[1])
redis.call('HDEL', KEYS[3], KEYS[1])
if old_size > 0 then
  local cur_bytes = tonumber(redis.call('GET', KEYS[4]) or '0')
  local next_b = cur_bytes - old_size
  if next_b < 0 then next_b = 0 end
  redis.call('SET', KEYS[4], tostring(next_b))
end
return 1
"""


class RedisSharedKeyValueBackend:
    """Atomic Redis-backed shared KV store using Lua CAS/CAD and bounded capacity scripts."""

    def __init__(
        self,
        redis_url: str,
        *,
        socket_timeout: float = 2.0,
        key_prefix: str = "fardb:default:",
    ) -> None:
        """Initialize Redis client with bounded connect/socket timeouts."""
        import redis  # type: ignore[import-untyped]

        self._redis_url = redis_url
        self._prefix = key_prefix
        self._client = redis.Redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=socket_timeout,
            socket_timeout=socket_timeout,
        )

    def _k(self, key: str) -> str:
        return f"{self._prefix}{key}"

    def _meta_keys(self, bucket: str | None) -> tuple[str, str, str]:
        safe_bucket = bucket or "default"
        return (
            f"{self._prefix}meta:{safe_bucket}:exp",
            f"{self._prefix}meta:{safe_bucket}:sz",
            f"{self._prefix}meta:{safe_bucket}:bytes",
        )

    def ping(self) -> bool:
        """Verify Redis connectivity, raising SharedStateUnavailableError on failure."""
        try:
            return bool(self._client.ping())
        except Exception as exc:
            raise SharedStateUnavailableError(f"Shared state PING failed: {type(exc).__name__}") from exc

    def get(self, key: str) -> str | None:
        """Fetch key from Redis, raising SharedStateUnavailableError on failure."""
        try:
            value = self._client.get(self._k(key))
            return str(value) if value is not None else None
        except Exception as exc:
            raise SharedStateUnavailableError(f"Shared state GET failed: {type(exc).__name__}") from exc

    def set_if_absent(
        self,
        key: str,
        value: str,
        *,
        ttl_seconds: float | None = None,
        bucket: str | None = None,
        max_entries: int | None = None,
        max_bytes: int | None = None,
    ) -> bool:
        """Atomically SET NX [PX] with optional entry/byte capacity enforcement via Lua."""
        exp_key, sz_key, bytes_key = self._meta_keys(bucket)
        px = max(1, int(ttl_seconds * 1000)) if ttl_seconds is not None else 0
        now_ms = int(time.time() * 1000)
        try:
            rc = int(
                self._client.eval(
                    _LUA_SET_NX_BOUNDED,
                    4,
                    self._k(key),
                    exp_key,
                    sz_key,
                    bytes_key,
                    value,
                    str(px),
                    str(now_ms),
                    str(max_entries or 0),
                    str(max_bytes or 0),
                )
            )
        except Exception as exc:
            raise SharedStateUnavailableError(f"Shared state SET NX failed: {type(exc).__name__}") from exc
        if rc == -1:
            raise SharedStateCapacityError(f"Shared state capacity reached for bucket '{bucket or 'default'}'.")
        return rc == 1

    def compare_and_swap(
        self,
        key: str,
        *,
        expected: str,
        new_value: str,
        ttl_seconds: float | None = None,
        bucket: str | None = None,
        max_bytes: int | None = None,
    ) -> bool:
        """Atomically compare-and-swap via Lua script with byte-budget enforcement."""
        exp_key, sz_key, bytes_key = self._meta_keys(bucket)
        px = max(1, int(ttl_seconds * 1000)) if ttl_seconds is not None else 0
        now_ms = int(time.time() * 1000)
        try:
            rc = int(
                self._client.eval(
                    _LUA_CAS_BOUNDED,
                    4,
                    self._k(key),
                    exp_key,
                    sz_key,
                    bytes_key,
                    expected,
                    new_value,
                    str(px),
                    str(now_ms),
                    str(max_bytes or 0),
                )
            )
        except Exception as exc:
            raise SharedStateUnavailableError(f"Shared state CAS failed: {type(exc).__name__}") from exc
        if rc == -1:
            raise SharedStateCapacityError(f"Shared state byte capacity reached for bucket '{bucket or 'default'}'.")
        return rc == 1

    def compare_and_delete(
        self,
        key: str,
        *,
        expected: str,
        bucket: str | None = None,
    ) -> bool:
        """Atomically compare-and-delete via Lua script in Redis."""
        exp_key, sz_key, bytes_key = self._meta_keys(bucket)
        try:
            return bool(self._client.eval(_LUA_CAD_BOUNDED, 4, self._k(key), exp_key, sz_key, bytes_key, expected))
        except Exception as exc:
            raise SharedStateUnavailableError(f"Shared state CAD failed: {type(exc).__name__}") from exc

    def close(self) -> None:
        """Close the underlying Redis connection pool cleanly."""
        self._client.close()


def is_shared_state_required() -> bool:
    """Return True when multi-replica shared state enforcement is enabled."""
    for env_var in ("REQUIRE_SHARED_STATE", "REQUIRE_SHARED_RATE_LIMIT_STORE"):
        if os.getenv(env_var, "false").strip().lower() in {"1", "true", "yes", "on"}:
            return True
    return False


def _is_loopback_host(hostname: str | None) -> bool:
    if not hostname:
        return False
    lowered = hostname.strip().lower()
    if lowered == "localhost":
        return True
    try:
        return ipaddress.ip_address(lowered).is_loopback
    except ValueError:
        return False


def resolve_shared_state_namespace() -> str:
    """Return the validated deployment namespace isolating keys across shared Redis deployments."""
    raw = os.getenv("SHARED_STATE_NAMESPACE")
    if raw is None or not raw.strip():
        if is_shared_state_required():
            raise SharedStateConfigurationError(
                "SHARED_STATE_NAMESPACE must be explicitly configured when shared state is required."
            )
        return "default"
    cleaned = raw.strip()
    if not _NAMESPACE_RE.fullmatch(cleaned):
        raise SharedStateConfigurationError("SHARED_STATE_NAMESPACE must be 1-64 characters matching [A-Za-z0-9._-].")
    return cleaned


def validate_shared_redis_url(raw_url: str, *, env_var: str = "SHARED_STATE_REDIS_URL") -> str:
    """Validate Redis URL scheme, host, and TLS posture without echoing credentials."""
    cleaned = raw_url.strip()
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _REDIS_SCHEMES:
        raise SharedStateConfigurationError(
            f"Unsupported shared state backend scheme '{scheme or 'empty'}' in {env_var}; expected redis:// or rediss://."
        )
    if scheme != "redis+unix" and not parsed.hostname:
        raise SharedStateConfigurationError(f"Shared state Redis URL in {env_var} must include a hostname.")
    require_tls = os.getenv("REQUIRE_SHARED_STATE_TLS", "false").strip().lower() in {"1", "true", "yes", "on"}
    if scheme == "redis":
        if require_tls or not _is_loopback_host(parsed.hostname):
            raise SharedStateConfigurationError(
                f"Plaintext redis:// in {env_var} is rejected for non-loopback hosts or when TLS is required; "
                "use rediss://."
            )
    return cleaned


def resolve_shared_state_redis_url() -> str | None:
    """Return the validated Redis URL for shared coordination state, or None if unset/local."""
    for env_var in ("SHARED_STATE_REDIS_URL", "RATE_LIMIT_STORAGE_URI", "UPSTASH_REDIS_URL", "REDIS_URL"):
        raw = (os.getenv(env_var) or "").strip()
        if not raw:
            continue
        scheme = urlparse(raw).scheme.lower()
        if scheme == "memory":
            continue
        return validate_shared_redis_url(raw, env_var=env_var)
    return None


def build_shared_kv_backend_from_env() -> RedisSharedKeyValueBackend | None:
    """Build a deployment-namespaced Redis shared KV backend from env, failing closed when required."""
    namespace = resolve_shared_state_namespace()
    redis_url = resolve_shared_state_redis_url()
    if redis_url is None:
        if is_shared_state_required():
            raise SharedStateConfigurationError(
                "Shared state is required (REQUIRE_SHARED_STATE/REQUIRE_SHARED_RATE_LIMIT_STORE=true) "
                "but no Redis URL (SHARED_STATE_REDIS_URL, RATE_LIMIT_STORAGE_URI, UPSTASH_REDIS_URL, or REDIS_URL) "
                "is configured."
            )
        return None
    return RedisSharedKeyValueBackend(redis_url, key_prefix=f"fardb:{namespace}:")


def validate_shared_state_posture(
    *,
    idempotency_shared: bool,
    replay_cache_shared: bool,
    rate_limiter_shared: bool = True,
    token_revocation_shared: bool = True,
) -> None:
    """Fail closed when multi-replica shared state is required but a store is process-local."""
    if not is_shared_state_required():
        return
    missing: list[str] = []
    if not idempotency_shared:
        missing.append("idempotency_store")
    if not replay_cache_shared:
        missing.append("nonce_replay_cache")
    if not rate_limiter_shared:
        missing.append("rate_limiter")
    if not token_revocation_shared:
        missing.append("token_revocation_store")
    if missing:
        raise SharedStateConfigurationError(
            "Shared state is required (REQUIRE_SHARED_STATE/REQUIRE_SHARED_RATE_LIMIT_STORE=true) "
            f"but the following stores are process-local: {', '.join(missing)}"
        )


def configure_runtime_shared_state(
    *,
    backend: SharedKeyValueBackend | None = None,
    verify_connectivity: bool = False,
) -> SharedKeyValueBackend | None:
    """Select and inject the shared backend in-place across auth revocation, idempotency, replay, and rate-limit stores."""
    from . import auth as auth_module
    from .idempotency import rebuild_idempotency_store
    from .rate_limit import classify_rate_limit_backend, limiter, resolve_rate_limit_storage_uri
    from .routers import ingestion as ingestion_router_module

    namespace = resolve_shared_state_namespace()
    resolved_backend = backend if backend is not None else build_shared_kv_backend_from_env()
    if verify_connectivity and isinstance(resolved_backend, RedisSharedKeyValueBackend):
        resolved_backend.ping()

    auth_module._TOKEN_REVOCATION_STORE.set_shared_backend(resolved_backend)
    rebuild_idempotency_store.set_shared_backend(resolved_backend)
    ingestion_router_module.ingestion_idempotency_store.set_shared_backend(resolved_backend)
    ingestion_router_module._shared_replay_cache.set_shared_backend(resolved_backend)

    # Mutate the EXISTING limiter instance in-place so all @limiter.limit(...) decorators stay bound.
    storage_uri = resolve_rate_limit_storage_uri()
    rate_limiter_shared = classify_rate_limit_backend(storage_uri) != "memory"
    if rate_limiter_shared:
        validate_shared_redis_url(storage_uri, env_var="RATE_LIMIT_STORAGE_URI")
    limiter.reconfigure_storage(storage_uri, key_prefix=f"fardb:{namespace}:rl:")

    validate_shared_state_posture(
        idempotency_shared=rebuild_idempotency_store.is_shared
        and ingestion_router_module.ingestion_idempotency_store.is_shared,
        replay_cache_shared=ingestion_router_module._shared_replay_cache.is_shared,
        rate_limiter_shared=rate_limiter_shared,
        token_revocation_shared=auth_module._TOKEN_REVOCATION_STORE.is_shared,
    )
    return resolved_backend
