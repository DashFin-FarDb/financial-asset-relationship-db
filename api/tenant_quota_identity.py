"""Resolve institutional entitlement from T1 registry and independent custody verification."""

from collections.abc import Mapping
from dataclasses import dataclass

from fastapi import HTTPException, Request
from jwt.exceptions import InvalidTokenError

from src.data.resource_authority import (
    ResourceAccessDeniedError,
    TenantAuthorityUnavailableError,
    authorize_human_principal,
)

from .auth import _decode_jwt_payload, is_token_revoked
from .tenant_context import normalize_tenant_id


@dataclass(frozen=True)
class InstitutionalIdentity:
    """An issuer-verified identity; active account lookup happens after admission."""

    actor: str
    tenant: str
    jti: str


def _unauthorized() -> HTTPException:
    """Return an authentication challenge without echoing token input."""
    return HTTPException(401, "Valid institutional bearer credential required", headers={"WWW-Authenticate": "Bearer"})


def _required_claim(payload: dict, name: str) -> str:
    """Require an explicit nonempty string claim before using its value."""
    value = payload.get(name)
    if not isinstance(value, str) or not value:
        raise _unauthorized()
    return value


def _verified_identity(token: str) -> InstitutionalIdentity | None:
    """Resolve usable signed claims without upgrading unusable public credentials."""
    try:
        payload = _decode_jwt_payload(token)
        actor, tenant, jti = (_required_claim(payload, name) for name in ("sub", "tenant_id", "jti"))
        if "exp" not in payload:
            raise _unauthorized()
        tenant = normalize_tenant_id(tenant)
        if is_token_revoked(jti):
            raise _unauthorized()
        return InstitutionalIdentity(actor=actor, tenant=tenant, jti=jti)
    except (InvalidTokenError, ValueError, TypeError, RecursionError, HTTPException):
        return None


def _enforce_current_binding(request: Request, identity: InstitutionalIdentity) -> None:
    """Require an active T1 registry grant + fresh custody checkpoint and reject header overrides."""
    tenant_headers = request.headers.getlist("x-tenant-id")
    if len(tenant_headers) > 1:
        raise HTTPException(403, "Current institutional tenant binding required")
    try:
        grant = authorize_human_principal(identity.actor.strip(), expected_tenant_id=identity.tenant)
    except TenantAuthorityUnavailableError as exc:
        raise HTTPException(503, "Tenant authority custody unavailable") from exc
    except ResourceAccessDeniedError as exc:
        raise HTTPException(403, "Current institutional tenant binding required") from exc
    if tenant_headers:
        try:
            requested = normalize_tenant_id(tenant_headers[0])
        except ValueError:
            raise HTTPException(400, "Invalid tenant header") from None
        if requested != grant.tenant_id:
            raise HTTPException(403, "Cross-tenant access denied")


def resolve_institutional_identity(request: Request, limits: Mapping[str, int]) -> InstitutionalIdentity | None:
    """Leave public traffic on IP limits and require current bindings for enrollment."""
    headers = request.headers.getlist("authorization")
    if len(headers) > 1:
        raise HTTPException(400, "Multiple authorization headers are not allowed")
    if not headers:
        return None
    scheme, _, token = headers[0].strip().partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    identity = _verified_identity(token.strip())
    if identity is None or identity.tenant not in limits:
        return None
    _enforce_current_binding(request, identity)
    return identity
