"""Mandatory scope-bound FarDb repository facade for governed assertion commands and reads (Stages C3–C4).

Production command and direct read paths MUST use ``ScopedAssertionRepository``
with verified ``ResourceAuthorityScope`` instance(s) minted by a trusted
server/adapter resolver. This facade shares the single canonical GRAC lifecycle
and bitemporal reconstruction implementation in
``RelationshipAssertionRepository`` without exposing raw unscoped writes or
reads.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime

from sqlalchemy.orm import Session

from src.data.relationship_assertion_repository import (
    AuthorizedAssertionRead,
    RegisterEvidenceRequest,
    RelationshipAssertionRepository,
    RepositoryTransitionRequest,
    ScopedIngestProposalRequest,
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

    def propose_with_evidence(
        self,
        request: ScopedIngestProposalRequest,
    ) -> tuple[Assertion, AssertionEvent, EvidenceRecord | None, EvidenceLink | None]:
        """Atomically persist/reuse a tenant-private ingestion proposal and compatible evidence."""
        if not isinstance(request, ScopedIngestProposalRequest):
            raise TypeError("propose_with_evidence requires a ScopedIngestProposalRequest")
        return self._raw._propose_with_evidence_and_authority(request, self._authority)  # noqa: SLF001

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

    def get_as_of(
        self,
        assertion_id: str,
        *,
        known_at: datetime,
        effective_at: datetime | None = None,
        include_evidence_payloads: bool = True,
    ) -> AuthorizedAssertionRead | None:
        """Authorize assertion ownership before canonical bitemporal reconstruction and evidence verification."""
        return self._raw._get_as_of_with_authority(  # noqa: SLF001
            assertion_id,
            known_at=known_at,
            effective_at=effective_at,
            authority_scopes=(self._authority,),
            include_evidence_payloads=include_evidence_payloads,
        )

    @classmethod
    def get_as_of_for_scopes(
        cls,
        session: Session,
        authority_scopes: Sequence[ResourceAuthorityScope],
        assertion_id: str,
        *,
        known_at: datetime,
        effective_at: datetime | None = None,
        include_evidence_payloads: bool = True,
        clock: Callable[[], datetime] | None = None,
    ) -> AuthorizedAssertionRead | None:
        """Authorize against one or more verified read scopes before canonical bitemporal reconstruction."""
        return RelationshipAssertionRepository(session, clock=clock)._get_as_of_with_authority(  # noqa: SLF001
            assertion_id,
            known_at=known_at,
            effective_at=effective_at,
            authority_scopes=authority_scopes,
            include_evidence_payloads=include_evidence_payloads,
        )


__all__ = ["AuthorizedAssertionRead", "ScopedAssertionRepository", "ScopedIngestProposalRequest"]
