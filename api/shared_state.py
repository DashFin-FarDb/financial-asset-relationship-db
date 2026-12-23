"""Cross-replica shared key-value backend abstraction and fail-closed posture checks (Objective 11)."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from typing import Protocol, runtime_checkable
from urllib.parse import urlparse

_REDIS_SCHEMES = frozenset({"redis", "rediss", "redis+unix"})


class SharedStateConfigurationError(RuntimeError):
    """Raised when multi-replica shared state is required but a store is process-local."""


class SharedStateUnavailableError(RuntimeError):
    """Raised when a configured shared state backend is unreachable or errors (fail-closed)."""


@runtime_checkable
class SharedKeyValueBackend(Protocol):
    """Minimal atomic compare-and-swap key-value interface for cross-replica coordination."""

    def get(self, key: str) -> str | None:
        """Return the current string value for ``key``, or ``None`` if absent/expired."""

    def set_if_absent(self, key: str, value: str, *, ttl_seconds: float | None = None) -> bool:
        """Atomically store ``value`` at ``key`` only if absent/expired; return True if stored."""

    def compare_and_swap(
        self,
        key: str,
        *,
        expected: str,
        new_value: str,
        ttl_seconds: float | None = None,
    ) -> bool:
        """Atomically replace ``key`` with ``new_value`` iff current value equals ``expected``."""

    def compare_and_delete(self, key: str, *, expected: str) -> bool:
        """Atomically delete ``key`` iff current value equals ``expected``."""


class InMemorySharedKeyValueBackend:
    """Thread-safe shared KV backend for multi-replica unit tests and single-process sharing."""

    def __init__(self, *, monotonic_clock: Callable[[], float] | None = None) -> None:
        """Initialize the in-memory shared KV backend."""
        self._clock = monotonic_clock or time.monotonic
        self._lock = threading.RLock()
        self._data: dict[str, tuple[str, float | None]] = {}

    def _prune_key_locked(self, key: str) -> None:
        entry = self._data.get(key)
        if entry is not None and entry[1] is not None and entry[1] <= self._clock():
            del self._data[key]

    def get(self, key: str) -> str | None:
        """Return the current value if present and unexpired."""
        with self._lock:
            self._prune_key_locked(key)
            entry = self._data.get(key)
            return entry[0] if entry is not None else None

    def set_if_absent(self, key: str, value: str, *, ttl_seconds: float | None = None) -> bool:
        """Atomically set ``key`` only if absent or expired."""
        with self._lock:
            self._prune_key_locked(key)
            if key in self._data:
                return False
            expiry = self._clock() + float(ttl_seconds) if ttl_seconds is not None else None
            self._data[key] = (value, expiry)
            return True

    def compare_and_swap(
        self,
        key: str,
        *,
        expected: str,
        new_value: str,
        ttl_seconds: float | None = None,
    ) -> bool:
        """Atomically swap ``key`` when current value equals ``expected``."""
        with self._lock:
            self._prune_key_locked(key)
            entry = self._data.get(key)
            if entry is None or entry[0] != expected:
                return False
            expiry = self._clock() + float(ttl_seconds) if ttl_seconds is not None else None
            self._data[key] = (new_value, expiry)
            return True

    def compare_and_delete(self, key: str, *, expected: str) -> bool:
        """Atomically delete ``key`` when current value equals ``expected``."""
        with self._lock:
            self._prune_key_locked(key)
            entry = self._data.get(key)
            if entry is None or entry[0] != expected:
                return False
            del self._data[key]
            return True

    def clear(self) -> None:
        """Remove all stored keys (for test isolation)."""
        with self._lock:
            self._data.clear()


_LUA_CAS = (
    "if redis.call('GET', KEYS[1]) == ARGV[1] then "
    "  if tonumber(ARGV[3]) > 0 then "
    "    redis.call('SET', KEYS[1], ARGV[2], 'PX', tonumber(ARGV[3])) "
    "  else "
    "    redis.call('SET', KEYS[1], ARGV[2]) "
    "  end "
    "  return 1 "
    "else return 0 end"
)

_LUA_CAD = "if redis.call('GET', KEYS[1]) == ARGV[1] then " "  return redis.call('DEL', KEYS[1]) " "else return 0 end"


class RedisSharedKeyValueBackend:
    """Atomic Redis-backed shared KV store using Lua CAS/CAD scripts (fail-closed on outages)."""

    def __init__(
        self,
        redis_url: str,
        *,
        socket_timeout: float = 2.0,
        key_prefix: str = "fardb:shared:",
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

    def set_if_absent(self, key: str, value: str, *, ttl_seconds: float | None = None) -> bool:
        """Atomically SET NX [PX] in Redis, raising SharedStateUnavailableError on failure."""
        try:
            px = max(1, int(ttl_seconds * 1000)) if ttl_seconds is not None else None
            return bool(self._client.set(self._k(key), value, nx=True, px=px))
        except Exception as exc:
            raise SharedStateUnavailableError(f"Shared state SET NX failed: {type(exc).__name__}") from exc

    def compare_and_swap(
        self,
        key: str,
        *,
        expected: str,
        new_value: str,
        ttl_seconds: float | None = None,
    ) -> bool:
        """Atomically compare-and-swap via Lua script in Redis."""
        try:
            px = max(1, int(ttl_seconds * 1000)) if ttl_seconds is not None else 0
            return bool(self._client.eval(_LUA_CAS, 1, self._k(key), expected, new_value, str(px)))
        except Exception as exc:
            raise SharedStateUnavailableError(f"Shared state CAS failed: {type(exc).__name__}") from exc

    def compare_and_delete(self, key: str, *, expected: str) -> bool:
        """Atomically compare-and-delete via Lua script in Redis."""
        try:
            return bool(self._client.eval(_LUA_CAD, 1, self._k(key), expected))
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


def resolve_shared_state_redis_url() -> str | None:
    """Return the configured Redis URL for shared coordination state, or None if unset/local."""
    for env_var in ("SHARED_STATE_REDIS_URL", "RATE_LIMIT_STORAGE_URI", "UPSTASH_REDIS_URL", "REDIS_URL"):
        raw = (os.getenv(env_var) or "").strip()
        if not raw:
            continue
        scheme = urlparse(raw).scheme.lower()
        if scheme in _REDIS_SCHEMES:
            return raw
        if scheme == "memory":
            continue
        raise SharedStateConfigurationError(
            f"Unsupported shared state backend scheme '{scheme}' in {env_var}; expected redis:// or rediss://."
        )
    return None


def build_shared_kv_backend_from_env(*, key_prefix: str = "fardb:shared:") -> RedisSharedKeyValueBackend | None:
    """Build a Redis shared KV backend from environment configuration, failing closed when required."""
    redis_url = resolve_shared_state_redis_url()
    if redis_url is None:
        if is_shared_state_required():
            raise SharedStateConfigurationError(
                "Shared state is required (REQUIRE_SHARED_STATE/REQUIRE_SHARED_RATE_LIMIT_STORE=true) "
                "but no Redis URL (SHARED_STATE_REDIS_URL, RATE_LIMIT_STORAGE_URI, UPSTASH_REDIS_URL, or REDIS_URL) "
                "is configured."
            )
        return None
    return RedisSharedKeyValueBackend(redis_url, key_prefix=key_prefix)


def validate_shared_state_posture(
    *,
    idempotency_shared: bool,
    replay_cache_shared: bool,
    rate_limiter_shared: bool = True,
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
    """Select and inject the shared backend into live idempotency, replay, and rate-limit boundaries."""
    from .idempotency import rebuild_idempotency_store
    from .rate_limit import build_limiter, classify_rate_limit_backend, resolve_rate_limit_storage_uri
    from .routers import ingestion as ingestion_router_module

    resolved_backend = backend if backend is not None else build_shared_kv_backend_from_env()
    if verify_connectivity and isinstance(resolved_backend, RedisSharedKeyValueBackend):
        resolved_backend.ping()

    rebuild_idempotency_store.set_shared_backend(resolved_backend)
    ingestion_router_module.ingestion_idempotency_store.set_shared_backend(resolved_backend)
    ingestion_router_module._shared_replay_cache.set_shared_backend(resolved_backend)

    # Re-evaluate rate limiter storage against current env when required or Redis-backed.
    storage_uri = resolve_rate_limit_storage_uri()
    rate_limiter_shared = classify_rate_limit_backend(storage_uri) != "memory"
    if is_shared_state_required() or rate_limiter_shared:
        from . import rate_limit as rate_limit_module

        rate_limit_module.limiter = build_limiter(storage_uri=storage_uri)

    validate_shared_state_posture(
        idempotency_shared=rebuild_idempotency_store.is_shared
        and ingestion_router_module.ingestion_idempotency_store.is_shared,
        replay_cache_shared=ingestion_router_module._shared_replay_cache.is_shared,
        rate_limiter_shared=rate_limiter_shared,
    )
    return resolved_backend
