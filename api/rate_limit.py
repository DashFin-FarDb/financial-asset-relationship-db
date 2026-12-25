"""Rate limiting configuration for the Financial Asset Relationship Database API (H-P3-02).

Provides:
- Proxy-aware client IP extraction with strict IP validation (resistant to header spoofing).
- Configurable global default rate limits (``RATE_LIMIT_DEFAULT``, default ``120/minute``).
- Optional shared storage backend (``RATE_LIMIT_STORAGE_URI``, e.g. ``redis://...``,
  defaulting to ``memory://`` for local/single-instance development).
"""

from __future__ import annotations

import functools
import inspect
import ipaddress
import logging
import os
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from anyio import to_thread
from fastapi import Request, Response, WebSocket

# pylint: disable=import-error
from limits.errors import StorageError  # type: ignore[import-not-found]
from limits.storage import storage_from_string  # type: ignore[import-not-found]
from limits.strategies import STRATEGIES  # type: ignore[import-not-found]
from slowapi import Limiter, _rate_limit_exceeded_handler  # type: ignore[import-not-found]
from slowapi.errors import RateLimitExceeded  # type: ignore[import-not-found]
from slowapi.util import get_remote_address  # type: ignore[import-not-found]
from starlette.requests import HTTPConnection

from .shared_state import SharedStateUnavailableError

# pylint: enable=import-error

logger = logging.getLogger(__name__)

DEFAULT_RATE_LIMIT = "120/minute"
DEFAULT_STORAGE_URI = "memory://"
_ALLOWED_STORAGE_SCHEMES = frozenset(
    {
        "memory",
        "redis",
        "rediss",
        "redis+unix",
        "memcached",
        "mongodb",
        "mongodb+srv",
    }
)


def _is_vercel_runtime() -> bool:
    """Return True only when running inside a Vercel deployment runtime."""
    return bool(os.getenv("VERCEL") or os.getenv("VERCEL_ENV"))


def _trust_proxy_headers() -> bool:
    """Return True only when reverse-proxy IP header trust is explicitly enabled.

    A hosting environment flag (such as ``VERCEL``/``VERCEL_ENV``) alone must not
    establish that client-supplied forwarding headers are trustworthy.
    """
    raw = os.getenv("TRUST_PROXY_HEADERS")
    if raw is not None and raw.strip():
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _trusted_proxy_networks() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] | None:
    """Parse mandatory TRUSTED_PROXY_CIDRS allowlist; return None (fail-closed) when absent or invalid."""
    raw = os.getenv("TRUSTED_PROXY_CIDRS", "").strip()
    if not raw:
        return None
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for entry in raw.split(","):
        cleaned = entry.strip()
        if not cleaned:
            return None
        try:
            networks.append(ipaddress.ip_network(cleaned, strict=False))
        except ValueError:
            return None
    return tuple(networks) if networks else None


def _ip_in_trusted_networks(
    raw_ip: str,
    networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
) -> bool:
    """Return True when ``raw_ip`` is a valid IP literal contained in ``networks``."""
    try:
        peer_ip = ipaddress.ip_address(raw_ip.strip())
    except ValueError:
        return False
    if isinstance(peer_ip, ipaddress.IPv6Address) and peer_ip.ipv4_mapped is not None:
        peer_ip = peer_ip.ipv4_mapped
    return any(peer_ip in net for net in networks)


def _trusted_proxy_hops() -> int:
    """Return the number of trusted reverse-proxy hops (minimum 1)."""
    raw = os.getenv("TRUSTED_PROXY_COUNT", "1").strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return 1


def _parse_valid_ip(candidate: str | None) -> str | None:
    """Validate and normalize a candidate IP literal, returning None if invalid."""
    if not candidate:
        return None
    cleaned = candidate.strip()
    if not cleaned:
        return None
    try:
        return str(ipaddress.ip_address(cleaned))
    except ValueError:
        return None


def _get_raw_header_values(headers: Any, name: str) -> list[str]:
    """Return all raw values (including empty strings) for ``name`` across Headers or plain dicts."""
    if hasattr(headers, "getlist"):
        return [str(v) for v in headers.getlist(name)]
    if name in headers:
        return [str(headers[name])]
    return []


def _extract_xff_client_ip(
    xff_values: list[str],
    *,
    trusted_networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
    hops: int,
) -> str | None:
    """Extract client IP from RFC 7230 concatenated X-Forwarded-For chain, verifying intermediate hops."""
    parts = [part.strip() for header in xff_values for part in header.split(",")]
    if not parts or any(not part for part in parts) or len(parts) < hops:
        return None
    client_index = len(parts) - hops
    # Every intermediate proxy hop to the right of the client IP must be a valid trusted proxy IP.
    for intermediate in parts[client_index + 1 :]:
        if not _ip_in_trusted_networks(intermediate, trusted_networks):
            return None
    return _parse_valid_ip(parts[client_index])


def get_client_ip(request: Request) -> str:
    """Extract the client IP address with fail-closed proxy-header trust (H-P3-02 / Objective 8).

    Forwarded headers are honored only when ``TRUST_PROXY_HEADERS=true`` AND a non-empty,
    valid ``TRUSTED_PROXY_CIDRS`` allowlist matches the direct socket peer (and every
    intermediate proxy hop when ``TRUSTED_PROXY_COUNT > 1``). Malformed, empty, undersized,
    or duplicate forwarding headers fail closed to the direct peer without falling through
    to another client-controlled header.
    """
    direct_peer = str(get_remote_address(request) or "127.0.0.1")
    if not _trust_proxy_headers():
        return direct_peer
    trusted_networks = _trusted_proxy_networks()
    if trusted_networks is None or not _ip_in_trusted_networks(direct_peer, trusted_networks):
        return direct_peer

    if _is_vercel_runtime():
        vercel_values = _get_raw_header_values(request.headers, "x-vercel-forwarded-for")
        if vercel_values:
            if len(vercel_values) == 1:
                vercel_ip = _parse_valid_ip(vercel_values[0])
                if vercel_ip is not None:
                    return vercel_ip
            return direct_peer

    xff_values = _get_raw_header_values(request.headers, "x-forwarded-for")
    if xff_values:
        candidate = _extract_xff_client_ip(
            xff_values,
            trusted_networks=trusted_networks,
            hops=_trusted_proxy_hops(),
        )
        return candidate if candidate is not None else direct_peer

    real_ip_values = _get_raw_header_values(request.headers, "x-real-ip")
    if real_ip_values:
        if len(real_ip_values) == 1:
            real_ip = _parse_valid_ip(real_ip_values[0])
            if real_ip is not None:
                return real_ip
        return direct_peer

    return direct_peer


def _require_shared_rate_limit_store() -> bool:
    """Return True when in-memory rate-limit storage must fail closed."""
    for env_var in ("REQUIRE_SHARED_RATE_LIMIT_STORE", "REQUIRE_SHARED_STATE"):
        raw = os.getenv(env_var, "false").strip().lower()
        if raw in {"1", "true", "yes", "on"}:
            return True
    return False


def validate_rate_limit_storage_uri(uri: str) -> str:
    """Validate the scheme of a rate-limit storage URI without echoing credentials."""
    cleaned = uri.strip()
    if not cleaned:
        return DEFAULT_STORAGE_URI
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_STORAGE_SCHEMES:
        raise ValueError(
            f"Unsupported rate-limit storage scheme '{scheme or 'empty'}'. "
            f"Allowed schemes: {', '.join(sorted(_ALLOWED_STORAGE_SCHEMES))}."
        )
    if scheme != "memory" and not parsed.netloc and not parsed.path:
        raise ValueError(f"Rate-limit storage URI for scheme '{scheme}' must include a host or socket path.")
    return cleaned


def classify_rate_limit_backend(uri: str | None = None) -> str:
    """Return a bounded, non-secret backend label for diagnostics and metrics."""
    resolved = resolve_rate_limit_storage_uri() if uri is None else uri.strip()
    scheme = (urlparse(resolved).scheme or "").lower()
    if scheme == "memory" or not scheme:
        return "memory"
    if scheme in {"redis", "rediss", "redis+unix"}:
        return "redis"
    if scheme == "memcached":
        return "memcached"
    if scheme in {"mongodb", "mongodb+srv"}:
        return "mongodb"
    return "custom"


def resolve_rate_limit_storage_uri() -> str:
    """Return the configured rate-limit storage URI (shared store or in-memory fallback).

    Precedence:
    1. ``RATE_LIMIT_STORAGE_URI``
    2. ``UPSTASH_REDIS_URL`` (Vercel/Upstash integration)
    3. ``REDIS_URL``
    4. ``memory://`` fallback
    """
    for env_name in ("RATE_LIMIT_STORAGE_URI", "SHARED_STATE_REDIS_URL", "UPSTASH_REDIS_URL", "REDIS_URL"):
        candidate = (os.getenv(env_name) or "").strip()
        if candidate:
            return validate_rate_limit_storage_uri(candidate)
    return DEFAULT_STORAGE_URI


def resolve_default_rate_limits() -> list[str]:
    """Return the global default rate limits for all API endpoints."""
    raw = (os.getenv("RATE_LIMIT_DEFAULT") or DEFAULT_RATE_LIMIT).strip()
    if not raw or raw.lower() in {"off", "none", "disabled"}:
        return []
    return [limit.strip() for limit in raw.split(";") if limit.strip()]


class NonBlockingLimiter(Limiter):
    """SlowAPI Limiter that offloads storage I/O on async routes and fails closed on storage outages."""

    def reconfigure_storage(self, storage_uri: str, *, key_prefix: str | None = None) -> None:
        """Reconfigure storage backend IN PLACE so all already-decorated routes use the new store."""
        validated = validate_rate_limit_storage_uri(storage_uri)
        opts: dict[str, Any] = dict(getattr(self, "_storage_options", {}) or {})
        if classify_rate_limit_backend(validated) == "redis":
            opts.setdefault("socket_connect_timeout", 2)
            opts.setdefault("socket_timeout", 2)
        else:
            opts.pop("socket_connect_timeout", None)
            opts.pop("socket_timeout", None)
        self._storage_uri = validated
        self._storage_options = opts
        self._storage = storage_from_string(validated, **opts)
        strategy = self._strategy or self.get_app_config("RATELIMIT_STRATEGY", "fixed-window")
        self._limiter = STRATEGIES[strategy](self._storage)
        self._storage_dead = False
        self._swallow_errors = False
        if key_prefix is not None:
            self._key_prefix = key_prefix

    def _checked_request_limit_fail_closed(self, request: Any, func: Any, in_middleware: bool) -> None:
        try:
            self._check_request_limit(request, func, in_middleware)
        except RateLimitExceeded:
            raise
        except (StorageError, ConnectionError, TimeoutError, OSError) as exc:
            raise SharedStateUnavailableError(f"Rate limit storage unavailable: {type(exc).__name__}") from exc
        except Exception as exc:
            if type(exc).__module__.startswith("redis"):
                raise SharedStateUnavailableError(f"Rate limit storage unavailable: {type(exc).__name__}") from exc
            raise

    def check_middleware_limit(
        self,
        request: Request,
        handler: Callable[..., Any] | None,
        app: Any,
    ) -> tuple[Response | None, bool]:
        """Run middleware IP rate-limit checks using the fail-closed shared-state contract.

        Raises ``SharedStateUnavailableError`` on storage/Redis outages instead of passing
        raw transport exceptions into SlowAPI's ``RateLimitExceeded`` handler.
        """
        if not self._auto_check or getattr(request.state, "_rate_limiting_complete", False):
            return None, False
        try:
            self._checked_request_limit_fail_closed(request, handler, True)
        except RateLimitExceeded as exc:
            exception_handler = app.exception_handlers.get(RateLimitExceeded, _rate_limit_exceeded_handler)
            if inspect.iscoroutinefunction(exception_handler):
                exception_handler = _rate_limit_exceeded_handler
            return exception_handler(request, exc), False
        return None, True

    def inject_headers_fail_closed(self, response: Response, view_rate_limit: Any) -> Response:
        """Inject rate-limit response headers while mapping storage failures to SharedStateUnavailableError."""
        try:
            return self._inject_headers(response, view_rate_limit)
        except (StorageError, ConnectionError, TimeoutError, OSError) as exc:
            raise SharedStateUnavailableError(f"Rate limit storage unavailable: {type(exc).__name__}") from exc
        except Exception as exc:
            if type(exc).__module__.startswith("redis"):
                raise SharedStateUnavailableError(f"Rate limit storage unavailable: {type(exc).__name__}") from exc
            raise

    def limit(
        self,
        limit_value: Any,
        key_func: Callable[..., str] | None = None,
        per_method: bool = False,
        methods: list[str] | None = None,
        error_message: str | None = None,
        exempt_when: Callable[..., bool] | None = None,
        cost: int | Callable[..., int] = 1,
        override_defaults: bool = True,
    ) -> Callable[..., Any]:
        """Wrap async route handlers so Redis/storage limit checks never block the event loop."""
        base_decorator = super().limit(
            limit_value,
            key_func=key_func,
            per_method=per_method,
            methods=methods,
            error_message=error_message,
            exempt_when=exempt_when,
            cost=cost,
            override_defaults=override_defaults,
        )

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            wrapped = base_decorator(func)
            if not inspect.iscoroutinefunction(func):
                return wrapped

            sig = inspect.signature(func)
            param_name = "request"
            request_idx = 0
            for idx, parameter in enumerate(sig.parameters.values()):
                if parameter.name in {"request", "websocket"}:
                    param_name = parameter.name
                    request_idx = idx
                    break

            @functools.wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                request = kwargs.get(param_name, args[request_idx] if len(args) > request_idx else None)
                if self.enabled:
                    if not isinstance(request, (Request, WebSocket, HTTPConnection)):
                        raise Exception(
                            f"parameter `{param_name}` must be an instance of "
                            "starlette.requests.Request or starlette.websockets.WebSocket"
                        )
                    if self._auto_check and not getattr(request.state, "_rate_limiting_complete", False):
                        await to_thread.run_sync(self._checked_request_limit_fail_closed, request, func, False)
                        request.state._rate_limiting_complete = True
                response = await func(*args, **kwargs)
                if self.enabled and isinstance(request, Request):
                    target_response = response if isinstance(response, Response) else kwargs.get("response")
                    view_rate_limit = getattr(request.state, "view_rate_limit", None)
                    if self._headers_enabled:
                        await to_thread.run_sync(self._inject_headers, target_response, view_rate_limit)
                    else:
                        self._inject_headers(target_response, view_rate_limit)
                return response

            return async_wrapper

        return decorator


def build_limiter(
    *,
    default_limits: list[str] | None = None,
    storage_uri: str | None = None,
) -> Limiter:
    """Build a configured SlowAPI Limiter with proxy-aware IP extraction and shared-store support."""
    limits = resolve_default_rate_limits() if default_limits is None else default_limits
    resolved_storage = (
        resolve_rate_limit_storage_uri() if storage_uri is None else validate_rate_limit_storage_uri(storage_uri)
    )
    backend = classify_rate_limit_backend(resolved_storage)
    if backend == "memory":
        if _require_shared_rate_limit_store():
            raise RuntimeError(
                "REQUIRE_SHARED_RATE_LIMIT_STORE is enabled, but no shared RATE_LIMIT_STORAGE_URI "
                "(e.g., rediss://... or UPSTASH_REDIS_URL) is configured."
            )
        if os.getenv("ENV", "").strip().lower() == "production":
            logger.warning(
                "Rate limiter is running with in-memory storage in production; "
                "configure RATE_LIMIT_STORAGE_URI or UPSTASH_REDIS_URL for multi-instance enforcement."
            )
    return NonBlockingLimiter(
        key_func=get_client_ip,
        default_limits=limits,  # type: ignore[arg-type]
        storage_uri=resolved_storage,
        storage_options={"socket_connect_timeout": 2, "socket_timeout": 2} if backend == "redis" else {},
        headers_enabled=False,
        swallow_errors=False,
    )


# Shared rate limiter instance used across the application
limiter = build_limiter()
