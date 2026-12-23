"""Zero-trust security gate, canonical framing, HMAC anti-replay, and SSRF guards for GRAC ingestion.

All functions fail closed with sanitized reason codes and field-name diagnostics only —
raw payload values and credential fragments are never echoed in exceptions or logs.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

logger = logging.getLogger(__name__)

DEFAULT_MAX_PACKET_BYTES = 65_536
DEFAULT_MAX_BATCH_BYTES = 2_097_152
DEFAULT_MAX_BATCH_RECORDS = 500
DEFAULT_MAX_JSON_DEPTH = 12
DEFAULT_REPLAY_WINDOW_SECONDS = 300
MAX_NONCE_CACHE_ENTRIES = 16_384
DEFAULT_NONCE_CACHE_MAX_BYTES = 4 * 1024 * 1024


def looks_like_ndjson(raw: bytes) -> bool:
    """Distinguish a multiline JSON document from a sequence of JSON records."""
    lines = [line for line in raw.splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    try:
        json.loads(raw)
        return False
    except (ValueError, UnicodeDecodeError, RecursionError):
        parsed_lines = 0
        for line in lines:
            try:
                parsed = json.loads(line)
            except (ValueError, UnicodeDecodeError, RecursionError):
                continue
            if isinstance(parsed, dict):
                return True
            parsed_lines += 1
        return parsed_lines >= 2


def is_json_batch_document(raw: bytes) -> bool:
    """Recognize a complete JSON array or records envelope without substring guesses."""
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return False
    return isinstance(value, list) or (
        isinstance(value, dict) and set(value) <= {"records", "source_ref"} and isinstance(value.get("records"), list)
    )


_NONCE_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
_SOURCE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_HEX_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")

# High-confidence secret/credential patterns that must never be ingested as assertion payloads.
_SECRET_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("bearer_header", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]{20,}=*")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("stripe_live_key", re.compile(r"\b(?:sk|rk)_live_[A-Za-z0-9]{20,}\b")),
)

_FORBIDDEN_CREDENTIAL_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "secretkey",
        "clientsecret",
        "privatekey",
        "apikey",
        "xapikey",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "authorization",
        "bearer",
    }
)


class IngestionSecurityError(Exception):
    """Base fail-closed security exception carrying only sanitized reason codes and paths."""

    def __init__(self, reason_code: str, diagnostics: tuple[str, ...] = ()) -> None:
        """Initialize the security error with a sanitized reason code and field paths."""
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.diagnostics = diagnostics


class PacketFramingError(IngestionSecurityError):
    """Raised when raw bytes violate byte bounds, UTF-8 validity, control-char, or JSON rules."""


class SecretLeakDetectedError(IngestionSecurityError):
    """Raised when an incoming payload contains a credential key or secret-shaped token."""


class SignatureVerificationError(IngestionSecurityError):
    """Raised when HMAC-SHA256 signature, timestamp window, or replay nonce fails validation."""


class SSRFBlockedError(IngestionSecurityError):
    """Raised when an outbound pull URL targets a non-allowlisted host or non-public IP."""


class PathConfinementError(IngestionSecurityError):
    """Raised when a local file batch path escapes its confined root directory."""


def compute_raw_sha256(raw_bytes: bytes) -> str:
    """Compute lowercase hexadecimal SHA-256 over untouched ingress bytes."""
    return hashlib.sha256(raw_bytes).hexdigest()


def has_secret_pattern(text: str) -> bool:
    """Return True when ``text`` matches any high-confidence credential/token detector."""
    if len(text) < 16:
        return False
    return any(pattern.search(text) is not None for _name, pattern in _SECRET_VALUE_PATTERNS)


def validate_source_identifier(source_id: str) -> str:
    """Validate and return a bounded alphanumeric source/channel identifier."""
    cleaned = (source_id or "").strip()
    if not _SOURCE_ID_PATTERN.fullmatch(cleaned):
        raise PacketFramingError("invalid_source_identifier")
    if has_secret_pattern(cleaned):
        raise SecretLeakDetectedError("suspected_secret_in_source_id")
    return cleaned


def _contains_lone_surrogate(text: str) -> bool:
    """Return True if ``text`` contains any unpaired UTF-16 surrogate code point."""
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def decode_strict_utf8_no_nulls(raw_bytes: bytes) -> str:
    """Decode strict UTF-8 (stripping an optional leading BOM) and reject null/control/surrogate chars."""
    try:
        text = raw_bytes.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise PacketFramingError("invalid_utf8_encoding") from exc

    if "\x00" in text:
        raise PacketFramingError("null_byte_forbidden")

    for ch in text:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            raise PacketFramingError("invalid_unicode_surrogate")
        if (code < 0x20 and ch not in ("\t", "\n", "\r")) or (0x7F <= code <= 0x9F):
            raise PacketFramingError("control_character_forbidden")
    return text


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate JSON object keys without echoing values."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PacketFramingError("duplicate_json_key", (f"key:{sanitize_field_path(key)}",))
        result[key] = value
    return result


def _reject_non_finite_json_constant(constant: str) -> Any:
    """Reject NaN, Infinity, and -Infinity constants in JSON input."""
    raise PacketFramingError("non_finite_json_constant", (f"const:{constant[:16]}",))


def _parse_finite_json_float(raw_float: str) -> float:
    """Parse a JSON float and reject values that overflow to +/-Infinity."""
    val = float(raw_float)
    if not math.isfinite(val):
        raise PacketFramingError("non_finite_json_constant", ("const:overflow",))
    return val


def sanitize_field_path(raw_path: str) -> str:
    """Sanitize a field name/path for safe diagnostic output (alphanumeric + punctuation cap)."""
    cleaned = re.sub(r"[^A-Za-z0-9_.\[\]@-]", "_", raw_path or "")
    return cleaned[:96] or "unknown_field"


def enforce_max_container_depth(value: Any, *, max_depth: int = DEFAULT_MAX_JSON_DEPTH) -> None:
    """Verify iteratively that container nesting depth does not exceed ``max_depth``."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            raise PacketFramingError("json_max_depth_exceeded", (f"max_depth:{max_depth}",))
        if isinstance(current, dict):
            for child in current.values():
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))
        elif isinstance(current, list):
            for child in current:
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))


def _is_forbidden_credential_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    if normalized in {"tokentype", "relationshipid", "evidenceid", "assertionid"}:
        return False
    return normalized in _FORBIDDEN_CREDENTIAL_KEY_TOKENS or any(
        token in normalized for token in ("password", "privatekey", "clientsecret", "apikey", "accesstoken")
    )


def _scan_string_for_surrogates_or_secrets(value: str, cur_path: str) -> None:
    """Reject unpaired surrogates or high-confidence secret tokens inside string values."""
    if _contains_lone_surrogate(value):
        raise PacketFramingError("invalid_unicode_surrogate", (f"path:{cur_path}",))
    if len(value) >= 16:
        for detector_name, pattern in _SECRET_VALUE_PATTERNS:
            if pattern.search(value):
                raise SecretLeakDetectedError(
                    "suspected_secret_in_payload",
                    (f"detector:{detector_name}", f"path:{cur_path}"),
                )


def assert_no_embedded_credentials(payload: Any, *, path: str = "$") -> None:
    """Scan all keys and string values for lone surrogates and embedded credentials; never echo values."""
    stack: list[tuple[Any, str]] = [(payload, path)]
    while stack:
        current, cur_path = stack.pop()
        if isinstance(current, dict):
            for key, val in current.items():
                key_str = str(key)
                child_path = f"{cur_path}.{sanitize_field_path(key_str)}"
                if _contains_lone_surrogate(key_str):
                    raise PacketFramingError("invalid_unicode_surrogate", (f"path:{child_path}",))
                if _is_forbidden_credential_key(key_str):
                    raise SecretLeakDetectedError("suspected_secret_in_payload", (f"forbidden_key:{child_path}",))
                _scan_string_for_surrogates_or_secrets(key_str, child_path)
                stack.append((val, child_path))
        elif isinstance(current, list):
            for idx, item in enumerate(current):
                stack.append((item, f"{cur_path}[{idx}]"))
        elif isinstance(current, str):
            _scan_string_for_surrogates_or_secrets(current, cur_path)


def parse_untrusted_json_packet(
    raw_bytes: bytes,
    *,
    max_bytes: int = DEFAULT_MAX_PACKET_BYTES,
    max_depth: int = DEFAULT_MAX_JSON_DEPTH,
) -> dict[str, Any]:
    """Parse one untrusted JSON object frame with strict size, UTF-8, key, depth, and secret checks."""
    if not raw_bytes:
        raise PacketFramingError("empty_packet")
    if len(raw_bytes) > max_bytes:
        raise PacketFramingError("packet_exceeds_max_bytes", (f"max_bytes:{max_bytes}",))

    text = decode_strict_utf8_no_nulls(raw_bytes)
    if not text.strip():
        raise PacketFramingError("empty_packet")

    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_non_finite_json_constant,
            parse_float=_parse_finite_json_float,
        )
    except PacketFramingError:
        raise
    except RecursionError as exc:
        raise PacketFramingError("json_max_depth_exceeded") from exc
    except json.JSONDecodeError as exc:
        raise PacketFramingError("malformed_json", (f"line:{exc.lineno}", f"col:{exc.colno}")) from exc
    except ValueError as exc:
        raise PacketFramingError("malformed_json") from exc

    enforce_max_container_depth(parsed, max_depth=max_depth)
    if not isinstance(parsed, dict):
        raise PacketFramingError("packet_root_must_be_object")
    assert_no_embedded_credentials(parsed)
    return parsed


def canonicalize_record_bytes(record: Mapping[str, Any]) -> bytes:
    """Serialize a parsed record dict into deterministic UTF-8 JSON bytes for per-item hashing."""
    return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )


def _batch_item_byte_slices(text: str) -> list[bytes]:
    """Return original UTF-8 slices for records in an already-validated JSON batch."""
    decoder = json.JSONDecoder()

    def skip_space(index: int) -> int:
        while index < len(text) and text[index] in " \t\r\n":
            index += 1
        return index

    index = skip_space(0)
    if text[index] == "{":
        index += 1
        while True:
            index = skip_space(index)
            key, index = decoder.raw_decode(text, index)
            index = skip_space(index)
            index = skip_space(index + 1)  # colon
            if key == "records":
                break
            _, index = decoder.raw_decode(text, index)
            index = skip_space(index)
            index += 1  # comma
    index = skip_space(index + 1)  # opening array bracket
    slices: list[bytes] = []
    while text[index] != "]":
        start = index
        _, index = decoder.raw_decode(text, index)
        try:
            slices.append(text[start:index].encode("utf-8", errors="strict"))
        except UnicodeEncodeError as exc:
            raise PacketFramingError("invalid_unicode_surrogate") from exc
        index = skip_space(index)
        if text[index] == ",":
            index = skip_space(index + 1)
    return slices


def parse_untrusted_json_batch(
    raw_bytes: bytes,
    *,
    max_batch_bytes: int = DEFAULT_MAX_BATCH_BYTES,
    max_packet_bytes: int = DEFAULT_MAX_PACKET_BYTES,
    max_records: int = DEFAULT_MAX_BATCH_RECORDS,
    max_depth: int = DEFAULT_MAX_JSON_DEPTH,
) -> list[tuple[bytes, dict[str, Any]]]:
    """Parse a JSON batch array (or ``{"records": [...]}`` wrapper) into ``(raw_item_bytes, dict)`` pairs."""
    if not raw_bytes:
        raise PacketFramingError("empty_batch")
    if len(raw_bytes) > max_batch_bytes:
        raise PacketFramingError("batch_exceeds_max_bytes", (f"max_batch_bytes:{max_batch_bytes}",))

    text = decode_strict_utf8_no_nulls(raw_bytes)
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_non_finite_json_constant,
            parse_float=_parse_finite_json_float,
        )
    except PacketFramingError:
        raise
    except RecursionError as exc:
        raise PacketFramingError("json_max_depth_exceeded") from exc
    except json.JSONDecodeError as exc:
        raise PacketFramingError("malformed_json", (f"line:{exc.lineno}", f"col:{exc.colno}")) from exc
    except ValueError as exc:
        raise PacketFramingError("malformed_json") from exc

    enforce_max_container_depth(parsed, max_depth=max_depth + 1)

    if (
        isinstance(parsed, dict)
        and set(parsed.keys()) <= {"records", "source_ref"}
        and isinstance(parsed.get("records"), list)
    ):
        items = parsed["records"]
    elif isinstance(parsed, list):
        items = parsed
    else:
        raise PacketFramingError("batch_root_must_be_array_or_records_envelope")

    if len(items) == 0:
        raise PacketFramingError("empty_batch_records")
    if len(items) > max_records:
        raise PacketFramingError("batch_exceeds_max_records", (f"max_records:{max_records}",))

    output: list[tuple[bytes, dict[str, Any]]] = []
    item_slices = _batch_item_byte_slices(text)
    for index, (item_bytes, item) in enumerate(zip(item_slices, items, strict=True)):
        if not isinstance(item, dict):
            raise PacketFramingError("batch_item_must_be_object", (f"index:{index}",))
        assert_no_embedded_credentials(item, path=f"$[{index}]")
        if len(item_bytes) > max_packet_bytes:
            raise PacketFramingError("packet_exceeds_max_bytes", (f"index:{index}",))
        output.append((item_bytes, item))
    return output


class NonceReplayCache:
    """Thread-safe, TTL-bounded anti-replay cache for signed webhooks and UDP/TCP packets."""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_REPLAY_WINDOW_SECONDS * 2,
        max_entries: int = MAX_NONCE_CACHE_ENTRIES,
        max_bytes: int = DEFAULT_NONCE_CACHE_MAX_BYTES,
        monotonic_clock: Callable[[], float] | None = None,
        shared_backend: Any | None = None,
        namespace: str = "webhook_replay",
    ) -> None:
        """Initialize the TTL- and capacity-bounded anti-replay nonce cache with optional shared backend."""
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        if max_bytes < 1:
            raise ValueError("max_bytes must be >= 1")
        self._ttl_seconds = float(ttl_seconds)
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._clock = monotonic_clock or time.monotonic
        self._shared_backend = shared_backend
        self._namespace = namespace.strip() or "webhook_replay"
        self._lock = threading.RLock()
        self._seen: dict[tuple[str, str], float] = {}
        self._pending: dict[tuple[str, str], object] = {}

    @property
    def is_shared(self) -> bool:
        """Return True when backed by a cross-replica shared backend."""
        return self._shared_backend is not None

    def set_shared_backend(self, backend: Any | None) -> None:
        """Attach or replace the cross-replica shared backend."""
        with self._lock:
            self._shared_backend = backend

    def _bucket_name(self) -> str:
        return f"nonce:{self._namespace}"

    def _shared_nonce_key(self, source_id: str, nonce: str) -> str:
        digest = hashlib.sha256(f"{self._namespace}\x1f{source_id}\x1f{nonce}".encode()).hexdigest()
        return f"nonce:{self._namespace}:{digest}"

    @staticmethod
    def _is_capacity_error(exc: Exception) -> bool:
        return type(exc).__name__ == "SharedStateCapacityError"

    def check_and_record(self, source_id: str, nonce: str, *, ttl_seconds: float | None = None) -> bool:
        """Return True and record ``(source_id, nonce)`` if unseen within TTL; False on replay.

        Refuses to evict unexpired live nonces when at entry or byte capacity (raises
        ``SignatureVerificationError("replay_cache_capacity_exhausted")`` fail-closed).
        """
        if self._shared_backend is not None:
            effective_ttl = max(self._ttl_seconds, float(ttl_seconds)) if ttl_seconds is not None else self._ttl_seconds
            try:
                return bool(
                    self._shared_backend.set_if_absent(
                        self._shared_nonce_key(source_id, nonce),
                        "committed",
                        ttl_seconds=effective_ttl,
                        bucket=self._bucket_name(),
                        max_entries=self._max_entries,
                        max_bytes=self._max_bytes,
                    )
                )
            except Exception as exc:
                if self._is_capacity_error(exc):
                    raise SignatureVerificationError("replay_cache_capacity_exhausted") from exc
                raise SignatureVerificationError("replay_backend_unavailable") from exc
        with self.reserve(source_id, nonce, ttl_seconds=ttl_seconds) as commit:
            if commit is None:
                return False
            commit()
            return True

    @contextmanager
    def _reserve_shared(
        self, backend: Any, source_id: str, nonce: str, *, effective_ttl: float
    ) -> Iterator[Callable[[], None] | None]:
        """Reserve a nonce on the shared backend with atomic capacity bounds and CAS commit."""
        skey = self._shared_nonce_key(source_id, nonce)
        bucket = self._bucket_name()
        pending_token = f"pending-{os.getpid()}-{uuid4().hex}"
        try:
            acquired = bool(
                backend.set_if_absent(
                    skey,
                    pending_token,
                    ttl_seconds=effective_ttl,
                    bucket=bucket,
                    max_entries=self._max_entries,
                    max_bytes=self._max_bytes,
                )
            )
        except Exception as exc:
            if self._is_capacity_error(exc):
                raise SignatureVerificationError("replay_cache_capacity_exhausted") from exc
            raise SignatureVerificationError("replay_backend_unavailable") from exc
        if not acquired:
            yield None
            return
        committed = False

        def shared_commit() -> None:
            nonlocal committed
            try:
                swapped = bool(
                    backend.compare_and_swap(
                        skey,
                        expected=pending_token,
                        new_value="committed",
                        ttl_seconds=effective_ttl,
                        bucket=bucket,
                        max_bytes=self._max_bytes,
                    )
                )
            except Exception as exc:
                if self._is_capacity_error(exc):
                    raise SignatureVerificationError("replay_cache_capacity_exhausted") from exc
                raise SignatureVerificationError("replay_backend_unavailable") from exc
            if not swapped:
                raise SignatureVerificationError("packet_nonce_reservation_lost")
            committed = True

        try:
            yield shared_commit
        finally:
            if not committed:
                try:
                    backend.compare_and_delete(skey, expected=pending_token, bucket=bucket)
                except Exception:
                    logger.warning("Failed to release uncommitted shared nonce reservation.")

    @contextmanager
    def reserve(
        self, source_id: str, nonce: str, *, ttl_seconds: float | None = None
    ) -> Iterator[Callable[[], None] | None]:
        """Exclude concurrent replays until the caller commits or exits before ingestion."""
        effective_ttl = max(self._ttl_seconds, float(ttl_seconds)) if ttl_seconds is not None else self._ttl_seconds
        backend = self._shared_backend
        if backend is not None:
            with self._reserve_shared(backend, source_id, nonce, effective_ttl=effective_ttl) as shared_commit:
                yield shared_commit
            return
        key = (source_id, nonce)
        token = object()
        with self._lock:
            now = self._clock()
            for expired in [item for item, expiry in self._seen.items() if expiry <= now]:
                del self._seen[expired]
            replayed = key in self._seen or key in self._pending
            if not replayed:
                if len(self._seen) + len(self._pending) >= self._max_entries:
                    raise SignatureVerificationError("replay_cache_capacity_exhausted")
                self._pending[key] = token
        if replayed:
            yield None
            return

        def commit() -> None:
            with self._lock:
                if self._pending.get(key) is not token:
                    raise SignatureVerificationError("packet_nonce_reservation_lost")
                self._seen[key] = self._clock() + effective_ttl
                del self._pending[key]

        try:
            yield commit
        finally:
            with self._lock:
                if self._pending.get(key) is token:
                    del self._pending[key]

    def clear(self) -> None:
        """Clear replay entries (for isolated test runs)."""
        with self._lock:
            self._seen.clear()
            self._pending.clear()


@dataclass(frozen=True, slots=True)
class SignedPacketVerificationRequest:
    """Parameters for constant-time HMAC-SHA256 + timestamp + replay-nonce verification."""

    source_id: str
    signature_header: str
    timestamp_raw: str | int
    nonce: str
    payload_bytes: bytes
    secrets_by_id: Mapping[str, str]
    replay_cache: NonceReplayCache
    replay_window_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS
    now_epoch_seconds: float | None = None


def compute_packet_hmac_sha256(secret: str, *, timestamp: int, nonce: str, payload_bytes: bytes) -> str:
    """Compute canonical lowercase hex HMAC-SHA256 over ``{timestamp}.{nonce}.{payload_bytes}``."""
    prefix = f"{timestamp}.{nonce}.".encode()
    mac = hmac.new(secret.encode("utf-8"), digestmod=hashlib.sha256)
    mac.update(prefix)
    mac.update(payload_bytes)
    return mac.hexdigest()


def _authenticate_hmac_envelope(req: SignedPacketVerificationRequest) -> tuple[str, str, int]:
    """Validate signature and timestamp before making a nonce reservation."""
    source_id = validate_source_identifier(req.source_id)
    secret = req.secrets_by_id.get(source_id)
    if not secret or len(secret) < 32:
        raise SignatureVerificationError("unknown_or_unconfigured_hmac_source", (f"source:{source_id}",))

    nonce = (req.nonce or "").strip()
    if not _NONCE_PATTERN.fullmatch(nonce):
        raise SignatureVerificationError("invalid_packet_nonce")

    try:
        if isinstance(req.timestamp_raw, bool):
            raise ValueError("bool timestamp forbidden")
        timestamp = int(str(req.timestamp_raw).strip())
    except ValueError as exc:
        raise SignatureVerificationError("invalid_packet_timestamp") from exc

    raw_sig = (req.signature_header or "").strip().lower()
    if raw_sig.startswith("sha256="):
        raw_sig = raw_sig[len("sha256=") :]
    if not _HEX_SHA256_PATTERN.fullmatch(raw_sig):
        raise SignatureVerificationError("malformed_hmac_signature")

    expected_sig = compute_packet_hmac_sha256(
        secret,
        timestamp=timestamp,
        nonce=nonce,
        payload_bytes=req.payload_bytes,
    )
    if not hmac.compare_digest(raw_sig, expected_sig):
        raise SignatureVerificationError("hmac_signature_mismatch")

    _verify_packet_timestamp(req, timestamp)
    return source_id, nonce, timestamp


def _verify_packet_timestamp(req: SignedPacketVerificationRequest, timestamp: int) -> None:
    now_epoch = time.time() if req.now_epoch_seconds is None else float(req.now_epoch_seconds)
    if abs(now_epoch - float(timestamp)) > float(req.replay_window_seconds):
        raise SignatureVerificationError("packet_timestamp_outside_replay_window")


def verify_hmac_envelope(req: SignedPacketVerificationRequest) -> None:
    """Authenticate and immediately consume the nonce for existing callers."""
    source_id, nonce, _ = _authenticate_hmac_envelope(req)
    ttl = float(req.replay_window_seconds) * 2.0 + 60.0
    if not req.replay_cache.check_and_record(source_id, nonce, ttl_seconds=ttl):
        raise SignatureVerificationError("packet_nonce_replayed")


@contextmanager
def reserve_hmac_envelope(req: SignedPacketVerificationRequest) -> Iterator[Callable[[], None]]:
    """Authenticate now and consume immediately before ingestion if still fresh."""
    source_id, nonce, timestamp = _authenticate_hmac_envelope(req)
    ttl = float(req.replay_window_seconds) * 2.0 + 60.0
    with req.replay_cache.reserve(source_id, nonce, ttl_seconds=ttl) as commit:
        if commit is None:
            raise SignatureVerificationError("packet_nonce_replayed")

        def consume() -> None:
            _verify_packet_timestamp(req, timestamp)
            commit()

        yield consume


def _is_disallowed_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_loopback: bool) -> bool:
    """Return True when ``addr`` is non-global (private, CGNAT 100.64/10, link-local, metadata, or reserved)."""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_loopback:
        return not allow_loopback
    return not addr.is_global


def validate_outbound_url(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    allow_http_loopback: bool = False,
    resolver: Callable[..., list[Any]] | None = None,
) -> str:
    """Validate an outbound pull URL against SSRF, host allowlist, and private-IP DNS rebinding."""
    cleaned = (url or "").strip()
    if not cleaned or len(cleaned) > 2048:
        raise SSRFBlockedError("invalid_outbound_url")

    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").lower()
    if not hostname or parsed.username or parsed.password or parsed.fragment:
        raise SSRFBlockedError("malformed_or_credentialed_outbound_url")

    try:
        port = parsed.port
    except ValueError as exc:
        raise SSRFBlockedError("invalid_outbound_port") from exc

    is_loopback_name = hostname in {"localhost", "127.0.0.1", "::1"}
    if scheme == "https":
        effective_port = port or 443
    elif scheme == "http" and allow_http_loopback and is_loopback_name:
        effective_port = port or 80
    else:
        raise SSRFBlockedError("outbound_https_required")

    normalized_allowlist = frozenset(h.strip().lower() for h in allowed_hosts if h.strip())
    if hostname not in normalized_allowlist:
        raise SSRFBlockedError("outbound_host_not_allowlisted", (f"host:{sanitize_field_path(hostname)}",))

    resolve_fn = resolver or socket.getaddrinfo
    try:
        addr_infos = resolve_fn(hostname, effective_port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SSRFBlockedError("outbound_dns_resolution_failed") from exc

    if not addr_infos:
        raise SSRFBlockedError("outbound_dns_resolution_empty")

    for info in addr_infos:
        sockaddr = info[4]
        raw_ip = sockaddr[0]
        try:
            ip_obj = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise SSRFBlockedError("outbound_invalid_resolved_ip") from exc
        if _is_disallowed_ip(ip_obj, allow_loopback=allow_http_loopback and is_loopback_name):
            raise SSRFBlockedError("outbound_private_or_reserved_ip_blocked")

    return cleaned


def validate_confined_file_path(file_path: str | Path, *, allowed_root: str | Path) -> Path:
    """Resolve ``file_path`` and verify it resides strictly inside ``allowed_root``."""
    try:
        root_resolved = Path(allowed_root).resolve(strict=True)
        target_resolved = Path(file_path).resolve(strict=True)
    except OSError as exc:
        raise PathConfinementError("batch_file_not_found") from exc

    if not target_resolved.is_relative_to(root_resolved):
        raise PathConfinementError("batch_file_escapes_allowed_root")
    if not target_resolved.is_file():
        raise PathConfinementError("batch_target_not_regular_file")
    return target_resolved
