"""Additive FarDb resource authority registry ORM models (Stage C2).

These FarDb-owned registries reside in the graph ledger alongside the frozen
seven-table ``grac.v1`` schema without altering any GRAC table, trigger, or
semantic contract. Absence of a registry row represents unresolved ownership.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from src.data.db_models import Base

RESOURCE_AUTHORITY_TABLE_NAMES: tuple[str, ...] = (
    "assertion_resource_authority",
    "evidence_resource_authority",
)

RESOURCE_CLASS_SHARED = "shared"
RESOURCE_CLASS_TENANT_PRIVATE = "tenant_private"
RESOURCE_CLASSES: tuple[str, ...] = (
    RESOURCE_CLASS_SHARED,
    RESOURCE_CLASS_TENANT_PRIVATE,
)

# Portable SQLite + PostgreSQL CHECK expressions compatible with
# src.data.check_constraint_normalization.normalize_check_definition.
# Explicit boolean grouping and non-null branches prevent CHECK UNKNOWN from
# admitting an invalid owner. Uses ltrim(rtrim(...)) rather than trim(...) to
# avoid PostgreSQL deparsing trim(...) into btrim(...).
RESOURCE_CLASS_OWNER_CHECK = (
    "(resource_class = 'shared' AND owner_tenant_id IS NULL) "
    "OR (resource_class = 'tenant_private' "
    "AND owner_tenant_id IS NOT NULL "
    "AND length(owner_tenant_id) >= 1 "
    "AND length(owner_tenant_id) <= 64 "
    "AND translate(substr(owner_tenant_id, 1, 1), 'abcdefghijklmnopqrstuvwxyz0123456789', '') = '' "
    "AND translate(owner_tenant_id, 'abcdefghijklmnopqrstuvwxyz0123456789_-', '') = '')"
)

CLASSIFIED_BY_CHECK = (
    "length(classified_by) >= 1 AND length(classified_by) <= 128 AND classified_by = ltrim(rtrim(classified_by))"
)

CLASSIFICATION_SOURCE_CHECK = (
    "length(classification_source) >= 1 "
    "AND length(classification_source) <= 512 "
    "AND classification_source = ltrim(rtrim(classification_source))"
)


def _registry_table_args(table_name: str) -> tuple[CheckConstraint | Index, ...]:
    """Return canonical named CHECK constraints and class/owner index for one registry."""
    return (
        CheckConstraint(RESOURCE_CLASS_OWNER_CHECK, name=f"ck_{table_name}_class_owner"),
        CheckConstraint(CLASSIFIED_BY_CHECK, name=f"ck_{table_name}_classified_by"),
        CheckConstraint(CLASSIFICATION_SOURCE_CHECK, name=f"ck_{table_name}_classification_source"),
        Index(f"ix_{table_name}_class_owner", "resource_class", "owner_tenant_id"),
    )


class _ResourceAuthorityColumnsMixin:
    """Common non-PK columns shared by assertion and evidence registries.

    Uses ``declared_attr`` instead of ``mapped_column(sort_order=...)`` so each
    concrete subclass's primary-key column remains first while preserving full
    SQLAlchemy 2.0.0 compatibility.
    """

    @declared_attr
    def resource_class(cls) -> Mapped[str]:
        """Return the non-null resource_class column."""
        return mapped_column(String(32), nullable=False)

    @declared_attr
    def owner_tenant_id(cls) -> Mapped[str | None]:
        """Return the nullable owner_tenant_id column."""
        return mapped_column(String(64), nullable=True)

    @declared_attr
    def created_at(cls) -> Mapped[datetime]:
        """Return the timezone-aware created_at column with server timestamp default."""
        return mapped_column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        )

    @declared_attr
    def classified_by(cls) -> Mapped[str]:
        """Return the non-null classified_by column."""
        return mapped_column(String(128), nullable=False)

    @declared_attr
    def classification_source(cls) -> Mapped[str]:
        """Return the non-null classification_source column."""
        return mapped_column(String(512), nullable=False)


class AssertionResourceAuthorityORM(_ResourceAuthorityColumnsMixin, Base):
    """Immutable FarDb ownership and class binding for one GRAC assertion."""

    __tablename__ = "assertion_resource_authority"
    __table_args__ = _registry_table_args("assertion_resource_authority")

    assertion_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey(
            "relationship_assertions.id",
            name="fk_assertion_resource_authority_assertion_id",
            ondelete="RESTRICT",
        ),
        primary_key=True,
        nullable=False,
    )


class EvidenceResourceAuthorityORM(_ResourceAuthorityColumnsMixin, Base):
    """Immutable FarDb ownership and class binding for one GRAC evidence record."""

    __tablename__ = "evidence_resource_authority"
    __table_args__ = _registry_table_args("evidence_resource_authority")

    evidence_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey(
            "relationship_evidence.id",
            name="fk_evidence_resource_authority_evidence_id",
            ondelete="RESTRICT",
        ),
        primary_key=True,
        nullable=False,
    )


__all__ = [
    "AssertionResourceAuthorityORM",
    "CLASSIFICATION_SOURCE_CHECK",
    "CLASSIFIED_BY_CHECK",
    "EvidenceResourceAuthorityORM",
    "RESOURCE_AUTHORITY_TABLE_NAMES",
    "RESOURCE_CLASSES",
    "RESOURCE_CLASS_OWNER_CHECK",
    "RESOURCE_CLASS_SHARED",
    "RESOURCE_CLASS_TENANT_PRIVATE",
]
