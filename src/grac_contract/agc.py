"""Public disclosure-safe AGC verifier plugin seam for FarDb.

Re-exports the protected-disclosure plugin protocol from ``src.onboarding.agc_boundary``
together with strict runtime disclosure validation so external AGC adapters (such as
``DashFin-FarDb/agc-grac``) can integrate unidirectionally without exposing proprietary
algebraic state, raw proof payloads, or raw graph digests.
"""

from __future__ import annotations

import re

from src.onboarding.agc_boundary import (
    DEFAULT_VERIFIER_ID,
    DISCLOSURE_POLICY_REF,
    AGCCertificateStatus,
    AGCCertificationSummary,
    AGCMode,
    AlgebraicCertificateVerifier,
    JCSAttestationEnvelopeVerifier,
    get_active_agc_verifier,
    register_agc_verifier,
    reset_agc_verifier,
)

_FORBIDDEN_DIAGNOSTIC_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b[0-9a-fA-F]{64}\b"),  # raw 64-hex SHA-256 digests
    re.compile(r"(?i)\b(semiring|monomial|polynomial_terms|sparse_incidence|raw_audit_payload)\b"),
    re.compile(r"(?i)\b(secret_key|password|bearer\s+[A-Za-z0-9._-]+|rw_live_)\b"),
)
_MAX_DIAGNOSTIC_LEN = 256
_MAX_DIAGNOSTIC_ITEMS = 8


def validate_disclosure_safe_summary(summary: AGCCertificationSummary) -> AGCCertificationSummary:
    """Validate that an ``AGCCertificationSummary`` obeys the protected-disclosure boundary."""
    if not isinstance(summary, AGCCertificationSummary):
        raise TypeError(f"Expected AGCCertificationSummary, got {type(summary).__name__}")
    if summary.proprietary_details_redacted is not True:
        raise ValueError("AGCCertificationSummary must enforce proprietary_details_redacted=True")
    if len(summary.diagnostics) > _MAX_DIAGNOSTIC_ITEMS:
        raise ValueError(f"AGCCertificationSummary diagnostics exceed maximum count ({_MAX_DIAGNOSTIC_ITEMS})")
    for idx, line in enumerate(summary.diagnostics):
        if not isinstance(line, str):
            raise TypeError(f"diagnostics[{idx}] must be a string")
        if len(line) > _MAX_DIAGNOSTIC_LEN:
            raise ValueError(f"diagnostics[{idx}] exceeds maximum length ({_MAX_DIAGNOSTIC_LEN})")
        for pattern in _FORBIDDEN_DIAGNOSTIC_PATTERNS:
            if pattern.search(line):
                raise ValueError(f"diagnostics[{idx}] violates protected-disclosure policy ({DISCLOSURE_POLICY_REF})")
    return summary


__all__ = [
    "AGCCertificateStatus",
    "AGCCertificationSummary",
    "AGCMode",
    "AlgebraicCertificateVerifier",
    "DEFAULT_VERIFIER_ID",
    "DISCLOSURE_POLICY_REF",
    "JCSAttestationEnvelopeVerifier",
    "get_active_agc_verifier",
    "register_agc_verifier",
    "reset_agc_verifier",
    "validate_disclosure_safe_summary",
]
