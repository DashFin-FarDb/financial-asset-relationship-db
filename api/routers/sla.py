"""Tenant-bound SLA summaries and independently authenticated private metrics."""

import hmac
import logging
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST

from src.config.settings import Settings, get_settings
from src.data.resource_authority import (
    ResourceAccessDeniedError,
    TenantAuthorityUnavailableError,
    authorize_human_principal,
)

from ..rate_limit import limiter
from ..sla_metrics import render_sla_metrics
from ..sla_models import SLASummary, month_bounds, report_summary
from ..sla_store import read_inventory, read_report
from ..tenant_context import TenantContext, get_tenant_context

router = APIRouter()
logger = logging.getLogger(__name__)


def _inventory(settings: Settings):
    """Fail unavailable configuration without exposing paths or report content."""
    if not settings.sla_inventory_path or not settings.sla_reports_directory:
        raise HTTPException(status_code=503, detail="SLA reporting is not configured")
    try:
        return read_inventory(settings.sla_inventory_path)
    except (OSError, ValueError):
        logger.warning("SLA inventory evidence unavailable")
        raise HTTPException(status_code=503, detail="SLA enrollment evidence unavailable") from None


@router.get(
    "/api/sla/summary",
    response_model=SLASummary,
    responses={
        401: {"description": "Authentication required"},
        403: {"description": "Explicit current tenant binding required"},
        404: {"description": "No enrolled reporting window"},
        422: {"description": "Invalid reporting month"},
        429: {"description": "Request limit exceeded"},
        503: {"description": "Reporting evidence unavailable"},
    },
)
@limiter.limit("30/minute")
def sla_summary(
    request: Request,
    response: Response,
    tenant: Annotated[TenantContext, Depends(get_tenant_context)],
    settings: Annotated[Settings, Depends(get_settings)],
    month: Annotated[str | None, Query(max_length=7)] = None,
) -> dict:
    """Return only the authenticated tenant's approved reporting fields."""
    try:
        grant = authorize_human_principal(tenant.actor_id, expected_tenant_id=tenant.tenant_id)
    except TenantAuthorityUnavailableError as exc:
        raise HTTPException(status_code=503, detail="Tenant authority custody unavailable") from exc
    except ResourceAccessDeniedError as exc:
        raise HTTPException(status_code=403, detail="Explicit current tenant binding required for SLA reports") from exc
    verified_tenant = grant.tenant_id
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "Authorization"
    now = datetime.now(timezone.utc)
    selected = month or now.strftime("%Y-%m")
    try:
        month_bounds(selected)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid reporting month") from None
    inventory = _inventory(settings)
    windows = [window for window in inventory.windows if (window.tenant, window.month) == (verified_tenant, selected)]
    if not windows:
        raise HTTPException(status_code=404, detail="No enrolled SLA report for this window")
    try:
        report = read_report(settings.sla_reports_directory, inventory, windows[0])
        return report_summary(report, windows[0], now)
    except (OSError, ValueError, OverflowError):
        logger.warning("SLA report evidence unavailable")
        raise HTTPException(status_code=503, detail="SLA report evidence unavailable") from None


@router.get(
    "/api/sla/metrics",
    responses={
        401: {"description": "Dedicated monitoring credential required"},
        429: {"description": "Request limit exceeded"},
        503: {"description": "Monitoring configuration or inventory unavailable"},
    },
)
@limiter.limit("30/minute")
def sla_metrics(request: Request, settings: Annotated[Settings, Depends(get_settings)]) -> Response:
    """Require the dedicated monitoring credential for cross-tenant series."""
    expected = settings.sla_metrics_token
    if len(expected) < 32:
        raise HTTPException(status_code=503, detail="SLA monitoring is not configured")
    scheme, _, supplied = request.headers.get("authorization", "").strip().partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(supplied.strip().encode(), expected.encode()):
        raise HTTPException(
            status_code=401,
            detail="Monitoring credential required",
            headers={"WWW-Authenticate": 'Bearer realm="sla-monitoring"'},
        )
    inventory = _inventory(settings)
    content = render_sla_metrics(inventory, settings.sla_reports_directory, datetime.now(timezone.utc))
    return Response(
        content=content, media_type=CONTENT_TYPE_LATEST, headers={"Cache-Control": "no-store", "Vary": "Authorization"}
    )
