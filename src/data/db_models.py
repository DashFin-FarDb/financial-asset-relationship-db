"""SQLAlchemy ORM models for the asset relationship database."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.data.base import Base
from src.utils.enum_compat import StrEnum

# ---------------------------------------------------------------------------
# Foreign key target constants (avoid duplicated string literals – Sonar S1192)
# ---------------------------------------------------------------------------

ASSET_ID_FK = "assets.id"
REGULATORY_EVENT_ID_FK = "regulatory_events.id"
CASCADE_DELETE_ORPHAN = "all, delete-orphan"


class RebuildJobStatus(StrEnum):
    """Valid status values for a RebuildJobORM record."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    CANCEL_REQUESTED = "cancel_requested"

    @classmethod
    def values(cls) -> list[str]:
        """Return a list of all valid status string values."""
        return [status.value for status in cls]


ACTIVE_REBUILD_STATUSES: frozenset[RebuildJobStatus] = frozenset(
    {RebuildJobStatus.RUNNING, RebuildJobStatus.CANCEL_REQUESTED}
)


class AssetORM(Base):
    """Persistent representation of an asset."""

    __tablename__ = "assets"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    symbol: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    asset_class: Mapped[str] = mapped_column(String, nullable=False)
    sector: Mapped[str] = mapped_column(String, nullable=False)
    price: Mapped[float] = mapped_column(Float, nullable=False)
    market_cap: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)

    # Equity-specific fields
    pe_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    dividend_yield: Mapped[float | None] = mapped_column(Float, nullable=True)
    earnings_per_share: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    book_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    forward_pe_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    peg_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_to_sales_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_to_book_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    eps_growth_next_year: Mapped[float | None] = mapped_column(Float, nullable=True)
    eps_growth_next_5_years: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Bond-specific fields
    yield_to_maturity: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )
    coupon_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    maturity_date: Mapped[str | None] = mapped_column(String, nullable=True)
    credit_rating: Mapped[str | None] = mapped_column(String, nullable=True)
    issuer_id: Mapped[str | None] = mapped_column(String, nullable=True)

    # Commodity fields
    contract_size: Mapped[float | None] = mapped_column(Float, nullable=True)
    delivery_date: Mapped[str | None] = mapped_column(String, nullable=True)
    volatility: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Currency fields
    exchange_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    country: Mapped[str | None] = mapped_column(String, nullable=True)
    central_bank_rate: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
    )

    outgoing_relationships: Mapped[list[AssetRelationshipORM]] = relationship(
        "AssetRelationshipORM",
        back_populates="source",
        cascade=CASCADE_DELETE_ORPHAN,
        foreign_keys="AssetRelationshipORM.source_asset_id",
    )
    incoming_relationships: Mapped[list[AssetRelationshipORM]] = relationship(
        "AssetRelationshipORM",
        back_populates="target",
        cascade=CASCADE_DELETE_ORPHAN,
        foreign_keys="AssetRelationshipORM.target_asset_id",
    )
    regulatory_events: Mapped[list[RegulatoryEventORM]] = relationship(
        "RegulatoryEventORM",
        back_populates="asset",
        cascade=CASCADE_DELETE_ORPHAN,
    )


class AssetRelationshipORM(Base):  # pylint: disable=too-few-public-methods
    """Stores directed relationships between assets."""

    __tablename__ = "asset_relationships"
    __table_args__ = (
        UniqueConstraint(
            "source_asset_id",
            "target_asset_id",
            "relationship_type",
            name="uq_relationship",
        ),
    )

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
    )
    source_asset_id: Mapped[str] = mapped_column(
        ForeignKey(ASSET_ID_FK, ondelete="CASCADE"),
        nullable=False,
    )
    target_asset_id: Mapped[str] = mapped_column(
        ForeignKey(ASSET_ID_FK, ondelete="CASCADE"),
        nullable=False,
    )
    relationship_type: Mapped[str] = mapped_column(String, nullable=False)
    strength: Mapped[float] = mapped_column(Float, nullable=False)
    bidirectional: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
    )

    source: Mapped[AssetORM] = relationship(
        "AssetORM",
        foreign_keys=[source_asset_id],
        back_populates="outgoing_relationships",
    )
    target: Mapped[AssetORM] = relationship(
        "AssetORM",
        foreign_keys=[target_asset_id],
        back_populates="incoming_relationships",
    )


class RegulatoryEventORM(Base):
    """Persistent regulatory event."""

    __tablename__ = "regulatory_events"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    asset_id: Mapped[str] = mapped_column(
        ForeignKey(ASSET_ID_FK, ondelete="CASCADE"),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    date: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str] = mapped_column(String, nullable=False)
    impact_score: Mapped[float] = mapped_column(Float, nullable=False)

    asset: Mapped[AssetORM] = relationship(
        "AssetORM",
        back_populates="regulatory_events",
    )
    related_assets: Mapped[list[RegulatoryEventAssetORM]] = relationship(
        "RegulatoryEventAssetORM",
        back_populates="event",
        cascade=CASCADE_DELETE_ORPHAN,
    )


class RegulatoryEventAssetORM(Base):
    """Join table linking regulatory events to related assets."""

    __tablename__ = "regulatory_event_assets"
    __table_args__ = (
        UniqueConstraint(
            "event_id",
            "asset_id",
            name="uq_event_asset",
        ),
    )

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
    )
    event_id: Mapped[str] = mapped_column(
        ForeignKey(REGULATORY_EVENT_ID_FK, ondelete="CASCADE"),
        nullable=False,
    )
    asset_id: Mapped[str] = mapped_column(
        ForeignKey(ASSET_ID_FK, ondelete="CASCADE"),
        nullable=False,
    )

    event: Mapped[RegulatoryEventORM] = relationship(
        "RegulatoryEventORM",
        back_populates="related_assets",
    )
    asset: Mapped[AssetORM] = relationship("AssetORM")


class RebuildJobORM(Base):
    """Persistent rebuild job record tracking graph rebuild operations."""

    __tablename__ = "rebuild_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed', 'cancelled', 'cancel_requested')",
            name="ck_rebuild_jobs_status",
        ),
        Index("ix_rebuild_jobs_created_at", "created_at"),
        Index("ix_rebuild_jobs_status_created_at", "status", "created_at"),
        Index(
            "uq_rebuild_jobs_single_running",
            "status",
            unique=True,
            postgresql_where=text("status = 'running'"),
            sqlite_where=text("status = 'running'"),
        ),
    )

    job_id: Mapped[str] = mapped_column(String, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        default="default",
        server_default="default",
        index=True,
    )
    requested_by: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    node_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    edge_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sanitized_failure_category: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    sanitized_failure_message: Mapped[str | None] = mapped_column(
        String(512),
        nullable=True,
    )
    # Stage 5C.3: Execution Identity
    execution_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Stage 5C.1: Recovery state tracking
    active_worker_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    # Stage 5C.3B: Checkpointed Recovery
    checkpoint_data: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Stage 5C.3C: Cancellation Integrity
    cancellation_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    # Persisted Graph Snapshot Attestation
    snapshot_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    snapshot_attestation_version: Mapped[str] = mapped_column(
        String(16), nullable=False, default="v1", server_default="v1"
    )


class DistributedLockORM(Base):
    """Persistent representation of a distributed lock."""

    __tablename__ = "distributed_locks"

    lock_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    holder_id: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
