"""Standalone, zero-dependency disclosure-safe AGC verifier protocol and validator.

Allows private AGC repositories (such as ``DashFin-FarDb/agc-grac``) to implement and
test ``AlgebraicCertificateVerifier`` adapters in a clean isolated environment without
installing FarDb's heavyweight runtime dependencies (FastAPI, Gradio, Pandas, Boto3).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol, runtime_checkable

DISCLOSURE_POLICY_REF: Final[str] = "docs/strategy/claims-and-truth-policy.md#client-sla-telemetry-boundary"
DEFAULT_VERIFIER_ID: Final[str] = "fardb.jcs_provenance_envelope.v2"

AGCMode = Literal["jcs_provenance_envelope", "external_agc_plugin"]
AGCCertificateStatus = Literal["envelope_verified", "plugin_verified", "failed"]

_FORBIDDEN_DIAGNOSTIC_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b[0-9a-fA-F]{64}\b"),
    re.compile(r"(?i)\b(semiring|monomial|polynomial_terms|sparse_incidence|raw_audit_payload)\b"),
    re.compile(r"(?i)\b(secret_key|password|bearer\s+[A-Za-z0-9._-]+|rw_live_)\b"),
)
_MAX_DIAGNOSTIC_LEN = 256
_MAX_DIAGNOSTIC_ITEMS = 8


@dataclass(frozen=True)
class AGCCertificationSummary:
    """Redacted, disclosure-safe summary of Algebraic Graph Certification readiness."""

    verifier_id: str
    mode: AGCMode
    attestation_version: str
    contract_version: str
    deterministic_canonicalization_ready: bool
    certificate_status: AGCCertificateStatus
    proprietary_details_redacted: Literal[True]
    disclosure_policy_ref: str
    diagnostics: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Enforce the non-negotiable redaction invariant at construction time."""
        if self.proprietary_details_redacted is not True:
            raise ValueError("proprietary_details_redacted must always be True")


@runtime_checkable
class AlgebraicCertificateVerifier(Protocol):
    """Plug-in protocol for external AGC verifiers operating over canonical graph state."""

    @property
    def verifier_id(self) -> str:
        """Return a stable, non-sensitive identifier for the verifier implementation."""
        ...

    def evaluate_graph_readiness(self, graph: Any) -> AGCCertificationSummary:
        """Evaluate AGC certification readiness for ``graph`` without leaking secrets."""
        ...


def validate_disclosure_safe_summary(summary: Any) -> Any:
    """Validate that an ``AGCCertificationSummary`` obeys the protected-disclosure boundary."""
    if getattr(summary, "proprietary_details_redacted", None) is not True:
        raise ValueError("AGCCertificationSummary must enforce proprietary_details_redacted=True")
    diagnostics = getattr(summary, "diagnostics", ())
    if len(diagnostics) > _MAX_DIAGNOSTIC_ITEMS:
        raise ValueError(f"AGCCertificationSummary diagnostics exceed maximum count ({_MAX_DIAGNOSTIC_ITEMS})")
    for idx, line in enumerate(diagnostics):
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
    "validate_disclosure_safe_summary",
]
