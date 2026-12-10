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
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.ingestion.entity_resolver import EntityCandidateScore
from src.ingestion.security import sanitize_field_path

UTC = timezone.utc
QUARANTINE_SCHEMA_VERSION = "grac.ingest.quarantine.v1"
QUARANTINE_HASH_DOMAIN = "grac.ingest.quarantine.receipt.v1"
GENESIS_PREV_HASH = "0" * 64

_SAFE_REASON_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@contextmanager
def _locked_spool(path: Path | None):
    """Serialize cooperating writers across processes using the spool file itself."""
    if path is None:
        yield None
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield fd
        finally:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _format_canonical_utc(dt: datetime) -> str:
    """Format a timezone-aware datetime as canonical ISO-8601 UTC with 6 fractional digits."""
    utc_dt = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _canonical_json_bytes(payload: MappingOrAny) -> bytes:
    """Serialize ``payload`` without floats, with sorted keys and compact separators."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )


MappingOrAny = Any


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

    def payload_without_hash(self) -> dict[str, Any]:
        """Return canonical dict representation excluding ``receipt_sha256``."""
        return {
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

    def to_dict(self) -> dict[str, Any]:
        """Return full canonical dict including ``receipt_sha256``."""
        data = self.payload_without_hash()
        data["receipt_sha256"] = self.receipt_sha256
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> QuarantineReceipt:
        """Reconstruct a ``QuarantineReceipt`` from parsed JSON dict."""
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
        )


def compute_quarantine_receipt_hash(payload_without_hash: dict[str, Any]) -> str:
    """Compute domain-separated SHA-256 digest for a quarantine receipt."""
    envelope = {
        "domain": QUARANTINE_HASH_DOMAIN,
        "payload": payload_without_hash,
    }
    return hashlib.sha256(_canonical_json_bytes(envelope)).hexdigest()


def verify_quarantine_receipts(receipts: Iterable[QuarantineReceipt]) -> tuple[bool, int, str | None]:
    """Verify monotonic sequence numbers, linkage to ``prev_receipt_sha256``, and self-hashes."""
    expected_seq: int | None = None
    expected_prev: str | None = None
    count = 0

    for receipt in receipts:
        count += 1
        if receipt.schema_version != QUARANTINE_SCHEMA_VERSION:
            return False, count, f"unsupported_schema_version_at_seq_{receipt.sequence}"
        if not _SHA256_RE.fullmatch(receipt.raw_packet_sha256):
            return False, count, f"invalid_raw_packet_sha256_at_seq_{receipt.sequence}"
        if expected_seq is None:
            if receipt.sequence < 1:
                return False, count, "invalid_initial_sequence"
            if receipt.sequence == 1 and receipt.prev_receipt_sha256 != GENESIS_PREV_HASH:
                return False, count, "genesis_prev_hash_mismatch"
        else:
            if receipt.sequence != expected_seq:
                return False, count, f"non_contiguous_sequence_expected_{expected_seq}_got_{receipt.sequence}"
            if receipt.prev_receipt_sha256 != expected_prev:
                return False, count, f"prev_hash_chain_break_at_seq_{receipt.sequence}"

        recomputed = compute_quarantine_receipt_hash(receipt.payload_without_hash())
        if recomputed != receipt.receipt_sha256:
            return False, count, f"receipt_hash_tampered_at_seq_{receipt.sequence}"

        expected_seq = receipt.sequence + 1
        expected_prev = receipt.receipt_sha256

    return True, count, None


def verify_quarantine_spool_file(spool_path: str | Path) -> tuple[bool, int, str | None]:
    """Parse and verify every NDJSON quarantine receipt in ``spool_path`` from genesis."""
    path = Path(spool_path)
    if not path.exists():
        return True, 0, None
    receipts: list[QuarantineReceipt] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                parsed = json.loads(stripped)
                if not isinstance(parsed, dict):
                    return False, line_no, f"non_object_receipt_at_line_{line_no}"
                receipts.append(QuarantineReceipt.from_dict(parsed))
    except (OSError, ValueError, KeyError) as exc:
        return False, len(receipts), f"spool_parse_error:{type(exc).__name__}"

    if receipts and receipts[0].sequence != 1:
        return False, len(receipts), "spool_missing_genesis_receipt"
    return verify_quarantine_receipts(receipts)


def _sanitize_reason_code(reason_code: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_.-]", "_", (reason_code or "quarantined").strip().lower())[:64]
    if not cleaned or not _SAFE_REASON_RE.fullmatch(cleaned):
        return "quarantined_unspecified"
    return cleaned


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
        max_memory_receipts: int = 1024,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Initialize the hash-chained Quarantine Ledger and verify any existing spool file."""
        if max_memory_receipts < 1:
            raise ValueError("max_memory_receipts must be >= 1")
        self._spool_path = Path(spool_path) if spool_path else None
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._lock = threading.RLock()
        self._recent: deque[QuarantineReceipt] = deque(maxlen=max_memory_receipts)
        self._sequence = 0
        self._head_hash = GENESIS_PREV_HASH
        self._spool_offset = 0

        if self._spool_path is not None:
            with _locked_spool(self._spool_path):
                self._initialize_from_existing_spool(self._spool_path)
                self._spool_offset = self._spool_path.stat().st_size

    def _initialize_from_existing_spool(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            os.close(fd)
            if os.name == "posix":
                os.chmod(path, 0o600)
            return

        if os.name == "posix":
            os.chmod(path, 0o600)

        valid, _count, err = verify_quarantine_spool_file(path)
        if not valid:
            raise RuntimeError(f"Refusing to append to corrupted quarantine spool ({err})")

        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                receipt = QuarantineReceipt.from_dict(json.loads(stripped))
                self._recent.append(receipt)
                self._sequence = receipt.sequence
                self._head_hash = receipt.receipt_sha256

    def _refresh_spool(self, fd: int) -> None:
        """Validate receipts appended by other writers since this ledger last held the lock."""
        if os.fstat(fd).st_size < self._spool_offset:
            raise RuntimeError("Refusing to append to a truncated quarantine spool")
        os.lseek(fd, self._spool_offset, os.SEEK_SET)
        with os.fdopen(os.dup(fd), "rb") as handle:
            for line in handle:
                if not line.endswith(b"\n"):
                    raise RuntimeError("Refusing to append to an incomplete quarantine spool")
                try:
                    receipt = QuarantineReceipt.from_dict(json.loads(line))
                except (ValueError, KeyError, TypeError) as exc:
                    raise RuntimeError("Refusing to append to a corrupted quarantine spool") from exc
                valid, _, _ = verify_quarantine_receipts((receipt,))
                if (
                    not valid
                    or receipt.sequence != self._sequence + 1
                    or receipt.prev_receipt_sha256 != self._head_hash
                ):
                    raise RuntimeError("Refusing to append to a corrupted quarantine spool")
                self._sequence = receipt.sequence
                self._head_hash = receipt.receipt_sha256
                self._recent.append(receipt)
            self._spool_offset = handle.tell()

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
    ) -> QuarantineReceipt:
        """Append one digest-only receipt to the hash chain and optional 0600 NDJSON spool."""
        if not _SHA256_RE.fullmatch(raw_packet_sha256):
            raise ValueError("raw_packet_sha256 must be 64 lowercase hex characters")

        safe_source = sanitize_field_path(source_id)[:64]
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
            )

            if spool_fd is not None:
                line_bytes = _canonical_json_bytes(receipt.to_dict()) + b"\n"
                remaining = memoryview(line_bytes)
                while remaining:
                    written = os.write(spool_fd, remaining)
                    if written <= 0:
                        raise OSError("Failed to append quarantine receipt")
                    remaining = remaining[written:]
                os.fsync(spool_fd)
                self._spool_offset += len(line_bytes)

            self._sequence = next_seq
            self._head_hash = digest
            self._recent.append(receipt)
            return receipt

    def recent_receipts(self, *, limit: int = 50) -> tuple[QuarantineReceipt, ...]:
        """Return up to ``limit`` most recent receipts (newest first)."""
        capped = max(1, min(int(limit), 500))
        with self._lock:
            items = list(self._recent)
        items.reverse()
        return tuple(items[:capped])

    def verify_integrity(self) -> tuple[bool, int, str | None]:
        """Verify either the backing spool file (if configured) or the in-memory receipt ring."""
        with self._lock, _locked_spool(self._spool_path) as spool_fd:
            if self._spool_path is not None:
                if spool_fd is None:
                    raise RuntimeError("Quarantine spool lock is unavailable")
                try:
                    self._refresh_spool(spool_fd)
                except RuntimeError:
                    return False, self._sequence, "spool_changed_or_corrupted"
                return verify_quarantine_spool_file(self._spool_path)
            return verify_quarantine_receipts(list(self._recent))
