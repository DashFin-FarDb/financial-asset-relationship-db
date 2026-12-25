"""Operator routes for graph administration."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import copy
from datetime import datetime, timezone
from functools import partial
from time import perf_counter
from typing import Annotated, Any, NoReturn, cast

from anyio import to_thread
from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy import text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.data.database import create_engine_from_url, create_session_factory
from src.data.db_models import RebuildJobORM, RebuildJobStatus
from src.data.distributed_lock import DistributedLock, LockAcquisitionTimeout, LockLifecycleState, LockState
from src.data.relationship_assertion_repository import (
    FinalizeProjectionPublicationRequest,
)
from src.data.relationship_projection_persistence import PersistProjectionRequest
from src.data.repository import (
    AssetGraphRepository,
    CoordinationLockRepository,
    RebuildCancellationRequestedError,
    RebuildFailureDetails,
    session_scope,
)
from src.data.resource_authority import (
    ResourceAuthorityIntegrityError,
    ResourceAuthorityScope,
)
from src.data.scoped_assertion_repository import (
    ScopedSharedPublicationRepository,
    UnprovableGovernedScopeContinuityError,
)
from src.governance.relationship_assertion_contract import load_contract_bundle
from src.logic.asset_graph import AssetRelationshipGraph
from src.logic.reconciliation_engine import RebuildCancelledError
from src.logic.recovery_gate import ExecutionBlockedError, RecoveryGate
from src.logic.relationship_projection import (
    ProjectionRevision,
    ProjectRequest,
    overlay_governed_relationships,
    project,
)
from src.logic.snapshot_attestation import ATTESTATION_VERSION_V2, compute_repository_snapshot_hash
from src.observability.facade import ObservabilityEvent, log_event

from ..api_models import (
    GraphRebuildResponse,
    RebuildJobListResponse,
    RebuildJobResponse,
)
from ..auth import User, get_current_rebuild_operator_user
from ..graph_lifecycle import (
    GraphRuntimeLifecycleState,
    RuntimeShuttingDownError,
    begin_rebuild,
    complete_rebuild,
    get_runtime_lifecycle_state,
    is_runtime_shutting_down,
    synchronize_runtime_graph,
)
from ..graph_lifecycle_providers import (
    AuthoritativeGraphUnavailableError,
    GraphLifecycleSettings,
    GraphPersistenceNonDurableError,
    GraphPersistenceNotConfiguredError,
    GraphPersistenceSaveError,
    GraphRebuildSource,
    GraphRebuildSourceError,
    VerifiedPublicationBinding,
    build_rebuild_graph,
    get_graph_lifecycle_settings,
    record_verified_binding_for_graph,
    resolve_durable_graph_persistence_url,
    resolve_hosted_graph_database_url,
    stage_graph_snapshot,
)
from ..idempotency import (
    IdempotencyConflictError,
    IdempotencyStoreSaturatedError,
    InvalidIdempotencyKeyError,
    ReservationLeaseKeeper,
    fingerprint_request,
    normalize_idempotency_key,
    rebuild_idempotency_store,
)
from ..metrics import (
    GRAPH_REBUILD_ADMISSION_TOTAL,
    HEARTBEAT_LAST_SUCCESS_TIMESTAMP,
    HEARTBEAT_UPDATE_TOTAL,
    LOCK_REFRESH_DURATION,
    LOCK_REFRESH_TOTAL,
    REBUILD_CHECKPOINTS_TOTAL,
    REBUILD_DURATION,
    REBUILD_FAILURE,
    REBUILD_REQUESTS,
    REBUILD_SUCCESS,
    increment_recovery_trigger,
    record_rebuild_cancelled,
    record_rebuild_lock_acquisition,
    record_rebuild_state_transition,
    update_graph_metrics,
    update_rebuild_state_metric,
)
from ..services.relationship_index import invalidate_governed_relationship_index_cache
from ..tenant_context import TenantContext, get_tenant_context, require_tenant_access

# Re-export only the minimal public API used by intra-package routing.
# Private helpers (prefixed with _) remain module-internal and should be accessed
# directly by tests or moved into test helpers; do not rely on `from ... import *`.
__all__ = [
    "GraphRuntimeLifecycleState",
    "get_runtime_lifecycle_state",
    "synchronize_runtime_graph",
    "router",
    "init_rebuild_executor",
    "shutdown_rebuild_executor_sync",
]

router = APIRouter()
logger = logging.getLogger(__name__)

_REBUILD_IN_PROGRESS_MESSAGE = "A graph rebuild is already in progress. Please try again later."
_REBUILD_AUDIT_REQUESTED = "graph_rebuild_requested"
_REBUILD_AUDIT_REJECTED = "graph_rebuild_rejected"
_REBUILD_AUDIT_SUCCEEDED = "graph_rebuild_succeeded"
_REBUILD_AUDIT_FAILED = "graph_rebuild_failed"
_REBUILD_PATH = "/api/graph/rebuild"
_MAX_REBUILD_JOB_LIST_RESULTS = 100
_MAX_AUDIT_USER_REF_LENGTH = 64
_MAX_FAILURE_MESSAGE_LENGTH = 512
_GRAC_CURRENT_PURPOSE = "financial_graph_current_view"
_CURRENT_REBUILD_TENANT_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "rebuild_tenant_id",
    default="default",
)


@contextmanager
def _scoped_rebuild_tenant(tenant_id: str) -> Generator[None, None, None]:
    """Bind the active rebuild tenant identifier in a ContextVar for worker threads."""
    token = _CURRENT_REBUILD_TENANT_ID.set(tenant_id)
    try:
        yield
    finally:
        _CURRENT_REBUILD_TENANT_ID.reset(token)


# Regex to match URLs, DSNs, and user:pass@host credential sequences for redaction.
# Intent: Redact connection strings, credentials, and full URL segments containing sensitive details.
_URL_PATTERN = re.compile(
    r"\b(?:[a-z0-9+\-.]+://\S+|[a-z0-9_.+\-]+:[^\s@/]+@[^\s'\"<>()/]+)",
    re.IGNORECASE,
)

_SECRET_PATTERN = re.compile(
    r"(password|token|secret|key|api[_-]?key|auth|authorization)\s*[:=]\s*(?:Bearer\s+)?['\"]?[^\s'\"]+",
    re.IGNORECASE,
)


class _RebuildRuntime:
    """Process-local rebuild concurrency and executor state."""

    def __init__(self) -> None:
        """Create empty rebuild runtime state."""
        self.lock: asyncio.Lock | None = None
        self.lock_loop: asyncio.AbstractEventLoop | None = None
        self.executor: ThreadPoolExecutor | None = None

    def is_busy(self) -> bool:
        """Return whether a rebuild is running or queued."""
        return get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.REBUILDING

    def mark_busy(self) -> None:
        """Mark rebuild execution as active."""
        begin_rebuild()

    def mark_idle(self, *, succeeded: bool) -> None:
        """Finalize lifecycle after rebuild via complete_rebuild()."""
        complete_rebuild(succeeded=succeeded)

    def clear_busy_after_contention(self) -> None:
        """Clear rejected work without claiming a successful graph publication."""
        complete_rebuild(succeeded=True)

    def get_lock(self) -> asyncio.Lock:
        """Return a rebuild lock bound to the current event loop."""
        loop = asyncio.get_running_loop()
        if self.lock is None or self.lock_loop is not loop:
            self.lock = asyncio.Lock()
            self.lock_loop = loop
        return self.lock

    def get_executor(self) -> ThreadPoolExecutor:
        """Return the process-local rebuild executor."""
        if self.executor is None:
            self.executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="GraphRebuild",
            )
        return self.executor

    def shutdown_executor(self) -> None:
        """Shut down the process-local rebuild executor."""
        if self.executor is not None:
            self.executor.shutdown(wait=True)
            self.executor = None


_REBUILD_RUNTIME = _RebuildRuntime()


class _RebuildExecutionError(RuntimeError):
    """Wrap rebuild execution errors with bounded audit source context."""

    def __init__(self, source: GraphRebuildSource, cause: Exception | asyncio.CancelledError) -> None:
        """Store source and underlying failure without exposing raw details.

        Do not wrap asyncio.CancelledError or RebuildCancelledError — allow task cancellation to propagate.
        """
        if isinstance(cause, (asyncio.CancelledError, RebuildCancelledError)):
            # Re-raise CancelledError / RebuildCancelledError so it isn't swallowed by wrapper construction.
            raise cause from None
        super().__init__(cause.__class__.__name__)
        self.source = source
        self.cause = cause


class _DistributedLockAcquisitionError(RuntimeError):
    """Raised when the distributed lock cannot be acquired."""


class _DistributedLockLostError(RuntimeError):
    """Raised when the distributed lock is lost mid-rebuild."""


def _rebuild_in_progress_error() -> HTTPException:
    """Return the graph rebuild in-progress response."""
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=_REBUILD_IN_PROGRESS_MESSAGE,
    )


def _rebuild_shutting_down_error() -> HTTPException:
    """Return a sanitized 503 when rebuild admission is rejected during shutdown/drain."""
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Service is shutting down; rebuild admission rejected.",
        headers={"Cache-Control": "no-store"},
    )


def _claim_rebuild_or_raise() -> asyncio.Lock:
    """Claim rebuild execution or raise a fail-fast HTTP error."""
    if is_runtime_shutting_down():
        GRAPH_REBUILD_ADMISSION_TOTAL.labels(result="rejected_shutdown").inc()
        raise _rebuild_shutting_down_error()
    rebuild_lock = _REBUILD_RUNTIME.get_lock()
    if _REBUILD_RUNTIME.is_busy() or rebuild_lock.locked():
        GRAPH_REBUILD_ADMISSION_TOTAL.labels(result="rejected_busy").inc()
        raise _rebuild_in_progress_error()
    try:
        _REBUILD_RUNTIME.mark_busy()
    except RuntimeShuttingDownError:
        GRAPH_REBUILD_ADMISSION_TOTAL.labels(result="rejected_shutdown").inc()
        raise _rebuild_shutting_down_error() from None
    return rebuild_lock


def _map_rebuild_error(exc: Exception | asyncio.CancelledError) -> HTTPException:
    """
    Map an internal rebuild exception to a sanitized HTTPException for API responses.

    Parameters:
        exc (Exception | asyncio.CancelledError): The exception raised during rebuild processing;
            may wrap the original cause.

    Returns:
        HTTPException: An HTTP exception with a safe status code and a sanitized detail payload describing the failure.
    """
    root_exc = _unwrap_rebuild_error(exc)

    if isinstance(root_exc, _DistributedLockAcquisitionError):
        return _rebuild_in_progress_error()

    if isinstance(root_exc, RebuildCancelledError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Rebuild execution was cancelled.",
        )

    if isinstance(root_exc, (_DistributedLockLostError, ExecutionBlockedError)):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": (
                    "distributed_lock_lost_during_rebuild"
                    if isinstance(root_exc, _DistributedLockLostError)
                    else "execution_blocked"
                ),
                "message": (
                    "Distributed lock lost during rebuild."
                    if isinstance(root_exc, _DistributedLockLostError)
                    else str(root_exc)
                ),
            },
        )

    if isinstance(
        root_exc,
        (GraphPersistenceNotConfiguredError, GraphPersistenceNonDurableError),
    ):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(root_exc))

    if isinstance(root_exc, ResourceAuthorityIntegrityError):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Shared publication authority or historical scope continuity verification failed.",
        )

    if isinstance(root_exc, AuthoritativeGraphUnavailableError):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(root_exc),
        )

    if isinstance(
        root_exc,
        (GraphRebuildSourceError, GraphPersistenceSaveError),
    ):
        return HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(root_exc),
        )

    log_event(
        logger,
        logging.ERROR,
        ObservabilityEvent(
            event="graph_rebuild_unexpected_failure",
            message=f"Unexpected graph rebuild failure: {root_exc.__class__.__name__}",
            metadata={"error": root_exc.__class__.__name__},
        ),
    )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Graph rebuild failed.",
    )


def _rebuild_status_code(exc: Exception | asyncio.CancelledError) -> int:
    """Return sanitized rebuild status code for audit logging."""
    root_exc = _unwrap_rebuild_error(exc)

    if isinstance(root_exc, _DistributedLockAcquisitionError):
        return status.HTTP_429_TOO_MANY_REQUESTS
    if isinstance(root_exc, RebuildCancelledError):
        return status.HTTP_409_CONFLICT
    if isinstance(
        root_exc,
        (
            _DistributedLockLostError,
            ExecutionBlockedError,
            AuthoritativeGraphUnavailableError,
            ResourceAuthorityIntegrityError,
        ),
    ):
        return status.HTTP_503_SERVICE_UNAVAILABLE
    if isinstance(
        root_exc,
        (GraphPersistenceNotConfiguredError, GraphPersistenceNonDurableError),
    ):
        return status.HTTP_409_CONFLICT

    return status.HTTP_500_INTERNAL_SERVER_ERROR


def _resolve_user_ref(user: User) -> str:
    """Return the bounded user reference used in rebuild audit logs."""
    username = (user.username or "").strip()[:_MAX_AUDIT_USER_REF_LENGTH]
    normalized = "".join(char if char.isprintable() else "_" for char in username)
    return normalized or "unknown"


def _audit_timestamp() -> str:
    """Return a UTC timestamp string for audit log records."""
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def _duration_ms(started_at: float) -> int:
    """Return non-negative elapsed wall time in milliseconds."""
    return max(0, int((perf_counter() - started_at) * 1000))


def _log_rebuild_requested(*, user_ref: str) -> None:
    """
    Record that a graph rebuild was requested and emit a bounded observability audit event.

    Parameters:
        user_ref (str): Printable, already-resolved user identifier to include in the audit metadata.
    """
    REBUILD_REQUESTS.inc()
    log_event(
        logger,
        logging.INFO,
        ObservabilityEvent(
            event=_REBUILD_AUDIT_REQUESTED,
            message=f"Graph rebuild requested by user {user_ref}",
            metadata={
                "user_ref": user_ref,
                "path": _REBUILD_PATH,
                "timestamp": _audit_timestamp(),
            },
        ),
    )


def _log_rebuild_rejected(*, user_ref: str) -> None:
    """Emit a bounded audit event for rebuild concurrency rejection."""
    log_event(
        logger,
        logging.WARNING,
        ObservabilityEvent(
            event=_REBUILD_AUDIT_REJECTED,
            message=f"Graph rebuild request rejected for user {user_ref}: rebuild in progress",
            metadata={
                "reason": "rebuild_in_progress",
                "user_ref": user_ref,
                "path": _REBUILD_PATH,
                "status_code": status.HTTP_429_TOO_MANY_REQUESTS,
                "timestamp": _audit_timestamp(),
            },
        ),
    )


def _log_rebuild_succeeded(
    *,
    user_ref: str,
    execution_id: str | None = None,
    response: GraphRebuildResponse,
    duration_ms: int,
) -> None:
    """
    Emit a bounded audit event and update metrics when a graph rebuild completes successfully.

    Parameters:
        user_ref (str): Printable, sanitized reference for the operator who initiated the rebuild.
        execution_id (str | None): The unique execution identity for this attempt.
        response (GraphRebuildResponse): Result containing `source`, `asset_count`,
        `relationship_count`, and `regulatory_event_count`.
        duration_ms (int): Elapsed wall-clock time for the rebuild in milliseconds.
    """
    REBUILD_SUCCESS.labels(source=response.source).inc()
    REBUILD_DURATION.observe(duration_ms / 1000.0)
    update_graph_metrics(response.asset_count, response.relationship_count)
    log_event(
        logger,
        logging.INFO,
        ObservabilityEvent(
            event=_REBUILD_AUDIT_SUCCEEDED,
            message=(
                f"Graph rebuild succeeded (source: {response.source}, "
                f"duration: {duration_ms}ms, execution_id: {execution_id or 'unknown'})"
            ),
            metadata={
                "user_ref": user_ref,
                "execution_id": execution_id or "unknown",
                "path": _REBUILD_PATH,
                "status_code": status.HTTP_200_OK,
                "source": response.source,
                "duration_ms": duration_ms,
                "asset_count": response.asset_count,
                "relationship_count": response.relationship_count,
                "regulatory_event_count": response.regulatory_event_count,
                "timestamp": _audit_timestamp(),
            },
        ),
    )


def _rebuild_failure_category(exc: Exception | asyncio.CancelledError) -> str:
    """Return a bounded failure category for rebuild audit logs."""
    root_exc = _unwrap_rebuild_error(exc)

    if isinstance(root_exc, RebuildCancelledError):
        return "rebuild_cancelled"

    categories = {
        _DistributedLockAcquisitionError: "distributed_lock_acquisition_failed",
        _DistributedLockLostError: "distributed_lock_lost",
        ExecutionBlockedError: "execution_blocked_by_recovery_gate",
        GraphPersistenceNotConfiguredError: "persistence_not_configured",
        GraphPersistenceNonDurableError: "persistence_non_durable",
        GraphRebuildSourceError: "rebuild_source_error",
        GraphPersistenceSaveError: "persistence_save_error",
        AuthoritativeGraphUnavailableError: "authoritative_graph_unavailable",
        ResourceAuthorityIntegrityError: "resource_authority_integrity_error",
        UnprovableGovernedScopeContinuityError: "unprovable_governed_scope_continuity",
    }
    return categories.get(type(root_exc), "unexpected_error")


def _rebuild_source_from_exception(exc: Exception | asyncio.CancelledError) -> GraphRebuildSource | None:
    """Return the bounded rebuild source, if one is available on the exception."""
    if isinstance(exc, _RebuildExecutionError):
        return exc.source
    return None


def _log_rebuild_failed(
    *,
    user_ref: str,
    exc: Exception | asyncio.CancelledError,
    status_code: int,
    duration_ms: int,
    execution_id: str | None = None,
) -> None:
    """
    Record and emit a structured audit event for a failed graph rebuild.

    Parameters:
        user_ref (str): Sanitized reference identifying the requesting user.
        exc (Exception | asyncio.CancelledError): The underlying exception that caused the failure.
        status_code (int): HTTP status code to associate with the failure audit.
        duration_ms (int): Elapsed rebuild duration in milliseconds.
        execution_id (str | None): The unique execution identity for this attempt.

    """
    category = _rebuild_failure_category(exc)
    REBUILD_FAILURE.labels(category=category).inc()
    REBUILD_DURATION.observe(duration_ms / 1000.0)

    log_event(
        logger,
        logging.ERROR,
        ObservabilityEvent(
            event=_REBUILD_AUDIT_FAILED,
            message=(
                f"Graph rebuild failed (category: {category}, "
                f"duration: {duration_ms}ms, execution_id: {execution_id or 'unknown'})"
            ),
            metadata={
                "failure_category": category,
                "user_ref": user_ref,
                "execution_id": execution_id or "unknown",
                "path": _REBUILD_PATH,
                "status_code": status_code,
                "duration_ms": duration_ms,
                "source": _rebuild_source_from_exception(exc),
                "timestamp": _audit_timestamp(),
            },
        ),
    )


def _log_unexpected_rebuild_exception(
    *, user_ref: str, exc: Exception | asyncio.CancelledError, job_id: str | None = None
) -> None:
    """
    Record a critical sentinel and a debug observability event for an unexpected rebuild exception.

    Parameters:
        user_ref (str): Printable, bounded user identifier associated with the request.
        exc (Exception | asyncio.CancelledError): The unexpected exception that occurred.
        job_id (str | None): Optional rebuild job identifier to include in the debug event metadata.
    """
    log_event(
        logger,
        logging.CRITICAL,
        ObservabilityEvent(
            event="graph_rebuild_unexpected_exception",
            message=f"Unexpected graph rebuild exception: {type(exc).__name__}",
            metadata={
                "user_ref": user_ref,
                "path": _REBUILD_PATH,
                "exception_type": type(exc).__name__,
                "timestamp": _audit_timestamp(),
            },
        ),
    )
    log_event(
        logger,
        logging.DEBUG,
        ObservabilityEvent(
            event="graph_rebuild_unexpected_exception_details",
            message="Unexpected rebuild exception details",
            metadata={"job_id": job_id} if job_id else {},
        ),
    )


def _unwrap_rebuild_error(exc: Exception | asyncio.CancelledError) -> Exception | asyncio.CancelledError:
    """
    Unwraps a _RebuildExecutionError to its original cause for error mapping and audit categorization.

    Returns:
        The underlying exception cause if `exc` is a `_RebuildExecutionError`, otherwise `exc` unchanged.
    """
    if isinstance(exc, _RebuildExecutionError):
        return exc.cause
    return exc


def _record_fallback_audit_failure(
    *,
    user_ref: str,
    exc: Exception | asyncio.CancelledError,
    started_at: float,
    tracking_state: dict[str, bool],
) -> None:
    """Record a failure audit log if the execution path did not already emit one."""
    if not tracking_state["audit_logged"]:
        _log_rebuild_failed(
            user_ref=user_ref,
            exc=exc,
            status_code=_rebuild_status_code(exc),
            duration_ms=_duration_ms(started_at),
        )
        tracking_state["audit_logged"] = True


async def _execute_rebuild_with_error_handling(
    loop: asyncio.AbstractEventLoop,
    settings: GraphLifecycleSettings,
    *,
    user_ref: str,
    started_at: float,
    tracking_state: dict[str, bool],
    on_complete: Callable[[GraphRebuildResponse], None] | None = None,
    on_abort: Callable[[], None] | None = None,
    lease_keeper_factory: Callable[[], ReservationLeaseKeeper] | None = None,
) -> GraphRebuildResponse:
    """Execute rebuild within the worker executor and map expected and unexpected failures."""
    try:
        return await _run_rebuild_in_executor(
            loop,
            settings,
            user_ref=user_ref,
            started_at=started_at,
            tracking_state=tracking_state,
            on_complete=on_complete,
            on_abort=on_abort,
            lease_keeper_factory=lease_keeper_factory,
        )
    except asyncio.CancelledError:
        # The background rebuild future is shielded; its done callback owns mark_idle()
        # and outcome audit logging once the worker thread finishes.
        raise
    except (
        HTTPException,
        _RebuildExecutionError,
        _DistributedLockAcquisitionError,
        _DistributedLockLostError,
        GraphPersistenceNonDurableError,
        GraphPersistenceNotConfiguredError,
        GraphPersistenceSaveError,
        GraphRebuildSourceError,
        AuthoritativeGraphUnavailableError,
        ExecutionBlockedError,
        RebuildCancelledError,
    ) as exc:
        root_exc = _unwrap_rebuild_error(exc)

        # If it's a lock contention error, handle it cleanly as a rejection
        if isinstance(root_exc, _DistributedLockAcquisitionError):
            if _REBUILD_RUNTIME.is_busy():
                _REBUILD_RUNTIME.clear_busy_after_contention()
            _log_rebuild_rejected(user_ref=user_ref)
            tracking_state["audit_logged"] = True
        else:
            _REBUILD_RUNTIME.mark_idle(succeeded=False)

        # Defensive safety net: If the callback never completed to write any audit trace, write it now
        _record_fallback_audit_failure(
            user_ref=user_ref,
            exc=exc,
            started_at=started_at,
            tracking_state=tracking_state,
        )
        raise _map_rebuild_error(exc) from None

    except Exception as exc:
        # Emit the structured critical alert sentinel identically to the callback path
        _log_unexpected_rebuild_exception(user_ref=user_ref, exc=exc)
        _REBUILD_RUNTIME.mark_idle(succeeded=False)

        # Ensure structural audit coverage for general unexpected programming errors
        _record_fallback_audit_failure(
            user_ref=user_ref,
            exc=exc,
            started_at=started_at,
            tracking_state=tracking_state,
        )
        raise _map_rebuild_error(exc) from None


def _noop_complete(_response: GraphRebuildResponse) -> None:
    """No-op idempotency completion callback used when no key is active."""


def _noop_abort() -> None:
    """No-op idempotency abort callback used when no key is active."""


def _invoke_idempotency_callback_safe(
    callback: Callable[[], None],
    *,
    action: str,
    user_ref: str,
    execution_id: str,
) -> None:
    """Invoke an idempotency finalization callback without stranding runtime state."""
    try:
        callback()
    except Exception as exc:
        logger.exception(
            "Idempotency %s callback failed for user %s (execution_id=%s): %s",
            action,
            user_ref,
            execution_id,
            type(exc).__name__,
        )


def _begin_rebuild_idempotency_reservation(
    *,
    normalized_key: str,
    actor: str,
    fingerprint: str,
) -> tuple[bool, GraphRebuildResponse | None, str | None]:
    """Reserve or replay an idempotency key for graph rebuild, mapping errors to HTTP status."""
    try:
        reservation = rebuild_idempotency_store.begin_reservation(
            scope=_REBUILD_PATH,
            actor=actor,
            key=normalized_key,
            fingerprint=fingerprint,
            response_model=GraphRebuildResponse,
        )
    except IdempotencyConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    except IdempotencyStoreSaturatedError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from None
    if reservation.is_replay:
        return True, cast(GraphRebuildResponse, reservation.response), reservation.reservation_id
    return False, None, reservation.reservation_id


def _build_idempotency_callbacks(
    *,
    normalized_key: str | None,
    actor: str,
    fingerprint: str,
    reservation_id: str | None = None,
) -> tuple[Callable[[GraphRebuildResponse], None], Callable[[], None]]:
    """Build idempotency complete/abort callbacks bound to the active request key and reservation."""
    if normalized_key is None or reservation_id is None:
        return _noop_complete, _noop_abort

    bound_reservation_id = reservation_id

    def _complete(rebuild_response: GraphRebuildResponse) -> None:
        rebuild_idempotency_store.complete(
            scope=_REBUILD_PATH,
            actor=actor,
            key=normalized_key,
            fingerprint=fingerprint,
            response=rebuild_response,
            reservation_id=bound_reservation_id,
        )

    def _abort() -> None:
        rebuild_idempotency_store.abort(
            scope=_REBUILD_PATH,
            actor=actor,
            key=normalized_key,
            reservation_id=bound_reservation_id,
        )

    return _complete, _abort


@router.post(_REBUILD_PATH)
async def rebuild_graph(
    current_user: Annotated[User, Depends(get_current_rebuild_operator_user)],
    tenant_ctx: Annotated[TenantContext, Depends(get_tenant_context)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> GraphRebuildResponse:
    """Rebuild, persist, and synchronize graph state (supports optional Idempotency-Key)."""
    if is_runtime_shutting_down():
        GRAPH_REBUILD_ADMISSION_TOTAL.labels(result="rejected_shutdown").inc()
        raise _rebuild_shutting_down_error()

    settings = get_graph_lifecycle_settings()
    loop = asyncio.get_running_loop()
    started_at = perf_counter()
    user_ref = _resolve_user_ref(current_user)

    try:
        normalized_key = normalize_idempotency_key(idempotency_key)
    except InvalidIdempotencyKeyError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None

    request_fp = fingerprint_request(_REBUILD_PATH, str(settings.use_real_data_fetcher))
    idempotency_actor = f"{tenant_ctx.tenant_id}:{user_ref}"
    reservation_id: str | None = None
    if normalized_key is not None:
        is_replay, cached_response, reservation_id = await to_thread.run_sync(
            partial(
                _begin_rebuild_idempotency_reservation,
                normalized_key=normalized_key,
                actor=idempotency_actor,
                fingerprint=request_fp,
            )
        )
        if is_replay:
            return cast(GraphRebuildResponse, cached_response)

    complete_idempotency, abort_idempotency = _build_idempotency_callbacks(
        normalized_key=normalized_key,
        actor=idempotency_actor,
        fingerprint=request_fp,
        reservation_id=reservation_id,
    )

    try:
        _log_rebuild_requested(user_ref=user_ref)
        rebuild_lock = _claim_rebuild_or_raise()
    except BaseException as exc:
        await to_thread.run_sync(
            partial(
                _invoke_idempotency_callback_safe,
                abort_idempotency,
                action="abort",
                user_ref=user_ref,
                execution_id="pre-launch",
            )
        )
        if isinstance(exc, HTTPException) and exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
            _log_rebuild_rejected(user_ref=user_ref)
        raise

    # A mutable reference container to share execution and logging states across async frames
    tracking_state = {"audit_logged": False, "worker_launched": False}
    lock_acquired = False

    def _make_lease_keeper() -> ReservationLeaseKeeper:
        return ReservationLeaseKeeper(
            rebuild_idempotency_store,
            scope=_REBUILD_PATH,
            actor=idempotency_actor,
            key=normalized_key or "",
            fingerprint=request_fp,
            reservation_id=reservation_id if normalized_key is not None else None,
        )

    try:
        await rebuild_lock.acquire()
        lock_acquired = True

        with _scoped_rebuild_tenant(tenant_ctx.tenant_id):
            response = await _execute_rebuild_with_error_handling(
                loop,
                settings,
                user_ref=user_ref,
                started_at=started_at,
                tracking_state=tracking_state,
                on_complete=complete_idempotency,
                on_abort=abort_idempotency,
                lease_keeper_factory=_make_lease_keeper,
            )
        # Once the shielded worker is launched, the worker thread itself is the single
        # idempotency finalization owner; only complete inline when no worker ran.
        if not tracking_state["worker_launched"]:
            await to_thread.run_sync(
                partial(
                    _invoke_idempotency_callback_safe,
                    partial(complete_idempotency, response),
                    action="complete",
                    user_ref=user_ref,
                    execution_id="inline",
                )
            )
        return response
    except BaseException:
        # Only abort immediately if the shielded worker was never launched; once in flight,
        # the worker thread owns idempotency completion/abort so retries cannot
        # start a duplicate rebuild or lose the eventual result.
        if not tracking_state["worker_launched"]:
            await to_thread.run_sync(
                partial(
                    _invoke_idempotency_callback_safe,
                    abort_idempotency,
                    action="abort",
                    user_ref=user_ref,
                    execution_id="pre-launch",
                )
            )
        raise
    finally:
        if lock_acquired:
            rebuild_lock.release()
        else:
            _REBUILD_RUNTIME.mark_idle(succeeded=False)


def _execute_rebuild_worker_with_idempotency(
    settings: GraphLifecycleSettings,
    *,
    user_ref: str,
    execution_id: str,
    complete_cb: Callable[[GraphRebuildResponse], None],
    abort_cb: Callable[[], None],
    lease_keeper_factory: Callable[[], ReservationLeaseKeeper] | None,
) -> GraphRebuildResponse:
    """Run sync rebuild and idempotency finalization inside the worker thread (off the event loop)."""
    keeper_cm = lease_keeper_factory() if lease_keeper_factory is not None else None
    try:
        if keeper_cm is not None:
            keeper_cm.__enter__()
        try:
            result = _perform_rebuild_and_persist_sync(settings, user_ref=user_ref, execution_id=execution_id)
        except _DistributedLockLostError:
            # Lock loss leaves commit outcome ambiguous; never auto-release the reservation.
            raise
        except BaseException:
            _invoke_idempotency_callback_safe(
                abort_cb,
                action="abort",
                user_ref=user_ref,
                execution_id=execution_id,
            )
            raise
    finally:
        if keeper_cm is not None:
            keeper_cm.__exit__(None, None, None)

    _invoke_idempotency_callback_safe(
        partial(complete_cb, result),
        action="complete",
        user_ref=user_ref,
        execution_id=execution_id,
    )
    return result


async def _run_rebuild_in_executor(
    loop: asyncio.AbstractEventLoop,
    settings: GraphLifecycleSettings,
    *,
    user_ref: str,
    started_at: float,
    tracking_state: dict[str, bool],
    on_complete: Callable[[GraphRebuildResponse], None] | None = None,
    on_abort: Callable[[], None] | None = None,
    lease_keeper_factory: Callable[[], ReservationLeaseKeeper] | None = None,
) -> GraphRebuildResponse:
    """Run rebuild work in the dedicated executor with worker-owned lease renewal and off-loop finalization."""
    from uuid import uuid4

    execution_id = str(uuid4())
    ctx = contextvars.copy_context()
    complete_cb = on_complete or _noop_complete
    abort_cb = on_abort or _noop_abort

    def rebuild_with_context() -> GraphRebuildResponse:
        return _execute_rebuild_worker_with_idempotency(
            settings,
            user_ref=user_ref,
            execution_id=execution_id,
            complete_cb=complete_cb,
            abort_cb=abort_cb,
            lease_keeper_factory=lease_keeper_factory,
        )

    try:
        future = cast(
            asyncio.Future[GraphRebuildResponse],
            loop.run_in_executor(
                _REBUILD_RUNTIME.get_executor(),
                ctx.run,
                rebuild_with_context,
            ),
        )
    except Exception as exc:
        _REBUILD_RUNTIME.mark_idle(succeeded=False)
        _log_rebuild_failed(
            user_ref=user_ref,
            exc=exc,
            status_code=_rebuild_status_code(exc),
            duration_ms=_duration_ms(started_at),
            execution_id=execution_id,
        )
        tracking_state["audit_logged"] = True
        raise

    finalized = False

    def on_done(done_future: asyncio.Future[GraphRebuildResponse]) -> None:
        """Finalize rebuild runtime state and outcome audit logs once (no blocking Redis I/O on loop)."""
        nonlocal finalized
        if finalized:
            return
        finalized = True
        try:
            response = done_future.result()
        except (
            HTTPException,
            _RebuildExecutionError,
            _DistributedLockAcquisitionError,
            GraphPersistenceNonDurableError,
            GraphPersistenceNotConfiguredError,
            GraphPersistenceSaveError,
            GraphRebuildSourceError,
            AuthoritativeGraphUnavailableError,
            ExecutionBlockedError,
            RebuildCancelledError,
            asyncio.CancelledError,
        ) as exc:
            if isinstance(_unwrap_rebuild_error(exc), _DistributedLockAcquisitionError):
                _REBUILD_RUNTIME.clear_busy_after_contention()
                _log_rebuild_rejected(user_ref=user_ref)
            else:
                _REBUILD_RUNTIME.mark_idle(succeeded=False)
                _log_rebuild_failed(
                    user_ref=user_ref,
                    exc=exc,
                    status_code=_rebuild_status_code(exc),
                    duration_ms=_duration_ms(started_at),
                    execution_id=execution_id,
                )
            tracking_state["audit_logged"] = True
            return
        except _DistributedLockLostError as exc:
            _REBUILD_RUNTIME.mark_idle(succeeded=False)
            _log_rebuild_failed(
                user_ref=user_ref,
                exc=exc,
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                duration_ms=_duration_ms(started_at),
                execution_id=execution_id,
            )
            tracking_state["audit_logged"] = True
            return
        except Exception as exc:
            _log_unexpected_rebuild_exception(user_ref=user_ref, exc=exc)
            _REBUILD_RUNTIME.mark_idle(succeeded=False)
            _log_rebuild_failed(
                user_ref=user_ref,
                exc=exc,
                status_code=_rebuild_status_code(exc),
                duration_ms=_duration_ms(started_at),
                execution_id=execution_id,
            )
            tracking_state["audit_logged"] = True
            return
        except BaseException:
            _REBUILD_RUNTIME.mark_idle(succeeded=False)
            raise

        _REBUILD_RUNTIME.mark_idle(succeeded=True)
        _log_rebuild_succeeded(
            user_ref=user_ref,
            response=response,
            duration_ms=_duration_ms(started_at),
            execution_id=execution_id,
        )
        tracking_state["audit_logged"] = True

    future.add_done_callback(on_done)
    tracking_state["worker_launched"] = True
    try:
        return await asyncio.shield(future)
    finally:
        # If the shielded future already finished before returning/raising (e.g. fast
        # worker completion where asyncio.shield returned without yielding), flush
        # finalization synchronously so callers never observe stale REBUILDING or
        # unfinalized idempotency state.
        if future.done():
            on_done(future)


def shutdown_rebuild_executor_sync() -> None:
    """Shut down the rebuild executor synchronously."""
    _REBUILD_RUNTIME.shutdown_executor()


def init_rebuild_executor(_settings: GraphLifecycleSettings | None = None) -> None:
    """Explicitly initialize the process-local rebuild executor."""
    _REBUILD_RUNTIME.get_executor()


def _heartbeat_keeper(
    *,
    session_factory: Callable[[], Session],
    dist_lock: DistributedLock,
    job_id: str,
    execution_id: str,
    worker_id: str,
    stop_event: threading.Event,
    lock_lost_event: threading.Event,
    cancel_event: threading.Event,
    interval_seconds: float,
    stopped_event: threading.Event | None = None,
    on_exit: Callable[[], None] | None = None,
) -> None:
    """Maintain a background heartbeat loop for the distributed lock.

    Refreshes the distributed lock and writes a rebuild heartbeat until stopped
    or the lock is lost.

    Sets `lock_lost_event` and stops if a lock refresh fails or if updating the heartbeat in persistence fails.
    If a cancellation request is detected in the database, sets `cancel_event` and stops gracefully.

    Parameters:
        session_factory (Callable[[], Session]): Factory that yields a new DB session for heartbeat updates.
        dist_lock (DistributedLock): Distributed lock instance to refresh.
        job_id (str): Identifier of the rebuild job this heartbeat is maintaining.
        execution_id (str): Unique execution identity for this run attempt.
        worker_id (str): Identifier of the worker performing the rebuild used when updating the heartbeat.
        stop_event (threading.Event): Event that, when set, causes the keeper to stop gracefully.
        lock_lost_event (threading.Event): Event that will be set if the lock is lost or heartbeat updates fail.
        cancel_event (threading.Event): Event that will be set if a cancellation request is detected.
        interval_seconds (float): Interval, in seconds, between refresh/update cycles.
    """
    try:
        while not stop_event.wait(timeout=interval_seconds):
            if cancel_event.is_set():
                return
            try:
                # Lock refresh with metrics instrumentation (max_retries=0 keeps keeper responsive to stop/quiesce)
                with LOCK_REFRESH_DURATION.time():
                    if isinstance(dist_lock, DistributedLock):
                        refresh_ok = dist_lock.refresh(max_retries=0)
                    else:
                        refresh_ok = dist_lock.refresh()

                if not refresh_ok:
                    LOCK_REFRESH_TOTAL.labels(status="failure").inc()
                    log_event(
                        logger,
                        logging.ERROR,
                        ObservabilityEvent(
                            event="rebuild_heartbeat_lock_lost",
                            message=f"Heartbeat keeper lost distributed lock for job {job_id}.",
                            metadata={"job_id": job_id},
                        ),
                    )
                    lock_lost_event.set()
                    return

                LOCK_REFRESH_TOTAL.labels(status="success").inc()

                # Stop/quiesce check after refresh returns: a blocked refresh must never
                # resume into further database writes after cleanup has begun.
                if stop_event.is_set() or cancel_event.is_set():
                    return

                # Heartbeat update with metrics instrumentation
                try:
                    with session_scope(session_factory) as session:
                        AssetGraphRepository(session).update_rebuild_heartbeat(job_id, execution_id, worker_id)
                    HEARTBEAT_UPDATE_TOTAL.labels(status="success").inc()
                    HEARTBEAT_LAST_SUCCESS_TIMESTAMP.set(time.time())
                except RebuildCancellationRequestedError:
                    HEARTBEAT_UPDATE_TOTAL.labels(status="success").inc()
                    log_event(
                        logger,
                        logging.INFO,
                        ObservabilityEvent(
                            event="rebuild_heartbeat_cancellation_detected",
                            message=f"Heartbeat keeper detected cancellation request for job {job_id}.",
                            metadata={"job_id": job_id},
                        ),
                    )
                    cancel_event.set()
                    return
                except Exception as hb_exc:
                    HEARTBEAT_UPDATE_TOTAL.labels(status="failure").inc()
                    log_event(
                        logger,
                        logging.ERROR,
                        ObservabilityEvent(
                            event="rebuild_heartbeat_db_update_failed",
                            message=(
                                f"Heartbeat keeper database update failed for job {job_id}: {type(hb_exc).__name__}."
                            ),
                            metadata={"job_id": job_id, "error": type(hb_exc).__name__},
                        ),
                    )
                    lock_lost_event.set()
                    return
            except Exception as exc:
                # Catches exceptions from lock refresh (e.g., database connectivity issues)
                LOCK_REFRESH_TOTAL.labels(status="failure").inc()
                log_event(
                    logger,
                    logging.ERROR,
                    ObservabilityEvent(
                        event="rebuild_heartbeat_lock_refresh_failed",
                        message=f"Heartbeat keeper lock refresh failed for job {job_id}: {type(exc).__name__}.",
                        metadata={"job_id": job_id, "error": type(exc).__name__},
                    ),
                )
                lock_lost_event.set()
                return
    finally:
        if stopped_event is not None:
            stopped_event.set()
        if on_exit is not None:
            try:
                on_exit()
            except Exception as exit_exc:
                log_event(
                    logger,
                    logging.ERROR,
                    ObservabilityEvent(
                        event="rebuild_heartbeat_exit_callback_failed",
                        message=(f"Heartbeat keeper exit callback failed for job {job_id}: {type(exit_exc).__name__}."),
                        metadata={"job_id": job_id, "error": type(exit_exc).__name__},
                    ),
                )


def _is_job_cancel_requested(
    session_factory: Callable[[], Session],
    job_id: str,
    execution_id: str,
) -> bool:
    """Return True if durable state shows this execution has a pending cancellation request.

    A failed status read is logged and returns False so callers never infer
    cancellation or execution ownership from an unreadable status row.
    """
    try:
        with session_factory() as session:
            job = AssetGraphRepository(session).get_rebuild_job(job_id)
            return (
                job is not None and job.status == RebuildJobStatus.CANCEL_REQUESTED and job.execution_id == execution_id
            )
    except Exception as exc:
        log_event(
            logger,
            logging.WARNING,
            ObservabilityEvent(
                event="rebuild_cancellation_status_check_failed",
                message=f"Failed to check cancellation status for job {job_id}: {type(exc).__name__}",
                metadata={"job_id": job_id, "execution_id": execution_id, "error": type(exc).__name__},
            ),
        )
        return False


def _handle_rebuild_failure(
    session_factory: Callable[[], Session],
    job_id: str,
    execution_id: str,
    exc: Exception | asyncio.CancelledError,
    job_started_at: float,
    success_persisted: bool,
    source: GraphRebuildSource | None,
    cancel_event: threading.Event | None = None,
) -> NoReturn:
    """Mark a rebuild failed or cancelled after the publication transaction rolls back."""
    if not success_persisted:
        is_cancelled = (
            isinstance(exc, RebuildCancelledError)
            or (cancel_event is not None and cancel_event.is_set())
            or _is_job_cancel_requested(session_factory, job_id, execution_id)
        )
        if is_cancelled:
            if cancel_event is not None:
                cancel_event.set()
            finalized = _finalize_cancellation_safe(session_factory, job_id, execution_id)
            if not finalized:
                raise GraphPersistenceSaveError(
                    f"Failed to persist durable cancellation for rebuild job {job_id}."
                ) from exc
            if not isinstance(exc, RebuildCancelledError):
                raise RebuildCancelledError(f"Rebuild job {job_id} was cancelled before completion.") from exc
        else:
            _finalize_rebuild_failure(
                session_factory=session_factory,
                job_id=job_id,
                execution_id=execution_id,
                exc=exc,
                job_started_at=job_started_at,
            )
    if source is not None:
        raise _RebuildExecutionError(source, exc) from exc
    raise exc from None


def _finalize_cancellation_safe(
    session_factory: Callable[[], Session],
    job_id: str,
    execution_id: str,
) -> bool:
    """Attempt to mark a job as cancelled in durable persistence.

    Returns:
        bool: True when durable CANCEL_REQUESTED -> CANCELLED committed, False on failure.
    """
    try:
        with session_scope(session_factory) as session:
            AssetGraphRepository(session).mark_rebuild_job_cancelled(job_id, execution_id=execution_id)
    except Exception as final_exc:
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event="rebuild_cancellation_finalization_failed",
                message=(
                    f"Failed to finalize cancellation for job {job_id}: {type(final_exc).__name__}; "
                    "durable row remains recoverable in cancel_requested"
                ),
                metadata={
                    "job_id": job_id,
                    "execution_id": execution_id,
                    "error": type(final_exc).__name__,
                },
            ),
        )
        return False

    record_rebuild_state_transition("cancel_requested", "cancelled")
    record_rebuild_cancelled()
    update_rebuild_state_metric("cancelled")
    return True


def _verify_execution_state(lock_lost: threading.Event, cancel_event: threading.Event, stage: str) -> None:
    """Verify that execution is still valid and not cancelled."""
    if lock_lost.is_set():
        raise _DistributedLockLostError(f"Lost distributed lock at stage={stage}")
    if cancel_event.is_set():
        raise RebuildCancelledError(f"Rebuild cancelled at stage={stage}")


def _load_initial_checkpoint(session_factory: Callable[[], Session], job_id: str) -> dict[str, Any] | None:
    """Load existing progress for 'Resume' path."""
    try:
        with session_factory() as session:
            job = AssetGraphRepository(session).get_rebuild_job(job_id)
            if job and job.checkpoint_data:
                return json.loads(job.checkpoint_data)
    except Exception as exc:
        log_event(
            logger,
            logging.WARNING,
            ObservabilityEvent(
                event="rebuild_checkpoint_load_failed",
                message=f"Failed to load checkpoint for job {job_id}: {type(exc).__name__}",
                metadata={"error": type(exc).__name__},
            ),
        )
    return None


def _create_on_checkpoint_callback(
    session_factory: Callable[[], Session],
    job_id: str,
    execution_id: str,
    lock_lost: threading.Event,
    cancel_event: threading.Event,
) -> Callable[[dict[str, Any]], None]:
    """Create a callback for persisting progress checkpoints."""

    def on_checkpoint(data: dict[str, Any]) -> None:
        """Persist a progress checkpoint for the current rebuild job."""
        if lock_lost.is_set() or cancel_event.is_set():
            return
        try:
            _update_job_checkpoint_safe(session_factory, job_id, execution_id, json.dumps(data))
            REBUILD_CHECKPOINTS_TOTAL.labels(status="success").inc()
        except Exception as checkpoint_exc:
            if _is_job_cancel_requested(session_factory, job_id, execution_id):
                cancel_event.set()
                log_event(
                    logger,
                    logging.INFO,
                    ObservabilityEvent(
                        event="rebuild_checkpoint_cancellation_detected",
                        message=f"Checkpoint write detected cancellation request for job {job_id}.",
                        metadata={"job_id": job_id},
                    ),
                )
                return
            REBUILD_CHECKPOINTS_TOTAL.labels(status="failure").inc()
            log_event(
                logger,
                logging.WARNING,
                ObservabilityEvent(
                    event="rebuild_checkpoint_write_failed",
                    message=f"Failed to write checkpoint for job {job_id}: {type(checkpoint_exc).__name__}",
                    metadata={"error": type(checkpoint_exc).__name__},
                ),
            )

    return on_checkpoint


def _quiesce_heartbeat(
    stop_event: threading.Event,
    started_event: threading.Event,
    stopped_event: threading.Event,
    *,
    timeout_seconds: float = 5.0,
    deadline_ref: list[float | None] | None = None,
) -> None:
    """Stop the background heartbeat thread before transactional publication fencing.

    Prevents a concurrent ``dist_lock.refresh()`` from advancing the persisted fencing
    token or colliding with the uncommitted publication lock renewal transaction.
    """
    stop_event.set()
    if not started_event.is_set():
        return
    now = time.monotonic()
    if deadline_ref is not None:
        deadline = deadline_ref[0]
        if deadline is None:
            deadline = now + timeout_seconds
            deadline_ref[0] = deadline
        remaining = max(0.0, deadline - now)
    else:
        remaining = timeout_seconds
    if not stopped_event.wait(timeout=remaining):
        raise _DistributedLockLostError("Heartbeat keeper did not quiesce before publication")


class _DeferredResourceCleanup:
    """Coordinate single-owner lock release and engine disposal across heartbeat quiesce timeout."""

    def __init__(self, cleanup_steps: Sequence[tuple[str, Callable[[], None]]]) -> None:
        self._cleanup_steps = tuple(cleanup_steps)
        self._lock = threading.Lock()
        self._keeper_alive_on_timeout = False
        self._keeper_exited = False
        self._deferred_to_keeper = False
        self._cleaned_up = False

    def _execute_cleanup_steps(self) -> None:
        """Run every cleanup step independently so one failure cannot suppress remaining steps."""
        for step_name, step_fn in self._cleanup_steps:
            try:
                step_fn()
            except Exception as exc:
                log_event(
                    logger,
                    logging.ERROR,
                    ObservabilityEvent(
                        event="rebuild_deferred_cleanup_step_failed",
                        message=f"Deferred cleanup step '{step_name}' failed: {type(exc).__name__}",
                        metadata={"step": step_name, "error": type(exc).__name__},
                    ),
                )

    def mark_quiesce_timeout(self) -> None:
        """Record that the heartbeat keeper was still alive when quiesce timed out."""
        with self._lock:
            self._keeper_alive_on_timeout = True

    def run_if_quiesced(self) -> bool:
        """Run cleanup now if keeper has exited; otherwise hand off cleanup to keeper exit."""
        should_run = False
        with self._lock:
            if self._cleaned_up:
                return False
            if self._keeper_alive_on_timeout and not self._keeper_exited:
                self._deferred_to_keeper = True
                return False
            self._cleaned_up = True
            should_run = True
        if should_run:
            self._execute_cleanup_steps()
        return should_run

    def on_keeper_exit(self) -> None:
        """Mark keeper exited and execute deferred cleanup if ownership was transferred."""
        should_run = False
        with self._lock:
            self._keeper_exited = True
            if self._deferred_to_keeper and not self._cleaned_up:
                self._cleaned_up = True
                should_run = True
        if should_run:
            self._execute_cleanup_steps()


@contextmanager
def _orchestrate_heartbeat(
    session_factory: Callable[[], Session],
    dist_lock: DistributedLock,
    job_id: str,
    execution_id: str,
    lock_ttl: int,
    *,
    stop_event: threading.Event | None = None,
    started_event: threading.Event | None = None,
    stopped_event: threading.Event | None = None,
    quiesce_timeout_seconds: float = 5.0,
    quiesce_deadline_ref: list[float | None] | None = None,
    cleanup_coordinator: _DeferredResourceCleanup | None = None,
) -> Generator[tuple[threading.Event, threading.Event], None, None]:
    """Context manager to cleanly scope background heartbeat tracking threads.

    Yields:
        tuple[threading.Event, threading.Event]: (lock_lost, cancel_requested) events.
    """
    stop_heartbeat = stop_event if stop_event is not None else threading.Event()
    lock_lost = threading.Event()
    cancel_requested = threading.Event()
    heartbeat_interval = max(1, lock_ttl // 3)

    heartbeat_thread = threading.Thread(
        target=_heartbeat_keeper,
        kwargs={
            "session_factory": session_factory,
            "dist_lock": dist_lock,
            "job_id": job_id,
            "execution_id": execution_id,
            "worker_id": dist_lock.holder_id,
            "stop_event": stop_heartbeat,
            "lock_lost_event": lock_lost,
            "cancel_event": cancel_requested,
            "interval_seconds": heartbeat_interval,
            "stopped_event": stopped_event,
            "on_exit": cleanup_coordinator.on_keeper_exit if cleanup_coordinator is not None else None,
        },
        daemon=True,
        name=f"heartbeat-keeper-{job_id}",
    )
    heartbeat_thread.start()
    if started_event is not None:
        started_event.set()
    try:
        yield lock_lost, cancel_requested
    finally:
        stop_heartbeat.set()
        if heartbeat_thread.is_alive():
            if quiesce_deadline_ref is not None and quiesce_deadline_ref[0] is not None:
                join_timeout = max(0.0, quiesce_deadline_ref[0] - time.monotonic())
            else:
                join_timeout = quiesce_timeout_seconds
            if join_timeout > 0.0:
                heartbeat_thread.join(timeout=join_timeout)
        if heartbeat_thread.is_alive() or (stopped_event is not None and not stopped_event.is_set()):
            lock_lost.set()
            if cleanup_coordinator is not None:
                cleanup_coordinator.mark_quiesce_timeout()
            log_event(
                logger,
                logging.ERROR,
                ObservabilityEvent(
                    event="rebuild_heartbeat_quiesce_timeout",
                    message=f"Heartbeat keeper thread for job {job_id} did not terminate before cleanup.",
                    metadata={"job_id": job_id},
                ),
            )


def _run_rebuild_pipeline(
    session_factory: Callable[[], Session],
    settings: GraphLifecycleSettings,
    _resolved_url: str,
    job_id: str,
    execution_id: str,
    job_started_at: float,
    lock_lost: threading.Event,
    cancel_event: threading.Event,
    lock_holder_id: str | None = None,
    lock_ttl_seconds: int | None = None,
    coordination_session_factory: Callable[[], Session] | None = None,
    coordination_is_domain: bool = True,
    fencing_token_getter: Callable[[], int] | None = None,
    quiesce_heartbeat: Callable[[], None] | None = None,
) -> GraphRebuildResponse:
    """Run a single rebuild of the asset relationship graph."""
    source: GraphRebuildSource | None = None
    success_persisted = False
    try:
        _verify_execution_state(lock_lost, cancel_event, "initialization")

        initial_checkpoint = _load_initial_checkpoint(session_factory, job_id)
        on_checkpoint = _create_on_checkpoint_callback(
            session_factory,
            job_id,
            execution_id,
            lock_lost,
            cancel_event,
        )

        graph, source = build_rebuild_graph(
            settings,
            on_checkpoint=on_checkpoint,
            initial_checkpoint=initial_checkpoint,
            cancel_event=cancel_event,
        )

        _verify_execution_state(lock_lost, cancel_event, "pre-persistence")
        _update_job_source_safe(session_factory, job_id, execution_id, str(source))

        if quiesce_heartbeat is not None:
            quiesce_heartbeat()

        _verify_execution_state(lock_lost, cancel_event, "pre-success-write")

        response = _finalize_rebuild_success(
            session_factory=session_factory,
            job_id=job_id,
            execution_id=execution_id,
            graph=graph,
            source=source,
            job_started_at=job_started_at,
            lock_lost=lock_lost,
            cancel_event=cancel_event,
            lock_holder_id=lock_holder_id,
            lock_ttl_seconds=lock_ttl_seconds,
            coordination_session_factory=coordination_session_factory,
            coordination_is_domain=coordination_is_domain,
            fencing_token=fencing_token_getter() if fencing_token_getter is not None else None,
        )
        success_persisted = True
        update_rebuild_state_metric("succeeded")
        record_rebuild_state_transition("running", "succeeded")
        return response
    except Exception as exc:
        _handle_rebuild_failure(
            session_factory=session_factory,
            job_id=job_id,
            execution_id=execution_id,
            exc=exc,
            job_started_at=job_started_at,
            success_persisted=success_persisted,
            source=source,
            cancel_event=cancel_event,
        )


def _setup_coordination_and_domain_factories(
    settings: GraphLifecycleSettings,
) -> tuple[Callable[[], Session], Callable[[], Session], str, Engine, Engine | None]:
    """Resolve durable persistence URLs and session factories.

    Provides SQLAlchemy session factories and engines for the domain (graph) and coordination planes.

    Parameters:
        settings (GraphLifecycleSettings): Configuration containing `asset_graph_database_url`
            and optional `coordination_database_url`.

    Returns:
        tuple[Callable[[], Session], Callable[[], Session], str, Engine, Engine | None]:
            - domain_session_factory: callable that yields a new Session bound to the domain engine.
            - coordination_session_factory: callable that yields a new Session for the coordination
                engine (may be the same as domain_session_factory).
            - resolved_domain_url: resolved durable URL used for domain persistence.
            - domain_engine: Engine instance for the domain persistence.
            - coordination_engine: Engine instance for coordination if a separate coordination database
                is used, otherwise `None`.

    Raises:
        RuntimeError: If neither `coordination_database_url` nor `asset_graph_database_url` is configured.
    """
    resolved_domain_url, resolved_coordination_url = _resolve_rebuild_database_urls(settings)
    domain_engine = None
    coordination_engine = None

    try:
        domain_engine = create_engine_from_url(resolved_domain_url)
        try:
            same_db = make_url(resolved_coordination_url) == make_url(resolved_domain_url)
        except Exception:
            same_db = resolved_coordination_url == resolved_domain_url

        if same_db:
            coordination_session_factory = create_session_factory(domain_engine)
            domain_session_factory = coordination_session_factory
        else:
            coordination_engine = create_engine_from_url(resolved_coordination_url)
            coordination_session_factory = create_session_factory(coordination_engine)
            domain_session_factory = create_session_factory(domain_engine)

        return (
            domain_session_factory,
            coordination_session_factory,
            resolved_domain_url,
            domain_engine,
            coordination_engine,
        )
    except Exception:
        if domain_engine:
            domain_engine.dispose()
        if coordination_engine:
            coordination_engine.dispose()
        raise


def _resolve_rebuild_database_urls(settings: GraphLifecycleSettings) -> tuple[str, str]:
    """Resolve domain and coordination URLs for rebuild coordination."""
    hosted_graph_url = resolve_hosted_graph_database_url(settings)
    coordination_url = (settings.coordination_database_url or "").strip() or hosted_graph_url
    if not coordination_url:
        raise RuntimeError(
            "Neither coordination_database_url nor asset_graph_database_url (or DATABASE_URL in preview/staging) "
            "is configured. At least one durable database URL must be configured for rebuild coordination."
        )

    return (
        resolve_durable_graph_persistence_url(hosted_graph_url),
        resolve_durable_graph_persistence_url(coordination_url),
    )


def _acquire_rebuild_lock(
    coordination_session_factory: Callable[[], Session],
    lock_ttl: int,
) -> DistributedLock:
    """
    Acquire and validate the distributed rebuild lock for the coordination plane.

    Parameters:
        coordination_session_factory (Callable[[], Session]):
        Factory that produces a DB session used by the distributed lock.
        lock_ttl (int): Time-to-live for the lock in seconds.

    Returns:
        DistributedLock: An acquired lock whose state has been verified as `LockState.VALID`.

    Raises:
        _DistributedLockAcquisitionError: If the lock could not be acquired.
        RuntimeError: If the lock's state is not valid immediately after acquisition.
    """
    _validate_coordination_database_primary(coordination_session_factory)

    # Enforce hard TTL cap of 300 seconds per GEMINI.md mandate
    safe_ttl = min(lock_ttl, 300)

    dist_lock = DistributedLock(
        coordination_session_factory=coordination_session_factory,
        lock_name="graph_rebuild",
        ttl_seconds=safe_ttl,
    )

    try:
        dist_lock.acquire()
    except LockAcquisitionTimeout as exc:
        record_rebuild_lock_acquisition("timeout")
        GRAPH_REBUILD_ADMISSION_TOTAL.labels(result="rejected_busy").inc()
        raise _DistributedLockAcquisitionError(str(exc)) from exc
    except Exception:
        record_rebuild_lock_acquisition("error")
        raise

    lock_state = dist_lock.check_state()
    if lock_state == LockState.LOST:
        record_rebuild_lock_acquisition("lost")
        raise RuntimeError("Coordination state lost immediately after acquisition.")
    if lock_state != LockState.VALID:
        record_rebuild_lock_acquisition("invalid")
        raise RuntimeError(f"Unexpected coordination state after acquisition: {lock_state}")

    GRAPH_REBUILD_ADMISSION_TOTAL.labels(result="accepted").inc()
    record_rebuild_lock_acquisition("acquired")
    return dist_lock


def _release_rebuild_lock_safe(dist_lock: DistributedLock | None, lock_acquired: bool) -> None:
    """Release an acquired rebuild lock without masking the rebuild outcome."""
    if (
        dist_lock is None
        or not lock_acquired
        or dist_lock.state in (LockLifecycleState.LOST, LockLifecycleState.CONTENTED)
    ):
        return
    try:
        dist_lock.release()
    except Exception as release_exc:
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event="rebuild_lock_release_failed",
                message=f"Failed to release distributed rebuild lock: {type(release_exc).__name__}",
                metadata={"error": type(release_exc).__name__},
            ),
        )


def _dispose_rebuild_engine_safe(engine: Engine | None, *, event: str, message: str) -> None:
    """Dispose a rebuild engine without masking the rebuild outcome."""
    if engine is None:
        return
    try:
        engine.dispose()
    except Exception as dispose_exc:
        error_name = type(dispose_exc).__name__
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event=event,
                message=f"{message}: {error_name}",
                metadata={"error": error_name},
            ),
        )


def _perform_rebuild_and_persist_sync(
    settings: GraphLifecycleSettings,
    *,
    user_ref: str,
    execution_id: str,
    tenant_id: str | None = None,
) -> GraphRebuildResponse:
    """Rebuild, persist, and publish the asset relationship graph."""
    effective_tenant_id = tenant_id if tenant_id is not None else _CURRENT_REBUILD_TENANT_ID.get()
    (
        domain_session_factory,
        coordination_session_factory,
        resolved_domain_url,
        domain_engine,
        coordination_engine,
    ) = _setup_coordination_and_domain_factories(settings)

    dist_lock: DistributedLock | None = None
    lock_acquired = False

    deferred_cleanup = _DeferredResourceCleanup(
        (
            ("release_rebuild_lock", lambda: _release_rebuild_lock_safe(dist_lock, lock_acquired)),
            (
                "dispose_coordination_engine",
                lambda: _dispose_rebuild_engine_safe(
                    coordination_engine,
                    event="rebuild_coordination_engine_dispose_failed",
                    message="Failed to dispose coordination database engine",
                ),
            ),
            (
                "dispose_domain_engine",
                lambda: _dispose_rebuild_engine_safe(
                    domain_engine,
                    event="rebuild_domain_engine_dispose_failed",
                    message="Failed to dispose domain database engine",
                ),
            ),
        )
    )

    try:
        lock_ttl = min(settings.rebuild_lock_ttl_seconds, 300)
        dist_lock = _acquire_rebuild_lock(coordination_session_factory, lock_ttl)
        lock_acquired = True

        # Recovery safety gate
        RecoveryGate(
            session_factory=domain_session_factory,
            lock=dist_lock,
            increment_recovery_trigger=increment_recovery_trigger,
            runtime_has_active_executor=None,
            lock_ttl_seconds=lock_ttl,
            record_state_transition=record_rebuild_state_transition,
        ).ensure_safe_to_execute()

        # Create rebuild job
        job_id, job_started_at = _create_and_start_rebuild_job(
            domain_session_factory,
            user_ref,
            dist_lock.holder_id,
            execution_id,
            tenant_id=effective_tenant_id,
        )

        # Heartbeat orchestration
        stop_heartbeat = threading.Event()
        heartbeat_started = threading.Event()
        heartbeat_stopped = threading.Event()
        quiesce_deadline_ref: list[float | None] = [None]
        with _orchestrate_heartbeat(
            domain_session_factory,
            dist_lock,
            job_id,
            execution_id,
            lock_ttl,
            stop_event=stop_heartbeat,
            started_event=heartbeat_started,
            stopped_event=heartbeat_stopped,
            quiesce_deadline_ref=quiesce_deadline_ref,
            cleanup_coordinator=deferred_cleanup,
        ) as (lock_lost, cancel_event):
            return _run_rebuild_pipeline(
                domain_session_factory,
                settings,
                resolved_domain_url,
                job_id,
                execution_id,
                job_started_at,
                lock_lost,
                cancel_event,
                lock_holder_id=dist_lock.holder_id,
                lock_ttl_seconds=lock_ttl,
                coordination_session_factory=coordination_session_factory,
                coordination_is_domain=coordination_engine is None,
                fencing_token_getter=lambda: dist_lock.fencing_token,
                quiesce_heartbeat=partial(
                    _quiesce_heartbeat,
                    stop_heartbeat,
                    heartbeat_started,
                    heartbeat_stopped,
                    deadline_ref=quiesce_deadline_ref,
                ),
            )

    finally:
        deferred_cleanup.run_if_quiesced()


def _validate_coordination_database_primary(session_factory: Callable[[], Session]) -> None:
    """
    Ensure the coordination database is a writable primary rather than a read replica.

    This performs a backend-appropriate check and will be a no-op on databases where replica detection
    is not applicable. If the database is a read replica or the role cannot be determined, a
    RuntimeError is raised to prevent proceeding with coordination operations.

    Parameters:
        session_factory (Callable[[], Session]): Factory that yields a SQLAlchemy Session for the coordination database.

    Raises:
        RuntimeError: If the coordination database is a read replica or if its primary role cannot be verified.
    """
    try:
        with session_scope(session_factory) as session:
            bind = session.get_bind()
            dialect_name = getattr(getattr(bind, "dialect", None), "name", None)
            # Only run pg_is_in_recovery on PostgreSQL; other backends don't have replicas
            if dialect_name != "postgresql":
                return
            result = session.execute(text("SELECT pg_is_in_recovery()")).scalar()
            if result:
                raise RuntimeError(
                    "Coordination database is a read replica; coordination_database_url must point to the primary."
                )
    except RuntimeError:
        # Re-raise explicit replica/role check failures directly
        raise
    except (SQLAlchemyError, OSError) as exc:
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event="coordination_db_role_verification_failed",
                message=f"Error while verifying coordination database role: {type(exc).__name__}",
                metadata={"error": type(exc).__name__},
            ),
        )
        log_event(
            logger,
            logging.DEBUG,
            ObservabilityEvent(
                event="coordination_db_role_verification_details",
                message="Full exception while verifying coordination database role",
            ),
        )
        # Fail closed: if we cannot determine DB role, prevent proceeding
        raise RuntimeError("Could not verify coordination database role") from exc
    except Exception as exc:
        # Unexpected error during session cleanup (rollback/close). Log and raise a consistent RuntimeError.
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event="coordination_db_role_verification_unexpected_error",
                message=f"Unexpected error while verifying coordination database role: {type(exc).__name__}",
                metadata={"error": type(exc).__name__},
            ),
        )
        log_event(
            logger,
            logging.DEBUG,
            ObservabilityEvent(
                event="coordination_db_role_verification_unexpected_details",
                message="Full exception while verifying coordination database role",
            ),
        )
        raise RuntimeError("Could not verify coordination database role") from exc


def _create_job_safe(
    session_factory: Callable[[], Session],
    user_ref: str,
    *,
    tenant_id: str = "default",
) -> str:
    """
    Create a rebuild job record in pending status.

    Parameters:
        session_factory (Callable[[], Session]): Factory that produces a new DB session for repository operations.
        user_ref (str): Bounded, printable identifier for the requesting user.
        tenant_id (str): Owning tenant identifier to stamp on the rebuild job.

    Returns:
        job_id (str): Identifier of the created rebuild job.

    Raises:
        GraphPersistenceSaveError: If persisting the job record fails.
    """
    try:
        with session_scope(session_factory) as session:
            return AssetGraphRepository(session).create_rebuild_job(
                requested_by=user_ref,
                tenant_id=tenant_id,
            )
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event="rebuild_job_creation_failed",
                message=f"Failed to create rebuild job record: {exc.__class__.__name__}",
                metadata={"error": exc.__class__.__name__},
            ),
        )
        raise GraphPersistenceSaveError("Failed to create rebuild job record.") from exc


def _run_job_update(
    session_factory: Callable[[], Session],
    job_id: str,
    action: Callable[[AssetGraphRepository], None],
    error_message: str,
) -> None:
    """
    Execute a repository update action for a rebuild job and raise a GraphPersistenceSaveError on failure.

    Parameters:
        session_factory (Callable[[], Session]): Factory that yields a database session.
        job_id (str): Identifier of the rebuild job being updated; used for logging.
        action (Callable[[AssetGraphRepository], None]): Repository operation to run within the session.
        error_message (str): Error message to include in the raised GraphPersistenceSaveError.

    Raises:
        GraphPersistenceSaveError: If the repository action or session management raises any exception.
    """
    try:
        with session_scope(session_factory) as session:
            action(AssetGraphRepository(session))
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event="rebuild_job_update_failed",
                message=f"Rebuild job {job_id} update failed: {exc.__class__.__name__}",
                metadata={"job_id": job_id, "error": exc.__class__.__name__},
            ),
        )
        raise GraphPersistenceSaveError(error_message) from exc


def _update_job_source_safe(
    session_factory: Callable[[], Session], job_id: str, execution_id: str, source: str
) -> None:
    """Update rebuild job source safely."""
    _run_job_update(
        session_factory,
        job_id,
        lambda repo: repo.update_rebuild_job_source(job_id, execution_id, source),
        "Failed to update rebuild job source.",
    )


def _update_job_checkpoint_safe(
    session_factory: Callable[[], Session], job_id: str, execution_id: str, checkpoint_data: str
) -> None:
    """Update rebuild job checkpoint safely."""
    _run_job_update(
        session_factory,
        job_id,
        lambda repo: repo.update_rebuild_checkpoint(job_id, execution_id, checkpoint_data),
        "Failed to update rebuild job checkpoint.",
    )


def _mark_job_running_safe(session_factory: Callable[[], Session], job_id: str, execution_id: str) -> None:
    """Mark rebuild job as running safely."""
    _run_job_update(
        session_factory,
        job_id,
        lambda repo: repo.mark_rebuild_job_running(job_id, execution_id),
        "Failed to mark rebuild job as running.",
    )


def _mark_job_succeeded_safe(
    session_factory: Callable[[], Session],
    job_id: str,
    execution_id: str,
    node_count: int,
    edge_count: int,
    duration_ms: int,
) -> None:
    """Mark rebuild job as succeeded safely."""
    _run_job_update(
        session_factory,
        job_id,
        lambda repo: repo.mark_rebuild_job_succeeded(
            job_id,
            execution_id=execution_id,
            node_count=node_count,
            edge_count=edge_count,
            duration_ms=duration_ms,
        ),
        "Failed to persist rebuild job success state.",
    )


def _mark_job_failed_safe(
    session_factory: Callable[[], Session],
    job_id: str,
    execution_id: str,
    exc: Exception | asyncio.CancelledError,
    duration_ms: int,
) -> None:
    """Mark a rebuild job as failed safely."""
    _run_job_update(
        session_factory,
        job_id,
        lambda repo: repo.mark_rebuild_job_failed(
            job_id,
            execution_id=execution_id,
            details=RebuildFailureDetails(
                failure_category=_rebuild_failure_category(exc),
                failure_message=_sanitize_failure_message(exc),
                duration_ms=duration_ms,
            ),
        ),
        "Failed to persist rebuild job failure state.",
    )


def _sanitize_failure_message(exc: Exception | asyncio.CancelledError) -> str:
    """Return a bounded, sanitized failure message for rebuild job persistence.

    Security goals:
        - prevent credential/DSN leakage
        - prevent internal topology disclosure
        - prevent traceback persistence
        - preserve operator-actionable semantics

    Behaviour:
        - known safe/domain exceptions retain sanitized messages
        - unknown exceptions collapse to stable class/category names
        - output is bounded to fixed maximum size
    """
    root_exc = _unwrap_rebuild_error(exc)

    # Explicitly safe/domain-facing exceptions
    safe_exceptions = (
        GraphPersistenceNotConfiguredError,
        GraphPersistenceNonDurableError,
        GraphRebuildSourceError,
        GraphPersistenceSaveError,
        AuthoritativeGraphUnavailableError,
        ExecutionBlockedError,
        ResourceAuthorityIntegrityError,
    )

    # Materialize safe message
    if isinstance(root_exc, safe_exceptions):
        raw_message = str(root_exc).strip() or root_exc.__class__.__name__
    else:
        # IMPORTANT: Do not persist arbitrary exception strings
        raw_message = f"InternalError[{root_exc.__class__.__name__}]"

    # Redact sensitive patterns
    sanitized = raw_message

    # URLs / DSNs
    sanitized = _URL_PATTERN.sub(
        "[REDACTED_URL]",
        sanitized,
    )

    # Basic credential-like patterns
    sanitized = _SECRET_PATTERN.sub(
        "[REDACTED_SECRET]",
        sanitized,
    )

    # Normalize whitespace
    sanitized = " ".join(sanitized.split()).strip()

    # Enforce bounded persistence size
    if len(sanitized) > _MAX_FAILURE_MESSAGE_LENGTH:
        sanitized = sanitized[: _MAX_FAILURE_MESSAGE_LENGTH - 3] + "..."

    return sanitized


def _prepare_projection_publication(
    assertion_repo: ScopedSharedPublicationRepository,
    graph: AssetRelationshipGraph,
    source: GraphRebuildSource,
    publication_time: datetime,
    cancel_event: threading.Event,
) -> tuple[ProjectionRevision, AssetRelationshipGraph, GraphRebuildResponse, tuple[str, ...]]:
    """Construct the governed shared projection, staged graph copy, and response."""
    _contract, predicates, _transitions = load_contract_bundle()
    snapshot = assertion_repo.load_shared_projection_source_snapshot(cancel_check=cancel_event.is_set)
    from src.data.publication_asset_membership import inventory

    captured = inventory(graph)
    asset_ids = frozenset(captured)
    eligible_assertions = tuple(
        assertion
        for assertion in snapshot.assertions
        if assertion.subject_id in asset_ids and assertion.object_id in asset_ids
    )
    revision = project(
        ProjectRequest(
            assertions=eligible_assertions,
            events=snapshot.events,
            evidence=snapshot.evidence,
            evidence_links=snapshot.evidence_links,
            predicate_registry=predicates,
            purpose=_GRAC_CURRENT_PURPOSE,
            effective_at=publication_time,
            known_at=publication_time,
            previously_published_scopes=assertion_repo.latest_qualified_shared_scopes(_GRAC_CURRENT_PURPOSE),
        )
    )
    publication_graph = copy(graph)
    publication_graph.relationships = overlay_governed_relationships(graph.relationships, revision, predicates)
    regulatory_events = getattr(publication_graph, "regulatory_events", []) or []
    response = GraphRebuildResponse(
        status="persisted",
        source=source,
        asset_count=len(publication_graph.assets),
        relationship_count=sum(len(items) for items in publication_graph.relationships.values()),
        regulatory_event_count=len(regulatory_events),
    )
    return revision, publication_graph, response, captured


@contextmanager
def _publication_transactions(
    domain_session_factory: Callable[[], Session],
    coordination_session_factory: Callable[[], Session] | None,
    *,
    coordination_is_domain: bool,
    pre_domain_commit: Callable[[], None] | None = None,
) -> Generator[tuple[Session, Session], None, None]:
    """Hold the coordination predicate until the domain publication commits."""
    domain_session = domain_session_factory()
    try:
        coordination_session = _open_coordination_session(
            domain_session,
            coordination_session_factory,
            coordination_is_domain=coordination_is_domain,
        )
    except Exception:
        domain_session.close()
        raise

    try:
        dialect_name = domain_session.get_bind().dialect.name
        if dialect_name == "postgresql":
            domain_session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        elif dialect_name == "sqlite":
            conn = domain_session.connection()
            raw_conn = getattr(conn.connection, "dbapi_connection", None)
            if raw_conn is not None and not getattr(raw_conn, "in_transaction", False):
                conn.exec_driver_sql("BEGIN")
        yield domain_session, coordination_session
        if pre_domain_commit is not None:
            pre_domain_commit()
        domain_session.commit()
        _commit_coordination_after_domain(domain_session, coordination_session)
    except Exception:
        _rollback_publication_sessions(domain_session, coordination_session)
        raise
    finally:
        _close_publication_sessions(domain_session, coordination_session)


def _open_coordination_session(
    domain_session: Session,
    coordination_session_factory: Callable[[], Session] | None,
    *,
    coordination_is_domain: bool,
) -> Session:
    """Open or reuse the coordination session for publication."""
    if coordination_is_domain:
        return domain_session
    if coordination_session_factory is None:
        raise RuntimeError("Separate coordination persistence requires a session factory")
    return coordination_session_factory()


def _commit_coordination_after_domain(domain_session: Session, coordination_session: Session) -> None:
    """Commit a separate coordination renewal after the guarded domain commit."""
    if coordination_session is domain_session:
        return
    try:
        coordination_session.commit()
    except Exception as exc:  # pylint: disable=broad-exception-caught
        coordination_session.rollback()
        logger.error(
            "Coordination lease renewal failed after durable publication commit: %s",
            type(exc).__name__,
        )


def _rollback_publication_sessions(domain_session: Session, coordination_session: Session) -> None:
    """Roll back publication sessions that have not committed successfully."""
    domain_session.rollback()
    if coordination_session is not domain_session:
        coordination_session.rollback()


def _close_publication_sessions(domain_session: Session, coordination_session: Session) -> None:
    """Close publication sessions without double-closing a shared session."""
    if coordination_session is not domain_session:
        coordination_session.close()
    domain_session.close()


def _renew_publication_lock(
    session: Session,
    *,
    holder_id: str,
    ttl_seconds: int,
    stage: str,
    expected_fencing_token: int | None = None,
) -> int | None:
    """Renew and transactionally hold the owner- and fencing-token-validated publication lock."""
    repo = CoordinationLockRepository(session)
    if not repo.renew_owned_lock(
        lock_name="graph_rebuild",
        holder_id=holder_id,
        ttl_seconds=ttl_seconds,
        expected_fencing_token=expected_fencing_token,
    ):
        raise _DistributedLockLostError(f"Lost distributed lock or fencing token mismatch at stage={stage}")
    if expected_fencing_token is None:
        return None
    snapshot = repo.get_lock_state(lock_name="graph_rebuild", holder_id=holder_id)
    return snapshot.fencing_token


def _guard_publication_lock(
    session: Session,
    holder_id: str | None,
    ttl_seconds: int | None,
    stage: str,
    *,
    expected_fencing_token: int | None = None,
) -> int | None:
    """Validate optional lock inputs, check fencing token, and renew the owned publication lease."""
    if (holder_id is None) != (ttl_seconds is None):
        raise RuntimeError("Publication lock guard requires both holder identity and TTL")
    if holder_id is None or ttl_seconds is None:
        return None
    return _renew_publication_lock(
        session,
        holder_id=holder_id,
        ttl_seconds=ttl_seconds,
        stage=stage,
        expected_fencing_token=expected_fencing_token,
    )


def _finalize_rebuild_success(
    *,
    session_factory: Callable[[], Session],
    job_id: str,
    execution_id: str,
    graph: AssetRelationshipGraph,
    source: GraphRebuildSource,
    job_started_at: float,
    lock_lost: threading.Event,
    cancel_event: threading.Event,
    lock_holder_id: str | None = None,
    lock_ttl_seconds: int | None = None,
    coordination_session_factory: Callable[[], Session] | None = None,
    coordination_is_domain: bool = True,
    fencing_token: int | None = None,
) -> GraphRebuildResponse:
    """Atomically persist the graph, candidate, success transition, and publication."""
    _verify_execution_state(lock_lost, cancel_event, "publication-transaction-start")

    active_fencing_token = fencing_token

    with _publication_transactions(
        session_factory,
        coordination_session_factory,
        coordination_is_domain=coordination_is_domain,
        pre_domain_commit=partial(
            _verify_execution_state,
            lock_lost,
            cancel_event,
            "publication-domain-commit",
        ),
    ) as (session, coordination_session):
        active_fencing_token = _guard_publication_lock(
            coordination_session,
            lock_holder_id,
            lock_ttl_seconds,
            "publication-transaction-start",
            expected_fencing_token=active_fencing_token,
        )

        publication_scope = ResourceAuthorityScope.for_platform_shared(
            principal_id="system:graph_rebuild_publisher",
            classification_source=f"api:graph_admin:projection_publication:{job_id}:{execution_id}",
        )
        assertion_repo = ScopedSharedPublicationRepository(session, publication_scope)
        publication_time = assertion_repo.next_publication_time(_GRAC_CURRENT_PURPOSE)
        revision, publication_graph, response, captured = _prepare_projection_publication(
            assertion_repo,
            graph,
            source,
            publication_time,
            cancel_event,
        )
        stage_graph_snapshot(session, publication_graph)
        session.flush()
        snapshot_attestation_version = ATTESTATION_VERSION_V2
        snapshot_sha256 = compute_repository_snapshot_hash(
            AssetGraphRepository(session),
            attestation_version=snapshot_attestation_version,
            check_cancelled=partial(
                _verify_execution_state,
                lock_lost,
                cancel_event,
                "publication-snapshot-attestation",
            ),
        )

        active_fencing_token = _guard_publication_lock(
            coordination_session,
            lock_holder_id,
            lock_ttl_seconds,
            "publication-pre-success",
            expected_fencing_token=active_fencing_token,
        )

        pre_success_check = partial(_verify_execution_state, lock_lost, cancel_event, "publication-pre-success")

        def pre_commit_check() -> None:
            """Renew the held lease and verify events immediately before publication commit."""
            nonlocal active_fencing_token
            active_fencing_token = _guard_publication_lock(
                coordination_session,
                lock_holder_id,
                lock_ttl_seconds,
                "publication-pre-commit",
                expected_fencing_token=active_fencing_token,
            )
            _verify_execution_state(lock_lost, cancel_event, "publication-pre-commit")

        published = assertion_repo.finalize_projection_publication(
            FinalizeProjectionPublicationRequest(
                projection=PersistProjectionRequest(revision=revision, created_at=publication_time),
                rebuild_job_id=job_id,
                execution_id=execution_id,
                node_count=response.asset_count,
                edge_count=response.relationship_count,
                duration_ms=_duration_ms(job_started_at),
                published_at=publication_time,
                snapshot_sha256=snapshot_sha256,
                snapshot_attestation_version=snapshot_attestation_version,
                asset_ids=captured,
            ),
            pre_success_check=pre_success_check,
            pre_commit_check=pre_commit_check,
        )
    record_verified_binding_for_graph(
        publication_graph,
        VerifiedPublicationBinding(
            rebuild_job_id=job_id,
            publication_id=published.publication_id,
            revision_id=published.persisted.revision_id,
            execution_id=published.execution_id,
        ),
    )
    invalidate_governed_relationship_index_cache()
    if not synchronize_runtime_graph(
        publication_graph,
        job_id=job_id,
    ):
        raise RuntimeError("Runtime graph publication was rejected")
    return response


def _finalize_rebuild_failure(
    *,
    session_factory: Callable[[], Session],
    job_id: str,
    execution_id: str,
    exc: Exception | asyncio.CancelledError,
    job_started_at: float,
) -> None:
    """Persist failed rebuild terminal state."""
    _mark_job_failed_safe(session_factory, job_id, execution_id, exc, _duration_ms(job_started_at))
    update_rebuild_state_metric("failed")
    record_rebuild_state_transition("running", "failed")


def _create_and_start_rebuild_job(
    session_factory: Callable[[], Session],
    user_ref: str,
    worker_id: str,
    execution_id: str,
    *,
    tenant_id: str = "default",
) -> tuple[str, float]:
    """
    Create a rebuild job record, transition it to running, and record an initial heartbeat.

    Parameters:
        session_factory (Callable[[], Session]): Factory that yields a database session for persistence.
        user_ref (str): Sanitized identifier of the user who requested the rebuild.
        worker_id (str): Identifier of the worker that will own the job heartbeat.
        execution_id (str): Unique execution identity for this run attempt.
        tenant_id (str): Owning tenant identifier to stamp on the rebuild job.

    Behavior:
        - Creates a pending rebuild job, marks it running, and updates rebuild state metrics.
        - Attempts to record an initial heartbeat for the new job.

    Returns:
        tuple[str, float]: A pair (job_id, job_started_at) where `job_id` is the created job's identifier
        and `job_started_at` is the monotonic start time in seconds from perf_counter().

    Raises:
        GraphPersistenceSaveError: If recording the initial heartbeat fails (the function will attempt
        to persist a failed terminal job state and then raise this error).
    """
    job_id = _create_job_safe(session_factory, user_ref, tenant_id=tenant_id)
    update_rebuild_state_metric("pending")
    record_rebuild_state_transition("none", "pending")
    job_started_at = perf_counter()
    _mark_job_running_safe(session_factory, job_id, execution_id)
    update_rebuild_state_metric("running")
    record_rebuild_state_transition("pending", "running")

    try:
        with session_scope(session_factory) as session:
            AssetGraphRepository(session).update_rebuild_heartbeat(job_id, execution_id, worker_id)
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event="rebuild_initial_heartbeat_failed",
                message=(
                    f"Failed to record initial rebuild heartbeat: {type(exc).__name__} "
                    f"(job_id={job_id}, execution_id={execution_id}). Failing closed."
                ),
                metadata={"job_id": job_id, "execution_id": execution_id, "error": type(exc).__name__},
            ),
        )
        try:
            _finalize_rebuild_failure(
                session_factory=session_factory,
                job_id=job_id,
                execution_id=execution_id,
                exc=exc,
                job_started_at=job_started_at,
            )
        except Exception as fallback_exc:
            log_event(
                logger,
                logging.ERROR,
                ObservabilityEvent(
                    event="rebuild_job_fallback_persistence_failed",
                    message=f"Failed to persist failed status for job {job_id}: {type(fallback_exc).__name__}",
                    metadata={"job_id": job_id, "error": type(fallback_exc).__name__},
                ),
            )
        raise GraphPersistenceSaveError(
            f"Cannot track rebuild liveness: heartbeat failed ({type(exc).__name__})"
        ) from exc

    return job_id, job_started_at


@contextmanager
def _rebuild_persistence_session() -> Generator[Session, None, None]:
    """
    Provide a SQLAlchemy Session bound to the resolved durable graph persistence engine.

    Yields:
        session (Session): A database session connected to the configured durable graph persistence.

    Raises:
        HTTPException: Status 503 with detail "Graph persistence database not configured"
            when persistence is not configured or marked non-durable.
        HTTPException: Status 503 with detail "Graph persistence database unavailable"
            for other failures creating or accessing the persistence engine.

    Notes:
        The underlying engine is disposed when the context manager exits.
    """
    settings = get_graph_lifecycle_settings()
    engine = None
    try:
        persistence_url = resolve_durable_graph_persistence_url(resolve_hosted_graph_database_url(settings))
        engine = create_engine_from_url(persistence_url)
        session_factory = create_session_factory(engine)

        with session_scope(session_factory) as session:
            yield session
    except HTTPException:
        raise
    except (GraphPersistenceNotConfiguredError, GraphPersistenceNonDurableError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Graph persistence database not configured",
        ) from exc
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event="rebuild_persistence_operation_failed",
                message=f"Rebuild persistence operation failed: {exc.__class__.__name__}",
                metadata={"error": exc.__class__.__name__},
            ),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Graph persistence database unavailable",
        ) from exc
    finally:
        if engine is not None:
            engine.dispose()


def _safe_parse_status(raw_status: str) -> RebuildJobStatus:
    """Parse a persisted job status string into RebuildJobStatus.

    Falls back to `RebuildJobStatus.FAILED` if the stored value is invalid.

    If the input cannot be mapped to the enum, an error-level observability event is emitted
    containing a truncated version of the stored status and its original length.

    Returns:
        RebuildJobStatus: The parsed enum value, or `RebuildJobStatus.FAILED` when parsing fails.
    """
    try:
        return RebuildJobStatus(raw_status)
    except ValueError:
        # Crucial to log as error so that alerting systems capture database status corruption.
        status_len = len(raw_status or "")
        sanitized_status = (raw_status or "") if status_len <= 200 else (raw_status or "")[:197] + "..."
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event="rebuild_job_status_corrupted",
                message=(
                    f"Corrupted status in DB (truncated to 200 chars): {sanitized_status}; "
                    f"len={status_len}; falling back to failed"
                ),
                metadata={"status_len": status_len, "sanitized_status": sanitized_status},
            ),
        )
        return RebuildJobStatus.FAILED


def _orm_to_response(job_orm: RebuildJobORM) -> RebuildJobResponse:
    """Convert RebuildJobORM to bounded RebuildJobResponse."""
    return RebuildJobResponse(
        job_id=job_orm.job_id,
        status=_safe_parse_status(job_orm.status),
        source=job_orm.source,
        requested_by=job_orm.requested_by,
        created_at=job_orm.created_at,
        updated_at=job_orm.updated_at,
        started_at=job_orm.started_at,
        completed_at=job_orm.completed_at,
        duration_ms=job_orm.duration_ms,
        node_count=job_orm.node_count,
        edge_count=job_orm.edge_count,
        failure_category=job_orm.sanitized_failure_category,
        failure_message=job_orm.sanitized_failure_message,
    )


@router.get("/api/graph/rebuild/jobs/{job_id}")
def get_rebuild_job(
    job_id: str,
    _current_user: Annotated[User, Depends(get_current_rebuild_operator_user)],
    tenant_ctx: Annotated[TenantContext, Depends(get_tenant_context)],
) -> RebuildJobResponse:
    """Get rebuild job status by job ID."""
    with _rebuild_persistence_session() as session:
        job_orm = AssetGraphRepository(session).get_rebuild_job(job_id)
        if job_orm is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Rebuild job not found",
            )
        require_tenant_access(job_orm.tenant_id, tenant_ctx)
        return _orm_to_response(job_orm)


@router.post("/api/graph/rebuild/jobs/{job_id}/cancel")
def cancel_rebuild_job(
    job_id: str,
    _current_user: Annotated[User, Depends(get_current_rebuild_operator_user)],
    tenant_ctx: Annotated[TenantContext, Depends(get_tenant_context)],
) -> dict[str, str]:
    """Request cancellation of a pending or running rebuild job.

    This endpoint transitions the job status to `cancel_requested`, which is detected
    cooperatively by the heartbeat thread and the background executor to stop the rebuild.

    Args:
        job_id: The identifier of the rebuild job to cancel.
        _current_user: The authenticated operator user making the request.
        tenant_ctx: Verified tenant boundary for row-level ownership enforcement.

    Returns:
        dict: A message confirming that cancellation has been requested.

    Raises:
        HTTPException:
            403 if the rebuild job belongs to a different tenant.
            404 if the rebuild job is not found.
            409 if the rebuild job is in a terminal status and cannot be cancelled.
            503 if the database is unreachable.
    """
    with _rebuild_persistence_session() as session:
        repo = AssetGraphRepository(session)
        job_orm = repo.get_rebuild_job(job_id)
        if job_orm is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Rebuild job not found",
            )
        require_tenant_access(job_orm.tenant_id, tenant_ctx)
        try:
            repo.mark_rebuild_job_cancel_requested(
                job_id,
                tenant_id=tenant_ctx.tenant_id,
                expected_execution_id=job_orm.execution_id,
            )
            record_rebuild_state_transition("pending_or_running", "cancel_requested")
        except ValueError as exc:
            # Check if job exists at all
            if "not found" in str(exc):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Rebuild job not found",
                ) from exc
            # Otherwise it's a state transition error (e.g. already succeeded)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc

        log_event(
            logger,
            logging.INFO,
            ObservabilityEvent(
                event="rebuild_cancellation_requested",
                message=f"Cancellation requested for job {job_id} by {_current_user.username}",
                metadata={"job_id": job_id, "user": _current_user.username, "tenant_id": tenant_ctx.tenant_id},
            ),
        )
    return {"message": "Cancellation requested"}


@router.get("/api/graph/rebuild/jobs")
def list_rebuild_jobs(
    _current_user: Annotated[User, Depends(get_current_rebuild_operator_user)],
    tenant_ctx: Annotated[TenantContext, Depends(get_tenant_context)],
    limit: Annotated[int, Query(ge=1, le=_MAX_REBUILD_JOB_LIST_RESULTS)] = _MAX_REBUILD_JOB_LIST_RESULTS,
    offset: Annotated[int, Query(ge=0)] = 0,
    status_filter: Annotated[RebuildJobStatus | None, Query(alias="status")] = None,
) -> RebuildJobListResponse:
    """List rebuild jobs ordered newest-first with explicit truncation metadata."""
    with _rebuild_persistence_session() as session:
        repo = AssetGraphRepository(session)
        status_value = status_filter.value if status_filter is not None else None
        jobs_orm = repo.list_rebuild_jobs(
            limit=limit,
            offset=offset,
            status=status_value,
            tenant_id=tenant_ctx.tenant_id,
        )
        jobs = [_orm_to_response(job_orm) for job_orm in jobs_orm]
        total = repo.count_rebuild_jobs(status=status_value, tenant_id=tenant_ctx.tenant_id)
        return RebuildJobListResponse(
            jobs=jobs,
            count=len(jobs),
            total=total,
            hasMore=offset + len(jobs) < total,
        )
