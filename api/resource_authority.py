"""Server-side command/read authentication and FarDb resource authority resolution (Stage T2).

Reuses the existing ``api.auth`` JWT verification, revocation, and user lookup
machinery without altering global auth defaults. Resolves current tenant and
principal membership strictly from the authentication primary's T1 registry and
independently authenticated latest custody checkpoint on every admission,
failing closed on unregistered, retired, revoked, ambiguous, forged, stale, or
unavailable authority with zero legacy ``TENANT_USER_BINDINGS`` or default
tenant fallback.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer

from src.config.settings import Settings
from src.data.resource_authority import (
    RESERVED_TENANT_IDS,
    ResourceAccessDeniedError,
    ResourceAuthorityScope,
    ResourceClass,
    TenantAuthorityUnavailableError,
    VerifiedTenantGrant,
    authorize_human_principal,
    authorize_service_principal,
    mint_platform_shared_authority_scope,
    mint_tenant_authority_scope,
    normalize_canonical_tenant_id,
)

from .metrics import record_auth_access_denied

if TYPE_CHECKING:
    from .auth import User, UserInDB

_BEARER_PATTERN = re.compile(r"Bearer (?P<token>\S+)", flags=re.IGNORECASE)
_HEADER_TENANT_SYNTAX = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$", flags=re.ASCII)
_PROPOSAL_AUTHORIZATION_HEADER = "X-Proposal-Authorization"
_MAX_PRINCIPAL_LENGTH = 128
# Declares primary OAuth2PasswordBearer in OpenAPI without preempting duplicate-header 400 or custom 401 checks.
_PRIMARY_OAUTH2_SCHEME = OAuth2PasswordBearer(tokenUrl="token", auto_error=False)


@dataclass(frozen=True, slots=True)
class AuthenticatedCommandPrincipal:
    """Active user paired with explicitly verified JWT claims for one command."""

    user: User
    verified_tenant_claim: str | None
    jti: str
    exp: int | float


@dataclass(frozen=True, slots=True)
class _BearerAuthSpec:
    """Header and error-mapping specification for one command bearer credential."""

    header_name: str
    missing_detail: str
    invalid_user_detail: str
    disabled_status_code: int
    disabled_detail: str


@dataclass(frozen=True, slots=True)
class CommandAuthorityRequest:
    """Server-side context needed to mint one command ``ResourceAuthorityScope``."""

    principal: AuthenticatedCommandPrincipal
    resource_class: ResourceClass
    operation: str
    command_id: str
    check_tenant_header: bool = True
    provenance_namespace: str = "api:assertions"


@dataclass(frozen=True, slots=True)
class ReadAuthorityContext:
    """Verified optional read principal and zero-or-more authorized read scopes."""

    principal: AuthenticatedCommandPrincipal | None
    scopes: tuple[ResourceAuthorityScope, ...]


_PRIMARY_BEARER_SPEC = _BearerAuthSpec(
    header_name="Authorization",
    missing_detail="Not authenticated",
    invalid_user_detail="Could not validate credentials",
    disabled_status_code=status.HTTP_400_BAD_REQUEST,
    disabled_detail="Inactive user",
)
_PROPOSAL_BEARER_SPEC = _BearerAuthSpec(
    header_name=_PROPOSAL_AUTHORIZATION_HEADER,
    missing_detail="Could not validate proposal credentials",
    invalid_user_detail="Invalid proposal bearer token",
    disabled_status_code=status.HTTP_401_UNAUTHORIZED,
    disabled_detail="Invalid proposal bearer token",
)


def _extract_single_bearer_token(request: Request, spec: _BearerAuthSpec) -> str:
    """Extract one strict Bearer token and reject duplicate authorization headers."""
    values = request.headers.getlist(spec.header_name)
    if len(values) > 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Multiple {spec.header_name} headers are not allowed",
        )
    raw_header = values[0] if values else ""
    match = _BEARER_PATTERN.fullmatch(raw_header)
    if match is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=spec.missing_detail,
            headers={"WWW-Authenticate": "Bearer"},
        )
    return match.group("token")


def _lookup_auth_user(username: str) -> UserInDB | None:
    """Lazily import ``api.auth.get_user`` so unconfigured operator CLI mode never initializes auth DB."""
    from .auth import get_user

    return get_user(username)


def _verify_command_token(
    token: str,
    spec: _BearerAuthSpec,
    *,
    request: Request | None,
) -> AuthenticatedCommandPrincipal:
    """Verify one command JWT once via existing auth machinery and require active revocable claims."""
    from .auth import (
        User,
        _build_credentials_exception,
        _build_expired_exception,
        _decode_token_claims,
    )

    credentials_exception = _build_credentials_exception()
    expired_exception = _build_expired_exception()
    username, token_payload = _decode_token_claims(
        token=token,
        credentials_exception=credentials_exception,
        expired_exception=expired_exception,
        request=request,
    )

    # Command credentials MUST carry explicit numeric expiry and usable revocation jti.
    raw_exp = token_payload.get("exp")
    raw_jti = token_payload.get("jti")
    if (
        not isinstance(raw_exp, (int, float))
        or isinstance(raw_exp, bool)
        or not isinstance(raw_jti, str)
        or not raw_jti.strip()
    ):
        raise credentials_exception

    user_in_db = _lookup_auth_user(username)
    if user_in_db is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=spec.invalid_user_detail,
            headers={"WWW-Authenticate": "Bearer"},
        )
    if user_in_db.disabled:
        headers = {"WWW-Authenticate": "Bearer"} if spec.disabled_status_code == status.HTTP_401_UNAUTHORIZED else None
        raise HTTPException(
            status_code=spec.disabled_status_code,
            detail=spec.disabled_detail,
            headers=headers,
        )

    raw_tenant = token_payload.get("tenant_id")
    verified_tenant_claim: str | None = None
    if raw_tenant is not None:
        if (
            not isinstance(raw_tenant, str)
            or not raw_tenant.isascii()
            or not raw_tenant.strip()
            or "\x00" in raw_tenant
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=spec.invalid_user_detail,
                headers={"WWW-Authenticate": "Bearer"},
            )
        verified_tenant_claim = raw_tenant.strip().lower()

    public_user = User.model_validate(user_in_db.model_dump(exclude={"hashed_password"}))
    return AuthenticatedCommandPrincipal(
        user=public_user,
        verified_tenant_claim=verified_tenant_claim,
        jti=raw_jti.strip(),
        exp=raw_exp,
    )


def _authenticate_command_bearer(request: Request, spec: _BearerAuthSpec) -> AuthenticatedCommandPrincipal:
    """Extract and verify one command JWT from an HTTP request header."""
    token = _extract_single_bearer_token(request, spec)
    return _verify_command_token(token, spec, request=request)


def authenticate_bearer_token_string(
    token: str,
    *,
    request: Request | None = None,
) -> AuthenticatedCommandPrincipal:
    """Verify a raw bearer JWT string (e.g., WebSocket or FastMCP) with full command checks."""
    cleaned = token.strip() if isinstance(token, str) else ""
    if not cleaned:
        from .auth import _build_credentials_exception

        raise _build_credentials_exception()
    return _verify_command_token(cleaned, _PRIMARY_BEARER_SPEC, request=request)


def get_primary_command_principal(
    request: Request,
    _oauth2_token: Annotated[str | None, Depends(_PRIMARY_OAUTH2_SCHEME)] = None,
) -> AuthenticatedCommandPrincipal:
    """Authenticate the primary ``Authorization`` bearer principal for a governed assertion command."""
    del _oauth2_token  # Declared for OpenAPI security; raw header list is verified once via Request.
    return _authenticate_command_bearer(request, _PRIMARY_BEARER_SPEC)


def get_proposal_command_principal(request: Request) -> AuthenticatedCommandPrincipal:
    """Authenticate the secondary ``X-Proposal-Authorization`` bearer principal for supersession."""
    return _authenticate_command_bearer(request, _PROPOSAL_BEARER_SPEC)


def get_optional_read_principal(
    request: Request,
    _oauth2_token: Annotated[str | None, Depends(_PRIMARY_OAUTH2_SCHEME)] = None,
) -> AuthenticatedCommandPrincipal | None:
    """Authenticate optional ``Authorization`` credentials without downgrading invalid ones to anonymous."""
    # _oauth2_token is declared for OpenAPI security; the raw Authorization header list is verified once via Request.
    if not request.headers.getlist(_PRIMARY_BEARER_SPEC.header_name):
        return None
    return _authenticate_command_bearer(request, _PRIMARY_BEARER_SPEC)


def _resolve_current_tenant_grant(
    principal: AuthenticatedCommandPrincipal,
    *,
    require_explicit_claim: bool = True,
) -> VerifiedTenantGrant:
    """Resolve an active T1 registry grant + fresh custody checkpoint for ``principal``."""
    claim_tenant = principal.verified_tenant_claim
    canonical_claim: str | None = None
    if claim_tenant is not None:
        try:
            canonical_claim = normalize_canonical_tenant_id(claim_tenant)
        except ResourceAccessDeniedError as exc:
            record_auth_access_denied("tenant_boundary")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Explicit current tenant binding required.",
            ) from exc
    elif require_explicit_claim:
        record_auth_access_denied("tenant_boundary")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Explicit current tenant binding required.",
        )

    try:
        return authorize_human_principal(
            principal.user.username.strip(),
            expected_tenant_id=canonical_claim,
        )
    except TenantAuthorityUnavailableError as exc:
        record_auth_access_denied("tenant_boundary")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Tenant authority custody unavailable.",
        ) from exc
    except ResourceAccessDeniedError as exc:
        record_auth_access_denied("tenant_boundary")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Stale, revoked, or missing tenant membership grant.",
        ) from exc


def _parse_optional_tenant_header(request: Request) -> str | None:
    """Validate optional ``X-Tenant-ID`` header cardinality and syntax, returning cleaned lowercase value."""
    headers = request.headers.getlist("x-tenant-id")
    if len(headers) > 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Multiple X-Tenant-ID headers are not allowed",
        )
    if not headers:
        return None
    raw_requested = headers[0]
    if not raw_requested.isascii() or "\x00" in raw_requested:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid X-Tenant-ID header")
    cleaned = raw_requested.strip().lower()
    if not cleaned or not _HEADER_TENANT_SYNTAX.fullmatch(cleaned):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid tenant_id format: must be 1-64 lowercase alphanumeric, hyphen, or underscore characters",
        )
    return cleaned


def _validate_tenant_header_values(
    headers: Sequence[str],
    *,
    expected_tenant: str | None,
    forbid_header: bool,
) -> None:
    """Validate optional ``X-Tenant-ID`` header values for tenant-private or shared commands."""
    if len(headers) > 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Multiple X-Tenant-ID headers are not allowed",
        )
    if not headers:
        return
    if forbid_header:
        record_auth_access_denied("tenant_boundary")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="X-Tenant-ID header is not permitted for shared resource commands.",
        )
    raw_requested = headers[0]
    if not raw_requested.isascii() or "\x00" in raw_requested:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid X-Tenant-ID header")
    cleaned = raw_requested.strip().lower()
    if not cleaned or not _HEADER_TENANT_SYNTAX.fullmatch(cleaned):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid tenant_id format: must be 1-64 lowercase alphanumeric, hyphen, or underscore characters",
        )
    if cleaned in RESERVED_TENANT_IDS or cleaned != expected_tenant:
        record_auth_access_denied("tenant_boundary")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-tenant access denied.",
        )


def _validate_tenant_header(
    request: Request,
    *,
    expected_tenant: str | None,
    forbid_header: bool,
) -> None:
    """Validate optional ``X-Tenant-ID`` header(s) for tenant-private or shared commands."""
    _validate_tenant_header_values(
        request.headers.getlist("x-tenant-id"),
        expected_tenant=expected_tenant,
        forbid_header=forbid_header,
    )


def _validate_command_principal_id(username: str) -> str:
    """Fail closed with bounded 403 when a stored username cannot be safely persisted as scope principal."""
    if not username or username != username.strip() or "\x00" in username or len(username) > _MAX_PRINCIPAL_LENGTH:
        record_auth_access_denied("tenant_boundary")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Principal identifier is not eligible for governed commands.",
        )
    return username


def resolve_command_resource_authority(
    command: CommandAuthorityRequest,
    *,
    request: Request,
    settings: Settings,
) -> ResourceAuthorityScope:
    """Resolve and mint a T2-verified ``ResourceAuthorityScope`` for one governed assertion command.

    Both ``tenant_private`` and ``shared`` commands require an active enrolled
    identity verified against the T1 registry and fresh independent custody.
    ``shared`` commands additionally require explicit ``resource_class="shared"``
    intent, independent membership in ``PLATFORM_GOVERNANCE_USERNAMES``, and the
    absence of ``X-Tenant-ID``.
    """
    principal_id = _validate_command_principal_id(command.principal.user.username)
    grant = _resolve_current_tenant_grant(command.principal, require_explicit_claim=True)
    provenance = f"{command.provenance_namespace}:{command.operation}:{command.command_id}"

    repo_operation = "transition" if command.operation == "decide" else command.operation
    if command.resource_class == "shared":
        if command.check_tenant_header:
            _validate_tenant_header(request, expected_tenant=None, forbid_header=True)
        if principal_id not in settings.platform_governance_usernames:
            record_auth_access_denied("platform_governance")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Platform governance authority required for shared resources.",
            )
        return mint_platform_shared_authority_scope(
            grant,
            principal_id=principal_id,
            classification_source=provenance,
            operation=repo_operation,
            command_id=command.command_id,
        )

    if command.check_tenant_header:
        _validate_tenant_header(request, expected_tenant=grant.tenant_id, forbid_header=False)
    return mint_tenant_authority_scope(
        grant,
        principal_id=principal_id,
        classification_source=provenance,
        operation=repo_operation,
        command_id=command.command_id,
    )


def _deny_read_tenant_boundary(detail: str) -> HTTPException:
    """Record a tenant-boundary denial metric and return the bounded 403 exception."""
    record_auth_access_denied("tenant_boundary")
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def resolve_read_authority(
    principal: AuthenticatedCommandPrincipal | None,
    *,
    request: Request,
    settings: Settings,
    operation: str = "read",
) -> ReadAuthorityContext:
    """Resolve T2-verified read authority scopes for one governed assertion GET request.

    Tenant-private and platform-shared read scopes are minted ONLY when an
    authenticated active principal presents a verified JWT carrying an explicit
    canonical non-reserved ``tenant_id`` claim that matches an active,
    non-revoked, non-retired T1 registry grant verified under fresh custody.
    """
    requested_tenant = _parse_optional_tenant_header(request)
    if principal is None:
        if requested_tenant is not None:
            raise _deny_read_tenant_boundary("Cross-tenant access denied.")
        return ReadAuthorityContext(principal=None, scopes=())

    principal_id = _validate_command_principal_id(principal.user.username)
    canonical_claim: str | None = None
    if principal.verified_tenant_claim is not None:
        try:
            canonical_claim = normalize_canonical_tenant_id(principal.verified_tenant_claim)
        except ResourceAccessDeniedError as exc:
            raise _deny_read_tenant_boundary("Explicit current tenant binding required.") from exc

    if canonical_claim is None:
        if requested_tenant is not None:
            raise _deny_read_tenant_boundary("Cross-tenant access denied.")
        return ReadAuthorityContext(principal=principal, scopes=())

    try:
        grant = authorize_human_principal(principal_id, expected_tenant_id=canonical_claim)
    except TenantAuthorityUnavailableError as exc:
        record_auth_access_denied("tenant_boundary")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Tenant authority custody unavailable.",
        ) from exc
    except ResourceAccessDeniedError as exc:
        raise _deny_read_tenant_boundary("Stale, revoked, or missing tenant membership grant.") from exc

    if requested_tenant is not None and (
        requested_tenant in RESERVED_TENANT_IDS or requested_tenant != grant.tenant_id
    ):
        raise _deny_read_tenant_boundary("Cross-tenant access denied.")

    provenance = f"api:assertions:{operation}"
    scopes: list[ResourceAuthorityScope] = [
        mint_tenant_authority_scope(
            grant,
            principal_id=principal_id,
            classification_source=provenance,
        )
    ]
    if requested_tenant is None and principal_id in settings.platform_governance_usernames:
        scopes.append(
            mint_platform_shared_authority_scope(
                grant,
                principal_id=principal_id,
                classification_source=provenance,
            )
        )
    return ReadAuthorityContext(principal=principal, scopes=tuple(scopes))


def resolve_tenant_private_authority(
    principal: AuthenticatedCommandPrincipal,
    *,
    classification_source: str,
    x_tenant_id_headers: Sequence[str] = (),
) -> ResourceAuthorityScope:
    """Resolve one strictly tenant-private T2-verified ``ResourceAuthorityScope``."""
    principal_id = _validate_command_principal_id(principal.user.username)
    grant = _resolve_current_tenant_grant(principal, require_explicit_claim=True)
    _validate_tenant_header_values(
        x_tenant_id_headers,
        expected_tenant=grant.tenant_id,
        forbid_header=False,
    )
    return mint_tenant_authority_scope(
        grant,
        principal_id=principal_id,
        classification_source=classification_source,
    )


def resolve_staging_tenant_authority(
    principal: AuthenticatedCommandPrincipal,
    *,
    classification_source: str,
    x_tenant_id_headers: Sequence[str] = (),
) -> tuple[ResourceAuthorityScope, str]:
    """Resolve graph authority from the T1 registry and return the canonical tenant key."""
    principal_id = _validate_command_principal_id(principal.user.username)
    grant = _resolve_current_tenant_grant(principal, require_explicit_claim=True)
    _validate_tenant_header_values(x_tenant_id_headers, expected_tenant=grant.tenant_id, forbid_header=False)
    return (
        mint_tenant_authority_scope(
            grant,
            principal_id=principal_id,
            classification_source=classification_source,
        ),
        grant.tenant_id,
    )


def resolve_service_credential_authority(
    secret_or_fingerprint: str,
    *,
    principal_id: str,
    classification_source: str,
    expected_tenant_id: str | None = None,
    is_fingerprint: bool = False,
) -> ResourceAuthorityScope:
    """Resolve and mint a T2-verified tenant-private scope for an immutable service principal."""
    clean_principal = _validate_command_principal_id(principal_id)
    grant = authorize_service_principal(
        secret_or_fingerprint,
        is_fingerprint=is_fingerprint,
        expected_tenant_id=expected_tenant_id,
    )
    return mint_tenant_authority_scope(
        grant,
        principal_id=clean_principal,
        classification_source=classification_source,
    )


def resolve_webhook_service_authority(
    hmac_secret: str,
    *,
    source_id: str,
    x_tenant_id_headers: Sequence[str] = (),
) -> ResourceAuthorityScope:
    """Resolve T2-verified tenant-private authority for an HMAC-authenticated webhook source.

    Validates the webhook HMAC secret against an immutable T1 service principal and
    independently verified latest custody checkpoint. Fails closed on unmapped,
    revoked, retired, ambiguous, or unavailable authority, and enforces exact
    tenant match when an optional ``X-Tenant-ID`` header is present.
    """
    principal_id = _validate_command_principal_id(f"webhook:{source_id}")
    try:
        grant = authorize_service_principal(hmac_secret)
    except TenantAuthorityUnavailableError as exc:
        record_auth_access_denied("tenant_boundary")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Tenant identity authority is unavailable",
        ) from exc
    except ResourceAccessDeniedError as exc:
        record_auth_access_denied("tenant_boundary")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Webhook source lacks a trusted tenant authority mapping.",
        ) from exc
    _validate_tenant_header_values(
        x_tenant_id_headers,
        expected_tenant=grant.tenant_id,
        forbid_header=False,
    )
    return mint_tenant_authority_scope(
        grant,
        principal_id=principal_id,
        classification_source=f"api:ingestion:webhook:{source_id}",
    )


def resolve_operator_cli_tenant_authority(
    *,
    principal_id: str,
    tenant_id: str,
    classification_source: str,
    auth_token: str | None = None,
    service_credential: str | None = None,
) -> ResourceAuthorityScope:
    """Verify host-operator CLI with an independently authenticated human JWT or service credential.

    A bare ``principal_id`` without an authenticated credential always fails closed.
    """
    clean_principal = principal_id.strip() if isinstance(principal_id, str) else ""
    if (
        not clean_principal
        or clean_principal != principal_id
        or "\x00" in clean_principal
        or len(clean_principal) > _MAX_PRINCIPAL_LENGTH
    ):
        raise ResourceAccessDeniedError("Invalid operator principal identifier")
    canonical_tenant = normalize_canonical_tenant_id(tenant_id)
    has_token = auth_token is not None
    has_service = service_credential is not None
    if has_token == has_service:
        raise ResourceAccessDeniedError(
            "Durable CLI operations require exactly one authenticated credential (bearer token or service credential)"
        )
    if service_credential is not None:
        grant = authorize_service_principal(service_credential, expected_tenant_id=canonical_tenant)
        return mint_tenant_authority_scope(
            grant,
            principal_id=clean_principal,
            classification_source=classification_source,
            operation="propose_with_evidence",
        )
    if auth_token is None:
        raise ResourceAccessDeniedError("CLI bearer token required")
    try:
        authenticated = authenticate_bearer_token_string(auth_token, request=None)
    except HTTPException as exc:
        raise ResourceAccessDeniedError("CLI bearer authentication failed") from exc
    if authenticated.user.username != clean_principal:
        raise ResourceAccessDeniedError("Authenticated CLI principal does not match --proposer")
    if authenticated.verified_tenant_claim is not None:
        claimed_tenant = normalize_canonical_tenant_id(authenticated.verified_tenant_claim)
        if claimed_tenant != canonical_tenant:
            raise ResourceAccessDeniedError("Authenticated CLI token tenant claim does not match --tenant-id")
    grant = authorize_human_principal(authenticated.user.username, expected_tenant_id=canonical_tenant)
    return mint_tenant_authority_scope(
        grant,
        principal_id=authenticated.user.username,
        classification_source=classification_source,
        operation="propose_with_evidence",
    )


__all__ = [
    "AuthenticatedCommandPrincipal",
    "CommandAuthorityRequest",
    "ReadAuthorityContext",
    "authenticate_bearer_token_string",
    "get_optional_read_principal",
    "get_primary_command_principal",
    "get_proposal_command_principal",
    "resolve_command_resource_authority",
    "resolve_operator_cli_tenant_authority",
    "resolve_read_authority",
    "resolve_service_credential_authority",
    "resolve_staging_tenant_authority",
    "resolve_tenant_private_authority",
    "resolve_webhook_service_authority",
]
