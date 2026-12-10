"""Unified FarDb-GRAC-AGC onboarding core package.

Exposes four deterministic onboarding planes:
1. Operator & developer environment bootstrap and dual-principal seeding (``bootstrap``).
2. Domain adapter, GRAC predicate alignment, and proposal preflight (``domain_onboarding``).
3. Disclosure-safe Algebraic Graph Certification readiness boundary (``agc_boundary``).
4. Agent & contributor task-entry, branch, and GNC contract preflight (``agent_preflight``).
"""

from .agc_boundary import (
    DEFAULT_VERIFIER_ID,
    DISCLOSURE_POLICY_REF,
    AGCCertificationSummary,
    AlgebraicCertificateVerifier,
    JCSAttestationEnvelopeVerifier,
    get_active_agc_verifier,
    register_agc_verifier,
    reset_agc_verifier,
)
from .agent_preflight import (
    REQUIRED_PR_TRIAGE_FIELDS,
    REQUIRED_TASK_BRIEF_FIELDS,
    AgentPreflightReport,
    BriefValidationResult,
    GitWorkspaceStatus,
    evaluate_agent_onboarding,
    inspect_git_workspace,
    validate_task_brief_text,
    verify_gnc_contract_file,
)
from .bootstrap import (
    BootstrapInspectionReport,
    DualPrincipalSeedResult,
    EnvironmentCheckItem,
    inspect_runtime_environment,
    seed_separation_of_duties_principals,
)
from .domain_onboarding import (
    DomainOnboardingReceipt,
    PredicateOnboardingStatus,
    ProposalPreflightInput,
    ProposalPreflightResult,
    create_full_onboarding_registry,
    preflight_assertion_proposal,
    verify_domain_onboarding,
)

__all__ = [
    "AGCCertificationSummary",
    "AgentPreflightReport",
    "AlgebraicCertificateVerifier",
    "BootstrapInspectionReport",
    "BriefValidationResult",
    "DEFAULT_VERIFIER_ID",
    "DISCLOSURE_POLICY_REF",
    "DomainOnboardingReceipt",
    "DualPrincipalSeedResult",
    "EnvironmentCheckItem",
    "GitWorkspaceStatus",
    "JCSAttestationEnvelopeVerifier",
    "PredicateOnboardingStatus",
    "ProposalPreflightInput",
    "ProposalPreflightResult",
    "REQUIRED_PR_TRIAGE_FIELDS",
    "REQUIRED_TASK_BRIEF_FIELDS",
    "create_full_onboarding_registry",
    "evaluate_agent_onboarding",
    "get_active_agc_verifier",
    "inspect_git_workspace",
    "inspect_runtime_environment",
    "preflight_assertion_proposal",
    "register_agc_verifier",
    "reset_agc_verifier",
    "seed_separation_of_duties_principals",
    "validate_task_brief_text",
    "verify_domain_onboarding",
    "verify_gnc_contract_file",
]
