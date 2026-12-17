"""Mandatory scope-bound FarDb repository facade for governed assertion commands (Stage C3).

Production command paths MUST use ``ScopedAssertionRepository`` with a verified
``ResourceAuthorityScope`` minted by a trusted server/adapter resolver. This
facade shares the single canonical GRAC lifecycle implementation in
``RelationshipAssertionRepository`` without exposing raw unscoped writes or an
incompletely authorized ``get_as_of()`` read view prior to Stage C4.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from sqlalchemy.orm import Session

from src.data.relationship_assertion_repository import (
    RegisterEvidenceRequest,
    RelationshipAssertionRepository,
    RepositoryTransitionRequest,
    SupersedeAtomicRequest,
)
from src.data.resource_authority import ResourceAuthorityScope
from src.governance.relationship_assertion import (
    Assertion,
    AssertionEvent,
    AssertionProposal,
    AuthorityContext,
    EvidenceLink,
    EvidenceRecord,
    LifecycleState,
)


class ScopedAssertionRepository:
    """Scope-enforced FarDb facade for governed assertion and evidence commands."""

    def __init__(
        self,
        session: Session,
        authority: ResourceAuthorityScope,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Bind a SQLAlchemy session and a mandatory verified ``ResourceAuthorityScope``."""
        if not isinstance(authority, ResourceAuthorityScope):
            raise TypeError("ScopedAssertionRepository requires a verified ResourceAuthorityScope")
        self._authority = authority
        self._raw = RelationshipAssertionRepository(session, clock=clock)

    @property
    def authority(self) -> ResourceAuthorityScope:
        """Return the immutable resource authority scope bound to this facade."""
        return self._authority

    def propose(
        self,
        proposal: AssertionProposal,
        ctx: AuthorityContext,
        *,
        event_id: str | None = None,
    ) -> tuple[Assertion, AssertionEvent]:
        """Atomically create an assertion + Proposed event + registry binding, or reuse same-scope proposal."""
        return self._raw._propose_with_authority(  # noqa: SLF001
            proposal,
            ctx,
            self._authority,
            event_id=event_id,
        )

    def transition(self, request: RepositoryTransitionRequest) -> AssertionEvent:
        """Authorize target resource under lock before lifecycle inspection and event append."""
        return self._raw._transition_with_authority(request, self._authority)  # noqa: SLF001

    def register_evidence(self, request: RegisterEvidenceRequest) -> tuple[EvidenceRecord, EvidenceLink]:
        """Atomically authorize assertion, persist/reuse evidence + registry binding, and link."""
        return self._raw._register_evidence_with_authority(request, self._authority)  # noqa: SLF001

    def supersede_atomic(
        self,
        request: SupersedeAtomicRequest,
        *,
        proposal_authority: ResourceAuthorityScope,
    ) -> tuple[Assertion, AssertionEvent, AssertionEvent, AssertionEvent]:
        """Authorize both principals independently, inherit predecessor ownership, and supersede atomically."""
        if not isinstance(proposal_authority, ResourceAuthorityScope):
            raise TypeError("supersede_atomic requires a verified proposal_authority ResourceAuthorityScope")
        return self._raw._supersede_atomic_with_authority(  # noqa: SLF001
            request,
            determination_authority=self._authority,
            proposal_authority=proposal_authority,
        )

    def current_state(self, assertion_id: str) -> LifecycleState:
        """Return latest lifecycle state for an assertion authorized under this scope."""
        return self._raw._current_state_with_authority(assertion_id, self._authority)  # noqa: SLF001

    def max_sequence(self, assertion_id: str) -> int:
        """Return highest event sequence for an assertion authorized under this scope."""
        return self._raw._max_sequence_with_authority(assertion_id, self._authority)  # noqa: SLF001


__all__ = ["ScopedAssertionRepository"]
