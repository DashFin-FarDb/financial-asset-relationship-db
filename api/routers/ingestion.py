"""FastAPI routes for the GRAC Ingestion Airlock (REST batch, NDJSON stream, HMAC webhook, WebSocket, Quarantine)."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, RLock
from typing import Annotated, NoReturn

from anyio import to_thread
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from sqlalchemy import select
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.config.settings import Settings, get_settings
from src.data.database import create_engine_from_url
from src.data.db_models import AssetORM
from src.data.resource_authority import (
    ResourceAccessDeniedError,
    ResourceAuthorityConflictError,
    ResourceAuthorityIntegrityError,
    ResourceAuthorityScope,
    TenantAuthorityUnavailableError,
    credential_fingerprint,
)
from src.data.scoped_assertion_repository import ScopedAssertionRepository
from src.governance.relationship_assertion import (
    AssertionProposal,
    AuthorityRole,
    ConcurrencyConflict,
    IllegalTransition,
    SupersessionCycle,
    UnauthorizedTransition,
    ValidationError,
)
from src.ingestion.entity_resolver import CanonicalEntity, DeterministicEntityResolver
from src.ingestion.normalizer import DirtyRecordNormalizer
from src.ingestion.outbox_emitter import AirlockStagingState
from src.ingestion.pipeline import (
    IngestionAirlockPipeline,
    IngestionBatchReport,
    IngestionItemOutcome,
    build_proposer_authority_context,
)
from src.ingestion.quarantine import QuarantineLedger, QuarantineReceipt
from src.ingestion.security import (
    NonceReplayCache,
    SignatureVerificationError,
    SignedPacketVerificationRequest,
    compute_raw_sha256,
    validate_source_identifier,
    verify_hmac_envelope,
)
from src.ingestion.staging_models import (
    AirlockAuthorityError,
    AirlockConflictError,
    AirlockNotFoundError,
    AirlockStagingCreate,
    AirlockStagingItem,
    AirlockStateTransitionError,
    AirlockValidationError,
)
from src.ingestion.staging_repository import AirlockStagingRepository, StagingTenantBinding

from ..auth import (
    _SECURITY_AUDIT_ACCESS_DENIED,
    _log_security_event,
    _SecurityAuditEvent,
    enforce_assertion_proposer_rbac,
    get_current_rebuild_operator_user,
)
from ..graph_lifecycle import get_graph, is_runtime_shutting_down
from ..graph_lifecycle_providers import (
    GraphPersistenceInvalidUrlError,
    GraphPersistenceNonDurableError,
    GraphPersistenceNotConfiguredError,
    get_graph_lifecycle_settings,
    resolve_durable_graph_persistence_url,
    resolve_hosted_graph_database_url,
)
from ..idempotency import (
    IdempotencyConflictError,
    IdempotencyStore,
    IdempotencyStoreSaturatedError,
    InvalidIdempotencyKeyError,
    ReservationLeaseKeeper,
    fingerprint_request,
    normalize_idempotency_key,
)
from ..ingestion_models import (
    AirlockStageItemRequest,
    AirlockStageItemResponse,
    AirlockStagingDecisionRequest,
    AirlockStagingEmitRequest,
    AirlockStagingEmitResponse,
    AirlockStagingListResponse,
    IngestionBatchResponse,
    IngestionItemResponse,
    QuarantineCandidateResponse,
    QuarantineInspectionResponse,
    QuarantineReceiptResponse,
)
from ..metrics import record_auth_access_denied
from ..resource_authority import (
    AuthenticatedCommandPrincipal,
    authenticate_bearer_token_string,
    get_primary_command_principal,
    resolve_staging_tenant_authority,
    resolve_tenant_private_authority,
    resolve_webhook_service_authority,
)
from ..shared_state import SharedStateUnavailableError
from .assertions import _assertion_repository_session, _authority_context

logger = logging.getLogger(__name__)
router = APIRouter()

_BEARER_RE = re.compile(r"^Bearer\s+(?P<token>\S+)$", flags=re.IGNORECASE)
_WS_MAX_PACKETS_PER_WINDOW = 120
_WS_WINDOW_SECONDS = 10.0

_airlock_state_lock = RLock()
_airlock_staging_lock = Lock()
_shared_quarantine_ledger: QuarantineLedger | None = None
_shared_quarantine_spool_key: str | None = None
_shared_replay_cache = NonceReplayCache(namespace="webhook_replay")
ingestion_idempotency_store = IdempotencyStore(namespace="ingestion")
_INTERNAL_ERROR_DETAIL = "An internal error occurred. Please try again later."
_MAX_KNOWN_AT = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
_INGEST_BATCH_IDEMPOTENCY_SCOPE = "grac_ingest_batch_v2"
_PRIVATE_INGESTION_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Vary": "Authorization, X-Tenant-ID",
}


def _apply_private_cache_headers(response: Response) -> None:
    """Prevent shared caching of authenticated tenant-private ingestion and staging responses."""
    for header_name, header_value in _PRIVATE_INGESTION_HEADERS.items():
        response.headers[header_name] = header_value


def _reject_if_runtime_draining() -> None:
    """Reject new ingestion/staging admissions during SHUTTING_DOWN or STOPPED without mutating state."""
    if is_runtime_shutting_down():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service is shutting down; ingestion admission rejected.",
            headers=_PRIVATE_INGESTION_HEADERS,
        )


def _require_scope_tenant_id(scope: ResourceAuthorityScope) -> str:
    """Return the verified non-empty tenant ID from a tenant-private scope or fail closed with 403."""
    if not scope.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Explicit current tenant binding required.",
            headers=_PRIVATE_INGESTION_HEADERS,
        )
    return scope.tenant_id


_METADATA_PROPOSAL_EXACT_FIELDS: tuple[str, ...] = (
    "predicate_id",
    "subject_id",
    "object_id",
    "method_id",
    "confidence_status",
    "confidence_bp",
    "confidence_type",
    "confidence_method",
)

_AIRLOCK_ERROR_STATUSES: dict[type[Exception], int] = {
    AirlockAuthorityError: status.HTTP_403_FORBIDDEN,
    AirlockNotFoundError: status.HTTP_404_NOT_FOUND,
    AirlockStateTransitionError: status.HTTP_409_CONFLICT,
    AirlockConflictError: status.HTTP_409_CONFLICT,
    AirlockValidationError: status.HTTP_422_UNPROCESSABLE_ENTITY,
    ConcurrencyConflict: status.HTTP_409_CONFLICT,
    SupersessionCycle: status.HTTP_409_CONFLICT,
    UnauthorizedTransition: status.HTTP_403_FORBIDDEN,
    ValidationError: status.HTTP_422_UNPROCESSABLE_ENTITY,
    IllegalTransition: status.HTTP_422_UNPROCESSABLE_ENTITY,
}


class _AirlockStagingPersistenceRuntime:
    """Reusable URL-scoped engine and repository for ADR 0014 airlock staging."""

    def __init__(self) -> None:
        self.url: str | None = None
        self.engine: Engine | None = None
        self.repository: AirlockStagingRepository | None = None


_airlock_staging_runtime = _AirlockStagingPersistenceRuntime()


def _sqlite_file_path(url: str) -> Path | None:
    """Return the resolved filesystem path for a file-backed SQLite URL, else None."""
    try:
        parsed = make_url(url)
    except Exception:
        return None
    if parsed.get_backend_name() != "sqlite" or not parsed.database or parsed.database == ":memory:":
        return None
    raw_db = parsed.database
    if raw_db.startswith("file:"):
        raw_db = raw_db[5:].split("?", 1)[0]
        if not raw_db or raw_db == ":memory:":
            return None
    return Path(raw_db).resolve()


def _is_postgres_url(url: str) -> bool:
    """Return True when ``url`` uses a PostgreSQL dialect scheme."""
    lowered = url.strip().lower()
    return lowered.startswith(("postgresql://", "postgresql+", "postgres://"))


def _select_raw_staging_url(
    lifecycle_settings: object,
    hosted_graph_url: str | None,
) -> tuple[str | None, bool]:
    """Select the raw ADR 0014 staging URL and whether it was explicitly configured."""
    explicit_coord_env = (os.getenv("COORDINATION_DATABASE_URL") or "").strip()
    if explicit_coord_env:
        return explicit_coord_env, True

    coordination_setting = getattr(lifecycle_settings, "coordination_database_url", None)
    database_setting = getattr(lifecycle_settings, "database_url", None)
    clean_coord = coordination_setting.strip() if isinstance(coordination_setting, str) else ""
    clean_db = database_setting.strip() if isinstance(database_setting, str) else ""

    if clean_coord and (clean_coord != clean_db or _is_postgres_url(clean_coord)):
        return clean_coord, True
    return (hosted_graph_url or clean_coord or None), False


def _maybe_isolate_sqlite_staging_url(
    resolved_staging_url: str,
    hosted_graph_url: str | None,
    *,
    explicit_staging_configured: bool,
) -> str:
    """Prevent SQLite two-connection BEGIN IMMEDIATE deadlocks against the graph database."""
    if not hosted_graph_url:
        return resolved_staging_url
    staging_sqlite_path = _sqlite_file_path(resolved_staging_url)
    if staging_sqlite_path is None:
        return resolved_staging_url
    try:
        resolved_graph_url = resolve_durable_graph_persistence_url(hosted_graph_url)
    except GraphPersistenceInvalidUrlError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Graph database URL is misconfigured for airlock staging isolation",
        ) from exc
    except (GraphPersistenceNotConfiguredError, GraphPersistenceNonDurableError):
        return resolved_staging_url

    graph_sqlite_path = _sqlite_file_path(resolved_graph_url)
    if graph_sqlite_path is not None and graph_sqlite_path == staging_sqlite_path:
        if explicit_staging_configured:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "SQLite COORDINATION_DATABASE_URL must use a separate file from "
                    "ASSET_GRAPH_DATABASE_URL to avoid writer-lock deadlocks"
                ),
            )
        suffix = staging_sqlite_path.suffix or ".db"
        sibling_path = staging_sqlite_path.with_name(f"{staging_sqlite_path.stem}_airlock_staging{suffix}")
        return f"sqlite:///{sibling_path.as_posix()}"
    return resolved_staging_url


def _resolve_airlock_staging_persistence_url() -> str:
    """Resolve the durable database URL for ADR 0014 airlock staging persistence."""
    lifecycle_settings = get_graph_lifecycle_settings()
    hosted_graph_url = resolve_hosted_graph_database_url(lifecycle_settings)
    raw_url, explicit_staging_configured = _select_raw_staging_url(lifecycle_settings, hosted_graph_url)

    try:
        resolved_staging_url = resolve_durable_graph_persistence_url(raw_url)
    except GraphPersistenceInvalidUrlError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Airlock staging database is misconfigured",
        ) from exc
    except (GraphPersistenceNotConfiguredError, GraphPersistenceNonDurableError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Airlock staging database not configured",
        ) from exc

    return _maybe_isolate_sqlite_staging_url(
        resolved_staging_url,
        hosted_graph_url,
        explicit_staging_configured=explicit_staging_configured,
    )


def _airlock_staging_repository_for_url(persistence_url: str) -> AirlockStagingRepository:
    """Reuse one dialect-aware ``AirlockStagingRepository`` until the configured URL changes."""
    with _airlock_staging_lock:
        if _airlock_staging_runtime.url == persistence_url and _airlock_staging_runtime.repository is not None:
            return _airlock_staging_runtime.repository

        engine = create_engine_from_url(persistence_url)
        try:
            repo = AirlockStagingRepository(engine)
            if make_url(persistence_url).get_backend_name() == "sqlite":
                repo.ensure_sqlite_schema()
        except Exception:
            engine.dispose()
            raise

        previous_engine = _airlock_staging_runtime.engine
        _airlock_staging_runtime.url = persistence_url
        _airlock_staging_runtime.engine = engine
        _airlock_staging_runtime.repository = repo

        if previous_engine is not None:
            previous_engine.dispose()
        return repo


def get_airlock_staging_repository() -> AirlockStagingRepository:
    """Return the dialect-aware ADR 0014 ``AirlockStagingRepository`` dependency."""
    try:
        persistence_url = _resolve_airlock_staging_persistence_url()
        return _airlock_staging_repository_for_url(persistence_url)
    except HTTPException:
        raise
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Airlock staging database is unavailable",
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_INTERNAL_ERROR_DETAIL,
        ) from exc


def _raise_airlock_error(exc: Exception) -> NoReturn:
    """Map ADR 0014 airlock, resource-authority, and GRAC domain errors to bounded HTTP responses."""
    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, ResourceAccessDeniedError):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Resource access denied",
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc
    if isinstance(exc, ResourceAuthorityConflictError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Resource authority conflict",
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc
    if isinstance(exc, (ResourceAuthorityIntegrityError, TenantAuthorityUnavailableError)):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Resource authority verification unavailable",
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc
    if isinstance(exc, SQLAlchemyError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Airlock staging database is unavailable",
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc
    for exc_type, code in _AIRLOCK_ERROR_STATUSES.items():
        if isinstance(exc, exc_type):
            raise HTTPException(
                status_code=code,
                detail=str(exc),
                headers=_PRIVATE_INGESTION_HEADERS,
            ) from exc
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=_INTERNAL_ERROR_DETAIL,
        headers=_PRIVATE_INGESTION_HEADERS,
    ) from exc


def _staging_item_to_response(item: AirlockStagingItem) -> AirlockStageItemResponse:
    """Convert an immutable ``AirlockStagingItem`` domain snapshot into its API response model."""
    return AirlockStageItemResponse(
        staging_id=item.staging_id,
        tenant_id=item.tenant_id,
        delivery_key=item.delivery_key,
        state=item.state,
        envelope_digest_sha256=item.envelope_digest_sha256,
        raw_packet_sha256=item.raw_packet_sha256,
        source_id=item.source_id,
        actor_id=item.actor_id,
        reviewer_id=item.reviewer_id,
        decision_rationale=item.decision_rationale,
        payload_metadata=item.payload_metadata,
        emitted_assertion_id=item.emitted_assertion_id,
        emitted_event_id=item.emitted_event_id,
        created_at=item.created_at,
        updated_at=item.updated_at,
        emitted_at=item.emitted_at,
    )


def get_shared_quarantine_ledger(settings: Settings | None = None) -> QuarantineLedger:
    """Return the process-shared QuarantineLedger, reinitializing only if spool path changes."""
    global _shared_quarantine_ledger, _shared_quarantine_spool_key
    cfg = settings or get_settings()
    spool = cfg.grac_ingestion_quarantine_spool_path
    with _airlock_state_lock:
        if _shared_quarantine_ledger is None or _shared_quarantine_spool_key != spool:
            _shared_quarantine_ledger = QuarantineLedger(spool_path=spool)
            _shared_quarantine_spool_key = spool
        return _shared_quarantine_ledger


def reset_ingestion_runtime_state() -> None:
    """Clear process-local replay, idempotency, staging, and quarantine singletons for test isolation."""
    global _shared_quarantine_ledger, _shared_quarantine_spool_key
    with _airlock_state_lock:
        _shared_quarantine_ledger = None
        _shared_quarantine_spool_key = None
    with _airlock_staging_lock:
        previous_engine = _airlock_staging_runtime.engine
        _airlock_staging_runtime.url = None
        _airlock_staging_runtime.engine = None
        _airlock_staging_runtime.repository = None
        if previous_engine is not None:
            previous_engine.dispose()
    _shared_replay_cache.clear()
    ingestion_idempotency_store.clear()


def build_entity_resolver_from_session(
    session: Session | None,
    settings: Settings,
) -> DeterministicEntityResolver:
    """Assemble the governed entity universe from durable ``AssetORM`` rows + live runtime graph."""
    by_id: dict[str, CanonicalEntity] = {}

    if session is not None:
        rows = session.execute(select(AssetORM).order_by(AssetORM.id)).scalars().all()
        for row in rows:
            ent_type = row.asset_class or "Asset"
            if row.issuer_id is not None and ent_type.lower() in {"fixed income", "fixed_income"}:
                ent_type = "Bond"
            by_id[row.id] = CanonicalEntity(
                entity_id=row.id,
                symbol=row.symbol or row.id,
                name=row.name or row.id,
                entity_type=ent_type,
            )

    try:
        runtime_graph = get_graph()
        assets_map = getattr(runtime_graph, "assets", None)
        if isinstance(assets_map, dict):
            for asset_id, asset in sorted(assets_map.items()):
                if asset_id in by_id:
                    continue
                raw_cls = getattr(asset, "asset_class", None)
                ent_type = (
                    str(raw_cls.value)
                    if raw_cls is not None and hasattr(raw_cls, "value")
                    else str(raw_cls or type(asset).__name__)
                )
                if type(asset).__name__ == "Bond" or getattr(asset, "issuer_id", None) is not None:
                    if ent_type.lower() in {"fixed income", "fixed_income"}:
                        ent_type = "Bond"
                by_id[str(asset_id)] = CanonicalEntity(
                    entity_id=str(asset_id),
                    symbol=str(getattr(asset, "symbol", asset_id)),
                    name=str(getattr(asset, "name", asset_id)),
                    entity_type=ent_type,
                )
    except Exception as exc:  # pragma: no cover - runtime graph may be unpublished during cold boot
        logger.debug("Skipping in-memory runtime graph during resolver assembly (%s)", type(exc).__name__)

    return DeterministicEntityResolver(
        by_id.values(),
        min_confidence_bp=settings.grac_ingestion_min_confidence_bp,
        min_tie_margin_bp=settings.grac_ingestion_min_tie_margin_bp,
    )


def build_runtime_pipeline(
    session: Session | None,
    settings: Settings,
    *,
    tenant_id: str,
    allow_fuzzy: bool = True,
    dry_run: bool = False,
) -> IngestionAirlockPipeline:
    """Construct an ``IngestionAirlockPipeline`` bound to verified tenant authority and settings."""
    resolver = build_entity_resolver_from_session(session, settings)
    ledger = QuarantineLedger() if dry_run else get_shared_quarantine_ledger(settings)
    return IngestionAirlockPipeline(
        entity_resolver=resolver,
        normalizer=DirtyRecordNormalizer(),
        quarantine_ledger=ledger,
        max_packet_bytes=settings.grac_ingestion_max_packet_bytes,
        max_batch_bytes=settings.grac_ingestion_max_batch_bytes,
        max_batch_records=settings.grac_ingestion_max_batch_records,
        allow_fuzzy=allow_fuzzy,
        tenant_id=tenant_id,
    )


def _item_to_response(item: IngestionItemOutcome) -> IngestionItemResponse:
    return IngestionItemResponse(
        outcome=item.outcome,
        raw_packet_sha256=item.raw_packet_sha256,
        assertion_id=item.assertion_id,
        evidence_id=item.evidence_id,
        subject_id=item.subject_id,
        object_id=item.object_id,
        predicate_id=item.predicate_id,
        confidence_bp=item.confidence_bp,
        confidence_method=item.confidence_method,
        quarantine_receipt_id=item.quarantine_receipt_id,
        quarantine_reason=item.quarantine_reason,
        header_repairs=list(item.header_repairs),
    )


def _batch_to_response(report: IngestionBatchReport) -> IngestionBatchResponse:
    return IngestionBatchResponse(
        source_id=report.source_id,
        transport=report.transport,
        total_count=report.total_count,
        proposed_count=report.proposed_count,
        idempotent_reuse_count=report.idempotent_reuse_count,
        dry_run_valid_count=report.dry_run_valid_count,
        quarantined_count=report.quarantined_count,
        items=[_item_to_response(item) for item in report.items],
    )


def _receipt_to_response(receipt: QuarantineReceipt) -> QuarantineReceiptResponse:
    return QuarantineReceiptResponse(
        schema_version=receipt.schema_version,
        receipt_id=receipt.receipt_id,
        sequence=receipt.sequence,
        recorded_at_utc=receipt.recorded_at_utc,
        source_id=receipt.source_id,
        transport=receipt.transport,
        raw_packet_sha256=receipt.raw_packet_sha256,
        reason_code=receipt.reason_code,
        diagnostics=list(receipt.diagnostics),
        candidates=[
            QuarantineCandidateResponse(entity_id=c.entity_id, score_bp=c.score_bp, tier=c.tier)
            for c in receipt.candidates
        ],
        prev_receipt_sha256=receipt.prev_receipt_sha256,
        receipt_sha256=receipt.receipt_sha256,
    )


async def _read_bounded_request_body(request: Request, *, max_bytes: int) -> bytes:
    """Stream request chunks with an incremental byte ceiling to block memory-exhaustion attacks."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"Payload exceeds maximum allowed size ({max_bytes} bytes).",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _begin_batch_idempotency_reservation(
    *,
    normalized_idem_key: str,
    actor: str,
    fingerprint: str,
) -> tuple[bool, IngestionBatchResponse | None, str | None]:
    """Reserve or replay an idempotency key for batch ingestion, preserving private headers on errors."""
    try:
        reservation = ingestion_idempotency_store.begin_reservation(
            scope=_INGEST_BATCH_IDEMPOTENCY_SCOPE,
            actor=actor,
            key=normalized_idem_key,
            fingerprint=fingerprint,
            response_model=IngestionBatchResponse,
        )
    except IdempotencyConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc
    except IdempotencyStoreSaturatedError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc
    if reservation.is_replay:
        if isinstance(reservation.response, IngestionBatchResponse):
            return True, reservation.response, reservation.reservation_id
        return True, IngestionBatchResponse.model_validate(reservation.response), reservation.reservation_id
    return False, None, reservation.reservation_id


def _abort_batch_idempotency_safe(*, normalized_idem_key: str | None, actor: str, reservation_id: str | None) -> None:
    """Release a batch idempotency reservation without masking the underlying error on Redis outage."""
    if normalized_idem_key is None or reservation_id is None:
        return
    try:
        ingestion_idempotency_store.abort(
            scope=_INGEST_BATCH_IDEMPOTENCY_SCOPE,
            actor=actor,
            key=normalized_idem_key,
            reservation_id=reservation_id,
        )
    except SharedStateUnavailableError:
        logger.error(
            "Shared idempotency abort failed after batch ingestion error (key=%s).",
            normalized_idem_key,
        )


def _complete_batch_idempotency_safe(
    *,
    normalized_idem_key: str | None,
    actor: str,
    fingerprint: str,
    result: IngestionBatchResponse,
    reservation_id: str | None,
) -> None:
    """Record a completed batch response without aborting or failing a committed DB mutation."""
    if normalized_idem_key is None or reservation_id is None:
        return
    try:
        ingestion_idempotency_store.complete(
            scope=_INGEST_BATCH_IDEMPOTENCY_SCOPE,
            actor=actor,
            key=normalized_idem_key,
            fingerprint=fingerprint,
            response=result,
            reservation_id=reservation_id,
        )
    except (SharedStateUnavailableError, IdempotencyStoreSaturatedError) as exc:
        logger.error(
            "Batch ingestion succeeded durably but idempotency completion failed (%s); "
            "preserving committed outcome without aborting.",
            type(exc).__name__,
        )


def _consume_detached_batch_exception(done_fut: asyncio.Future[IngestionBatchResponse]) -> None:
    """Consume exceptions on detached in-flight batch worker futures after HTTP cancellation."""
    if not done_fut.cancelled():
        done_fut.exception()


@router.post("/api/ingestion/batches", response_model=IngestionBatchResponse)
async def ingest_json_batch(
    request: Request,
    response: Response,
    principal: Annotated[AuthenticatedCommandPrincipal, Depends(get_primary_command_principal)],
    source_id: Annotated[str, Query(min_length=1, max_length=64)] = "rest_api",
    dry_run: Annotated[bool, Query()] = False,
    allow_fuzzy: Annotated[bool, Query()] = True,
    default_effective_from: Annotated[datetime | None, Query()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> IngestionBatchResponse:
    """Ingest a JSON batch of clean or messy records into GRAC ``Proposed`` assertions."""
    _apply_private_cache_headers(response)
    _reject_if_runtime_draining()
    settings = get_settings()
    enforce_assertion_proposer_rbac(principal.user, settings, request=request)
    try:
        safe_source = validate_source_identifier(source_id)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid source_id",
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc

    authority_scope = await to_thread.run_sync(
        functools.partial(
            resolve_tenant_private_authority,
            principal,
            classification_source=f"api:ingestion:batch:{safe_source}",
            x_tenant_id_headers=request.headers.getlist("x-tenant-id"),
        )
    )
    verified_tenant = _require_scope_tenant_id(authority_scope)
    idempotency_actor = f"{authority_scope.resource_class}:{verified_tenant}:{authority_scope.principal_id}"

    try:
        normalized_idem_key = normalize_idempotency_key(idempotency_key)
    except InvalidIdempotencyKeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc

    raw_bytes = await _read_bounded_request_body(request, max_bytes=settings.grac_ingestion_max_batch_bytes)
    req_fingerprint = fingerprint_request(
        authority_scope.resource_class,
        verified_tenant,
        safe_source,
        str(dry_run),
        str(allow_fuzzy),
        default_effective_from.isoformat() if default_effective_from is not None else "",
        compute_raw_sha256(raw_bytes),
    )

    reservation_id: str | None = None
    if normalized_idem_key is not None:
        is_replay, cached_response, reservation_id = await to_thread.run_sync(
            functools.partial(
                _begin_batch_idempotency_reservation,
                normalized_idem_key=normalized_idem_key,
                actor=idempotency_actor,
                fingerprint=req_fingerprint,
            )
        )
        if is_replay and cached_response is not None:
            return cached_response

    worker_launched = False
    try:
        proposer_ctx = build_proposer_authority_context(
            authority_scope.principal_id,
            correlation_id=request.headers.get("x-correlation-id"),
        )

        def _run_batch_sync() -> IngestionBatchResponse:
            with ReservationLeaseKeeper(
                ingestion_idempotency_store,
                scope=_INGEST_BATCH_IDEMPOTENCY_SCOPE,
                actor=idempotency_actor,
                key=normalized_idem_key or "",
                fingerprint=req_fingerprint,
                reservation_id=reservation_id if normalized_idem_key is not None else None,
            ):
                try:
                    with _assertion_repository_session() as session:
                        pipeline = build_runtime_pipeline(
                            session,
                            settings,
                            tenant_id=verified_tenant,
                            allow_fuzzy=allow_fuzzy,
                            dry_run=dry_run,
                        )
                        report = pipeline.ingest_raw_json_batch(
                            raw_bytes,
                            source_id=safe_source,
                            transport="rest_batch",
                            proposer_ctx=proposer_ctx,
                            session=None if dry_run else session,
                            authority_scope=authority_scope,
                            default_effective_from=default_effective_from,
                            dry_run=dry_run,
                        )
                        result = _batch_to_response(report)
                except BaseException:
                    _abort_batch_idempotency_safe(
                        normalized_idem_key=normalized_idem_key,
                        actor=idempotency_actor,
                        reservation_id=reservation_id,
                    )
                    raise

            _complete_batch_idempotency_safe(
                normalized_idem_key=normalized_idem_key,
                actor=idempotency_actor,
                fingerprint=req_fingerprint,
                result=result,
                reservation_id=reservation_id,
            )
            return result

        loop = asyncio.get_running_loop()
        ctx = contextvars.copy_context()
        worker_future = loop.run_in_executor(None, ctx.run, _run_batch_sync)
        worker_launched = True
        worker_future.add_done_callback(_consume_detached_batch_exception)
    except BaseException:
        if not worker_launched and normalized_idem_key is not None and reservation_id is not None:
            await to_thread.run_sync(
                functools.partial(
                    _abort_batch_idempotency_safe,
                    normalized_idem_key=normalized_idem_key,
                    actor=idempotency_actor,
                    reservation_id=reservation_id,
                )
            )
        raise

    return await asyncio.shield(worker_future)


@router.post("/api/ingestion/packets/stream", response_model=IngestionBatchResponse)
async def ingest_ndjson_packet_stream(
    request: Request,
    response: Response,
    principal: Annotated[AuthenticatedCommandPrincipal, Depends(get_primary_command_principal)],
    source_id: Annotated[str, Query(min_length=1, max_length=64)] = "ndjson_stream",
    dry_run: Annotated[bool, Query()] = False,
    allow_fuzzy: Annotated[bool, Query()] = True,
    default_effective_from: Annotated[datetime | None, Query()] = None,
) -> IngestionBatchResponse:
    """Ingest a chunked/streaming NDJSON packet body with per-line framing and byte limits."""
    _apply_private_cache_headers(response)
    _reject_if_runtime_draining()
    settings = get_settings()
    enforce_assertion_proposer_rbac(principal.user, settings, request=request)
    try:
        safe_source = validate_source_identifier(source_id)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid source_id",
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc

    authority_scope = await to_thread.run_sync(
        functools.partial(
            resolve_tenant_private_authority,
            principal,
            classification_source=f"api:ingestion:stream:{safe_source}",
            x_tenant_id_headers=request.headers.getlist("x-tenant-id"),
        )
    )
    verified_tenant = _require_scope_tenant_id(authority_scope)

    raw_body = await _read_bounded_request_body(request, max_bytes=settings.grac_ingestion_max_batch_bytes)
    lines = raw_body.splitlines()

    proposer_ctx = build_proposer_authority_context(
        authority_scope.principal_id,
        correlation_id=request.headers.get("x-correlation-id"),
    )

    def _run_ndjson_sync() -> IngestionBatchResponse:
        with _assertion_repository_session() as session:
            pipeline = build_runtime_pipeline(
                session,
                settings,
                tenant_id=verified_tenant,
                allow_fuzzy=allow_fuzzy,
                dry_run=dry_run,
            )
            report = pipeline.ingest_ndjson_lines(
                lines,
                source_id=safe_source,
                transport="ndjson_stream",
                proposer_ctx=proposer_ctx,
                session=None if dry_run else session,
                authority_scope=authority_scope,
                default_effective_from=default_effective_from,
                dry_run=dry_run,
            )
            return _batch_to_response(report)

    return await asyncio.to_thread(_run_ndjson_sync)


def _webhook_authority_denial_reason(exc: HTTPException) -> str:
    """Return a sanitized security-audit reason code for a webhook authority HTTPException."""
    if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
        return "webhook_authority_unavailable"
    if exc.status_code == status.HTTP_400_BAD_REQUEST:
        return "webhook_tenant_header_malformed"
    if exc.detail == "Cross-tenant access denied.":
        return "webhook_tenant_header_mismatch"
    return "webhook_tenant_mapping_unconfigured"


def _has_duplicate_webhook_secrets(secrets_by_id: dict[str, str]) -> bool:
    """Return True when two configured webhook sources share the same HMAC secret fingerprint."""
    fingerprints = {credential_fingerprint(secret) for secret in secrets_by_id.values()}
    return len(fingerprints) != len(secrets_by_id)


def _load_unique_webhook_secrets(settings: Settings, *, request: Request, safe_source: str) -> dict[str, str]:
    """Load configured webhook HMAC secrets and fail closed on empty, invalid, or reused secrets."""
    try:
        secrets_by_id = settings.grac_ingestion_hmac_secrets
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook HMAC secrets are misconfigured",
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc

    if not secrets_by_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook HMAC verification is not configured",
            headers=_PRIVATE_INGESTION_HEADERS,
        )

    if _has_duplicate_webhook_secrets(secrets_by_id):
        _log_security_event(
            _SecurityAuditEvent(
                event_slug=_SECURITY_AUDIT_ACCESS_DENIED,
                attempted_username=f"webhook:{safe_source}",
                request=request,
                metadata={"reason": "webhook_ambiguous_shared_hmac_secret"},
                level=logging.ERROR,
            )
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook HMAC secrets are misconfigured",
            headers=_PRIVATE_INGESTION_HEADERS,
        )
    return secrets_by_id


@router.post("/api/ingestion/webhooks/{source_id}", response_model=IngestionBatchResponse)
async def ingest_signed_webhook(
    source_id: str,
    request: Request,
    response: Response,
    signature: Annotated[str | None, Header(alias="X-Ingestion-Signature-256")] = None,
    timestamp_hdr: Annotated[str | None, Header(alias="X-Ingestion-Timestamp")] = None,
    nonce_hdr: Annotated[str | None, Header(alias="X-Ingestion-Nonce")] = None,
) -> IngestionBatchResponse:
    """Verify HMAC-SHA256 + timestamp + single-use nonce and T1 service-principal tenant authority.

    Unsigned query parameters are rejected fail-closed; ingestion uses server-defined defaults
    (``dry_run=False``, ``allow_fuzzy=True``, ``default_effective_from=None``). Single-use
    nonces are consumed before authority/DB execution and are never released after validation;
    callers retrying after a transient ``503`` must re-sign with a fresh nonce and timestamp.
    """
    _apply_private_cache_headers(response)
    _reject_if_runtime_draining()
    settings = get_settings()
    try:
        safe_source = validate_source_identifier(source_id)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid source_id",
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc

    if request.query_params:
        _log_security_event(
            _SecurityAuditEvent(
                event_slug=_SECURITY_AUDIT_ACCESS_DENIED,
                attempted_username=f"webhook:{safe_source}",
                request=request,
                metadata={"reason": "webhook_unsigned_query_params_rejected"},
                level=logging.WARNING,
            )
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Query parameters are not permitted on signed webhook endpoints",
            headers=_PRIVATE_INGESTION_HEADERS,
        )

    secrets_by_id = _load_unique_webhook_secrets(settings, request=request, safe_source=safe_source)

    raw_bytes = await _read_bounded_request_body(request, max_bytes=settings.grac_ingestion_max_batch_bytes)

    try:
        await to_thread.run_sync(
            functools.partial(
                verify_hmac_envelope,
                SignedPacketVerificationRequest(
                    source_id=safe_source,
                    signature_header=signature or "",
                    timestamp_raw=timestamp_hdr or "",
                    nonce=nonce_hdr or "",
                    payload_bytes=raw_bytes,
                    secrets_by_id=secrets_by_id,
                    replay_cache=_shared_replay_cache,
                    replay_window_seconds=settings.grac_ingestion_replay_window_seconds,
                ),
            )
        )
    except SignatureVerificationError as exc:
        _log_security_event(
            _SecurityAuditEvent(
                event_slug=_SECURITY_AUDIT_ACCESS_DENIED,
                attempted_username=f"webhook:{safe_source}",
                request=request,
                metadata={"reason": exc.reason_code},
                level=logging.WARNING,
            )
        )
        if exc.reason_code in {"replay_backend_unavailable", "replay_cache_capacity_exhausted"}:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Shared replay coordination unavailable",
                headers=_PRIVATE_INGESTION_HEADERS,
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Webhook signature verification failed",
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc

    try:
        authority_scope = await to_thread.run_sync(
            functools.partial(
                resolve_webhook_service_authority,
                secrets_by_id[safe_source],
                source_id=safe_source,
                x_tenant_id_headers=request.headers.getlist("x-tenant-id"),
            )
        )
    except HTTPException as exc:
        _log_security_event(
            _SecurityAuditEvent(
                event_slug=_SECURITY_AUDIT_ACCESS_DENIED,
                attempted_username=f"webhook:{safe_source}",
                request=request,
                metadata={
                    "reason": _webhook_authority_denial_reason(exc),
                    "status_code": exc.status_code,
                },
                level=logging.WARNING,
            )
        )
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.detail,
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc

    verified_tenant = _require_scope_tenant_id(authority_scope)
    proposer_ctx = build_proposer_authority_context(
        authority_scope.principal_id,
        correlation_id=request.headers.get("x-correlation-id"),
    )

    def _run_webhook_sync() -> IngestionBatchResponse:
        with _assertion_repository_session() as session:
            pipeline = build_runtime_pipeline(
                session,
                settings,
                tenant_id=verified_tenant,
                allow_fuzzy=True,
                dry_run=False,
            )
            report = pipeline.ingest_raw_json_batch(
                raw_bytes,
                source_id=safe_source,
                transport="webhook",
                proposer_ctx=proposer_ctx,
                session=session,
                authority_scope=authority_scope,
                default_effective_from=None,
                dry_run=False,
            )
            return _batch_to_response(report)

    try:
        return await asyncio.to_thread(_run_webhook_sync)
    except TenantAuthorityUnavailableError as exc:
        record_auth_access_denied("tenant_boundary")
        _log_security_event(
            _SecurityAuditEvent(
                event_slug=_SECURITY_AUDIT_ACCESS_DENIED,
                attempted_username=f"webhook:{safe_source}",
                request=request,
                metadata={"reason": "webhook_authority_unavailable", "status_code": 503},
                level=logging.WARNING,
            )
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Tenant identity authority is unavailable",
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc
    except ResourceAccessDeniedError as exc:
        record_auth_access_denied("tenant_boundary")
        _log_security_event(
            _SecurityAuditEvent(
                event_slug=_SECURITY_AUDIT_ACCESS_DENIED,
                attempted_username=f"webhook:{safe_source}",
                request=request,
                metadata={"reason": "webhook_authority_denied", "status_code": 403},
                level=logging.WARNING,
            )
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Webhook source lacks active tenant authority.",
            headers=_PRIVATE_INGESTION_HEADERS,
        ) from exc


def _authenticate_websocket_proposer(
    websocket: WebSocket,
    settings: Settings,
    *,
    source_id: str,
) -> ResourceAuthorityScope | None:
    """Authenticate Bearer JWT and resolve verified current singleton tenant authority for WebSocket."""
    if any(k.lower() in {"token", "access_token", "jwt", "auth"} for k in websocket.query_params):
        return None
    auth_headers = websocket.headers.getlist("authorization")
    if len(auth_headers) != 1:
        return None
    match = _BEARER_RE.fullmatch(auth_headers[0].strip())
    if match is None:
        return None
    token = match.group("token")
    try:
        principal = authenticate_bearer_token_string(token, request=None)
        enforce_assertion_proposer_rbac(principal.user, settings, request=None)
        return resolve_tenant_private_authority(
            principal,
            classification_source=f"api:ingestion:websocket:{source_id}",
            x_tenant_id_headers=websocket.headers.getlist("x-tenant-id"),
        )
    except (HTTPException, ResourceAccessDeniedError, TenantAuthorityUnavailableError):
        return None


async def _close_websocket_if_draining(websocket: WebSocket) -> bool:
    """Close a WebSocket with 1012 and return True when the runtime is shutting down."""
    if not is_runtime_shutting_down():
        return False
    await websocket.close(code=status.WS_1012_SERVICE_RESTART)
    return True


@router.websocket("/api/ingestion/ws/packets")
async def ingest_websocket_packets(
    websocket: WebSocket,
    source_id: str = "websocket_stream",
    allow_fuzzy: bool = True,
) -> None:
    """Accept persistent authenticated WebSocket real-time packet streams."""
    if await _close_websocket_if_draining(websocket):
        return
    settings = get_settings()
    try:
        safe_source = validate_source_identifier(source_id)
    except Exception:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    initial_scope = await to_thread.run_sync(
        functools.partial(
            _authenticate_websocket_proposer,
            websocket,
            settings,
            source_id=safe_source,
        )
    )
    if initial_scope is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    proposer_ctx = build_proposer_authority_context(
        initial_scope.principal_id,
        correlation_id=websocket.headers.get("x-correlation-id"),
    )

    def _run_ws_packet_sync(packet_bytes: bytes, frame_scope: ResourceAuthorityScope) -> dict[str, object]:
        frame_tenant = _require_scope_tenant_id(frame_scope)
        with _assertion_repository_session() as session:
            ws_pipeline = build_runtime_pipeline(
                session,
                settings,
                tenant_id=frame_tenant,
                allow_fuzzy=allow_fuzzy,
            )
            outcome = ws_pipeline.ingest_raw_packet(
                packet_bytes,
                source_id=safe_source,
                transport="websocket",
                proposer_ctx=proposer_ctx,
                session=session,
                authority_scope=frame_scope,
            )
            return _item_to_response(outcome).model_dump()

    window_started = time.monotonic()
    packets_in_window = 0

    try:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect" or await _close_websocket_if_draining(websocket):
                break

            # Re-verify token expiry/revocation, proposer RBAC, and unchanged tenant binding before each packet.
            frame_scope = await asyncio.to_thread(
                _authenticate_websocket_proposer,
                websocket,
                settings,
                source_id=safe_source,
            )
            if frame_scope is None or (
                frame_scope.principal_id,
                frame_scope.tenant_id,
                frame_scope.resource_class,
            ) != (
                initial_scope.principal_id,
                initial_scope.tenant_id,
                initial_scope.resource_class,
            ):
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                return

            now = time.monotonic()
            if now - window_started >= _WS_WINDOW_SECONDS:
                window_started = now
                packets_in_window = 0
            packets_in_window += 1
            if packets_in_window > _WS_MAX_PACKETS_PER_WINDOW:
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                return

            if message.get("bytes") is not None:
                raw_packet = bytes(message["bytes"])
            elif message.get("text") is not None:
                raw_packet = str(message["text"]).encode("utf-8", errors="surrogatepass")
            else:
                continue

            payload = await asyncio.to_thread(_run_ws_packet_sync, raw_packet, frame_scope)
            await websocket.send_json(payload)
    except WebSocketDisconnect:
        return


@router.get("/api/ingestion/quarantine", response_model=QuarantineInspectionResponse)
def inspect_quarantine_ledger(
    request: Request,
    response: Response,
    principal: Annotated[AuthenticatedCommandPrincipal, Depends(get_primary_command_principal)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> QuarantineInspectionResponse:
    """Operator-only read endpoint returning recent digest-only quarantine receipts & chain proof."""
    _apply_private_cache_headers(response)
    settings = get_settings()
    get_current_rebuild_operator_user(
        current_user=principal.user,
        settings=settings,
        request=request,
    )
    authority_scope = resolve_tenant_private_authority(
        principal,
        classification_source="api:ingestion:quarantine:read",
        x_tenant_id_headers=request.headers.getlist("x-tenant-id"),
    )
    ledger = get_shared_quarantine_ledger(settings)
    is_valid, verified_count, err = ledger.verify_integrity()
    receipts = ledger.recent_receipts(limit=limit, tenant_id=authority_scope.tenant_id)
    return QuarantineInspectionResponse(
        chain_valid=is_valid,
        verified_receipt_count=verified_count,
        verification_error=err,
        head_sha256=ledger.head_sha256,
        total_sequence=ledger.total_sequence,
        receipts=[_receipt_to_response(r) for r in receipts],
    )


@router.post("/api/ingestion/staging", response_model=AirlockStageItemResponse)
def stage_airlock_item(
    payload: AirlockStageItemRequest,
    request: Request,
    response: Response,
    principal: Annotated[AuthenticatedCommandPrincipal, Depends(get_primary_command_principal)],
    staging_repo: Annotated[AirlockStagingRepository, Depends(get_airlock_staging_repository)],
) -> AirlockStageItemResponse:
    """Stage a metadata-only item in the tenant-isolated ADR 0014 airlock staging store."""
    _apply_private_cache_headers(response)
    _reject_if_runtime_draining()
    enforce_assertion_proposer_rbac(principal.user, get_settings(), request=request)
    authority_scope, _ = resolve_staging_tenant_authority(
        principal,
        classification_source="api:ingestion:staging:create",
        x_tenant_id_headers=request.headers.getlist("x-tenant-id"),
    )
    verified_tenant = _require_scope_tenant_id(authority_scope)
    staging_tenant = StagingTenantBinding(authority_scope)
    try:
        create_req = AirlockStagingCreate(
            tenant_id=verified_tenant,
            delivery_key=payload.delivery_key,
            raw_packet_sha256=payload.raw_packet_sha256,
            source_id=payload.source_id,
            actor_id=authority_scope.principal_id,
            payload_metadata=payload.payload_metadata,
            envelope_digest_sha256=payload.envelope_digest_sha256,
            staging_id=payload.staging_id,
            initial_state=payload.initial_state,
        )
        item = staging_repo.stage_item(create_req, tenant_binding=staging_tenant)
        return _staging_item_to_response(item)
    except Exception as exc:
        _raise_airlock_error(exc)


def _validate_proposal_matches_approved_metadata(
    item: AirlockStagingItem,
    payload: AirlockStagingEmitRequest,
) -> None:
    """Reject any emit field that contradicts the approved immutable staging metadata."""
    meta = item.payload_metadata
    mismatches: list[str] = []
    for field_name in _METADATA_PROPOSAL_EXACT_FIELDS:
        if field_name in meta and meta[field_name] != getattr(payload, field_name):
            mismatches.append(field_name)

    for dt_field in ("effective_from", "effective_to"):
        if dt_field not in meta:
            continue
        staged_raw = meta[dt_field]
        payload_dt: datetime | None = getattr(payload, dt_field)
        if staged_raw is None:
            if payload_dt is not None:
                mismatches.append(dt_field)
            continue
        if not isinstance(staged_raw, str) or payload_dt is None:
            mismatches.append(dt_field)
            continue
        normalized_raw = staged_raw[:-1] + "+00:00" if staged_raw.endswith(("Z", "z")) else staged_raw
        try:
            staged_dt = datetime.fromisoformat(normalized_raw)
            if staged_dt.utcoffset() is None:
                staged_dt = staged_dt.replace(tzinfo=timezone.utc)
            staged_utc = staged_dt.astimezone(timezone.utc)
            payload_utc = payload_dt.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            mismatches.append(dt_field)
            continue
        if staged_utc != payload_utc:
            mismatches.append(dt_field)

    if mismatches:
        raise AirlockConflictError(
            f"emit payload does not match approved staging metadata for fields: {', '.join(mismatches)}"
        )


@router.get("/api/ingestion/staging", response_model=AirlockStagingListResponse)
def list_airlock_staging_items(
    request: Request,
    response: Response,
    principal: Annotated[AuthenticatedCommandPrincipal, Depends(get_primary_command_principal)],
    staging_repo: Annotated[AirlockStagingRepository, Depends(get_airlock_staging_repository)],
    state: Annotated[AirlockStagingState | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AirlockStagingListResponse:
    """List ADR 0014 airlock staging items strictly scoped to the caller's verified tenant."""
    _apply_private_cache_headers(response)
    enforce_assertion_proposer_rbac(principal.user, get_settings(), request=request)
    authority_scope, _ = resolve_staging_tenant_authority(
        principal,
        classification_source="api:ingestion:staging:list",
        x_tenant_id_headers=request.headers.getlist("x-tenant-id"),
    )
    _require_scope_tenant_id(authority_scope)
    staging_tenant = StagingTenantBinding(authority_scope)
    try:
        items, total = staging_repo.list_items(
            tenant_id=staging_tenant,
            state=state,
            limit=limit,
            offset=offset,
        )
        return AirlockStagingListResponse(
            items=[_staging_item_to_response(item) for item in items],
            total=total,
            limit=limit,
            offset=offset,
        )
    except Exception as exc:
        _raise_airlock_error(exc)


@router.get("/api/ingestion/staging/{staging_id}", response_model=AirlockStageItemResponse)
def get_airlock_staging_item(
    staging_id: str,
    request: Request,
    response: Response,
    principal: Annotated[AuthenticatedCommandPrincipal, Depends(get_primary_command_principal)],
    staging_repo: Annotated[AirlockStagingRepository, Depends(get_airlock_staging_repository)],
) -> AirlockStageItemResponse:
    """Fetch one ADR 0014 airlock staging item strictly scoped to the caller's verified tenant."""
    _apply_private_cache_headers(response)
    enforce_assertion_proposer_rbac(principal.user, get_settings(), request=request)
    authority_scope, _ = resolve_staging_tenant_authority(
        principal,
        classification_source="api:ingestion:staging:get",
        x_tenant_id_headers=request.headers.getlist("x-tenant-id"),
    )
    _require_scope_tenant_id(authority_scope)
    staging_tenant = StagingTenantBinding(authority_scope)
    try:
        item = staging_repo.get_item(tenant_id=staging_tenant, staging_id=staging_id)
    except Exception as exc:
        _raise_airlock_error(exc)
    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"airlock staging item {staging_id!r} not found",
            headers=_PRIVATE_INGESTION_HEADERS,
        )
    return _staging_item_to_response(item)


@router.post("/api/ingestion/staging/{staging_id}/decision", response_model=AirlockStageItemResponse)
def decide_airlock_staging_item(
    staging_id: str,
    payload: AirlockStagingDecisionRequest,
    request: Request,
    response: Response,
    principal: Annotated[AuthenticatedCommandPrincipal, Depends(get_primary_command_principal)],
    staging_repo: Annotated[AirlockStagingRepository, Depends(get_airlock_staging_repository)],
) -> AirlockStageItemResponse:
    """Apply an authorized reviewer decision (approve/reject/revoke/supersede) to a staged item."""
    _apply_private_cache_headers(response)
    _reject_if_runtime_draining()
    reviewer = get_current_rebuild_operator_user(
        current_user=principal.user,
        settings=get_settings(),
        request=request,
    )
    authority_scope, _ = resolve_staging_tenant_authority(
        principal,
        classification_source="api:ingestion:staging:decision",
        x_tenant_id_headers=request.headers.getlist("x-tenant-id"),
    )
    _require_scope_tenant_id(authority_scope)
    staging_tenant = StagingTenantBinding(authority_scope)
    reviewer_role: AuthorityRole = "retractor" if payload.decision == "revoke" else "acceptor"
    reviewer_ctx = _authority_context(reviewer.username, reviewer_role, request)
    decision_handlers = {
        "approve": staging_repo.approve_for_emission,
        "reject": staging_repo.reject_item,
        "revoke": staging_repo.revoke_item,
        "supersede": staging_repo.supersede_item,
    }
    handler = decision_handlers[payload.decision]
    try:
        updated = handler(
            tenant_id=staging_tenant,
            staging_id=staging_id,
            reviewer_ctx=reviewer_ctx,
            rationale=payload.rationale,
        )
        return _staging_item_to_response(updated)
    except Exception as exc:
        _raise_airlock_error(exc)


@router.post("/api/ingestion/staging/{delivery_key}/emit", response_model=AirlockStagingEmitResponse)
def emit_airlock_staging_item(
    delivery_key: str,
    payload: AirlockStagingEmitRequest,
    request: Request,
    response: Response,
    principal: Annotated[AuthenticatedCommandPrincipal, Depends(get_primary_command_principal)],
    staging_repo: Annotated[AirlockStagingRepository, Depends(get_airlock_staging_repository)],
) -> AirlockStagingEmitResponse:
    """Execute the idempotent two-step outbox handoff from ADR 0014 staging into GRAC ``Proposed``."""
    _apply_private_cache_headers(response)
    _reject_if_runtime_draining()
    enforce_assertion_proposer_rbac(principal.user, get_settings(), request=request)
    authority_scope, _ = resolve_staging_tenant_authority(
        principal,
        classification_source="api:ingestion:staging:emit",
        x_tenant_id_headers=request.headers.getlist("x-tenant-id"),
    )
    _require_scope_tenant_id(authority_scope)
    staging_tenant = StagingTenantBinding(authority_scope)
    proposer_ctx = _authority_context(authority_scope.principal_id, "proposer", request)

    def _build_proposal(item: AirlockStagingItem, target_assertion_id: str) -> AssertionProposal:
        """Build an ``AssertionProposal`` verified against approved immutable staging metadata."""
        _validate_proposal_matches_approved_metadata(item, payload)
        return AssertionProposal(
            assertion_id=target_assertion_id,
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

    with _assertion_repository_session() as graph_session:
        graph_repo = ScopedAssertionRepository(graph_session, authority_scope)
        try:
            emitted_item, assertion, event, action = staging_repo.emit_approved_to_grac_with_outcome(
                tenant_id=staging_tenant,
                delivery_key=delivery_key,
                proposal_builder=_build_proposal,
                proposer_ctx=proposer_ctx,
                graph_repo=graph_repo,
                commit_graph=graph_session.commit,
                expected_digest_sha256=payload.expected_digest_sha256,
            )
            current_state = event.to_state
            if action != "emit":
                current_read = graph_repo.get_as_of(
                    assertion.assertion_id,
                    known_at=_MAX_KNOWN_AT,
                    include_evidence_payloads=False,
                )
                if current_read is None:
                    raise AirlockConflictError("unable to verify live graph assertion state")
                current_state = current_read.as_of.state
            return AirlockStagingEmitResponse(
                staging_item=_staging_item_to_response(emitted_item),
                assertion_id=assertion.assertion_id,
                event_id=event.event_id,
                assertion_state=current_state,
                idempotent_replay=action != "emit",
            )
        except Exception as exc:
            _raise_airlock_error(exc)
