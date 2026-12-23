"""Standalone ADR 0014 SQLAlchemy ORM and frozen domain models for ``airlock_*`` staging tables.

Strictly isolated upstream of ``grac.v1``:

- Uses a dedicated ``AirlockBase`` declarative registry (never registers tables
  on ``src.data.base.Base``).
- Holds ZERO foreign keys into ``relationship_*`` tables.
- Stores metadata and cryptographic digests only — raw evidence body keys or
  byte payloads are rejected fail-closed.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKeyConstraint, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from src.ingestion.outbox_emitter import (
    AIRLOCK_STAGING_STATES,
    INITIAL_STAGING_STATES,
    AirlockStagingState,
    OutboxAuthorityError,
    OutboxConflictError,
    OutboxEmitterError,
    OutboxEnvelope,
    OutboxTransitionError,
    OutboxValidationError,
    validate_sha256_hex,
)

AIRLOCK_TABLE_NAMES: tuple[str, ...] = ("airlock_staging_items", "airlock_staging_authority")

MAX_STAGING_ID_LEN = 64
MAX_TENANT_ID_LEN = 128
MAX_DELIVERY_KEY_LEN = 128
MAX_SOURCE_ID_LEN = 128
MAX_ACTOR_ID_LEN = 128
MAX_RATIONALE_LEN = 4096
MAX_PAYLOAD_METADATA_JSON_BYTES = 16384
MAX_METADATA_SCALAR_STR_LEN = 512

ALLOWED_PAYLOAD_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "confidence_bp",
        "confidence_method",
        "confidence_status",
        "confidence_type",
        "content_sha256",
        "correlation_id",
        "custody_id",
        "delivery_channel",
        "effective_from",
        "effective_to",
        "entity_candidates_count",
        "issued_at",
        "licensing",
        "media_type",
        "method_id",
        "object_id",
        "observed_at",
        "predicate_id",
        "retention_class",
        "reuse_policy",
        "schema",
        "schema_version",
        "source_ref",
        "subject_id",
        "triage_route",
        "triage_score_bp",
        "vault_ref",
        "visibility",
    }
)

_STAGING_STATES_SQL = ", ".join(f"'{state}'" for state in AIRLOCK_STAGING_STATES)
STAGING_STATE_CHECK = f"state IN ({_STAGING_STATES_SQL})"
SHA256_HEX_CHECK = "length({column}) = 64 AND {column} = lower({column}) AND ltrim({column}, '0123456789abcdef') = ''"
HEX32_CHECK = "length({column}) = 32 AND {column} = lower({column}) AND ltrim({column}, '0123456789abcdef') = ''"
CANONICAL_TID_CHECK = (
    "length(tenant_id) = 36 AND substr(tenant_id, 1, 4) = 'tid_' "
    "AND ltrim(substr(tenant_id, 5), '0123456789abcdef') = ''"
)
REVIEWER_SEPARATION_CHECK = "reviewer_id IS NULL OR reviewer_id <> actor_id"
EMITTED_ASSERTION_CHECK = (
    "(state <> 'EMITTED') OR ("
    "emitted_assertion_id IS NOT NULL "
    "AND length(emitted_assertion_id) = 36 "
    "AND emitted_assertion_id = lower(emitted_assertion_id))"
)

__all__ = [
    "AIRLOCK_STAGING_STATES",
    "AIRLOCK_TABLE_NAMES",
    "ALLOWED_PAYLOAD_METADATA_KEYS",
    "EMITTED_ASSERTION_CHECK",
    "MAX_METADATA_SCALAR_STR_LEN",
    "MAX_PAYLOAD_METADATA_JSON_BYTES",
    "REVIEWER_SEPARATION_CHECK",
    "SHA256_HEX_CHECK",
    "STAGING_STATE_CHECK",
    "AirlockAuthorityError",
    "AirlockBase",
    "AirlockConflictError",
    "AirlockNotFoundError",
    "AirlockStagingAuthorityORM",
    "AirlockStagingCreate",
    "AirlockStagingError",
    "AirlockStagingItem",
    "AirlockStagingItemORM",
    "AirlockStagingState",
    "AirlockStateTransitionError",
    "AirlockValidationError",
    "serialize_payload_metadata",
    "validate_bounded_str",
]


class AirlockBase(DeclarativeBase):
    """Dedicated SQLAlchemy declarative base for ADR 0014 ``airlock_*`` tables."""


class AirlockStagingError(OutboxEmitterError):
    """Base error for ADR 0014 airlock staging persistence and validation."""


class AirlockValidationError(OutboxValidationError, AirlockStagingError):
    """Raised when staging inputs violate schema, size, or zero-body-custody rules."""


class AirlockStateTransitionError(OutboxTransitionError, AirlockStagingError):
    """Raised when a staging state transition is illegal."""


class AirlockAuthorityError(OutboxAuthorityError, AirlockStagingError):
    """Raised when proposer/reviewer separation or actor binding is violated."""


class AirlockConflictError(OutboxConflictError, AirlockStagingError):
    """Raised on conflicting delivery-key replay or digest mismatch."""


class AirlockNotFoundError(LookupError, AirlockStagingError):
    """Raised when a tenant-scoped airlock staging item does not exist."""


class AirlockStagingItemORM(AirlockBase):
    """SQLAlchemy ORM model for durable ``airlock_staging_items`` rows.

    Holds NO foreign keys into ``relationship_*`` tables.
    """

    __tablename__ = "airlock_staging_items"
    __table_args__ = (
        UniqueConstraint("tenant_id", "delivery_key", name="uq_airlock_staging_tenant_delivery_key"),
        CheckConstraint(STAGING_STATE_CHECK, name="ck_airlock_staging_state"),
        CheckConstraint(
            SHA256_HEX_CHECK.format(column="envelope_digest_sha256"),
            name="ck_airlock_staging_envelope_digest_sha256",
        ),
        CheckConstraint(
            SHA256_HEX_CHECK.format(column="raw_packet_sha256"),
            name="ck_airlock_staging_raw_packet_sha256",
        ),
        CheckConstraint(REVIEWER_SEPARATION_CHECK, name="ck_airlock_staging_reviewer_distinct"),
        CheckConstraint(EMITTED_ASSERTION_CHECK, name="ck_airlock_staging_emitted_assertion"),
        Index("ix_airlock_staging_tenant_state_created", "tenant_id", "state", "created_at"),
        Index("ix_airlock_staging_tenant_source", "tenant_id", "source_id"),
        Index("ix_airlock_staging_tenant_emitted_assertion", "tenant_id", "emitted_assertion_id"),
    )

    tenant_id: Mapped[str] = mapped_column(String(MAX_TENANT_ID_LEN), primary_key=True)
    staging_id: Mapped[str] = mapped_column(String(MAX_STAGING_ID_LEN), primary_key=True)
    delivery_key: Mapped[str] = mapped_column(String(MAX_DELIVERY_KEY_LEN), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="PROPOSED")
    envelope_digest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    raw_packet_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_id: Mapped[str] = mapped_column(String(MAX_SOURCE_ID_LEN), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(MAX_ACTOR_ID_LEN), nullable=False)
    reviewer_id: Mapped[str | None] = mapped_column(String(MAX_ACTOR_ID_LEN), nullable=True)
    decision_rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload_metadata_json: Mapped[str] = mapped_column(Text, nullable=False)
    emitted_assertion_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    emitted_event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    emitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AirlockStagingAuthorityORM(AirlockBase):
    """Immutable ownership receipt binding ``(tenant_id, staging_id)`` to T1/T2 authority provenance.

    Written atomically with new ``airlock_staging_items`` rows; never backfilled
    or attached retrospectively to historical rows.
    """

    __tablename__ = "airlock_staging_authority"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "staging_id"],
            ["airlock_staging_items.tenant_id", "airlock_staging_items.staging_id"],
            ondelete="RESTRICT",
            name="fk_airlock_staging_authority_item",
        ),
        UniqueConstraint("tenant_id", "delivery_key", name="uq_airlock_staging_authority_tenant_delivery_key"),
        CheckConstraint(CANONICAL_TID_CHECK, name="ck_airlock_staging_authority_tenant_id"),
        CheckConstraint(
            SHA256_HEX_CHECK.format(column="envelope_digest_sha256"),
            name="ck_airlock_staging_authority_envelope_digest",
        ),
        CheckConstraint(
            HEX32_CHECK.format(column="registry_principal_id"),
            name="ck_airlock_staging_authority_principal_id",
        ),
        CheckConstraint(
            HEX32_CHECK.format(column="grant_id"),
            name="ck_airlock_staging_authority_grant_id",
        ),
        CheckConstraint("custody_sequence >= 1", name="ck_airlock_staging_authority_custody_sequence"),
        CheckConstraint(
            SHA256_HEX_CHECK.format(column="custody_digest"),
            name="ck_airlock_staging_authority_custody_digest",
        ),
    )

    tenant_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    staging_id: Mapped[str] = mapped_column(String(MAX_STAGING_ID_LEN), primary_key=True)
    delivery_key: Mapped[str] = mapped_column(String(MAX_DELIVERY_KEY_LEN), nullable=False)
    envelope_digest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    registry_principal_id: Mapped[str] = mapped_column(String(32), nullable=False)
    grant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    custody_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    custody_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


def validate_bounded_str(value: str, field_name: str, max_len: int) -> str:
    """Validate a required, non-empty, bounded string field."""
    if not isinstance(value, str) or not value.strip():
        raise AirlockValidationError(f"{field_name} must be a non-empty string")
    cleaned = value.strip()
    if len(cleaned) > max_len:
        raise AirlockValidationError(f"{field_name} exceeds maximum length {max_len}")
    return cleaned


def _metadata_scalar_cost(obj: Any) -> int | None:
    """Return compact JSON byte cost for allowed scalar metadata values, or ``None`` if non-scalar."""
    if isinstance(obj, str):
        if len(obj) > MAX_METADATA_SCALAR_STR_LEN:
            raise AirlockValidationError(
                f"payload_metadata string value exceeds maximum length {MAX_METADATA_SCALAR_STR_LEN} "
                "(raw evidence bodies are forbidden)"
            )
        return len(obj.encode("utf-8")) + 2
    if obj is None:
        return 4
    if isinstance(obj, bool):
        return 4 if obj else 5
    if isinstance(obj, (int, float)):
        return len(str(obj))
    return None


def _validate_metadata_only(obj: Any, *, depth: int = 0, budget: list[int] | None = None) -> None:
    """Recursively enforce fail-closed metadata allowlist, bounded scalars, and running size budget."""
    remaining = budget if budget is not None else [MAX_PAYLOAD_METADATA_JSON_BYTES]

    def _consume(cost: int) -> None:
        """Deduct ``cost`` bytes from the remaining metadata size budget."""
        remaining[0] -= cost
        if remaining[0] < 0:
            raise AirlockValidationError(
                f"payload_metadata_json exceeds maximum size of {MAX_PAYLOAD_METADATA_JSON_BYTES} bytes"
            )

    if depth > 4:
        raise AirlockValidationError("payload_metadata nesting depth exceeds maximum allowed (4)")
    if isinstance(obj, (bytes, bytearray, memoryview)):
        raise AirlockValidationError("payload_metadata must not contain raw binary bytes")
    scalar_cost = _metadata_scalar_cost(obj)
    if scalar_cost is not None:
        _consume(scalar_cost)
        return
    if isinstance(obj, Mapping):
        _consume(2)
        for idx, (key, value) in enumerate(obj.items()):
            if not isinstance(key, str):
                raise AirlockValidationError("payload_metadata keys must be strings")
            normalized_key = key.strip().lower()
            if key != normalized_key or normalized_key not in ALLOWED_PAYLOAD_METADATA_KEYS:
                raise AirlockValidationError(
                    f"payload_metadata key {key!r} must be a canonical key in ALLOWED_PAYLOAD_METADATA_KEYS "
                    "(metadata/digests only)"
                )
            _consume(len(key.encode("utf-8")) + 3 + (1 if idx > 0 else 0))
            _validate_metadata_only(value, depth=depth + 1, budget=remaining)
        return
    if isinstance(obj, (list, tuple)):
        _consume(2)
        for idx, item in enumerate(obj):
            if idx > 0:
                _consume(1)
            _validate_metadata_only(item, depth=depth + 1, budget=remaining)
        return
    raise AirlockValidationError(f"payload_metadata contains unsupported value type: {type(obj).__name__}")


def serialize_payload_metadata(metadata: Mapping[str, Any]) -> str:
    """Validate and canonically serialize metadata-only JSON (never raw evidence bodies)."""
    if not isinstance(metadata, Mapping):
        raise AirlockValidationError("payload_metadata must be a mapping")
    _validate_metadata_only(metadata)
    try:
        serialized = json.dumps(
            metadata,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise AirlockValidationError(f"payload_metadata must be JSON-serializable: {exc}") from exc
    if len(serialized.encode("utf-8")) > MAX_PAYLOAD_METADATA_JSON_BYTES:
        raise AirlockValidationError(
            f"payload_metadata_json exceeds maximum size of {MAX_PAYLOAD_METADATA_JSON_BYTES} bytes"
        )
    return serialized


@dataclass(frozen=True, slots=True)
class AirlockStagingCreate:
    """Validated input contract for creating a staged airlock item."""

    tenant_id: str
    delivery_key: str
    raw_packet_sha256: str
    source_id: str
    actor_id: str
    payload_metadata: Mapping[str, Any]
    envelope_digest_sha256: str | None = None
    staging_id: str | None = None
    initial_state: AirlockStagingState = "PROPOSED"

    def __post_init__(self) -> None:
        """Validate and normalize bounded identifiers, SHA-256 digests, initial state, and metadata-only payload."""
        object.__setattr__(self, "tenant_id", validate_bounded_str(self.tenant_id, "tenant_id", MAX_TENANT_ID_LEN))
        object.__setattr__(
            self, "delivery_key", validate_bounded_str(self.delivery_key, "delivery_key", MAX_DELIVERY_KEY_LEN)
        )
        object.__setattr__(self, "source_id", validate_bounded_str(self.source_id, "source_id", MAX_SOURCE_ID_LEN))
        object.__setattr__(self, "actor_id", validate_bounded_str(self.actor_id, "actor_id", MAX_ACTOR_ID_LEN))
        try:
            validate_sha256_hex(self.raw_packet_sha256, "raw_packet_sha256")
            if self.envelope_digest_sha256 is not None:
                validate_sha256_hex(self.envelope_digest_sha256, "envelope_digest_sha256")
        except OutboxValidationError as exc:
            raise AirlockValidationError(str(exc)) from exc
        if self.staging_id is not None:
            object.__setattr__(
                self, "staging_id", validate_bounded_str(self.staging_id, "staging_id", MAX_STAGING_ID_LEN)
            )
        if self.initial_state not in INITIAL_STAGING_STATES:
            raise AirlockValidationError(
                f"initial_state must be one of {sorted(INITIAL_STAGING_STATES)}, got {self.initial_state!r}"
            )
        serialize_payload_metadata(self.payload_metadata)


@dataclass(frozen=True, slots=True)
class AirlockStagingItem:
    """Immutable domain snapshot of one ``airlock_staging_items`` row."""

    staging_id: str
    tenant_id: str
    delivery_key: str
    state: AirlockStagingState
    envelope_digest_sha256: str
    raw_packet_sha256: str
    source_id: str
    actor_id: str
    payload_metadata_json: str
    created_at: datetime
    updated_at: datetime
    reviewer_id: str | None = None
    decision_rationale: str | None = None
    emitted_assertion_id: str | None = None
    emitted_event_id: str | None = None
    emitted_at: datetime | None = None

    @property
    def payload_metadata(self) -> dict[str, Any]:
        """Parse and return the stored metadata-only JSON payload."""
        parsed = json.loads(self.payload_metadata_json)
        return dict(parsed) if isinstance(parsed, Mapping) else {}

    def to_outbox_envelope(self) -> OutboxEnvelope:
        """Convert this staging item into a pure ``OutboxEnvelope`` for state-machine checks."""
        return OutboxEnvelope(
            tenant_id=self.tenant_id,
            delivery_key=self.delivery_key,
            envelope_digest_sha256=self.envelope_digest_sha256,
            raw_packet_sha256=self.raw_packet_sha256,
            source_id=self.source_id,
            actor_id=self.actor_id,
            state=self.state,
            reviewer_id=self.reviewer_id,
            emitted_assertion_id=self.emitted_assertion_id,
        )
