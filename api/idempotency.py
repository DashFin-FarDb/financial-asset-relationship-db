"""Thread-safe, TTL-bounded HTTP Idempotency-Key store for mutating API endpoints."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from .shared_state import SharedKeyValueBackend, SharedStateUnavailableError

UTC = timezone.utc

MAX_IDEMPOTENCY_KEY_LENGTH = 128
_IDEMPOTENCY_KEY_PATTERN = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")


class InvalidIdempotencyKeyError(ValueError):
    """Raised when an Idempotency-Key header is malformed or exceeds length bounds."""


class IdempotencyConflictError(RuntimeError):
    """Raised when an Idempotency-Key is reused with different parameters or while in progress."""


class IdempotencyStoreSaturatedError(RuntimeError):
    """Raised when the idempotency store is full of active in-progress reservations."""


@dataclass(frozen=True)
class IdempotencyReservation:
    """Result of beginning an idempotent operation, including a fencing token for new reservations."""

    is_replay: bool
    response: Any = None
    reservation_id: str | None = None


@dataclass(frozen=True)
class _IdempotencyEntry:
    fingerprint: str
    in_progress: bool
    expires_at: datetime
    response: Any = None
    reservation_id: str | None = None


def normalize_idempotency_key(raw_key: str | None) -> str | None:
    """Validate and normalize an optional Idempotency-Key header value."""
    if raw_key is None:
        return None
    cleaned = raw_key.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_IDEMPOTENCY_KEY_LENGTH or not _IDEMPOTENCY_KEY_PATTERN.fullmatch(cleaned):
        raise InvalidIdempotencyKeyError("Idempotency-Key must be 1-128 characters using only [A-Za-z0-9._:@/-].")
    return cleaned


def fingerprint_request(*parts: str) -> str:
    """Build a deterministic SHA-256 fingerprint for idempotency conflict detection."""
    hasher = hashlib.sha256()
    for part in parts:
        hasher.update(part.encode("utf-8"))
        hasher.update(b"\x1f")
    return hasher.hexdigest()


class IdempotencyStore:
    """Thread-safe TTL-bounded in-memory idempotency store with automatic expiry pruning."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 3600.0,
        max_entries: int = 1024,
        clock: Callable[[], datetime] | None = None,
        shared_backend: SharedKeyValueBackend | None = None,
        namespace: str = "default",
        in_progress_lease_seconds: float | None = 900.0,
    ) -> None:
        """Initialize the idempotency store with bounded TTL, capacity, and optional shared backend."""
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        if in_progress_lease_seconds is not None and in_progress_lease_seconds <= 0:
            raise ValueError("in_progress_lease_seconds must be > 0")
        self._ttl = timedelta(seconds=ttl_seconds)
        self._ttl_seconds = float(ttl_seconds)
        self._in_progress_lease_seconds = (
            float(in_progress_lease_seconds) if in_progress_lease_seconds is not None else None
        )
        self._namespace = namespace.strip() or "default"
        self._max_entries = max_entries
        self._clock = clock or (lambda: datetime.now(UTC))
        self._shared_backend = shared_backend
        self._lock = threading.RLock()
        self._entries: dict[tuple[str, str, str], _IdempotencyEntry] = {}

    @property
    def is_shared(self) -> bool:
        """Return True when backed by a cross-replica shared backend."""
        return self._shared_backend is not None

    def set_shared_backend(self, backend: SharedKeyValueBackend | None) -> None:
        """Attach or replace the shared cross-replica backend."""
        with self._lock:
            self._shared_backend = backend

    def _shared_key(self, scope: str, actor: str, key: str) -> str:
        digest = hashlib.sha256(f"{self._namespace}\x1f{scope}\x1f{actor}\x1f{key}".encode()).hexdigest()
        return f"idem:{self._namespace}:{digest}"

    @staticmethod
    def _new_reservation_id() -> str:
        return f"res-{os.getpid()}-{uuid4().hex}"

    def _begin_shared_reservation(
        self,
        *,
        scope: str,
        actor: str,
        key: str,
        fingerprint: str,
    ) -> IdempotencyReservation:
        assert self._shared_backend is not None
        from .metrics import record_rebuild_idempotency

        skey = self._shared_key(scope, actor, key)
        reservation_id = self._new_reservation_id()
        payload = json.dumps(
            {
                "fingerprint": fingerprint,
                "in_progress": True,
                "reservation_id": reservation_id,
                "response": None,
            },
            sort_keys=True,
        )
        if self._shared_backend.set_if_absent(skey, payload, ttl_seconds=self._in_progress_lease_seconds):
            record_rebuild_idempotency("miss")
            return IdempotencyReservation(is_replay=False, response=None, reservation_id=reservation_id)

        raw_existing = self._shared_backend.get(skey)
        if raw_existing is None:
            raise SharedStateUnavailableError("Shared idempotency entry vanished during reservation check.")
        existing = json.loads(raw_existing)
        if existing.get("fingerprint") != fingerprint:
            record_rebuild_idempotency("conflict")
            raise IdempotencyConflictError("Idempotency-Key was already used with different request parameters.")
        if existing.get("in_progress"):
            record_rebuild_idempotency("conflict")
            raise IdempotencyConflictError("A request with this Idempotency-Key is already in progress.")
        record_rebuild_idempotency("hit")
        return IdempotencyReservation(
            is_replay=True,
            response=existing.get("response"),
            reservation_id=existing.get("reservation_id"),
        )

    def _next_reservation_id_locked(self) -> str:
        return self._new_reservation_id()

    def _prune_expired_locked(self, now: datetime) -> None:
        expired = [k for k, entry in self._entries.items() if not entry.in_progress and entry.expires_at <= now]
        for k in expired:
            del self._entries[k]

    def _evict_completed_for_capacity_locked(self) -> None:
        while len(self._entries) >= self._max_entries:
            evict_key = next(
                (k for k, entry in self._entries.items() if not entry.in_progress),
                None,
            )
            if evict_key is None:
                raise IdempotencyStoreSaturatedError("Idempotency store is saturated with active in-progress requests.")
            del self._entries[evict_key]

    def begin_reservation(
        self,
        *,
        scope: str,
        actor: str,
        key: str,
        fingerprint: str,
    ) -> IdempotencyReservation:
        """Begin or replay an idempotent operation and return reservation metadata.

        Live in-progress reservations are never evicted due to TTL expiry or capacity
        pressure. If all slots are occupied by live in-progress reservations, this fails
        closed by raising ``IdempotencyStoreSaturatedError``.
        """
        if self._shared_backend is not None:
            return self._begin_shared_reservation(
                scope=scope,
                actor=actor,
                key=key,
                fingerprint=fingerprint,
            )
        now = self._clock()
        composite = (scope, actor, key)
        from .metrics import record_rebuild_idempotency

        with self._lock:
            self._prune_expired_locked(now)
            existing = self._entries.get(composite)
            if existing is not None:
                if existing.fingerprint != fingerprint:
                    record_rebuild_idempotency("conflict")
                    raise IdempotencyConflictError(
                        "Idempotency-Key was already used with different request parameters."
                    )
                if existing.in_progress:
                    record_rebuild_idempotency("conflict")
                    raise IdempotencyConflictError("A request with this Idempotency-Key is already in progress.")
                record_rebuild_idempotency("hit")
                return IdempotencyReservation(
                    is_replay=True,
                    response=existing.response,
                    reservation_id=existing.reservation_id,
                )

            try:
                self._evict_completed_for_capacity_locked()
            except IdempotencyStoreSaturatedError:
                record_rebuild_idempotency("saturated")
                raise

            reservation_id = self._next_reservation_id_locked()
            self._entries[composite] = _IdempotencyEntry(
                fingerprint=fingerprint,
                in_progress=True,
                expires_at=now + self._ttl,
                response=None,
                reservation_id=reservation_id,
            )
            record_rebuild_idempotency("miss")
            return IdempotencyReservation(
                is_replay=False,
                response=None,
                reservation_id=reservation_id,
            )

    def begin(
        self,
        *,
        scope: str,
        actor: str,
        key: str,
        fingerprint: str,
    ) -> tuple[bool, Any]:
        """Begin or replay an idempotent operation.

        Returns ``(is_replay, cached_response)``. Raises ``IdempotencyConflictError`` if the
        key is currently in progress or was previously used with a different fingerprint, or
        ``IdempotencyStoreSaturatedError`` if all slots are held by active in-progress entries.
        """
        reservation = self.begin_reservation(
            scope=scope,
            actor=actor,
            key=key,
            fingerprint=fingerprint,
        )
        return reservation.is_replay, reservation.response

    def complete(
        self,
        *,
        scope: str,
        actor: str,
        key: str,
        fingerprint: str,
        response: Any,
        reservation_id: str,
    ) -> bool:
        """Record a completed response for replay within the TTL window.

        Requires the matching live in-progress ``reservation_id`` and request ``fingerprint``.
        Stale, mismatched, or already-completed finalization attempts are ignored without
        mutation and return ``False``.
        """
        if not reservation_id:
            return False
        if self._shared_backend is not None:
            skey = self._shared_key(scope, actor, key)
            expected = json.dumps(
                {
                    "fingerprint": fingerprint,
                    "in_progress": True,
                    "reservation_id": reservation_id,
                    "response": None,
                },
                sort_keys=True,
            )
            completed = json.dumps(
                {
                    "fingerprint": fingerprint,
                    "in_progress": False,
                    "reservation_id": reservation_id,
                    "response": response,
                },
                sort_keys=True,
            )
            return self._shared_backend.compare_and_swap(
                skey,
                expected=expected,
                new_value=completed,
                ttl_seconds=self._ttl_seconds,
            )
        now = self._clock()
        composite = (scope, actor, key)
        with self._lock:
            self._prune_expired_locked(now)
            existing = self._entries.get(composite)
            if (
                existing is None
                or not existing.in_progress
                or existing.reservation_id != reservation_id
                or existing.fingerprint != fingerprint
            ):
                return False
            del self._entries[composite]
            self._entries[composite] = _IdempotencyEntry(
                fingerprint=fingerprint,
                in_progress=False,
                expires_at=now + self._ttl,
                response=response,
                reservation_id=reservation_id,
            )
            return True

    def abort(
        self,
        *,
        scope: str,
        actor: str,
        key: str,
        reservation_id: str,
    ) -> bool:
        """Release an in-progress reservation when the underlying operation fails.

        Requires the matching live in-progress ``reservation_id``. Stale or mismatched
        aborts are ignored without mutation and return ``False``.
        """
        if not reservation_id:
            return False
        if self._shared_backend is not None:
            skey = self._shared_key(scope, actor, key)
            raw_existing = self._shared_backend.get(skey)
            if raw_existing is None:
                return False
            existing_obj = json.loads(raw_existing)
            if not existing_obj.get("in_progress") or existing_obj.get("reservation_id") != reservation_id:
                return False
            return self._shared_backend.compare_and_delete(skey, expected=raw_existing)
        composite = (scope, actor, key)
        with self._lock:
            existing = self._entries.get(composite)
            if existing is None or not existing.in_progress or existing.reservation_id != reservation_id:
                return False
            del self._entries[composite]
            return True

    def clear(self) -> None:
        """Clear all stored entries (primarily for tests)."""
        with self._lock:
            self._entries.clear()


rebuild_idempotency_store = IdempotencyStore(namespace="rebuild")
