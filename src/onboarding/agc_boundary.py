"""Disclosure-safe Algebraic Graph Certification (AGC) onboarding boundary.

Per ``docs/strategy/claims-and-truth-policy.md`` (Client SLA telemetry boundary),
proprietary Algebraic Graph Certificate (AGC) implementation details, raw audit
payloads, and cross-tenant graph contents are excluded from client and public
disclosures. This module defines the public plug-in protocol and the default
RFC 8785 JCS provenance envelope readiness check without exposing proprietary
algebraic state or raw graph digests.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol, runtime_checkable

from src.logic.snapshot_attestation import (
    ATTESTATION_VERSION_V2,
    CONTRACT_VERSION_GRAC_V1,
    CanonicalizationValidationError,
    compute_graph_snapshot_hash,
)

DISCLOSURE_POLICY_REF: Final[str] = "docs/strategy/claims-and-truth-policy.md#client-sla-telemetry-boundary"
DEFAULT_VERIFIER_ID: Final[str] = "fardb.jcs_provenance_envelope.v2"

AGCMode = Literal["jcs_provenance_envelope", "external_agc_plugin"]
AGCCertificateStatus = Literal["envelope_verified", "plugin_verified", "failed"]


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


class JCSAttestationEnvelopeVerifier:
    """Default open verifier validating RFC 8785 JCS deterministic snapshot readiness."""

    @property
    def verifier_id(self) -> str:
        """Return the built-in open JCS envelope verifier identifier."""
        return DEFAULT_VERIFIER_ID

    def evaluate_graph_readiness(self, graph: Any) -> AGCCertificationSummary:
        """Verify two-pass RFC 8785 JCS digest determinism without disclosing raw hashes."""
        try:
            first_digest = compute_graph_snapshot_hash(
                graph,
                attestation_version=ATTESTATION_VERSION_V2,
                contract_version=CONTRACT_VERSION_GRAC_V1,
            )
            second_digest = compute_graph_snapshot_hash(
                graph,
                attestation_version=ATTESTATION_VERSION_V2,
                contract_version=CONTRACT_VERSION_GRAC_V1,
            )
        except (CanonicalizationValidationError, TypeError, ValueError) as exc:
            return AGCCertificationSummary(
                verifier_id=self.verifier_id,
                mode="jcs_provenance_envelope",
                attestation_version=ATTESTATION_VERSION_V2,
                contract_version=CONTRACT_VERSION_GRAC_V1,
                deterministic_canonicalization_ready=False,
                certificate_status="failed",
                proprietary_details_redacted=True,
                disclosure_policy_ref=DISCLOSURE_POLICY_REF,
                diagnostics=(f"Canonical snapshot precheck failed: {exc}",),
            )

        is_deterministic = bool(first_digest) and len(first_digest) == 64 and first_digest == second_digest
        if not is_deterministic:
            return AGCCertificationSummary(
                verifier_id=self.verifier_id,
                mode="jcs_provenance_envelope",
                attestation_version=ATTESTATION_VERSION_V2,
                contract_version=CONTRACT_VERSION_GRAC_V1,
                deterministic_canonicalization_ready=False,
                certificate_status="failed",
                proprietary_details_redacted=True,
                disclosure_policy_ref=DISCLOSURE_POLICY_REF,
                diagnostics=("Two-pass RFC 8785 canonical digest comparison did not stabilize.",),
            )

        return AGCCertificationSummary(
            verifier_id=self.verifier_id,
            mode="jcs_provenance_envelope",
            attestation_version=ATTESTATION_VERSION_V2,
            contract_version=CONTRACT_VERSION_GRAC_V1,
            deterministic_canonicalization_ready=True,
            certificate_status="envelope_verified",
            proprietary_details_redacted=True,
            disclosure_policy_ref=DISCLOSURE_POLICY_REF,
            diagnostics=("RFC 8785 JCS v2 snapshot envelope verified; proprietary AGC internals excluded by policy.",),
        )


_verifier_lock = threading.RLock()
_active_verifier: AlgebraicCertificateVerifier = JCSAttestationEnvelopeVerifier()


def register_agc_verifier(verifier: AlgebraicCertificateVerifier) -> None:
    """Register an external ``AlgebraicCertificateVerifier`` plug-in."""
    if not isinstance(verifier, AlgebraicCertificateVerifier):
        raise TypeError(f"Expected AlgebraicCertificateVerifier, got {type(verifier).__name__}")
    verifier_name = verifier.verifier_id.strip()
    if not verifier_name:
        raise ValueError("verifier_id must be a non-empty string")
    global _active_verifier
    with _verifier_lock:
        _active_verifier = verifier


def get_active_agc_verifier() -> AlgebraicCertificateVerifier:
    """Return the currently active ``AlgebraicCertificateVerifier``."""
    with _verifier_lock:
        return _active_verifier


def reset_agc_verifier() -> None:
    """Reset the active AGC verifier back to the default open JCS envelope verifier."""
    global _active_verifier
    with _verifier_lock:
        _active_verifier = JCSAttestationEnvelopeVerifier()
