"""FastAPI application factory for the Financial Asset Relationship Database API."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import threading
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

# pylint: disable=import-error
from slowapi import _rate_limit_exceeded_handler  # type: ignore[import-not-found]
from slowapi.errors import RateLimitExceeded  # type: ignore[import-not-found]
from sqlalchemy.exc import SQLAlchemyError

from src.config.settings import get_settings
from src.data.database import SchemaCompatibilityError
from src.observability.context import async_trace_context, get_span_id, get_trace_id, trace_context
from src.observability.events import APPLICATION_STARTUP_FAILED_EVENT, ObservabilityEvent
from src.observability.logger import log_event
from src.observability.logging import setup_logging
from src.observability.sentry import initialize_sentry

from .cors_policy import configure_cors
from .graph_lifecycle import (
    GraphRuntimeLifecycleState,
    begin_drain,
    complete_shutdown,
    get_graph,
    get_runtime_lifecycle_state,
    restart_runtime,
    sync_with_latest_rebuild,
)
from .graph_lifecycle_providers import (
    AuthoritativeGraphUnavailableError,
    LegacyPublicationNeedsRebuild,
    UnqualifiedPublicationNeedsRebuild,
    resolve_hosted_graph_database_url,
    should_degrade_hosted_startup,
)
from .middleware.correlation import CorrelationMiddleware
from .middleware.request_metrics import RequestMetricsMiddleware
from .middleware.tenant_quota import InstitutionalIPLimitMiddleware, TenantQuotaMiddleware
from .routers.assertions import router as assertions_router
from .routers.assets import router as assets_router
from .routers.auth import router as auth_router
from .routers.graph_admin import init_rebuild_executor
from .routers.graph_admin import router as graph_admin_router
from .routers.graph_admin import shutdown_rebuild_executor_sync as shutdown_rebuild_executor
from .routers.ingestion import router as ingestion_router
from .routers.metrics import router as metrics_router
from .routers.onboarding import router as onboarding_router
from .routers.relationships import router as relationships_router
from .routers.research_runs import router as research_runs_router
from .routers.sla import router as sla_router
from .routers.system import router as system_router
from .routers.visualization import router as visualization_router
from .shared_state import SharedStateCapacityError, SharedStateUnavailableError, configure_runtime_shared_state

# pylint: enable=import-error

if TYPE_CHECKING:
    from .graph_lifecycle_providers import GraphLifecycleSettings

logger = logging.getLogger(__name__)

_STARTUP_RECONCILIATION_LOCK_TTL_SECONDS = 10.0
_AUTH_DATABASE_VERIFICATION_TIMEOUT_SECONDS = 30.0
_AUTH_DATABASE_SHUTDOWN_TIMEOUT_SECONDS = 5.0
_STARTUP_BLOCKED_VERIFICATION_TIMEOUT_SECONDS = 30.0


def _get_durable_graph_database_url(settings: GraphLifecycleSettings) -> str | None:
    """Return the configured durable graph persistence URL across old/new settings shapes."""
    if not hasattr(settings, "asset_graph_database_url"):
        database_url = getattr(settings, "database_url", None)
        if isinstance(database_url, str):
            trimmed = database_url.strip()
            return trimmed or None
        return database_url
    return resolve_hosted_graph_database_url(settings)


def _resolve_startup_reconciliation_url(settings: GraphLifecycleSettings) -> str:
    """Resolve the startup reconciliation database URL, preserving legacy test seams."""
    database_url = _get_durable_graph_database_url(settings)
    if hasattr(settings, "asset_graph_database_url"):
        from .graph_lifecycle_providers import resolve_durable_graph_persistence_url

        return resolve_durable_graph_persistence_url(database_url)
    if database_url is None:
        raise RuntimeError("Graph persistence is not configured.")
    return database_url


def _run_startup_reconciliation(
    settings: GraphLifecycleSettings, cancellation_event: threading.Event | None = None
) -> None:
    """Initialize persisted graph state during application startup."""
    from src.data.database import create_engine_from_url

    url = _resolve_startup_reconciliation_url(settings)
    engine = create_engine_from_url(url)

    # Resolve primary-only Coordination Plane (Plane 2) engine
    coord_url = getattr(settings, "coordination_database_url", None) or url
    coord_engine = create_engine_from_url(coord_url) if coord_url != url else engine

    try:
        # Check cancellation before schema verification (potentially slow)
        if cancellation_event and cancellation_event.is_set():
            return

        _verify_reconciliation_schemas(engine, coord_engine)

        # Check cancellation before recovery gate (lock acquisition/evaluation)
        if cancellation_event and cancellation_event.is_set():
            return

        _execute_recovery_gate(engine, coord_engine, cancellation_event=cancellation_event)
    finally:
        # Ensure short-lived startup verification engines are cleanly disposed
        engine.dispose()
        if coord_engine is not engine:
            coord_engine.dispose()


class _ReconciliationSessions(NamedTuple):
    """Retained graph and coordination sessions and their verified topology."""

    graph_connection: Any
    coordination_connection: Any
    graph_identity: Any
    coordination_identity: Any
    combined: bool


def _reconciliation_sessions(stack: Any, engine: Any, coord_engine: Any) -> _ReconciliationSessions:
    """Open and prove the exact sessions retained for reconciliation verification."""
    from sqlalchemy.engine import make_url

    from src.data.postgresql_topology import read_database_identity, same_database

    graph_postgres = make_url(engine.url).get_backend_name() == "postgresql"
    coord_postgres = make_url(coord_engine.url).get_backend_name() == "postgresql"
    graph_connection = stack.enter_context(engine.connect()) if graph_postgres else None
    if coord_engine is engine:
        coord_connection = graph_connection
    else:
        coord_connection = stack.enter_context(coord_engine.connect()) if coord_postgres else None
    graph_identity = read_database_identity(graph_connection) if graph_postgres else None
    coord_identity = None
    if coord_postgres:
        coord_identity = (
            graph_identity if coord_connection is graph_connection else read_database_identity(coord_connection)
        )
    combined = coord_engine is engine
    if graph_postgres and coord_postgres:
        if graph_identity is None or coord_identity is None:
            raise SchemaCompatibilityError("runtime topology requires both live database identities")
        combined = same_database(graph_identity, coord_identity)
    return _ReconciliationSessions(graph_connection, coord_connection, graph_identity, coord_identity, combined)


def _verify_reconciliation_target(engine: Any, connection: Any, capabilities: set[str], combined: bool) -> None:
    """Run schema and authority checks on the already-proved caller-owned session."""
    from src.data.database import verify_database_schema, verify_runtime_database_authority

    options: dict[str, Any] = {"combined_topology": combined}
    if connection is not None:
        options["verification_connection"] = connection
    verify_database_schema(engine, required_capabilities=capabilities, **options)
    verify_runtime_database_authority(engine, required_capabilities=capabilities, **options)


def _has_shared_reconciliation_login(graph_connection: Any, coord_connection: Any, combined: bool) -> bool:
    """Prove shared authenticated login scope without replacing the retained sessions."""
    from sqlalchemy import text

    if not combined or graph_connection is None or coord_connection is graph_connection:
        return False
    graph_login = graph_connection.execute(text("SELECT session_user")).scalar_one()
    coordination_login = coord_connection.execute(text("SELECT session_user")).scalar_one()
    if (
        not isinstance(graph_login, str)
        or not graph_login
        or not isinstance(coordination_login, str)
        or not coordination_login
    ):
        raise SchemaCompatibilityError("runtime login identity could not be established")
    return graph_login == coordination_login


def _verify_reconciliation_identity(connection: Any, expected_identity: Any, component: str) -> None:
    """Reject identity drift on a retained session before recovery can proceed."""
    from src.data.postgresql_topology import read_database_identity

    if connection is not None and read_database_identity(connection) != expected_identity:
        raise SchemaCompatibilityError(f"{component} target identity changed during verification")


def _verify_reconciliation_schemas(engine: Any, coord_engine: Any) -> None:
    """Verify reconciliation schemas without exercising migration authority."""
    from contextlib import ExitStack

    from src.data.database import COORDINATION_RUNTIME_CAPABILITY, GRAPH_RUNTIME_CAPABILITY

    graph_capabilities = {GRAPH_RUNTIME_CAPABILITY}
    if coord_engine is engine:
        graph_capabilities.add(COORDINATION_RUNTIME_CAPABILITY)
    with ExitStack() as stack:
        sessions = _reconciliation_sessions(stack, engine, coord_engine)
        coordination_capabilities = {COORDINATION_RUNTIME_CAPABILITY}
        if _has_shared_reconciliation_login(
            sessions.graph_connection, sessions.coordination_connection, sessions.combined
        ):
            graph_capabilities.add(COORDINATION_RUNTIME_CAPABILITY)
            coordination_capabilities.add(GRAPH_RUNTIME_CAPABILITY)
        _verify_reconciliation_target(engine, sessions.graph_connection, graph_capabilities, sessions.combined)
        if coord_engine is not engine:
            _verify_reconciliation_target(
                coord_engine, sessions.coordination_connection, coordination_capabilities, sessions.combined
            )
        # Detect identity drift before publication/recovery is allowed to start.
        _verify_reconciliation_identity(sessions.graph_connection, sessions.graph_identity, "graph")
        if sessions.coordination_connection is not sessions.graph_connection:
            _verify_reconciliation_identity(
                sessions.coordination_connection, sessions.coordination_identity, "coordination"
            )


def _verify_auth_database(operation_guard: Any | None = None) -> None:
    """Verify credential schema and provisioning without mutating the auth database."""
    from .auth import user_repository
    from .database import (
        _bind_postgres_operation_guard,
        _PostgresOperationGuard,
        verify_runtime_authority,
        verify_schema_compatibility,
    )

    try:
        guard = operation_guard or _PostgresOperationGuard()
        with _bind_postgres_operation_guard(guard):
            verify_schema_compatibility()
            verify_runtime_authority()
            if not user_repository.has_users():
                raise SchemaCompatibilityError(
                    "API credential store has no users; run the explicit database migration command"
                )
    except SchemaCompatibilityError:
        raise
    except Exception as exc:  # noqa: BLE001 - sanitize catalog/driver failures at the startup boundary
        raise SchemaCompatibilityError(f"API credential database verification failed ({type(exc).__name__})") from None


def _consume_auth_database_verification_result(verification_task: asyncio.Task[Any]) -> None:
    """Retrieve a completed background verification result without leaking its exception."""
    with contextlib.suppress(asyncio.CancelledError, Exception):
        verification_task.result()


async def _stop_auth_database_verification(verification_task: asyncio.Task[Any], operation_guard: Any) -> None:
    """Stop a worker-owned auth verification and drain its task for a bounded interval."""
    operation_guard.cancel()
    done, _pending = await asyncio.wait(
        {verification_task},
        timeout=_AUTH_DATABASE_SHUTDOWN_TIMEOUT_SECONDS,
    )
    if done:
        _consume_auth_database_verification_result(verification_task)
    else:
        verification_task.add_done_callback(_consume_auth_database_verification_result)


def _execute_recovery_gate(engine: Any, coord_engine: Any, cancellation_event: threading.Event | None = None) -> None:
    """Execute unified startup stale-only orphan auto-recovery under distributed lock (H-P2-04)."""
    from src.logic.reconciliation_loop import run_unified_orphan_auto_recovery

    run_unified_orphan_auto_recovery(
        engine,
        coord_engine,
        cancel_event=cancellation_event,
        lock_ttl=int(_STARTUP_RECONCILIATION_LOCK_TTL_SECONDS),
    )


def _generate_startup_trace_ids() -> tuple[str, str]:
    """
    Generate deterministic or random trace and span IDs for startup.

    Generates W3C-compatible trace identifiers (32-char trace_id, 16-char span_id).
    These IDs can be correlated in downstream systems (e.g. Jaeger, Datadog)
    to trace the startup lifecycle alongside structured application logs.

    Note: `uuid4().hex` intrinsically returns 32 lowercase hex characters,
    making it ideal for natively forming OpenTelemetry/W3C traceparent IDs
    without additional transformations.

    This is extracted to a separate function primarily for testability, allowing
    unit tests to easily mock trace IDs without monkeypatching module-level uuid4.
    """
    return uuid4().hex, uuid4().hex[:16]


def _trace_or_unknown(val: str | None) -> str:
    """Return the given trace/span ID or 'unknown' if not set."""
    return val or "unknown"


async def _run_with_generated_trace(
    func: Callable[..., Any], *args: Any, to_thread: bool = False, **kwargs: Any
) -> tuple[str, str, Any]:
    """Run a callable within a generated trace context, returning trace info and result.

    If the callable raises an exception, the exception is stamped with `trace_id` and `span_id`.
    """
    trace_id, span_id = _generate_startup_trace_ids()
    async with async_trace_context(trace_id=trace_id, span_id=span_id):
        try:
            if to_thread:
                res = await asyncio.to_thread(func, *args, **kwargs)
            elif asyncio.iscoroutinefunction(func):
                res = await func(*args, **kwargs)
            else:
                res = func(*args, **kwargs)
            return trace_id, span_id, res
        except Exception as exc:
            if not hasattr(exc, "trace_id"):
                exc.trace_id = trace_id  # type: ignore[attr-defined]
            if not hasattr(exc, "span_id"):
                exc.span_id = span_id  # type: ignore[attr-defined]
            raise


async def _initialize_application_state(
    settings: GraphLifecycleSettings,
    has_persistence: bool,
    hosted_startup_degradation_allowed: bool,
) -> None:
    """Run startup reconciliation and initialize the graph, handling degraded startup."""
    await _verify_startup_auth_database()
    is_clean_install = await _reconcile_startup_graph(settings, has_persistence, hosted_startup_degradation_allowed)
    _initialize_startup_graph(is_clean_install, hosted_startup_degradation_allowed)


async def _verify_startup_auth_database() -> None:
    """Prove credential authority before accepting HTTP traffic."""
    # Credential compatibility is an authority boundary, not an optional hosted
    # fallback. It must fail closed before any HTTP traffic is accepted.
    from .database import _PostgresOperationGuard

    operation_guard = _PostgresOperationGuard()
    verification_task = asyncio.create_task(asyncio.to_thread(_verify_auth_database, operation_guard))
    try:
        await asyncio.wait_for(
            asyncio.shield(verification_task),
            timeout=_AUTH_DATABASE_VERIFICATION_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        await _stop_auth_database_verification(verification_task, operation_guard)
        raise SchemaCompatibilityError("API credential database verification timed out") from None
    except asyncio.CancelledError:
        await _stop_auth_database_verification(verification_task, operation_guard)
        raise


async def _reconcile_startup_graph(
    settings: GraphLifecycleSettings, has_persistence: bool, hosted_startup_degradation_allowed: bool
) -> bool:
    """Reconcile durable startup state with the existing hosted fallback policy."""
    is_clean_install = False
    if has_persistence:
        try:
            is_clean_install = await _perform_startup_reconciliation(settings)
        except SchemaCompatibilityError:
            raise
        except (SQLAlchemyError, OSError, RuntimeError) as exc:
            if not hosted_startup_degradation_allowed:
                raise
            log_event(
                logger,
                logging.WARNING,
                ObservabilityEvent(
                    event="startup_degraded",
                    message=("Hosted fallback startup reconciliation failed; continuing with degraded boot."),
                    metadata={
                        "error": type(exc).__name__,
                        "phase": "reconciliation",
                        "trace_id": _trace_or_unknown(get_trace_id()),
                        "span_id": _trace_or_unknown(get_span_id()),
                    },
                ),
            )
    return is_clean_install


def _initialize_startup_graph(is_clean_install: bool, hosted_startup_degradation_allowed: bool) -> None:
    """Load the graph or retain the explicitly allowed unavailable startup state."""
    # Required initialization for all environments to ensure state validity
    try:
        get_graph()
    except (LegacyPublicationNeedsRebuild, UnqualifiedPublicationNeedsRebuild):
        logger.warning("Legacy or unqualified graph withheld at startup pending an authorized rebuild.")
    except (SQLAlchemyError, OSError, AuthoritativeGraphUnavailableError) as exc:
        if not (hosted_startup_degradation_allowed or is_clean_install):
            raise
        log_event(
            logger,
            logging.WARNING,
            ObservabilityEvent(
                event="startup_degraded",
                message=(
                    "No published graph at startup; awaiting initial rebuild."
                    if is_clean_install
                    else "Hosted fallback graph bootstrap failed; continuing with degraded boot."
                ),
                metadata={
                    "error": type(exc).__name__,
                    "phase": "graph_bootstrap",
                    "trace_id": _trace_or_unknown(get_trace_id()),
                    "span_id": _trace_or_unknown(get_span_id()),
                },
            ),
        )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Manage application startup and shutdown tasks for the FastAPI application."""
    from src.observability.tracing import setup_tracing, shutdown_tracing

    from .graph_lifecycle_providers import get_graph_lifecycle_settings
    from .metrics import (
        APPLICATION_STARTUP_DURATION,
        APPLICATION_STARTUP_FAILURE_TOTAL,
        APPLICATION_STARTUP_SUCCESS_TOTAL,
        record_rate_limit_backend,
        update_graph_persistence_configured,
    )
    from .rate_limit import classify_rate_limit_backend

    setup_tracing()
    restart_runtime()
    record_rate_limit_backend(classify_rate_limit_backend())
    start_time = time.perf_counter()
    trace_id: str | None = None
    span_id: str | None = None
    try:
        settings = get_graph_lifecycle_settings()
        database_url = _get_durable_graph_database_url(settings)
        has_persistence_flag = getattr(settings, "has_durable_graph_persistence", None)
        has_persistence = bool(has_persistence_flag) if has_persistence_flag is not None else bool(database_url)
        update_graph_persistence_configured(has_persistence)
        hosted_startup_degradation_allowed = should_degrade_hosted_startup(settings)
        trace_id, span_id = _generate_startup_trace_ids()

        # Wrap the entire state initialization in a dedicated trace context.
        # This guarantees a fail-fast startup: if context initialization or graph
        # load fails, it will raise immediately before FastAPI accepts HTTP traffic.
        async with async_trace_context(trace_id=trace_id, span_id=span_id):
            logger.debug("Initiating traced startup sequence (trace_id=%s, span_id=%s)", trace_id, span_id)
            await _initialize_application_state(
                settings,
                has_persistence,
                hosted_startup_degradation_allowed,
            )

        sync_task, slo_task, recon_task = _start_background_tasks(has_persistence, settings)
        APPLICATION_STARTUP_SUCCESS_TOTAL.inc()
    except Exception as exc:
        with trace_context(trace_id=trace_id, span_id=span_id):
            log_event(
                logger,
                logging.CRITICAL,
                ObservabilityEvent(
                    event=APPLICATION_STARTUP_FAILED_EVENT,
                    message=f"Application startup failed: {type(exc).__name__}",
                    metadata={
                        "error": type(exc).__name__,
                        "trace_id": trace_id,
                        "span_id": span_id,
                    },
                ),
            )
        APPLICATION_STARTUP_FAILURE_TOTAL.inc()
        raise
    finally:
        APPLICATION_STARTUP_DURATION.observe(time.perf_counter() - start_time)

    yield

    await _perform_orderly_shutdown(sync_task, slo_task, recon_task, has_persistence)
    shutdown_tracing()


async def _perform_startup_reconciliation(settings: GraphLifecycleSettings) -> bool:
    """
    Run startup reconciliation with timeout and error handling.

    Returns:
        bool: True when startup may proceed without a published graph (verified clean install, or a verified
            history in which no rebuild has ever published a graph). Graph reads stay unavailable until the
            first rebuild publishes. False otherwise.
    """
    from src.logic.recovery_gate import ExecutionBlockedError

    cancellation_event = threading.Event()
    try:
        try:
            await asyncio.wait_for(
                asyncio.to_thread(_run_startup_reconciliation, settings, cancellation_event),
                timeout=120,
            )
        except (TimeoutError, asyncio.TimeoutError):  # pylint: disable=overlapping-except
            # Signal background thread to abort further processing
            cancellation_event.set()
            log_event(
                logger,
                logging.CRITICAL,
                ObservabilityEvent(
                    event="startup_reconciliation_timeout",
                    message="Startup reconciliation timed out after 120s",
                ),
            )
            raise RuntimeError("Startup reconciliation timed out") from None
        return False
    except SchemaCompatibilityError:
        raise
    except ExecutionBlockedError as exc:
        return await _handle_reconciliation_blocked_bounded(exc, settings)
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event="startup_reconciliation_failed",
                message=f"Failed to load persisted graph during startup: {type(exc).__name__}",
                metadata={
                    "error": type(exc).__name__,
                    "phase": "reconciliation",
                    "trace_id": _trace_or_unknown(get_trace_id()),
                    "span_id": _trace_or_unknown(get_span_id()),
                },
            ),
        )
        # Keep the public message and exception chain sanitized: do not embed
        # str(exc) (may contain DB URLs/secrets). Type name is logged above.
        raise RuntimeError("Failed to load persisted graph during startup") from None


class _BlockedVerification:
    """Own one read-only worker deadline and its cancellable database connections."""

    def __init__(self, seconds: float) -> None:
        """Start a shared deadline covering all evidence probes."""
        from .database import _PostgresOperationGuard

        self.deadline = time.monotonic() + seconds
        self.cancelled = threading.Event()
        self.guard = _PostgresOperationGuard()

    def remaining(self) -> float:
        """Reject expired evidence before starting another operation."""
        remaining = self.deadline - time.monotonic()
        if self.cancelled.is_set() or remaining <= 0:
            raise TimeoutError("Startup evidence deadline expired")
        return remaining

    def cancel(self) -> None:
        """Stop subsequent work and cancel active PostgreSQL evidence connections."""
        self.cancelled.set()
        self.guard.cancel()


_BLOCKED_VERIFICATION: ContextVar[_BlockedVerification | None] = ContextVar("blocked_verification", default=None)


def _create_startup_evidence_engine(url: str) -> Any:
    """Apply operation-local connection/query bounds without changing runtime engines."""
    from sqlalchemy import event

    from src.data.database import create_engine_from_url

    operation = _BLOCKED_VERIFICATION.get()
    engine = create_engine_from_url(url)
    if operation is None:
        return engine
    try:
        operation.remaining()
        if engine.dialect.name == "postgresql":

            @event.listens_for(engine, "do_connect")
            def _bound_connect(_dialect: Any, _record: Any, _args: Any, params: Any) -> None:
                """Bound initial connection and reject options that can override query limits."""
                remaining = operation.remaining()
                if params.get("options"):
                    raise SchemaCompatibilityError("Startup evidence connection options are unsupported")
                params["connect_timeout"] = max(1, min(5, int(remaining)))
                params["options"] = f"-c statement_timeout={max(1, int(remaining * 1000))}"

            @event.listens_for(engine, "connect")
            def _track_connection(connection: Any, _record: Any) -> None:
                """Cancel connections acquired after worker cancellation as well as active ones."""
                operation.guard.register(connection)

            @event.listens_for(engine, "before_cursor_execute")
            def _bound_query(
                _connection: Any, cursor: Any, _statement: Any, _params: Any, _context: Any, _many: Any
            ) -> None:
                """Clamp every query to the remaining shared deadline."""
                remaining = operation.remaining()
                cursor.execute("SET statement_timeout = %s", (max(1, int(remaining * 1000)),))

        elif engine.dialect.name == "sqlite":

            @event.listens_for(engine, "checkout")
            def _bound_sqlite(connection: Any, _record: Any, _proxy: Any) -> None:
                """Interrupt SQLite evidence work when the shared deadline expires."""
                connection.execute(f"PRAGMA busy_timeout = {max(1, int(operation.remaining() * 1000))}")
                connection.set_progress_handler(
                    lambda: int(operation.cancelled.is_set() or time.monotonic() >= operation.deadline), 1000
                )

        else:
            raise SchemaCompatibilityError("Unsupported startup evidence database driver")
        return engine
    except Exception:
        engine.dispose()
        raise


def _run_blocked_verification(exc: Any, settings: GraphLifecycleSettings, operation: _BlockedVerification) -> bool:
    """Bind the deadline across all evidence checks and reject late success."""
    token = _BLOCKED_VERIFICATION.set(operation)
    try:
        operation.remaining()
        result = _handle_reconciliation_blocked(exc, settings)
        operation.remaining()
        return result
    finally:
        _BLOCKED_VERIFICATION.reset(token)
        operation.cancel()


def _is_genuine_clean_install(settings: GraphLifecycleSettings) -> bool:
    """Verify that durable persistence genuinely has zero rebuild jobs (clean install)."""
    try:
        from src.data.database import create_session_factory
        from src.data.repository import AssetGraphRepository, session_scope

        resolved_url = _resolve_startup_reconciliation_url(settings)
        engine = _create_startup_evidence_engine(resolved_url)
        try:
            session_factory = create_session_factory(engine)
            with session_scope(session_factory) as session:
                repo = AssetGraphRepository(session)
                return repo.get_latest_rebuild_job() is None
        finally:
            engine.dispose()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Clean-install verification failed: %s; failing closed.", type(exc).__name__)
        return False


def _is_quiescent_established_state(settings: GraphLifecycleSettings) -> bool:
    """Verify that durable persistence has a terminal latest rebuild job (quiescent)."""
    try:
        from src.data.database import create_session_factory
        from src.data.db_models import RebuildJobStatus
        from src.data.repository import AssetGraphRepository, session_scope

        resolved_url = _resolve_startup_reconciliation_url(settings)
        engine = _create_startup_evidence_engine(resolved_url)
        try:
            session_factory = create_session_factory(engine)
            with session_scope(session_factory) as session:
                repo = AssetGraphRepository(session)
                latest = repo.get_latest_rebuild_job()
                return latest is not None and latest.status in (
                    RebuildJobStatus.SUCCEEDED,
                    RebuildJobStatus.FAILED,
                    RebuildJobStatus.CANCELLED,
                )
        finally:
            engine.dispose()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Quiescent state verification failed: %s; failing closed.", type(exc).__name__)
        return False


def _has_never_published_graph(settings: GraphLifecycleSettings) -> bool:
    """
    Verify that rebuild history exists but no rebuild has ever published a graph.

    True only when the latest rebuild job is FAILED or CANCELLED and no SUCCEEDED job exists. A SUCCEEDED job
    means a graph was published, so a missing graph is then an anomaly that must keep failing closed.
    """
    try:
        from src.data.database import create_session_factory
        from src.data.db_models import RebuildJobStatus
        from src.data.repository import AssetGraphRepository, session_scope

        resolved_url = _resolve_startup_reconciliation_url(settings)
        engine = _create_startup_evidence_engine(resolved_url)
        try:
            session_factory = create_session_factory(engine)
            with session_scope(session_factory) as session:
                repo = AssetGraphRepository(session)
                latest = repo.get_latest_rebuild_job()
                if latest is None or latest.status not in (RebuildJobStatus.FAILED, RebuildJobStatus.CANCELLED):
                    return False
                return repo.get_latest_successful_rebuild_job() is None
        finally:
            engine.dispose()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Unpublished-history verification failed: %s; failing closed.", type(exc).__name__)
        return False


async def _handle_reconciliation_blocked_bounded(exc: Any, settings: GraphLifecycleSettings) -> bool:
    """Run blocked-reconciliation verification off the event loop, bounded by a timeout.

    The verification opens database connections, so it must not run on the async startup thread and must not
    outlive the same kind of bound that protects the reconciliation worker itself.
    """
    operation = _BlockedVerification(_STARTUP_BLOCKED_VERIFICATION_TIMEOUT_SECONDS)
    task = asyncio.create_task(asyncio.to_thread(_run_blocked_verification, exc, settings, operation))
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=_STARTUP_BLOCKED_VERIFICATION_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        await _stop_auth_database_verification(task, operation)
        raise
    except asyncio.TimeoutError:
        await _stop_auth_database_verification(task, operation)
        log_event(
            logger,
            logging.CRITICAL,
            ObservabilityEvent(
                event="startup_reconciliation_timeout",
                message=(
                    "Startup blocked-state verification timed out after "
                    f"{_STARTUP_BLOCKED_VERIFICATION_TIMEOUT_SECONDS:g}s"
                ),
            ),
        )
        raise RuntimeError("Startup reconciliation timed out") from None


def _handle_reconciliation_blocked(exc: Any, settings: GraphLifecycleSettings) -> bool:
    """Handle ExecutionBlockedError from RecoveryGate with independent clean-install and quiescent-state proof."""
    if exc.action == "wait" and exc.inconsistency_type == "none":
        if _is_genuine_clean_install(settings):
            log_event(
                logger,
                logging.INFO,
                ObservabilityEvent(
                    event="startup_reconciliation_benign_clean_install",
                    message=(
                        "Benign clean-install verified on startup (action=wait, inconsistency=none, "
                        "zero prior rebuild jobs). Proceeding with startup."
                    ),
                ),
            )
            return True
        if _has_never_published_graph(settings):
            log_event(
                logger,
                logging.INFO,
                ObservabilityEvent(
                    event="startup_reconciliation_no_published_graph",
                    message=(
                        "No published graph verified on startup (action=wait, inconsistency=none, "
                        "latest rebuild failed or cancelled, no successful rebuild recorded). "
                        "Proceeding with startup; graph reads remain unavailable until a rebuild publishes."
                    ),
                ),
            )
            return True
        if _is_quiescent_established_state(settings):
            log_event(
                logger,
                logging.INFO,
                ObservabilityEvent(
                    event="startup_reconciliation_quiescent_state",
                    message=(
                        "Quiescent rebuild state verified on startup (action=wait, inconsistency=none, "
                        "prior rebuild jobs terminated). Proceeding with startup."
                    ),
                ),
            )
            return False
    log_event(
        logger,
        logging.CRITICAL,
        ObservabilityEvent(
            event="startup_reconciliation_blocked",
            message=f"Application startup BLOCKED by RecoveryGate safety invariant: {type(exc).__name__}",
            metadata={"error": type(exc).__name__},
        ),
    )
    raise exc from None


def _start_background_tasks(
    has_persistence: bool, settings: GraphLifecycleSettings
) -> tuple[asyncio.Task | None, asyncio.Task, asyncio.Task | None]:
    """Initialize and start background synchronization, SLO, and reconciliation tasks."""
    sync_task: asyncio.Task | None = None
    recon_task: asyncio.Task | None = None
    if has_persistence:
        init_rebuild_executor(settings)
        interval = getattr(settings, "graph_sync_interval_seconds", 60.0)
        sync_task = asyncio.create_task(_graph_synchronization_loop(interval_seconds=interval))

        recon_interval = getattr(settings, "reconciliation_interval_seconds", interval)
        from src.data.distributed_lock import MAX_TTL
        from src.logic.reconciliation_loop import periodic_reconciliation_loop

        recon_url = _resolve_startup_reconciliation_url(settings)
        coord_setting = getattr(settings, "coordination_database_url", None)
        coord_url = coord_setting.strip() if isinstance(coord_setting, str) else coord_setting
        coord_url = coord_url or recon_url
        lock_ttl_seconds = max(1, min(int(getattr(settings, "rebuild_lock_ttl_seconds", MAX_TTL)), MAX_TTL))

        recon_task = asyncio.create_task(
            periodic_reconciliation_loop(
                interval_seconds=recon_interval,
                database_url=recon_url,
                coordination_database_url=coord_url,
                is_shutdown_fn=lambda: (
                    get_runtime_lifecycle_state()
                    in (
                        GraphRuntimeLifecycleState.SHUTTING_DOWN,
                        GraphRuntimeLifecycleState.STOPPED,
                    )
                ),
                is_ready_fn=lambda: get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.READY,
                run_with_trace_fn=_run_with_generated_trace,
                cancel_event=None,
                lock_ttl_seconds=lock_ttl_seconds,
            )
        )

    slo_task = asyncio.create_task(_slo_evaluation_loop())
    return sync_task, slo_task, recon_task


async def _perform_orderly_shutdown(
    sync_task: asyncio.Task | None,
    slo_task: asyncio.Task,
    recon_task: asyncio.Task | None,
    has_persistence: bool,
) -> None:
    """Initiate orderly shutdown of background tasks and executors."""
    log_event(
        logger,
        logging.INFO,
        ObservabilityEvent(
            event="application_teardown_initiated",
            message="Initiating orderly application lifespan teardown processing...",
        ),
    )
    begin_drain()

    if sync_task is not None:
        sync_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):  # NOSONAR
            await sync_task

    if recon_task is not None:
        recon_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):  # NOSONAR
            await recon_task

    slo_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):  # NOSONAR
        await slo_task

    if has_persistence:
        shutdown_rebuild_executor()

    complete_shutdown()

    log_event(
        logger,
        logging.INFO,
        ObservabilityEvent(
            event="application_teardown_completed",
            message="Application context lifespan termination finalized successfully.",
        ),
    )


async def _graph_synchronization_loop(interval_seconds: float) -> None:
    """Continuously synchronize the in-memory graph with persistent rebuild updates until shutdown."""
    base_interval = max(1.0, float(interval_seconds))
    current_interval = base_interval
    max_interval = base_interval * 32  # cap at 32× base interval
    is_in_error_state = False

    while True:
        try:
            await asyncio.sleep(current_interval)

            if get_runtime_lifecycle_state() in (
                GraphRuntimeLifecycleState.SHUTTING_DOWN,
                GraphRuntimeLifecycleState.STOPPED,
            ):
                return

            await _run_with_generated_trace(sync_with_latest_rebuild, to_thread=True)

            # Reset on successful sync
            if is_in_error_state:
                log_event(
                    logger,
                    logging.INFO,
                    ObservabilityEvent(
                        event="graph_sync_database_connection_restored",
                        message="Database connection restored.",
                    ),
                )
                is_in_error_state = False
            current_interval = base_interval

        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not is_in_error_state:
                log_event(
                    logger,
                    logging.WARNING,
                    ObservabilityEvent(
                        event="graph_sync_transient_error",
                        message=(
                            f"Unexpected transient error in graph synchronization loop ({type(exc).__name__}). "
                            "Engaging backoff policy."
                        ),
                        metadata={
                            "error": type(exc).__name__,
                            "trace_id": getattr(exc, "trace_id", "unknown"),
                            "span_id": getattr(exc, "span_id", "unknown"),
                        },
                    ),
                )
                is_in_error_state = True

            # Exponential backoff + randomized jitter applied cleanly to the next cycle
            backoff = min(current_interval * 2, max_interval)
            jitter = random.uniform(0, 0.1 * backoff)
            current_interval = min(backoff + jitter, max_interval)


async def _slo_evaluation_loop() -> None:
    """Periodically evaluate SLOs and update Prometheus metrics and logs.

    Includes exponential backoff on failures and checks lifecycle state.
    """
    from .slo_evaluator import SLOEvaluator

    settings = get_settings()
    base_interval = settings.slo_evaluation_interval_seconds
    current_interval = base_interval
    max_interval = base_interval * 32

    evaluator = SLOEvaluator(settings=settings)

    while True:
        try:
            await asyncio.sleep(current_interval)

            if get_runtime_lifecycle_state() in (
                GraphRuntimeLifecycleState.SHUTTING_DOWN,
                GraphRuntimeLifecycleState.STOPPED,
            ):
                return

            await _run_with_generated_trace(evaluator.evaluate_all, trigger_side_effects=True, to_thread=False)

            # Reset on success
            current_interval = base_interval

        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_event(
                logger,
                logging.WARNING,
                ObservabilityEvent(
                    event="slo_background_evaluation_failed",
                    message=f"Background SLO evaluation failed: {type(exc).__name__}. Engaging backoff.",
                    metadata={
                        "error": type(exc).__name__,
                        "trace_id": getattr(exc, "trace_id", "unknown"),
                        "span_id": getattr(exc, "span_id", "unknown"),
                    },
                ),
            )
            # Exponential backoff
            current_interval = min(current_interval * 2, max_interval)


def _openapi_urls_for_environment() -> tuple[str | None, str | None, str | None]:
    """Disable OpenAPI/Swagger/ReDoc endpoints in staging and production unless explicitly enabled."""
    env = os.getenv("ENV", "development").strip().lower()
    explicit_enable = os.getenv("ENABLE_OPENAPI_DOCS", "").strip().lower() in {"1", "true", "yes"}
    if env in {"production", "staging"} and not explicit_enable:
        return None, None, None
    return "/docs", "/redoc", "/openapi.json"


def create_app() -> FastAPI:
    """Create and configure the FastAPI application instance."""
    setup_logging()
    initialize_sentry()
    docs_url, redoc_url, openapi_url = _openapi_urls_for_environment()
    app = FastAPI(
        title="Financial Asset Relationship API",
        description="REST API for Financial Asset Relationship Database",
        version="1.0.0",
        lifespan=lifespan,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
    )

    configure_runtime_shared_state()
    from . import rate_limit as rate_limit_module

    app.state.limiter = rate_limit_module.limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]

    @app.exception_handler(SharedStateUnavailableError)
    async def _shared_state_unavailable_handler(_request: Request, _exc: SharedStateUnavailableError) -> JSONResponse:
        """Fail closed with sanitized 503 when shared coordination state is unavailable."""
        return JSONResponse(
            status_code=503,
            content={"detail": "Shared coordination state unavailable."},
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(SharedStateCapacityError)
    async def _shared_state_capacity_handler(_request: Request, _exc: SharedStateCapacityError) -> JSONResponse:
        """Fail closed with sanitized 503 when shared coordination state capacity is exhausted."""
        return JSONResponse(
            status_code=503,
            content={"detail": "Shared coordination state capacity exhausted."},
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(Exception)
    async def _server_error_handler(_request: Request, _exc: Exception) -> PlainTextResponse:
        """Protect the default unhandled-error response from content sniffing."""
        return PlainTextResponse(
            "Internal Server Error", status_code=500, headers={"X-Content-Type-Options": "nosniff"}
        )

    app.add_middleware(InstitutionalIPLimitMiddleware)
    app.add_middleware(TenantQuotaMiddleware, settings=get_settings())

    @app.exception_handler(AuthoritativeGraphUnavailableError)
    async def _graph_unavailable_handler(_request: Request, _exc: AuthoritativeGraphUnavailableError) -> JSONResponse:
        """Return the bounded unavailable-graph response without provider details."""
        return JSONResponse(
            status_code=503,
            content={"detail": "Graph not yet published; awaiting initial rebuild."},
        )

    configure_cors(app)

    # Register RequestMetricsMiddleware before CorrelationMiddleware.
    app.add_middleware(RequestMetricsMiddleware)
    app.add_middleware(CorrelationMiddleware)

    app.include_router(auth_router)
    app.include_router(assertions_router)
    app.include_router(ingestion_router)
    app.include_router(research_runs_router)
    app.include_router(onboarding_router)
    app.include_router(system_router)
    app.include_router(sla_router)
    app.include_router(graph_admin_router)
    app.include_router(assets_router)
    app.include_router(relationships_router)
    app.include_router(visualization_router)
    app.include_router(metrics_router)

    return app


app = create_app()
