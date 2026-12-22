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
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

from src.data.relationship_assertion_repository import (
    AuthorizedAssertionRead,
    FinalizeProjectionPublicationRequest,
    PersistedProjectionRevision,
    ProjectionSourceSnapshot,
    PublishedProjectionRevision,
    QualifiedPublishedEdgeExplanation,
    QualifiedSharedPublication,
    RegisterEvidenceRequest,
    RelationshipAssertionRepository,
    RepositoryTransitionRequest,
    ScopedIngestProposalRequest,
    SupersedeAtomicRequest,
    UnprovableGovernedScopeContinuityError,
)
from src.data.resource_authority import (
    ResourceAccessDeniedError,
    ResourceAuthorityScope,
    admitted_operation_boundary,
    require_verified_authority_scope,
)
from src.data.resource_authority_db_models import RESOURCE_CLASS_SHARED
from src.governance.relationship_assertion import (
    Assertion,
    AssertionEvent,
    AssertionProposal,
    AuthorityContext,
    EvidenceLink,
    EvidenceRecord,
    LifecycleState,
)
from src.logic.relationship_projection import GovernedScope

if TYPE_CHECKING:
    from src.logic.asset_graph import AssetRelationshipGraph


class ScopedAssertionRepository:
    """Scope-enforced FarDb facade for governed assertion and evidence commands."""

    def __init__(
        self,
        session: Session,
        authority: ResourceAuthorityScope,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Bind a SQLAlchemy session and a mandatory T2-verified ``ResourceAuthorityScope``."""
        if not isinstance(authority, ResourceAuthorityScope):
            raise TypeError("ScopedAssertionRepository requires a verified ResourceAuthorityScope")
        require_verified_authority_scope(authority, reverify=False)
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
        with admitted_operation_boundary(self._authority, operation="propose"):
            return self._raw._propose_with_authority(  # noqa: SLF001
                proposal,
                ctx,
                self._authority,
                event_id=event_id,
            )

    def transition(self, request: RepositoryTransitionRequest) -> AssertionEvent:
        """Authorize target resource under lock before lifecycle inspection and event append."""
        with admitted_operation_boundary(self._authority, operation="transition"):
            return self._raw._transition_with_authority(request, self._authority)  # noqa: SLF001

    def register_evidence(self, request: RegisterEvidenceRequest) -> tuple[EvidenceRecord, EvidenceLink]:
        """Atomically authorize assertion, persist/reuse evidence + registry binding, and link."""
        with admitted_operation_boundary(self._authority, operation="register_evidence"):
            return self._raw._register_evidence_with_authority(request, self._authority)  # noqa: SLF001

    def propose_with_evidence(
        self,
        request: ScopedIngestProposalRequest,
    ) -> tuple[Assertion, AssertionEvent, EvidenceRecord | None, EvidenceLink | None]:
        """Atomically persist/reuse a tenant-private ingestion proposal and compatible evidence."""
        if not isinstance(request, ScopedIngestProposalRequest):
            raise TypeError("propose_with_evidence requires a ScopedIngestProposalRequest")
        with admitted_operation_boundary(self._authority, operation="propose_with_evidence"):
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
        require_verified_authority_scope(proposal_authority, reverify=True, expected_operation="supersede")
        with admitted_operation_boundary(self._authority, operation="supersede"):
            return self._raw._supersede_atomic_with_authority(  # noqa: SLF001
                request,
                determination_authority=self._authority,
                proposal_authority=proposal_authority,
            )

    def current_state(self, assertion_id: str) -> LifecycleState:
        """Return latest lifecycle state for an assertion authorized under this scope."""
        with admitted_operation_boundary(self._authority, operation="read"):
            return self._raw._current_state_with_authority(assertion_id, self._authority)  # noqa: SLF001

    def max_sequence(self, assertion_id: str) -> int:
        """Return highest event sequence for an assertion authorized under this scope."""
        with admitted_operation_boundary(self._authority, operation="read"):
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
        with admitted_operation_boundary(self._authority, operation="read"):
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
        for scope in authority_scopes:
            require_verified_authority_scope(scope, reverify=True)
        return RelationshipAssertionRepository(session, clock=clock)._get_as_of_with_authority(  # noqa: SLF001
            assertion_id,
            known_at=known_at,
            effective_at=effective_at,
            authority_scopes=authority_scopes,
            include_evidence_payloads=include_evidence_payloads,
        )


class ScopedSharedPublicationRepository:
    """Narrow read-source and publication-only facade for authorized shared GRAC projections (Stage C6).

    Unlike ``ScopedAssertionRepository``, this class exposes ZERO assertion or
    evidence creation/mutation methods so operational rebuild/publication paths
    cannot write or reclassify governed assertion/evidence records.
    """

    def __init__(
        self,
        session: Session,
        authority: ResourceAuthorityScope,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Bind a SQLAlchemy session and a mandatory platform-shared ``ResourceAuthorityScope``."""
        if not isinstance(authority, ResourceAuthorityScope):
            raise TypeError("ScopedSharedPublicationRepository requires a verified ResourceAuthorityScope")
        if authority.resource_class != RESOURCE_CLASS_SHARED or authority.tenant_id is not None:
            raise ResourceAccessDeniedError("Shared resource authority required")
        self._authority = authority
        self._raw = RelationshipAssertionRepository(session, clock=clock)

    @property
    def authority(self) -> ResourceAuthorityScope:
        """Return the immutable platform-shared scope bound to this publication facade."""
        return self._authority

    def load_shared_projection_source_snapshot(
        self,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> ProjectionSourceSnapshot:
        """Load all lifecycle states of authorized shared assertions and verified shared dependencies."""
        return self._raw._load_shared_projection_source_snapshot(  # noqa: SLF001
            self._authority,
            cancel_check=cancel_check,
        )

    def latest_qualified_shared_scopes(self, purpose: str) -> tuple[GovernedScope, ...]:
        """Return established prior governed scopes after proving unbroken shared lineage."""
        return self._raw._latest_qualified_shared_scopes(purpose, self._authority)  # noqa: SLF001

    def next_publication_time(self, purpose: str) -> datetime:
        """Return a monotonic database-derived timestamp ordered after prior successful publications."""
        return self._raw._next_shared_publication_time(purpose, self._authority)  # noqa: SLF001

    def finalize_projection_publication(
        self,
        request: FinalizeProjectionPublicationRequest,
        *,
        pre_success_check: Callable[[], None],
        pre_commit_check: Callable[[], None],
    ) -> PublishedProjectionRevision:
        """Atomically persist one shared candidate revision, succeed its job, and publish it."""
        if request.asset_ids is None:
            raise ValueError("shared publication requires the projection inventory")
        return self._raw._finalize_shared_projection_publication(  # noqa: SLF001
            request,
            self._authority,
            pre_success_check=pre_success_check,
            pre_commit_check=pre_commit_check,
        )

    @classmethod
    def qualify_shared_publication(
        cls,
        session: Session,
        publication_id: str,
        *,
        persisted_graph: AssetRelationshipGraph | None = None,
        fail_on_corrupt_metadata: bool = True,
        clock: Callable[[], datetime] | None = None,
    ) -> QualifiedSharedPublication | None:
        """Qualify one attested succeeded publication against shared lineage and canonical replay."""
        return RelationshipAssertionRepository(session, clock=clock)._qualify_shared_publication(  # noqa: SLF001
            publication_id,
            persisted_graph=persisted_graph,
            fail_on_corrupt_metadata=fail_on_corrupt_metadata,
        )

    @classmethod
    def get_qualified_shared_published_edge_explanation(
        cls,
        session: Session,
        publication_id: str,
        projection_edge_id: str,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> QualifiedPublishedEdgeExplanation | None:
        """Authorization-first lookup of one qualified shared published edge and bitemporal explanation."""
        return RelationshipAssertionRepository(  # noqa: SLF001
            session,
            clock=clock,
        )._get_qualified_shared_published_edge_explanation(
            publication_id,
            projection_edge_id,
        )

    @classmethod
    def latest_qualified_shared_publication_binding(
        cls,
        session: Session,
        purpose: str,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> tuple[str, str, str] | None:
        """Return ``(rebuild_job_id, revision_id, publication_id)`` only when latest publication qualifies."""
        return RelationshipAssertionRepository(  # noqa: SLF001
            session,
            clock=clock,
        )._latest_qualified_shared_publication_binding(purpose)

    @classmethod
    def qualified_shared_publication_binding_for_rebuild_job(
        cls,
        session: Session,
        rebuild_job_id: str,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> tuple[str, str] | None:
        """Return ``(revision_id, publication_id)`` for ``rebuild_job_id`` only when it qualifies."""
        return RelationshipAssertionRepository(  # noqa: SLF001
            session,
            clock=clock,
        )._qualified_shared_publication_binding_for_rebuild_job(rebuild_job_id)

    @classmethod
    def latest_qualified_shared_publication_record(
        cls,
        session: Session,
        purpose: str,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> QualifiedSharedPublication | None:
        """Load and qualify the latest succeeded publication record for ``purpose``."""
        return RelationshipAssertionRepository(  # noqa: SLF001
            session,
            clock=clock,
        )._latest_qualified_shared_publication_record(purpose)

    @classmethod
    def assertion_predicates_for_qualified_shared_edges(
        cls,
        session: Session,
        persisted: PersistedProjectionRevision,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> dict[str, str]:
        """Load verified shared ``assertion_id -> predicate_id`` owners for ``persisted`` edges."""
        return RelationshipAssertionRepository(  # noqa: SLF001
            session,
            clock=clock,
        )._assertion_predicates_for_qualified_shared_edges(persisted)


__all__ = [
    "AuthorizedAssertionRead",
    "QualifiedPublishedEdgeExplanation",
    "QualifiedSharedPublication",
    "ScopedAssertionRepository",
    "ScopedIngestProposalRequest",
    "ScopedSharedPublicationRepository",
    "UnprovableGovernedScopeContinuityError",
]
