"""Tenant-isolated, RBAC-guarded FarDb-GRAC-AGC onboarding API routes."""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response, status

from src.config.settings import Settings, get_settings
from src.governance.relationship_assertion_contract import CONTRACT_VERSION, load_contract_bundle
from src.logic.snapshot_attestation import ATTESTATION_VERSION_V2
from src.onboarding import (
    DISCLOSURE_POLICY_REF,
    ProposalPreflightInput,
    create_full_onboarding_registry,
    get_active_agc_verifier,
    inspect_runtime_environment,
    preflight_assertion_proposal,
    verify_domain_onboarding,
)

from ..auth import User, require_roles, resolve_user_roles
from ..graph_lifecycle import get_graph
from ..graph_lifecycle_providers import AuthoritativeGraphUnavailableError
from ..onboarding_models import (
    AGCCertificationSummaryResponse,
    DomainOnboardingReceiptResponse,
    IngestionAirlockReadinessResponse,
    OnboardingBlueprintResponse,
    OnboardingProposalPreflightRequest,
    OnboardingProposalPreflightResponse,
    OnboardingStageDescriptor,
    PredicateOnboardingStatusResponse,
    RoleSeparationGuide,
    TenantOnboardingStatusResponse,
)
from ..rate_limit import limiter
from ..tenant_context import TenantContext, get_tenant_context
from .ingestion import get_shared_quarantine_ledger

router = APIRouter(prefix="/api/onboarding", tags=["onboarding"])
logger = logging.getLogger(__name__)

_AIRLOCK_INTEGRITY_CACHE_TTL_SECONDS = 5.0
_AIRLOCK_REASON_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")
_airlock_cache_lock = threading.Lock()
_airlock_cache_entry: tuple[tuple[object, ...], float, IngestionAirlockReadinessResponse] | None = None

_STAGES: tuple[OnboardingStageDescriptor, ...] = (
    OnboardingStageDescriptor(
        stage_id="workspace_identity",
        pillar="FarDb",
        title="1. Tenant Workspace & Separation of Duties",
        summary=(
            "Bind an authenticated session to an isolated TenantContext and verify distinct "
            "proposer (analyst) and acceptor/operator principals."
        ),
        required_role="viewer",
    ),
    OnboardingStageDescriptor(
        stage_id="domain_conformance",
        pillar="FarDb",
        title="2. Domain Adapter & Predicate Conformance",
        summary=(
            "Run DomainConformanceSuite over a registered DomainAdapter and inspect predicate "
            "alignment with the frozen GRAC v1 contract."
        ),
        required_role="analyst",
    ),
    OnboardingStageDescriptor(
        stage_id="grac_proposal_preflight",
        pillar="GRAC",
        title="3. Governed Assertion Proposal Preflight",
        summary=(
            "Dry-run validate a candidate GRAC v1 assertion proposal (explicit confidence rules, "
            "bitemporal bounds, and separation of duties) without mutating the append-only store."
        ),
        required_role="analyst",
    ),
    OnboardingStageDescriptor(
        stage_id="agc_readiness_gate",
        pillar="AGC",
        title="4. Algebraic Graph Certification Readiness Gate",
        summary=(
            "Verify RFC 8785 JCS v2 deterministic snapshot canonicalization readiness under the "
            "claims-and-truth-policy protected-disclosure boundary."
        ),
        required_role="viewer",
    ),
)

_ROLE_MATRIX: tuple[RoleSeparationGuide, ...] = (
    RoleSeparationGuide(
        role="viewer",
        grac_authority="read_only",
        responsibilities="Inspect tenant onboarding status, public assertion explanations, and redacted AGC summaries.",
    ),
    RoleSeparationGuide(
        role="analyst",
        grac_authority="proposer",
        responsibilities="Verify domain conformance, run proposal preflights, and submit Proposed assertions.",
    ),
    RoleSeparationGuide(
        role="operator",
        grac_authority="acceptor / rebuild_operator",
        responsibilities=(
            "Review and determine assertions proposed by a distinct principal, and trigger fenced graph rebuilds."
        ),
    ),
    RoleSeparationGuide(
        role="admin",
        grac_authority="acceptor / rebuild_operator (distinct from proposer)",
        responsibilities="Full administrative and operator capabilities; must still respect proposer != acceptor.",
    ),
)


def _apply_no_store_headers(response: Response, *, vary_auth: bool = True) -> None:
    """Apply strict cache-control and content-type-sniffing headers."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if vary_auth:
        response.headers["Vary"] = "Authorization, X-Tenant-ID"


def _evaluate_agc_summary() -> AGCCertificationSummaryResponse:
    """Evaluate disclosure-safe AGC readiness against the active authoritative graph."""
    verifier = get_active_agc_verifier()
    try:
        target_graph = get_graph()
    except (AuthoritativeGraphUnavailableError, RuntimeError):
        raw_mode = getattr(verifier, "mode", "jcs_provenance_envelope")
        mode = "external_agc_plugin" if raw_mode == "external_agc_plugin" else "jcs_provenance_envelope"
        return AGCCertificationSummaryResponse(
            verifier_id=verifier.verifier_id,
            mode=mode,
            attestation_version=ATTESTATION_VERSION_V2,
            contract_version=CONTRACT_VERSION,
            deterministic_canonicalization_ready=False,
            certificate_status="failed",
            proprietary_details_redacted=True,
            disclosure_policy_ref=DISCLOSURE_POLICY_REF,
            diagnostics=["Authoritative graph is unavailable; AGC readiness cannot be verified."],
        )

    summary = verifier.evaluate_graph_readiness(target_graph)
    return AGCCertificationSummaryResponse(
        verifier_id=summary.verifier_id,
        mode=summary.mode,
        attestation_version=summary.attestation_version,
        contract_version=summary.contract_version,
        deterministic_canonicalization_ready=summary.deterministic_canonicalization_ready,
        certificate_status=summary.certificate_status,
        proprietary_details_redacted=summary.proprietary_details_redacted,
        disclosure_policy_ref=summary.disclosure_policy_ref,
        diagnostics=list(summary.diagnostics),
    )


def _airlock_cache_fingerprint(ledger: object) -> tuple[object, ...]:
    """Build a lightweight change-detection fingerprint for a quarantine ledger."""
    seq = getattr(ledger, "total_sequence", None)
    head = getattr(ledger, "head_sha256", None)
    spool_path = getattr(ledger, "_spool_path", None)
    spool_stat: tuple[int, int] | None = None
    if spool_path is not None:
        try:
            st = spool_path.stat()
            spool_stat = (st.st_mtime_ns, st.st_size)
        except OSError:
            spool_stat = (-1, -1)
    return (id(ledger), seq, head, spool_stat)


def _sanitize_airlock_log_reason(err: object) -> str:
    """Return a disclosure-safe short tag for operator logs without leaking paths or digests."""
    if isinstance(err, str) and _AIRLOCK_REASON_RE.fullmatch(err):
        return err
    return "integrity_check_failed"


def _evaluate_airlock_readiness(settings: Settings) -> IngestionAirlockReadinessResponse:
    """Evaluate disclosure-safe Ingestion Airlock quarantine ledger readiness.

    Returns only hash-chain validity and monotonic sequence count; raw payloads,
    receipt entries, and cryptographic digests are never disclosed. Uses a short
    fingerprint-keyed cache to avoid synchronously re-verifying an unchanged
    quarantine ledger on every status poll.
    """
    global _airlock_cache_entry
    try:
        ledger_settings = settings if hasattr(settings, "grac_ingestion_quarantine_spool_path") else None
        ledger = get_shared_quarantine_ledger(ledger_settings)
        fingerprint = _airlock_cache_fingerprint(ledger)
        now = time.monotonic()
        with _airlock_cache_lock:
            if (
                _airlock_cache_entry is not None
                and _airlock_cache_entry[0] == fingerprint
                and (now - _airlock_cache_entry[1]) < _AIRLOCK_INTEGRITY_CACHE_TTL_SECONDS
            ):
                return _airlock_cache_entry[2]

        chain_valid, _verified_count, err = ledger.verify_integrity()
        total_sequence = max(0, int(ledger.total_sequence))
        if not chain_valid:
            logger.warning(
                "Ingestion airlock quarantine ledger integrity check failed (total_sequence=%d, reason=%s)",
                total_sequence,
                _sanitize_airlock_log_reason(err),
            )
        result = IngestionAirlockReadinessResponse(
            chain_valid=bool(chain_valid),
            total_sequence=total_sequence,
            payloads_and_digests_redacted=True,
        )
        post_fingerprint = _airlock_cache_fingerprint(ledger)
        if post_fingerprint == fingerprint:
            with _airlock_cache_lock:
                _airlock_cache_entry = (fingerprint, time.monotonic(), result)
        return result
    except (OSError, RuntimeError, ValueError):
        return IngestionAirlockReadinessResponse(
            chain_valid=False,
            total_sequence=0,
            payloads_and_digests_redacted=True,
        )


@router.get("/blueprint", response_model=OnboardingBlueprintResponse)
@limiter.limit("30/minute")
def get_onboarding_blueprint(
    request: Request,
    response: Response,
) -> OnboardingBlueprintResponse:
    """Return the static, zero-secret FarDb-GRAC-AGC onboarding blueprint."""
    _ = request
    _apply_no_store_headers(response, vary_auth=False)
    registry = create_full_onboarding_registry()
    _contract, predicates_doc, _transitions = load_contract_bundle()
    governed_ids = sorted(item.id for item in predicates_doc.predicates)

    return OnboardingBlueprintResponse(
        contract_version=CONTRACT_VERSION,
        attestation_version=ATTESTATION_VERSION_V2,
        disclosure_policy_ref=DISCLOSURE_POLICY_REF,
        registered_domains=list(registry.list_domains()),
        governed_predicates=governed_ids,
        stages=list(_STAGES),
        role_matrix=list(_ROLE_MATRIX),
    )


@router.get("/status", response_model=TenantOnboardingStatusResponse)
@limiter.limit("30/minute")
def get_tenant_onboarding_status(
    request: Request,
    response: Response,
    tenant: Annotated[TenantContext, Depends(get_tenant_context)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> TenantOnboardingStatusResponse:
    """Return live onboarding readiness scoped to the authenticated caller's TenantContext."""
    _ = request
    _apply_no_store_headers(response)
    roles = sorted(resolve_user_roles(tenant.actor_id, settings))
    env_report = inspect_runtime_environment()
    registry = create_full_onboarding_registry()

    return TenantOnboardingStatusResponse(
        tenant_id=tenant.tenant_id,
        actor_id=tenant.actor_id,
        actor_roles=roles,
        tenant_isolation_enforced=tenant.isolation_enforced,
        separation_of_duties_configured=env_report.separation_of_duties_configured,
        can_propose_assertions=bool(set(roles) & {"analyst", "operator", "admin"}),
        can_operate_rebuilds=bool(set(roles) & {"operator", "admin"}),
        registered_domains=list(registry.list_domains()),
        agc_readiness=_evaluate_agc_summary(),
        ingestion_airlock_readiness=_evaluate_airlock_readiness(settings),
    )


@router.post(
    "/domains/{domain_id}/verify",
    response_model=DomainOnboardingReceiptResponse,
)
@limiter.limit("15/minute")
def verify_registered_domain(
    request: Request,
    response: Response,
    domain_id: Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")],
    tenant: Annotated[TenantContext, Depends(get_tenant_context)],
    _authorized_user: Annotated[User, Depends(require_roles("analyst", "operator", "admin"))],
) -> DomainOnboardingReceiptResponse:
    """Run read-only DomainConformanceSuite, GRAC predicate alignment, and AGC precheck."""
    _ = (request, tenant, _authorized_user)
    _apply_no_store_headers(response)
    registry = create_full_onboarding_registry()
    if not registry.contains(domain_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown domain adapter '{domain_id}'.",
        )

    receipt = verify_domain_onboarding(registry.get(domain_id))
    return DomainOnboardingReceiptResponse(
        domain_id=receipt.domain_id,
        passed=receipt.passed,
        conformance_checks_run=receipt.conformance_checks_run,
        entity_types=list(receipt.entity_types),
        predicate_ids=list(receipt.predicate_ids),
        grac_governed_predicates=list(receipt.grac_governed_predicates),
        unregistered_predicates=list(receipt.unregistered_predicates),
        predicate_statuses=[
            PredicateOnboardingStatusResponse(
                predicate_id=item.predicate_id,
                governed_in_grac_v1=item.governed_in_grac_v1,
                method_ids=list(item.method_ids),
                projection_purpose=item.projection_purpose,
                claim_class=item.claim_class,
            )
            for item in receipt.predicate_statuses
        ],
        agc_precheck_status=receipt.agc_precheck_status,
        claim_class=receipt.claim_class,
        failures=list(receipt.failures),
    )


@router.post(
    "/preflight-proposal",
    response_model=OnboardingProposalPreflightResponse,
)
@limiter.limit("20/minute")
def preflight_proposal_endpoint(
    request: Request,
    response: Response,
    body: OnboardingProposalPreflightRequest,
    tenant: Annotated[TenantContext, Depends(get_tenant_context)],
    _authorized_user: Annotated[User, Depends(require_roles("analyst", "operator", "admin"))],
) -> OnboardingProposalPreflightResponse:
    """Dry-run validate a candidate GRAC v1 proposal without mutating persistence."""
    _ = (request, _authorized_user)
    _apply_no_store_headers(response)
    result = preflight_assertion_proposal(
        ProposalPreflightInput(
            assertion_id=body.assertion_id,
            predicate_id=body.predicate_id,
            subject_id=body.subject_id,
            object_id=body.object_id,
            method_id=body.method_id,
            proposition=body.proposition,
            effective_from=body.effective_from,
            effective_to=body.effective_to,
            confidence_status=body.confidence_status,
            confidence_bp=body.confidence_bp,
            confidence_type=body.confidence_type,
            confidence_method=body.confidence_method,
            proposer_id=tenant.actor_id,
            intended_acceptor_id=body.intended_acceptor_id,
        )
    )
    return OnboardingProposalPreflightResponse(
        valid=result.valid,
        contract_version=result.contract_version,
        predicate_registered=result.predicate_registered,
        method_allowed=result.method_allowed,
        separation_of_duties_ready=result.separation_of_duties_ready,
        projection_edge_type=result.projection_edge_type,
        projection_purpose=result.projection_purpose,
        errors=list(result.errors),
        warnings=list(result.warnings),
    )
