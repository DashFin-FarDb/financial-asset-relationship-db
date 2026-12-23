"""Unit tests for H-P3-02: global rate limits, proxy-aware IP extraction, and shared store."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from api.rate_limit import (
    build_limiter,
    get_client_ip,
    resolve_default_rate_limits,
    resolve_rate_limit_storage_uri,
)


def _fake_request(headers: dict[str, str] | None = None, client_host: str = "10.0.0.5") -> Request:
    """Create a minimal Request-like object for IP extraction testing."""
    lower_headers = {k.lower(): v for k, v in (headers or {}).items()}
    return cast(
        Request,
        SimpleNamespace(headers=lower_headers, client=SimpleNamespace(host=client_host)),
    )


def test_get_client_ip_ignores_proxy_headers_when_untrusted(monkeypatch: pytest.MonkeyPatch) -> None:
    """When TRUST_PROXY_HEADERS is false, X-Forwarded-For cannot spoof the rate-limit key."""
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "false")
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("VERCEL_ENV", raising=False)

    req = _fake_request(headers={"X-Forwarded-For": "203.0.113.99"}, client_host="198.51.100.7")
    assert get_client_ip(req) == "198.51.100.7"


def test_get_client_ip_uses_trusted_proxy_headers_and_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forwarded headers require TRUST_PROXY_HEADERS=true plus non-empty valid TRUSTED_PROXY_CIDRS."""
    from starlette.datastructures import Headers

    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("TRUSTED_PROXY_COUNT", "1")
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("VERCEL_ENV", raising=False)
    monkeypatch.delenv("TRUSTED_PROXY_CIDRS", raising=False)

    req_xff = _fake_request(headers={"X-Forwarded-For": "198.51.100.1, 203.0.113.42"}, client_host="10.0.0.5")
    # Without TRUSTED_PROXY_CIDRS, forwarded headers MUST be ignored fail-closed.
    assert get_client_ip(req_xff) == "10.0.0.5"

    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "10.0.0.0/8,fd00::/8")
    assert get_client_ip(req_xff) == "203.0.113.42"

    # Mixed IPv4/IPv6 CIDR list works cleanly without TypeError for IPv4, IPv6, and IPv4-mapped IPv6 peers.
    req_ipv6_peer = _fake_request(headers={"X-Forwarded-For": "2001:db8::9"}, client_host="fd00::1")
    assert get_client_ip(req_ipv6_peer) == "2001:db8::9"
    req_v4_mapped_peer = _fake_request(headers={"X-Forwarded-For": "203.0.113.50"}, client_host="::ffff:10.0.0.5")
    assert get_client_ip(req_v4_mapped_peer) == "203.0.113.50"

    # Outside Vercel runtime, spoofed X-Vercel-Forwarded-For is ignored in favor of X-Forwarded-For.
    req_vercel_spoof = _fake_request(
        headers={"X-Vercel-Forwarded-For": "203.0.113.77", "X-Forwarded-For": "198.51.100.1"},
        client_host="10.0.0.5",
    )
    assert get_client_ip(req_vercel_spoof) == "198.51.100.1"

    # Even with VERCEL=1 + VERCEL_ENV=production, if TRUST_PROXY_HEADERS is unset, ALL forwarded headers are ignored.
    monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("VERCEL_ENV", "production")
    assert get_client_ip(req_vercel_spoof) == "10.0.0.5"

    # Inside Vercel runtime with TRUST_PROXY_HEADERS=true + verified TRUSTED_PROXY_CIDRS:
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    assert get_client_ip(req_vercel_spoof) == "203.0.113.77"

    # Duplicate or malformed X-Vercel-Forwarded-For fails closed to direct peer (no fallthrough to XFF/X-Real-IP).
    dup_vercel_headers = Headers(
        raw=[
            (b"x-vercel-forwarded-for", b"203.0.113.77"),
            (b"x-vercel-forwarded-for", b"203.0.113.78"),
            (b"x-forwarded-for", b"198.51.100.1"),
            (b"x-real-ip", b"198.51.100.2"),
        ]
    )
    req_dup_vercel = cast(Request, SimpleNamespace(headers=dup_vercel_headers, client=SimpleNamespace(host="10.0.0.5")))
    assert get_client_ip(req_dup_vercel) == "10.0.0.5"

    req_bad_vercel = _fake_request(
        headers={"X-Vercel-Forwarded-For": "not-an-ip", "X-Forwarded-For": "198.51.100.1"},
        client_host="10.0.0.5",
    )
    assert get_client_ip(req_bad_vercel) == "10.0.0.5"
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("VERCEL_ENV", raising=False)

    # Empty XFF, empty XFF elements, or malformed XFF fail closed to direct peer without falling through to X-Real-IP.
    for bad_xff in ("", "not-an-ip", "198.51.100.1, ", " , 198.51.100.1", "198.51.100.1, , 203.0.113.10"):
        req_invalid = _fake_request(
            headers={"X-Forwarded-For": bad_xff, "X-Real-IP": "203.0.113.88"},
            client_host="10.0.0.8",
        )
        assert get_client_ip(req_invalid) == "10.0.0.8"


def test_get_client_ip_enforces_trusted_proxy_cidrs_and_multi_xff_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TRUSTED_PROXY_CIDRS gates peer and intermediate hops; undersized chains fail closed."""
    from starlette.datastructures import Headers

    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("TRUSTED_PROXY_COUNT", "1")
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "10.0.0.0/8,127.0.0.1/32")
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("VERCEL_ENV", raising=False)

    # Direct peer outside TRUSTED_PROXY_CIDRS cannot spoof forwarded headers.
    untrusted_req = _fake_request(
        headers={"X-Forwarded-For": "203.0.113.99", "X-Real-IP": "203.0.113.98"},
        client_host="198.51.100.44",
    )
    assert get_client_ip(untrusted_req) == "198.51.100.44"

    # Direct peer inside TRUSTED_PROXY_CIDRS is trusted; multiple XFF headers are concatenated right-to-left.
    multi_headers = Headers(
        raw=[
            (b"x-forwarded-for", b"203.0.113.1, 198.51.100.25"),
            (b"x-forwarded-for", b"10.2.3.4"),
        ]
    )
    trusted_multi_req = cast(
        Request,
        SimpleNamespace(headers=multi_headers, client=SimpleNamespace(host="10.1.2.3")),
    )
    assert get_client_ip(trusted_multi_req) == "10.2.3.4"

    # With TRUSTED_PROXY_COUNT=2, intermediate hop (10.2.3.4) is verified in TRUSTED_PROXY_CIDRS -> selects 198.51.100.25.
    monkeypatch.setenv("TRUSTED_PROXY_COUNT", "2")
    assert get_client_ip(trusted_multi_req) == "198.51.100.25"

    # Untrusted intermediate hop in a 2-hop chain fails closed to direct peer.
    untrusted_hop_req = _fake_request(
        headers={"X-Forwarded-For": "203.0.113.1, 198.51.100.99"},
        client_host="10.1.2.3",
    )
    assert get_client_ip(untrusted_hop_req) == "10.1.2.3"

    # Undersized XFF chain (len < hops) fails closed to direct peer instead of clamping to index 0.
    undersized_req = _fake_request(headers={"X-Forwarded-For": "203.0.113.77"}, client_host="10.1.2.3")
    assert get_client_ip(undersized_req) == "10.1.2.3"

    # Invalid TRUSTED_PROXY_CIDRS fails closed to direct peer.
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "not-a-valid-cidr")
    assert get_client_ip(trusted_multi_req) == "10.1.2.3"


def test_rate_limit_defaults_and_storage_uri_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Global defaults and shared storage URI are read from environment configuration."""
    monkeypatch.delenv("RATE_LIMIT_DEFAULT", raising=False)
    monkeypatch.delenv("RATE_LIMIT_STORAGE_URI", raising=False)
    assert resolve_default_rate_limits() == ["120/minute"]
    assert resolve_rate_limit_storage_uri() == "memory://"

    monkeypatch.setenv("RATE_LIMIT_DEFAULT", "60/minute;1000/hour")
    monkeypatch.setenv("RATE_LIMIT_STORAGE_URI", "memory://shared-test")
    assert resolve_default_rate_limits() == ["60/minute", "1000/hour"]
    assert resolve_rate_limit_storage_uri() == "memory://shared-test"


def test_global_rate_limit_middleware_enforces_429(monkeypatch: pytest.MonkeyPatch) -> None:
    """Global SlowAPIMiddleware enforces default rate limits across undecorated endpoints."""
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "127.0.0.1/32")
    monkeypatch.setenv("TRUSTED_PROXY_COUNT", "1")
    test_limiter = build_limiter(default_limits=["2/minute"], storage_uri="memory://")

    app = FastAPI()
    app.state.limiter = test_limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]
    app.add_middleware(SlowAPIMiddleware)

    @app.get("/ping")
    def ping() -> dict[str, str]:
        return {"status": "ok"}

    client = TestClient(app, client=("127.0.0.1", 50000))
    headers = {"X-Forwarded-For": "203.0.113.55"}
    assert client.get("/ping", headers=headers).status_code == 200
    assert client.get("/ping", headers=headers).status_code == 200
    assert client.get("/ping", headers=headers).status_code == 429
    # A distinct client IP is still permitted
    assert client.get("/ping", headers={"X-Forwarded-For": "203.0.113.56"}).status_code == 200
