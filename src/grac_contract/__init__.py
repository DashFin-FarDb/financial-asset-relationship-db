"""Public, versioned FarDb GRAC v1 integration contract (pure domain & projection surface).

Importing ``src.grac_contract`` performs zero database connections, zero SQLAlchemy ORM
imports, and zero FastAPI application initialization. It exposes only the smallest
sufficient public types and pure projection functions required by downstream consumers
such as ``DashFin-FarDb/agc-grac`` (see ADR 0016).
"""

from __future__ import annotations

from src.governance.relationship_assertion import (
    Assertion,
    AssertionEvent,
    AssertionProposal,
    AuthorityContext,
    EvidenceLink,
    EvidenceRecord,
    LifecycleState,
)
from src.governance.relationship_assertion_contract import PredicateSpec, ProjectionSpec
from src.governance.relationship_assertion_lifecycle import resolve_state
from src.grac_contract.version import (
    ATTESTATION_VERSION,
    CONTRACT_API_VERSION,
    GRAC_SCHEMA_VERSION,
    SUPPORTED_IMPORT_PATHS,
)
from src.logic.relationship_projection import ProjectRequest, project

__all__ = [
    "ATTESTATION_VERSION",
    "Assertion",
    "AssertionEvent",
    "AssertionProposal",
    "AuthorityContext",
    "CONTRACT_API_VERSION",
    "EvidenceLink",
    "EvidenceRecord",
    "GRAC_SCHEMA_VERSION",
    "LifecycleState",
    "PredicateSpec",
    "ProjectRequest",
    "ProjectionSpec",
    "SUPPORTED_IMPORT_PATHS",
    "project",
    "resolve_state",
]
