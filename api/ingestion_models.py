"""Strict Pydantic v2 request/response models for GRAC Ingestion Airlock API endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing_extensions import Self

from src.governance.relationship_assertion import LifecycleState
from src.ingestion.outbox_emitter import AirlockStagingState


class IngestionItemResponse(BaseModel):
    """Per-packet / per-record GRAC Ingestion Airlock outcome."""

    model_config = ConfigDict(extra="forbid")

    outcome: Literal["proposed", "idempotent_reuse", "dry_run_valid", "quarantined"]
    raw_packet_sha256: str
    assertion_id: str | None = None
    evidence_id: str | None = None
    subject_id: str | None = None
    object_id: str | None = None
    predicate_id: str | None = None
    confidence_bp: int | None = None
    confidence_method: str | None = None
    quarantine_receipt_id: str | None = None
    quarantine_reason: str | None = None
    header_repairs: list[str] = Field(default_factory=list)


class IngestionBatchResponse(BaseModel):
    """Aggregate report returned by REST batch, NDJSON stream, and signed webhook ingestion."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    transport: str
    total_count: int = Field(ge=0)
    proposed_count: int = Field(ge=0)
    idempotent_reuse_count: int = Field(ge=0)
    dry_run_valid_count: int = Field(ge=0)
    quarantined_count: int = Field(ge=0)
    items: list[IngestionItemResponse]


class QuarantineCandidateResponse(BaseModel):
    """Sanitized candidate entity score in an operator quarantine view."""

    model_config = ConfigDict(extra="forbid")

    entity_id: str
    score_bp: int
    tier: int


class QuarantineReceiptResponse(BaseModel):
    """Digest-only quarantine receipt (never exposes raw untrusted payload bytes)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str
    receipt_id: str
    sequence: int
    recorded_at_utc: str
    source_id: str
    transport: str
    raw_packet_sha256: str
    reason_code: str
    diagnostics: list[str]
    candidates: list[QuarantineCandidateResponse]
    prev_receipt_sha256: str
    receipt_sha256: str


class QuarantineInspectionResponse(BaseModel):
    """Operator quarantine inspection payload with live hash-chain integrity verification."""

    model_config = ConfigDict(extra="forbid")

    chain_valid: bool
    verified_receipt_count: int
    verification_error: str | None = None
    head_sha256: str
    total_sequence: int
    receipts: list[QuarantineReceiptResponse]


class AirlockStageItemRequest(BaseModel):
    """Request body for staging an item in the ADR 0014 airlock outbox."""

    model_config = ConfigDict(extra="forbid")

    delivery_key: str = Field(min_length=1, max_length=128)
    raw_packet_sha256: str = Field(min_length=1, max_length=128)
    source_id: str = Field(min_length=1, max_length=128)
    payload_metadata: dict[str, Any] = Field(default_factory=dict)
    envelope_digest_sha256: str | None = None
    staging_id: str | None = Field(default=None, min_length=1, max_length=64)
    initial_state: Literal["PROPOSED", "ESCALATED"] = "PROPOSED"


class AirlockStageItemResponse(BaseModel):
    """Tenant-scoped snapshot of a staged ADR 0014 airlock item."""

    model_config = ConfigDict(extra="forbid")

    staging_id: str
    tenant_id: str
    delivery_key: str
    state: AirlockStagingState
    envelope_digest_sha256: str
    raw_packet_sha256: str
    source_id: str
    actor_id: str
    reviewer_id: str | None = None
    decision_rationale: str | None = None
    payload_metadata: dict[str, Any]
    emitted_assertion_id: str | None = None
    emitted_event_id: str | None = None
    created_at: datetime
    updated_at: datetime
    emitted_at: datetime | None = None


class AirlockStagingListResponse(BaseModel):
    """Paginated tenant-scoped list of ADR 0014 airlock staging items."""

    model_config = ConfigDict(extra="forbid")

    items: list[AirlockStageItemResponse]
    total: int = Field(ge=0)
    limit: int = Field(ge=1, le=200)
    offset: int = Field(ge=0)


class AirlockStagingDecisionRequest(BaseModel):
    """Authorized reviewer decision against a staged ADR 0014 airlock item."""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject", "revoke", "supersede"]
    rationale: str = Field(min_length=1, max_length=4096)


class AirlockStagingEmitRequest(BaseModel):
    """Proposal payload for idempotent two-step outbox emission into GRAC."""

    model_config = ConfigDict(extra="forbid")

    predicate_id: str = Field(min_length=1)
    subject_id: str = Field(min_length=1)
    object_id: str = Field(min_length=1)
    method_id: str = Field(min_length=1)
    proposition: str = Field(min_length=1)
    effective_from: datetime
    effective_to: datetime | None = None
    confidence_status: Literal["assessed", "not_assessed"] = "not_assessed"
    confidence_bp: int | None = None
    confidence_type: str | None = None
    confidence_method: str | None = None
    expected_digest_sha256: str | None = None

    @model_validator(mode="after")
    def validate_effective_interval(self) -> Self:
        """Reject mixed-awareness and inverted effective intervals."""
        if self.effective_to is None:
            return self

        from_is_aware = self.effective_from.utcoffset() is not None
        to_is_aware = self.effective_to.utcoffset() is not None
        if from_is_aware != to_is_aware:
            raise ValueError("effective_from and effective_to must use matching timezone awareness")
        if self.effective_to < self.effective_from:
            raise ValueError("effective_to must not precede effective_from")
        return self


class AirlockStagingEmitResponse(BaseModel):
    """Response returned after idempotent two-step outbox emission into GRAC."""

    model_config = ConfigDict(extra="forbid")

    staging_item: AirlockStageItemResponse
    assertion_id: str
    event_id: str
    assertion_state: LifecycleState
    idempotent_replay: bool = False
