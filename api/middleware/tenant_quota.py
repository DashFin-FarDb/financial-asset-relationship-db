"""Institutional admission before graph work, preserving public and explicit limits."""

import asyncio
import logging
import math
import sqlite3
import threading
from functools import partial
from typing import Callable, Protocol

from anyio import CapacityLimiter, Semaphore, WouldBlock, to_thread
from fastapi import HTTPException, Request
from fastapi.routing import iter_route_contexts
from limits.errors import StorageError  # type: ignore[import-not-found]
from slowapi.middleware import SlowAPIMiddleware, _should_exempt, sync_check_limits
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import JSONResponse, Response
from starlette.routing import Match
from starlette.types import ASGIApp, Receive, Scope, Send

from src.config.settings import Settings
from src.observability.facade import ObservabilityEvent, log_event

from .. import auth
from ..database import DatabasePoolExhaustedError, get_auth_db_concurrency_limit
from ..shared_state import SharedStateUnavailableError
from ..tenant_quota_identity import resolve_institutional_identity
from ..tenant_quota_store import QuotaDecision, QuotaUnavailable, RedisTenantQuota

try:
    import psycopg2
except ImportError:
    _ACCOUNT_DB_ERRORS: tuple[type[Exception], ...] = (DatabasePoolExhaustedError, sqlite3.Error, SQLAlchemyError)
else:
    _ACCOUNT_DB_ERRORS = (DatabasePoolExhaustedError, sqlite3.Error, psycopg2.Error, SQLAlchemyError)

_IP_LIMIT_UNAVAILABLE_DETAIL = "Shared coordination state unavailable."
_IP_LIMIT_CAPACITY_DETAIL = "Rate limit admission capacity unavailable"
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


def _is_rate_limit_storage_error(exc: Exception) -> bool:
    """Return True when ``exc`` indicates a rate-limit storage/Redis availability failure."""
    return isinstance(exc, (SharedStateUnavailableError, StorageError, ConnectionError, TimeoutError, OSError)) or type(
        exc
    ).__module__.startswith("redis")


def _sanitized_rate_limit_503(detail: str) -> JSONResponse:
    """Return a sanitized 503 response for rate-limit storage or admission capacity failures."""
    return JSONResponse({"detail": detail}, status_code=503, headers=_NO_STORE_HEADERS)


_DEFAULT_SYNC_CHECK_LIMITS = sync_check_limits


def _check_limits_fail_closed(limiter, request: Request, handler: Callable | None, app) -> tuple[Response | None, bool]:
    """Use NonBlockingLimiter's fail-closed check unless sync_check_limits was explicitly patched."""
    if sync_check_limits is not _DEFAULT_SYNC_CHECK_LIMITS:
        return sync_check_limits(limiter, request, handler, app)
    check_fn = getattr(limiter, "check_middleware_limit", None)
    if callable(check_fn):
        return check_fn(request, handler, app)
    return sync_check_limits(limiter, request, handler, app)


def _inject_headers_fail_closed(limiter, response: Response, view_rate_limit) -> Response:
    """Use NonBlockingLimiter's fail-closed header injection when available."""
    inject_fn = getattr(limiter, "inject_headers_fail_closed", None)
    if callable(inject_fn):
        return inject_fn(response, view_rate_limit)
    return limiter._inject_headers(response, view_rate_limit)


async def _run_with_worker_owned_slot(
    slots: Semaphore,
    threads: CapacityLimiter,
    function: Callable,
    *args,
):
    """Run ``function`` off the event loop, retaining ``slots`` until the worker truly exits."""
    loop = asyncio.get_running_loop()
    state_lock = threading.Lock()
    worker_started = False
    cancelled_before_start = False

    def _execute_and_release():
        nonlocal worker_started
        with state_lock:
            if cancelled_before_start:
                return None
            worker_started = True
        try:
            return function(*args)
        finally:
            try:
                loop.call_soon_threadsafe(slots.release)
            except RuntimeError:
                pass

    try:
        return await to_thread.run_sync(
            partial(_execute_and_release),
            limiter=threads,
            abandon_on_cancel=False,
        )
    except BaseException:
        with state_lock:
            if not worker_started:
                cancelled_before_start = True
                slots.release()
        raise


async def _run_ip_limit_check_bounded(
    limiter,
    request: Request,
    handler: Callable | None,
    app,
    *,
    slots: Semaphore,
    threads: CapacityLimiter,
) -> tuple[Response | None, bool]:
    """Bound concurrent IP-limit Redis checks and map outages/exhaustion to sanitized 503."""
    try:
        slots.acquire_nowait()
    except WouldBlock:
        return _sanitized_rate_limit_503(_IP_LIMIT_CAPACITY_DETAIL), False
    try:
        return await _run_with_worker_owned_slot(
            slots,
            threads,
            _check_limits_fail_closed,
            limiter,
            request,
            handler,
            app,
        )
    except Exception as exc:
        if _is_rate_limit_storage_error(exc):
            log_event(
                logger,
                logging.WARNING,
                ObservabilityEvent(
                    event="rate_limit_storage_unavailable",
                    message=f"Rate limit storage unavailable in middleware: {type(exc).__name__}",
                    metadata={"error": type(exc).__name__},
                ),
            )
            return _sanitized_rate_limit_503(_IP_LIMIT_UNAVAILABLE_DETAIL), False
        raise


async def _run_ip_limit_inject_headers_bounded(
    limiter,
    response: Response,
    view_rate_limit,
    *,
    slots: Semaphore,
    threads: CapacityLimiter,
) -> Response:
    """Bound concurrent IP-limit header injection and fail closed with sanitized 503 on outage."""
    try:
        slots.acquire_nowait()
    except WouldBlock:
        return _sanitized_rate_limit_503(_IP_LIMIT_CAPACITY_DETAIL)
    try:
        return await _run_with_worker_owned_slot(
            slots,
            threads,
            _inject_headers_fail_closed,
            limiter,
            response,
            view_rate_limit,
        )
    except Exception as exc:
        if _is_rate_limit_storage_error(exc):
            log_event(
                logger,
                logging.WARNING,
                ObservabilityEvent(
                    event="rate_limit_storage_unavailable",
                    message=f"Rate limit header injection failed: {type(exc).__name__}",
                    metadata={"error": type(exc).__name__},
                ),
            )
            return _sanitized_rate_limit_503(_IP_LIMIT_UNAVAILABLE_DETAIL)
        raise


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

    def rejected_account(self, tenant: str, actor: str) -> int | None:
        """Read a short-lived shared negative account result."""
        ...

    def reject_account(self, tenant: str, actor: str, status: int) -> None:
        """Cache a disabled/deleted account result for one second."""
        ...

    def close(self) -> None:
        """Release worker-local resources."""
        ...


def _route_handler(request: Request) -> Callable | None:
    """Resolve included FastAPI routers using their effective path prefixes."""
    if "tenant_quota_route_handler" in request.scope:
        return request.scope["tenant_quota_route_handler"]
    for context in iter_route_contexts(request.app.routes):
        match, _ = context.matches(request.scope)
        if match == Match.FULL:
            request.scope["tenant_quota_route_handler"] = context.endpoint
            return context.endpoint
    request.scope["tenant_quota_route_handler"] = None
    return None


def _is_core_operation(request: Request) -> bool:
    """Exclude auth, reporting, admin and unmatched paths from tenant admission."""
    return getattr(_route_handler(request), "__module__", "") in _CORE_MODULES


class InstitutionalIPLimitMiddleware(SlowAPIMiddleware):
    """Resolve lazy FastAPI routers and skip the default IP gate after admission."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        ip_limit_threads: CapacityLimiter | None = None,
        ip_limit_slots: Semaphore | None = None,
    ) -> None:
        """Bind a dedicated worker pool so slow IP-limit Redis I/O cannot starve auth DB lookups."""
        super().__init__(app)
        self.ip_limit_threads = ip_limit_threads or CapacityLimiter(16)
        self.ip_limit_slots = ip_limit_slots or Semaphore(max(1, int(self.ip_limit_threads.total_tokens)))

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        """Preserve SlowAPI exemptions, explicit decorators and response headers."""
        limiter = request.app.state.limiter
        if request.scope.get(_ADMITTED) is True or not limiter.enabled:
            return await call_next(request)
        handler = _route_handler(request)
        if _should_exempt(limiter, handler):
            return await call_next(request)
        error_response, inject_headers = await _run_ip_limit_check_bounded(
            limiter,
            request,
            handler,
            request.app,
            slots=self.ip_limit_slots,
            threads=self.ip_limit_threads,
        )
        if error_response is not None:
            return error_response
        response = await call_next(request)
        if inject_headers:
            response = await _run_ip_limit_inject_headers_bounded(
                limiter,
                response,
                request.state.view_rate_limit,
                slots=self.ip_limit_slots,
                threads=self.ip_limit_threads,
            )
        return response


class TenantQuotaMiddleware:
    """Verify entitlement and shared admission without reading the request body."""

    def __init__(self, app: ASGIApp, settings: Settings, store: QuotaBackend | None = None) -> None:
        """Snapshot configured policy; a disabled feature opens no Redis connections."""
        self.app = app
        self.settings = settings
        self.limits = dict(settings.tenant_quota_limits)
        self.store = store
        account_capacity = max(1, min(16, get_auth_db_concurrency_limit()))
        self.quota_slots = Semaphore(16)
        self.account_slots = Semaphore(account_capacity)
        self.quota_threads = CapacityLimiter(16)
        self.account_threads = CapacityLimiter(account_capacity)
        self.ip_limit_slots = Semaphore(16)
        self.ip_limit_threads = CapacityLimiter(16)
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
        except SharedStateUnavailableError:
            response = JSONResponse(
                {"detail": "Shared coordination state unavailable."},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
            await response(scope, receive, send)
            return
        except HTTPException as exc:
            response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        if response is not None:
            response = await self._limit_failure(request, response)
            response.headers["Cache-Control"] = "no-store"
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

    async def _limit_failure(self, request: Request, response: Response) -> Response:
        """Charge early failures to the IP budget while preserving tenant exhaustion."""
        if response.status_code == 429:
            return response
        handler = _route_handler(request)
        limiter = request.app.state.limiter
        if not limiter.enabled or _should_exempt(limiter, handler):
            return response
        limited, inject_headers = await _run_ip_limit_check_bounded(
            limiter,
            request,
            handler,
            request.app,
            slots=self.ip_limit_slots,
            threads=self.ip_limit_threads,
        )
        if limited is not None:
            return limited
        if inject_headers:
            response = await _run_ip_limit_inject_headers_bounded(
                limiter,
                response,
                request.state.view_rate_limit,
                slots=self.ip_limit_slots,
                threads=self.ip_limit_threads,
            )
        return response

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

    async def _store_operation(self, operation: str, *args):
        """Keep Redis work independent of database and default worker capacity."""
        try:
            if self.store is None:
                raise QuotaUnavailable
            return await self._run_isolated(self.quota_slots, self.quota_threads, getattr(self.store, operation), *args)
        except QuotaUnavailable:
            log_event(
                logger,
                logging.WARNING,
                ObservabilityEvent(
                    event="institutional_quota_unavailable", message="Institutional quota authority unavailable"
                ),
            )
            raise HTTPException(503, "Institutional quota verification unavailable") from None

    async def _quota_decision(self, identity, *, charge: bool) -> QuotaDecision:
        """Check or atomically charge the enrolled tenant's shared capacity."""
        return await self._store_operation(
            "admit" if charge else "check", identity.tenant, self.limits[identity.tenant]
        )

    async def _active_account(self, request: Request, identity) -> None:
        """Cache only disabled/deleted accounts; token revocation stays session-specific."""
        try:
            user = await self._run_isolated(self.account_slots, self.account_threads, auth.get_user, identity.actor)
        except _ACCOUNT_DB_ERRORS:
            raise HTTPException(503, "Institutional account verification unavailable") from None
        if user is None:
            await self._store_operation("reject_account", identity.tenant, identity.actor, 401)
            raise HTTPException(401, "Institutional account is not active", headers={"WWW-Authenticate": "Bearer"})
        revoked = await self._run_isolated(self.quota_slots, self.quota_threads, auth.is_token_revoked, identity.jti)
        if revoked:
            raise HTTPException(
                401, "Institutional credential is no longer active", headers={"WWW-Authenticate": "Bearer"}
            )
        try:
            await auth.get_current_active_user(current_user=user, request=request)
        except HTTPException as exc:
            if exc.status_code == 400:
                await self._store_operation("reject_account", identity.tenant, identity.actor, 400)
            raise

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
        if not request.headers.getlist("authorization"):
            return None
        identity = await self._run_isolated(
            self.account_slots, self.account_threads, resolve_institutional_identity, request, self.limits
        )
        if identity is None:
            return None
        rejected = await self._store_operation("rejected_account", identity.tenant, identity.actor)
        if rejected is not None:
            headers = {"WWW-Authenticate": "Bearer"} if rejected == 401 else None
            raise HTTPException(rejected, "Institutional account is not active", headers=headers)
        decision = await self._quota_decision(identity, charge=False)
        if not decision.allowed:
            return self._exhausted(decision)
        await self._active_account(request, identity)
        decision = await self._quota_decision(identity, charge=True)
        if not decision.allowed:
            return self._exhausted(decision)
        request.scope[_ADMITTED] = True
        request.state.institutional_tenant = identity.tenant
        return None
