"""Strict Pydantic v2 request/response models for GRAC Ingestion Airlock API endpoints."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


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
