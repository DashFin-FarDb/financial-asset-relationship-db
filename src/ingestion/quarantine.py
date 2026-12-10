"""Tamper-evident, hash-chained, digest-only Quarantine Ledger for GRAC Ingestion Airlock.

Honors GRAC v1 Invariant 5 (Zero Evidence Body Custody):
Quarantine receipts store only ``raw_packet_sha256``, bounded source/transport tags,
stable reason codes, sanitized field diagnostics, and candidate entity IDs — NEVER raw
untrusted payload blobs, PII, or credential fragments.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.ingestion.entity_resolver import EntityCandidateScore
from src.ingestion.security import PathConfinementError, has_secret_pattern, sanitize_field_path

UTC = timezone.utc
QUARANTINE_SCHEMA_VERSION_V1 = "grac.ingest.quarantine.v1"
QUARANTINE_SCHEMA_VERSION_V2 = "grac.ingest.quarantine.v2"
QUARANTINE_SCHEMA_VERSION = QUARANTINE_SCHEMA_VERSION_V2
SUPPORTED_QUARANTINE_SCHEMA_VERSIONS = frozenset({QUARANTINE_SCHEMA_VERSION_V1, QUARANTINE_SCHEMA_VERSION_V2})
QUARANTINE_HASH_DOMAIN = "grac.ingest.quarantine.receipt.v1"
GENESIS_PREV_HASH = "0" * 64
DEFAULT_TENANT_ID = "default"

_SAFE_REASON_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_SAFE_TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MappingOrAny = Any


def resolve_confined_spool_path(
    spool_path: str | Path,
    *,
    allowed_root: str | Path | None = None,
) -> Path:
    """Validate and resolve a quarantine spool path, blocking null bytes, symlinks, and traversal."""
    raw_str = str(spool_path)
    if not raw_str.strip() or "\x00" in raw_str:
        raise PathConfinementError("invalid_quarantine_spool_path")

    candidate = Path(raw_str)
    if ".." in candidate.parts:
        raise PathConfinementError("quarantine_spool_traversal_forbidden")
    if candidate.is_symlink():
        raise PathConfinementError("quarantine_spool_symlink_forbidden")

    resolved = candidate.resolve(strict=False)
    if allowed_root is not None:
        root_resolved = Path(allowed_root).resolve(strict=True)
        if not resolved.is_relative_to(root_resolved):
            raise PathConfinementError("quarantine_spool_escapes_allowed_root")

    if resolved.exists() and (resolved.is_symlink() or not resolved.is_file()):
        raise PathConfinementError("quarantine_spool_not_regular_file")
    return resolved


_WINDOWS_VIRTUAL_LOCK_OFFSET = 0x4000_0000


@contextmanager
def _locked_spool(path: Path | None):
    """Serialize cooperating writers across processes on the spool file itself.

    On Windows, locks a 1-byte virtual offset at ``0x4000_0000`` (beyond data bytes) so
    mandatory byte-range locks never block in-lock reads of ``0..st_size``.
    """
    if path is None:
        yield None
        return

    safe_path = resolve_confined_spool_path(path)
    safe_path.parent.mkdir(parents=True, exist_ok=True)
    spool_fd = os.open(os.fspath(safe_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(spool_fd, 0o600)
        if os.name == "nt":
            import msvcrt

            os.lseek(spool_fd, _WINDOWS_VIRTUAL_LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(spool_fd, msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl

            fcntl.flock(spool_fd, fcntl.LOCK_EX)
        try:
            yield spool_fd
        finally:
            if os.name == "nt":
                os.lseek(spool_fd, _WINDOWS_VIRTUAL_LOCK_OFFSET, os.SEEK_SET)
                msvcrt.locking(spool_fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
            else:
                fcntl.flock(spool_fd, fcntl.LOCK_UN)
    finally:
        os.close(spool_fd)


def _format_canonical_utc(dt: datetime) -> str:
    """Format a timezone-aware datetime as canonical ISO-8601 UTC with 6 fractional digits."""
    utc_dt = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _canonical_json_bytes(payload: MappingOrAny) -> bytes:
    """Serialize ``payload`` without floats, with sorted keys and compact separators."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )


@dataclass(frozen=True, slots=True)
class QuarantineCandidateSummary:
    """Sanitized entity candidate score recorded on an ambiguous/low-confidence quarantine receipt."""

    entity_id: str
    score_bp: int
    tier: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize candidate summary to canonical dict."""
        return {
            "entity_id": self.entity_id,
            "score_bp": int(self.score_bp),
            "tier": int(self.tier),
        }


def _normalize_tenant_id(tenant_id: str | None) -> str:
    """Normalize and validate a quarantine receipt tenant identifier."""
    if tenant_id is None:
        return DEFAULT_TENANT_ID
    if not isinstance(tenant_id, str):
        raise ValueError("tenant_id must be a string")
    cleaned = tenant_id.strip().lower()
    if not cleaned or not _SAFE_TENANT_RE.fullmatch(cleaned) or has_secret_pattern(cleaned):
        raise ValueError(
            "Invalid tenant_id format: must be 1-64 lowercase alphanumeric, hyphen, or underscore characters"
        )
    return cleaned


@dataclass(frozen=True, slots=True)
class QuarantineReceipt:
    """Immutable, domain-separated hash-chained quarantine record."""

    schema_version: str
    receipt_id: str
    sequence: int
    recorded_at_utc: str
    source_id: str
    transport: str
    raw_packet_sha256: str
    reason_code: str
    diagnostics: tuple[str, ...]
    candidates: tuple[QuarantineCandidateSummary, ...]
    prev_receipt_sha256: str
    receipt_sha256: str
    tenant_id: str = DEFAULT_TENANT_ID
    _has_explicit_tenant_id: bool = field(default=True, repr=False, compare=False)

    def payload_without_hash(self) -> dict[str, Any]:
        """Return canonical dict representation excluding ``receipt_sha256``."""
        payload: dict[str, Any] = {
            "candidates": [c.to_dict() for c in self.candidates],
            "diagnostics": list(self.diagnostics),
            "prev_receipt_sha256": self.prev_receipt_sha256,
            "raw_packet_sha256": self.raw_packet_sha256,
            "reason_code": self.reason_code,
            "receipt_id": self.receipt_id,
            "recorded_at_utc": self.recorded_at_utc,
            "schema_version": self.schema_version,
            "sequence": int(self.sequence),
            "source_id": self.source_id,
            "transport": self.transport,
        }
        if self._has_explicit_tenant_id:
            payload["tenant_id"] = self.tenant_id
        return payload

    def to_dict(self) -> dict[str, Any]:
        """Return full canonical dict including ``receipt_sha256``."""
        data = self.payload_without_hash()
        data["receipt_sha256"] = self.receipt_sha256
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> QuarantineReceipt:
        """Reconstruct a ``QuarantineReceipt`` from parsed JSON dict."""
        if not isinstance(raw, dict):
            raise ValueError("Quarantine receipt JSON must be an object")
        raw_candidates = raw.get("candidates", [])
        if not isinstance(raw_candidates, list):
            raise ValueError("Invalid candidates list in quarantine receipt")
        candidates = tuple(
            QuarantineCandidateSummary(
                entity_id=str(item["entity_id"]),
                score_bp=int(item["score_bp"]),
                tier=int(item["tier"]),
            )
            for item in raw_candidates
        )
        raw_diag = raw.get("diagnostics", [])
        if not isinstance(raw_diag, list):
            raise ValueError("Invalid diagnostics list in quarantine receipt")
        has_explicit_tenant = "tenant_id" in raw
        if has_explicit_tenant:
            raw_tenant = raw["tenant_id"]
            if not isinstance(raw_tenant, str):
                raise ValueError("Invalid tenant_id in quarantine receipt")
            tenant_id = _normalize_tenant_id(raw_tenant)
            if tenant_id != raw_tenant:
                raise ValueError("Noncanonical tenant_id in quarantine receipt")
        else:
            tenant_id = DEFAULT_TENANT_ID
        return cls(
            schema_version=str(raw["schema_version"]),
            receipt_id=str(raw["receipt_id"]),
            sequence=int(raw["sequence"]),
            recorded_at_utc=str(raw["recorded_at_utc"]),
            source_id=str(raw["source_id"]),
            transport=str(raw["transport"]),
            raw_packet_sha256=str(raw["raw_packet_sha256"]),
            reason_code=str(raw["reason_code"]),
            diagnostics=tuple(str(d) for d in raw_diag),
            candidates=candidates,
            prev_receipt_sha256=str(raw["prev_receipt_sha256"]),
            receipt_sha256=str(raw["receipt_sha256"]),
            tenant_id=tenant_id,
            _has_explicit_tenant_id=has_explicit_tenant,
        )


def compute_quarantine_receipt_hash(payload_without_hash: dict[str, Any]) -> str:
    """Compute domain-separated SHA-256 digest for a quarantine receipt."""
    envelope = {
        "domain": QUARANTINE_HASH_DOMAIN,
        "payload": payload_without_hash,
    }
    return hashlib.sha256(_canonical_json_bytes(envelope)).hexdigest()


def _validate_single_receipt_link(
    receipt: QuarantineReceipt,
    *,
    expected_seq: int | None,
    expected_prev: str | None,
) -> str | None:
    """Validate one receipt's schema, packet digest, sequence link, and self-hash."""
    if receipt.schema_version not in SUPPORTED_QUARANTINE_SCHEMA_VERSIONS:
        return f"unsupported_schema_version_at_seq_{receipt.sequence}"
    if receipt.schema_version == QUARANTINE_SCHEMA_VERSION_V2 and not receipt._has_explicit_tenant_id:
        return f"missing_tenant_id_at_seq_{receipt.sequence}"
    if not _SHA256_RE.fullmatch(receipt.raw_packet_sha256):
        return f"invalid_raw_packet_sha256_at_seq_{receipt.sequence}"
    if expected_seq is None:
        if receipt.sequence < 1:
            return "invalid_initial_sequence"
        if receipt.sequence == 1 and receipt.prev_receipt_sha256 != GENESIS_PREV_HASH:
            return "genesis_prev_hash_mismatch"
    else:
        if receipt.sequence != expected_seq:
            return f"non_contiguous_sequence_expected_{expected_seq}_got_{receipt.sequence}"
        if receipt.prev_receipt_sha256 != expected_prev:
            return f"prev_hash_chain_break_at_seq_{receipt.sequence}"

    recomputed = compute_quarantine_receipt_hash(receipt.payload_without_hash())
    if recomputed != receipt.receipt_sha256:
        return f"receipt_hash_tampered_at_seq_{receipt.sequence}"
    return None


def verify_quarantine_receipts(receipts: Iterable[QuarantineReceipt]) -> tuple[bool, int, str | None]:
    """Verify monotonic sequence numbers, linkage to ``prev_receipt_sha256``, and self-hashes."""
    expected_seq: int | None = None
    expected_prev: str | None = None
    count = 0

    for receipt in receipts:
        count += 1
        err = _validate_single_receipt_link(receipt, expected_seq=expected_seq, expected_prev=expected_prev)
        if err is not None:
            return False, count, err
        expected_seq = receipt.sequence + 1
        expected_prev = receipt.receipt_sha256

    return True, count, None


def _verify_spool_fd(fd: int) -> tuple[bool, int, str | None]:
    """Stream-verify an open spool file descriptor from genesis without loading all receipts into RAM."""
    size = os.fstat(fd).st_size
    if size == 0:
        return True, 0, None

    os.lseek(fd, size - 1, os.SEEK_SET)
    if os.read(fd, 1) != b"\n":
        return False, 0, "spool_missing_trailing_newline"

    os.lseek(fd, 0, os.SEEK_SET)
    expected_seq: int | None = None
    expected_prev: str | None = None
    count = 0
    try:
        with os.fdopen(os.dup(fd), "rb") as handle:
            for line_no, raw_line in enumerate(handle, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                parsed = json.loads(stripped.decode("utf-8"))
                if not isinstance(parsed, dict):
                    return False, line_no, f"non_object_receipt_at_line_{line_no}"
                receipt = QuarantineReceipt.from_dict(parsed)
                if count == 0 and receipt.sequence != 1:
                    return False, 1, "spool_missing_genesis_receipt"
                count += 1
                err = _validate_single_receipt_link(receipt, expected_seq=expected_seq, expected_prev=expected_prev)
                if err is not None:
                    return False, count, err
                expected_seq = receipt.sequence + 1
                expected_prev = receipt.receipt_sha256
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
        return False, count, f"spool_parse_error:{type(exc).__name__}"

    return True, count, None


def verify_quarantine_spool_file(
    spool_path: str | Path,
    *,
    allowed_root: str | Path | None = None,
    require_exists: bool = False,
) -> tuple[bool, int, str | None]:
    """Parse and verify every NDJSON quarantine receipt in ``spool_path`` from genesis."""
    try:
        safe_path = resolve_confined_spool_path(spool_path, allowed_root=allowed_root)
    except PathConfinementError as exc:
        return False, 0, exc.reason_code

    if not safe_path.exists():
        if require_exists:
            return False, 0, "spool_file_not_found"
        return True, 0, None

    try:
        fd = os.open(os.fspath(safe_path), os.O_RDONLY)
    except OSError as exc:
        return False, 0, f"spool_open_error:{type(exc).__name__}"
    try:
        return _verify_spool_fd(fd)
    finally:
        os.close(fd)


def _sanitize_reason_code(reason_code: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_.-]", "_", (reason_code or "quarantined").strip().lower())[:64]
    if not cleaned or not _SAFE_REASON_RE.fullmatch(cleaned):
        return "quarantined_unspecified"
    return cleaned


def _sanitize_source_id(source_id: str) -> str:
    """Sanitize ``source_id`` and redact credential-shaped strings before recording."""
    raw = (source_id or "").strip()
    if has_secret_pattern(raw):
        return "redacted_secret_source"
    safe = sanitize_field_path(raw)[:64]
    if has_secret_pattern(safe):
        return "redacted_secret_source"
    return safe


def _sanitize_diagnostic_tag(tag: str) -> str:
    """Keep only fixed diagnostic labels and bounded numeric or known slot values."""
    parts = (tag or "").split(":", 1)
    if len(parts) == 2:
        label, value = parts
        if label in {"line", "col", "index", "max_depth", "max_bytes", "max_batch_bytes", "max_records"}:
            if value.isascii() and value.isdecimal() and len(value) <= 12:
                return f"{label}:{value}"
        if label == "slot" and value in {"subject", "object", "predicate"}:
            return f"{label}:{value}"
    return ""


class QuarantineLedger:
    """Thread-safe hash-chained Quarantine Ledger with ring-buffer cache and optional 0600 NDJSON spool."""

    def __init__(
        self,
        *,
        spool_path: str | Path | None = None,
        allowed_root: str | Path | None = None,
        max_memory_receipts: int = 1024,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Initialize the hash-chained Quarantine Ledger and verify any existing spool file."""
        if max_memory_receipts < 1:
            raise ValueError("max_memory_receipts must be >= 1")
        self._spool_path = resolve_confined_spool_path(spool_path, allowed_root=allowed_root) if spool_path else None
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._lock = threading.RLock()
        self._recent: deque[QuarantineReceipt] = deque(maxlen=max_memory_receipts)
        self._sequence = 0
        self._head_hash = GENESIS_PREV_HASH
        self._spool_offset = 0

        if self._spool_path is not None:
            with _locked_spool(self._spool_path) as spool_fd:
                if spool_fd is None:
                    raise RuntimeError("Quarantine spool file descriptor unavailable")
                self._initialize_from_locked_fd(spool_fd)

    def _initialize_from_locked_fd(self, fd: int) -> None:
        valid, _count, err = _verify_spool_fd(fd)
        if not valid:
            raise RuntimeError(f"Refusing to append to corrupted quarantine spool ({err})")

        os.lseek(fd, 0, os.SEEK_SET)
        with os.fdopen(os.dup(fd), "rb") as handle:
            for raw_line in handle:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                receipt = QuarantineReceipt.from_dict(json.loads(stripped.decode("utf-8")))
                self._recent.append(receipt)
                self._sequence = receipt.sequence
                self._head_hash = receipt.receipt_sha256
            self._spool_offset = handle.tell()

    def _refresh_spool(self, fd: int) -> None:
        """Atomically stage and validate receipts appended by cooperating writers."""
        size = os.fstat(fd).st_size
        if size < self._spool_offset:
            raise RuntimeError("Refusing to append to a truncated quarantine spool")
        if size == self._spool_offset:
            return

        os.lseek(fd, self._spool_offset, os.SEEK_SET)
        staged_seq = self._sequence
        staged_hash = self._head_hash
        staged_recent: deque[QuarantineReceipt] = deque(self._recent, maxlen=self._recent.maxlen)

        with os.fdopen(os.dup(fd), "rb") as handle:
            for line in handle:
                if not line.endswith(b"\n"):
                    raise RuntimeError("Refusing to append to an incomplete quarantine spool")
                try:
                    parsed = json.loads(line.decode("utf-8"))
                    if not isinstance(parsed, dict):
                        raise ValueError("Spool line is not a JSON object")
                    receipt = QuarantineReceipt.from_dict(parsed)
                except (UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
                    raise RuntimeError("Refusing to append to a corrupted quarantine spool") from exc

                err = _validate_single_receipt_link(
                    receipt,
                    expected_seq=staged_seq + 1,
                    expected_prev=staged_hash,
                )
                if err is not None:
                    raise RuntimeError(f"Refusing to append to a corrupted quarantine spool ({err})")

                staged_seq = receipt.sequence
                staged_hash = receipt.receipt_sha256
                staged_recent.append(receipt)
            new_offset = handle.tell()

        self._sequence = staged_seq
        self._head_hash = staged_hash
        self._recent = staged_recent
        self._spool_offset = new_offset

    @property
    def head_sha256(self) -> str:
        """Return the latest receipt SHA-256 (or ``GENESIS_PREV_HASH`` when empty)."""
        with self._lock:
            return self._head_hash

    @property
    def total_sequence(self) -> int:
        """Return the latest monotonic sequence number recorded."""
        with self._lock:
            return self._sequence

    def record(
        self,
        *,
        source_id: str,
        transport: str,
        raw_packet_sha256: str,
        reason_code: str,
        diagnostics: Sequence[str] = (),
        candidates: Sequence[EntityCandidateScore] = (),
        tenant_id: str = DEFAULT_TENANT_ID,
    ) -> QuarantineReceipt:
        """Append one digest-only receipt to the hash chain and optional 0600 NDJSON spool."""
        if not _SHA256_RE.fullmatch(raw_packet_sha256):
            raise ValueError("raw_packet_sha256 must be 64 lowercase hex characters")

        safe_tenant = _normalize_tenant_id(tenant_id)
        safe_source = _sanitize_source_id(source_id)
        safe_transport = sanitize_field_path(transport)[:32]
        safe_reason = _sanitize_reason_code(reason_code)
        safe_diags = tuple(safe for d in diagnostics[:12] if (safe := _sanitize_diagnostic_tag(d)))
        safe_candidates = tuple(
            QuarantineCandidateSummary(
                entity_id=sanitize_field_path(c.entity_id)[:64],
                score_bp=int(c.score_bp),
                tier=int(c.tier),
            )
            for c in candidates[:5]
        )

        with self._lock, _locked_spool(self._spool_path) as spool_fd:
            if spool_fd is not None:
                self._refresh_spool(spool_fd)
            next_seq = self._sequence + 1
            prev_hash = self._head_hash
            receipt_id = str(uuid4())
            recorded_at_utc = _format_canonical_utc(self._clock())

            draft = {
                "candidates": [c.to_dict() for c in safe_candidates],
                "diagnostics": list(safe_diags),
                "prev_receipt_sha256": prev_hash,
                "raw_packet_sha256": raw_packet_sha256,
                "reason_code": safe_reason,
                "receipt_id": receipt_id,
                "recorded_at_utc": recorded_at_utc,
                "schema_version": QUARANTINE_SCHEMA_VERSION,
                "sequence": next_seq,
                "source_id": safe_source,
                "tenant_id": safe_tenant,
                "transport": safe_transport,
            }
            digest = compute_quarantine_receipt_hash(draft)
            receipt = QuarantineReceipt(
                schema_version=QUARANTINE_SCHEMA_VERSION,
                receipt_id=receipt_id,
                sequence=next_seq,
                recorded_at_utc=recorded_at_utc,
                source_id=safe_source,
                transport=safe_transport,
                raw_packet_sha256=raw_packet_sha256,
                reason_code=safe_reason,
                diagnostics=safe_diags,
                candidates=safe_candidates,
                prev_receipt_sha256=prev_hash,
                receipt_sha256=digest,
                tenant_id=safe_tenant,
                _has_explicit_tenant_id=True,
            )

            if spool_fd is not None:
                line_bytes = _canonical_json_bytes(receipt.to_dict()) + b"\n"
                start_offset = os.lseek(spool_fd, 0, os.SEEK_END)
                try:
                    remaining = memoryview(line_bytes)
                    while remaining:
                        written = os.write(spool_fd, remaining)
                        if written <= 0:
                            raise OSError("Failed to append quarantine receipt")
                        remaining = remaining[written:]
                    os.fsync(spool_fd)
                except OSError:
                    os.ftruncate(spool_fd, start_offset)
                    os.lseek(spool_fd, start_offset, os.SEEK_SET)
                    raise
                self._spool_offset = start_offset + len(line_bytes)

            self._sequence = next_seq
            self._head_hash = digest
            self._recent.append(receipt)
            return receipt

    def recent_receipts(
        self,
        *,
        limit: int = 50,
        tenant_id: str | None = None,
    ) -> tuple[QuarantineReceipt, ...]:
        """Return up to ``limit`` most recent receipts (newest first), optionally filtered by ``tenant_id``."""
        capped = max(1, min(int(limit), 500))
        normalized_tenant = _normalize_tenant_id(tenant_id) if tenant_id is not None else None
        with self._lock:
            items = list(self._recent)
        if normalized_tenant is not None:
            items = [item for item in items if item.tenant_id == normalized_tenant]
        items.reverse()
        return tuple(items[:capped])

    def count_receipts(self, *, tenant_id: str | None = None) -> int:
        """Return the count of in-memory receipts, optionally filtered by ``tenant_id``."""
        normalized_tenant = _normalize_tenant_id(tenant_id) if tenant_id is not None else None
        with self._lock:
            if normalized_tenant is None:
                return len(self._recent)
            return sum(1 for item in self._recent if item.tenant_id == normalized_tenant)

    def verify_integrity(self) -> tuple[bool, int, str | None]:
        """Verify either the backing spool file (if configured) or the in-memory receipt ring."""
        with self._lock:
            if self._spool_path is None:
                return verify_quarantine_receipts(list(self._recent))
            try:
                with _locked_spool(self._spool_path) as spool_fd:
                    if spool_fd is None:
                        return False, self._sequence, "spool_lock_unavailable"
                    self._refresh_spool(spool_fd)
                    return _verify_spool_fd(spool_fd)
            except (RuntimeError, OSError, PathConfinementError):
                return False, self._sequence, "spool_changed_or_corrupted"
