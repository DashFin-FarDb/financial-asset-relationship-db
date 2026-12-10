"""Typed persistence port and request DTOs for the FarDb GRAC v1 integration contract.

Exposes the minimal repository protocol and request DTOs needed by integration harnesses
without exposing SQLAlchemy ORM models, table metadata, or engine-bootstrapping internals.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from src.data.relationship_assertion_repository import (
    PersistedProjectionRevision,
    PersistProjectionRequest,
    ProjectionSourceSnapshot,
    RegisterEvidenceRequest,
    RelationshipAssertionRepository,
    RepositoryTransitionRequest,
)
from src.governance.relationship_assertion import (
    Assertion,
    AssertionAsOf,
    AssertionEvent,
    AssertionProposal,
    AuthorityContext,
    EvidenceLink,
    EvidenceRecord,
)


@runtime_checkable
class GracAssertionPort(Protocol):
    """Minimal governed assertion persistence port for cross-repo consumers."""

    def propose(
        self,
        proposal: AssertionProposal,
        ctx: AuthorityContext,
        *,
        rationale: str = "propose assertion",
    ) -> tuple[Assertion, AssertionEvent]:
        """Persist a new governed assertion in the ``Proposed`` state."""
        ...

    def register_evidence(self, req: RegisterEvidenceRequest) -> tuple[EvidenceRecord, EvidenceLink]:
        """Register immutable evidence metadata and link it to an assertion."""
        ...

    def transition(self, req: RepositoryTransitionRequest) -> AssertionEvent:
        """Append an authorized lifecycle transition event."""
        ...

    def get_as_of(
        self,
        assertion_id: str,
        *,
        known_at: datetime,
        effective_at: datetime | None = None,
    ) -> AssertionAsOf | None:
        """Reconstruct one assertion bitemporally."""
        ...

    def load_projection_source_snapshot(self, *, known_at: datetime) -> ProjectionSourceSnapshot:
        """Load the deterministic assertion/event/evidence snapshot as of ``known_at``."""
        ...

    def persist_projection_revision(self, req: PersistProjectionRequest) -> PersistedProjectionRevision:
        """Persist an immutable projection revision derived from governed assertions."""
        ...


__all__ = [
    "GracAssertionPort",
    "PersistProjectionRequest",
    "PersistedProjectionRevision",
    "ProjectionSourceSnapshot",
    "RegisterEvidenceRequest",
    "RelationshipAssertionRepository",
    "RepositoryTransitionRequest",
]
