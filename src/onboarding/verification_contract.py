"""Versioned, unsigned verification messages for one assertion revision.

The caller supplies the expected request from its trusted context. Matching a
receipt binds its scope, but proves neither who issued it nor the truth of the
underlying observation. Graph readiness and regulatory outcomes are separate.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Literal, cast, get_args

REQUEST_VERSION = "fardb.verification.request.v1"
RECEIPT_VERSION = "fardb.verification.receipt.v1"
VerificationOutcome = Literal["valid", "invalid", "unsupported", "error", "timeout"]

_TENANT = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
# GRAC v1 assertion and event IDs are bounded by ENTITY_ID_LEN. Surrogates alias scalar JSON escapes.
_GRAC_ID = re.compile(r"[^\ud800-\udfff]{1,36}")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:_/@+-]{0,255}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_UTC_SECOND = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def _require(value: str, pattern: re.Pattern[str], name: str) -> None:
    """Require an exact string matching the entire field grammar."""
    if type(value) is not str or not pattern.fullmatch(value):
        raise ValueError(f"Invalid {name}")


def _instant(value: str) -> datetime:
    """Parse a canonical UTC second without exposing rejected input."""
    _require(value, _UTC_SECOND, "UTC observation time")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ValueError("Invalid UTC observation time") from None


def _encode(message: dict[str, str]) -> bytes:
    """Encode a flat object as deterministic ASCII JSON."""
    # Preserve opaque identity spelling while keeping the wire representation ASCII.
    return json.dumps(message, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def _parse_bounded_json(raw: bytes) -> object:
    """Bound wire size and classify syntax and recursion failures."""
    if type(raw) is not bytes or len(raw) > 4096:
        raise ValueError("Expected bounded verification bytes")
    try:
        return json.loads(raw.decode("ascii"))
    except (ValueError, RecursionError):
        raise ValueError("Invalid verification JSON") from None


def _decode(raw: bytes, version: str) -> dict[str, str]:
    """Check version and canonical encoding before constructing a message."""
    message = _parse_bounded_json(raw)
    if not isinstance(message, dict) or message.get("version") != version:
        raise ValueError("Unexpected verification message version")
    if any(type(value) is not str for value in message.values()) or _encode(message) != raw:
        # Round-trip equality also rules out duplicate keys and ambiguous encodings.
        raise ValueError("Expected canonical string fields")
    del message["version"]
    return message


@dataclass(frozen=True, slots=True, kw_only=True)
class VerificationRequest:
    """Bind one assertion and revision to a nonempty half-open UTC window.

    subject_id identifies a GRAC assertion and subject_revision identifies its event.
    Both preserve up to 36 Unicode scalars without trimming or normalization.
    Both digests are lowercase SHA-256 hex.
    The verifier identity and version specify the requested implementation.
    """

    tenant_id: str
    subject_id: str
    subject_revision: str
    purpose: str
    snapshot_digest: str
    evidence_digest: str
    observation_start: str
    observation_end: str
    verifier_id: str
    verifier_version: str

    def __post_init__(self) -> None:
        """Reject ambiguous scopes before computing the binding."""
        _require(self.tenant_id, _TENANT, "tenant_id")
        for name in ("subject_id", "subject_revision"):
            value = getattr(self, name)
            _require(value, _GRAC_ID, name)
            if not value.strip():
                raise ValueError(f"Invalid {name}")
        for name in ("purpose", "verifier_id", "verifier_version"):
            _require(getattr(self, name), _IDENTIFIER, name)
        _require(self.snapshot_digest, _DIGEST, "snapshot_digest")
        _require(self.evidence_digest, _DIGEST, "evidence_digest")
        if _instant(self.observation_start) >= _instant(self.observation_end):
            raise ValueError("Invalid observation window")

    def to_bytes(self) -> bytes:
        """Return the exact versioned bytes committed by the receipt."""
        return _encode({"version": REQUEST_VERSION, **asdict(self)})

    @property
    def digest(self) -> str:
        """Return the SHA-256 commitment to every request field."""
        return hashlib.sha256(self.to_bytes()).hexdigest()

    @classmethod
    def from_bytes(cls, raw: bytes) -> VerificationRequest:
        """Decode the closed request schema without defaulting missing fields."""
        fields = _decode(raw, REQUEST_VERSION)
        try:
            return cls(**fields)
        except TypeError:
            raise ValueError("Unexpected verification request fields") from None


@dataclass(frozen=True, slots=True, kw_only=True)
class VerificationReceipt:
    """Carry a technical verification outcome bound to the expected request."""

    request: VerificationRequest
    outcome: VerificationOutcome

    def __post_init__(self) -> None:
        """Require an explicit request and a supported technical outcome."""
        if type(self.request) is not VerificationRequest:
            raise ValueError("Expected a verification request")
        if type(self.outcome) is not str or self.outcome not in get_args(VerificationOutcome):
            raise ValueError("Unknown verification outcome")

    def to_bytes(self) -> bytes:
        """Expose the commitment and verifier identity without repeating subject data."""
        return _encode(
            {
                "version": RECEIPT_VERSION,
                "request_digest": self.request.digest,
                "verifier_id": self.request.verifier_id,
                "verifier_version": self.request.verifier_version,
                "outcome": self.outcome,
            }
        )

    @classmethod
    def from_bytes(cls, raw: bytes, *, request: VerificationRequest) -> VerificationReceipt:
        """Reject any discrepancy against the caller's independently supplied request."""
        fields = _decode(raw, RECEIPT_VERSION)
        if "outcome" not in fields:
            raise ValueError("Missing verification outcome")
        receipt = cls(request=request, outcome=cast(VerificationOutcome, fields["outcome"]))
        if receipt.to_bytes() != raw:
            raise ValueError("Receipt does not match expected request")
        return receipt
