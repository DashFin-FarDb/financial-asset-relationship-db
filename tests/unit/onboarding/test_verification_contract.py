"""Golden interchange vectors for assertion verification, independent of graph readiness."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from src.onboarding.verification_contract import VerificationOutcome, VerificationReceipt, VerificationRequest

pytestmark = pytest.mark.unit

_REQUEST = (
    b'{"evidence_digest":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",'
    b'"observation_end":"2026-02-01T00:00:00Z","observation_start":"2026-01-01T00:00:00Z",'
    b'"purpose":"issuer_reference","snapshot_digest":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
    b'"subject_id":"assertion-1","subject_revision":"event-2","tenant_id":"tenant-a",'
    b'"verifier_id":"example","verifier_version":"1.2.3","version":"fardb.verification.request.v1"}'
)
_RECEIPT = (
    b'{"outcome":"valid","request_digest":"1557f1686f69e75148604a3e5b3cc5ccc44d6c7cd6786f85a675c966f90d5655",'
    b'"verifier_id":"example","verifier_version":"1.2.3","version":"fardb.verification.receipt.v1"}'
)


def _change(raw: bytes, **fields: Any) -> bytes:
    return json.dumps({**json.loads(raw), **fields}, sort_keys=True, separators=(",", ":")).encode("ascii")


def test_golden_request_and_receipt() -> None:
    request = VerificationRequest.from_bytes(_REQUEST)
    assert request.to_bytes() == _REQUEST
    assert request.digest == "1557f1686f69e75148604a3e5b3cc5ccc44d6c7cd6786f85a675c966f90d5655"
    receipt = VerificationReceipt.from_bytes(_RECEIPT, request=request)
    assert receipt == VerificationReceipt(request=request, outcome="valid")
    assert receipt.to_bytes() == _RECEIPT


@pytest.mark.parametrize("outcome", ["valid", "invalid", "unsupported", "error", "timeout"])
def test_distinct_technical_outcomes(outcome: VerificationOutcome) -> None:
    request = VerificationRequest.from_bytes(_REQUEST)
    raw = _change(_RECEIPT, outcome=outcome)
    receipt = VerificationReceipt.from_bytes(raw, request=request)
    assert receipt.outcome == outcome
    assert receipt.to_bytes() == raw


@pytest.mark.parametrize(
    "change",
    [
        {"tenant_id": "tenant-b"},
        {"subject_id": "assertion-2"},
        {"subject_revision": "event-3"},
        {"purpose": "other"},
        {"snapshot_digest": "c" * 64},
        {"evidence_digest": "c" * 64},
        {"observation_start": "2026-01-01T00:00:01Z"},
        {"observation_end": "2026-01-31T23:59:59Z"},
        {"verifier_id": "other"},
        {"verifier_version": "1.2.4"},
    ],
)
def test_receipt_cannot_be_reused_across_scopes(change: dict[str, str]) -> None:
    request = VerificationRequest.from_bytes(_REQUEST)
    other = replace(request, **change)
    assert other.digest != request.digest
    with pytest.raises(ValueError, match="does not match"):
        VerificationReceipt.from_bytes(_RECEIPT, request=other)


@pytest.mark.parametrize(
    "change",
    [
        {"version": "fardb.verification.request.v2"},
        {"tenant_id": "Tenant-A"},
        {"tenant_id": "a" * 65},
        {"tenant_id": ""},
        {"subject_id": " subject"},
        {"subject_id": "café"},
        {"subject_revision": 1},
        {"verifier_id": None},
        {"verifier_version": ""},
        {"purpose": "a" * 257},
        {"snapshot_digest": "A" * 64},
        {"evidence_digest": "a" * 63},
        {"observation_start": "2026-01-01T00:00:00"},
        {"observation_start": "2026-01-01T00:00:00+00:00"},
        {"observation_end": "2026-01-01T00:00:00Z"},
        {"observation_end": "2025-01-01T00:00:00Z"},
        {"extra": "unbound"},
    ],
)
def test_reject_invalid_request(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        VerificationRequest.from_bytes(_change(_REQUEST, **change))


@pytest.mark.parametrize(
    "raw",
    [
        b"[]",
        b"\xff",
        b"{" * 4097,
        b"[" * 1500 + b"]" * 1500,
        b" " + _REQUEST,
        _REQUEST.replace(b'"tenant_id":"tenant-a",', b""),
        _REQUEST.replace(b"{", b'{"tenant_id":"tenant-b",'),
        _RECEIPT,
    ],
)
def test_reject_malformed_or_noncanonical_request(raw: bytes) -> None:
    with pytest.raises(ValueError):
        VerificationRequest.from_bytes(raw)


@pytest.mark.parametrize(
    "raw",
    [
        _REQUEST,
        _change(_RECEIPT, version="fardb.verification.receipt.v2"),
        _change(_RECEIPT, verifier_id="other"),
        _change(_RECEIPT, verifier_version="1.2.4"),
        _change(_RECEIPT, request_digest="c" * 64),
        _change(_RECEIPT, outcome="plugin_verified"),
        _change(_RECEIPT, outcome="envelope_verified"),
        _change(_RECEIPT, outcome=True),
        _change(_RECEIPT, diagnostics="undisclosed"),
        _RECEIPT.replace(b"{", b'{"outcome":"invalid",'),
    ],
)
def test_reject_unbound_or_invalid_receipt(raw: bytes) -> None:
    with pytest.raises(ValueError):
        VerificationReceipt.from_bytes(raw, request=VerificationRequest.from_bytes(_REQUEST))


@pytest.mark.parametrize("value", ["2026-02-30T00:00:00Z", "2026-01-02T25:00:00Z"])
def test_invalid_utc_time_does_not_echo_input(value: str) -> None:
    with pytest.raises(ValueError, match="^Invalid UTC observation time$"):
        VerificationRequest.from_bytes(_change(_REQUEST, observation_end=value))


def test_missing_receipt_outcome_is_reported_as_missing() -> None:
    raw = _RECEIPT.replace(b'"outcome":"valid",', b"")
    with pytest.raises(ValueError, match="^Missing verification outcome$"):
        VerificationReceipt.from_bytes(raw, request=VerificationRequest.from_bytes(_REQUEST))
