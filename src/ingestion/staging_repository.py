"""Dialect-aware SQLite + PostgreSQL repository for ADR 0014 ``airlock_staging_items``.

Strictly upstream of ``grac.v1``:

- Holds ZERO foreign keys into ``relationship_*`` tables.
- Enforces mandatory ``tenant_id`` predicates on every query and mutation.
- Uses ``BEGIN IMMEDIATE`` write serialization and local immutability triggers on
  SQLite, while rejecting PostgreSQL runtime DDL fail-closed (PostgreSQL DDL is
  owned by the profile-scoped ``coordination`` Supabase ledger).
- Promotes ``APPROVED_PENDING_EMIT`` items to ``EMITTED`` via the idempotent
  two-step outbox handoff into ``ScopedAssertionRepository.propose``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import cast
from uuid import uuid4

from sqlalchemy import func, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.data.resource_authority import (
    RESERVED_TENANT_IDS,
    ResourceAccessDeniedError,
    ResourceAuthorityConflictError,
    ResourceAuthorityScope,
    admitted_operation_boundary,
    normalize_canonical_tenant_id,
    require_verified_authority_scope,
)
from src.data.resource_authority_db_models import RESOURCE_CLASS_TENANT_PRIVATE
from src.data.scoped_assertion_repository import AuthorizedAssertionRead, ScopedAssertionRepository
from src.governance.relationship_assertion import (
    Assertion,
    AssertionEvent,
    AssertionProposal,
    AuthorityContext,
    AuthorityRole,
)
from src.ingestion.outbox_emitter import (
    AirlockStagingState,
    OutboxAuthorityError,
    OutboxConflictError,
    OutboxEmissionPlan,
    OutboxPlanAction,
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
    AirlockStagingAuthorityORM,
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
    "StagingTenantBinding",
]


def _utcnow() -> datetime:
    """Return the current UTC timestamp."""
    return datetime.now(tz=UTC)


def _as_utc(value: datetime | None) -> datetime | None:
    """Normalize an optional datetime to timezone-aware UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _require_utc(value: datetime | None, field_name: str) -> datetime:
    """Normalize a required datetime to UTC or raise ``AirlockValidationError``."""
    normalized = _as_utc(value)
    if normalized is None:
        raise AirlockValidationError(f"{field_name} timestamp is missing")
    return normalized


def _validate_staging_tenant_id(tenant_id: str) -> str:
    """Validate canonical non-reserved ``tenant_id`` matching ``ResourceAuthorityScope`` rules."""
    clean_tenant = validate_bounded_str(tenant_id, "tenant_id", MAX_TENANT_ID_LEN)
    if clean_tenant.lower() in RESERVED_TENANT_IDS:
        raise AirlockValidationError("reserved tenant_id is not permitted")
    try:
        return normalize_canonical_tenant_id(clean_tenant)
    except ResourceAccessDeniedError as exc:
        raise AirlockValidationError("tenant_id must be a valid canonical tenant identifier") from exc


@dataclass(frozen=True, slots=True)
class StagingTenantBinding:
    """Verified permanent T2 tenant authority bound to a staging operation."""

    authority: ResourceAuthorityScope

    def __post_init__(self) -> None:
        """Reject unverified, non-tenant-private, or provenance-incomplete scopes."""
        if (
            not isinstance(self.authority, ResourceAuthorityScope)
            or not self.authority.is_registry_verified
            or self.authority.resource_class != RESOURCE_CLASS_TENANT_PRIVATE
            or self.authority.tenant_id is None
            or not self.authority.registry_principal_id
            or not self.authority.grant_id
            or self.authority.custody_sequence is None
            or self.authority.custody_sequence < 1
            or not self.authority.custody_digest
        ):
            raise AirlockAuthorityError(
                "Staging operations require a T2-verified tenant-private ResourceAuthorityScope"
            )

    @property
    def canonical_tenant_id(self) -> str:
        """Return the canonical T1 tenant_id bound to this verified authority."""
        if self.authority.tenant_id is None:
            raise AirlockAuthorityError("Staging authority lacks canonical tenant_id")
        return self.authority.tenant_id


def _resolve_verified_staging_scope(
    tenant: StagingTenantBinding | ResourceAuthorityScope,
    *,
    reverify: bool = True,
) -> ResourceAuthorityScope:
    """Reject raw string tenant keys and re-authorize against live T1 registry + custody."""
    if isinstance(tenant, StagingTenantBinding):
        scope = tenant.authority
    elif isinstance(tenant, ResourceAuthorityScope):
        scope = StagingTenantBinding(tenant).authority
    else:
        raise AirlockAuthorityError(
            "Raw string tenant_id is not permitted; verified T2 ResourceAuthorityScope required"
        )
    try:
        return require_verified_authority_scope(scope, reverify=reverify)
    except ResourceAccessDeniedError as exc:
        raise AirlockAuthorityError(str(exc)) from exc


def _require_valid_ownership_receipt(
    session: Session,
    row: AirlockStagingItemORM,
    expected_tenant_id: str,
) -> AirlockStagingAuthorityORM:
    """Require an exact matching immutable ownership receipt for ``(tenant_id, staging_id)``."""
    receipt = session.execute(
        select(AirlockStagingAuthorityORM).where(
            AirlockStagingAuthorityORM.tenant_id == expected_tenant_id,
            AirlockStagingAuthorityORM.staging_id == row.staging_id,
        )
    ).scalar_one_or_none()
    if receipt is None:
        raise AirlockAuthorityError("Staging item lacks verified ownership receipt")
    if (
        receipt.tenant_id != row.tenant_id
        or receipt.staging_id != row.staging_id
        or receipt.delivery_key != row.delivery_key
        or receipt.envelope_digest_sha256 != row.envelope_digest_sha256
    ):
        raise AirlockAuthorityError("Staging ownership receipt does not match staging record")
    return receipt


def _check_no_unproven_case_conflict(session: Session, canonical_tenant_id: str) -> None:
    """Reject ambiguous case-folded historical keys colliding with ``canonical_tenant_id``."""
    stored_keys = set(
        session.scalars(
            select(AirlockStagingItemORM.tenant_id)
            .where(func.lower(AirlockStagingItemORM.tenant_id) == canonical_tenant_id)
            .distinct()
        )
    )
    if stored_keys - {canonical_tenant_id}:
        raise AirlockAuthorityError("Ambiguous historical staging tenant binding")


def _orm_to_item(row: AirlockStagingItemORM) -> AirlockStagingItem:
    """Convert an ``AirlockStagingItemORM`` row into an immutable domain snapshot."""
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
        """Read and validate the repository's timezone-aware UTC clock."""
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
            conn.execute(
                text("""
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
                    """)
            )
            conn.execute(
                text("""
                    CREATE TRIGGER IF NOT EXISTS tr_airlock_staging_no_delete
                    BEFORE DELETE ON airlock_staging_items
                    BEGIN
                        SELECT RAISE(ABORT, 'airlock_staging_items rows cannot be deleted');
                    END
                    """)
            )
            conn.execute(
                text("""
                    CREATE TRIGGER IF NOT EXISTS tr_airlock_staging_authority_no_replace
                    BEFORE INSERT ON airlock_staging_authority
                    WHEN EXISTS (
                        SELECT 1 FROM airlock_staging_authority
                        WHERE (tenant_id = NEW.tenant_id AND staging_id = NEW.staging_id)
                           OR (tenant_id = NEW.tenant_id AND delivery_key = NEW.delivery_key)
                    )
                    BEGIN
                        SELECT RAISE(ABORT, 'airlock_staging_authority receipts are immutable');
                    END
                    """)
            )
            conn.execute(
                text("""
                    CREATE TRIGGER IF NOT EXISTS tr_airlock_staging_authority_envelope_match
                    BEFORE INSERT ON airlock_staging_authority
                    WHEN NOT EXISTS (
                        SELECT 1 FROM airlock_staging_items
                        WHERE tenant_id = NEW.tenant_id
                          AND staging_id = NEW.staging_id
                          AND delivery_key = NEW.delivery_key
                          AND envelope_digest_sha256 = NEW.envelope_digest_sha256
                    )
                    BEGIN
                        SELECT RAISE(ABORT, 'airlock_staging_authority receipt must match its staging item envelope');
                    END
                    """)
            )
            conn.execute(
                text("""
                    CREATE TRIGGER IF NOT EXISTS tr_airlock_staging_authority_no_update
                    BEFORE UPDATE ON airlock_staging_authority
                    BEGIN
                        SELECT RAISE(ABORT, 'airlock_staging_authority receipts are immutable');
                    END
                    """)
            )
            conn.execute(
                text("""
                    CREATE TRIGGER IF NOT EXISTS tr_airlock_staging_authority_no_delete
                    BEFORE DELETE ON airlock_staging_authority
                    BEGIN
                        SELECT RAISE(ABORT, 'airlock_staging_authority receipts cannot be deleted');
                    END
                    """)
            )

    @contextmanager
    def _write_session(self) -> Iterator[Session]:
        """Open a write session with SQLite ``BEGIN IMMEDIATE`` serialization and FKs enabled."""
        if self._backend == "sqlite":
            with self._engine.connect() as raw_conn:
                conn = raw_conn.execution_options(isolation_level="AUTOCOMMIT")
                conn.exec_driver_sql("PRAGMA foreign_keys = ON")
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                session = Session(bind=conn, autoflush=False, expire_on_commit=False)
                try:
                    yield session
                    session.flush()
                    conn.exec_driver_sql("COMMIT")
                except Exception:
                    # Roll back the explicit BEGIN IMMEDIATE transaction on the AUTOCOMMIT connection.
                    try:
                        conn.exec_driver_sql("ROLLBACK")
                    except Exception:  # noqa: S110
                        pass
                    raise
                finally:
                    session.close()
            return

        with Session(self._engine, expire_on_commit=False) as session, session.begin():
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
        """Load a single tenant-scoped staging row with a write lock on PostgreSQL."""
        if staging_id is None and delivery_key is None:
            raise AirlockValidationError("_load_for_update requires at least one of staging_id or delivery_key")
        stmt = select(AirlockStagingItemORM).where(AirlockStagingItemORM.tenant_id == tenant_id)
        if staging_id is not None:
            stmt = stmt.where(AirlockStagingItemORM.staging_id == staging_id)
        if delivery_key is not None:
            stmt = stmt.where(AirlockStagingItemORM.delivery_key == delivery_key)
        if self._backend == "postgresql":
            stmt = stmt.with_for_update()
        return session.execute(stmt).scalar_one_or_none()

    def stage_item(
        self,
        payload: AirlockStagingCreate,
        *,
        tenant_binding: StagingTenantBinding | ResourceAuthorityScope | None = None,
    ) -> AirlockStagingItem:
        """Persist a new staged item + immutable ownership receipt atomically, or replay idempotently.

        Requires a T2-verified ``StagingTenantBinding`` or ``ResourceAuthorityScope``.
        Never attaches a receipt retrospectively to a pre-existing historical row.
        """
        if tenant_binding is None:
            raise AirlockAuthorityError("stage_item requires a T2-verified StagingTenantBinding")
        scope = _resolve_verified_staging_scope(tenant_binding, reverify=True)
        tenant_id = _validate_staging_tenant_id(payload.tenant_id)
        if scope.tenant_id != tenant_id:
            raise AirlockAuthorityError("Staging payload tenant does not match authority")
        delivery_key = validate_bounded_str(payload.delivery_key, "delivery_key", MAX_DELIVERY_KEY_LEN)
        source_id = payload.source_id.strip()
        actor_id = payload.actor_id.strip()
        if actor_id != scope.principal_id:
            raise AirlockAuthorityError("Staging payload actor_id does not match verified authority principal")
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

        try:
            with self._write_session() as session:
                _check_no_unproven_case_conflict(session, tenant_id)
                existing = self._load_for_update(session, tenant_id=tenant_id, delivery_key=delivery_key)
                if existing is not None:
                    # Historical row without a receipt MUST fail closed; never attach a receipt retrospectively.
                    _require_valid_ownership_receipt(session, existing, tenant_id)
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
                staging_id = payload.staging_id.strip() if payload.staging_id else str(uuid4())
                row = AirlockStagingItemORM(
                    staging_id=staging_id,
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
                if self._backend == "postgresql":
                    session.execute(
                        text(
                            "SELECT public.fardb_airlock_stage_item_v1("
                            ":tenant_id, :staging_id, :delivery_key, :state, "
                            ":envelope_digest_sha256, :raw_packet_sha256, :source_id, :actor_id, "
                            ":payload_metadata_json, :created_at, :updated_at, "
                            ":registry_principal_id, :grant_id, :custody_sequence, :custody_digest)"
                        ),
                        {
                            "tenant_id": tenant_id,
                            "staging_id": staging_id,
                            "delivery_key": delivery_key,
                            "state": payload.initial_state,
                            "envelope_digest_sha256": digest,
                            "raw_packet_sha256": payload.raw_packet_sha256,
                            "source_id": source_id,
                            "actor_id": actor_id,
                            "payload_metadata_json": metadata_json,
                            "created_at": now,
                            "updated_at": now,
                            "registry_principal_id": str(scope.registry_principal_id),
                            "grant_id": str(scope.grant_id),
                            "custody_sequence": int(scope.custody_sequence or 0),
                            "custody_digest": str(scope.custody_digest),
                        },
                    )
                    return _orm_to_item(row)
                receipt = AirlockStagingAuthorityORM(
                    tenant_id=tenant_id,
                    staging_id=staging_id,
                    delivery_key=delivery_key,
                    envelope_digest_sha256=digest,
                    registry_principal_id=str(scope.registry_principal_id),
                    grant_id=str(scope.grant_id),
                    custody_sequence=int(scope.custody_sequence or 0),
                    custody_digest=str(scope.custody_digest),
                    created_at=now,
                )
                session.add(row)
                session.flush()
                session.add(receipt)
                session.flush()
                return _orm_to_item(row)
        except IntegrityError as exc:
            # Handle concurrent first-delivery insert races (e.g., PostgreSQL) and same-tenant staging_id collisions.
            raced_item = self.get_by_delivery_key(tenant_id=tenant_binding, delivery_key=delivery_key)
            if raced_item is not None:
                try:
                    verify_idempotent_delivery(
                        raced_item.to_outbox_envelope(),
                        tenant_id=tenant_id,
                        delivery_key=delivery_key,
                        envelope_digest_sha256=digest,
                        raw_packet_sha256=payload.raw_packet_sha256,
                        actor_id=actor_id,
                    )
                except OutboxConflictError as conflict_exc:
                    raise AirlockConflictError(str(conflict_exc)) from exc
                return raced_item
            raise AirlockConflictError(
                f"staging conflict for tenant_id={tenant_id!r}, delivery_key={delivery_key!r}"
            ) from exc

    def escalate_item(
        self,
        *,
        tenant_id: StagingTenantBinding | ResourceAuthorityScope,
        staging_id: str,
        rationale: str,
    ) -> AirlockStagingItem:
        """Transition a tenant-scoped ``PROPOSED`` staging item to ``ESCALATED``."""
        scope = _resolve_verified_staging_scope(tenant_id, reverify=True)
        clean_tenant = str(scope.tenant_id)
        clean_staging_id = validate_bounded_str(staging_id, "staging_id", MAX_STAGING_ID_LEN)
        clean_rationale = validate_bounded_str(rationale, "rationale", MAX_RATIONALE_LEN)

        with self._write_session() as session:
            _check_no_unproven_case_conflict(session, clean_tenant)
            row = self._load_for_update(session, tenant_id=clean_tenant, staging_id=clean_staging_id)
            if row is None:
                raise AirlockNotFoundError(
                    f"airlock staging item {clean_staging_id!r} not found for tenant {clean_tenant!r}"
                )
            _require_valid_ownership_receipt(session, row, clean_tenant)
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
        tenant_id: StagingTenantBinding | ResourceAuthorityScope,
        staging_id: str,
        reviewer_ctx: AuthorityContext,
        required_roles: frozenset[AuthorityRole],
        rationale: str,
        target_state: AirlockStagingState,
    ) -> AirlockStagingItem:
        """Apply an authorized reviewer state transition bound to ``reviewer_ctx``."""
        scope = _resolve_verified_staging_scope(tenant_id, reverify=True)
        clean_tenant = str(scope.tenant_id)
        if not isinstance(reviewer_ctx, AuthorityContext):
            raise AirlockAuthorityError("reviewer_ctx must be an AuthorityContext")
        if reviewer_ctx.roles.isdisjoint(required_roles):
            raise AirlockAuthorityError(
                f"reviewer_ctx lacks required role {sorted(required_roles)} for transition to {target_state}"
            )
        clean_staging_id = validate_bounded_str(staging_id, "staging_id", MAX_STAGING_ID_LEN)
        clean_reviewer = validate_bounded_str(reviewer_ctx.actor_id, "reviewer_ctx.actor_id", MAX_ACTOR_ID_LEN)
        if clean_reviewer != scope.principal_id:
            raise AirlockAuthorityError("reviewer_ctx.actor_id does not match verified authority principal")
        clean_rationale = validate_bounded_str(rationale, "rationale", MAX_RATIONALE_LEN)

        with self._write_session() as session:
            _check_no_unproven_case_conflict(session, clean_tenant)
            row = self._load_for_update(session, tenant_id=clean_tenant, staging_id=clean_staging_id)
            if row is None:
                raise AirlockNotFoundError(
                    f"airlock staging item {clean_staging_id!r} not found for tenant {clean_tenant!r}"
                )
            _require_valid_ownership_receipt(session, row, clean_tenant)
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
        tenant_id: StagingTenantBinding | ResourceAuthorityScope,
        staging_id: str,
        reviewer_ctx: AuthorityContext,
        rationale: str,
    ) -> AirlockStagingItem:
        """Approve a staged item for outbox emission (enforcing reviewer role and separation)."""
        return self._apply_reviewer_decision(
            tenant_id=tenant_id,
            staging_id=staging_id,
            reviewer_ctx=reviewer_ctx,
            required_roles=frozenset({"acceptor"}),
            rationale=rationale,
            target_state="APPROVED_PENDING_EMIT",
        )

    def reject_item(
        self,
        *,
        tenant_id: StagingTenantBinding | ResourceAuthorityScope,
        staging_id: str,
        reviewer_ctx: AuthorityContext,
        rationale: str,
    ) -> AirlockStagingItem:
        """Reject a staged item under an authorized reviewer distinct from the proposer."""
        return self._apply_reviewer_decision(
            tenant_id=tenant_id,
            staging_id=staging_id,
            reviewer_ctx=reviewer_ctx,
            required_roles=frozenset({"acceptor"}),
            rationale=rationale,
            target_state="REJECTED",
        )

    def revoke_item(
        self,
        *,
        tenant_id: StagingTenantBinding | ResourceAuthorityScope,
        staging_id: str,
        reviewer_ctx: AuthorityContext,
        rationale: str,
    ) -> AirlockStagingItem:
        """Revoke a staged item prior to emission under an authorized reviewer distinct from the proposer."""
        return self._apply_reviewer_decision(
            tenant_id=tenant_id,
            staging_id=staging_id,
            reviewer_ctx=reviewer_ctx,
            required_roles=frozenset({"acceptor", "retractor"}),
            rationale=rationale,
            target_state="REVOKED_STAGING",
        )

    def supersede_item(
        self,
        *,
        tenant_id: StagingTenantBinding | ResourceAuthorityScope,
        staging_id: str,
        reviewer_ctx: AuthorityContext,
        rationale: str,
    ) -> AirlockStagingItem:
        """Mark a staged item superseded prior to emission under an authorized reviewer distinct from proposer."""
        return self._apply_reviewer_decision(
            tenant_id=tenant_id,
            staging_id=staging_id,
            reviewer_ctx=reviewer_ctx,
            required_roles=frozenset({"acceptor"}),
            rationale=rationale,
            target_state="SUPERSEDED_STAGING",
        )

    def _build_emission_plan(
        self,
        item: AirlockStagingItem,
        *,
        graph_repo: ScopedAssertionRepository,
        expected_digest_sha256: str | None,
    ) -> tuple[OutboxEmissionPlan, AuthorizedAssertionRead | None]:
        """Compute the two-step emission plan together with any authorized existing graph assertion."""
        deterministic_id = derive_deterministic_assertion_id(item.tenant_id, item.delivery_key)
        existing_read = graph_repo.get_as_of(
            deterministic_id,
            known_at=_MAX_KNOWN_AT,
            include_evidence_payloads=False,
        )
        existing_graph_id = existing_read.as_of.assertion.assertion_id if existing_read is not None else None
        try:
            plan = plan_two_step_emission(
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
        return plan, existing_read

    @staticmethod
    def _verify_proposition_match(existing: Assertion, expected: AssertionProposal) -> None:
        """Verify an existing graph assertion matches the staged item's expected proposition."""
        mismatches: list[str] = []
        for attr in (
            "assertion_id",
            "predicate_id",
            "subject_id",
            "object_id",
            "method_id",
            "proposition",
            "confidence_status",
            "confidence_bp",
            "confidence_type",
            "confidence_method",
        ):
            if getattr(existing, attr) != getattr(expected, attr):
                mismatches.append(attr)
        if _as_utc(existing.effective_from) != _as_utc(expected.effective_from):
            mismatches.append("effective_from")
        if _as_utc(existing.effective_to) != _as_utc(expected.effective_to):
            mismatches.append("effective_to")
        if mismatches:
            raise AirlockConflictError(
                f"existing graph assertion {existing.assertion_id!r} proposition mismatch on {mismatches}"
            )

    @staticmethod
    def _existing_graph_effect(
        existing_read: AuthorizedAssertionRead | None,
        *,
        item: AirlockStagingItem,
        target_assertion_id: str,
        expected_owner_tenant_id: str,
        expected_proposal: AssertionProposal | None = None,
        require_emitted_event_id: bool = False,
    ) -> tuple[Assertion, AssertionEvent]:
        """Verify ownership, initial event identity, actor, delivery identity, and proposition."""
        if existing_read is None or not existing_read.as_of.events:
            raise AirlockConflictError(
                f"unable to verify authorized existing graph assertion for delivery_key={item.delivery_key!r}"
            )
        if (
            existing_read.resource_class != RESOURCE_CLASS_TENANT_PRIVATE
            or existing_read.owner_tenant_id != expected_owner_tenant_id
        ):
            raise AirlockAuthorityError("existing graph assertion lacks matching tenant-private authority")
        if existing_read.as_of.assertion.assertion_id != target_assertion_id:
            raise AirlockConflictError(
                f"existing graph assertion identity does not match delivery target "
                f"for delivery_key={item.delivery_key!r}"
            )
        propose_event = existing_read.as_of.events[0]
        if propose_event.sequence != 1 or propose_event.to_state != "Proposed" or not propose_event.event_id:
            raise AirlockConflictError(
                f"existing graph assertion initial event is invalid for delivery_key={item.delivery_key!r}"
            )
        if require_emitted_event_id and (not item.emitted_event_id or propose_event.event_id != item.emitted_event_id):
            raise AirlockConflictError(
                f"existing graph initial event identity conflicts with acknowledged staging record for "
                f"delivery_key={item.delivery_key!r}"
            )
        if propose_event.actor_id != item.actor_id:
            raise AirlockAuthorityError(
                f"existing graph assertion actor_id ({propose_event.actor_id!r}) does not match "
                f"staged upstream actor_id ({item.actor_id!r})"
            )
        if expected_proposal is not None:
            AirlockStagingRepository._verify_proposition_match(existing_read.as_of.assertion, expected_proposal)
        return existing_read.as_of.assertion, propose_event

    @staticmethod
    def _validate_emit_inputs(
        *,
        tenant_id: StagingTenantBinding | ResourceAuthorityScope,
        delivery_key: str,
        proposer_ctx: AuthorityContext,
        graph_repo: ScopedAssertionRepository,
        commit_graph: Callable[[], None],
    ) -> tuple[ResourceAuthorityScope, str, str]:
        """Validate scoped graph repository, commit callable, T2 authority scope, and principal binding."""
        if not isinstance(graph_repo, ScopedAssertionRepository):
            raise TypeError("emit_approved_to_grac_with_outcome requires a verified ScopedAssertionRepository")
        if not callable(commit_graph):
            raise AirlockValidationError(
                "commit_graph callable is required to enforce durable graph commit before outbox acknowledgement"
            )
        scope = _resolve_verified_staging_scope(tenant_id, reverify=False)
        clean_tenant = str(scope.tenant_id)
        clean_key = validate_bounded_str(delivery_key, "delivery_key", MAX_DELIVERY_KEY_LEN)

        authority = graph_repo.authority
        if (
            authority.resource_class != RESOURCE_CLASS_TENANT_PRIVATE
            or authority.tenant_id != clean_tenant
            or authority.registry_principal_id != scope.registry_principal_id
            or authority.grant_id != scope.grant_id
        ):
            raise AirlockAuthorityError("graph repository authority scope does not match staging authority")
        if authority.principal_id != proposer_ctx.actor_id.strip():
            raise AirlockAuthorityError("graph repository authority principal does not match proposer_ctx")
        return authority, clean_tenant, clean_key

    @staticmethod
    def _build_target_proposal(
        proposal_builder: Callable[[AirlockStagingItem, str], AssertionProposal],
        item: AirlockStagingItem,
        target_assertion_id: str,
    ) -> AssertionProposal:
        """Build a proposal via ``proposal_builder`` and verify its deterministic target assertion ID."""
        proposal = proposal_builder(item, target_assertion_id)
        if proposal.assertion_id != target_assertion_id:
            raise AirlockValidationError(
                f"proposal_builder returned assertion_id={proposal.assertion_id!r}, "
                f"expected deterministic target {target_assertion_id!r}"
            )
        return proposal

    def emit_approved_to_grac_with_outcome(
        self,
        *,
        tenant_id: StagingTenantBinding | ResourceAuthorityScope,
        delivery_key: str,
        proposal_builder: Callable[[AirlockStagingItem, str], AssertionProposal],
        proposer_ctx: AuthorityContext,
        graph_repo: ScopedAssertionRepository,
        commit_graph: Callable[[], None],
        expected_digest_sha256: str | None = None,
        on_graph_committed: Callable[[str], None] | None = None,
    ) -> tuple[AirlockStagingItem, Assertion, AssertionEvent, OutboxPlanAction]:
        """Execute the idempotent two-step outbox handoff and return the locked ``OutboxPlanAction``.

        Holds the staging row write lock across Step 1 (graph proposal + mandatory durable
        ``commit_graph()``) and Step 2 (staging ``EMITTED`` commit) within one T2 bounded
        operation-admission boundary so concurrent reviewer cancellations cannot race with
        emission and staging is never acknowledged before the graph transaction commits durably.
        """
        authority, clean_tenant, clean_key = self._validate_emit_inputs(
            tenant_id=tenant_id,
            delivery_key=delivery_key,
            proposer_ctx=proposer_ctx,
            graph_repo=graph_repo,
            commit_graph=commit_graph,
        )

        try:
            admission_cm = admitted_operation_boundary(authority, operation="propose")
            admission_cm.__enter__()
        except ResourceAccessDeniedError as exc:
            raise AirlockAuthorityError(str(exc)) from exc

        try:
            with self._write_session() as session:
                _check_no_unproven_case_conflict(session, clean_tenant)
                row = self._load_for_update(session, tenant_id=clean_tenant, delivery_key=clean_key)
                if row is None:
                    raise AirlockNotFoundError(
                        f"airlock staging item for delivery_key={clean_key!r} not found for tenant {clean_tenant!r}"
                    )
                _require_valid_ownership_receipt(session, row, clean_tenant)
                item = _orm_to_item(row)
                if proposer_ctx.actor_id.strip() != item.actor_id:
                    raise AirlockAuthorityError(
                        f"proposer_ctx.actor_id ({proposer_ctx.actor_id!r}) does not match "
                        f"staged upstream actor_id ({item.actor_id!r})"
                    )

                plan, existing_read = self._build_emission_plan(
                    item,
                    graph_repo=graph_repo,
                    expected_digest_sha256=expected_digest_sha256,
                )
                proposal = self._build_target_proposal(proposal_builder, item, plan.target_assertion_id)

                if plan.action == "already_emitted":
                    assertion, event = self._existing_graph_effect(
                        existing_read,
                        item=item,
                        target_assertion_id=plan.target_assertion_id,
                        expected_owner_tenant_id=clean_tenant,
                        expected_proposal=proposal,
                        require_emitted_event_id=True,
                    )
                    return item, assertion, event, plan.action

                if plan.action == "idempotent_ack":
                    # Crash recovery: verify ownership, event identity, actor, proposition, and durable commit.
                    assertion, event = self._existing_graph_effect(
                        existing_read,
                        item=item,
                        target_assertion_id=plan.target_assertion_id,
                        expected_owner_tenant_id=clean_tenant,
                        expected_proposal=proposal,
                        require_emitted_event_id=False,
                    )
                    commit_graph()
                else:
                    # Step 1: Propose + bind authority and DURABLY commit in grac.v1.
                    try:
                        assertion, event = graph_repo.propose(proposal, proposer_ctx)
                    except ResourceAuthorityConflictError as exc:
                        raise AirlockConflictError(
                            "graph target assertion conflicts with existing resource authority"
                        ) from exc
                    except ResourceAccessDeniedError as exc:
                        raise AirlockAuthorityError("resource access denied") from exc
                    commit_graph()

                if on_graph_committed is not None:
                    on_graph_committed(assertion.assertion_id)

                # Step 2: Acknowledge the staging outbox ONLY after Step 1 is durably committed.
                now = self._now()
                row.state = "EMITTED"
                row.emitted_assertion_id = assertion.assertion_id
                row.emitted_event_id = event.event_id
                row.emitted_at = now
                row.updated_at = now
                session.flush()
                return _orm_to_item(row), assertion, event, plan.action
        finally:
            admission_cm.__exit__(None, None, None)

    def emit_approved_to_grac(
        self,
        *,
        tenant_id: StagingTenantBinding | ResourceAuthorityScope,
        delivery_key: str,
        proposal_builder: Callable[[AirlockStagingItem, str], AssertionProposal],
        proposer_ctx: AuthorityContext,
        graph_repo: ScopedAssertionRepository,
        commit_graph: Callable[[], None],
        expected_digest_sha256: str | None = None,
        on_graph_committed: Callable[[str], None] | None = None,
    ) -> tuple[AirlockStagingItem, Assertion, AssertionEvent]:
        """Execute the idempotent two-step outbox handoff (``APPROVED_PENDING_EMIT -> EMITTED``)."""
        item, assertion, event, _action = self.emit_approved_to_grac_with_outcome(
            tenant_id=tenant_id,
            delivery_key=delivery_key,
            proposal_builder=proposal_builder,
            proposer_ctx=proposer_ctx,
            graph_repo=graph_repo,
            commit_graph=commit_graph,
            expected_digest_sha256=expected_digest_sha256,
            on_graph_committed=on_graph_committed,
        )
        return item, assertion, event

    def get_item(
        self,
        *,
        tenant_id: StagingTenantBinding | ResourceAuthorityScope,
        staging_id: str,
    ) -> AirlockStagingItem | None:
        """Fetch a single receipt-verified staging item by ID, strictly scoped to ``tenant_id``."""
        scope = _resolve_verified_staging_scope(tenant_id, reverify=True)
        clean_tenant = str(scope.tenant_id)
        clean_staging_id = validate_bounded_str(staging_id, "staging_id", MAX_STAGING_ID_LEN)
        with self._read_session() as session:
            _check_no_unproven_case_conflict(session, clean_tenant)
            row = session.execute(
                select(AirlockStagingItemORM)
                .join(
                    AirlockStagingAuthorityORM,
                    (AirlockStagingAuthorityORM.tenant_id == AirlockStagingItemORM.tenant_id)
                    & (AirlockStagingAuthorityORM.staging_id == AirlockStagingItemORM.staging_id)
                    & (AirlockStagingAuthorityORM.delivery_key == AirlockStagingItemORM.delivery_key)
                    & (
                        AirlockStagingAuthorityORM.envelope_digest_sha256
                        == AirlockStagingItemORM.envelope_digest_sha256
                    ),
                )
                .where(
                    AirlockStagingItemORM.tenant_id == clean_tenant,
                    AirlockStagingItemORM.staging_id == clean_staging_id,
                )
            ).scalar_one_or_none()
        return _orm_to_item(row) if row is not None else None

    def get_by_delivery_key(
        self,
        *,
        tenant_id: StagingTenantBinding | ResourceAuthorityScope,
        delivery_key: str,
    ) -> AirlockStagingItem | None:
        """Fetch a single receipt-verified staging item by ``delivery_key``, strictly scoped to ``tenant_id``."""
        scope = _resolve_verified_staging_scope(tenant_id, reverify=True)
        clean_tenant = str(scope.tenant_id)
        clean_key = validate_bounded_str(delivery_key, "delivery_key", MAX_DELIVERY_KEY_LEN)
        with self._read_session() as session:
            _check_no_unproven_case_conflict(session, clean_tenant)
            row = session.execute(
                select(AirlockStagingItemORM)
                .join(
                    AirlockStagingAuthorityORM,
                    (AirlockStagingAuthorityORM.tenant_id == AirlockStagingItemORM.tenant_id)
                    & (AirlockStagingAuthorityORM.staging_id == AirlockStagingItemORM.staging_id)
                    & (AirlockStagingAuthorityORM.delivery_key == AirlockStagingItemORM.delivery_key)
                    & (
                        AirlockStagingAuthorityORM.envelope_digest_sha256
                        == AirlockStagingItemORM.envelope_digest_sha256
                    ),
                )
                .where(
                    AirlockStagingItemORM.tenant_id == clean_tenant,
                    AirlockStagingItemORM.delivery_key == clean_key,
                )
            ).scalar_one_or_none()
        return _orm_to_item(row) if row is not None else None

    def list_items(
        self,
        *,
        tenant_id: StagingTenantBinding | ResourceAuthorityScope,
        state: AirlockStagingState | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AirlockStagingItem], int]:
        """List receipt-verified tenant-scoped staging items with optional state filter and total count."""
        scope = _resolve_verified_staging_scope(tenant_id, reverify=True)
        clean_tenant = str(scope.tenant_id)
        clamped_limit = max(1, min(limit, 200))
        clamped_offset = max(0, offset)

        with self._read_session() as session:
            _check_no_unproven_case_conflict(session, clean_tenant)
            join_cond = (
                (AirlockStagingAuthorityORM.tenant_id == AirlockStagingItemORM.tenant_id)
                & (AirlockStagingAuthorityORM.staging_id == AirlockStagingItemORM.staging_id)
                & (AirlockStagingAuthorityORM.delivery_key == AirlockStagingItemORM.delivery_key)
                & (AirlockStagingAuthorityORM.envelope_digest_sha256 == AirlockStagingItemORM.envelope_digest_sha256)
            )
            base_filters = [AirlockStagingItemORM.tenant_id == clean_tenant]
            if state is not None:
                base_filters.append(AirlockStagingItemORM.state == state)

            total = int(
                session.execute(
                    select(func.count())
                    .select_from(AirlockStagingItemORM)
                    .join(AirlockStagingAuthorityORM, join_cond)
                    .where(*base_filters)
                ).scalar_one()
            )
            rows = (
                session.execute(
                    select(AirlockStagingItemORM)
                    .join(AirlockStagingAuthorityORM, join_cond)
                    .where(*base_filters)
                    .order_by(AirlockStagingItemORM.created_at.desc(), AirlockStagingItemORM.staging_id.asc())
                    .limit(clamped_limit)
                    .offset(clamped_offset)
                )
                .scalars()
                .all()
            )
        return [_orm_to_item(row) for row in rows], total

    def list_pending_emissions(
        self,
        *,
        tenant_id: StagingTenantBinding | ResourceAuthorityScope,
        limit: int = 50,
    ) -> list[AirlockStagingItem]:
        """Return receipt-verified ``APPROVED_PENDING_EMIT`` items for ``tenant_id`` ordered oldest-first."""
        scope = _resolve_verified_staging_scope(tenant_id, reverify=True)
        clean_tenant = str(scope.tenant_id)
        clamped_limit = max(1, min(limit, 200))
        with self._read_session() as session:
            _check_no_unproven_case_conflict(session, clean_tenant)
            rows = (
                session.execute(
                    select(AirlockStagingItemORM)
                    .join(
                        AirlockStagingAuthorityORM,
                        (AirlockStagingAuthorityORM.tenant_id == AirlockStagingItemORM.tenant_id)
                        & (AirlockStagingAuthorityORM.staging_id == AirlockStagingItemORM.staging_id)
                        & (AirlockStagingAuthorityORM.delivery_key == AirlockStagingItemORM.delivery_key)
                        & (
                            AirlockStagingAuthorityORM.envelope_digest_sha256
                            == AirlockStagingItemORM.envelope_digest_sha256
                        ),
                    )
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
