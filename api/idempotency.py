"""Thread-safe, TTL- and capacity-bounded HTTP Idempotency-Key store for mutating API endpoints."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from .shared_state import SharedKeyValueBackend, SharedStateCapacityError, SharedStateUnavailableError

logger = logging.getLogger(__name__)

UTC = timezone.utc

MAX_IDEMPOTENCY_KEY_LENGTH = 128
DEFAULT_IDEMPOTENCY_MAX_BYTES = 16 * 1024 * 1024
_IDEMPOTENCY_KEY_PATTERN = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")


class InvalidIdempotencyKeyError(ValueError):
    """Raised when an Idempotency-Key header is malformed or exceeds length bounds."""


class IdempotencyConflictError(RuntimeError):
    """Raised when an Idempotency-Key is reused with different parameters or while in progress."""


class IdempotencyStoreSaturatedError(RuntimeError):
    """Raised when the idempotency store hits entry or byte capacity without evicting live or unexpired entries."""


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
    size_bytes: int = 0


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


def _serialize_response_value(response: Any) -> Any:
    """Serialize Pydantic response models or plain JSON values deterministically."""
    if hasattr(response, "model_dump"):
        return response.model_dump(mode="json")
    # Validate JSON serializability upfront.
    json.dumps(response, sort_keys=True)
    return response


def _reconstruct_response_value(raw_response: Any, response_model: type[Any] | None) -> Any:
    """Reconstruct and validate a typed response model on replay when requested."""
    if response_model is None or raw_response is None:
        return raw_response
    if isinstance(raw_response, response_model):
        return raw_response
    if hasattr(response_model, "model_validate"):
        return response_model.model_validate(raw_response)
    return raw_response


def _encode_shared_entry(
    *,
    fingerprint: str,
    in_progress: bool,
    reservation_id: str,
    response: Any,
) -> str:
    """Canonical JSON encoding shared by reservation creation, renewal, completion, and abort."""
    return json.dumps(
        {
            "fingerprint": fingerprint,
            "in_progress": in_progress,
            "reservation_id": reservation_id,
            "response": response,
        },
        sort_keys=True,
    )


class ReservationLeaseKeeper:
    """Daemon heartbeat keeping a live shared idempotency reservation owned beyond its lease."""

    def __init__(
        self,
        store: IdempotencyStore,
        *,
        scope: str,
        actor: str,
        key: str,
        fingerprint: str,
        reservation_id: str | None,
        renew_interval_seconds: float | None = None,
    ) -> None:
        """Initialize the lease keeper; no-op when reservation_id is None or store is local."""
        self._store = store
        self._scope = scope
        self._actor = actor
        self._key = key
        self._fingerprint = fingerprint
        self._reservation_id = reservation_id
        lease = store.in_progress_lease_seconds
        default_interval = max(0.05, (lease / 3.0) if lease is not None else 30.0)
        self._interval = renew_interval_seconds if renew_interval_seconds is not None else default_interval
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.lease_lost = False
        self.renew_count = 0

    def __enter__(self) -> ReservationLeaseKeeper:
        """Start background CAS lease renewal when backed by a shared store."""
        if self._reservation_id and self._store.is_shared and self._store.in_progress_lease_seconds is not None:
            self._thread = threading.Thread(target=self._run, name="idempotency-lease-keeper", daemon=True)
            self._thread.start()
        return self

    def _run(self) -> None:
        assert self._reservation_id is not None
        while not self._stop_event.wait(self._interval):
            try:
                renewed = self._store.renew_reservation(
                    scope=self._scope,
                    actor=self._actor,
                    key=self._key,
                    fingerprint=self._fingerprint,
                    reservation_id=self._reservation_id,
                )
                if renewed:
                    self.renew_count += 1
                else:
                    self.lease_lost = True
                    return
            except SharedStateUnavailableError:
                logger.warning("Shared idempotency lease renewal failed due to backend outage; will retry.")
            except Exception:
                logger.warning("Unexpected error renewing shared idempotency lease.", exc_info=True)
                return

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        """Stop lease renewal cleanly before completion/abort."""
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)


class IdempotencyStore:
    """Thread-safe TTL- and capacity-bounded idempotency store with optional cross-replica shared backend."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 3600.0,
        max_entries: int = 1024,
        max_bytes: int = DEFAULT_IDEMPOTENCY_MAX_BYTES,
        clock: Callable[[], datetime] | None = None,
        shared_backend: SharedKeyValueBackend | None = None,
        namespace: str = "default",
        in_progress_lease_seconds: float | None = 900.0,
    ) -> None:
        """Initialize the idempotency store with bounded TTL, entry/byte capacity, and optional shared backend."""
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        if max_bytes < 1:
            raise ValueError("max_bytes must be >= 1")
        if in_progress_lease_seconds is not None and in_progress_lease_seconds <= 0:
            raise ValueError("in_progress_lease_seconds must be > 0")
        self._ttl = timedelta(seconds=ttl_seconds)
        self._ttl_seconds = float(ttl_seconds)
        self._in_progress_lease_seconds = (
            float(in_progress_lease_seconds) if in_progress_lease_seconds is not None else None
        )
        self._namespace = namespace.strip() or "default"
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._clock = clock or (lambda: datetime.now(UTC))
        self._shared_backend = shared_backend
        self._lock = threading.RLock()
        self._entries: dict[tuple[str, str, str], _IdempotencyEntry] = {}

    @property
    def is_shared(self) -> bool:
        """Return True when backed by a cross-replica shared backend."""
        return self._shared_backend is not None

    @property
    def in_progress_lease_seconds(self) -> float | None:
        """Return the configured shared in-progress lease duration (seconds)."""
        return self._in_progress_lease_seconds

    def set_shared_backend(self, backend: SharedKeyValueBackend | None) -> None:
        """Attach or replace the shared cross-replica backend."""
        with self._lock:
            self._shared_backend = backend

    def _bucket_name(self) -> str:
        return f"idem:{self._namespace}"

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
        response_model: type[Any] | None = None,
    ) -> IdempotencyReservation:
        backend = self._shared_backend
        assert backend is not None
        from .metrics import record_rebuild_idempotency

        skey = self._shared_key(scope, actor, key)
        reservation_id = self._new_reservation_id()
        payload = _encode_shared_entry(
            fingerprint=fingerprint,
            in_progress=True,
            reservation_id=reservation_id,
            response=None,
        )
        try:
            acquired = backend.set_if_absent(
                skey,
                payload,
                ttl_seconds=None,
                bucket=self._bucket_name(),
                max_entries=self._max_entries,
                max_bytes=self._max_bytes,
            )
        except SharedStateCapacityError as exc:
            record_rebuild_idempotency("saturated")
            raise IdempotencyStoreSaturatedError(str(exc)) from exc

        if acquired:
            record_rebuild_idempotency("miss")
            return IdempotencyReservation(is_replay=False, response=None, reservation_id=reservation_id)

        raw_existing = backend.get(skey)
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
        reconstructed = _reconstruct_response_value(existing.get("response"), response_model)
        return IdempotencyReservation(
            is_replay=True,
            response=reconstructed,
            reservation_id=existing.get("reservation_id"),
        )

    def _next_reservation_id_locked(self) -> str:
        return self._new_reservation_id()

    def _prune_expired_locked(self, now: datetime) -> None:
        expired = [k for k, entry in self._entries.items() if not entry.in_progress and entry.expires_at <= now]
        for k in expired:
            del self._entries[k]

    def _local_entry_bytes(
        self,
        *,
        fingerprint: str,
        in_progress: bool,
        reservation_id: str | None,
        response: Any,
    ) -> int:
        try:
            serialized = _serialize_response_value(response) if response is not None else None
            encoded = _encode_shared_entry(
                fingerprint=fingerprint,
                in_progress=in_progress,
                reservation_id=reservation_id or "",
                response=serialized,
            )
            return len(encoded.encode("utf-8"))
        except (TypeError, ValueError):
            fallback = _encode_shared_entry(
                fingerprint=fingerprint,
                in_progress=in_progress,
                reservation_id=reservation_id or "",
                response=repr(response),
            )
            return len(fallback.encode("utf-8"))

    def _check_local_capacity_locked(self, *, additional_entries: int, delta_bytes: int) -> None:
        if additional_entries > 0 and len(self._entries) + additional_entries > self._max_entries:
            raise IdempotencyStoreSaturatedError(
                "Idempotency store entry capacity reached; unexpired entries cannot be evicted."
            )
        if delta_bytes > 0:
            current_bytes = sum(entry.size_bytes for entry in self._entries.values())
            if current_bytes + delta_bytes > self._max_bytes:
                raise IdempotencyStoreSaturatedError(
                    "Idempotency store byte capacity reached; unexpired entries cannot be evicted."
                )

    def begin_reservation(
        self,
        *,
        scope: str,
        actor: str,
        key: str,
        fingerprint: str,
        response_model: type[Any] | None = None,
    ) -> IdempotencyReservation:
        """Begin or replay an idempotent operation and return reservation metadata.

        Neither live in-progress reservations nor unexpired completed replay entries are
        evicted under capacity pressure; only expired completed entries are pruned. If all
        slots or byte budget are occupied, this fails closed by raising
        ``IdempotencyStoreSaturatedError``.
        """
        if self._shared_backend is not None:
            return self._begin_shared_reservation(
                scope=scope,
                actor=actor,
                key=key,
                fingerprint=fingerprint,
                response_model=response_model,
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

            reservation_id = self._next_reservation_id_locked()
            entry_bytes = self._local_entry_bytes(
                fingerprint=fingerprint,
                in_progress=True,
                reservation_id=reservation_id,
                response=None,
            )
            try:
                self._check_local_capacity_locked(additional_entries=1, delta_bytes=entry_bytes)
            except IdempotencyStoreSaturatedError:
                record_rebuild_idempotency("saturated")
                raise

            self._entries[composite] = _IdempotencyEntry(
                fingerprint=fingerprint,
                in_progress=True,
                expires_at=now + self._ttl,
                response=None,
                reservation_id=reservation_id,
                size_bytes=entry_bytes,
            )
            record_rebuild_idempotency("miss")
            return IdempotencyReservation(
                is_replay=False,
                response=None,
                reservation_id=reservation_id,
            )

    def renew_reservation(
        self,
        *,
        scope: str,
        actor: str,
        key: str,
        fingerprint: str,
        reservation_id: str,
    ) -> bool:
        """Verify and touch a live shared in-progress reservation via CAS without TTL auto-eviction."""
        if not reservation_id:
            return False
        backend = self._shared_backend
        if backend is None:
            return True
        skey = self._shared_key(scope, actor, key)
        expected = _encode_shared_entry(
            fingerprint=fingerprint,
            in_progress=True,
            reservation_id=reservation_id,
            response=None,
        )
        return backend.compare_and_swap(
            skey,
            expected=expected,
            new_value=expected,
            ttl_seconds=None,
            bucket=self._bucket_name(),
            max_bytes=self._max_bytes,
        )

    def reconcile_orphaned_reservation(
        self,
        *,
        scope: str,
        actor: str,
        key: str,
        expected_reservation_id: str,
    ) -> bool:
        """Explicitly release an orphaned in-progress reservation after proving non-execution/rollback.

        Live reservations never auto-expire by timeout; callers must invoke this explicitly
        only after external reconciliation proves the previous worker did not commit.
        """
        return self.abort(
            scope=scope,
            actor=actor,
            key=key,
            reservation_id=expected_reservation_id,
        )

    def begin(
        self,
        *,
        scope: str,
        actor: str,
        key: str,
        fingerprint: str,
    ) -> tuple[bool, Any]:
        """Begin or replay an idempotent operation."""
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
        backend = self._shared_backend
        if backend is not None:
            skey = self._shared_key(scope, actor, key)
            expected = _encode_shared_entry(
                fingerprint=fingerprint,
                in_progress=True,
                reservation_id=reservation_id,
                response=None,
            )
            serialized = _serialize_response_value(response)
            completed = _encode_shared_entry(
                fingerprint=fingerprint,
                in_progress=False,
                reservation_id=reservation_id,
                response=serialized,
            )
            try:
                return backend.compare_and_swap(
                    skey,
                    expected=expected,
                    new_value=completed,
                    ttl_seconds=self._ttl_seconds,
                    bucket=self._bucket_name(),
                    max_bytes=self._max_bytes,
                )
            except SharedStateCapacityError as exc:
                raise IdempotencyStoreSaturatedError(str(exc)) from exc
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
            completed_bytes = self._local_entry_bytes(
                fingerprint=fingerprint,
                in_progress=False,
                reservation_id=reservation_id,
                response=response,
            )
            self._check_local_capacity_locked(
                additional_entries=0,
                delta_bytes=completed_bytes - existing.size_bytes,
            )
            del self._entries[composite]
            self._entries[composite] = _IdempotencyEntry(
                fingerprint=fingerprint,
                in_progress=False,
                expires_at=now + self._ttl,
                response=response,
                reservation_id=reservation_id,
                size_bytes=completed_bytes,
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
        backend = self._shared_backend
        if backend is not None:
            skey = self._shared_key(scope, actor, key)
            raw_existing = backend.get(skey)
            if raw_existing is None:
                return False
            existing_obj = json.loads(raw_existing)
            if not existing_obj.get("in_progress") or existing_obj.get("reservation_id") != reservation_id:
                return False
            return backend.compare_and_delete(skey, expected=raw_existing, bucket=self._bucket_name())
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
