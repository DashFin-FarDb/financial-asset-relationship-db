"""System and metadata API routes."""

import asyncio
import concurrent.futures
import hmac
import logging
import os
import threading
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


def _probe_sqlalchemy_url(url: str, *, event_prefix: str, timeout_seconds: float) -> bool:
    """Execute a bounded ``SELECT 1`` reachability probe with driver-level connect/statement deadlines."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    connect_timeout = max(1, int(timeout_seconds))
    statement_timeout_ms = max(250, int(timeout_seconds * 1000))
    connect_args: dict[str, Any] = {}
    try:
        backend = make_url(url).get_backend_name()
    except Exception:
        backend = ""
    if backend == "postgresql":
        connect_args = {
            "connect_timeout": connect_timeout,
            "options": f"-c statement_timeout={statement_timeout_ms}",
        }
    elif backend == "sqlite":
        connect_args = {"timeout": float(timeout_seconds)}

    engine = None
    try:
        engine = create_engine(url, connect_args=connect_args, pool_pre_ping=False)
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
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
    finally:
        if engine is not None:
            engine.dispose()


def _check_graph_database_reachable(*, timeout_seconds: float = _READINESS_PROBE_TIMEOUT_SECONDS) -> tuple[bool, bool]:
    """Check whether durable graph persistence is configured and reachable within bounded deadline."""
    try:
        settings = get_graph_lifecycle_settings()
        graph_url = resolve_durable_graph_persistence_url(resolve_hosted_graph_database_url(settings))
    except (GraphPersistenceNotConfiguredError, GraphPersistenceNonDurableError):
        return False, True
    except Exception as exc:
        log_event(
            logger,
            logging.WARNING,
            ObservabilityEvent(
                event="readiness_graph_db_config_failed",
                message=f"Readiness graph DB config check failed: {type(exc).__name__}",
                metadata={"error": type(exc).__name__},
            ),
        )
        return True, False
    return True, _probe_sqlalchemy_url(graph_url, event_prefix="graph_db", timeout_seconds=timeout_seconds)


def _check_coordination_database_reachable(
    *, timeout_seconds: float = _READINESS_PROBE_TIMEOUT_SECONDS
) -> tuple[bool, bool]:
    """Check whether a separate COORDINATION_DATABASE_URL boundary is configured and reachable."""
    raw_coord = os.getenv("COORDINATION_DATABASE_URL", "").strip()
    if not raw_coord:
        return False, True
    try:
        coord_url = resolve_durable_graph_persistence_url(raw_coord)
    except Exception as exc:
        log_event(
            logger,
            logging.WARNING,
            ObservabilityEvent(
                event="readiness_coordination_db_config_failed",
                message=f"Readiness coordination DB config check failed: {type(exc).__name__}",
                metadata={"error": type(exc).__name__},
            ),
        )
        return True, False
    return True, _probe_sqlalchemy_url(coord_url, event_prefix="coordination_db", timeout_seconds=timeout_seconds)


_DRAINING_LIFECYCLE_STATES = frozenset({"shutting_down", "stopped", "failed"})


def _is_serving_lifecycle_state(state_value: str | None) -> bool:
    """Return True only when lifecycle state is an active serving state (not draining/failed)."""
    return (state_value or "").strip().lower() in _READY_LIFECYCLE_STATES


def _is_draining_lifecycle_state(state_value: str | None) -> bool:
    """Return True when runtime has entered a draining or terminal failure state."""
    return (state_value or "").strip().lower() in _DRAINING_LIFECYCLE_STATES


def _evaluate_readiness_sync(
    *, timeout_seconds: float = _READINESS_PROBE_TIMEOUT_SECONDS
) -> tuple[bool, dict[str, Any]]:
    """Run bounded graph, auth-DB, durable graph-DB, and coordination-DB probes off the event loop."""
    pre_state = graph_lifecycle.get_runtime_lifecycle_state().value
    if _is_draining_lifecycle_state(pre_state):
        return False, {
            "status": "not_ready",
            "checks": {
                "graph": {"available": False, "lifecycle_state": pre_state},
            },
        }

    graph_health = _get_graph_health()
    db_health = _get_database_health()
    graph_db_configured, graph_db_reachable = _check_graph_database_reachable(timeout_seconds=timeout_seconds)
    coord_db_configured, coord_db_reachable = _check_coordination_database_reachable(timeout_seconds=timeout_seconds)
    # Re-check lifecycle state AFTER probes finish so shutdown/failure during a probe deterministically drains.
    post_state = graph_lifecycle.get_runtime_lifecycle_state().value
    draining_mid_probe = _is_draining_lifecycle_state(post_state)
    lifecycle_ok = _is_serving_lifecycle_state(graph_health.lifecycle_state) and not draining_mid_probe
    is_ready = bool(
        graph_health.available and lifecycle_ok and db_health.reachable and graph_db_reachable and coord_db_reachable
    )
    payload: dict[str, Any] = {
        "status": "ready" if is_ready else "not_ready",
        "checks": {
            "graph": {
                "available": graph_health.available,
                "lifecycle_state": post_state if draining_mid_probe else graph_health.lifecycle_state,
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
        },
    }
    return is_ready, payload


@router.get(
    "/api/ready",
    responses={
        200: {"description": "Service is ready to serve traffic"},
        503: {"description": "Service is not ready (draining, saturated, graph unavailable, or DB unreachable)"},
    },
)
async def readiness_check() -> JSONResponse:
    """Return strict non-cached readiness status with bounded concurrency and deadlines."""
    if not _READINESS_SLOT_SEMAPHORE.acquire(blocking=False):
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "not_ready", "reason": "readiness_probe_saturated"},
            headers=_NO_STORE_HEADERS,
        )

    def _run_with_release() -> tuple[bool, dict[str, Any]]:
        try:
            return _evaluate_readiness_sync(timeout_seconds=_READINESS_PROBE_TIMEOUT_SECONDS)
        finally:
            _READINESS_SLOT_SEMAPHORE.release()

    loop = asyncio.get_running_loop()
    try:
        future = loop.run_in_executor(_READINESS_EXECUTOR, _run_with_release)
    except Exception:
        _READINESS_SLOT_SEMAPHORE.release()
        raise

    def _consume_detached_probe_exception(done_fut: asyncio.Future[tuple[bool, dict[str, Any]]]) -> None:
        if not done_fut.cancelled():
            done_fut.exception()

    future.add_done_callback(_consume_detached_probe_exception)

    try:
        is_ready, payload = await asyncio.wait_for(
            asyncio.shield(future),
            timeout=_READINESS_PROBE_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "not_ready", "reason": "readiness_probe_timeout"},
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


def _get_database_health() -> DatabaseHealthResponse:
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


async def _require_observability_access(request: Request) -> None:
    """Require authentication for observability endpoints when running in production (H-P3-01)."""
    if os.getenv("ENV", "development").strip().lower() != "production":
        return
    auth_header = request.headers.get("authorization", "")
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required for observability endpoints in production",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = token.strip()
    configured_token = os.getenv("OBSERVABILITY_BEARER_TOKEN", "").strip()
    if configured_token and hmac.compare_digest(token, configured_token):
        return
    from ..auth import get_current_active_user, get_current_user

    user = await get_current_user(token=token, request=request)
    await get_current_active_user(current_user=user, request=request)


@router.get(
    "/api/slo/status",
    dependencies=[Depends(_require_observability_access)],
    responses={
        401: {"description": "Authentication required in production"},
        500: {"description": "SLO evaluation failed"},
    },
)
def get_slo_status() -> SLOSummary:
    """Return the current SLO compliance status."""
    return _get_slo_summary()


@router.get(
    "/api/metrics",
    dependencies=[Depends(_require_observability_access)],
    responses={401: {"description": "Authentication required in production"}},
)
async def metrics() -> Response:
    """
    Expose Prometheus metrics in OpenMetrics format.

    Returns:
        Response: HTTP response containing OpenMetrics-formatted metrics with the OpenMetrics media type;
            on generation failure returns a 500 response with plain-text body "metrics generation error".
    """
    try:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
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
        return Response(status_code=500, content="metrics generation error", media_type="text/plain")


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
