"""Domain adapter, GRAC v1 predicate alignment, and proposal preflight onboarding.

Bridges ``src/domain_sdk/`` (ADR 0013), ``src/governance/relationship_assertion_contract.py``
(GRAC v1), and the disclosure-safe AGC canonicalization boundary so new domains,
predicates, and candidate proposals can be verified without mutating graph or
append-only assertion tables.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from src.domain_sdk.conformance import DomainConformanceSuite
from src.domain_sdk.financial_adapter import FinancialDomainAdapter
from src.domain_sdk.human_resources_adapter import HumanResourcesDomainAdapter
from src.domain_sdk.protocol import DomainAdapter
from src.domain_sdk.registry import DomainRegistry
from src.governance.relationship_assertion_contract import (
    CONTRACT_VERSION,
    CONTRACTS_V1_DIR,
    REQUIRED_PREDICATE_ID,
    PredicateSpec,
    load_contract_bundle,
)

from .agc_boundary import JCSAttestationEnvelopeVerifier, get_active_agc_verifier

ClaimClass = Literal["CURRENT", "NEXT", "RESEARCH"]
AGCPrecheckStatus = Literal["digest_verified", "failed"]


@dataclass(frozen=True)
class PredicateOnboardingStatus:
    """Alignment record for a single domain or GRAC predicate."""

    predicate_id: str
    governed_in_grac_v1: bool
    method_ids: tuple[str, ...]
    projection_purpose: str | None
    claim_class: ClaimClass


@dataclass(frozen=True)
class DomainOnboardingReceipt:
    """Immutable, disclosure-safe onboarding receipt for a DomainAdapter."""

    domain_id: str
    passed: bool
    conformance_checks_run: int
    entity_types: tuple[str, ...]
    predicate_ids: tuple[str, ...]
    grac_governed_predicates: tuple[str, ...]
    unregistered_predicates: tuple[str, ...]
    predicate_statuses: tuple[PredicateOnboardingStatus, ...]
    agc_precheck_status: AGCPrecheckStatus
    claim_class: ClaimClass
    failures: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProposalPreflightInput:
    """Input fields for a side-effect-free GRAC v1 assertion proposal dry-run."""

    assertion_id: str
    predicate_id: str
    subject_id: str
    object_id: str
    method_id: str
    proposition: str
    effective_from: datetime
    effective_to: datetime | None = None
    confidence_status: Literal["assessed", "not_assessed"] = "not_assessed"
    confidence_bp: int | None = None
    confidence_type: str | None = None
    confidence_method: str | None = None
    proposer_id: str | None = None
    intended_acceptor_id: str | None = None


@dataclass(frozen=True)
class ProposalPreflightResult:
    """Structured outcome of validating a candidate GRAC v1 proposal offline."""

    valid: bool
    contract_version: str
    predicate_registered: bool
    method_allowed: bool
    separation_of_duties_ready: bool
    projection_edge_type: str | None
    projection_purpose: str | None
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def create_full_onboarding_registry() -> DomainRegistry:
    """Build a DomainRegistry pre-populated with all built-in reference domain adapters."""
    registry = DomainRegistry()
    registry.register(FinancialDomainAdapter())
    registry.register(HumanResourcesDomainAdapter())
    return registry


def _classify_predicate(
    predicate_id: str,
    grac_map: dict[str, PredicateSpec],
) -> PredicateOnboardingStatus:
    """Classify a predicate against the frozen GRAC v1 predicate contract."""
    spec = grac_map.get(predicate_id)
    if spec is None:
        return PredicateOnboardingStatus(
            predicate_id=predicate_id,
            governed_in_grac_v1=False,
            method_ids=(),
            projection_purpose=None,
            claim_class="RESEARCH",
        )

    claim: ClaimClass = "CURRENT" if predicate_id == REQUIRED_PREDICATE_ID else "NEXT"
    return PredicateOnboardingStatus(
        predicate_id=predicate_id,
        governed_in_grac_v1=True,
        method_ids=tuple(sorted(spec.method_ids)),
        projection_purpose=spec.projection.purpose,
        claim_class=claim,
    )


def verify_domain_onboarding(
    adapter: DomainAdapter,
    *,
    contracts_dir: Path = CONTRACTS_V1_DIR,
) -> DomainOnboardingReceipt:
    """Run DomainConformanceSuite, GRAC predicate checks, and AGC canonicalization gate."""
    conformance = DomainConformanceSuite().run(adapter)
    failures: list[str] = list(conformance.failures)

    grac_map: dict[str, PredicateSpec] = {}
    try:
        _contract, predicates_doc, _transitions = load_contract_bundle(contracts_dir)
        grac_map = {item.id: item for item in predicates_doc.predicates}
    except Exception:
        failures.append("GRAC contract bundle failed to load.")

    domain_id = getattr(adapter, "domain_id", "unknown")
    entity_types = tuple(sorted(getattr(adapter, "entity_types", ())))
    declared_predicates = sorted(getattr(adapter, "predicate_ids", ()))

    # Financial adapter bridges canonical graph edges alongside the evidenced GRAC v1 slice.
    inspected_predicates = list(declared_predicates)
    if (
        domain_id == "financial"
        and REQUIRED_PREDICATE_ID in grac_map
        and REQUIRED_PREDICATE_ID not in inspected_predicates
    ):
        inspected_predicates.append(REQUIRED_PREDICATE_ID)
        inspected_predicates.sort()

    statuses = tuple(_classify_predicate(pid, grac_map) for pid in inspected_predicates)
    governed = tuple(item.predicate_id for item in statuses if item.governed_in_grac_v1)
    unregistered = tuple(item.predicate_id for item in statuses if not item.governed_in_grac_v1)

    agc_status: AGCPrecheckStatus = "failed"
    if conformance.passed:
        sample_graph = adapter.to_canonical_graph(adapter.sample_entities())
        verifier = get_active_agc_verifier()
        envelope_check = JCSAttestationEnvelopeVerifier().evaluate_graph_readiness(sample_graph)
        plugin_check = verifier.evaluate_graph_readiness(sample_graph)
        if envelope_check.deterministic_canonicalization_ready and plugin_check.deterministic_canonicalization_ready:
            agc_status = "digest_verified"
        else:
            failures.extend(envelope_check.diagnostics)
            if verifier.verifier_id != JCSAttestationEnvelopeVerifier().verifier_id:
                failures.extend(plugin_check.diagnostics)

    if domain_id == "financial" and REQUIRED_PREDICATE_ID in governed:
        domain_claim: ClaimClass = "NEXT"
    else:
        domain_claim = "RESEARCH"

    return DomainOnboardingReceipt(
        domain_id=domain_id,
        passed=not failures and agc_status == "digest_verified",
        conformance_checks_run=conformance.checks_run,
        entity_types=entity_types,
        predicate_ids=tuple(declared_predicates),
        grac_governed_predicates=governed,
        unregistered_predicates=unregistered,
        predicate_statuses=statuses,
        agc_precheck_status=agc_status,
        claim_class=domain_claim,
        failures=tuple(failures),
    )


def _validate_proposal_identity_fields(proposal: ProposalPreflightInput, errors: list[str]) -> None:
    """Validate non-empty string identifiers on a candidate GRAC proposal."""
    for field_name, raw_value in (
        ("assertion_id", proposal.assertion_id),
        ("predicate_id", proposal.predicate_id),
        ("subject_id", proposal.subject_id),
        ("object_id", proposal.object_id),
        ("method_id", proposal.method_id),
        ("proposition", proposal.proposition),
    ):
        if not isinstance(raw_value, str) or not raw_value.strip():
            errors.append(f"{field_name} must be a non-empty string")

    if (
        proposal.subject_id.strip()
        and proposal.object_id.strip()
        and proposal.subject_id.strip() == proposal.object_id.strip()
    ):
        errors.append("subject_id and object_id must refer to distinct entities")


def _validate_proposal_temporal_bounds(proposal: ProposalPreflightInput, errors: list[str]) -> None:
    """Validate bitemporal effective_from / effective_to UTC interval invariants."""
    from_offset = proposal.effective_from.utcoffset()
    if from_offset is None or from_offset.total_seconds() != 0:
        errors.append("effective_from must be timezone-aware UTC")
        return
    if proposal.effective_to is None:
        return
    to_offset = proposal.effective_to.utcoffset()
    if to_offset is None or to_offset.total_seconds() != 0:
        errors.append("effective_to must be timezone-aware UTC")
        return
    if proposal.effective_to < proposal.effective_from:
        errors.append("effective_to must not precede effective_from")


def _validate_proposal_confidence(proposal: ProposalPreflightInput, errors: list[str]) -> None:
    """Enforce GRAC v1 explicit confidence characterization rules (Invariant #4)."""
    if proposal.confidence_status == "not_assessed":
        if any(
            item is not None for item in (proposal.confidence_bp, proposal.confidence_type, proposal.confidence_method)
        ):
            errors.append(
                "confidence_bp, confidence_type, and confidence_method must be omitted "
                "when confidence_status is 'not_assessed'"
            )
        return

    if proposal.confidence_status != "assessed":
        errors.append(f"Unsupported confidence_status: {proposal.confidence_status!r}")
        return

    if (
        proposal.confidence_bp is None
        or isinstance(proposal.confidence_bp, bool)
        or not isinstance(proposal.confidence_bp, int)
    ):
        errors.append("confidence_bp is required as an integer in [0, 10000] when confidence_status is 'assessed'")
    elif not 0 <= proposal.confidence_bp <= 10_000:
        errors.append("confidence_bp must be between 0 and 10000 basis points")

    if not proposal.confidence_type or not proposal.confidence_type.strip():
        errors.append("confidence_type is required when confidence_status is 'assessed'")
    if not proposal.confidence_method or not proposal.confidence_method.strip():
        errors.append("confidence_method is required when confidence_status is 'assessed'")


def preflight_assertion_proposal(
    proposal: ProposalPreflightInput,
    *,
    contracts_dir: Path = CONTRACTS_V1_DIR,
) -> ProposalPreflightResult:
    """Dry-run validate a candidate GRAC v1 proposal without mutating persistence."""
    errors: list[str] = []
    warnings: list[str] = []

    _validate_proposal_identity_fields(proposal, errors)
    _validate_proposal_temporal_bounds(proposal, errors)
    _validate_proposal_confidence(proposal, errors)

    separation_ready = True
    proposer_clean = (proposal.proposer_id or "").strip()
    acceptor_clean = (proposal.intended_acceptor_id or "").strip()
    if proposer_clean and acceptor_clean:
        if proposer_clean == acceptor_clean:
            separation_ready = False
            errors.append(
                "GRAC Invariant #12 violation: proposer_id and intended_acceptor_id must be distinct principals"
            )
    else:
        separation_ready = False
        warnings.append(
            "Supply intended_acceptor_id distinct from proposer_id before determination to satisfy GRAC Invariant #12."
        )

    try:
        _contract, predicates_doc, _transitions = load_contract_bundle(contracts_dir)
    except Exception:
        errors.append("GRAC contract bundle failed to load.")
        return ProposalPreflightResult(
            valid=False,
            contract_version=CONTRACT_VERSION,
            predicate_registered=False,
            method_allowed=False,
            separation_of_duties_ready=separation_ready,
            projection_edge_type=None,
            projection_purpose=None,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    pred_map = {item.id: item for item in predicates_doc.predicates}
    spec = pred_map.get(proposal.predicate_id.strip())
    if spec is None:
        errors.append(f"Predicate {proposal.predicate_id!r} is not registered in {CONTRACT_VERSION}")
        return ProposalPreflightResult(
            valid=False,
            contract_version=CONTRACT_VERSION,
            predicate_registered=False,
            method_allowed=False,
            separation_of_duties_ready=separation_ready,
            projection_edge_type=None,
            projection_purpose=None,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    method_allowed = proposal.method_id.strip() in spec.method_ids
    if not method_allowed:
        allowed_methods = sorted(spec.method_ids)
        errors.append(
            f"Method {proposal.method_id!r} is not permitted for predicate {spec.id!r}; allowed: {allowed_methods}"
        )

    return ProposalPreflightResult(
        valid=not errors,
        contract_version=CONTRACT_VERSION,
        predicate_registered=True,
        method_allowed=method_allowed,
        separation_of_duties_ready=separation_ready,
        projection_edge_type=spec.projection.edge_type,
        projection_purpose=spec.projection.purpose,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )
