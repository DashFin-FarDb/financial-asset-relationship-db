"""Golden interchange vectors for assertion verification, independent of graph readiness."""

from __future__ import annotations

import importlib
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from src.governance.relationship_assertion import ENTITY_ID_LEN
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
    """Replace fields while keeping the fixture encoding canonical."""
    return json.dumps({**json.loads(raw), **fields}, sort_keys=True, separators=(",", ":")).encode("ascii")


def test_golden_request_and_receipt() -> None:
    """Pin the request bytes, digest and matching receipt."""
    request = VerificationRequest.from_bytes(_REQUEST)
    assert request.to_bytes() == _REQUEST
    assert request.digest == "1557f1686f69e75148604a3e5b3cc5ccc44d6c7cd6786f85a675c966f90d5655"
    receipt = VerificationReceipt.from_bytes(_RECEIPT, request=request)
    assert receipt == VerificationReceipt(request=request, outcome="valid")
    assert receipt.to_bytes() == _RECEIPT


@pytest.mark.parametrize("field", ["subject_id", "subject_revision"])
def test_opaque_grac_identity_preserves_spelling_and_scope(field: str) -> None:
    """Keep distinct Unicode and whitespace spellings bound to distinct requests."""
    identities = ("bond 1", " bond 1 ", "café", "cafe\u0301", "債" * ENTITY_ID_LEN, "🚀" * ENTITY_ID_LEN)
    requests = [VerificationRequest.from_bytes(_change(_REQUEST, **{field: value})) for value in identities]
    for value, request in zip(identities, requests, strict=True):
        assert getattr(request, field) == value
        assert request.to_bytes() == _change(_REQUEST, **{field: value})
    assert len({request.digest for request in requests}) == len(identities)
    receipt = VerificationReceipt(request=requests[0], outcome="valid")
    with pytest.raises(ValueError, match="does not match"):
        VerificationReceipt.from_bytes(receipt.to_bytes(), request=requests[1])


@pytest.mark.parametrize("field", ["subject_id", "subject_revision"])
@pytest.mark.parametrize("value", ["", " \t ", "a" * (ENTITY_ID_LEN + 1), "\ud800", "\udfff"])
def test_reject_invalid_grac_identity(field: str, value: str) -> None:
    """Reject blanks, oversized strings and non-scalar values."""
    with pytest.raises(ValueError):
        VerificationRequest.from_bytes(_change(_REQUEST, **{field: value}))


def test_reject_surrogate_pair_alias_before_encoding() -> None:
    """Prevent two Python strings from producing the same digest."""
    request = VerificationRequest.from_bytes(_REQUEST)
    # Python's ASCII JSON encoder emits the same bytes for a surrogate pair and the scalar it represents.
    with pytest.raises(ValueError):
        replace(request, subject_id="\ud83d\ude80")


@pytest.mark.parametrize("outcome", ["valid", "invalid", "unsupported", "error", "timeout"])
def test_distinct_technical_outcomes(outcome: VerificationOutcome) -> None:
    """Round-trip every supported result independently."""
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
    """Require each request field to affect receipt verification."""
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
    """Reject invalid scope fields even in correctly encoded JSON."""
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
    """Reject invalid syntax, duplicate fields and unexpected wire forms."""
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
    """Reject altered commitments, unknown outcomes and extra fields."""
    with pytest.raises(ValueError):
        VerificationReceipt.from_bytes(raw, request=VerificationRequest.from_bytes(_REQUEST))


@pytest.mark.parametrize("value", ["2026-02-30T00:00:00Z", "2026-01-02T25:00:00Z"])
def test_invalid_utc_time_does_not_echo_input(value: str) -> None:
    """Keep rejected calendar values out of exception messages."""
    with pytest.raises(ValueError, match="^Invalid UTC observation time$"):
        VerificationRequest.from_bytes(_change(_REQUEST, observation_end=value))


def test_missing_receipt_outcome_is_reported_as_missing() -> None:
    """Distinguish a missing outcome from an unknown one."""
    raw = _RECEIPT.replace(b'"outcome":"valid",', b"")
    with pytest.raises(ValueError, match="^Missing verification outcome$"):
        VerificationReceipt.from_bytes(raw, request=VerificationRequest.from_bytes(_REQUEST))


def test_standalone_verification_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the independent build context in sync and exchange canonical bytes across the boundary."""
    root = Path(__file__).resolve().parents[3]
    package = root / "packages" / "fardb-grac-contract"
    # The standalone project must build from its own directory without a sibling checkout.
    source = root / "src" / "onboarding" / "verification_contract.py"
    bundled = package / "fardb_grac_contract" / source.name
    assert bundled.read_bytes() == source.read_bytes()
    monkeypatch.syspath_prepend(str(package))
    prefix = "fardb_grac_contract"
    for name in tuple(sys.modules):
        if name == prefix or name.startswith(f"{prefix}."):
            monkeypatch.delitem(sys.modules, name)
    try:
        standalone = importlib.import_module(prefix)
        assert standalone.__file__ is not None
        assert Path(standalone.__file__).resolve().parent == bundled.parent
        request = standalone.VerificationRequest.from_bytes(_REQUEST)
        assert request.to_bytes() == _REQUEST
        assert standalone.VerificationReceipt.from_bytes(_RECEIPT, request=request).to_bytes() == _RECEIPT
        expected = VerificationRequest.from_bytes(_REQUEST)
        for outcome in ("valid", "invalid", "unsupported", "error", "timeout"):
            raw = standalone.VerificationReceipt(request=request, outcome=outcome).to_bytes()
            assert VerificationReceipt.from_bytes(raw, request=expected).outcome == outcome
        with pytest.raises(ValueError, match="does not match"):
            standalone.VerificationReceipt.from_bytes(_RECEIPT, request=replace(request, subject_id="bond 1"))
    finally:
        for name in tuple(sys.modules):
            if name == prefix or name.startswith(f"{prefix}."):
                del sys.modules[name]
