"""Thread-safe, TTL-bounded HTTP Idempotency-Key store for mutating API endpoints."""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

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
    ) -> None:
        """Initialize the idempotency store with bounded TTL and capacity."""
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        self._ttl = timedelta(seconds=ttl_seconds)
        self._max_entries = max_entries
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self._entries: dict[tuple[str, str, str], _IdempotencyEntry] = {}
        self._reservation_seq = 0

    def _next_reservation_id_locked(self) -> str:
        self._reservation_seq += 1
        return f"res-{self._reservation_seq}"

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
                record_rebuild_idempotency("conflict")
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
        reservation_id: str | None = None,
    ) -> bool:
        """Record a completed response for replay within the TTL window.

        When ``reservation_id`` is supplied, only the matching live in-progress reservation
        may transition to completed; stale completions are ignored and return ``False``.
        """
        now = self._clock()
        composite = (scope, actor, key)
        with self._lock:
            self._prune_expired_locked(now)
            existing = self._entries.get(composite)
            if reservation_id is not None:
                if existing is None or not existing.in_progress or existing.reservation_id != reservation_id:
                    return False
                effective_reservation_id: str | None = reservation_id
            else:
                if existing is None:
                    self._evict_completed_for_capacity_locked()
                    effective_reservation_id = self._next_reservation_id_locked()
                else:
                    effective_reservation_id = existing.reservation_id

            if composite in self._entries:
                del self._entries[composite]
            self._entries[composite] = _IdempotencyEntry(
                fingerprint=fingerprint,
                in_progress=False,
                expires_at=now + self._ttl,
                response=response,
                reservation_id=effective_reservation_id,
            )
            return True

    def abort(
        self,
        *,
        scope: str,
        actor: str,
        key: str,
        reservation_id: str | None = None,
    ) -> bool:
        """Release an in-progress reservation when the underlying operation fails.

        When ``reservation_id`` is supplied, only the matching live in-progress reservation
        is released; stale aborts for an earlier reservation are ignored and return ``False``.
        """
        composite = (scope, actor, key)
        with self._lock:
            existing = self._entries.get(composite)
            if existing is None or not existing.in_progress:
                return False
            if reservation_id is not None and existing.reservation_id != reservation_id:
                return False
            del self._entries[composite]
            return True

    def clear(self) -> None:
        """Clear all stored entries (primarily for tests)."""
        with self._lock:
            self._entries.clear()


rebuild_idempotency_store = IdempotencyStore()
