"""System and metadata API routes."""

import asyncio
import concurrent.futures
import hmac
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any, Literal, NoReturn, cast

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest  # pylint: disable=import-error

from src.config import get_settings
from src.governance import audit
from src.models.financial_models import AssetClass
from src.observability.facade import ObservabilityEvent, log_event

from .. import graph_lifecycle
from ..api_models import (
    DatabaseHealthResponse,
    DetailedHealthResponse,
    GraphHealthResponse,
    SLOEvaluationResultModel,
    SLOSummary,
)
from ..graph_lifecycle_providers import (
    GraphPersistenceNonDurableError,
    GraphPersistenceNotConfiguredError,
    get_graph_lifecycle_settings,
    resolve_durable_graph_persistence_url,
    resolve_hosted_graph_database_url,
)
from ..router_helpers import get_graph, logger
from ..shared_state import (
    SharedStateConfigurationError,
    is_shared_state_required,
    resolve_shared_state_redis_url,
    validate_shared_redis_url,
)
from ..slo_evaluator import SLOEvaluator

router = APIRouter()

SUPPORTED_DATABASE_TYPE = Literal["sqlite", "postgresql"]


def _get_slo_summary() -> SLOSummary:
    """Evaluate all SLOs and return a summary without triggering side-effects."""
    try:
        evaluator = SLOEvaluator()
        # Side-effects (metrics/logs) are handled by background task, not GET request
        results = evaluator.evaluate_all(trigger_side_effects=False)
        overall_compliant = all(r.is_compliant for r in results)

        eval_models = [
            SLOEvaluationResultModel(
                slo_name=r.slo_name,
                is_compliant=r.is_compliant,
                current_value=r.current_value,
                threshold=r.threshold,
                margin=r.margin,
            )
            for r in results
        ]

        return SLOSummary(overall_compliant=overall_compliant, evaluations=eval_models)
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event="slo_evaluation_failed",
                message=f"Error evaluating SLOs: {type(exc).__name__}",
                metadata={"error": type(exc).__name__},
            ),
        )
        raise HTTPException(status_code=500, detail="SLO evaluation failed") from exc


@router.get("/")
async def root() -> dict[str, Any]:
    """Return API metadata and key endpoint paths."""
    return {
        "message": "Financial Asset Relationship API",
        "version": "1.0.0",
        "endpoints": {
            "assets": "/api/assets",
            "asset_detail": "/api/assets/{asset_id}",
            "relationships": "/api/relationships",
            "metrics": "/api/metrics",
            "visualization": "/api/visualization",
        },
    }


@router.get("/api/health")
async def health_check() -> dict[str, Any]:
    """Return service liveness status."""
    return {"status": "healthy", "graph_initialized": True}


_READY_LIFECYCLE_STATES = frozenset({"ready", "rebuilding"})
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}
_READINESS_PROBE_MAX_WORKERS = 2
_READINESS_PROBE_TIMEOUT_SECONDS = 2.0
_READINESS_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=_READINESS_PROBE_MAX_WORKERS,
    thread_name_prefix="readiness-probe",
)
_READINESS_SLOT_SEMAPHORE = threading.BoundedSemaphore(_READINESS_PROBE_MAX_WORKERS)
_PROBE_ENGINES_LOCK = threading.Lock()
_PROBE_ENGINES: dict[tuple[str, int], Any] = {}


def _dispose_probe_engines() -> None:
    """Dispose all cached readiness probe engines (for shutdown and deterministic test teardown)."""
    with _PROBE_ENGINES_LOCK:
        engines = list(_PROBE_ENGINES.values())
        _PROBE_ENGINES.clear()
    for engine in engines:
        try:
            engine.dispose()
        except Exception:
            pass


def _get_or_create_probe_engine(url: str, *, connect_timeout: int) -> tuple[Any, str]:
    """Return a cached bounded probe engine and backend name for ``url``."""
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    try:
        backend = make_url(url).get_backend_name()
    except Exception:
        backend = ""

    cache_key = (url, connect_timeout)
    with _PROBE_ENGINES_LOCK:
        cached = _PROBE_ENGINES.get(cache_key)
        if cached is not None:
            return cached, backend

        connect_args: dict[str, Any] = {}
        engine_kwargs: dict[str, Any] = {"pool_pre_ping": False}
        if backend == "postgresql":
            connect_args = {"connect_timeout": connect_timeout}
            engine_kwargs.update(
                {
                    "pool_size": _READINESS_PROBE_MAX_WORKERS,
                    "max_overflow": 0,
                    "pool_timeout": max(0.25, float(connect_timeout)),
                }
            )
        elif backend == "sqlite":
            connect_args = {"timeout": float(connect_timeout)}

        engine = create_engine(url, connect_args=connect_args, **engine_kwargs)
        _PROBE_ENGINES[cache_key] = engine
        return engine, backend


def _probe_sqlalchemy_url(
    url: str,
    *,
    event_prefix: str,
    deadline: float,
    probe_sql: str = "SELECT 1",
) -> bool:
    """Execute a bounded reachability probe honoring the shared monotonic ``deadline``."""
    remaining = deadline - time.monotonic()
    if remaining <= 0.0:
        return False

    from sqlalchemy import text

    connect_timeout = max(1, int(remaining))
    statement_timeout_ms = max(50, int(remaining * 1000))
    try:
        engine, backend = _get_or_create_probe_engine(url, connect_timeout=connect_timeout)
        with engine.connect() as conn:
            if backend == "postgresql":
                with conn.begin():
                    conn.execute(text(f"SET LOCAL statement_timeout = {statement_timeout_ms}"))
                    conn.execute(text(probe_sql))
            else:
                conn.execute(text(probe_sql))
        return True
    except Exception as exc:
        log_event(
            logger,
            logging.WARNING,
            ObservabilityEvent(
                event=f"readiness_{event_prefix}_unreachable",
                message=f"Readiness {event_prefix} reachability probe failed: {type(exc).__name__}",
                metadata={"error": type(exc).__name__},
            ),
        )
        return False


def _check_durable_boundary_reachable(
    *,
    url_resolver: Callable[[], str],
    event_prefix: str,
    deadline: float,
) -> tuple[bool, bool]:
    """Resolve and probe one optional durable database boundary within the shared deadline."""
    try:
        resolved_url = url_resolver()
    except (GraphPersistenceNotConfiguredError, GraphPersistenceNonDurableError):
        return False, True
    except Exception as exc:
        log_event(
            logger,
            logging.WARNING,
            ObservabilityEvent(
                event=f"readiness_{event_prefix}_config_failed",
                message=f"Readiness {event_prefix} config check failed: {type(exc).__name__}",
                metadata={"error": type(exc).__name__},
            ),
        )
        return True, False
    if deadline - time.monotonic() <= 0.0:
        return True, False
    return True, _probe_sqlalchemy_url(resolved_url, event_prefix=event_prefix, deadline=deadline)


def _check_graph_database_reachable(*, deadline: float | None = None) -> tuple[bool, bool]:
    """Check whether durable graph persistence is configured and reachable within the shared deadline."""
    effective_deadline = deadline if deadline is not None else time.monotonic() + _READINESS_PROBE_TIMEOUT_SECONDS
    return _check_durable_boundary_reachable(
        url_resolver=lambda: resolve_durable_graph_persistence_url(
            resolve_hosted_graph_database_url(get_graph_lifecycle_settings())
        ),
        event_prefix="graph_db",
        deadline=effective_deadline,
    )


def _check_coordination_database_reachable(*, deadline: float | None = None) -> tuple[bool, bool]:
    """Check whether a separate COORDINATION_DATABASE_URL boundary is configured and reachable."""
    raw_coord = os.getenv("COORDINATION_DATABASE_URL", "").strip()
    if not raw_coord:
        return False, True
    effective_deadline = deadline if deadline is not None else time.monotonic() + _READINESS_PROBE_TIMEOUT_SECONDS
    return _check_durable_boundary_reachable(
        url_resolver=lambda: resolve_durable_graph_persistence_url(raw_coord),
        event_prefix="coordination_db",
        deadline=effective_deadline,
    )


def _probe_redis_url(
    redis_url: str,
    *,
    event_prefix: str,
    deadline: float,
) -> bool:
    """Execute a bounded Redis PING probe honoring the shared monotonic ``deadline``."""
    remaining = deadline - time.monotonic()
    if remaining <= 0.0:
        return False

    from urllib.parse import urlsplit, urlunsplit

    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    parsed = urlsplit(redis_url.strip())
    normalized = urlunsplit(parsed._replace(scheme=parsed.scheme.lower()))
    tls_kwargs: dict[str, Any] = (
        {"ssl_cert_reqs": "required", "ssl_check_hostname": True} if normalized.startswith("rediss://") else {}
    )
    client: Redis | None = None
    try:
        timeout = max(0.05, remaining)
        client = Redis.from_url(
            normalized,
            socket_connect_timeout=timeout,
            socket_timeout=timeout,
            max_connections=1,
            retry=Retry(NoBackoff(), 0),
            retry_on_timeout=False,
            **tls_kwargs,
        )
        return bool(client.ping())
    except Exception as exc:
        log_event(
            logger,
            logging.WARNING,
            ObservabilityEvent(
                event=f"readiness_{event_prefix}_unreachable",
                message=f"Readiness {event_prefix} reachability probe failed: {type(exc).__name__}",
                metadata={"error": type(exc).__name__},
            ),
        )
        return False
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def _resolve_required_redis_urls(
    settings: Any,
    *,
    shared_required: bool,
    quota_required: bool,
) -> list[str] | None:
    """Resolve and validate all required Redis URLs; return None when any required URL is missing/invalid."""
    urls: list[str] = []
    if shared_required:
        try:
            shared_url = resolve_shared_state_redis_url()
        except SharedStateConfigurationError as exc:
            log_event(
                logger,
                logging.WARNING,
                ObservabilityEvent(
                    event="readiness_shared_state_config_failed",
                    message=f"Readiness shared_state config check failed: {type(exc).__name__}",
                    metadata={"error": type(exc).__name__},
                ),
            )
            return None
        if not shared_url:
            return None
        urls.append(shared_url)

    if quota_required:
        quota_url = (getattr(settings, "tenant_quota_redis_url", None) or "").strip()
        if not quota_url:
            return None
        try:
            validated_quota_url = validate_shared_redis_url(quota_url, env_var="TENANT_QUOTA_REDIS_URL")
        except SharedStateConfigurationError as exc:
            log_event(
                logger,
                logging.WARNING,
                ObservabilityEvent(
                    event="readiness_tenant_quota_redis_config_failed",
                    message=f"Readiness tenant_quota Redis config check failed: {type(exc).__name__}",
                    metadata={"error": type(exc).__name__},
                ),
            )
            return None
        if validated_quota_url not in urls:
            urls.append(validated_quota_url)

    return urls


def _check_shared_state_reachable(*, deadline: float | None = None) -> tuple[bool, bool, bool]:
    """Check whether required shared state (Redis / institutional quota store) is reachable within deadline.

    Returns:
        tuple[bool, bool, bool]: ``(required, configured, reachable)``.
        In optional mode (``required=False``), readiness does not block on or fail for optional Redis.
        In required mode (``required=True``), missing/invalid/unreachable/slow Redis fails readiness.
    """
    settings = get_settings()
    shared_required = is_shared_state_required()
    quota_required = bool(getattr(settings, "tenant_quota_enabled", False))
    if not (shared_required or quota_required):
        try:
            optional_url = resolve_shared_state_redis_url()
        except SharedStateConfigurationError:
            return False, False, True
        return False, optional_url is not None, True

    effective_deadline = deadline if deadline is not None else time.monotonic() + _READINESS_PROBE_TIMEOUT_SECONDS
    urls_to_probe = _resolve_required_redis_urls(
        settings, shared_required=shared_required, quota_required=quota_required
    )
    if not urls_to_probe:
        return True, False, False

    for url in urls_to_probe:
        if effective_deadline - time.monotonic() <= 0.0:
            return True, True, False
        if not _probe_redis_url(url, event_prefix="shared_state", deadline=effective_deadline):
            return True, True, False
    return True, True, True


def _is_serving_lifecycle_state(state_value: str | None) -> bool:
    """Return True only when lifecycle state is an active serving state (READY or REBUILDING)."""
    return (state_value or "").strip().lower() in _READY_LIFECYCLE_STATES


def _build_readiness_payload(
    *,
    is_ready: bool,
    graph_health: GraphHealthResponse,
    reported_lifecycle_state: str,
    db_health: DatabaseHealthResponse,
    graph_db_configured: bool,
    graph_db_reachable: bool,
    coord_db_configured: bool,
    coord_db_reachable: bool,
    shared_state_required: bool = False,
    shared_state_configured: bool = False,
    shared_state_reachable: bool = True,
    reason: str | None = None,
) -> dict[str, Any]:
    """Build a consistent readiness payload across all serving, draining, and timeout paths."""
    payload: dict[str, Any] = {
        "status": "ready" if is_ready else "not_ready",
        "checks": {
            "graph": {
                "available": graph_health.available,
                "lifecycle_state": reported_lifecycle_state,
                "asset_count": graph_health.asset_count,
                "relationship_count": graph_health.relationship_count,
            },
            "database": {
                "configured": db_health.configured,
                "type": db_health.type,
                "reachable": db_health.reachable,
            },
            "graph_database": {
                "configured": graph_db_configured,
                "reachable": graph_db_reachable,
            },
            "coordination_database": {
                "configured": coord_db_configured,
                "reachable": coord_db_reachable,
            },
            "shared_state": {
                "required": shared_state_required,
                "configured": shared_state_configured,
                "reachable": shared_state_reachable,
            },
        },
    }
    if reason is not None:
        payload["reason"] = reason
    return payload


def _evaluate_readiness_sync(
    *, timeout_seconds: float = _READINESS_PROBE_TIMEOUT_SECONDS
) -> tuple[bool, dict[str, Any]]:
    """Run bounded graph, DB, and required shared-state probes under one monotonic deadline."""
    deadline = time.monotonic() + timeout_seconds
    pre_state = graph_lifecycle.get_runtime_lifecycle_state().value
    if not _is_serving_lifecycle_state(pre_state):
        return False, _build_readiness_payload(
            is_ready=False,
            graph_health=GraphHealthResponse(
                available=False, lifecycle_state=pre_state, asset_count=0, relationship_count=0
            ),
            reported_lifecycle_state=pre_state,
            db_health=DatabaseHealthResponse(configured=False, type="unknown", reachable=False),
            graph_db_configured=False,
            graph_db_reachable=False,
            coord_db_configured=False,
            coord_db_reachable=False,
            reason="lifecycle_not_serving",
        )

    graph_health = _get_graph_health()
    if not _is_serving_lifecycle_state(graph_health.lifecycle_state) or not graph_health.available:
        return False, _build_readiness_payload(
            is_ready=False,
            graph_health=graph_health,
            reported_lifecycle_state=graph_health.lifecycle_state,
            db_health=DatabaseHealthResponse(configured=False, type="unknown", reachable=False),
            graph_db_configured=False,
            graph_db_reachable=False,
            coord_db_configured=False,
            coord_db_reachable=False,
        )

    if deadline - time.monotonic() <= 0.0:
        return False, {"status": "not_ready", "reason": "readiness_probe_timeout"}

    db_health = _get_database_health(deadline=deadline)
    if deadline - time.monotonic() <= 0.0:
        return False, _build_readiness_payload(
            is_ready=False,
            graph_health=graph_health,
            reported_lifecycle_state=graph_health.lifecycle_state,
            db_health=db_health,
            graph_db_configured=False,
            graph_db_reachable=False,
            coord_db_configured=False,
            coord_db_reachable=False,
            reason="readiness_probe_timeout",
        )

    graph_db_configured, graph_db_reachable = _check_graph_database_reachable(deadline=deadline)
    if deadline - time.monotonic() <= 0.0:
        return False, _build_readiness_payload(
            is_ready=False,
            graph_health=graph_health,
            reported_lifecycle_state=graph_health.lifecycle_state,
            db_health=db_health,
            graph_db_configured=graph_db_configured,
            graph_db_reachable=graph_db_reachable,
            coord_db_configured=False,
            coord_db_reachable=False,
            reason="readiness_probe_timeout",
        )

    coord_db_configured, coord_db_reachable = _check_coordination_database_reachable(deadline=deadline)
    if deadline - time.monotonic() <= 0.0:
        return False, _build_readiness_payload(
            is_ready=False,
            graph_health=graph_health,
            reported_lifecycle_state=graph_health.lifecycle_state,
            db_health=db_health,
            graph_db_configured=graph_db_configured,
            graph_db_reachable=graph_db_reachable,
            coord_db_configured=coord_db_configured,
            coord_db_reachable=coord_db_reachable,
            reason="readiness_probe_timeout",
        )

    shared_state_required, shared_state_configured, shared_state_reachable = _check_shared_state_reachable(
        deadline=deadline
    )
    if deadline - time.monotonic() <= 0.0:
        return False, _build_readiness_payload(
            is_ready=False,
            graph_health=graph_health,
            reported_lifecycle_state=graph_health.lifecycle_state,
            db_health=db_health,
            graph_db_configured=graph_db_configured,
            graph_db_reachable=graph_db_reachable,
            coord_db_configured=coord_db_configured,
            coord_db_reachable=coord_db_reachable,
            shared_state_required=shared_state_required,
            shared_state_configured=shared_state_configured,
            shared_state_reachable=shared_state_reachable,
            reason="readiness_probe_timeout",
        )

    post_state = graph_lifecycle.get_runtime_lifecycle_state().value
    post_serving = _is_serving_lifecycle_state(post_state)
    shared_state_ok = (not shared_state_required) or shared_state_reachable
    is_ready = bool(
        graph_health.available
        and post_serving
        and db_health.reachable
        and graph_db_reachable
        and coord_db_reachable
        and shared_state_ok
    )
    return is_ready, _build_readiness_payload(
        is_ready=is_ready,
        graph_health=graph_health,
        reported_lifecycle_state=post_state if not post_serving else graph_health.lifecycle_state,
        db_health=db_health,
        graph_db_configured=graph_db_configured,
        graph_db_reachable=graph_db_reachable,
        coord_db_configured=coord_db_configured,
        coord_db_reachable=coord_db_reachable,
        shared_state_required=shared_state_required,
        shared_state_configured=shared_state_configured,
        shared_state_reachable=shared_state_reachable,
    )


@router.get(
    "/api/ready",
    responses={
        200: {"description": "Service is ready to serve traffic"},
        503: {"description": "Service is not ready (draining, saturated, graph unavailable, or DB unreachable)"},
    },
)
async def readiness_check() -> JSONResponse:
    """Return strict non-cached readiness status with one monotonic deadline and bounded concurrency."""
    if not _READINESS_SLOT_SEMAPHORE.acquire(blocking=False):
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "not_ready", "reason": "readiness_probe_saturated"},
            headers=_NO_STORE_HEADERS,
        )

    probe_timeout = _READINESS_PROBE_TIMEOUT_SECONDS

    def _run_with_release() -> tuple[bool, dict[str, Any]]:
        try:
            return _evaluate_readiness_sync(timeout_seconds=probe_timeout)
        finally:
            # Slot remains owned by the worker until it truly exits (preserving concurrency bound).
            _READINESS_SLOT_SEMAPHORE.release()

    loop = asyncio.get_running_loop()
    try:
        future = loop.run_in_executor(_READINESS_EXECUTOR, _run_with_release)
    except Exception:
        _READINESS_SLOT_SEMAPHORE.release()
        raise

    def _consume_detached_probe_exception(done_fut: asyncio.Future[tuple[bool, dict[str, Any]]]) -> None:
        try:
            if not done_fut.cancelled():
                done_fut.exception()
        except Exception:
            pass

    future.add_done_callback(_consume_detached_probe_exception)

    try:
        is_ready, payload = await asyncio.wait_for(
            asyncio.shield(future),
            timeout=probe_timeout,
        )
    except asyncio.TimeoutError:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "not_ready", "reason": "readiness_probe_timeout"},
            headers=_NO_STORE_HEADERS,
        )
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event="readiness_probe_unexpected_error",
                message=f"Readiness probe failed unexpectedly: {type(exc).__name__}",
                metadata={"error": type(exc).__name__},
            ),
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "not_ready", "reason": "readiness_probe_error"},
            headers=_NO_STORE_HEADERS,
        )

    return JSONResponse(
        status_code=status.HTTP_200_OK if is_ready else status.HTTP_503_SERVICE_UNAVAILABLE,
        content=payload,
        headers=_NO_STORE_HEADERS,
    )


def _get_graph_health() -> GraphHealthResponse:
    """
    Report bounded graph readiness and inventory counts for health checks.

    Reads the application's graph (assets and relationships)

    and returns a GraphHealthResponse containing availability,

    the current runtime lifecycle state, the total number of assets, and the total number of relationships.

    If the graph containers are not dictionary-shaped or an error occurs while reading the graph,

    returns `available=False` with asset and relationship counts set to 0.

    Returns:
        GraphHealthResponse: `available` indicating graph readiness;
        `lifecycle_state` as the current runtime lifecycle state value;
        `asset_count` as the number of assets;
        `relationship_count` as the summed length of relationship collections.
    """
    try:
        graph, startup_metadata = graph_lifecycle.get_graph_with_startup_source()
        assets = getattr(graph, "assets", {})
        relationships = getattr(graph, "relationships", {})

        if assets is None:
            assets = {}
        if relationships is None:
            relationships = {}

        if not isinstance(assets, dict) or not isinstance(relationships, dict):
            log_event(
                logger,
                logging.WARNING,
                ObservabilityEvent(
                    event="health_check_graph_unsupported_shape",
                    message="Detailed health graph check found unsupported graph container shape",
                ),
            )
            return GraphHealthResponse(
                available=False,
                lifecycle_state=graph_lifecycle.get_runtime_lifecycle_state().value,
                asset_count=0,
                relationship_count=0,
            )

        return GraphHealthResponse(
            available=True,
            lifecycle_state=graph_lifecycle.get_runtime_lifecycle_state().value,
            asset_count=len(assets),
            relationship_count=sum(len(items) for items in relationships.values()),
            startup_source=startup_metadata.source if startup_metadata else graph_lifecycle.GraphStartupSource.UNKNOWN,
            persistence_enabled=startup_metadata.persistence_enabled if startup_metadata else False,
            persistence_loaded=startup_metadata.persistence_loaded if startup_metadata else False,
            persistence_saved=startup_metadata.persistence_saved if startup_metadata else False,
        )
    except Exception:
        log_event(
            logger,
            logging.WARNING,
            ObservabilityEvent(
                event="health_check_graph_failed",
                message="Detailed health graph check failed",
            ),
        )
        return GraphHealthResponse(
            available=False,
            lifecycle_state=graph_lifecycle.get_runtime_lifecycle_state().value,
            asset_count=0,
            relationship_count=0,
        )


def _get_database_health(*, deadline: float | None = None) -> DatabaseHealthResponse:
    """
    Report whether an auth/database layer is configured and reachable for health checks.

    Returns:
        DatabaseHealthResponse: `configured` is `True` if a supported database type is configured,
        `type` is the detected database type (`"sqlite"`, `"postgresql"`, or `"unknown"`),
        and `reachable` is `True` if a simple connectivity query succeeded,
        `False` otherwise.
    """
    try:
        from api import database
    except Exception:
        log_event(
            logger,
            logging.WARNING,
            ObservabilityEvent(
                event="health_check_database_config_failed",
                message="Detailed health database configuration check failed",
            ),
        )
        return DatabaseHealthResponse(
            configured=False,
            type="unknown",
            reachable=False,
        )

    database_type_raw = getattr(database, "DATABASE_TYPE", "unknown")
    if database_type_raw not in {"sqlite", "postgresql"}:
        log_event(
            logger,
            logging.WARNING,
            ObservabilityEvent(
                event="health_check_database_unsupported_type",
                message="Detailed health database check found unsupported database type",
                metadata={"database_type": str(database_type_raw)},
            ),
        )
        return DatabaseHealthResponse(
            configured=False,
            type="unknown",
            reachable=False,
        )

    database_type = cast(SUPPORTED_DATABASE_TYPE, database_type_raw)

    if deadline is not None:
        if deadline - time.monotonic() <= 0.0:
            return DatabaseHealthResponse(configured=True, type=database_type, reachable=False)
        auth_url = getattr(database, "DATABASE_URL", None) or os.getenv("DATABASE_URL", "")
        if database_type == "postgresql" and isinstance(auth_url, str) and auth_url.strip():
            reachable = _probe_sqlalchemy_url(auth_url.strip(), event_prefix="auth_db", deadline=deadline)
            return DatabaseHealthResponse(configured=True, type=database_type, reachable=reachable)

    try:
        database.fetch_value("SELECT 1")
    except Exception:
        log_event(
            logger,
            logging.WARNING,
            ObservabilityEvent(
                event="health_check_database_unreachable",
                message="Detailed health database reachability check failed",
            ),
        )
        return DatabaseHealthResponse(
            configured=True,
            type=database_type,
            reachable=False,
        )

    return DatabaseHealthResponse(
        configured=True,
        type=database_type,
        reachable=True,
    )


def _get_graph_persistence_configured() -> bool:
    """
    Determine whether durable graph persistence is explicitly configured.

    Returns:
        bool: `True` if durable graph persistence is configured, `False` otherwise.
    """
    try:
        settings = get_graph_lifecycle_settings()
        resolve_durable_graph_persistence_url(resolve_hosted_graph_database_url(settings))
        return True
    except (
        GraphPersistenceNotConfiguredError,
        GraphPersistenceNonDurableError,
    ):
        return False
    except Exception as exc:
        # Removed exc_info=True to prevent leaking connection secrets in tracebacks
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event="graph_persistence_config_check_failed",
                message=f"Unexpected error checking graph persistence configuration: {type(exc).__name__}",
                metadata={"error": type(exc).__name__},
            ),
        )
        return False


@router.get("/api/health/detailed")
def detailed_health_check() -> DetailedHealthResponse:
    """Return detailed health including graph persistence configuration."""
    graph_health = _get_graph_health()
    database_health = _get_database_health()

    status_value: Literal["healthy", "degraded"] = (
        "healthy" if graph_health.available and database_health.reachable else "degraded"
    )

    return DetailedHealthResponse(
        status=status_value,
        graph_persistence_configured=_get_graph_persistence_configured(),
        graph=graph_health,
        database=database_health,
    )


_OBSERVABILITY_NO_STORE_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache"}


async def _require_observability_access(request: Request) -> None:
    """Require operator/admin JWT or scrape bearer token on observability routes in staging/production (H-P3-01)."""
    env = os.getenv("ENV", "development").strip().lower()
    explicit_require = os.getenv("OBSERVABILITY_REQUIRE_AUTH", "false").strip().lower() in {"1", "true", "yes", "on"}
    if env not in {"production", "staging"} and not explicit_require:
        return
    auth_header = request.headers.get("authorization", "")
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required for observability endpoints",
            headers={"WWW-Authenticate": "Bearer", **_OBSERVABILITY_NO_STORE_HEADERS},
        )
    token = token.strip()
    configured_token = os.getenv("OBSERVABILITY_BEARER_TOKEN", "").strip()
    if configured_token and hmac.compare_digest(token.encode("utf-8"), configured_token.encode("utf-8")):
        return
    from src.config.settings import get_settings

    from ..auth import get_current_active_user, get_current_user, resolve_user_roles

    try:
        user = await get_current_user(token=token, request=request)
        active_user = await get_current_active_user(current_user=user, request=request)
    except HTTPException as exc:
        merged_headers = dict(exc.headers or {})
        merged_headers.update(_OBSERVABILITY_NO_STORE_HEADERS)
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=merged_headers) from exc

    roles = resolve_user_roles(active_user.username, get_settings())
    if not roles.intersection({"admin", "operator"}):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Operator or admin role required for observability endpoints",
            headers=_OBSERVABILITY_NO_STORE_HEADERS,
        )


@router.get(
    "/api/slo/status",
    dependencies=[Depends(_require_observability_access)],
    responses={
        401: {"description": "Authentication required in staging/production"},
        403: {"description": "Operator or admin role required"},
        500: {"description": "SLO evaluation failed"},
    },
)
def get_slo_status(response: Response) -> SLOSummary:
    """Return the current SLO compliance status with no-store cache headers."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return _get_slo_summary()


@router.get(
    "/api/metrics",
    dependencies=[Depends(_require_observability_access)],
    responses={
        401: {"description": "Authentication required in staging/production"},
        403: {"description": "Operator or admin role required"},
    },
)
async def metrics() -> Response:
    """
    Expose Prometheus metrics in OpenMetrics format.

    Returns:
        Response: HTTP response containing OpenMetrics-formatted metrics with no-store headers;
            on generation failure returns a 500 response with plain-text body "metrics generation error".
    """
    try:
        return Response(
            content=generate_latest(),
            media_type=CONTENT_TYPE_LATEST,
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            ObservabilityEvent(
                event="prometheus_metrics_generation_failed",
                message="Error generating Prometheus metrics; failing scrape request",
                metadata={"error": type(exc).__name__},
            ),
        )
        return Response(
            status_code=500,
            content="metrics generation error",
            media_type="text/plain",
            headers=_OBSERVABILITY_NO_STORE_HEADERS,
        )


def _raise_system_route_error(message: str, exc: Exception) -> NoReturn:
    """
    Emit a structured observability event for a system-route failure and raise a public HTTP 500 error.

    Parameters:
        message (str): Contextual message to include in the observability event.
        exc (Exception): The original exception that triggered the failure.

    Raises:
        HTTPException: Always raises an HTTP 500 error with a generic internal-error detail.
    """
    log_event(
        logger,
        logging.ERROR,
        ObservabilityEvent(
            event="system_route_failure",
            message=f"{message} {type(exc).__name__}",
            metadata={"error": type(exc).__name__},
        ),
    )
    raise HTTPException(
        status_code=500,
        detail="An internal error occurred. Please try again later.",
    ) from exc


@router.get("/api/asset-classes")
async def get_asset_classes() -> dict[str, list[str]]:
    """Return sorted asset class names."""
    try:
        return {"asset_classes": sorted(ac.value for ac in AssetClass)}
    except Exception as e:
        _raise_system_route_error("Error getting asset classes:", e)


@router.get("/api/sectors")
async def get_sectors() -> dict[str, list[str]]:
    """Return sorted distinct sector names from the graph."""
    try:
        g = get_graph()
        return {"sectors": sorted({a.sector for a in g.assets.values() if a.sector})}
    except Exception as e:
        _raise_system_route_error("Error getting sectors:", e)


def _audit_reviewer(request: Request) -> None:
    """Authenticate the dedicated FarDb audit reader."""
    expected = get_settings().gnc_audit_reviewer_token
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    if (
        not expected
        or scheme.lower() != "bearer"
        or not hmac.compare_digest(supplied.strip().encode(), expected.encode())
    ):
        raise HTTPException(
            status_code=401, detail="Audit reader authentication required", headers={"WWW-Authenticate": "Bearer"}
        )


def _audit_unavailable(exc: Exception) -> NoReturn:
    """Log only the error type and return a bounded response."""
    log_event(
        logger,
        logging.ERROR,
        ObservabilityEvent(
            event="gnc_audit_read_failed", message="Audit read failed", metadata={"error": type(exc).__name__}
        ),
    )
    raise HTTPException(status_code=503, detail="Audit storage unavailable") from exc


@router.get(
    "/api/gnc/audit",
    dependencies=[Depends(_audit_reviewer)],
    responses={
        401: {"description": "Reader authentication required"},
        422: {"description": "Invalid pagination"},
        503: {"description": "Audit storage unavailable"},
    },
)
def list_audit_receipts(
    response: Response,
    after_version: str | None = Query(None, min_length=1, max_length=1024),
    after: str = Query("", max_length=31, pattern=r"^([1-9][0-9]{0,19}-[1-9][0-9]{0,9})?$"),
):
    """List up to 100 event IDs and their exact immutable version references."""
    response.headers["Cache-Control"] = "no-store"
    if bool(after) != bool(after_version):
        raise HTTPException(status_code=422, detail="Supply both pagination markers")
    try:
        client, target = audit.storage()
        page = client.list_object_versions(
            **target,
            Prefix=audit.PREFIX,
            MaxKeys=100,
            **({"KeyMarker": audit.PREFIX + after, "VersionIdMarker": after_version} if after else {}),
        )
        if page.get("DeleteMarkers") or any(not item["IsLatest"] for item in page.get("Versions", [])):
            raise ValueError("Unexpected mutation in audit prefix")
        items = [
            {
                "event_id": audit.EVENT_ID.validate_python(item["Key"].removeprefix(audit.PREFIX)),
                "version": item["VersionId"],
            }
            for item in page.get("Versions", [])
        ]
        if page["IsTruncated"] and not items:
            raise ValueError("Missing audit continuation")
        return {
            "events": items,
            "next_after": (
                audit.EVENT_ID.validate_python(page["NextKeyMarker"].removeprefix(audit.PREFIX))
                if page["IsTruncated"]
                else None
            ),
            "next_after_version": page["NextVersionIdMarker"] if page["IsTruncated"] else None,
        }
    except (BotoCoreError, ClientError, KeyError, ValueError) as exc:
        _audit_unavailable(exc)


@router.get(
    "/api/gnc/audit/{event_id}",
    dependencies=[Depends(_audit_reviewer)],
    responses={
        401: {"description": "Reader authentication required"},
        404: {"description": "Receipt unavailable"},
        503: {"description": "Audit storage unavailable"},
    },
)
def get_audit_receipt(
    event_id: audit.EventId, response: Response, version: str = Query(min_length=1, max_length=1024)
) -> audit.Receipt:
    """Read a specific retained version."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return audit.read(event_id, version)
    except ClientError as exc:
        if exc.response["Error"]["Code"] in {"NoSuchKey", "NoSuchVersion", "404"}:
            raise HTTPException(status_code=404, detail="Receipt unavailable") from exc
        _audit_unavailable(exc)
    except (BotoCoreError, ValueError, KeyError) as exc:
        _audit_unavailable(exc)
