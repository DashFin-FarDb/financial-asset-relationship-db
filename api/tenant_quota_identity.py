"""Resolve institutional entitlement from verified claims and current operator bindings."""

import os
from collections.abc import Mapping
from dataclasses import dataclass

from fastapi import HTTPException, Request
from jwt.exceptions import InvalidTokenError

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


def resolve_institutional_identity(request: Request, limits: Mapping[str, int]) -> InstitutionalIdentity | None:
    """Leave anonymous/non-enrolled traffic on IP limits; never trust tenant headers."""
    headers = request.headers.getlist("authorization")
    if not headers:
        return None
    if len(headers) != 1:
        raise _unauthorized()
    scheme, _, token = headers[0].strip().partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _unauthorized()
    try:
        payload = _decode_jwt_payload(token.strip())
        actor, tenant, jti = (payload.get(name) for name in ("sub", "tenant_id", "jti"))
        if (
            not isinstance(actor, str)
            or not actor
            or not isinstance(tenant, str)
            or not tenant
            or not isinstance(jti, str)
            or not jti
            or "exp" not in payload
        ):
            raise _unauthorized()
        tenant = normalize_tenant_id(tenant)
        if is_token_revoked(jti):
            raise _unauthorized()
    except (InvalidTokenError, ValueError, RecursionError):
        raise _unauthorized() from None
    if tenant not in limits:
        return None
    bindings = [entry.split(":", 1) for entry in os.getenv("TENANT_USER_BINDINGS", "").split(",") if ":" in entry]
    current = [value.strip().lower() for user, value in bindings if user.strip() == actor]
    tenant_headers = request.headers.getlist("x-tenant-id")
    if current != [tenant] or len(tenant_headers) > 1:
        raise HTTPException(403, "Current institutional tenant binding required")
    if tenant_headers:
        try:
            requested = normalize_tenant_id(tenant_headers[0])
        except ValueError:
            raise HTTPException(400, "Invalid tenant header") from None
        if requested != tenant:
            raise HTTPException(403, "Cross-tenant access denied")
    return InstitutionalIdentity(actor=actor, tenant=tenant, jti=jti)
