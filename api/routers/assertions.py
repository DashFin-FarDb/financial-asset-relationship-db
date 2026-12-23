"""Governed assertion command and explanation API routes."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Coroutine, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Lock
from typing import Annotated, Any, NoReturn, cast
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from src.config.settings import Settings, get_settings
from src.data.database import create_engine_from_url, create_session_factory
from src.data.relationship_assertion_repository import (
    RepositoryTransitionRequest,
    SupersedeAtomicRequest,
)
from src.data.repository import session_scope
from src.data.resource_authority import (
    ResourceAccessDeniedError,
    ResourceAuthorityConflictError,
    ResourceAuthorityIntegrityError,
    ResourceAuthorityScope,
    TenantAuthorityUnavailableError,
    admitted_operation_boundary,
)
from src.data.scoped_assertion_repository import (
    ScopedAssertionRepository,
    ScopedSharedPublicationRepository,
)
from src.governance.relationship_assertion import (
    AssertionAsOf,
    AssertionEvent,
    AssertionProposal,
    AuthorityContext,
    AuthorityRole,
    ConcurrencyConflict,
    EvidenceLink,
    EvidenceRecord,
    IllegalTransition,
    SupersessionCycle,
    UnauthorizedTransition,
    ValidationError,
    Visibility,
)
from src.governance.relationship_assertion_contract import CONTRACT_VERSION

from ..assertion_models import (
    AssertionCommandResponse,
    AssertionDecisionRequest,
    AssertionEventResponse,
    AssertionEvidenceMetadataResponse,
    AssertionHistoryResponse,
    AssertionProposalRequest,
    AssertionPublicEventResponse,
    AssertionReadResponse,
    AssertionSuccessorProposalRequest,
    AssertionSupersessionRequest,
    PublishedAssertionBundleResponse,
    PublishedEdgeExplanationResponse,
    PublishedProjectionContextResponse,
    PublishedProjectionEdgeResponse,
)
from ..auth import (
    enforce_assertion_proposer_rbac,
    get_current_rebuild_operator_user,
)
from ..graph_lifecycle_providers import (
    GraphPersistenceInvalidUrlError,
    GraphPersistenceNonDurableError,
    GraphPersistenceNotConfiguredError,
    get_graph_lifecycle_settings,
    resolve_durable_graph_persistence_url,
    resolve_hosted_graph_database_url,
)
from ..metrics import record_auth_access_denied
from ..resource_authority import (
    AuthenticatedCommandPrincipal,
    CommandAuthorityRequest,
    get_optional_read_principal,
    get_primary_command_principal,
    get_proposal_command_principal,
    resolve_command_resource_authority,
    resolve_read_authority,
)

logger = logging.getLogger(__name__)
_READ_CACHE_CONTROL = "no-store"
_READ_VARY_TOKENS = ("Authorization", "X-Tenant-ID")
_SAFE_LOG_CORRELATION_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$", flags=re.ASCII)
_NEUTRAL_CORRELATION_ID = "none"
# FastAPI appends openapi_extra["security"] onto Depends(_PRIMARY_OAUTH2_SCHEME),
# yielding [{"OAuth2PasswordBearer": []}, {}] without duplicating the bearer scheme.
_OPTIONAL_BEARER_OPENAPI_EXTRA: dict[str, Any] = {
    "security": [{}],
}


def _merge_vary_header(existing: str | None) -> str:
    """Append required Vary tokens without overwriting existing tokens (e.g. Origin) or duplicating."""
    tokens: list[str] = []
    seen: set[str] = set()
    if existing:
        for raw_token in existing.split(","):
            token = raw_token.strip()
            if not token:
                continue
            key = token.lower()
            if key not in seen:
                seen.add(key)
                tokens.append(token)
    for required in _READ_VARY_TOKENS:
        key = required.lower()
        if key not in seen:
            seen.add(key)
            tokens.append(required)
    return ", ".join(tokens)


def _apply_read_cache_headers_to_mapping(headers: dict[str, str]) -> dict[str, str]:
    """Return a header dict with no-store and merged Vary while preserving existing headers (e.g. WWW-Authenticate)."""
    merged = dict(headers)
    existing_vary_key = next((key for key in merged if key.lower() == "vary"), None)
    existing_vary = merged.pop(existing_vary_key) if existing_vary_key is not None else None
    existing_cc_key = next((key for key in merged if key.lower() == "cache-control"), None)
    if existing_cc_key is not None:
        merged.pop(existing_cc_key)
    merged["Cache-Control"] = _READ_CACHE_CONTROL
    merged["Vary"] = _merge_vary_header(existing_vary)
    return merged


def _apply_read_cache_headers_to_response(response: Response) -> Response:
    """Apply no-store and merged Vary headers directly to a Starlette/FastAPI response."""
    existing_vary = response.headers.get("vary")
    response.headers["Cache-Control"] = _READ_CACHE_CONTROL
    response.headers["Vary"] = _merge_vary_header(existing_vary)
    return response


def _sanitize_log_correlation_id(raw_value: object) -> str:
    """Validate an entire client-supplied correlation ID against a bounded safe ASCII charset."""
    if (
        isinstance(raw_value, str)
        and raw_value.isascii()
        and _SAFE_LOG_CORRELATION_ID_PATTERN.fullmatch(raw_value) is not None
    ):
        return raw_value
    return _NEUTRAL_CORRELATION_ID


def _log_unexpected_read_failure(*, operation: str, exc: Exception, request: Request | None = None) -> None:
    """Emit sanitized structural observability for unexpected GET failures without leaking secrets or payloads."""
    raw_corr = request.headers.get("x-correlation-id") if request is not None else None
    correlation_id = _sanitize_log_correlation_id(raw_corr)
    route_obj = request.scope.get("route") if request is not None else None
    route_template = getattr(route_obj, "path", None) or "unknown"
    logger.error(
        "Unexpected governed assertion %s failure: error_type=%s route=%s correlation_id=%s",
        operation,
        type(exc).__name__,
        route_template,
        correlation_id,
    )


class _AssertionReadCacheRoute(APIRoute):
    """Apply bounded no-store/Vary cache isolation to ALL outcomes on GET assertion routes only."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Wrap GET route handlers with cache-isolation headers while leaving non-GET routes untouched."""
        original_route_handler = super().get_route_handler()
        if not self.methods or "GET" not in self.methods:
            return original_route_handler

        async def cache_isolated_get_handler(request: Request) -> Response:
            try:
                response = await original_route_handler(request)
                return _apply_read_cache_headers_to_response(response)
            except HTTPException as exc:
                merged_headers = _apply_read_cache_headers_to_mapping(dict(exc.headers or {}))
                raise HTTPException(
                    status_code=exc.status_code,
                    detail=exc.detail,
                    headers=merged_headers,
                ) from exc
            except RequestValidationError as exc:
                validation_response = await request_validation_exception_handler(request, exc)
                return _apply_read_cache_headers_to_response(validation_response)
            except Exception as exc:
                _log_unexpected_read_failure(operation="get_route", exc=exc, request=request)
                return _apply_read_cache_headers_to_response(
                    JSONResponse(
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                        content={"detail": _INTERNAL_ERROR_DETAIL},
                    )
                )

        return cache_isolated_get_handler


router = APIRouter(route_class=_AssertionReadCacheRoute)
_UTC = timezone.utc
_INTERNAL_ERROR_DETAIL = "An internal error occurred. Please try again later."
_ACCESS_DENIED_DETAIL = "Access denied."
_ASSERTION_NOT_FOUND_DETAIL = "Assertion not found."
_RESOURCE_AUTHORITY_INTEGRITY_DETAIL = "Resource authority verification failed."
_PUBLICATION_EDGE_NOT_FOUND_DETAIL = "unknown publication_id or projection_edge_id"
_PUBLICATION_INCONSISTENT_DETAIL = "Graph publication metadata is inconsistent"
_DOMAIN_ERROR_STATUSES: dict[type[Exception], int] = {
    ConcurrencyConflict: status.HTTP_409_CONFLICT,
    SupersessionCycle: status.HTTP_409_CONFLICT,
    UnauthorizedTransition: status.HTTP_409_CONFLICT,
    ValidationError: status.HTTP_422_UNPROCESSABLE_ENTITY,
    IllegalTransition: status.HTTP_422_UNPROCESSABLE_ENTITY,
}
_assertion_persistence_lock = Lock()


class _AssertionPersistenceRuntime:
    """Reusable URL-scoped engine and session factory for assertion writes."""

    def __init__(self) -> None:
        self.url: str | None = None
        self.engine: Engine | None = None
        self.session_factory: sessionmaker[Session] | None = None


_assertion_persistence_runtime = _AssertionPersistenceRuntime()


def _authority_context(actor_id: str, role: AuthorityRole, request: Request) -> AuthorityContext:
    """Build the domain authority context recorded for one API command."""
    correlation = request.headers.get("x-correlation-id")
    return AuthorityContext(
        actor_id=actor_id,
        roles=frozenset({role}),
        policy_version=CONTRACT_VERSION,
        correlation_id=correlation,
    )


def _event_response(event: AssertionEvent) -> AssertionEventResponse:
    """Convert a domain lifecycle event into its API response model."""
    return AssertionEventResponse(
        event_id=event.event_id,
        assertion_id=event.assertion_id,
        sequence=event.sequence,
        from_state=event.from_state,
        to_state=event.to_state,
        authority=event.authority,
        actor_id=event.actor_id,
        rationale=event.rationale,
        policy_version=event.policy_version,
        recorded_at=event.recorded_at,
        successor_assertion_id=event.successor_assertion_id,
        correlation_id=event.correlation_id,
    )


def _public_event_response(event: AssertionEvent) -> AssertionPublicEventResponse:
    """Convert a lifecycle event into its identity-redacted public view."""
    return AssertionPublicEventResponse(
        event_id=event.event_id,
        assertion_id=event.assertion_id,
        sequence=event.sequence,
        from_state=event.from_state,
        to_state=event.to_state,
        authority=event.authority,
        recorded_at=event.recorded_at,
        successor_assertion_id=event.successor_assertion_id,
    )


def _raise_domain_error(exc: Exception) -> NoReturn:
    """Raise the bounded HTTP error corresponding to a repository command failure."""
    if isinstance(exc, (ResourceAccessDeniedError, ResourceAuthorityConflictError)):
        record_auth_access_denied("resource_authority")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_ACCESS_DENIED_DETAIL,
        ) from exc
    if isinstance(exc, (ResourceAuthorityIntegrityError, TenantAuthorityUnavailableError)):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_RESOURCE_AUTHORITY_INTEGRITY_DETAIL,
        ) from exc
    status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
    for exc_type, code in _DOMAIN_ERROR_STATUSES.items():
        if isinstance(exc, exc_type):
            status_code = code
            break
    detail = _INTERNAL_ERROR_DETAIL if status_code == status.HTTP_500_INTERNAL_SERVER_ERROR else str(exc)
    raise HTTPException(
        status_code=status_code,
        detail=detail,
    ) from exc


def _resolve_assertion_persistence_url() -> str:
    """Return the hosted durable assertion-store URL with bounded configuration errors."""
    settings = get_graph_lifecycle_settings()
    try:
        hosted_url = resolve_hosted_graph_database_url(settings)
        return resolve_durable_graph_persistence_url(hosted_url)
    except GraphPersistenceInvalidUrlError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Graph persistence database is misconfigured",
        ) from exc
    except (GraphPersistenceNotConfiguredError, GraphPersistenceNonDurableError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Graph persistence database not configured",
        ) from exc


def _assertion_session_factory_for_url(persistence_url: str) -> sessionmaker[Session]:
    """Reuse one engine/session factory until the configured URL changes."""
    with _assertion_persistence_lock:
        if (
            _assertion_persistence_runtime.url == persistence_url
            and _assertion_persistence_runtime.session_factory is not None
        ):
            return _assertion_persistence_runtime.session_factory

        engine = create_engine_from_url(persistence_url)
        session_factory = create_session_factory(engine)
        previous_engine = _assertion_persistence_runtime.engine

        _assertion_persistence_runtime.url = persistence_url
        _assertion_persistence_runtime.engine = engine
        _assertion_persistence_runtime.session_factory = session_factory

        if previous_engine is not None:
            previous_engine.dispose()
        return session_factory


@contextmanager
def _assertion_repository_session(
    *,
    operation: str = "persistence",
    request: Request | None = None,
) -> Iterator[Session]:
    """Yield a repository session bound only to durable graph persistence."""
    try:
        persistence_url = _resolve_assertion_persistence_url()
        session_factory = _assertion_session_factory_for_url(persistence_url)
        with session_scope(session_factory) as session:
            yield session
    except HTTPException:
        raise
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Graph persistence database is unavailable",
        ) from exc
    except Exception as exc:
        _log_unexpected_read_failure(operation=operation, exc=exc, request=request)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_INTERNAL_ERROR_DETAIL,
        ) from exc


def _evidence_response(
    link: EvidenceLink,
    evidence_by_id: Mapping[str, EvidenceRecord],
) -> AssertionEvidenceMetadataResponse:
    """Return one authorized evidence row, preserving visibility redaction without fabricating missing stubs."""
    evidence = evidence_by_id.get(link.evidence_id)
    if evidence is None:
        raise ResourceAuthorityIntegrityError("Resource authority verification failed")
    visibility = cast(Visibility, evidence.visibility)
    is_public = visibility == "public"
    return AssertionEvidenceMetadataResponse(
        evidence_id=evidence.evidence_id,
        polarity=link.polarity,
        visibility=visibility,
        redacted=not is_public,
        source_ref=evidence.source_ref if is_public else None,
        media_type=evidence.media_type if is_public else None,
        content_sha256=evidence.content_sha256 if is_public else None,
        observed_at=evidence.observed_at if is_public else None,
        issued_at=evidence.issued_at if is_public else None,
        licensing=evidence.licensing if is_public else None,
        reuse_policy=evidence.reuse_policy if is_public else None,
        recorded_at=evidence.recorded_at if is_public else None,
    )


def _assertion_evidence(
    as_of: AssertionAsOf,
    evidence_by_id: Mapping[str, EvidenceRecord],
) -> list[AssertionEvidenceMetadataResponse]:
    """Map authorized linked evidence records to visibility-redacted API response models."""
    return [_evidence_response(link, evidence_by_id) for link in as_of.evidence_links]


def _require_assertion_events(as_of: AssertionAsOf) -> tuple[AssertionEvent, ...]:
    """Return the reconstructed event stream or fail closed on an invalid repository view."""
    if not as_of.events:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=_INTERNAL_ERROR_DETAIL)
    return as_of.events


def _assertion_read_response(
    as_of: AssertionAsOf,
    evidence_by_id: Mapping[str, EvidenceRecord],
) -> AssertionReadResponse:
    """Build a disclosure-safe explanation from an authority-verified non-empty event view."""
    events = _require_assertion_events(as_of)
    return AssertionReadResponse(
        assertion_id=as_of.assertion.assertion_id,
        predicate_id=as_of.assertion.predicate_id,
        subject_id=as_of.assertion.subject_id,
        object_id=as_of.assertion.object_id,
        method_id=as_of.assertion.method_id,
        proposition=as_of.assertion.proposition,
        confidence_status=as_of.assertion.confidence_status,
        confidence_bp=as_of.assertion.confidence_bp,
        confidence_type=as_of.assertion.confidence_type,
        confidence_method=as_of.assertion.confidence_method,
        effective_from=as_of.assertion.effective_from,
        effective_to=as_of.assertion.effective_to,
        recorded_at=as_of.assertion.recorded_at,
        state=as_of.state,
        known_at=as_of.known_at,
        effective_at=as_of.effective_at,
        sequence=events[-1].sequence,
        evidence=_assertion_evidence(as_of, evidence_by_id),
    )


def _assertion_history_response(as_of: AssertionAsOf) -> AssertionHistoryResponse:
    """Build immutable ordered lifecycle history from one reconstructed assertion view."""
    return AssertionHistoryResponse(
        assertion_id=as_of.assertion.assertion_id,
        effective_from=as_of.assertion.effective_from,
        effective_to=as_of.assertion.effective_to,
        recorded_at=as_of.assertion.recorded_at,
        state=as_of.state,
        known_at=as_of.known_at,
        effective_at=as_of.effective_at,
        events=[_public_event_response(event) for event in _require_assertion_events(as_of)],
    )


def _as_utc(value: datetime | None) -> datetime | None:
    """Normalize a client-supplied bitemporal bound to UTC."""
    if value is None:
        return None
    if value.utcoffset() is None:
        return value.replace(tzinfo=_UTC)
    return value.astimezone(_UTC)


def _build_assertion_proposal(
    payload: AssertionProposalRequest | AssertionSuccessorProposalRequest,
) -> AssertionProposal:
    """Convert an API proposal payload into the canonical GRAC ``AssertionProposal``."""
    return AssertionProposal(
        assertion_id=payload.assertion_id,
        predicate_id=payload.predicate_id,
        subject_id=payload.subject_id,
        object_id=payload.object_id,
        method_id=payload.method_id,
        proposition=payload.proposition,
        confidence_status=payload.confidence_status,
        confidence_bp=payload.confidence_bp,
        confidence_type=payload.confidence_type,
        confidence_method=payload.confidence_method,
        effective_from=payload.effective_from,
        effective_to=payload.effective_to,
    )


def _resolve_supersession_scopes(
    payload: AssertionSupersessionRequest,
    *,
    determiner_principal: AuthenticatedCommandPrincipal,
    proposer_principal: AuthenticatedCommandPrincipal,
    request: Request,
    settings: Settings,
) -> tuple[ResourceAuthorityScope, ResourceAuthorityScope]:
    """Resolve and cross-check dual-principal authority scopes for one supersession command."""
    command_id = str(uuid4())
    determination_scope = resolve_command_resource_authority(
        CommandAuthorityRequest(
            principal=determiner_principal,
            resource_class=payload.resource_class,
            operation="supersede",
            command_id=command_id,
            check_tenant_header=True,
        ),
        request=request,
        settings=settings,
    )
    proposal_scope = resolve_command_resource_authority(
        CommandAuthorityRequest(
            principal=proposer_principal,
            resource_class=payload.resource_class,
            operation="supersede",
            command_id=command_id,
            check_tenant_header=False,
        ),
        request=request,
        settings=settings,
    )
    if not determination_scope.same_resource_boundary(proposal_scope):
        record_auth_access_denied("tenant_boundary")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-tenant access denied.",
        )
    return determination_scope, proposal_scope


@router.post("/api/assertions")
def create_assertion(
    payload: AssertionProposalRequest,
    request: Request,
    principal: Annotated[AuthenticatedCommandPrincipal, Depends(get_primary_command_principal)],
) -> AssertionCommandResponse:
    """Create an assertion proposal + authority binding or reuse the same proposer's prior proposal."""
    settings = get_settings()
    enforce_assertion_proposer_rbac(principal.user, settings, request=request)
    proposed_event_id = str(uuid4())
    authority_scope = resolve_command_resource_authority(
        CommandAuthorityRequest(
            principal=principal,
            resource_class=payload.resource_class,
            operation="propose",
            command_id=proposed_event_id,
        ),
        request=request,
        settings=settings,
    )
    proposal = _build_assertion_proposal(payload)
    ctx = _authority_context(principal.user.username, "proposer", request)
    with _assertion_repository_session() as session:
        repo = ScopedAssertionRepository(session, authority_scope)
        try:
            _assertion, event = repo.propose(proposal, ctx, event_id=proposed_event_id)
            idempotent_reuse = event.event_id != proposed_event_id
            if idempotent_reuse:
                read_scope = resolve_command_resource_authority(
                    CommandAuthorityRequest(
                        principal=principal,
                        resource_class=payload.resource_class,
                        operation="read",
                        command_id=proposed_event_id,
                    ),
                    request=request,
                    settings=settings,
                )
                current_state = ScopedAssertionRepository(session, read_scope).current_state(payload.assertion_id)
            else:
                current_state = event.to_state
            return AssertionCommandResponse(
                assertion_id=payload.assertion_id,
                event=_event_response(event),
                state=current_state,
                idempotent_reuse=idempotent_reuse,
            )
        except Exception as exc:  # pragma: no cover - defensive mapping
            _raise_domain_error(exc)


@router.post("/api/assertions/{assertion_id}/decisions")
def decide_assertion(
    assertion_id: str,
    payload: AssertionDecisionRequest,
    request: Request,
    principal: Annotated[AuthenticatedCommandPrincipal, Depends(get_primary_command_principal)],
) -> AssertionCommandResponse:
    """Apply a governed lifecycle decision against an authorized existing assertion."""
    settings = get_settings()
    if payload.to_state == "Withdrawn":
        ctx = _authority_context(principal.user.username, "proposer", request)
    else:
        reviewer = get_current_rebuild_operator_user(
            current_user=principal.user,
            settings=settings,
            request=request,
        )
        role_by_state: dict[str, AuthorityRole] = {
            "Accepted": "acceptor",
            "Rejected": "acceptor",
            "Disputed": "disputer",
            "Retracted": "retractor",
        }
        ctx = _authority_context(reviewer.username, role_by_state[payload.to_state], request)

    authority_scope = resolve_command_resource_authority(
        CommandAuthorityRequest(
            principal=principal,
            resource_class=payload.resource_class,
            operation="transition",
            command_id=str(uuid4()),
        ),
        request=request,
        settings=settings,
    )
    transition = RepositoryTransitionRequest(
        assertion_id=assertion_id,
        to_state=payload.to_state,
        ctx=ctx,
        expected_sequence=payload.expected_sequence,
        rationale=payload.rationale,
    )
    with _assertion_repository_session() as session:
        repo = ScopedAssertionRepository(session, authority_scope)
        try:
            with admitted_operation_boundary(
                authority_scope, operation="transition", command_id=authority_scope.command_id
            ):
                event = repo.transition(transition)
                return AssertionCommandResponse(
                    assertion_id=assertion_id,
                    event=_event_response(event),
                    state=event.to_state,
                )
        except Exception as exc:  # pragma: no cover - defensive mapping
            _raise_domain_error(exc)


@router.post(
    "/api/assertions/{assertion_id}/supersessions",
    openapi_extra={
        "parameters": [
            {
                "name": "X-Proposal-Authorization",
                "in": "header",
                "required": True,
                "description": "Bearer JWT of the distinct proposing principal.",
                "schema": {"type": "string"},
            }
        ]
    },
)
def supersede_assertion(
    assertion_id: str,
    payload: AssertionSupersessionRequest,
    request: Request,
    determiner_principal: Annotated[AuthenticatedCommandPrincipal, Depends(get_primary_command_principal)],
    proposer_principal: Annotated[AuthenticatedCommandPrincipal, Depends(get_proposal_command_principal)],
) -> AssertionCommandResponse:
    """Atomically create an authority-inheriting successor assertion and supersede the predecessor."""
    settings = get_settings()
    reviewer = get_current_rebuild_operator_user(
        current_user=determiner_principal.user,
        settings=settings,
        request=request,
    )
    enforce_assertion_proposer_rbac(
        proposer_principal.user,
        settings,
        request=request,
        strict=True,
    )
    determination_scope, proposal_scope = _resolve_supersession_scopes(
        payload,
        determiner_principal=determiner_principal,
        proposer_principal=proposer_principal,
        request=request,
        settings=settings,
    )
    command = SupersedeAtomicRequest(
        predecessor_id=assertion_id,
        successor_proposal=_build_assertion_proposal(payload.successor_proposal),
        proposal_ctx=_authority_context(proposer_principal.user.username, "proposer", request),
        determination_ctx=_authority_context(reviewer.username, "acceptor", request),
        expected_sequence=payload.expected_sequence,
        rationale=payload.rationale,
        accept_rationale=payload.accept_rationale,
    )
    with _assertion_repository_session() as session:
        repo = ScopedAssertionRepository(session, determination_scope)
        try:
            _succ, _propose, _accept, supersede = repo.supersede_atomic(
                command,
                proposal_authority=proposal_scope,
            )
            return AssertionCommandResponse(
                assertion_id=assertion_id,
                event=_event_response(supersede),
                state=supersede.to_state,
            )
        except Exception as exc:  # pragma: no cover - defensive mapping
            _raise_domain_error(exc)


@router.get("/api/assertions/{assertion_id}", openapi_extra=_OPTIONAL_BEARER_OPENAPI_EXTRA)
def get_assertion(
    assertion_id: str,
    request: Request,
    principal: Annotated[AuthenticatedCommandPrincipal | None, Depends(get_optional_read_principal)],
    known_at: Annotated[datetime | None, Query()] = None,
    effective_at: Annotated[datetime | None, Query()] = None,
) -> AssertionReadResponse:
    """Return an authority-verified, visibility-redacted assertion explanation as-of the requested bounds."""
    read_ctx = resolve_read_authority(principal, request=request, settings=get_settings(), operation="read")
    if not read_ctx.scopes:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_ASSERTION_NOT_FOUND_DETAIL)
    with _assertion_repository_session(operation="read", request=request) as session:
        try:
            authorized = ScopedAssertionRepository.get_as_of_for_scopes(
                session,
                read_ctx.scopes,
                assertion_id,
                known_at=(_as_utc(known_at) or datetime.now(tz=_UTC)),
                effective_at=_as_utc(effective_at),
                include_evidence_payloads=True,
            )
            if authorized is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_ASSERTION_NOT_FOUND_DETAIL)
            return _assertion_read_response(authorized.as_of, authorized.evidence_by_id)
        except HTTPException:
            raise
        except ResourceAccessDeniedError as exc:
            record_auth_access_denied("resource_authority")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Resource access denied",
            ) from exc
        except TenantAuthorityUnavailableError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_RESOURCE_AUTHORITY_INTEGRITY_DETAIL,
            ) from exc
        except ResourceAuthorityIntegrityError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_RESOURCE_AUTHORITY_INTEGRITY_DETAIL,
            ) from exc


@router.get("/api/assertions/{assertion_id}/history", openapi_extra=_OPTIONAL_BEARER_OPENAPI_EXTRA)
def get_assertion_history(
    assertion_id: str,
    request: Request,
    principal: Annotated[AuthenticatedCommandPrincipal | None, Depends(get_optional_read_principal)],
    known_at: Annotated[datetime | None, Query()] = None,
    effective_at: Annotated[datetime | None, Query()] = None,
) -> AssertionHistoryResponse:
    """Return authority-verified immutable ordered lifecycle events with bitemporal bounds."""
    read_ctx = resolve_read_authority(principal, request=request, settings=get_settings(), operation="history")
    if not read_ctx.scopes:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_ASSERTION_NOT_FOUND_DETAIL)
    with _assertion_repository_session(operation="history", request=request) as session:
        try:
            authorized = ScopedAssertionRepository.get_as_of_for_scopes(
                session,
                read_ctx.scopes,
                assertion_id,
                known_at=(_as_utc(known_at) or datetime.now(tz=_UTC)),
                effective_at=_as_utc(effective_at),
                include_evidence_payloads=False,
            )
            if authorized is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_ASSERTION_NOT_FOUND_DETAIL)
            return _assertion_history_response(authorized.as_of)
        except HTTPException:
            raise
        except ResourceAccessDeniedError as exc:
            record_auth_access_denied("resource_authority")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Resource access denied",
            ) from exc
        except TenantAuthorityUnavailableError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_RESOURCE_AUTHORITY_INTEGRITY_DETAIL,
            ) from exc
        except ResourceAuthorityIntegrityError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_RESOURCE_AUTHORITY_INTEGRITY_DETAIL,
            ) from exc


@router.get(
    "/api/publications/{publication_id}/edges/{projection_edge_id}/explanation",
    openapi_extra=_OPTIONAL_BEARER_OPENAPI_EXTRA,
    responses={
        404: {"description": "Publication or edge not found or not authorized for shared disclosure."},
        503: {"description": "Qualified publication metadata is inconsistent or persistence is unavailable."},
    },
)
def get_published_edge_explanation(
    publication_id: str,
    projection_edge_id: str,
    request: Request,
    principal: Annotated[AuthenticatedCommandPrincipal | None, Depends(get_optional_read_principal)],
) -> PublishedEdgeExplanationResponse:
    """Return the redacted public explanation/history for one qualified attested shared publication edge."""
    resolve_read_authority(principal, request=request, settings=get_settings(), operation="publication_explanation")
    with _assertion_repository_session(operation="publication_explanation", request=request) as session:
        try:
            result = ScopedSharedPublicationRepository.get_qualified_shared_published_edge_explanation(
                session,
                publication_id,
                projection_edge_id,
            )
            if result is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=_PUBLICATION_EDGE_NOT_FOUND_DETAIL,
                )
            published = result.published
            published_edge = result.edge
            if len(published.persisted.edge_ids) != len(published.persisted.revision.edges):
                raise ValidationError("edge_ids length must match revision.edges")

            authorized_assertion = result.authorized_assertion
            return PublishedEdgeExplanationResponse(
                publication=PublishedProjectionContextResponse.from_source(published),
                edge=PublishedProjectionEdgeResponse(
                    projection_edge_id=projection_edge_id,
                    source=published_edge.source_id,
                    target=published_edge.target_id,
                    relationship_type=published_edge.edge_type,
                    strength=published_edge.strength,
                    direction=published_edge.direction,
                    assertion_id=published_edge.assertion_id,
                ),
                assertion=PublishedAssertionBundleResponse(
                    explanation=_assertion_read_response(
                        authorized_assertion.as_of,
                        authorized_assertion.evidence_by_id,
                    ),
                    history=_assertion_history_response(authorized_assertion.as_of),
                ),
            )
        except HTTPException:
            raise
        except (ValidationError, PydanticValidationError, ResourceAuthorityIntegrityError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_PUBLICATION_INCONSISTENT_DETAIL,
            ) from exc
