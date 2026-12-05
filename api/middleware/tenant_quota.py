"""Institutional admission before graph work, preserving public and explicit limits."""

import logging
import math
from functools import partial
from typing import Callable, Protocol

from anyio import CapacityLimiter, Semaphore, WouldBlock, to_thread
from fastapi import HTTPException, Request
from fastapi.routing import iter_route_contexts
from slowapi.middleware import SlowAPIMiddleware, _should_exempt, sync_check_limits
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import JSONResponse, Response
from starlette.routing import Match
from starlette.types import ASGIApp, Receive, Scope, Send

from src.config.settings import Settings
from src.observability.facade import ObservabilityEvent, log_event

from .. import auth
from ..tenant_quota_identity import resolve_institutional_identity
from ..tenant_quota_store import QuotaDecision, QuotaUnavailable, RedisTenantQuota

logger = logging.getLogger(__name__)
_ADMITTED = "fardb.institutional_admitted"
_CORE_MODULES = frozenset(
    f"api.routers.{name}" for name in ("assets", "relationships", "metrics", "visualization", "assertions")
)


class QuotaBackend(Protocol):
    """The worker-local client of a shared authoritative budget."""

    def check(self, tenant: str, limit: int) -> QuotaDecision:
        """Check current capacity without charging an unverified account."""
        ...

    def admit(self, tenant: str, limit: int) -> QuotaDecision:
        """Charge a request or raise QuotaUnavailable."""
        ...

    def close(self) -> None:
        """Release worker-local resources."""
        ...


def _route_handler(request: Request) -> Callable | None:
    """Resolve included FastAPI routers using their effective path prefixes."""
    for context in iter_route_contexts(request.app.routes):
        match, _ = context.matches(request.scope)
        if match == Match.FULL:
            return context.endpoint
    return None


def _is_core_operation(request: Request) -> bool:
    """Exclude auth, reporting, admin and unmatched paths from tenant admission."""
    return getattr(_route_handler(request), "__module__", "") in _CORE_MODULES


class InstitutionalIPLimitMiddleware(SlowAPIMiddleware):
    """Resolve lazy FastAPI routers and skip the default IP gate after admission."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        """Preserve SlowAPI exemptions, explicit decorators and response headers."""
        limiter = request.app.state.limiter
        if request.scope.get(_ADMITTED) is True or not limiter.enabled:
            return await call_next(request)
        handler = _route_handler(request)
        if _should_exempt(limiter, handler):
            return await call_next(request)
        error_response, inject_headers = sync_check_limits(limiter, request, handler, request.app)
        if error_response is not None:
            return error_response
        response = await call_next(request)
        if inject_headers:
            response = limiter._inject_headers(response, request.state.view_rate_limit)
        return response


class TenantQuotaMiddleware:
    """Verify entitlement and shared admission without reading the request body."""

    def __init__(self, app: ASGIApp, settings: Settings, store: QuotaBackend | None = None) -> None:
        """Snapshot configured policy; a disabled feature opens no Redis connections."""
        self.app = app
        self.settings = settings
        self.limits = dict(settings.tenant_quota_limits)
        self.store = store
        self.quota_slots = Semaphore(16)
        self.account_slots = Semaphore(16)
        self.quota_threads = CapacityLimiter(16)
        self.account_threads = CapacityLimiter(16)
        if settings.tenant_quota_enabled and store is None:
            self.store = RedisTenantQuota(settings.tenant_quota_redis_url, settings.tenant_quota_namespace)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Apply admission only to enrolled authenticated core requests."""
        if scope["type"] == "lifespan":
            try:
                await self.app(scope, receive, send)
            finally:
                if self.store is not None:
                    await run_in_threadpool(self.store.close)
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        scope.pop(_ADMITTED, None)
        request = Request(scope, receive=receive)
        if not self.settings.tenant_quota_enabled or not _is_core_operation(request):
            await self.app(scope, receive, send)
            return
        try:
            response = await self._admission_response(request)
        except HTTPException as exc:
            response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        if response is not None:
            response = self._limit_failure(request, response)
            response.headers["Cache-Control"] = "no-store"
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _limit_failure(request: Request, response: Response) -> Response:
        """Charge early failures to the IP budget while preserving tenant exhaustion."""
        if response.status_code == 429:
            return response
        handler = _route_handler(request)
        limiter = request.app.state.limiter
        if not limiter.enabled or _should_exempt(limiter, handler):
            return response
        limited, _ = sync_check_limits(limiter, request, handler, request.app)
        return limited if limited is not None else response

    async def _run_isolated(self, slots: Semaphore, threads: CapacityLimiter, function, *args):
        """Bound concurrent work and reject overload without queuing on other pools."""
        try:
            slots.acquire_nowait()
        except WouldBlock:
            raise HTTPException(503, "Institutional admission capacity unavailable") from None
        try:
            return await to_thread.run_sync(partial(function, *args), limiter=threads)
        finally:
            slots.release()

    async def _quota_decision(self, identity, *, charge: bool) -> QuotaDecision:
        """Keep Redis work independent of database and default worker capacity."""
        try:
            if self.store is None:
                raise QuotaUnavailable
            operation = self.store.admit if charge else self.store.check
            return await self._run_isolated(
                self.quota_slots, self.quota_threads, operation, identity.tenant, self.limits[identity.tenant]
            )
        except QuotaUnavailable:
            log_event(
                logger,
                logging.WARNING,
                ObservabilityEvent(
                    event="institutional_quota_unavailable", message="Institutional quota authority unavailable"
                ),
            )
            raise HTTPException(503, "Institutional quota verification unavailable") from None

    @staticmethod
    def _exhausted(decision: QuotaDecision) -> Response:
        """Return the authoritative retry interval without exposing tenant identifiers."""
        return JSONResponse(
            {"detail": "Institutional tenant quota exceeded"},
            status_code=429,
            headers={"Retry-After": str(max(1, math.ceil(decision.retry_after_ms / 1000)))},
        )

    async def _admission_response(self, request: Request) -> Response | None:
        """Reject exhausted capacity early and charge only an active verified account."""
        identity = resolve_institutional_identity(request, self.limits)
        if identity is None:
            return None
        decision = await self._quota_decision(identity, charge=False)
        if not decision.allowed:
            return self._exhausted(decision)
        user = await self._run_isolated(self.account_slots, self.account_threads, auth.get_user, identity.actor)
        if user is None or auth.is_token_revoked(identity.jti):
            raise HTTPException(
                401, "Institutional credential is no longer active", headers={"WWW-Authenticate": "Bearer"}
            )
        await auth.get_current_active_user(current_user=user, request=request)
        decision = await self._quota_decision(identity, charge=True)
        if not decision.allowed:
            return self._exhausted(decision)
        request.scope[_ADMITTED] = True
        request.state.institutional_tenant = identity.tenant
        return None
