"""Unit tests for H-P3-01 production lockdown of OpenAPI, metrics, and SLO endpoints."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.app_factory import _openapi_urls_for_environment
from api.routers.system import router as system_router


def _build_test_app() -> FastAPI:
    """Create a minimal FastAPI app mounting system routes with environment-aware OpenAPI URLs."""
    docs_url, redoc_url, openapi_url = _openapi_urls_for_environment()
    app = FastAPI(docs_url=docs_url, redoc_url=redoc_url, openapi_url=openapi_url)
    app.include_router(system_router)
    return app


def test_openapi_docs_disabled_in_production(monkeypatch) -> None:
    """Production and staging hide /docs, /redoc, and /openapi.json unless explicitly enabled."""
    for env_name in ("production", "staging"):
        monkeypatch.setenv("ENV", env_name)
        monkeypatch.delenv("ENABLE_OPENAPI_DOCS", raising=False)
        client = TestClient(_build_test_app())
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 404


def test_openapi_docs_available_in_non_production(monkeypatch) -> None:
    """Non-production environments keep /docs and /openapi.json enabled."""
    monkeypatch.setenv("ENV", "development")
    monkeypatch.delenv("ENABLE_OPENAPI_DOCS", raising=False)
    client = TestClient(_build_test_app())
    assert client.get("/openapi.json").status_code == 200


def test_observability_endpoints_require_auth_in_production(monkeypatch) -> None:
    """Production and staging reject unauthenticated/invalid tokens and return no-store on success."""
    for env_name in ("production", "staging"):
        monkeypatch.setenv("ENV", env_name)
        monkeypatch.setenv("OBSERVABILITY_BEARER_TOKEN", "prod-scrape-token-123")
        client = TestClient(_build_test_app())

        for path in ("/api/metrics", "/api/slo/status"):
            r_unauth = client.get(path)
            assert r_unauth.status_code == 401
            assert r_unauth.headers.get("cache-control") == "no-store"
            r_wrong = client.get(path, headers={"Authorization": "Bearer wrong-token"})
            assert r_wrong.status_code == 401
            assert r_wrong.headers.get("cache-control") == "no-store"
            resp = client.get(path, headers={"Authorization": "Bearer prod-scrape-token-123"})
            assert resp.status_code == 200
            assert resp.headers.get("cache-control") == "no-store"
            assert resp.headers.get("pragma") == "no-cache"


def test_observability_jwt_denies_viewer_and_allows_operator_in_production(monkeypatch) -> None:
    """JWT access to /api/metrics and /api/slo/status in production requires operator/admin role."""
    from api import auth as auth_module
    from api.models import User
    from src.config.settings import get_settings

    get_settings.cache_clear()
    monkeypatch.setenv("ENV", "production")
    monkeypatch.delenv("OBSERVABILITY_BEARER_TOKEN", raising=False)
    monkeypatch.setenv("REBUILD_OPERATOR_USERNAMES", "ops_user")
    active_username = ["viewer_user"]

    async def _fake_get_user(token: str, request: object = None) -> User:
        return User(username=active_username[0], disabled=False)

    async def _fake_active_user(current_user: User, request: object = None) -> User:
        return current_user

    monkeypatch.setattr(auth_module, "get_current_user", _fake_get_user)
    monkeypatch.setattr(auth_module, "get_current_active_user", _fake_active_user)
    client = TestClient(_build_test_app())

    for path in ("/api/metrics", "/api/slo/status"):
        r_viewer = client.get(path, headers={"Authorization": "Bearer jwt-viewer"})
        assert r_viewer.status_code == 403
        assert r_viewer.headers.get("cache-control") == "no-store"

    active_username[0] = "ops_user"
    for path in ("/api/metrics", "/api/slo/status"):
        resp = client.get(path, headers={"Authorization": "Bearer jwt-operator"})
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.headers.get("pragma") == "no-cache"
    get_settings.cache_clear()


def test_observability_endpoints_open_in_non_production(monkeypatch) -> None:
    """Non-production environments keep /api/metrics and /api/slo/status accessible for local/CI checks."""
    monkeypatch.setenv("ENV", "test")
    monkeypatch.delenv("OBSERVABILITY_BEARER_TOKEN", raising=False)
    client = TestClient(_build_test_app())

    assert client.get("/api/metrics").status_code == 200
    assert client.get("/api/slo/status").status_code == 200
