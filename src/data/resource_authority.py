"""FarDb resource authority scope value object and bounded error hierarchy (Stage C3).

``ResourceAuthorityScope`` is a validated internal value object representing an
already-verified principal and resource boundary. It is NOT cryptographic proof
on its own and MUST be minted exclusively by trusted server/adapter resolvers
from verified credentials and current server-controlled configuration.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from src.data.resource_authority_db_models import (
    RESOURCE_CLASS_SHARED,
    RESOURCE_CLASS_TENANT_PRIVATE,
    AssertionResourceAuthorityORM,
    EvidenceResourceAuthorityORM,
)

ResourceClass = Literal["shared", "tenant_private"]

# Literal "default" is reserved pending an explicit separate policy decision (C3-2).
RESERVED_TENANT_IDS: frozenset[str] = frozenset({"default"})
_CANONICAL_TENANT_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$", flags=re.ASCII)
_MAX_PRINCIPAL_LENGTH = 128
_MAX_CLASSIFICATION_SOURCE_LENGTH = 512


class ResourceAuthorityError(Exception):
    """Base exception for FarDb resource-level authorization and integrity failures."""


class ResourceAccessDeniedError(ResourceAuthorityError):
    """Raised when a principal lacks verified authority over a target resource or boundary."""


class ResourceAuthorityConflictError(ResourceAuthorityError):
    """Raised on cross-scope or unresolved collisions without disclosing foreign metadata."""


class ResourceAuthorityIntegrityError(ResourceAuthorityError):
    """Raised when an internal authority persistence invariant cannot be satisfied safely."""


def normalize_canonical_tenant_id(raw: object) -> str:
    """Validate and return a canonical, non-reserved ASCII tenant identifier.

    Raises:
        ResourceAccessDeniedError: If ``raw`` is missing, non-string, non-ASCII,
            malformed, contains embedded NULs, or matches a reserved sentinel ID.
    """
    if not isinstance(raw, str) or not raw.isascii() or "\x00" in raw:
        raise ResourceAccessDeniedError("Invalid tenant authority binding")
    cleaned = raw.strip().lower()
    if not _CANONICAL_TENANT_PATTERN.fullmatch(cleaned):
        raise ResourceAccessDeniedError("Invalid tenant authority binding")
    if cleaned in RESERVED_TENANT_IDS:
        raise ResourceAccessDeniedError("Reserved tenant identifier is not permitted")
    return cleaned


def _validate_bounded_text(value: object, *, field_name: str, max_length: int) -> str:
    """Require a trimmed, non-empty, NUL-free string within the persisted registry length."""
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError(f"{field_name} must be a NUL-free string")
    if not value or value != value.strip():
        raise ValueError(f"{field_name} must be 1-{max_length} trimmed characters")
    if len(value) > max_length:
        raise ValueError(f"{field_name} must be 1-{max_length} trimmed characters")
    return value


def _validate_tenant_owner(tenant_id: str | None) -> None:
    """Validate canonical ASCII non-reserved tenant ownership for private scopes."""
    if not isinstance(tenant_id, str) or not tenant_id.isascii() or tenant_id != tenant_id.strip():
        raise ValueError("tenant_private resource authority scope requires canonical tenant_id")
    if "\x00" in tenant_id or not _CANONICAL_TENANT_PATTERN.fullmatch(tenant_id):
        raise ValueError("tenant_private resource authority scope requires canonical ASCII tenant_id")
    if tenant_id in RESERVED_TENANT_IDS:
        raise ValueError("reserved tenant_id is not permitted in resource authority scope")


@dataclass(frozen=True, slots=True)
class ResourceAuthorityScope:
    """Validated internal scope binding one verified principal to a single resource boundary."""

    resource_class: ResourceClass
    tenant_id: str | None
    principal_id: str
    classification_source: str

    def __post_init__(self) -> None:
        """Enforce class/owner consistency and registry-compatible bounds."""
        if self.resource_class == RESOURCE_CLASS_SHARED:
            if self.tenant_id is not None:
                raise ValueError("shared resource authority scope must not carry tenant_id")
        elif self.resource_class == RESOURCE_CLASS_TENANT_PRIVATE:
            _validate_tenant_owner(self.tenant_id)
        else:
            raise ValueError(f"unsupported resource_class: {self.resource_class!r}")

        _validate_bounded_text(self.principal_id, field_name="principal_id", max_length=_MAX_PRINCIPAL_LENGTH)
        _validate_bounded_text(
            self.classification_source,
            field_name="classification_source",
            max_length=_MAX_CLASSIFICATION_SOURCE_LENGTH,
        )

    @classmethod
    def for_tenant(
        cls,
        *,
        tenant_id: str,
        principal_id: str,
        classification_source: str,
    ) -> ResourceAuthorityScope:
        """Build a tenant-private authority scope for a verified tenant principal."""
        canonical_tenant = normalize_canonical_tenant_id(tenant_id)
        return cls(
            resource_class="tenant_private",
            tenant_id=canonical_tenant,
            principal_id=principal_id,
            classification_source=classification_source,
        )

    @classmethod
    def for_platform_shared(
        cls,
        *,
        principal_id: str,
        classification_source: str,
    ) -> ResourceAuthorityScope:
        """Build a platform-shared authority scope for an explicitly authorized platform principal."""
        return cls(
            resource_class="shared",
            tenant_id=None,
            principal_id=principal_id,
            classification_source=classification_source,
        )

    def matches_binding(
        self,
        binding: AssertionResourceAuthorityORM | EvidenceResourceAuthorityORM | None,
    ) -> bool:
        """Return True iff ``binding`` exists and matches this scope's exact class and tenant owner."""
        if binding is None:
            return False
        return binding.resource_class == self.resource_class and binding.owner_tenant_id == self.tenant_id

    def same_resource_boundary(self, other: ResourceAuthorityScope) -> bool:
        """Return True iff both scopes govern the exact same (resource_class, tenant_id) boundary."""
        return (self.resource_class, self.tenant_id) == (other.resource_class, other.tenant_id)

    def require_principal(self, actor_id: str) -> None:
        """Fail closed when an operation's GRAC actor_id disagrees with the verified scope principal."""
        if not isinstance(actor_id, str) or actor_id != self.principal_id:
            raise ResourceAccessDeniedError("Resource access denied")


__all__ = [
    "RESERVED_TENANT_IDS",
    "ResourceAccessDeniedError",
    "ResourceAuthorityConflictError",
    "ResourceAuthorityError",
    "ResourceAuthorityIntegrityError",
    "ResourceAuthorityScope",
    "ResourceClass",
    "normalize_canonical_tenant_id",
]
