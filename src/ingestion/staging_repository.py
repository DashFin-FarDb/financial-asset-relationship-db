"""Dialect-aware SQLite + PostgreSQL repository for ADR 0014 ``airlock_staging_items``.

Strictly upstream of ``grac.v1``:

- Holds ZERO foreign keys into ``relationship_*`` tables.
- Enforces mandatory ``tenant_id`` predicates on every query and mutation.
- Uses ``BEGIN IMMEDIATE`` write serialization and local immutability triggers on
  SQLite, while rejecting PostgreSQL runtime DDL fail-closed (PostgreSQL DDL is
  owned by the profile-scoped ``coordination`` Supabase ledger).
- Promotes ``APPROVED_PENDING_EMIT`` items to ``EMITTED`` via the idempotent
  two-step outbox handoff into ``RelationshipAssertionRepository.propose``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import cast
from uuid import uuid4

from sqlalchemy import func, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session

from src.data.relationship_assertion_repository import RelationshipAssertionRepository
from src.governance.relationship_assertion import (
    Assertion,
    AssertionEvent,
    AssertionProposal,
    AuthorityContext,
)
from src.ingestion.outbox_emitter import (
    AirlockStagingState,
    OutboxAuthorityError,
    OutboxConflictError,
    OutboxEmissionPlan,
    OutboxTransitionError,
    OutboxValidationError,
    compute_envelope_digest,
    derive_deterministic_assertion_id,
    plan_two_step_emission,
    validate_reviewer_separation,
    validate_staging_transition,
    verify_idempotent_delivery,
)
from src.ingestion.staging_models import (
    MAX_ACTOR_ID_LEN,
    MAX_DELIVERY_KEY_LEN,
    MAX_RATIONALE_LEN,
    MAX_STAGING_ID_LEN,
    MAX_TENANT_ID_LEN,
    AirlockAuthorityError,
    AirlockBase,
    AirlockConflictError,
    AirlockNotFoundError,
    AirlockStagingCreate,
    AirlockStagingItem,
    AirlockStagingItemORM,
    AirlockStateTransitionError,
    AirlockValidationError,
    serialize_payload_metadata,
    validate_bounded_str,
)

UTC = timezone.utc
_MAX_KNOWN_AT = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)

__all__ = [
    "AirlockStagingRepository",
]


def _utcnow() -> datetime:
    return datetime.now(tz=UTC)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _require_utc(value: datetime | None, field_name: str) -> datetime:
    normalized = _as_utc(value)
    if normalized is None:
        raise AirlockValidationError(f"{field_name} timestamp is missing")
    return normalized


def _orm_to_item(row: AirlockStagingItemORM) -> AirlockStagingItem:
    return AirlockStagingItem(
        staging_id=row.staging_id,
        tenant_id=row.tenant_id,
        delivery_key=row.delivery_key,
        state=cast(AirlockStagingState, row.state),
        envelope_digest_sha256=row.envelope_digest_sha256,
        raw_packet_sha256=row.raw_packet_sha256,
        source_id=row.source_id,
        actor_id=row.actor_id,
        payload_metadata_json=row.payload_metadata_json,
        created_at=_require_utc(row.created_at, "created_at"),
        updated_at=_require_utc(row.updated_at, "updated_at"),
        reviewer_id=row.reviewer_id,
        decision_rationale=row.decision_rationale,
        emitted_assertion_id=row.emitted_assertion_id,
        emitted_event_id=row.emitted_event_id,
        emitted_at=_as_utc(row.emitted_at),
    )


class AirlockStagingRepository:
    """Dialect-aware repository for ADR 0014 ``airlock_staging_items`` and two-step outbox."""

    def __init__(
        self,
        engine: Engine,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Bind a SQLAlchemy Engine (SQLite or PostgreSQL) and optional UTC clock."""
        self._engine = engine
        self._clock = clock or _utcnow
        self._backend = make_url(str(engine.url)).get_backend_name()

    def _now(self) -> datetime:
        stamp = self._clock()
        if not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None:
            raise AirlockValidationError("repository clock must return a timezone-aware datetime")
        return stamp.astimezone(UTC)

    def ensure_sqlite_schema(self) -> None:
        """Create local SQLite ``airlock_*`` tables and immutability triggers (rejects PostgreSQL)."""
        if self._backend == "postgresql":
            raise RuntimeError("PostgreSQL airlock_* DDL is owned by the profile-scoped coordination Supabase ledger")
        if self._backend != "sqlite":
            raise RuntimeError(f"Unsupported backend for local airlock schema bootstrap: {self._backend}")

        AirlockBase.metadata.create_all(self._engine)
        with self._engine.begin() as conn:
            conn.execute(text("""
                    CREATE TRIGGER IF NOT EXISTS tr_airlock_staging_immutable_envelope
                    BEFORE UPDATE ON airlock_staging_items
                    WHEN
                        NEW.staging_id <> OLD.staging_id
                        OR NEW.tenant_id <> OLD.tenant_id
                        OR NEW.delivery_key <> OLD.delivery_key
                        OR NEW.envelope_digest_sha256 <> OLD.envelope_digest_sha256
                        OR NEW.raw_packet_sha256 <> OLD.raw_packet_sha256
                        OR NEW.source_id <> OLD.source_id
                        OR NEW.actor_id <> OLD.actor_id
                        OR NEW.payload_metadata_json <> OLD.payload_metadata_json
                        OR NEW.created_at <> OLD.created_at
                    BEGIN
                        SELECT RAISE(ABORT, 'airlock_staging_items envelope fields are immutable');
                    END
                    """))
            conn.execute(text("""
                    CREATE TRIGGER IF NOT EXISTS tr_airlock_staging_no_delete
                    BEFORE DELETE ON airlock_staging_items
                    BEGIN
                        SELECT RAISE(ABORT, 'airlock_staging_items rows cannot be deleted');
                    END
                    """))

    @contextmanager
    def _write_session(self) -> Iterator[Session]:
        """Open a write session with SQLite ``BEGIN IMMEDIATE`` serialization."""
        if self._backend == "sqlite":
            with self._engine.connect() as raw_conn:
                conn = raw_conn.execution_options(isolation_level="AUTOCOMMIT")
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                session = Session(bind=conn, autoflush=False, expire_on_commit=False)
                try:
                    yield session
                    session.flush()
                    conn.exec_driver_sql("COMMIT")
                except Exception:
                    session.rollback()
                    try:
                        conn.exec_driver_sql("ROLLBACK")
                    except Exception:  # noqa: S110
                        pass
                    raise
                finally:
                    session.close()
            return

        with Session(self._engine, expire_on_commit=False) as session:
            with session.begin():
                yield session

    @contextmanager
    def _read_session(self) -> Iterator[Session]:
        """Open a read-only SQLAlchemy session."""
        with Session(self._engine, expire_on_commit=False) as session:
            yield session

    def _load_for_update(
        self,
        session: Session,
        *,
        tenant_id: str,
        staging_id: str | None = None,
        delivery_key: str | None = None,
    ) -> AirlockStagingItemORM | None:
        stmt = select(AirlockStagingItemORM).where(AirlockStagingItemORM.tenant_id == tenant_id)
        if staging_id is not None:
            stmt = stmt.where(AirlockStagingItemORM.staging_id == staging_id)
        if delivery_key is not None:
            stmt = stmt.where(AirlockStagingItemORM.delivery_key == delivery_key)
        if self._backend == "postgresql":
            stmt = stmt.with_for_update()
        return session.execute(stmt).scalar_one_or_none()

    def stage_item(self, payload: AirlockStagingCreate) -> AirlockStagingItem:
        """Persist a new staged item or return an existing item on idempotent ``delivery_key`` retry.

        Raises ``AirlockConflictError`` if ``(tenant_id, delivery_key)`` already exists with a
        different ``envelope_digest_sha256``, ``raw_packet_sha256``, or ``actor_id``.
        """
        tenant_id = validate_bounded_str(payload.tenant_id, "tenant_id", MAX_TENANT_ID_LEN)
        delivery_key = validate_bounded_str(payload.delivery_key, "delivery_key", MAX_DELIVERY_KEY_LEN)
        source_id = payload.source_id.strip()
        actor_id = payload.actor_id.strip()
        metadata_json = serialize_payload_metadata(payload.payload_metadata)

        computed_digest = compute_envelope_digest(
            tenant_id=tenant_id,
            delivery_key=delivery_key,
            raw_packet_sha256=payload.raw_packet_sha256,
            source_id=source_id,
            actor_id=actor_id,
            payload_metadata_json=metadata_json,
        )
        if payload.envelope_digest_sha256 is not None and payload.envelope_digest_sha256 != computed_digest:
            raise AirlockConflictError(
                f"supplied envelope_digest_sha256 ({payload.envelope_digest_sha256}) does not match "
                f"canonical envelope digest ({computed_digest})"
            )
        digest = payload.envelope_digest_sha256 or computed_digest

        with self._write_session() as session:
            existing = self._load_for_update(session, tenant_id=tenant_id, delivery_key=delivery_key)
            if existing is not None:
                existing_item = _orm_to_item(existing)
                try:
                    verify_idempotent_delivery(
                        existing_item.to_outbox_envelope(),
                        tenant_id=tenant_id,
                        delivery_key=delivery_key,
                        envelope_digest_sha256=digest,
                        raw_packet_sha256=payload.raw_packet_sha256,
                        actor_id=actor_id,
                    )
                except OutboxConflictError as exc:
                    raise AirlockConflictError(str(exc)) from exc
                return existing_item

            now = self._now()
            row = AirlockStagingItemORM(
                staging_id=(payload.staging_id.strip() if payload.staging_id else str(uuid4())),
                tenant_id=tenant_id,
                delivery_key=delivery_key,
                state=payload.initial_state,
                envelope_digest_sha256=digest,
                raw_packet_sha256=payload.raw_packet_sha256,
                source_id=source_id,
                actor_id=actor_id,
                reviewer_id=None,
                decision_rationale=None,
                payload_metadata_json=metadata_json,
                emitted_assertion_id=None,
                emitted_event_id=None,
                created_at=now,
                updated_at=now,
                emitted_at=None,
            )
            session.add(row)
            session.flush()
            return _orm_to_item(row)

    def escalate_item(
        self,
        *,
        tenant_id: str,
        staging_id: str,
        rationale: str,
    ) -> AirlockStagingItem:
        """Transition a tenant-scoped ``PROPOSED`` staging item to ``ESCALATED``."""
        clean_tenant = validate_bounded_str(tenant_id, "tenant_id", MAX_TENANT_ID_LEN)
        clean_staging_id = validate_bounded_str(staging_id, "staging_id", MAX_STAGING_ID_LEN)
        clean_rationale = validate_bounded_str(rationale, "rationale", MAX_RATIONALE_LEN)

        with self._write_session() as session:
            row = self._load_for_update(session, tenant_id=clean_tenant, staging_id=clean_staging_id)
            if row is None:
                raise AirlockNotFoundError(
                    f"airlock staging item {clean_staging_id!r} not found for tenant {clean_tenant!r}"
                )
            try:
                validate_staging_transition(cast(AirlockStagingState, row.state), "ESCALATED")
            except OutboxTransitionError as exc:
                raise AirlockStateTransitionError(str(exc)) from exc
            row.state = "ESCALATED"
            row.decision_rationale = clean_rationale
            row.updated_at = self._now()
            session.flush()
            return _orm_to_item(row)

    def _apply_reviewer_decision(
        self,
        *,
        tenant_id: str,
        staging_id: str,
        reviewer_id: str,
        rationale: str,
        target_state: AirlockStagingState,
    ) -> AirlockStagingItem:
        clean_tenant = validate_bounded_str(tenant_id, "tenant_id", MAX_TENANT_ID_LEN)
        clean_staging_id = validate_bounded_str(staging_id, "staging_id", MAX_STAGING_ID_LEN)
        clean_reviewer = validate_bounded_str(reviewer_id, "reviewer_id", MAX_ACTOR_ID_LEN)
        clean_rationale = validate_bounded_str(rationale, "rationale", MAX_RATIONALE_LEN)

        with self._write_session() as session:
            row = self._load_for_update(session, tenant_id=clean_tenant, staging_id=clean_staging_id)
            if row is None:
                raise AirlockNotFoundError(
                    f"airlock staging item {clean_staging_id!r} not found for tenant {clean_tenant!r}"
                )
            try:
                validate_reviewer_separation(row.actor_id, clean_reviewer)
            except OutboxAuthorityError as exc:
                raise AirlockAuthorityError(str(exc)) from exc
            try:
                validate_staging_transition(cast(AirlockStagingState, row.state), target_state)
            except OutboxTransitionError as exc:
                raise AirlockStateTransitionError(str(exc)) from exc

            row.state = target_state
            row.reviewer_id = clean_reviewer
            row.decision_rationale = clean_rationale
            row.updated_at = self._now()
            session.flush()
            return _orm_to_item(row)

    def approve_for_emission(
        self,
        *,
        tenant_id: str,
        staging_id: str,
        reviewer_id: str,
        rationale: str,
    ) -> AirlockStagingItem:
        """Approve a staged item for outbox emission (enforcing ``reviewer_id != proposer_id``)."""
        return self._apply_reviewer_decision(
            tenant_id=tenant_id,
            staging_id=staging_id,
            reviewer_id=reviewer_id,
            rationale=rationale,
            target_state="APPROVED_PENDING_EMIT",
        )

    def reject_item(
        self,
        *,
        tenant_id: str,
        staging_id: str,
        reviewer_id: str,
        rationale: str,
    ) -> AirlockStagingItem:
        """Reject a staged item under a reviewer distinct from the proposer."""
        return self._apply_reviewer_decision(
            tenant_id=tenant_id,
            staging_id=staging_id,
            reviewer_id=reviewer_id,
            rationale=rationale,
            target_state="REJECTED",
        )

    def revoke_item(
        self,
        *,
        tenant_id: str,
        staging_id: str,
        reviewer_id: str,
        rationale: str,
    ) -> AirlockStagingItem:
        """Revoke a staged item prior to emission under a reviewer distinct from the proposer."""
        return self._apply_reviewer_decision(
            tenant_id=tenant_id,
            staging_id=staging_id,
            reviewer_id=reviewer_id,
            rationale=rationale,
            target_state="REVOKED_STAGING",
        )

    def supersede_item(
        self,
        *,
        tenant_id: str,
        staging_id: str,
        reviewer_id: str,
        rationale: str,
    ) -> AirlockStagingItem:
        """Mark a staged item superseded prior to emission under a reviewer distinct from the proposer."""
        return self._apply_reviewer_decision(
            tenant_id=tenant_id,
            staging_id=staging_id,
            reviewer_id=reviewer_id,
            rationale=rationale,
            target_state="SUPERSEDED_STAGING",
        )

    def _build_emission_plan(
        self,
        item: AirlockStagingItem,
        *,
        graph_repo: RelationshipAssertionRepository,
        expected_digest_sha256: str | None,
    ) -> OutboxEmissionPlan:
        deterministic_id = derive_deterministic_assertion_id(item.tenant_id, item.delivery_key)
        existing_graph = graph_repo.get_as_of(deterministic_id, known_at=_MAX_KNOWN_AT)
        existing_graph_id = existing_graph.assertion.assertion_id if existing_graph is not None else None
        try:
            return plan_two_step_emission(
                item.to_outbox_envelope(),
                expected_digest_sha256=expected_digest_sha256,
                existing_graph_assertion_id=existing_graph_id,
            )
        except OutboxConflictError as exc:
            raise AirlockConflictError(str(exc)) from exc
        except OutboxAuthorityError as exc:
            raise AirlockAuthorityError(str(exc)) from exc
        except OutboxTransitionError as exc:
            raise AirlockStateTransitionError(str(exc)) from exc
        except OutboxValidationError as exc:
            raise AirlockValidationError(str(exc)) from exc

    def _acknowledge_emitted(
        self,
        *,
        tenant_id: str,
        delivery_key: str,
        expected_digest_sha256: str,
        assertion_id: str,
        event_id: str,
    ) -> AirlockStagingItem:
        with self._write_session() as session:
            row = self._load_for_update(session, tenant_id=tenant_id, delivery_key=delivery_key)
            if row is None:
                raise AirlockNotFoundError(
                    f"airlock staging item for delivery_key={delivery_key!r} disappeared during emission ack"
                )
            if row.envelope_digest_sha256 != expected_digest_sha256:
                raise AirlockConflictError("envelope digest changed before outbox acknowledgement")
            if row.state == "EMITTED":
                if row.emitted_assertion_id != assertion_id:
                    raise AirlockConflictError(
                        f"concurrent emission recorded conflicting assertion_id {row.emitted_assertion_id!r}"
                    )
                return _orm_to_item(row)
            try:
                validate_staging_transition(cast(AirlockStagingState, row.state), "EMITTED")
            except OutboxTransitionError as exc:
                raise AirlockStateTransitionError(str(exc)) from exc

            now = self._now()
            row.state = "EMITTED"
            row.emitted_assertion_id = assertion_id
            row.emitted_event_id = event_id
            row.emitted_at = now
            row.updated_at = now
            session.flush()
            return _orm_to_item(row)

    def emit_approved_to_grac(
        self,
        *,
        tenant_id: str,
        delivery_key: str,
        proposal_builder: Callable[[AirlockStagingItem, str], AssertionProposal],
        proposer_ctx: AuthorityContext,
        graph_repo: RelationshipAssertionRepository,
        expected_digest_sha256: str | None = None,
        on_graph_committed: Callable[[str], None] | None = None,
    ) -> tuple[AirlockStagingItem, Assertion, AssertionEvent]:
        """Execute the idempotent two-step outbox handoff (``APPROVED_PENDING_EMIT -> EMITTED``).

        Step 1 submits (or idempotently verifies on retry) the ``AssertionProposal`` via
        ``RelationshipAssertionRepository.propose`` under the upstream proposer's
        ``AuthorityContext``. Step 2 acknowledges the staging row to ``EMITTED`` only
        after the graph-side effect succeeds.
        """
        clean_tenant = validate_bounded_str(tenant_id, "tenant_id", MAX_TENANT_ID_LEN)
        clean_key = validate_bounded_str(delivery_key, "delivery_key", MAX_DELIVERY_KEY_LEN)

        item = self.get_by_delivery_key(tenant_id=clean_tenant, delivery_key=clean_key)
        if item is None:
            raise AirlockNotFoundError(
                f"airlock staging item for delivery_key={clean_key!r} not found for tenant {clean_tenant!r}"
            )
        if proposer_ctx.actor_id.strip() != item.actor_id:
            raise AirlockAuthorityError(
                f"proposer_ctx.actor_id ({proposer_ctx.actor_id!r}) does not match "
                f"staged upstream actor_id ({item.actor_id!r})"
            )

        plan = self._build_emission_plan(
            item,
            graph_repo=graph_repo,
            expected_digest_sha256=expected_digest_sha256,
        )
        proposal = proposal_builder(item, plan.target_assertion_id)
        if proposal.assertion_id != plan.target_assertion_id:
            raise AirlockValidationError(
                f"proposal_builder returned assertion_id={proposal.assertion_id!r}, "
                f"expected deterministic target {plan.target_assertion_id!r}"
            )

        # Step 1: Commit (or idempotently verify on retry) the graph-side proposal in grac.v1.
        assertion, event = graph_repo.propose(proposal, proposer_ctx)
        if plan.action == "already_emitted":
            return item, assertion, event

        if on_graph_committed is not None:
            on_graph_committed(assertion.assertion_id)

        # Step 2: Acknowledge the staging outbox ONLY after Step 1 succeeds.
        updated_item = self._acknowledge_emitted(
            tenant_id=clean_tenant,
            delivery_key=clean_key,
            expected_digest_sha256=plan.envelope_digest_sha256,
            assertion_id=assertion.assertion_id,
            event_id=event.event_id,
        )
        return updated_item, assertion, event

    def get_item(self, *, tenant_id: str, staging_id: str) -> AirlockStagingItem | None:
        """Fetch a single staging item by ID, strictly scoped to ``tenant_id``."""
        clean_tenant = validate_bounded_str(tenant_id, "tenant_id", MAX_TENANT_ID_LEN)
        clean_staging_id = validate_bounded_str(staging_id, "staging_id", MAX_STAGING_ID_LEN)
        with self._read_session() as session:
            row = session.execute(
                select(AirlockStagingItemORM).where(
                    AirlockStagingItemORM.tenant_id == clean_tenant,
                    AirlockStagingItemORM.staging_id == clean_staging_id,
                )
            ).scalar_one_or_none()
        return _orm_to_item(row) if row is not None else None

    def get_by_delivery_key(self, *, tenant_id: str, delivery_key: str) -> AirlockStagingItem | None:
        """Fetch a single staging item by ``delivery_key``, strictly scoped to ``tenant_id``."""
        clean_tenant = validate_bounded_str(tenant_id, "tenant_id", MAX_TENANT_ID_LEN)
        clean_key = validate_bounded_str(delivery_key, "delivery_key", MAX_DELIVERY_KEY_LEN)
        with self._read_session() as session:
            row = session.execute(
                select(AirlockStagingItemORM).where(
                    AirlockStagingItemORM.tenant_id == clean_tenant,
                    AirlockStagingItemORM.delivery_key == clean_key,
                )
            ).scalar_one_or_none()
        return _orm_to_item(row) if row is not None else None

    def list_items(
        self,
        *,
        tenant_id: str,
        state: AirlockStagingState | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AirlockStagingItem], int]:
        """List tenant-scoped staging items with optional state filter and total count."""
        clean_tenant = validate_bounded_str(tenant_id, "tenant_id", MAX_TENANT_ID_LEN)
        clamped_limit = max(1, min(limit, 200))
        clamped_offset = max(0, offset)

        with self._read_session() as session:
            base_filters = [AirlockStagingItemORM.tenant_id == clean_tenant]
            if state is not None:
                base_filters.append(AirlockStagingItemORM.state == state)

            total = int(
                session.execute(
                    select(func.count()).select_from(AirlockStagingItemORM).where(*base_filters)
                ).scalar_one()
            )
            rows = (
                session.execute(
                    select(AirlockStagingItemORM)
                    .where(*base_filters)
                    .order_by(AirlockStagingItemORM.created_at.desc(), AirlockStagingItemORM.staging_id.asc())
                    .limit(clamped_limit)
                    .offset(clamped_offset)
                )
                .scalars()
                .all()
            )
        return [_orm_to_item(row) for row in rows], total

    def list_pending_emissions(self, *, tenant_id: str, limit: int = 50) -> list[AirlockStagingItem]:
        """Return ``APPROVED_PENDING_EMIT`` items for ``tenant_id`` ordered oldest-first."""
        clean_tenant = validate_bounded_str(tenant_id, "tenant_id", MAX_TENANT_ID_LEN)
        clamped_limit = max(1, min(limit, 200))
        with self._read_session() as session:
            rows = (
                session.execute(
                    select(AirlockStagingItemORM)
                    .where(
                        AirlockStagingItemORM.tenant_id == clean_tenant,
                        AirlockStagingItemORM.state == "APPROVED_PENDING_EMIT",
                    )
                    .order_by(AirlockStagingItemORM.created_at.asc(), AirlockStagingItemORM.staging_id.asc())
                    .limit(clamped_limit)
                )
                .scalars()
                .all()
            )
        return [_orm_to_item(row) for row in rows]
