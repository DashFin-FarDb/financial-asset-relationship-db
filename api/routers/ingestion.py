"""FastAPI routes for the GRAC Ingestion Airlock (REST batch, NDJSON stream, HMAC webhook, WebSocket, Quarantine)."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime
from threading import RLock
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.config.settings import Settings, get_settings
from src.data.db_models import AssetORM
from src.ingestion.entity_resolver import CanonicalEntity, DeterministicEntityResolver
from src.ingestion.normalizer import DirtyRecordNormalizer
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
    is_json_batch_document,
    validate_source_identifier,
    verify_hmac_envelope,
)

from ..auth import (
    _SECURITY_AUDIT_ACCESS_DENIED,
    User,
    _build_credentials_exception,
    _build_expired_exception,
    _decode_token_claims,
    _log_security_event,
    _SecurityAuditEvent,
    enforce_assertion_proposer_rbac,
    get_current_active_user,
    get_current_rebuild_operator_user,
    get_user,
)
from ..graph_lifecycle import get_graph
from ..idempotency import (
    IdempotencyConflictError,
    IdempotencyStore,
    InvalidIdempotencyKeyError,
    fingerprint_request,
    normalize_idempotency_key,
)
from ..ingestion_models import (
    IngestionBatchResponse,
    IngestionItemResponse,
    QuarantineCandidateResponse,
    QuarantineInspectionResponse,
    QuarantineReceiptResponse,
)
from ..tenant_context import DEFAULT_TENANT_ID, TenantContext, get_tenant_context, normalize_tenant_id
from .assertions import _assertion_repository_session

logger = logging.getLogger(__name__)
router = APIRouter()

_BEARER_RE = re.compile(r"^Bearer\s+(?P<token>\S+)$", flags=re.IGNORECASE)
_WS_MAX_PACKETS_PER_WINDOW = 120
_WS_WINDOW_SECONDS = 10.0

_airlock_state_lock = RLock()
_shared_quarantine_ledger: QuarantineLedger | None = None
_shared_quarantine_spool_key: str | None = None
_shared_replay_cache = NonceReplayCache()
ingestion_idempotency_store = IdempotencyStore()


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
    """Clear process-local replay, idempotency, and quarantine singletons for test isolation."""
    global _shared_quarantine_ledger, _shared_quarantine_spool_key
    with _airlock_state_lock:
        _shared_quarantine_ledger = None
        _shared_quarantine_spool_key = None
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
    allow_fuzzy: bool = True,
    tenant_id: str = DEFAULT_TENANT_ID,
) -> IngestionAirlockPipeline:
    """Construct an ``IngestionAirlockPipeline`` bound to current settings and entity universe."""
    resolver = build_entity_resolver_from_session(session, settings)
    return IngestionAirlockPipeline(
        entity_resolver=resolver,
        normalizer=DirtyRecordNormalizer(),
        quarantine_ledger=get_shared_quarantine_ledger(settings),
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


@router.post("/api/ingestion/batches", response_model=IngestionBatchResponse)
async def ingest_json_batch(
    request: Request,
    current_user: Annotated[User, Depends(get_current_active_user)],
    tenant_ctx: Annotated[TenantContext, Depends(get_tenant_context)],
    source_id: Annotated[str, Query(min_length=1, max_length=64)] = "rest_api",
    dry_run: Annotated[bool, Query()] = False,
    allow_fuzzy: Annotated[bool, Query()] = True,
    default_effective_from: Annotated[datetime | None, Query()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> IngestionBatchResponse:
    """Ingest a JSON batch of clean or messy records into GRAC ``Proposed`` assertions."""
    settings = get_settings()
    enforce_assertion_proposer_rbac(current_user, settings, request=request)
    idempotency_actor = f"{tenant_ctx.tenant_id}:{current_user.username}"

    try:
        safe_source = validate_source_identifier(source_id)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid source_id") from exc

    try:
        normalized_idem_key = normalize_idempotency_key(idempotency_key)
    except InvalidIdempotencyKeyError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    raw_bytes = await _read_bounded_request_body(request, max_bytes=settings.grac_ingestion_max_batch_bytes)
    req_fingerprint = fingerprint_request(
        safe_source,
        str(dry_run),
        str(allow_fuzzy),
        default_effective_from.isoformat() if default_effective_from is not None else "",
        compute_raw_sha256(raw_bytes),
    )

    if normalized_idem_key is not None:
        try:
            is_replay, cached = ingestion_idempotency_store.begin(
                scope="grac_ingest_batch",
                actor=idempotency_actor,
                key=normalized_idem_key,
                fingerprint=req_fingerprint,
            )
        except IdempotencyConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        if is_replay and isinstance(cached, IngestionBatchResponse):
            return cached

    proposer_ctx = build_proposer_authority_context(
        current_user.username,
        correlation_id=request.headers.get("x-correlation-id"),
    )

    def _run_batch_sync() -> IngestionBatchResponse:
        try:
            with _assertion_repository_session() as session:
                pipeline = build_runtime_pipeline(
                    session,
                    settings,
                    allow_fuzzy=allow_fuzzy,
                    tenant_id=tenant_ctx.tenant_id,
                )
                report = pipeline.ingest_raw_json_batch(
                    raw_bytes,
                    source_id=safe_source,
                    transport="rest_batch",
                    proposer_ctx=proposer_ctx,
                    session=None if dry_run else session,
                    default_effective_from=default_effective_from,
                    dry_run=dry_run,
                )
                result = _batch_to_response(report)
        except BaseException:
            if normalized_idem_key is not None:
                ingestion_idempotency_store.abort(
                    scope="grac_ingest_batch",
                    actor=idempotency_actor,
                    key=normalized_idem_key,
                )
            raise

        if normalized_idem_key is not None:
            ingestion_idempotency_store.complete(
                scope="grac_ingest_batch",
                actor=idempotency_actor,
                key=normalized_idem_key,
                fingerprint=req_fingerprint,
                response=result,
            )
        return result

    return await asyncio.to_thread(_run_batch_sync)


@router.post("/api/ingestion/packets/stream", response_model=IngestionBatchResponse)
async def ingest_ndjson_packet_stream(
    request: Request,
    current_user: Annotated[User, Depends(get_current_active_user)],
    _tenant_ctx: Annotated[TenantContext, Depends(get_tenant_context)],
    source_id: Annotated[str, Query(min_length=1, max_length=64)] = "ndjson_stream",
    dry_run: Annotated[bool, Query()] = False,
    allow_fuzzy: Annotated[bool, Query()] = True,
    default_effective_from: Annotated[datetime | None, Query()] = None,
) -> IngestionBatchResponse:
    """Ingest a chunked/streaming NDJSON packet body with per-line framing and byte limits."""
    settings = get_settings()
    enforce_assertion_proposer_rbac(current_user, settings, request=request)

    try:
        safe_source = validate_source_identifier(source_id)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid source_id") from exc

    raw_body = await _read_bounded_request_body(request, max_bytes=settings.grac_ingestion_max_batch_bytes)
    lines = raw_body.splitlines()

    proposer_ctx = build_proposer_authority_context(
        current_user.username,
        correlation_id=request.headers.get("x-correlation-id"),
    )

    def _run_ndjson_sync() -> IngestionBatchResponse:
        with _assertion_repository_session() as session:
            pipeline = build_runtime_pipeline(
                session,
                settings,
                allow_fuzzy=allow_fuzzy,
                tenant_id=_tenant_ctx.tenant_id,
            )
            report = pipeline.ingest_ndjson_lines(
                lines,
                source_id=safe_source,
                transport="ndjson_stream",
                proposer_ctx=proposer_ctx,
                session=None if dry_run else session,
                default_effective_from=default_effective_from,
                dry_run=dry_run,
            )
            return _batch_to_response(report)

    return await asyncio.to_thread(_run_ndjson_sync)


@router.post("/api/ingestion/webhooks/{source_id}", response_model=IngestionBatchResponse)
async def ingest_signed_webhook(
    source_id: str,
    request: Request,
    signature: Annotated[str | None, Header(alias="X-Ingestion-Signature-256")] = None,
    timestamp_hdr: Annotated[str | None, Header(alias="X-Ingestion-Timestamp")] = None,
    nonce_hdr: Annotated[str | None, Header(alias="X-Ingestion-Nonce")] = None,
) -> IngestionBatchResponse:
    """Verify HMAC-SHA256 + timestamp + single-use nonce and ingest webhook packet or batch."""
    settings = get_settings()
    try:
        safe_source = validate_source_identifier(source_id)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid source_id") from exc

    try:
        secrets_by_id = settings.grac_ingestion_hmac_secrets
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook HMAC secrets are misconfigured",
        ) from exc

    if not secrets_by_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook HMAC verification is not configured",
        )

    raw_bytes = await _read_bounded_request_body(request, max_bytes=settings.grac_ingestion_max_batch_bytes)

    try:
        verify_hmac_envelope(
            SignedPacketVerificationRequest(
                source_id=safe_source,
                signature_header=signature or "",
                timestamp_raw=timestamp_hdr or "",
                nonce=nonce_hdr or "",
                payload_bytes=raw_bytes,
                secrets_by_id=secrets_by_id,
                replay_cache=_shared_replay_cache,
                replay_window_seconds=settings.grac_ingestion_replay_window_seconds,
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
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Webhook signature verification failed",
        ) from exc

    proposer_ctx = build_proposer_authority_context(
        f"webhook:{safe_source}",
        correlation_id=request.headers.get("x-correlation-id"),
    )
    stripped = raw_bytes.lstrip()

    def _run_webhook_sync() -> IngestionBatchResponse:
        with _assertion_repository_session() as session:
            pipeline = build_runtime_pipeline(session, settings)
            if stripped.startswith(b"[") or is_json_batch_document(raw_bytes):
                report = pipeline.ingest_raw_json_batch(
                    raw_bytes,
                    source_id=safe_source,
                    transport="webhook",
                    proposer_ctx=proposer_ctx,
                    session=session,
                )
            else:
                item = pipeline.ingest_raw_packet(
                    raw_bytes,
                    source_id=safe_source,
                    transport="webhook",
                    proposer_ctx=proposer_ctx,
                    session=session,
                )
                report = IngestionBatchReport(
                    source_id=safe_source,
                    transport="webhook",
                    total_count=1,
                    proposed_count=1 if item.outcome == "proposed" else 0,
                    idempotent_reuse_count=1 if item.outcome == "idempotent_reuse" else 0,
                    dry_run_valid_count=0,
                    quarantined_count=1 if item.outcome == "quarantined" else 0,
                    items=(item,),
                )
            return _batch_to_response(report)

    return await asyncio.to_thread(_run_webhook_sync)


def _authenticate_websocket_proposer(websocket: WebSocket, settings: Settings) -> User | None:
    """Authenticate Bearer JWT from WebSocket headers; refuse URL query-string tokens."""
    if any(k.lower() in {"token", "access_token", "jwt", "auth"} for k in websocket.query_params):
        return None
    auth_header = websocket.headers.get("authorization") or ""
    match = _BEARER_RE.fullmatch(auth_header.strip())
    if match is None:
        return None
    token = match.group("token")
    try:
        username, token_payload = _decode_token_claims(
            token=token,
            credentials_exception=_build_credentials_exception(),
            expired_exception=_build_expired_exception(),
            request=None,
        )
        user = get_user(username)
        if user is None or user.disabled:
            return None
        token_tenant = token_payload.get("tenant_id")
        if token_tenant is not None:
            if not isinstance(token_tenant, str) or not token_tenant.strip():
                return None
            user = user.model_copy(update={"tenant_id": token_tenant.strip().lower()})
        elif settings.tenant_isolation_enforced:
            return None
        get_tenant_context(
            current_user=user,
            settings=settings,
            x_tenant_id=websocket.headers.get("x-tenant-id"),
        )
        enforce_assertion_proposer_rbac(user, settings, request=None)
        return user
    except HTTPException:
        return None


@router.websocket("/api/ingestion/ws/packets")
async def ingest_websocket_packets(
    websocket: WebSocket,
    source_id: str = "websocket_stream",
    allow_fuzzy: bool = True,
) -> None:
    """Accept persistent authenticated WebSocket real-time packet streams."""
    settings = get_settings()
    try:
        safe_source = validate_source_identifier(source_id)
    except Exception:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    user = _authenticate_websocket_proposer(websocket, settings)
    if user is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    proposer_ctx = build_proposer_authority_context(
        user.username,
        correlation_id=websocket.headers.get("x-correlation-id"),
    )

    ws_tenant_id = normalize_tenant_id(getattr(user, "tenant_id", None))

    def _run_ws_packet_sync(packet_bytes: bytes) -> dict[str, object]:
        with _assertion_repository_session() as session:
            ws_pipeline = build_runtime_pipeline(
                session,
                settings,
                allow_fuzzy=allow_fuzzy,
                tenant_id=ws_tenant_id,
            )
            outcome = ws_pipeline.ingest_raw_packet(
                packet_bytes,
                source_id=safe_source,
                transport="websocket",
                proposer_ctx=proposer_ctx,
                session=session,
            )
            return _item_to_response(outcome).model_dump()

    window_started = time.monotonic()
    packets_in_window = 0

    try:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break

            # Re-verify token expiry/revocation and proposer RBAC before processing each packet.
            if await asyncio.to_thread(_authenticate_websocket_proposer, websocket, settings) is None:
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

            payload = await asyncio.to_thread(_run_ws_packet_sync, raw_packet)
            await websocket.send_json(payload)
    except WebSocketDisconnect:
        return


@router.get("/api/ingestion/quarantine", response_model=QuarantineInspectionResponse)
def inspect_quarantine_ledger(
    request: Request,
    current_user: Annotated[User, Depends(get_current_active_user)],
    tenant_ctx: Annotated[TenantContext, Depends(get_tenant_context)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> QuarantineInspectionResponse:
    """Operator-only read endpoint returning recent digest-only quarantine receipts & chain proof."""
    settings = get_settings()
    get_current_rebuild_operator_user(
        current_user=current_user,
        settings=settings,
        request=request,
    )
    ledger = get_shared_quarantine_ledger(settings)
    is_valid, verified_count, err = ledger.verify_integrity()
    receipts = ledger.recent_receipts(limit=limit, tenant_id=tenant_ctx.tenant_id)
    return QuarantineInspectionResponse(
        chain_valid=is_valid,
        verified_receipt_count=verified_count,
        verification_error=err,
        head_sha256=ledger.head_sha256,
        total_sequence=ledger.total_sequence,
        receipts=[_receipt_to_response(r) for r in receipts],
    )
