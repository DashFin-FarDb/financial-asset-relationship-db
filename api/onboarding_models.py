"""Pydantic request and response models for the FarDb-GRAC-AGC onboarding API."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class OnboardingStageDescriptor(BaseModel):
    """Static metadata describing one stage of the FarDb-GRAC-AGC onboarding flow."""

    model_config = ConfigDict(extra="forbid")

    stage_id: str
    pillar: Literal["FarDb", "GRAC", "AGC", "Governance"]
    title: str
    summary: str
    required_role: str


class RoleSeparationGuide(BaseModel):
    """Role boundary description enforcing GRAC Invariant #12 separation of duties."""

    model_config = ConfigDict(extra="forbid")

    role: str
    grac_authority: str
    responsibilities: str


class OnboardingBlueprintResponse(BaseModel):
    """Public, zero-secret onboarding blueprint returned before or during sign-in."""

    model_config = ConfigDict(extra="forbid")

    contract_version: str
    attestation_version: str
    disclosure_policy_ref: str
    registered_domains: list[str]
    governed_predicates: list[str]
    stages: list[OnboardingStageDescriptor]
    role_matrix: list[RoleSeparationGuide]


class AGCCertificationSummaryResponse(BaseModel):
    """Disclosure-safe Algebraic Graph Certification readiness summary."""

    model_config = ConfigDict(extra="forbid")

    verifier_id: str
    mode: Literal["jcs_provenance_envelope", "external_agc_plugin"]
    attestation_version: str
    contract_version: str
    deterministic_canonicalization_ready: bool
    certificate_status: Literal["envelope_verified", "plugin_verified", "failed"]
    proprietary_details_redacted: Literal[True]
    disclosure_policy_ref: str
    diagnostics: list[str]


class IngestionAirlockReadinessResponse(BaseModel):
    """Disclosure-safe Ingestion Airlock quarantine ledger readiness summary.

    Exposes only hash-chain validity and monotonic sequence count; raw payloads,
    receipt entries, and cryptographic digests are strictly omitted.
    """

    model_config = ConfigDict(extra="forbid")

    chain_valid: bool
    total_sequence: int = Field(ge=0)
    payloads_and_digests_redacted: Literal[True] = True


class TenantOnboardingStatusResponse(BaseModel):
    """Tenant-scoped live onboarding readiness status."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    actor_id: str
    actor_roles: list[str]
    tenant_isolation_enforced: bool
    separation_of_duties_configured: bool
    can_propose_assertions: bool
    can_operate_rebuilds: bool
    registered_domains: list[str]
    agc_readiness: AGCCertificationSummaryResponse
    ingestion_airlock_readiness: IngestionAirlockReadinessResponse


class PredicateOnboardingStatusResponse(BaseModel):
    """GRAC predicate alignment status for one domain predicate."""

    model_config = ConfigDict(extra="forbid")

    predicate_id: str
    governed_in_grac_v1: bool
    method_ids: list[str]
    projection_purpose: str | None = None
    claim_class: Literal["CURRENT", "NEXT", "RESEARCH"]


class DomainOnboardingReceiptResponse(BaseModel):
    """Disclosure-safe domain onboarding conformance receipt."""

    model_config = ConfigDict(extra="forbid")

    domain_id: str
    passed: bool
    conformance_checks_run: int
    entity_types: list[str]
    predicate_ids: list[str]
    grac_governed_predicates: list[str]
    unregistered_predicates: list[str]
    predicate_statuses: list[PredicateOnboardingStatusResponse]
    agc_precheck_status: Literal["digest_verified", "failed"]
    claim_class: Literal["CURRENT", "NEXT", "RESEARCH"]
    failures: list[str]


class OnboardingProposalPreflightRequest(BaseModel):
    """Request body for dry-run validating a candidate GRAC v1 assertion proposal."""

    model_config = ConfigDict(extra="forbid")

    assertion_id: str = Field(min_length=1, max_length=128)
    predicate_id: str = Field(min_length=1, max_length=128)
    subject_id: str = Field(min_length=1, max_length=128)
    object_id: str = Field(min_length=1, max_length=128)
    method_id: str = Field(min_length=1, max_length=128)
    proposition: str = Field(min_length=1, max_length=2048)
    effective_from: datetime
    effective_to: datetime | None = None
    confidence_status: Literal["assessed", "not_assessed"] = "not_assessed"
    confidence_bp: int | None = None
    confidence_type: str | None = Field(default=None, max_length=128)
    confidence_method: str | None = Field(default=None, max_length=128)
    intended_acceptor_id: str | None = Field(default=None, max_length=128)


class OnboardingProposalPreflightResponse(BaseModel):
    """Structured result of a non-mutating GRAC v1 proposal preflight check."""

    model_config = ConfigDict(extra="forbid")

    valid: bool
    contract_version: str
    predicate_registered: bool
    method_allowed: bool
    separation_of_duties_ready: bool
    projection_edge_type: str | None = None
    projection_purpose: str | None = None
    errors: list[str]
    warnings: list[str]
