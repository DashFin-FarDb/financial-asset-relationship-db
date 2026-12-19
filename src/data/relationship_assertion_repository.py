"""Append-only GRAC v1 assertion lifecycle repository (INSERT-only ORM persistence)."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, NoReturn, cast
from uuid import uuid4

from sqlalchemy import func, select, text, tuple_, union_all
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.data.db_models import AssetORM, RebuildJobORM
from src.data.relationship_assertion_db_models import (
    RelationshipAssertionEventORM,
    RelationshipAssertionEvidenceORM,
    RelationshipAssertionORM,
    RelationshipEvidenceORM,
    RelationshipProjectionEdgeORM,
    RelationshipProjectionPublicationORM,
    RelationshipProjectionRevisionORM,
)
from src.data.relationship_projection_persistence import (
    PersistedProjectionRevision,
    PersistProjectionRequest,
    ProjectionRevisionStore,
    _deserialize_governed_scopes,
)
from src.data.resource_authority import (
    ResourceAccessDeniedError,
    ResourceAuthorityConflictError,
    ResourceAuthorityIntegrityError,
    ResourceAuthorityScope,
    ResourceClass,
)
from src.data.resource_authority_db_models import (
    RESOURCE_CLASS_SHARED,
    RESOURCE_CLASS_TENANT_PRIVATE,
    AssertionResourceAuthorityORM,
    EvidenceResourceAuthorityORM,
)
from src.governance.relationship_assertion import (
    EVIDENCE_LINK_STATES,
    Assertion,
    AssertionAsOf,
    AssertionEvent,
    AssertionProposal,
    AuthorityContext,
    AuthorityRole,
    ConcurrencyConflict,
    EvidenceLink,
    EvidencePolarity,
    EvidenceRecord,
    IllegalTransition,
    LifecycleState,
    SupersessionCycle,
    UnauthorizedTransition,
    ValidationError,
    Visibility,
)
from src.governance.relationship_assertion_contract import (
    CONTRACT_VERSION,
    PredicatesDocument,
    PredicateSpec,
    load_contract_bundle,
)
from src.governance.relationship_assertion_lifecycle import (
    EvidenceRegistrationPlan,
    SupersedePlan,
    TransitionPlan,
    TransitionTiming,
    assert_no_cycle,
    cast_polarity,
    plan_accept,
    plan_propose,
    plan_register_evidence,
    plan_supersede,
    plan_transition,
    proposals_equivalent,
    resolve_state,
    validate_authority,
    validate_evidence_record,
    validate_proposal,
)
from src.logic.reconciliation_engine import RebuildCancelledError
from src.logic.relationship_projection import (
    PROJECTOR_VERSION,
    GovernedScope,
    ProjectionEdge,
    ProjectionError,
    ProjectionRevision,
    ProjectRequest,
    canonicalize_governed_scopes,
    project,
)
from src.logic.snapshot_attestation import ATTESTATION_VERSION_V1, ATTESTATION_VERSION_V2

if TYPE_CHECKING:
    from src.logic.asset_graph import AssetRelationshipGraph

UTC = timezone.utc
_SUPERSESSION_LOCK_NAMESPACE = 0x46415244
_SUPERSESSION_LOCK_RESOURCE = 0x47524143
_IN_CLAUSE_CHUNK_SIZE = 400
_AUTHORITY_INTEGRITY_ERROR_DETAIL = "Resource authority verification failed"
_SHA256_HEX_PATTERN = re.compile(r"^[0-9a-f]{64}$", flags=re.ASCII)
_SUPPORTED_ATTESTATION_VERSIONS = frozenset({ATTESTATION_VERSION_V1, ATTESTATION_VERSION_V2})

__all__ = [
    "AuthorizedAssertionRead",
    "FinalizeProjectionPublicationRequest",
    "PersistProjectionRequest",
    "PersistedProjectionRevision",
    "ProjectionSourceSnapshot",
    "PublishedProjectionRevision",
    "QualifiedPublishedEdgeExplanation",
    "QualifiedSharedPublication",
    "RegisterEvidenceRequest",
    "RelationshipAssertionRepository",
    "RepositoryTransitionRequest",
    "ScopedIngestProposalRequest",
    "SupersedeAtomicRequest",
    "UnprovableGovernedScopeContinuityError",
]


_SUPPORTED_PG_READ_ISOLATIONS = frozenset({"repeatable read", "serializable"})


class UnprovableGovernedScopeContinuityError(ResourceAuthorityIntegrityError):
    """Raised when prior governed scopes lack provable authorized shared lineage."""


@dataclass(frozen=True, slots=True)
class QualifiedSharedPublication:
    """Authority- and lineage-verified shared projection publication with edge predicate owners."""

    published: PublishedProjectionRevision
    assertion_predicates: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class QualifiedPublishedEdgeExplanation:
    """Authority-verified published shared edge paired with its bitemporal assertion view."""

    published: PublishedProjectionRevision
    edge: ProjectionEdge
    projection_edge_id: str
    authorized_assertion: AuthorizedAssertionRead


@dataclass(frozen=True, slots=True)
class _LineagePublicationEntry:
    """One chronological succeeded publication record inspected during lineage qualification."""

    publication: RelationshipProjectionPublicationORM
    revision_row: RelationshipProjectionRevisionORM
    job: RebuildJobORM
    edge_rows: tuple[RelationshipProjectionEdgeORM, ...]
    edges: tuple[ProjectionEdge, ...]
    governed_scopes: tuple[GovernedScope, ...]
    effective_at: datetime
    known_at: datetime
    created_at: datetime


@dataclass(frozen=True, slots=True)
class _SharedSnapshotIndex:
    """Indexed coherent snapshot of authorized shared assertions, events, links, and evidence."""

    assertions_by_id: Mapping[str, Assertion]
    events_by_assertion: Mapping[str, tuple[AssertionEvent, ...]]
    links_by_assertion: Mapping[str, tuple[EvidenceLink, ...]]
    evidence_by_id: Mapping[str, EvidenceRecord]
    invalid_dependency_assertions: frozenset[str]


def _chunked_ids(values: Sequence[str]) -> Iterator[Sequence[str]]:
    """Yield bounded chunks for SQL ``IN`` clauses."""
    for start in range(0, len(values), _IN_CLAUSE_CHUNK_SIZE):
        yield values[start : start + _IN_CLAUSE_CHUNK_SIZE]


@dataclass(frozen=True, slots=True)
class AuthorizedAssertionRead:
    """Authority-verified bitemporal assertion view paired with verified linked evidence."""

    as_of: AssertionAsOf
    evidence_by_id: Mapping[str, EvidenceRecord]
    resource_class: ResourceClass
    owner_tenant_id: str | None


@dataclass(frozen=True)
class RepositoryTransitionRequest:
    """Inputs for planning and appending a repository lifecycle transition."""

    assertion_id: str
    to_state: LifecycleState
    ctx: AuthorityContext
    expected_sequence: int
    rationale: str
    successor_assertion_id: str | None = None
    event_id: str | None = None


@dataclass(frozen=True)
class RegisterEvidenceRequest:
    """Inputs for immutable evidence registration and linking."""

    assertion_id: str
    evidence: EvidenceRecord
    polarity: EvidencePolarity
    ctx: AuthorityContext
    link_id: str | None = None


@dataclass(frozen=True, slots=True)
class ScopedIngestProposalRequest:
    """Inputs for atomic tenant-private ingestion proposal and evidence registration."""

    proposal: AssertionProposal
    ctx: AuthorityContext
    evidence: EvidenceRecord
    polarity: EvidencePolarity
    legacy_assertion_id: str | None = None
    legacy_evidence_id: str | None = None
    event_id: str | None = None
    link_id: str | None = None


@dataclass(frozen=True)
class SupersedeAtomicRequest:
    """Inputs for atomic successor acceptance and predecessor supersession."""

    predecessor_id: str
    successor_proposal: AssertionProposal
    proposal_ctx: AuthorityContext
    determination_ctx: AuthorityContext
    expected_sequence: int
    rationale: str
    accept_rationale: str = "accept successor"


@dataclass(frozen=True)
class ProjectionSourceSnapshot:
    """Deterministically ordered assertion data consumed by the projector."""

    assertions: tuple[Assertion, ...]
    events: tuple[AssertionEvent, ...]
    evidence: tuple[EvidenceRecord, ...]
    evidence_links: tuple[EvidenceLink, ...]


@dataclass(frozen=True)
class FinalizeProjectionPublicationRequest:
    """Inputs for the sole atomic rebuild-success publication path."""

    projection: PersistProjectionRequest
    rebuild_job_id: str
    execution_id: str
    node_count: int
    edge_count: int
    duration_ms: int
    snapshot_sha256: str
    publication_id: str | None = None
    published_at: datetime | None = None
    snapshot_attestation_version: str = "v1"


@dataclass(frozen=True)
class PublishedProjectionRevision:
    """Projection revision and publication committed by one rebuild."""

    persisted: PersistedProjectionRevision
    publication_id: str
    rebuild_job_id: str
    execution_id: str
    published_at: datetime
    snapshot_sha256: str | None = None
    snapshot_attestation_version: str = "v1"


def _utcnow() -> datetime:
    return datetime.now(tz=UTC)


def _raise_validation(message: str, exc: IntegrityError | None) -> NoReturn:
    """Raise ValidationError, optionally chaining a prior IntegrityError."""
    if exc is None:
        raise ValidationError(message)
    raise ValidationError(message) from exc


def _new_id() -> str:
    return str(uuid4())


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _server_utc(value: object) -> datetime:
    """Normalize a trusted repository clock value to timezone-aware UTC."""
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError("repository clock must return a timezone-aware datetime")
    return value.astimezone(UTC)


def _check_rebuild_cancelled(cancel_check: Callable[[], bool] | None) -> None:
    """Raise the rebuild cancellation signal when requested."""
    if cancel_check is not None and cancel_check():
        raise RebuildCancelledError("Rebuild cancelled while loading projection source snapshot")


def _event_from_orm(row: RelationshipAssertionEventORM) -> AssertionEvent:
    recorded_at = _as_utc(row.recorded_at)
    if recorded_at is None:
        raise ValidationError("event recorded_at missing")
    return AssertionEvent(
        event_id=row.id,
        assertion_id=row.assertion_id,
        sequence=row.sequence,
        from_state=cast(LifecycleState | None, row.from_state),
        to_state=cast(LifecycleState, row.to_state),
        authority=cast(AuthorityRole, row.authority),
        actor_id=row.actor_id,
        rationale=row.rationale,
        policy_version=row.policy_version,
        recorded_at=recorded_at,
        successor_assertion_id=row.successor_assertion_id,
        correlation_id=row.correlation_id,
    )


def _evidence_from_orm(row: RelationshipEvidenceORM) -> EvidenceRecord:
    recorded_at = _as_utc(row.recorded_at)
    if recorded_at is None:
        raise ValidationError("evidence recorded_at missing")
    return EvidenceRecord(
        evidence_id=row.id,
        source_ref=row.source_ref,
        content_sha256=row.content_sha256,
        media_type=row.media_type,
        visibility=cast(Visibility, row.visibility),
        custody_id=row.custody_id,
        recorded_at=recorded_at,
        observed_at=_as_utc(row.observed_at),
        issued_at=_as_utc(row.issued_at),
        licensing=row.licensing,
        reuse_policy=row.reuse_policy,
    )


def _link_from_orm(row: RelationshipAssertionEvidenceORM) -> EvidenceLink:
    recorded_at = _as_utc(row.recorded_at)
    if recorded_at is None:
        raise ValidationError("evidence link recorded_at missing")
    return EvidenceLink(
        link_id=row.id,
        assertion_id=row.assertion_id,
        evidence_id=row.evidence_id,
        polarity=cast_polarity(row.polarity),
        recorded_at=recorded_at,
    )


def _fix_assertion_mapping(row: RelationshipAssertionORM) -> Assertion:
    status = row.confidence_status
    if status not in ("assessed", "not_assessed"):
        raise ValidationError(f"invalid confidence_status in store: {status!r}")
    effective_from = _as_utc(row.effective_from)
    recorded_at = _as_utc(row.recorded_at)
    if effective_from is None or recorded_at is None:
        raise ValidationError("assertion timestamps missing")
    return Assertion(
        assertion_id=row.id,
        predicate_id=row.predicate_id,
        subject_id=row.subject_id,
        object_id=row.object_id,
        method_id=row.method_id,
        proposition=row.proposition,
        confidence_status=status,  # type: ignore[arg-type]
        confidence_bp=row.confidence_bp,
        confidence_type=row.confidence_type,
        confidence_method=row.confidence_method,
        effective_from=effective_from,
        effective_to=_as_utc(row.effective_to),
        recorded_at=recorded_at,
    )


def _evidence_identity_tuple(evidence: EvidenceRecord) -> tuple[object, ...]:
    """Return comparable immutable evidence metadata for all persisted fields."""
    return (
        evidence.source_ref,
        evidence.content_sha256,
        evidence.media_type,
        evidence.visibility,
        evidence.custody_id,
        evidence.observed_at,
        evidence.issued_at,
        evidence.licensing,
        evidence.reuse_policy,
    )


def _with_recorded_at(evidence: EvidenceRecord, recorded_at: datetime) -> EvidenceRecord:
    """Return typed evidence with its repository-assigned recording timestamp."""
    return cast(EvidenceRecord, replace(evidence, recorded_at=recorded_at))


def _is_foreign_key_integrity_error(exc: IntegrityError) -> bool:
    """Return True when ``exc`` looks like a foreign-key violation."""
    detail = str(getattr(exc, "orig", None) or exc).lower()
    return "foreign key" in detail or "foreignkeyviolation" in detail


def _parse_known_at(known_at: datetime, assertion: Assertion) -> datetime | None:
    known = _as_utc(known_at)
    if known is None:
        raise ValidationError("known_at is required")
    if assertion.recorded_at > known:
        return None
    return known


def _effective_at_visible(assertion: Assertion, effective: datetime) -> bool:
    if assertion.effective_from > effective:
        return False
    return not (assertion.effective_to is not None and assertion.effective_to < effective)


def _resolve_as_of_bounds(
    assertion: Assertion,
    known_at: datetime,
    effective_at: datetime | None,
) -> tuple[datetime | None, datetime | None]:
    known = _parse_known_at(known_at, assertion)
    if known is None:
        return None, None
    if effective_at is None:
        return known, None
    effective = _as_utc(effective_at)
    if effective is None:
        raise ValidationError("effective_at is required when provided")
    if not _effective_at_visible(assertion, effective):
        return None, None
    return known, effective


def _validate_event_identity(assertion_id: str, event: AssertionEvent) -> None:
    if event.assertion_id != assertion_id:
        raise ValidationError("event assertion_id mismatch")


def _validate_event_sequence(
    event: AssertionEvent,
    expected_sequence: int,
    current_max: int,
) -> None:
    if event.sequence != expected_sequence + 1:
        raise ConcurrencyConflict(f"event.sequence {event.sequence} != expected_sequence+1 ({expected_sequence + 1})")
    if current_max != expected_sequence:
        raise ConcurrencyConflict(f"expected_sequence {expected_sequence} but current max is {current_max}")


def _validate_event_recorded_at(event: AssertionEvent, previous_recorded_at: datetime | None) -> None:
    """Reject an event that does not advance its assertion stream clock."""
    if previous_recorded_at is not None and event.recorded_at <= previous_recorded_at:
        raise ValidationError("event recorded_at must be strictly increasing within an assertion stream")


def _validate_supersede_state(predecessor_id: str, pred_state: LifecycleState) -> None:
    if pred_state not in ("Accepted", "Disputed"):
        raise ValidationError(
            f"predecessor {predecessor_id} must be Accepted or Disputed to supersede (current={pred_state})"
        )


def _validate_supersede_ids(request: SupersedeAtomicRequest) -> None:
    if request.predecessor_id == request.successor_proposal.assertion_id:
        raise SupersessionCycle("self-supersession is forbidden")


def _validate_supersede_sequence(request: SupersedeAtomicRequest, current_max: int) -> None:
    if current_max != request.expected_sequence:
        raise ConcurrencyConflict(f"expected_sequence {request.expected_sequence} but current max is {current_max}")


def _assertion_orm(assertion: Assertion) -> RelationshipAssertionORM:
    return RelationshipAssertionORM(
        id=assertion.assertion_id,
        predicate_id=assertion.predicate_id,
        subject_id=assertion.subject_id,
        object_id=assertion.object_id,
        method_id=assertion.method_id,
        proposition=assertion.proposition,
        confidence_bp=assertion.confidence_bp,
        confidence_type=assertion.confidence_type,
        confidence_method=assertion.confidence_method,
        confidence_status=assertion.confidence_status,
        effective_from=assertion.effective_from,
        effective_to=assertion.effective_to,
        recorded_at=assertion.recorded_at,
    )


def _event_orm(event: AssertionEvent) -> RelationshipAssertionEventORM:
    return RelationshipAssertionEventORM(
        id=event.event_id,
        assertion_id=event.assertion_id,
        sequence=event.sequence,
        from_state=event.from_state,
        to_state=event.to_state,
        authority=event.authority,
        actor_id=event.actor_id,
        rationale=event.rationale,
        policy_version=event.policy_version,
        recorded_at=event.recorded_at,
        successor_assertion_id=event.successor_assertion_id,
        correlation_id=event.correlation_id,
    )


def _evidence_orm(evidence: EvidenceRecord) -> RelationshipEvidenceORM:
    return RelationshipEvidenceORM(
        id=evidence.evidence_id,
        source_ref=evidence.source_ref,
        content_sha256=evidence.content_sha256,
        media_type=evidence.media_type,
        observed_at=evidence.observed_at,
        issued_at=evidence.issued_at,
        visibility=evidence.visibility,
        licensing=evidence.licensing,
        reuse_policy=evidence.reuse_policy,
        custody_id=evidence.custody_id,
        recorded_at=evidence.recorded_at,
    )


def _plan_repository_transition(
    request: RepositoryTransitionRequest,
    current: LifecycleState,
    stamp: datetime,
    proposer_actor_id: str,
    successor_chain_lookup: Callable[[str], Sequence[str]],
) -> AssertionEvent:
    timing = TransitionTiming(
        expected_sequence=request.expected_sequence,
        rationale=request.rationale,
        recorded_at=stamp,
        event_id=request.event_id,
    )
    plan = TransitionPlan(
        assertion_id=request.assertion_id,
        current=current,
        to_state=request.to_state,
        ctx=request.ctx,
        timing=timing,
        successor_assertion_id=request.successor_assertion_id,
        proposer_actor_id=proposer_actor_id,
    )
    if request.to_state == "Superseded":
        if request.successor_assertion_id is None:
            raise ValidationError("supersession requires successor_assertion_id")
        return plan_supersede(SupersedePlan(transition=plan, successor_chain_lookup=successor_chain_lookup))
    return plan_transition(plan)


class RelationshipAssertionRepository:
    """INSERT-only persistence for governed assertions, events, and evidence."""

    def __init__(
        self,
        session: Session,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Bind a SQLAlchemy session and optional injectable clock."""
        self._session = session
        self._clock = clock or _utcnow

    def _server_time(self) -> datetime:
        """Read and normalize the trusted repository clock."""
        return _server_utc(self._clock())

    def _ensure_sqlite_enclosing_transaction(self) -> None:
        """Start an explicit outer SQLite transaction before the first savepoint.

        Python's ``sqlite3`` module with legacy transaction control does not emit
        an enclosing ``BEGIN`` prior to ``SAVEPOINT`` on a fresh session that has
        only executed ``SELECT`` statements. Without an enclosing ``BEGIN``,
        releasing the savepoint commits immediately and defeats an outer
        ``session.rollback()``.
        """
        connection = self._session.connection()
        if connection.dialect.name != "sqlite":
            return
        raw_conn = getattr(connection.connection, "dbapi_connection", None)
        if raw_conn is not None and not getattr(raw_conn, "in_transaction", True):
            connection.exec_driver_sql("BEGIN IMMEDIATE")

    def _ensure_coherent_read_snapshot(self) -> None:
        """Enforce a coherent read snapshot before the first scoped authority or graph query.

        - PostgreSQL: binds a fresh session to ``REPEATABLE READ``; for an existing
          caller-owned transaction (including autobegin after a prior ``SELECT``),
          requires active ``REPEATABLE READ`` or ``SERIALIZABLE`` isolation and
          fails closed rather than silently accepting ``READ COMMITTED``.
        - SQLite: verifies an actual enclosing DBAPI transaction (``in_transaction``)
          or establishes a safe deferred read transaction (``BEGIN``, never
          writer-reserving ``BEGIN IMMEDIATE``), failing closed if the DBAPI
          connection cannot hold a coherent read snapshot.
        """
        bind = self._session.get_bind()
        if bind.dialect.name == "postgresql":
            if not self._session.in_transaction():
                self._session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                return
            isolation = str(self._session.execute(text("SHOW transaction_isolation")).scalar_one()).strip().lower()
            if isolation not in _SUPPORTED_PG_READ_ISOLATIONS:
                raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)
            return
        if bind.dialect.name == "sqlite":
            connection = self._session.connection()
            raw_conn = getattr(connection.connection, "dbapi_connection", None)
            if raw_conn is None:
                raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)
            if not getattr(raw_conn, "in_transaction", False):
                connection.exec_driver_sql("BEGIN")
            if not getattr(raw_conn, "in_transaction", False):
                raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)

    def _assertion_exists_id_only(self, assertion_id: str) -> bool:
        """Check assertion presence by primary key only without loading parent payload columns."""
        return (
            self._session.execute(
                select(RelationshipAssertionORM.id).where(RelationshipAssertionORM.id == assertion_id)
            ).scalar_one_or_none()
            is not None
        )

    def _evidence_exists_id_only(self, evidence_id: str) -> bool:
        """Check evidence presence by primary key only without loading evidence metadata columns."""
        return (
            self._session.execute(
                select(RelationshipEvidenceORM.id).where(RelationshipEvidenceORM.id == evidence_id)
            ).scalar_one_or_none()
            is not None
        )

    def _require_assertion_authority(
        self,
        assertion_id: str,
        authority: ResourceAuthorityScope,
        *,
        conflict: bool = False,
    ) -> AssertionResourceAuthorityORM:
        """Load and verify one assertion's immutable authority binding before state inspection."""
        binding = self._session.get(AssertionResourceAuthorityORM, assertion_id)
        if binding is None or not authority.matches_binding(binding):
            if conflict:
                raise ResourceAuthorityConflictError("Resource access denied")
            raise ResourceAccessDeniedError("Resource access denied")
        return binding

    def _require_evidence_authority(
        self,
        evidence_id: str,
        authority: ResourceAuthorityScope,
        assertion_binding: AssertionResourceAuthorityORM,
    ) -> EvidenceResourceAuthorityORM:
        """Load and verify evidence binding matches both caller scope and target assertion scope."""
        binding = self._session.get(EvidenceResourceAuthorityORM, evidence_id)
        if binding is None or not authority.matches_binding(binding):
            raise ResourceAuthorityConflictError("Resource access denied")
        if (binding.resource_class, binding.owner_tenant_id) != (
            assertion_binding.resource_class,
            assertion_binding.owner_tenant_id,
        ):
            raise ResourceAuthorityConflictError("Resource access denied")
        return binding

    def _add_assertion_binding(
        self,
        assertion_id: str,
        authority: ResourceAuthorityScope,
        *,
        inherited_binding: AssertionResourceAuthorityORM | None = None,
    ) -> None:
        """Stage an immutable assertion resource authority row in the active transaction."""
        resource_class = inherited_binding.resource_class if inherited_binding is not None else authority.resource_class
        owner_tenant_id = inherited_binding.owner_tenant_id if inherited_binding is not None else authority.tenant_id
        self._session.add(
            AssertionResourceAuthorityORM(
                assertion_id=assertion_id,
                resource_class=resource_class,
                owner_tenant_id=owner_tenant_id,
                classified_by=authority.principal_id,
                classification_source=authority.classification_source,
            )
        )

    def _add_evidence_binding(self, evidence_id: str, authority: ResourceAuthorityScope) -> None:
        """Stage an immutable evidence resource authority row in the active transaction."""
        self._session.add(
            EvidenceResourceAuthorityORM(
                evidence_id=evidence_id,
                resource_class=authority.resource_class,
                owner_tenant_id=authority.tenant_id,
                classified_by=authority.principal_id,
                classification_source=authority.classification_source,
            )
        )

    def _latest_assertion_recorded_at(self, assertion_id: str) -> datetime | None:
        """Return the latest event or evidence-link time for one assertion."""
        timeline = union_all(
            select(RelationshipAssertionEventORM.recorded_at.label("recorded_at")).where(
                RelationshipAssertionEventORM.assertion_id == assertion_id
            ),
            select(RelationshipAssertionEvidenceORM.recorded_at.label("recorded_at")).where(
                RelationshipAssertionEvidenceORM.assertion_id == assertion_id
            ),
        ).subquery()
        value = self._session.execute(
            select(timeline.c.recorded_at).order_by(timeline.c.recorded_at.desc()).limit(1)
        ).scalar_one_or_none()
        return _as_utc(value)

    def _latest_successful_publication_time(self) -> datetime | None:
        """Return the UTC timestamp of the most recent successful projection publication."""
        value = self._session.execute(
            select(func.max(RelationshipProjectionPublicationORM.published_at))
            .join(
                RebuildJobORM,
                RebuildJobORM.job_id == RelationshipProjectionPublicationORM.rebuild_job_id,
            )
            .where(RebuildJobORM.status == "succeeded")
        ).scalar_one()
        return _as_utc(value)

    def _next_assertion_time(
        self,
        assertion_id: str,
        *,
        after: datetime | None = None,
    ) -> datetime:
        """Allocate a timestamp after the assertion's timeline and latest publication."""
        candidate = self._server_time()
        floor = self._latest_assertion_recorded_at(assertion_id)

        publication_floor = self._latest_successful_publication_time()
        if publication_floor is not None and (floor is None or publication_floor > floor):
            floor = publication_floor

        if after is not None:
            normalized_after = _server_utc(after)
            if floor is None or normalized_after > floor:
                floor = normalized_after

        if floor is None or candidate > floor:
            return candidate

        try:
            return floor + timedelta(microseconds=1)
        except OverflowError as exc:
            raise ValidationError("assertion event time cannot advance beyond datetime.max") from exc

    def propose(
        self,
        proposal: AssertionProposal,
        ctx: AuthorityContext,
        *,
        event_id: str | None = None,
    ) -> tuple[Assertion, AssertionEvent]:
        """Create an assertion + Proposed event, or return the existing identical proposal."""
        return self._execute_propose(proposal, ctx, event_id=event_id, authority=None)

    def _execute_propose(
        self,
        proposal: AssertionProposal,
        ctx: AuthorityContext,
        *,
        event_id: str | None = None,
        authority: ResourceAuthorityScope | None = None,
    ) -> tuple[Assertion, AssertionEvent]:
        """Canonical proposal lifecycle primitive shared by trusted raw and scoped entrypoints."""
        if authority is not None:
            authority.require_principal(ctx.actor_id)
        validate_authority(ctx, "proposer")

        if authority is not None:
            if self._assertion_exists_id_only(proposal.assertion_id):
                self._require_assertion_authority(proposal.assertion_id, authority, conflict=True)
                existing = self._session.get(RelationshipAssertionORM, proposal.assertion_id)
                if existing is None:  # pragma: no cover - defensive guard
                    raise ResourceAccessDeniedError("Resource access denied")
                return self._existing_proposal(existing, proposal, ctx)
            # Validate pure proposal input before reserving a SQLite write lock; authoritative
            # timing floors remain strictly inside the enclosing transaction.
            validate_proposal(proposal)
            self._ensure_sqlite_enclosing_transaction()
        else:
            existing = self._session.get(RelationshipAssertionORM, proposal.assertion_id)
            if existing is not None:
                return self._existing_proposal(existing, proposal, ctx)

        stamp = self._next_assertion_time(proposal.assertion_id)
        assertion, event = plan_propose(proposal, ctx, recorded_at=stamp, event_id=event_id)
        return self._insert_new_proposal(
            assertion,
            event,
            proposal,
            ctx,
            reuse_existing=True,
            authority=authority,
        )

    def _propose_new(
        self,
        proposal: AssertionProposal,
        ctx: AuthorityContext,
        *,
        after: datetime,
    ) -> tuple[Assertion, AssertionEvent]:
        """Insert a new proposal without adopting an idempotent race winner."""
        return self._execute_propose_new(proposal, ctx, after=after, authority=None, inherited_binding=None)

    def _execute_propose_new(
        self,
        proposal: AssertionProposal,
        ctx: AuthorityContext,
        *,
        after: datetime,
        authority: ResourceAuthorityScope | None = None,
        inherited_binding: AssertionResourceAuthorityORM | None = None,
    ) -> tuple[Assertion, AssertionEvent]:
        """Canonical strict new-proposal insert shared by raw and scoped supersession."""
        if authority is not None:
            authority.require_principal(ctx.actor_id)
        validate_authority(ctx, "proposer")
        stamp = self._next_assertion_time(proposal.assertion_id, after=after)
        assertion, event = plan_propose(proposal, ctx, recorded_at=stamp)
        return self._insert_new_proposal(
            assertion,
            event,
            proposal,
            ctx,
            reuse_existing=False,
            authority=authority,
            inherited_binding=inherited_binding,
        )

    def _append_event(
        self,
        assertion_id: str,
        event: AssertionEvent,
        *,
        expected_sequence: int,
    ) -> AssertionEvent:
        """INSERT a planner-produced event when ``expected_sequence`` matches current max.

        Private on purpose: callers must go through ``transition`` / ``supersede_atomic``
        so matrix authority and successor checks cannot be bypassed with a fabricated event.
        """
        _validate_event_identity(assertion_id, event)
        _validate_event_sequence(event, expected_sequence, self._max_sequence(assertion_id))
        _validate_event_recorded_at(event, self._latest_assertion_recorded_at(assertion_id))
        if self._session.get(RelationshipAssertionORM, assertion_id) is None:
            raise ValidationError(f"unknown assertion_id: {assertion_id}")
        try:
            with self._session.begin_nested():
                self._insert_event_orm(event)
                self._session.flush()
        except IntegrityError as exc:
            error: Exception
            if _is_foreign_key_integrity_error(exc):
                error = ValidationError(
                    f"event foreign-key violation for assertion {assertion_id} "
                    f"(check successor_assertion_id and related rows)"
                )
            else:
                error = ConcurrencyConflict(f"sequence conflict for assertion {assertion_id} at {event.sequence}")
            raise error from exc
        return event

    def transition(self, request: RepositoryTransitionRequest) -> AssertionEvent:
        """Plan and append a matrix transition under the concurrency guard."""
        return self._execute_transition(request, authority=None)

    def _execute_transition(
        self,
        request: RepositoryTransitionRequest,
        *,
        authority: ResourceAuthorityScope | None = None,
    ) -> AssertionEvent:
        """Canonical transition primitive with registry-only preflight before parent row locking."""
        if authority is not None:
            authority.require_principal(request.ctx.actor_id)
        if request.to_state == "Superseded":
            raise IllegalTransition("Superseded is available only through supersede_atomic")
        if authority is not None:
            # Cheap immutable-registry preflight prevents absent/unresolved/foreign targets from locking rows.
            self._require_assertion_authority(request.assertion_id, authority)
            self._ensure_sqlite_enclosing_transaction()
        self._lock_assertions(request.assertion_id)
        if authority is not None:
            self._require_assertion_authority(request.assertion_id, authority)
        current, proposer_actor_id, _tail = self._stream_summary(request.assertion_id)
        stamp = self._next_assertion_time(request.assertion_id)
        event = _plan_repository_transition(
            request,
            current,
            stamp,
            proposer_actor_id,
            self._successor_chain_lookup,
        )
        return self._append_event(request.assertion_id, event, expected_sequence=request.expected_sequence)

    def register_evidence(self, request: RegisterEvidenceRequest) -> tuple[EvidenceRecord, EvidenceLink]:
        """Register immutable evidence (digest-validated) and an append-only polarity link."""
        return self._execute_register_evidence(request, authority=None)

    def _execute_register_evidence(
        self,
        request: RegisterEvidenceRequest,
        *,
        authority: ResourceAuthorityScope | None = None,
    ) -> tuple[EvidenceRecord, EvidenceLink]:
        """Canonical evidence registration primitive with pre-lock authority preflight."""
        if authority is not None:
            authority.require_principal(request.ctx.actor_id)
            preflight_assertion = self._require_assertion_authority(request.assertion_id, authority)
            if self._evidence_exists_id_only(request.evidence.evidence_id):
                self._require_evidence_authority(request.evidence.evidence_id, authority, preflight_assertion)
            self._ensure_sqlite_enclosing_transaction()

        command_ctx = self._session.begin_nested() if authority is not None else nullcontext()
        with command_ctx:
            self._lock_assertions(request.assertion_id)
            assertion_binding = (
                self._require_assertion_authority(request.assertion_id, authority) if authority is not None else None
            )
            stamp = self._next_assertion_time(request.assertion_id)
            normalized = validate_evidence_record(_with_recorded_at(request.evidence, stamp))
            link = self._plan_evidence_link(request, normalized, stamp)
            stored_evidence = self._upsert_evidence(
                normalized,
                authority=authority,
                assertion_binding=assertion_binding,
            )
            existing = self._find_evidence_link(request.assertion_id, normalized.evidence_id)
            if existing is not None:
                return self._reuse_evidence_link(existing, request.polarity)
            self._insert_evidence_link(link)
            return stored_evidence, link

    def _plan_evidence_link(
        self,
        request: RegisterEvidenceRequest,
        normalized: EvidenceRecord,
        stamp: datetime,
    ) -> EvidenceLink:
        link = EvidenceLink(
            link_id=request.link_id or _new_id(),
            assertion_id=request.assertion_id,
            evidence_id=normalized.evidence_id,
            polarity=request.polarity,
            recorded_at=stamp,
        )
        plan_register_evidence(
            EvidenceRegistrationPlan(
                assertion_id=request.assertion_id,
                state=self._current_state(request.assertion_id),
                link=link,
                ctx=request.ctx,
                evidence=normalized,
            )
        )
        return link

    def _find_evidence_link(
        self,
        assertion_id: str,
        evidence_id: str,
    ) -> RelationshipAssertionEvidenceORM | None:
        return self._session.execute(
            select(RelationshipAssertionEvidenceORM).where(
                RelationshipAssertionEvidenceORM.assertion_id == assertion_id,
                RelationshipAssertionEvidenceORM.evidence_id == evidence_id,
            )
        ).scalar_one_or_none()

    def _reuse_evidence_link(
        self,
        existing_link: RelationshipAssertionEvidenceORM,
        polarity: EvidencePolarity,
    ) -> tuple[EvidenceRecord, EvidenceLink]:
        if existing_link.polarity != polarity:
            raise ValidationError(
                f"evidence link already exists with a different polarity ({existing_link.polarity} != {polarity})"
            )
        evidence_row = self._session.get(RelationshipEvidenceORM, existing_link.evidence_id)
        if evidence_row is None:
            raise ValidationError(f"evidence {existing_link.evidence_id} missing for existing link")
        return _evidence_from_orm(evidence_row), _link_from_orm(existing_link)

    def _insert_evidence_link(self, link: EvidenceLink) -> None:
        try:
            with self._session.begin_nested():
                self._session.add(
                    RelationshipAssertionEvidenceORM(
                        id=link.link_id,
                        assertion_id=link.assertion_id,
                        evidence_id=link.evidence_id,
                        polarity=link.polarity,
                        recorded_at=link.recorded_at,
                    )
                )
                self._session.flush()
        except IntegrityError as exc:
            raise ConcurrencyConflict("concurrent evidence link insert conflicted") from exc

    def supersede_atomic(
        self,
        request: SupersedeAtomicRequest,
    ) -> tuple[Assertion, AssertionEvent, AssertionEvent, AssertionEvent]:
        """Atomically accept a successor and supersede the predecessor."""
        return self._execute_supersede_atomic(request)

    def _preflight_supersede_authority(
        self,
        request: SupersedeAtomicRequest,
        determination_authority: ResourceAuthorityScope,
        proposal_authority: ResourceAuthorityScope,
    ) -> None:
        """Verify dual-principal scope and immutable registry ownership BEFORE acquiring graph locks."""
        determination_authority.require_principal(request.determination_ctx.actor_id)
        proposal_authority.require_principal(request.proposal_ctx.actor_id)
        if not determination_authority.same_resource_boundary(proposal_authority):
            raise ResourceAccessDeniedError("Resource access denied")
        preflight_pred = self._require_assertion_authority(request.predecessor_id, determination_authority)
        if not proposal_authority.matches_binding(preflight_pred):
            raise ResourceAccessDeniedError("Resource access denied")
        successor_id = request.successor_proposal.assertion_id
        if successor_id != request.predecessor_id and self._assertion_exists_id_only(successor_id):
            self._require_assertion_authority(successor_id, proposal_authority, conflict=True)

    def _execute_supersede_atomic(
        self,
        request: SupersedeAtomicRequest,
        *,
        determination_authority: ResourceAuthorityScope | None = None,
        proposal_authority: ResourceAuthorityScope | None = None,
    ) -> tuple[Assertion, AssertionEvent, AssertionEvent, AssertionEvent]:
        """Canonical atomic supersession primitive with registry preflight before whole-graph locking."""
        if determination_authority is not None:
            if proposal_authority is None:
                raise ResourceAccessDeniedError("Resource access denied")
            self._preflight_supersede_authority(request, determination_authority, proposal_authority)
            self._ensure_sqlite_enclosing_transaction()

        # Savepoint so a late failure releases graph locks without losing unrelated outer work.
        with self._session.begin_nested():
            self._lock_supersession_graph()
            self._lock_assertions(request.predecessor_id, request.successor_proposal.assertion_id)
            pred_binding: AssertionResourceAuthorityORM | None = None
            if determination_authority is not None:
                if proposal_authority is None:
                    raise ResourceAuthorityIntegrityError("Supersession requires verified proposal authority")
                pred_binding = self._require_assertion_authority(request.predecessor_id, determination_authority)
                if not proposal_authority.matches_binding(pred_binding):
                    raise ResourceAccessDeniedError("Resource access denied")
            pred_state, pred_proposer_actor_id, pred_tail = self._stream_summary(request.predecessor_id)
            self._validate_supersede_preconditions(request, pred_state, authority=proposal_authority)
            if proposal_authority is None:
                successor, propose_event = self._propose_new(
                    request.successor_proposal,
                    request.proposal_ctx,
                    after=pred_tail,
                )
            else:
                successor, propose_event = self._execute_propose_new(
                    request.successor_proposal,
                    request.proposal_ctx,
                    after=pred_tail,
                    authority=proposal_authority,
                    inherited_binding=pred_binding,
                )
            accept_timing = TransitionTiming(
                1,
                request.accept_rationale,
                self._next_assertion_time(successor.assertion_id),
            )
            accept_event = plan_accept(
                successor.assertion_id,
                "Proposed",
                request.determination_ctx,
                timing=accept_timing,
                proposer_actor_id=request.proposal_ctx.actor_id,
            )
            self._append_event(successor.assertion_id, accept_event, expected_sequence=1)
            supersede_stamp = self._next_assertion_time(
                request.predecessor_id,
                after=accept_event.recorded_at,
            )
            supersede_event = _plan_repository_transition(
                RepositoryTransitionRequest(
                    assertion_id=request.predecessor_id,
                    to_state="Superseded",
                    ctx=request.determination_ctx,
                    expected_sequence=request.expected_sequence,
                    rationale=request.rationale,
                    successor_assertion_id=successor.assertion_id,
                ),
                pred_state,
                supersede_stamp,
                pred_proposer_actor_id,
                self._successor_chain_lookup,
            )
            self._append_event(request.predecessor_id, supersede_event, expected_sequence=request.expected_sequence)
            self._session.flush()
        return successor, propose_event, accept_event, supersede_event

    def _reconstruct_as_of(
        self,
        assertion_id: str,
        *,
        known_at: datetime,
        effective_at: datetime | None = None,
    ) -> AssertionAsOf | None:
        """Canonical GRAC bitemporal reconstruction primitive shared by raw and scoped reads."""
        row = self._session.get(RelationshipAssertionORM, assertion_id)
        if row is None:
            return None
        assertion = _fix_assertion_mapping(row)
        known, effective = _resolve_as_of_bounds(assertion, known_at, effective_at)
        if known is None:
            return None
        events = tuple(event for event in self._load_events(assertion_id) if event.recorded_at <= known)
        if not events:
            return None
        link_rows = self._session.execute(
            select(RelationshipAssertionEvidenceORM)
            .where(RelationshipAssertionEvidenceORM.assertion_id == assertion_id)
            .order_by(RelationshipAssertionEvidenceORM.recorded_at)
        ).scalars()
        links = tuple(
            link for link in (_link_from_orm(link_row) for link_row in link_rows) if link.recorded_at <= known
        )
        return AssertionAsOf(
            assertion=assertion,
            state=resolve_state(events),
            events=events,
            evidence_links=links,
            effective_at=effective,
            known_at=known,
        )

    def get_as_of(
        self,
        assertion_id: str,
        *,
        known_at: datetime,
        effective_at: datetime | None = None,
    ) -> AssertionAsOf | None:
        """Reconstruct assertion state from events/links with ``recorded_at <= known_at``."""
        return self._reconstruct_as_of(assertion_id, known_at=known_at, effective_at=effective_at)

    def _verify_successor_authority_for_read(
        self,
        events: Sequence[AssertionEvent],
        assertion_binding: AssertionResourceAuthorityORM,
        matching_scope: ResourceAuthorityScope,
    ) -> None:
        """Verify every historical successor reference has a compatible binding and parent row."""
        successor_ids = sorted(
            {event.successor_assertion_id for event in events if event.successor_assertion_id is not None}
        )
        if not successor_ids:
            return
        expected_boundary = (assertion_binding.resource_class, assertion_binding.owner_tenant_id)
        found_bindings: set[str] = set()
        for chunk in _chunked_ids(successor_ids):
            rows = (
                self._session.execute(
                    select(AssertionResourceAuthorityORM).where(AssertionResourceAuthorityORM.assertion_id.in_(chunk))
                )
                .scalars()
                .all()
            )
            for succ_binding in rows:
                if (
                    not matching_scope.matches_binding(succ_binding)
                    or (succ_binding.resource_class, succ_binding.owner_tenant_id) != expected_boundary
                ):
                    raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)
                found_bindings.add(succ_binding.assertion_id)
        if len(found_bindings) != len(successor_ids):
            raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)

        found_parents: set[str] = set()
        for chunk in _chunked_ids(successor_ids):
            parent_ids = (
                self._session.execute(select(RelationshipAssertionORM.id).where(RelationshipAssertionORM.id.in_(chunk)))
                .scalars()
                .all()
            )
            found_parents.update(parent_ids)
        if len(found_parents) != len(successor_ids):
            raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)

    def _verify_evidence_bindings_for_read(
        self,
        evidence_ids: Sequence[str],
        assertion_binding: AssertionResourceAuthorityORM,
        matching_scope: ResourceAuthorityScope,
    ) -> None:
        """Verify every linked evidence ID has a compatible registry binding before parent/payload access."""
        expected_boundary = (assertion_binding.resource_class, assertion_binding.owner_tenant_id)
        found_bindings: set[str] = set()
        for chunk in _chunked_ids(evidence_ids):
            rows = (
                self._session.execute(
                    select(EvidenceResourceAuthorityORM).where(EvidenceResourceAuthorityORM.evidence_id.in_(chunk))
                )
                .scalars()
                .all()
            )
            for ev_binding in rows:
                if (
                    not matching_scope.matches_binding(ev_binding)
                    or (ev_binding.resource_class, ev_binding.owner_tenant_id) != expected_boundary
                ):
                    raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)
                found_bindings.add(ev_binding.evidence_id)
        if len(found_bindings) != len(evidence_ids):
            raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)

    def _load_authorized_evidence_by_id(
        self,
        links: Sequence[EvidenceLink],
        assertion_binding: AssertionResourceAuthorityORM,
        matching_scope: ResourceAuthorityScope,
        *,
        include_payloads: bool = True,
    ) -> dict[str, EvidenceRecord]:
        """Verify exact evidence registry compatibility BEFORE loading payloads or ID-only parent checks."""
        evidence_ids = sorted({link.evidence_id for link in links})
        if not evidence_ids:
            return {}
        self._verify_evidence_bindings_for_read(evidence_ids, assertion_binding, matching_scope)

        if not include_payloads:
            found_parents: set[str] = set()
            for chunk in _chunked_ids(evidence_ids):
                parent_ids = (
                    self._session.execute(
                        select(RelationshipEvidenceORM.id).where(RelationshipEvidenceORM.id.in_(chunk))
                    )
                    .scalars()
                    .all()
                )
                found_parents.update(parent_ids)
            if len(found_parents) != len(evidence_ids):
                raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)
            return {}

        evidence_by_id: dict[str, EvidenceRecord] = {}
        for chunk in _chunked_ids(evidence_ids):
            ev_rows = (
                self._session.execute(select(RelationshipEvidenceORM).where(RelationshipEvidenceORM.id.in_(chunk)))
                .scalars()
                .all()
            )
            for ev_row in ev_rows:
                evidence_by_id[ev_row.id] = _evidence_from_orm(ev_row)
        if len(evidence_by_id) != len(evidence_ids):
            raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)
        return evidence_by_id

    def _get_as_of_with_authority(
        self,
        assertion_id: str,
        *,
        known_at: datetime,
        effective_at: datetime | None = None,
        authority_scopes: Sequence[ResourceAuthorityScope],
        include_evidence_payloads: bool = True,
    ) -> AuthorizedAssertionRead | None:
        """Authorize assertion ownership BEFORE reconstructing canonical bitemporal state & evidence."""
        validated_scopes: list[ResourceAuthorityScope] = []
        for scope in authority_scopes:
            if not isinstance(scope, ResourceAuthorityScope):
                raise TypeError("Scoped assertion reads require verified ResourceAuthorityScope instances")
            validated_scopes.append(scope)
        if not validated_scopes:
            return None

        self._ensure_coherent_read_snapshot()
        binding = self._session.get(AssertionResourceAuthorityORM, assertion_id)
        if binding is None:
            return None
        matching_scope = next((scope for scope in validated_scopes if scope.matches_binding(binding)), None)
        if matching_scope is None:
            return None

        as_of = self._reconstruct_as_of(assertion_id, known_at=known_at, effective_at=effective_at)
        if as_of is None:
            return None

        self._verify_successor_authority_for_read(as_of.events, binding, matching_scope)
        evidence_by_id = self._load_authorized_evidence_by_id(
            as_of.evidence_links,
            binding,
            matching_scope,
            include_payloads=include_evidence_payloads,
        )
        return AuthorizedAssertionRead(
            as_of=as_of,
            evidence_by_id=evidence_by_id,
            resource_class=cast(ResourceClass, binding.resource_class),
            owner_tenant_id=binding.owner_tenant_id,
        )

    def persist_projection_revision(self, request: PersistProjectionRequest) -> PersistedProjectionRevision:
        """INSERT a candidate projection revision and its edges (publication is separate)."""
        return ProjectionRevisionStore(self._session, clock=self._clock).persist(request)

    def get_projection_revision(self, revision_id: str) -> PersistedProjectionRevision | None:
        """Load a persisted candidate revision and its ordered edges."""
        return ProjectionRevisionStore(self._session, clock=self._clock).get(revision_id)

    def load_projection_source_snapshot(
        self,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> ProjectionSourceSnapshot:
        """Load all append-only projector inputs from one deterministic snapshot."""
        bind = self._session.get_bind()
        if bind.dialect.name == "postgresql" and not self._session.in_transaction():
            self._session.connection(execution_options={"isolation_level": "REPEATABLE READ"})

        _check_rebuild_cancelled(cancel_check)
        assertion_rows = self._session.execute(
            select(RelationshipAssertionORM).order_by(RelationshipAssertionORM.id)
        ).scalars()
        assertions = []
        for row in assertion_rows:
            _check_rebuild_cancelled(cancel_check)
            assertions.append(_fix_assertion_mapping(row))

        event_rows = self._session.execute(
            select(RelationshipAssertionEventORM).order_by(
                RelationshipAssertionEventORM.assertion_id,
                RelationshipAssertionEventORM.sequence,
                RelationshipAssertionEventORM.id,
            )
        ).scalars()
        events = []
        for row in event_rows:
            _check_rebuild_cancelled(cancel_check)
            events.append(_event_from_orm(row))

        evidence_rows = self._session.execute(
            select(RelationshipEvidenceORM).order_by(RelationshipEvidenceORM.id)
        ).scalars()
        evidence = []
        for row in evidence_rows:
            _check_rebuild_cancelled(cancel_check)
            evidence.append(_evidence_from_orm(row))

        link_rows = self._session.execute(
            select(RelationshipAssertionEvidenceORM).order_by(
                RelationshipAssertionEvidenceORM.assertion_id,
                RelationshipAssertionEvidenceORM.evidence_id,
                RelationshipAssertionEvidenceORM.id,
            )
        ).scalars()
        evidence_links = []
        for row in link_rows:
            _check_rebuild_cancelled(cancel_check)
            evidence_links.append(_link_from_orm(row))
        _check_rebuild_cancelled(cancel_check)
        return ProjectionSourceSnapshot(
            assertions=tuple(assertions),
            events=tuple(events),
            evidence=tuple(evidence),
            evidence_links=tuple(evidence_links),
        )

    def latest_published_scopes(self, purpose: str) -> tuple[GovernedScope, ...]:
        """Load scopes from the latest successfully published revision."""
        return ProjectionRevisionStore(self._session, clock=self._clock).latest_published_scopes(purpose)

    def _require_publication_execution_id(self, execution_id: str | None) -> str:
        """Return a persisted publication execution id or fail closed."""
        if not isinstance(execution_id, str) or not execution_id.strip():
            raise ValidationError("published projection execution_id must be non-null and non-empty")
        return execution_id

    def _published_projection_from_orm(
        self,
        publication: RelationshipProjectionPublicationORM,
    ) -> PublishedProjectionRevision:
        """Map one succeeded publication ORM row into the read model contract."""
        persisted = self.get_projection_revision(publication.revision_id)
        if persisted is None:
            raise ValidationError("published projection references missing revision")
        published_at = _as_utc(publication.published_at)
        if published_at is None:
            raise ValidationError("published projection published_at is required")
        return PublishedProjectionRevision(
            persisted=persisted,
            publication_id=publication.id,
            rebuild_job_id=publication.rebuild_job_id,
            execution_id=self._require_publication_execution_id(publication.execution_id),
            published_at=published_at,
            snapshot_sha256=publication.snapshot_sha256,
            snapshot_attestation_version=publication.snapshot_attestation_version,
        )

    def _require_single_publication_for_rebuild_job(self, rebuild_job_id: str) -> None:
        """Fail closed when one succeeded rebuild owns multiple publication rows."""
        count = self._session.execute(
            select(func.count())
            .select_from(RelationshipProjectionPublicationORM)
            .join(
                RebuildJobORM,
                RebuildJobORM.job_id == RelationshipProjectionPublicationORM.rebuild_job_id,
            )
            .where(RebuildJobORM.status == "succeeded")
            .where(RelationshipProjectionPublicationORM.rebuild_job_id == rebuild_job_id)
        ).scalar_one()
        if count > 1:
            raise ValidationError(
                f"published projection has impossible cardinality for rebuild job {rebuild_job_id}: {count}"
            )

    def get_published_projection(self, publication_id: str) -> PublishedProjectionRevision | None:
        """Load one succeeded publication by publication id."""
        publication = self._session.execute(
            select(RelationshipProjectionPublicationORM)
            .join(
                RebuildJobORM,
                RebuildJobORM.job_id == RelationshipProjectionPublicationORM.rebuild_job_id,
            )
            .where(RelationshipProjectionPublicationORM.id == publication_id)
            .where(RebuildJobORM.status == "succeeded")
        ).scalar_one_or_none()
        if publication is None:
            return None
        published = self._published_projection_from_orm(publication)
        self._require_single_publication_for_rebuild_job(
            published.rebuild_job_id,
        )
        return published

    def get_published_edge(
        self,
        publication_id: str,
        projection_edge_id: str,
    ) -> tuple[PublishedProjectionRevision, ProjectionEdge] | None:
        """Load one succeeded publication and a single projection edge without loading all other edges."""
        publication = self._session.execute(
            select(RelationshipProjectionPublicationORM)
            .join(
                RebuildJobORM,
                RebuildJobORM.job_id == RelationshipProjectionPublicationORM.rebuild_job_id,
            )
            .where(RelationshipProjectionPublicationORM.id == publication_id)
            .where(RebuildJobORM.status == "succeeded")
        ).scalar_one_or_none()
        if publication is None:
            return None

        persisted = ProjectionRevisionStore(self._session, clock=self._clock).get_with_single_edge(
            publication.revision_id,
            projection_edge_id,
        )
        if persisted is None:
            return None

        published_at = _as_utc(publication.published_at)
        if published_at is None:
            raise ValidationError("published projection published_at is required")

        published = PublishedProjectionRevision(
            persisted=persisted,
            publication_id=publication.id,
            rebuild_job_id=publication.rebuild_job_id,
            execution_id=self._require_publication_execution_id(publication.execution_id),
            published_at=published_at,
            snapshot_sha256=publication.snapshot_sha256,
            snapshot_attestation_version=publication.snapshot_attestation_version,
        )

        self._require_single_publication_for_rebuild_job(
            published.rebuild_job_id,
        )

        return published, persisted.revision.edges[0]

    def published_projection_binding_for_rebuild_job(
        self,
        rebuild_job_id: str,
    ) -> tuple[str, str] | None:
        """Load the succeeded publication binding for one rebuild job."""
        publication = self._session.execute(
            select(
                RelationshipProjectionPublicationORM.revision_id,
                RelationshipProjectionPublicationORM.id,
            )
            .join(
                RebuildJobORM,
                RebuildJobORM.job_id == RelationshipProjectionPublicationORM.rebuild_job_id,
            )
            .where(RelationshipProjectionPublicationORM.rebuild_job_id == rebuild_job_id)
            .where(RebuildJobORM.status == "succeeded")
        ).one_or_none()

        if publication is None:
            return None

        self._require_single_publication_for_rebuild_job(rebuild_job_id)
        revision_id, publication_id = publication
        return revision_id, publication_id

    def latest_published_projection_binding(self, purpose: str) -> tuple[str, str, str] | None:
        """Load the latest succeeded publication binding for purpose.

        (rebuild_job_id, revision_id, publication_id) for ``purpose``.
        """
        publication = self._session.execute(
            select(
                RelationshipProjectionPublicationORM.rebuild_job_id,
                RelationshipProjectionPublicationORM.revision_id,
                RelationshipProjectionPublicationORM.id,
            )
            .join(
                RelationshipProjectionRevisionORM,
                RelationshipProjectionRevisionORM.id == RelationshipProjectionPublicationORM.revision_id,
            )
            .join(
                RebuildJobORM,
                RebuildJobORM.job_id == RelationshipProjectionPublicationORM.rebuild_job_id,
            )
            .where(RelationshipProjectionRevisionORM.purpose == purpose)
            .where(RebuildJobORM.status == "succeeded")
            .order_by(
                RelationshipProjectionPublicationORM.published_at.desc(),
                RelationshipProjectionPublicationORM.rebuild_job_id.desc(),
                RelationshipProjectionPublicationORM.id.desc(),
            )
            .limit(1)
        ).first()
        if publication is None:
            return None
        rebuild_job_id, revision_id, publication_id = publication
        self._require_single_publication_for_rebuild_job(rebuild_job_id)
        return (rebuild_job_id, revision_id, publication_id)

    def latest_published_projection_record(self, purpose: str) -> PublishedProjectionRevision | None:
        """Load the latest succeeded publication record for ``purpose``."""
        publication = self._session.execute(
            select(RelationshipProjectionPublicationORM)
            .join(
                RelationshipProjectionRevisionORM,
                RelationshipProjectionRevisionORM.id == RelationshipProjectionPublicationORM.revision_id,
            )
            .join(
                RebuildJobORM,
                RebuildJobORM.job_id == RelationshipProjectionPublicationORM.rebuild_job_id,
            )
            .where(RelationshipProjectionRevisionORM.purpose == purpose)
            .where(RebuildJobORM.status == "succeeded")
            .order_by(
                RelationshipProjectionPublicationORM.published_at.desc(),
                RelationshipProjectionPublicationORM.rebuild_job_id.desc(),
                RelationshipProjectionPublicationORM.id.desc(),
            )
            .limit(1)
        ).scalar_one_or_none()
        if publication is None:
            return None
        self._require_single_publication_for_rebuild_job(publication.rebuild_job_id)
        return self._published_projection_from_orm(publication)

    def latest_published_projection(self, purpose: str) -> PersistedProjectionRevision | None:
        """Load the latest successful projection publication for ``purpose``."""
        published = self.latest_published_projection_record(purpose)
        return None if published is None else published.persisted

    def next_publication_time(self, purpose: str) -> datetime:
        """Return a database-derived timestamp ordered after prior successful publications."""
        database_now: datetime | None
        if self._session.get_bind().dialect.name == "sqlite":
            raw_database_now = self._session.execute(select(func.strftime("%Y-%m-%d %H:%M:%f", "now"))).scalar_one()
            database_now = datetime.fromisoformat(raw_database_now).replace(tzinfo=UTC)
        else:
            database_now = _as_utc(self._session.execute(select(func.current_timestamp())).scalar_one())
        if database_now is None:
            raise ValidationError("database current timestamp is required for publication")
        latest = _as_utc(
            self._session.execute(
                select(func.max(RelationshipProjectionPublicationORM.published_at))
                .join(
                    RelationshipProjectionRevisionORM,
                    RelationshipProjectionRevisionORM.id == RelationshipProjectionPublicationORM.revision_id,
                )
                .join(
                    RebuildJobORM,
                    RebuildJobORM.job_id == RelationshipProjectionPublicationORM.rebuild_job_id,
                )
                .where(RelationshipProjectionRevisionORM.purpose == purpose)
                .where(RebuildJobORM.status == "succeeded")
            ).scalar_one()
        )
        if latest is not None and latest >= database_now:
            return latest + timedelta(microseconds=1)
        return database_now

    def finalize_projection_publication(
        self,
        request: FinalizeProjectionPublicationRequest,
        *,
        pre_success_check: Callable[[], None],
        pre_commit_check: Callable[[], None],
    ) -> PublishedProjectionRevision:
        """Atomically persist one candidate, succeed its owner job, and publish it.

        The existing owner-guarded ``RUNNING -> SUCCEEDED`` update serializes
        concurrent first publishers for the rebuild job. Any failure rolls the
        candidate, success transition, and publication back together.
        """
        if not isinstance(request.snapshot_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", request.snapshot_sha256):
            raise ValidationError("publication requires a lowercase SHA-256 snapshot digest")
        if request.snapshot_attestation_version not in (ATTESTATION_VERSION_V1, ATTESTATION_VERSION_V2):
            raise ValidationError("publication snapshot attestation version is unsupported")
        execution_id = request.execution_id
        if not isinstance(execution_id, str) or not execution_id.strip():
            raise ValidationError("publication execution_id must be non-null and non-empty")

        pre_success_check()

        from src.data.repository import AssetGraphRepository  # pylint: disable=import-outside-toplevel

        AssetGraphRepository(self._session).mark_rebuild_job_succeeded(
            request.rebuild_job_id,
            execution_id=execution_id,
            node_count=request.node_count,
            edge_count=request.edge_count,
            duration_ms=request.duration_ms,
            snapshot_sha256=request.snapshot_sha256,
            snapshot_attestation_version=request.snapshot_attestation_version,
        )
        persisted = self.persist_projection_revision(request.projection)

        publication_id = request.publication_id or str(uuid4())
        published_at = self._server_time() if request.published_at is None else _server_utc(request.published_at)
        try:
            with self._session.begin_nested():
                self._session.add(
                    RelationshipProjectionPublicationORM(
                        id=publication_id,
                        revision_id=persisted.revision_id,
                        rebuild_job_id=request.rebuild_job_id,
                        execution_id=execution_id,
                        published_at=published_at,
                        snapshot_sha256=request.snapshot_sha256,
                        snapshot_attestation_version=request.snapshot_attestation_version,
                    )
                )
                self._session.flush()
        except IntegrityError as exc:
            raise ConcurrencyConflict(f"publication insert conflicted for rebuild {request.rebuild_job_id}") from exc

        pre_commit_check()
        return PublishedProjectionRevision(
            persisted=persisted,
            publication_id=publication_id,
            rebuild_job_id=request.rebuild_job_id,
            execution_id=execution_id,
            published_at=published_at,
            snapshot_sha256=request.snapshot_sha256,
            snapshot_attestation_version=request.snapshot_attestation_version,
        )

    @staticmethod
    def _require_shared_publication_authority(authority: ResourceAuthorityScope) -> None:
        """Require a verified platform-shared scope for shared projection/publication operations."""
        if (
            not isinstance(authority, ResourceAuthorityScope)
            or authority.resource_class != RESOURCE_CLASS_SHARED
            or authority.tenant_id is not None
        ):
            raise ResourceAccessDeniedError("Shared resource authority required")

    @staticmethod
    def _publication_has_valid_attestation(
        publication: RelationshipProjectionPublicationORM,
        job: RebuildJobORM,
    ) -> bool:
        """Return True iff publication and succeeded rebuild job carry matching valid attestation metadata."""
        pub_exec = publication.execution_id
        job_exec = job.execution_id
        if not isinstance(pub_exec, str) or not pub_exec.strip() or pub_exec != job_exec:
            return False
        pub_digest = publication.snapshot_sha256
        if (
            not isinstance(pub_digest, str)
            or _SHA256_HEX_PATTERN.fullmatch(pub_digest) is None
            or job.snapshot_sha256 != pub_digest
        ):
            return False
        pub_ver = publication.snapshot_attestation_version
        return pub_ver in _SUPPORTED_ATTESTATION_VERSIONS and job.snapshot_attestation_version == pub_ver

    @staticmethod
    def _edge_from_orm(row: RelationshipProjectionEdgeORM) -> ProjectionEdge:
        """Map one ``RelationshipProjectionEdgeORM`` row to its frozen domain ``ProjectionEdge``."""
        return ProjectionEdge(
            source_id=row.source_id,
            target_id=row.target_id,
            edge_type=row.edge_type,
            strength=row.strength,
            direction=row.direction,
            assertion_id=row.assertion_id,
        )

    def _load_shared_events_for_snapshot(
        self,
        shared_ids: Sequence[str],
        shared_id_set: frozenset[str],
        *,
        cancel_check: Callable[[], bool] | None,
    ) -> list[AssertionEvent]:
        """Load events for authorized shared assertions and fail closed on non-shared successors."""
        events: list[AssertionEvent] = []
        for chunk in _chunked_ids(shared_ids):
            _check_rebuild_cancelled(cancel_check)
            event_rows = (
                self._session.execute(
                    select(RelationshipAssertionEventORM)
                    .where(RelationshipAssertionEventORM.assertion_id.in_(chunk))
                    .order_by(
                        RelationshipAssertionEventORM.assertion_id,
                        RelationshipAssertionEventORM.sequence,
                        RelationshipAssertionEventORM.id,
                    )
                )
                .scalars()
                .all()
            )
            for event_row in event_rows:
                _check_rebuild_cancelled(cancel_check)
                event = _event_from_orm(event_row)
                if event.successor_assertion_id is not None and event.successor_assertion_id not in shared_id_set:
                    raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)
                events.append(event)
        events.sort(key=lambda item: (item.assertion_id, item.sequence, item.event_id))
        return events

    def _load_verified_shared_evidence_for_snapshot(
        self,
        evidence_ids: Sequence[str],
        *,
        cancel_check: Callable[[], bool] | None,
    ) -> list[EvidenceRecord]:
        """Verify shared authority for every linked evidence ID before loading parent evidence rows."""
        if not evidence_ids:
            return []
        verified_evidence_ids: set[str] = set()
        for chunk in _chunked_ids(evidence_ids):
            _check_rebuild_cancelled(cancel_check)
            binding_rows = (
                self._session.execute(
                    select(EvidenceResourceAuthorityORM).where(EvidenceResourceAuthorityORM.evidence_id.in_(chunk))
                )
                .scalars()
                .all()
            )
            for ev_binding in binding_rows:
                if ev_binding.resource_class != RESOURCE_CLASS_SHARED or ev_binding.owner_tenant_id is not None:
                    raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)
                verified_evidence_ids.add(ev_binding.evidence_id)
        if len(verified_evidence_ids) != len(evidence_ids):
            raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)

        evidence: list[EvidenceRecord] = []
        for chunk in _chunked_ids(evidence_ids):
            _check_rebuild_cancelled(cancel_check)
            ev_rows = (
                self._session.execute(
                    select(RelationshipEvidenceORM)
                    .where(RelationshipEvidenceORM.id.in_(chunk))
                    .order_by(RelationshipEvidenceORM.id)
                )
                .scalars()
                .all()
            )
            for ev_row in ev_rows:
                _check_rebuild_cancelled(cancel_check)
                evidence.append(_evidence_from_orm(ev_row))
        if len(evidence) != len(evidence_ids):
            raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)
        evidence.sort(key=lambda item: item.evidence_id)
        return evidence

    def _load_shared_projection_source_snapshot(
        self,
        authority: ResourceAuthorityScope,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> ProjectionSourceSnapshot:
        """Load all lifecycle states of authorized shared assertions and verified shared dependencies."""
        self._require_shared_publication_authority(authority)
        self._ensure_coherent_read_snapshot()

        _check_rebuild_cancelled(cancel_check)
        assertion_rows = (
            self._session.execute(
                select(RelationshipAssertionORM)
                .join(
                    AssertionResourceAuthorityORM,
                    AssertionResourceAuthorityORM.assertion_id == RelationshipAssertionORM.id,
                )
                .where(AssertionResourceAuthorityORM.resource_class == RESOURCE_CLASS_SHARED)
                .where(AssertionResourceAuthorityORM.owner_tenant_id.is_(None))
                .order_by(RelationshipAssertionORM.id)
            )
            .scalars()
            .all()
        )
        assertions = []
        for row in assertion_rows:
            _check_rebuild_cancelled(cancel_check)
            assertions.append(_fix_assertion_mapping(row))

        shared_ids = sorted(assertion.assertion_id for assertion in assertions)
        if not shared_ids:
            return ProjectionSourceSnapshot(assertions=(), events=(), evidence=(), evidence_links=())

        events = self._load_shared_events_for_snapshot(
            shared_ids,
            frozenset(shared_ids),
            cancel_check=cancel_check,
        )

        evidence_links: list[EvidenceLink] = []
        for chunk in _chunked_ids(shared_ids):
            _check_rebuild_cancelled(cancel_check)
            link_rows = (
                self._session.execute(
                    select(RelationshipAssertionEvidenceORM)
                    .where(RelationshipAssertionEvidenceORM.assertion_id.in_(chunk))
                    .order_by(
                        RelationshipAssertionEvidenceORM.assertion_id,
                        RelationshipAssertionEvidenceORM.evidence_id,
                        RelationshipAssertionEvidenceORM.id,
                    )
                )
                .scalars()
                .all()
            )
            for link_row in link_rows:
                _check_rebuild_cancelled(cancel_check)
                evidence_links.append(_link_from_orm(link_row))
        evidence_links.sort(key=lambda item: (item.assertion_id, item.evidence_id, item.link_id))

        evidence_ids = sorted({link.evidence_id for link in evidence_links})
        evidence = self._load_verified_shared_evidence_for_snapshot(evidence_ids, cancel_check=cancel_check)

        _check_rebuild_cancelled(cancel_check)
        return ProjectionSourceSnapshot(
            assertions=tuple(assertions),
            events=tuple(events),
            evidence=tuple(evidence),
            evidence_links=tuple(evidence_links),
        )

    def _next_shared_publication_time(
        self,
        purpose: str,
        authority: ResourceAuthorityScope,
    ) -> datetime:
        """Return a monotonic database-derived publication timestamp under verified shared authority."""
        self._require_shared_publication_authority(authority)
        return self.next_publication_time(purpose)

    def _finalize_shared_projection_publication(
        self,
        request: FinalizeProjectionPublicationRequest,
        authority: ResourceAuthorityScope,
        *,
        pre_success_check: Callable[[], None],
        pre_commit_check: Callable[[], None],
    ) -> PublishedProjectionRevision:
        """Atomically persist one shared candidate revision, succeed its job, and publish it."""
        self._require_shared_publication_authority(authority)
        return self.finalize_projection_publication(
            request,
            pre_success_check=pre_success_check,
            pre_commit_check=pre_commit_check,
        )

    def _load_shared_snapshot_index(self) -> _SharedSnapshotIndex:
        """Load indexed authorized shared assertions, events, links, and shared evidence in one snapshot."""
        assertion_rows = (
            self._session.execute(
                select(RelationshipAssertionORM)
                .join(
                    AssertionResourceAuthorityORM,
                    AssertionResourceAuthorityORM.assertion_id == RelationshipAssertionORM.id,
                )
                .where(AssertionResourceAuthorityORM.resource_class == RESOURCE_CLASS_SHARED)
                .where(AssertionResourceAuthorityORM.owner_tenant_id.is_(None))
                .order_by(RelationshipAssertionORM.id)
            )
            .scalars()
            .all()
        )
        assertions_by_id: dict[str, Assertion] = {row.id: _fix_assertion_mapping(row) for row in assertion_rows}
        shared_ids = sorted(assertions_by_id)
        if not shared_ids:
            return _SharedSnapshotIndex(
                assertions_by_id={},
                events_by_assertion={},
                links_by_assertion={},
                evidence_by_id={},
                invalid_dependency_assertions=frozenset(),
            )

        events_map: dict[str, list[AssertionEvent]] = {aid: [] for aid in shared_ids}
        for chunk in _chunked_ids(shared_ids):
            ev_rows = (
                self._session.execute(
                    select(RelationshipAssertionEventORM)
                    .where(RelationshipAssertionEventORM.assertion_id.in_(chunk))
                    .order_by(
                        RelationshipAssertionEventORM.assertion_id,
                        RelationshipAssertionEventORM.sequence,
                        RelationshipAssertionEventORM.id,
                    )
                )
                .scalars()
                .all()
            )
            for ev_row in ev_rows:
                events_map[ev_row.assertion_id].append(_event_from_orm(ev_row))

        links_map: dict[str, list[EvidenceLink]] = {aid: [] for aid in shared_ids}
        referenced_evidence_ids: set[str] = set()
        for chunk in _chunked_ids(shared_ids):
            link_rows = (
                self._session.execute(
                    select(RelationshipAssertionEvidenceORM)
                    .where(RelationshipAssertionEvidenceORM.assertion_id.in_(chunk))
                    .order_by(
                        RelationshipAssertionEvidenceORM.assertion_id,
                        RelationshipAssertionEvidenceORM.evidence_id,
                        RelationshipAssertionEvidenceORM.id,
                    )
                )
                .scalars()
                .all()
            )
            for link_row in link_rows:
                link = _link_from_orm(link_row)
                links_map[link.assertion_id].append(link)
                referenced_evidence_ids.add(link.evidence_id)

        shared_evidence_ids: set[str] = set()
        sorted_ev_ids = sorted(referenced_evidence_ids)
        for chunk in _chunked_ids(sorted_ev_ids):
            binding_rows = (
                self._session.execute(
                    select(EvidenceResourceAuthorityORM).where(EvidenceResourceAuthorityORM.evidence_id.in_(chunk))
                )
                .scalars()
                .all()
            )
            for binding in binding_rows:
                if binding.resource_class == RESOURCE_CLASS_SHARED and binding.owner_tenant_id is None:
                    shared_evidence_ids.add(binding.evidence_id)

        evidence_by_id: dict[str, EvidenceRecord] = {}
        for chunk in _chunked_ids(sorted(shared_evidence_ids)):
            parent_rows = (
                self._session.execute(
                    select(RelationshipEvidenceORM)
                    .where(RelationshipEvidenceORM.id.in_(chunk))
                    .order_by(RelationshipEvidenceORM.id)
                )
                .scalars()
                .all()
            )
            for parent_row in parent_rows:
                evidence_by_id[parent_row.id] = _evidence_from_orm(parent_row)

        return _SharedSnapshotIndex(
            assertions_by_id=assertions_by_id,
            events_by_assertion={aid: tuple(items) for aid, items in events_map.items()},
            links_by_assertion={aid: tuple(items) for aid, items in links_map.items()},
            evidence_by_id=evidence_by_id,
            invalid_dependency_assertions=frozenset(),
        )

    @staticmethod
    def _assertion_dependencies_valid_as_of(
        assertion_id: str,
        known_at: datetime,
        snapshot_index: _SharedSnapshotIndex,
    ) -> bool:
        """Verify all successor events and evidence links visible at ``known_at`` are verified shared."""
        if assertion_id not in snapshot_index.assertions_by_id:
            return False
        for event in snapshot_index.events_by_assertion.get(assertion_id, ()):
            if event.recorded_at <= known_at and event.successor_assertion_id is not None:
                if event.successor_assertion_id not in snapshot_index.assertions_by_id:
                    return False
        for link in snapshot_index.links_by_assertion.get(assertion_id, ()):
            if link.recorded_at <= known_at:
                record = snapshot_index.evidence_by_id.get(link.evidence_id)
                if record is None or record.recorded_at > known_at:
                    return False
        return True

    @classmethod
    def _canonical_shared_witness_predicate(
        cls,
        entry: _LineagePublicationEntry,
        edge: ProjectionEdge,
        snapshot_index: _SharedSnapshotIndex,
        predicates: PredicatesDocument,
    ) -> str | None:
        """Verify ``edge`` is a canonically derived authorized shared witness at ``entry``'s exact bounds."""
        assertion = snapshot_index.assertions_by_id.get(edge.assertion_id)
        if assertion is None:
            return None
        scope = GovernedScope(purpose=entry.revision_row.purpose, predicate_id=assertion.predicate_id)
        if scope not in entry.governed_scopes:
            return None
        if not cls._assertion_dependencies_valid_as_of(assertion.assertion_id, entry.known_at, snapshot_index):
            return None
        events = tuple(
            ev
            for ev in snapshot_index.events_by_assertion.get(assertion.assertion_id, ())
            if ev.recorded_at <= entry.known_at
        )
        links = tuple(
            lk
            for lk in snapshot_index.links_by_assertion.get(assertion.assertion_id, ())
            if lk.recorded_at <= entry.known_at
        )
        evidence = tuple(snapshot_index.evidence_by_id[eid] for eid in sorted({lk.evidence_id for lk in links}))
        try:
            witness_revision = project(
                ProjectRequest(
                    assertions=(assertion,),
                    events=events,
                    evidence=evidence,
                    evidence_links=links,
                    predicate_registry=predicates,
                    purpose=entry.revision_row.purpose,
                    effective_at=entry.effective_at,
                    known_at=entry.known_at,
                    previously_published_scopes=(),
                )
            )
        except (ProjectionError, ValidationError):
            return None
        if len(witness_revision.edges) != 1 or witness_revision.edges[0] != edge:
            return None
        return assertion.predicate_id

    def _load_chronological_lineage_entries(
        self,
        purpose: str,
        *,
        through: RelationshipProjectionPublicationORM | None = None,
        fail_on_corrupt_metadata: bool = True,
    ) -> list[_LineagePublicationEntry] | None:
        """Bound the succeeded lineage in SQL before decoding any successor metadata."""
        statement = (
            select(
                RelationshipProjectionPublicationORM,
                RelationshipProjectionRevisionORM,
                RebuildJobORM,
            )
            .join(
                RelationshipProjectionRevisionORM,
                RelationshipProjectionRevisionORM.id == RelationshipProjectionPublicationORM.revision_id,
            )
            .join(
                RebuildJobORM,
                RebuildJobORM.job_id == RelationshipProjectionPublicationORM.rebuild_job_id,
            )
            .where(RelationshipProjectionRevisionORM.purpose == purpose)
            .where(RebuildJobORM.status == "succeeded")
            .order_by(
                RelationshipProjectionPublicationORM.published_at.asc(),
                RelationshipProjectionPublicationORM.rebuild_job_id.asc(),
                RelationshipProjectionPublicationORM.id.asc(),
            )
        )
        if through is not None:
            publication = RelationshipProjectionPublicationORM
            statement = statement.where(
                tuple_(publication.published_at, publication.rebuild_job_id, publication.id)
                <= (through.published_at, through.rebuild_job_id, through.id)
            )
        rows = self._session.execute(statement).all()

        seen_job_ids: set[str] = set()
        revision_ids: list[str] = []
        for pub, rev_row, job in rows:
            if pub.rebuild_job_id in seen_job_ids:
                if fail_on_corrupt_metadata:
                    raise ValidationError(
                        f"published projection has impossible cardinality for rebuild job {pub.rebuild_job_id}"
                    )
                return None
            seen_job_ids.add(pub.rebuild_job_id)
            pub_exec = pub.execution_id
            if not isinstance(pub_exec, str) or not pub_exec.strip() or pub_exec != job.execution_id:
                if fail_on_corrupt_metadata:
                    raise ValidationError("published projection execution_id does not match succeeded rebuild job")
                return None
            revision_ids.append(rev_row.id)

        edges_by_revision: dict[str, list[RelationshipProjectionEdgeORM]] = {rid: [] for rid in revision_ids}
        for chunk in _chunked_ids(sorted(set(revision_ids))):
            edge_rows = (
                self._session.execute(
                    select(RelationshipProjectionEdgeORM)
                    .where(RelationshipProjectionEdgeORM.revision_id.in_(chunk))
                    .order_by(
                        RelationshipProjectionEdgeORM.revision_id,
                        RelationshipProjectionEdgeORM.source_id,
                        RelationshipProjectionEdgeORM.target_id,
                        RelationshipProjectionEdgeORM.edge_type,
                        RelationshipProjectionEdgeORM.strength,
                        RelationshipProjectionEdgeORM.direction,
                        RelationshipProjectionEdgeORM.assertion_id,
                        RelationshipProjectionEdgeORM.id,
                    )
                )
                .scalars()
                .all()
            )
            for edge_row in edge_rows:
                edges_by_revision[edge_row.revision_id].append(edge_row)

        entries: list[_LineagePublicationEntry] = []
        for pub, rev_row, job in rows:
            effective_at = _as_utc(rev_row.effective_at)
            known_at = _as_utc(rev_row.known_at)
            created_at = _as_utc(rev_row.created_at)
            if effective_at is None or known_at is None or created_at is None:
                if fail_on_corrupt_metadata:
                    raise ValidationError("projection revision timestamps missing")
                return None
            try:
                governed_scopes = _deserialize_governed_scopes(rev_row.governed_scopes, rev_row.purpose)
            except ValidationError:
                if fail_on_corrupt_metadata:
                    raise
                return None
            rev_edge_rows = tuple(edges_by_revision.get(rev_row.id, ()))
            edges = tuple(self._edge_from_orm(erow) for erow in rev_edge_rows)
            entries.append(
                _LineagePublicationEntry(
                    publication=pub,
                    revision_row=rev_row,
                    job=job,
                    edge_rows=rev_edge_rows,
                    edges=edges,
                    governed_scopes=governed_scopes,
                    effective_at=effective_at,
                    known_at=known_at,
                    created_at=created_at,
                )
            )
        return entries

    def _latest_qualified_shared_scopes(
        self,
        purpose: str,
        authority: ResourceAuthorityScope,
    ) -> tuple[GovernedScope, ...]:
        """Compute established prior scopes with strict fail-closed lineage continuity (C6-5A)."""
        self._require_shared_publication_authority(authority)
        self._ensure_coherent_read_snapshot()

        entries = self._load_chronological_lineage_entries(purpose, fail_on_corrupt_metadata=True)
        if not entries:
            return ()

        _contract, predicates, _transitions = load_contract_bundle()
        snapshot_index = self._load_shared_snapshot_index()

        prior_scopes: set[GovernedScope] = set()
        provable_scopes: set[GovernedScope] = set()
        for entry in entries:
            prior_scopes.update(entry.governed_scopes)
            for edge in entry.edges:
                witness_predicate = self._canonical_shared_witness_predicate(entry, edge, snapshot_index, predicates)
                if witness_predicate is not None:
                    provable_scopes.add(GovernedScope(purpose=purpose, predicate_id=witness_predicate))

            # A later publication cannot provide the first witness for this prefix.
            if not prior_scopes.issubset(provable_scopes):
                raise UnprovableGovernedScopeContinuityError(
                    "Historical governed-scope continuity cannot be proven from authorized shared lineage"
                )
        return canonicalize_governed_scopes(tuple(prior_scopes), purpose)

    @staticmethod
    def _verify_persisted_graph_agrees_with_revision(
        persisted_graph: AssetRelationshipGraph,
        revision: ProjectionRevision,
        predicates: PredicatesDocument,
    ) -> bool:
        """Verify actual persisted graph relationships match ``revision`` on every governed edge type."""
        predicates_by_id: dict[str, PredicateSpec] = {spec.id: spec for spec in predicates.predicates}
        governed_edge_types: set[str] = set()
        for scope in revision.governed_scopes:
            spec = predicates_by_id.get(scope.predicate_id)
            if spec is None or scope.purpose != revision.purpose or spec.projection.purpose != revision.purpose:
                return False
            governed_edge_types.add(spec.projection.edge_type)

        asset_ids = frozenset(persisted_graph.assets)
        expected_governed: list[tuple[str, str, str, float]] = []
        for edge in revision.edges:
            if edge.source_id not in asset_ids or edge.target_id not in asset_ids:
                return False
            if edge.edge_type not in governed_edge_types:
                return False
            try:
                strength = float(Decimal(edge.strength))
            except (InvalidOperation, ValueError):
                return False
            expected_governed.append((edge.source_id, edge.target_id, edge.edge_type, strength))
            if edge.direction == "bidirectional":
                expected_governed.append((edge.target_id, edge.source_id, edge.edge_type, strength))

        actual_governed: list[tuple[str, str, str, float]] = [
            (source_id, target_id, rel_type, float(strength))
            for source_id, rels in persisted_graph.relationships.items()
            for target_id, rel_type, strength in rels
            if rel_type in governed_edge_types
        ]
        expected_governed.sort()
        actual_governed.sort()
        return actual_governed == expected_governed

    def _resolve_replay_asset_universe(
        self,
        entry: _LineagePublicationEntry,
        *,
        persisted_graph: AssetRelationshipGraph | None,
        is_latest_publication: bool,
    ) -> tuple[bool, frozenset[str] | None]:
        """Resolve asset universe for canonical replay; return ``(valid, asset_ids_or_none)``."""
        edge_endpoints = {edge.source_id for edge in entry.edges} | {edge.target_id for edge in entry.edges}
        if persisted_graph is not None:
            asset_ids = frozenset(persisted_graph.assets)
            return edge_endpoints.issubset(asset_ids), asset_ids
        db_asset_ids = frozenset(self._session.execute(select(AssetORM.id)).scalars().all())
        if not db_asset_ids:
            return True, None
        if is_latest_publication:
            return edge_endpoints.issubset(db_asset_ids), db_asset_ids
        return True, db_asset_ids | edge_endpoints

    def _verify_canonical_revision_replay(
        self,
        entry: _LineagePublicationEntry,
        *,
        prior_scopes: frozenset[GovernedScope],
        snapshot_index: _SharedSnapshotIndex,
        predicates: PredicatesDocument,
        persisted_graph: AssetRelationshipGraph | None,
        is_latest_publication: bool,
    ) -> bool:
        """Rerun the frozen projector at exact recorded bounds and compare the complete canonical revision."""
        purpose = entry.revision_row.purpose
        registered_purposes = {spec.projection.purpose for spec in predicates.predicates}
        if purpose not in registered_purposes:
            return False

        if (
            entry.revision_row.contract_version != CONTRACT_VERSION
            or entry.revision_row.projector_version != PROJECTOR_VERSION
        ):
            return False

        universe_valid, asset_ids = self._resolve_replay_asset_universe(
            entry,
            persisted_graph=persisted_graph,
            is_latest_publication=is_latest_publication,
        )
        if not universe_valid:
            return False

        eligible_assertions: list[Assertion] = []
        eligible_events: list[AssertionEvent] = []
        eligible_links: list[EvidenceLink] = []
        eligible_evidence_ids: set[str] = set()
        for aid, assertion in sorted(snapshot_index.assertions_by_id.items()):
            if asset_ids is not None and (
                assertion.subject_id not in asset_ids or assertion.object_id not in asset_ids
            ):
                continue
            as_of_events = [
                ev for ev in snapshot_index.events_by_assertion.get(aid, ()) if ev.recorded_at <= entry.known_at
            ]
            if as_of_events and not self._assertion_dependencies_valid_as_of(aid, entry.known_at, snapshot_index):
                return False
            eligible_assertions.append(assertion)
            eligible_events.extend(as_of_events)
            for link in snapshot_index.links_by_assertion.get(aid, ()):
                if link.recorded_at <= entry.known_at:
                    eligible_links.append(link)
                    eligible_evidence_ids.add(link.evidence_id)

        eligible_evidence = tuple(snapshot_index.evidence_by_id[eid] for eid in sorted(eligible_evidence_ids))
        ordered_prior_scopes = tuple(sorted(prior_scopes, key=lambda scope: (scope.purpose, scope.predicate_id)))
        try:
            canonical = project(
                ProjectRequest(
                    assertions=tuple(eligible_assertions),
                    events=tuple(eligible_events),
                    evidence=eligible_evidence,
                    evidence_links=tuple(eligible_links),
                    predicate_registry=predicates,
                    purpose=purpose,
                    effective_at=entry.effective_at,
                    known_at=entry.known_at,
                    contract_version=CONTRACT_VERSION,
                    previously_published_scopes=ordered_prior_scopes,
                    projector_version=PROJECTOR_VERSION,
                )
            )
        except (ProjectionError, ValidationError):
            return False

        return (
            canonical.edges == entry.edges
            and canonical.governed_scopes == entry.governed_scopes
            and canonical.edge_set_hash == entry.revision_row.edge_set_hash
            and canonical.projection_hash == entry.revision_row.projection_hash
        )

    def _evaluate_target_in_lineage(
        self,
        entries: Sequence[_LineagePublicationEntry],
        publication_id: str,
        purpose: str,
        snapshot_index: _SharedSnapshotIndex,
        predicates: PredicatesDocument,
    ) -> tuple[_LineagePublicationEntry, frozenset[GovernedScope], frozenset[GovernedScope], dict[str, str]] | None:
        """Walk chronological lineage through ``publication_id`` and verify every target edge is a canonical witness."""
        prior_scopes: set[GovernedScope] = set()
        provable_scopes: set[GovernedScope] = set()
        for entry in entries:
            if entry.publication.id == publication_id:
                edge_predicates: dict[str, str] = {}
                for edge in entry.edges:
                    witness_predicate = self._canonical_shared_witness_predicate(
                        entry,
                        edge,
                        snapshot_index,
                        predicates,
                    )
                    if witness_predicate is None:
                        return None
                    provable_scopes.add(GovernedScope(purpose=purpose, predicate_id=witness_predicate))
                    edge_predicates[edge.assertion_id] = witness_predicate
                return entry, frozenset(prior_scopes), frozenset(provable_scopes), edge_predicates

            for edge in entry.edges:
                witness_predicate = self._canonical_shared_witness_predicate(
                    entry,
                    edge,
                    snapshot_index,
                    predicates,
                )
                if witness_predicate is not None:
                    provable_scopes.add(GovernedScope(purpose=purpose, predicate_id=witness_predicate))
            prior_scopes.update(entry.governed_scopes)
            if not prior_scopes.issubset(provable_scopes):
                return None
        return None

    def _qualify_shared_publication(
        self,
        publication_id: str,
        *,
        persisted_graph: AssetRelationshipGraph | None = None,
        fail_on_corrupt_metadata: bool = True,
    ) -> QualifiedSharedPublication | None:
        """Qualify one succeeded attested publication against full shared lineage and canonical replay."""
        self._ensure_coherent_read_snapshot()

        target_row = self._session.execute(
            select(
                RelationshipProjectionPublicationORM,
                RelationshipProjectionRevisionORM,
                RebuildJobORM,
            )
            .join(
                RelationshipProjectionRevisionORM,
                RelationshipProjectionRevisionORM.id == RelationshipProjectionPublicationORM.revision_id,
            )
            .join(
                RebuildJobORM,
                RebuildJobORM.job_id == RelationshipProjectionPublicationORM.rebuild_job_id,
            )
            .where(RelationshipProjectionPublicationORM.id == publication_id)
            .where(RebuildJobORM.status == "succeeded")
        ).first()
        if target_row is None:
            return None

        target_pub, target_rev, target_job = target_row
        if not self._publication_has_valid_attestation(target_pub, target_job):
            return None

        entries = self._load_chronological_lineage_entries(
            target_rev.purpose,
            through=target_pub,
            fail_on_corrupt_metadata=fail_on_corrupt_metadata,
        )
        if not entries:
            return None

        _contract, predicates, _transitions = load_contract_bundle()
        snapshot_index = self._load_shared_snapshot_index()
        evaluated = self._evaluate_target_in_lineage(
            entries,
            publication_id,
            target_rev.purpose,
            snapshot_index,
            predicates,
        )
        if evaluated is None:
            return None
        target_entry, target_prior_scopes, target_provable_scopes, target_assertion_predicates = evaluated

        target_scopes_set = set(target_entry.governed_scopes)
        if not target_prior_scopes.issubset(target_scopes_set) or not target_scopes_set.issubset(
            target_provable_scopes
        ):
            return None

        # The bounded lineage always ends at the target, even for historical reads.
        latest = self.latest_published_projection_binding(target_rev.purpose)
        is_latest = latest is not None and latest[2] == publication_id
        if not self._verify_canonical_revision_replay(
            target_entry,
            prior_scopes=target_prior_scopes,
            snapshot_index=snapshot_index,
            predicates=predicates,
            persisted_graph=persisted_graph,
            is_latest_publication=is_latest,
        ):
            return None

        revision = ProjectionRevision(
            purpose=target_entry.revision_row.purpose,
            effective_at=target_entry.effective_at,
            known_at=target_entry.known_at,
            contract_version=target_entry.revision_row.contract_version,
            projector_version=target_entry.revision_row.projector_version,
            edge_set_hash=target_entry.revision_row.edge_set_hash,
            projection_hash=target_entry.revision_row.projection_hash,
            edges=target_entry.edges,
            governed_scopes=target_entry.governed_scopes,
        )
        if persisted_graph is not None and not self._verify_persisted_graph_agrees_with_revision(
            persisted_graph,
            revision,
            predicates,
        ):
            return None

        published_at = _as_utc(target_entry.publication.published_at)
        if published_at is None:
            if fail_on_corrupt_metadata:
                raise ValidationError("published projection published_at is required")
            return None

        persisted = PersistedProjectionRevision(
            revision_id=target_entry.revision_row.id,
            created_at=target_entry.created_at,
            revision=revision,
            edge_ids=tuple(edge_row.id for edge_row in target_entry.edge_rows),
        )
        published = PublishedProjectionRevision(
            persisted=persisted,
            publication_id=target_entry.publication.id,
            rebuild_job_id=target_entry.publication.rebuild_job_id,
            execution_id=self._require_publication_execution_id(target_entry.publication.execution_id),
            published_at=published_at,
            snapshot_sha256=target_entry.publication.snapshot_sha256,
            snapshot_attestation_version=target_entry.publication.snapshot_attestation_version,
        )
        return QualifiedSharedPublication(
            published=published,
            assertion_predicates=target_assertion_predicates,
        )

    def _get_qualified_shared_published_edge_explanation(
        self,
        publication_id: str,
        projection_edge_id: str,
    ) -> QualifiedPublishedEdgeExplanation | None:
        """Authorization-first lookup of one qualified shared published edge and its bitemporal explanation.

        Malformed metadata that prevents establishing shared authority or scope lineage fails closed
        as ``None`` (uniform HTTP 404) so inaccessible publications cannot be distinguished from
        nonexistent publications via HTTP 503.
        """
        self._ensure_coherent_read_snapshot()

        target_row = self._session.execute(
            select(
                RelationshipProjectionPublicationORM,
                RelationshipProjectionRevisionORM,
                RebuildJobORM,
            )
            .join(
                RelationshipProjectionRevisionORM,
                RelationshipProjectionRevisionORM.id == RelationshipProjectionPublicationORM.revision_id,
            )
            .join(
                RebuildJobORM,
                RebuildJobORM.job_id == RelationshipProjectionPublicationORM.rebuild_job_id,
            )
            .where(RelationshipProjectionPublicationORM.id == publication_id)
            .where(RebuildJobORM.status == "succeeded")
        ).first()
        if target_row is None:
            return None
        publication, revision_row, job = target_row
        if not self._publication_has_valid_attestation(publication, job):
            return None

        requested_edge_row = self._session.execute(
            select(RelationshipProjectionEdgeORM)
            .where(RelationshipProjectionEdgeORM.revision_id == revision_row.id)
            .where(RelationshipProjectionEdgeORM.id == projection_edge_id)
        ).scalar_one_or_none()
        if requested_edge_row is None:
            return None

        # Pre-check shared authority for ALL referenced assertions before parsing governed_scopes
        # or performing integrity checks that could otherwise distinguish hidden resources via 503.
        all_assertion_ids = sorted(
            set(
                self._session.execute(
                    select(RelationshipProjectionEdgeORM.assertion_id).where(
                        RelationshipProjectionEdgeORM.revision_id == revision_row.id
                    )
                )
                .scalars()
                .all()
            )
        )
        if not all_assertion_ids:
            return None
        authorized_shared_count = 0
        for chunk in _chunked_ids(all_assertion_ids):
            authorized_shared_count += self._session.execute(
                select(func.count())
                .select_from(AssertionResourceAuthorityORM)
                .where(AssertionResourceAuthorityORM.assertion_id.in_(chunk))
                .where(AssertionResourceAuthorityORM.resource_class == RESOURCE_CLASS_SHARED)
                .where(AssertionResourceAuthorityORM.owner_tenant_id.is_(None))
            ).scalar_one()
        if authorized_shared_count != len(all_assertion_ids):
            return None

        # Fail closed as None (404) if malformed lineage/scope metadata prevents proving authorization.
        qualified = self._qualify_shared_publication(publication_id, fail_on_corrupt_metadata=False)
        if qualified is None:
            return None

        published = qualified.published
        if len(published.persisted.edge_ids) != len(published.persisted.revision.edges):
            raise ValidationError("edge_ids length must match revision.edges")

        edge_match = next(
            (
                edge
                for eid, edge in zip(published.persisted.edge_ids, published.persisted.revision.edges, strict=True)
                if eid == projection_edge_id
            ),
            None,
        )
        if edge_match is None:
            return None

        shared_read_scope = ResourceAuthorityScope.for_platform_shared(
            principal_id="system:shared_publication_disclosure",
            classification_source=f"publication:{publication_id}:edge:{projection_edge_id}",
        )
        authorized_assertion = self._get_as_of_with_authority(
            edge_match.assertion_id,
            known_at=published.persisted.revision.known_at,
            effective_at=published.persisted.revision.effective_at,
            authority_scopes=(shared_read_scope,),
            include_evidence_payloads=True,
        )
        if authorized_assertion is None:
            raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)

        return QualifiedPublishedEdgeExplanation(
            published=published,
            edge=edge_match,
            projection_edge_id=projection_edge_id,
            authorized_assertion=authorized_assertion,
        )

    def _latest_qualified_shared_publication_record(
        self,
        purpose: str,
    ) -> QualifiedSharedPublication | None:
        """Load and qualify the latest succeeded publication for ``purpose``, failing closed if unqualified."""
        self._ensure_coherent_read_snapshot()
        binding = self.latest_published_projection_binding(purpose)
        if binding is None:
            return None
        _rebuild_job_id, _revision_id, publication_id = binding
        qualified = self._qualify_shared_publication(publication_id, fail_on_corrupt_metadata=True)
        if qualified is None:
            raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)
        return qualified

    def _qualified_shared_publication_binding_for_rebuild_job(
        self,
        rebuild_job_id: str,
    ) -> tuple[str, str] | None:
        """Return ``(revision_id, publication_id)`` for ``rebuild_job_id`` only if it qualifies as shared."""
        self._ensure_coherent_read_snapshot()
        binding = self.published_projection_binding_for_rebuild_job(rebuild_job_id)
        if binding is None:
            return None
        revision_id, publication_id = binding
        qualified = self._qualify_shared_publication(publication_id, fail_on_corrupt_metadata=True)
        if qualified is None:
            raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)
        return revision_id, publication_id

    def _latest_qualified_shared_publication_binding(
        self,
        purpose: str,
    ) -> tuple[str, str, str] | None:
        """Return ``(rebuild_job_id, revision_id, publication_id)`` only if latest publication qualifies."""
        self._ensure_coherent_read_snapshot()
        binding = self.latest_published_projection_binding(purpose)
        if binding is None:
            return None
        rebuild_job_id, revision_id, publication_id = binding
        qualified = self._qualify_shared_publication(publication_id, fail_on_corrupt_metadata=True)
        if qualified is None:
            raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)
        return rebuild_job_id, revision_id, publication_id

    def _assertion_predicates_for_qualified_shared_edges(
        self,
        persisted: PersistedProjectionRevision,
    ) -> dict[str, str]:
        """Load verified shared ``assertion_id -> predicate_id`` owners for ``persisted`` edges."""
        assertion_ids = sorted({edge.assertion_id for edge in persisted.revision.edges})
        if not assertion_ids:
            return {}
        assertion_predicates: dict[str, str] = {}
        for chunk in _chunked_ids(assertion_ids):
            rows = (
                self._session.execute(
                    select(RelationshipAssertionORM.id, RelationshipAssertionORM.predicate_id)
                    .join(
                        AssertionResourceAuthorityORM,
                        AssertionResourceAuthorityORM.assertion_id == RelationshipAssertionORM.id,
                    )
                    .where(RelationshipAssertionORM.id.in_(chunk))
                    .where(AssertionResourceAuthorityORM.resource_class == RESOURCE_CLASS_SHARED)
                    .where(AssertionResourceAuthorityORM.owner_tenant_id.is_(None))
                    .order_by(RelationshipAssertionORM.id)
                )
                .tuples()
                .all()
            )
            for assertion_id, predicate_id in rows:
                assertion_predicates[assertion_id] = predicate_id
        if len(assertion_predicates) != len(assertion_ids):
            raise ResourceAuthorityIntegrityError(_AUTHORITY_INTEGRITY_ERROR_DETAIL)
        return assertion_predicates

    def _propose_with_authority(
        self,
        proposal: AssertionProposal,
        ctx: AuthorityContext,
        authority: ResourceAuthorityScope,
        *,
        event_id: str | None = None,
    ) -> tuple[Assertion, AssertionEvent]:
        """Scoped entrypoint delegating to canonical ``_execute_propose``."""
        return self._execute_propose(proposal, ctx, event_id=event_id, authority=authority)

    def _transition_with_authority(
        self,
        request: RepositoryTransitionRequest,
        authority: ResourceAuthorityScope,
    ) -> AssertionEvent:
        """Scoped entrypoint delegating to canonical ``_execute_transition``."""
        return self._execute_transition(request, authority=authority)

    def _register_evidence_with_authority(
        self,
        request: RegisterEvidenceRequest,
        authority: ResourceAuthorityScope,
    ) -> tuple[EvidenceRecord, EvidenceLink]:
        """Scoped entrypoint delegating to canonical ``_execute_register_evidence``."""
        return self._execute_register_evidence(request, authority=authority)

    def _reuse_linked_legacy_evidence(
        self,
        *,
        assertion_id: str,
        legacy_evidence_id: str,
        incoming_evidence: EvidenceRecord,
        polarity: EvidencePolarity,
        authority: ResourceAuthorityScope,
        assertion_binding: AssertionResourceAuthorityORM,
    ) -> tuple[EvidenceRecord, EvidenceLink] | None:
        """Authorize and verify an already-linked historical V1 evidence record under lock."""
        legacy_link = self._find_evidence_link(assertion_id, legacy_evidence_id)
        if legacy_link is None:
            return None
        # Establish evidence authority BEFORE reading any evidence metadata.
        self._require_evidence_authority(legacy_evidence_id, authority, assertion_binding)
        stamp = self._next_assertion_time(assertion_id)
        legacy_candidate = validate_evidence_record(
            cast(EvidenceRecord, replace(incoming_evidence, evidence_id=legacy_evidence_id, recorded_at=stamp))
        )
        self._validate_existing_evidence(
            self._session.get(RelationshipEvidenceORM, legacy_evidence_id),
            legacy_candidate,
        )
        return self._reuse_evidence_link(legacy_link, polarity)

    def _propose_with_evidence_and_authority(
        self,
        request: ScopedIngestProposalRequest,
        authority: ResourceAuthorityScope,
    ) -> tuple[Assertion, AssertionEvent, EvidenceRecord | None, EvidenceLink | None]:
        """Atomically persist/reuse a tenant-private ingestion proposal and compatible evidence."""
        if authority.resource_class != RESOURCE_CLASS_TENANT_PRIVATE:
            raise ResourceAccessDeniedError("Resource access denied")
        authority.require_principal(request.ctx.actor_id)
        validate_authority(request.ctx, "proposer")
        validate_proposal(request.proposal)
        self._ensure_sqlite_enclosing_transaction()

        with self._session.begin_nested():
            legacy_assertion_id = (
                request.legacy_assertion_id
                if request.legacy_assertion_id and request.legacy_assertion_id != request.proposal.assertion_id
                else None
            )
            reused_legacy_assertion = False
            if legacy_assertion_id is not None and self._assertion_exists_id_only(legacy_assertion_id):
                self._require_assertion_authority(legacy_assertion_id, authority, conflict=True)
                existing_row = self._session.get(RelationshipAssertionORM, legacy_assertion_id)
                if existing_row is None:  # pragma: no cover - defensive guard
                    raise ResourceAuthorityConflictError("Resource access denied")
                legacy_proposal = replace(request.proposal, assertion_id=legacy_assertion_id)
                assertion, propose_event = self._existing_proposal(existing_row, legacy_proposal, request.ctx)
                reused_legacy_assertion = True
            else:
                assertion, propose_event = self._execute_propose(
                    request.proposal,
                    request.ctx,
                    event_id=request.event_id,
                    authority=authority,
                )

            self._lock_assertions(assertion.assertion_id)
            assertion_binding = self._require_assertion_authority(assertion.assertion_id, authority)
            if self._current_state(assertion.assertion_id) not in EVIDENCE_LINK_STATES:
                return assertion, propose_event, None, None

            if (
                reused_legacy_assertion
                and request.legacy_evidence_id
                and request.legacy_evidence_id != request.evidence.evidence_id
            ):
                reused_legacy = self._reuse_linked_legacy_evidence(
                    assertion_id=assertion.assertion_id,
                    legacy_evidence_id=request.legacy_evidence_id,
                    incoming_evidence=request.evidence,
                    polarity=request.polarity,
                    authority=authority,
                    assertion_binding=assertion_binding,
                )
                if reused_legacy is not None:
                    existing_evidence, existing_link = reused_legacy
                    return assertion, propose_event, existing_evidence, existing_link

            ev_rec, ev_link = self._execute_register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=assertion.assertion_id,
                    evidence=request.evidence,
                    polarity=request.polarity,
                    ctx=request.ctx,
                    link_id=request.link_id,
                ),
                authority=authority,
            )
            return assertion, propose_event, ev_rec, ev_link

    def _supersede_atomic_with_authority(
        self,
        request: SupersedeAtomicRequest,
        *,
        determination_authority: ResourceAuthorityScope,
        proposal_authority: ResourceAuthorityScope,
    ) -> tuple[Assertion, AssertionEvent, AssertionEvent, AssertionEvent]:
        """Scoped entrypoint delegating to canonical ``_execute_supersede_atomic``."""
        return self._execute_supersede_atomic(
            request,
            determination_authority=determination_authority,
            proposal_authority=proposal_authority,
        )

    def _current_state_with_authority(
        self,
        assertion_id: str,
        authority: ResourceAuthorityScope,
    ) -> LifecycleState:
        """Return latest lifecycle state only after verifying resource authority."""
        self._require_assertion_authority(assertion_id, authority)
        return self._current_state(assertion_id)

    def _max_sequence_with_authority(
        self,
        assertion_id: str,
        authority: ResourceAuthorityScope,
    ) -> int:
        """Return highest event sequence only after verifying resource authority."""
        self._require_assertion_authority(assertion_id, authority)
        return self._max_sequence(assertion_id)

    def current_state(self, assertion_id: str) -> LifecycleState:
        """Return the latest lifecycle state for ``assertion_id``."""
        return self._current_state(assertion_id)

    def max_sequence(self, assertion_id: str) -> int:
        """Return the highest event sequence for ``assertion_id`` (0 if none)."""
        return self._max_sequence(assertion_id)

    def _existing_proposal(
        self,
        row: RelationshipAssertionORM,
        proposal: AssertionProposal,
        ctx: AuthorityContext,
        *,
        exc: IntegrityError | None = None,
        missing_event_suffix: str = "",
    ) -> tuple[Assertion, AssertionEvent]:
        validate_authority(ctx, "proposer")
        domain = _fix_assertion_mapping(row)
        if not proposals_equivalent(domain, proposal):
            _raise_validation(
                f"assertion {proposal.assertion_id} already exists with a different proposition",
                exc,
            )
        events = self._load_events(proposal.assertion_id)
        if not events:
            _raise_validation(
                f"assertion {proposal.assertion_id} missing propose event{missing_event_suffix}",
                exc,
            )
        resolve_state(events)
        if events[0].actor_id != ctx.actor_id:
            error = UnauthorizedTransition("idempotent proposal reuse requires the proposer of record")
            if exc is not None:
                raise error from exc
            raise error
        return domain, events[0]

    def _handle_proposal_integrity_error(
        self,
        exc: IntegrityError,
        proposal: AssertionProposal,
        ctx: AuthorityContext,
        *,
        reuse_existing: bool,
        authority: ResourceAuthorityScope | None,
    ) -> tuple[Assertion, AssertionEvent]:
        """Resolve proposal insert IntegrityError with race-winner authorization before inspection."""
        if authority is not None:
            if not self._assertion_exists_id_only(proposal.assertion_id):
                raise ValidationError(
                    f"assertion proposal violated persistence integrity constraints for {proposal.assertion_id}"
                ) from exc
            self._require_assertion_authority(proposal.assertion_id, authority, conflict=True)
        if not reuse_existing:
            raise ConcurrencyConflict(
                f"concurrent successor proposal insert conflicted for {proposal.assertion_id}"
            ) from exc
        raced = self._session.get(RelationshipAssertionORM, proposal.assertion_id)
        if raced is None:
            if authority is not None:
                raise ResourceAuthorityConflictError("Resource access denied") from exc
            raise ValidationError(f"propose failed for {proposal.assertion_id}: {exc}") from exc
        return self._existing_proposal(
            raced,
            proposal,
            ctx,
            exc=exc,
            missing_event_suffix=" after conflict",
        )

    def _insert_new_proposal(
        self,
        assertion: Assertion,
        event: AssertionEvent,
        proposal: AssertionProposal,
        ctx: AuthorityContext,
        *,
        reuse_existing: bool = True,
        authority: ResourceAuthorityScope | None = None,
        inherited_binding: AssertionResourceAuthorityORM | None = None,
    ) -> tuple[Assertion, AssertionEvent]:
        """Canonical atomic assertion + Proposed event (+ optional authority binding) insert."""
        try:
            with self._session.begin_nested():
                self._session.add(_assertion_orm(assertion))
                self._session.flush()
                self._insert_event_orm(event)
                self._session.flush()
                if authority is not None:
                    self._add_assertion_binding(
                        assertion.assertion_id,
                        authority,
                        inherited_binding=inherited_binding,
                    )
                    self._session.flush()
        except IntegrityError as exc:
            return self._handle_proposal_integrity_error(
                exc,
                proposal,
                ctx,
                reuse_existing=reuse_existing,
                authority=authority,
            )
        return assertion, event

    def _validate_supersede_preconditions(
        self,
        request: SupersedeAtomicRequest,
        pred_state: LifecycleState,
        *,
        authority: ResourceAuthorityScope | None = None,
    ) -> None:
        _validate_supersede_state(request.predecessor_id, pred_state)
        _validate_supersede_ids(request)
        successor_id = request.successor_proposal.assertion_id
        successor_exists = self._assertion_exists_id_only(successor_id)
        # Authorize any existing successor BEFORE scanning its lifecycle stream for cycles.
        if successor_exists and authority is not None:
            self._require_assertion_authority(successor_id, authority, conflict=True)
        assert_no_cycle(
            request.predecessor_id,
            successor_id,
            self._successor_chain_lookup,
        )
        _validate_supersede_sequence(request, self._max_sequence(request.predecessor_id))
        if successor_exists:
            raise ValidationError(f"successor assertion {successor_id} already exists")

    def _lock_assertions(self, *assertion_ids: str) -> None:
        """Lock rows in sorted order for transition and supersession checks.

        PostgreSQL provides the required concurrency guarantees for ``SELECT FOR
        UPDATE``. SQLite ignores the clause; it remains supported for compatible
        local persistence and tests, without equivalent row-level serialization.
        """
        for assertion_id in sorted({item for item in assertion_ids if item}):
            self._session.execute(
                select(RelationshipAssertionORM.id).where(RelationshipAssertionORM.id == assertion_id).with_for_update()
            ).scalar_one_or_none()

    def _lock_supersession_graph(self) -> None:
        """Serialize supersession graph checks for the atomic savepoint.

        PostgreSQL first takes a stable transaction-scoped advisory lock, then
        locks rows in deterministic id order. Successful savepoint release keeps
        the locks through the enclosing transaction; rollback releases them.
        SQLite skips the advisory lock and retains its compatible, single-writer
        test behavior.
        """
        bind = self._session.get_bind()
        if bind.dialect.name == "postgresql":
            self._session.connection().execute(
                select(func.pg_advisory_xact_lock(_SUPERSESSION_LOCK_NAMESPACE, _SUPERSESSION_LOCK_RESOURCE))
            ).scalar_one()
        self._session.execute(
            select(RelationshipAssertionORM.id).order_by(RelationshipAssertionORM.id).with_for_update()
        ).scalars().all()

    def _stream_summary(self, assertion_id: str) -> tuple[LifecycleState, str, datetime]:
        """Resolve one stream into state, proposer of record, and tail time."""
        events = self._load_events(assertion_id)
        if not events:
            raise ValidationError(f"unknown or eventless assertion_id: {assertion_id}")
        return resolve_state(events), events[0].actor_id, events[-1].recorded_at

    def _current_state(self, assertion_id: str) -> LifecycleState:
        return self._stream_summary(assertion_id)[0]

    def _max_sequence(self, assertion_id: str) -> int:
        value = self._session.execute(
            select(func.coalesce(func.max(RelationshipAssertionEventORM.sequence), 0)).where(
                RelationshipAssertionEventORM.assertion_id == assertion_id
            )
        ).scalar_one()
        return int(value)

    def _load_events(self, assertion_id: str) -> list[AssertionEvent]:
        rows = self._session.execute(
            select(RelationshipAssertionEventORM)
            .where(RelationshipAssertionEventORM.assertion_id == assertion_id)
            .order_by(RelationshipAssertionEventORM.sequence)
        ).scalars()
        return [_event_from_orm(row) for row in rows]

    def _insert_event_orm(self, event: AssertionEvent) -> None:
        self._session.add(_event_orm(event))

    def _validate_existing_evidence(
        self,
        row: RelationshipEvidenceORM | None,
        evidence: EvidenceRecord,
        *,
        exc: IntegrityError | None = None,
    ) -> EvidenceRecord:
        if row is None:
            error = ResourceAuthorityConflictError("Resource access denied")
            if exc is not None:
                raise error from exc
            raise error
        domain = _evidence_from_orm(row)
        if _evidence_identity_tuple(domain) != _evidence_identity_tuple(evidence):
            _raise_validation(
                f"evidence {evidence.evidence_id} already exists with different metadata",
                exc,
            )
        return domain

    def _upsert_evidence(
        self,
        evidence: EvidenceRecord,
        *,
        authority: ResourceAuthorityScope | None = None,
        assertion_binding: AssertionResourceAuthorityORM | None = None,
    ) -> EvidenceRecord:
        """Canonical evidence upsert (+ optional atomic authority binding and race-winner auth)."""
        if authority is not None:
            if assertion_binding is None:
                raise ResourceAuthorityIntegrityError("Evidence upsert requires verified assertion authority binding")
            if self._evidence_exists_id_only(evidence.evidence_id):
                self._require_evidence_authority(evidence.evidence_id, authority, assertion_binding)
                return self._validate_existing_evidence(
                    self._session.get(RelationshipEvidenceORM, evidence.evidence_id),
                    evidence,
                )
            try:
                with self._session.begin_nested():
                    self._session.add(_evidence_orm(evidence))
                    self._session.flush()
                    self._add_evidence_binding(evidence.evidence_id, authority)
                    self._session.flush()
            except IntegrityError as exc:
                if not self._evidence_exists_id_only(evidence.evidence_id):
                    raise ValidationError(
                        f"evidence registration violated persistence integrity constraints for {evidence.evidence_id}"
                    ) from exc
                self._require_evidence_authority(evidence.evidence_id, authority, assertion_binding)
                return self._validate_existing_evidence(
                    self._session.get(RelationshipEvidenceORM, evidence.evidence_id),
                    evidence,
                    exc=exc,
                )
            return evidence

        existing = self._session.get(RelationshipEvidenceORM, evidence.evidence_id)
        if existing is not None:
            return self._validate_existing_evidence(existing, evidence)
        self._session.add(_evidence_orm(evidence))
        self._session.flush()
        return evidence

    def _successor_chain_lookup(self, assertion_id: str) -> Sequence[str]:
        rows = self._session.execute(
            select(RelationshipAssertionEventORM.successor_assertion_id).where(
                RelationshipAssertionEventORM.assertion_id == assertion_id,
                RelationshipAssertionEventORM.to_state == "Superseded",
                RelationshipAssertionEventORM.successor_assertion_id.is_not(None),
            )
        ).scalars()
        return [successor for successor in rows if successor is not None]
