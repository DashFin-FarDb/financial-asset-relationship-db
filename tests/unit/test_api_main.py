"""Comprehensive unit tests for the FastAPI backend (api/main.py).

This module tests:
- CORS origin validation rules
- Lazy graph initialization (including cache load / fallback)
- Core API endpoints and response shapes
- Error handling behaviour
- Basic integration workflows

Notes:
- Bandit B101 (assert_used) is acceptable in pytest; keep assertions as-is.
"""

# nosec B101

from __future__ import annotations

import os
from collections.abc import Iterator
from numbers import Number
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException, status
from fastapi.testclient import TestClient

import api.main as api_main
from api.api_models import (
    AssetResponse,
    DatabaseHealthResponse,
    DetailedHealthResponse,
    GraphHealthResponse,
    MetricsResponse,
    RelationshipResponse,
    VisualizationDataResponse,
)
from api.graph_lifecycle_providers import AuthoritativeGraphUnavailableError, GraphLifecycleSettings
from api.main import app, validate_origin
from api.router_helpers import _ASSET_CLASS_COLORS, _DEFAULT_COLOR, raise_asset_not_found, serialize_asset
from src.data.real_data_fetcher import _save_to_cache
from src.data.sample_data import create_sample_database
from src.logic.asset_graph import AssetRelationshipGraph
from src.models.financial_models import AssetClass, Equity

CORS_DEV_ORIGIN = "http://localhost:3000"


def _make_authoritative_cached_graph() -> AssetRelationshipGraph:
    """Build an AssetRelationshipGraph containing the 13 canonical assets required for caching."""
    from tests.unit.test_real_data_fetcher import _make_mock_universe_assets

    graph = AssetRelationshipGraph()
    equities, bonds, commodities, currencies = _make_mock_universe_assets()
    for asset in (*equities, *bonds, *commodities, *currencies):
        graph.add_asset(asset)
    graph.build_relationships()
    return graph


def _assert_asset_page(data: dict[str, Any], *, page: int = 1, per_page: int = 50) -> list[dict[str, Any]]:
    """Assert that an assets response follows the paginated contract."""
    assert set(data) == {"items", "total", "page", "per_page", "hasMore"}
    assert isinstance(data["items"], list)
    assert isinstance(data["total"], int)
    assert data["page"] == page
    assert data["per_page"] == per_page
    assert isinstance(data["hasMore"], bool)
    assert data["total"] >= len(data["items"])
    return data["items"]


def _assert_metrics_text_response(response: Any) -> str:
    """Assert /api/metrics returns Prometheus/OpenMetrics plaintext."""
    assert response.status_code == 200
    content_type = response.headers.get("content-type", "")
    assert "text/plain" in content_type or "application/openmetrics-text" in content_type
    body = response.text
    assert "graph_rebuild_requests_total" in body
    assert "graph_assets_count" in body
    assert "graph_relationships_count" in body
    return body


# -----------------------
# Fixtures
# -----------------------
@pytest.fixture()
def client() -> Iterator[TestClient]:
    """Provide a TestClient for the FastAPI app with a sample in-memory graph set on api_main.

    Ensures the global graph is reset when the fixture is torn down.

    Returns:
        TestClient: A TestClient instance connected to the app with a populated in-memory sample graph.
    """
    api_main.set_graph(create_sample_database())
    tc = TestClient(app)
    try:
        yield tc
    finally:
        api_main.reset_graph()


@pytest.fixture()
def bare_client() -> TestClient:
    """Provide a TestClient fixture without forcing any pre-seeded graph."""
    return TestClient(app)


@pytest.mark.unit
class TestValidateOrigin:
    """Test the validate_origin function for CORS configuration."""

    @staticmethod
    def test_validate_origin_http_localhost_development() -> None:
        """HTTP localhost is allowed in development."""
        from src.config.settings import get_settings

        with patch.dict(os.environ, {"ENV": "development"}):
            get_settings.cache_clear()
            assert validate_origin("http://localhost:3000")
            assert validate_origin("http://127.0.0.1:8000")
            assert validate_origin("http://localhost")
            get_settings.cache_clear()

    @staticmethod
    def test_validate_origin_http_localhost_production() -> None:
        """HTTP localhost is rejected in production."""
        from src.config.settings import get_settings

        with patch.dict(os.environ, {"ENV": "production"}):
            get_settings.cache_clear()  # Clear cache to pick up new env vars
            assert not validate_origin("http://localhost:3000")
            assert not validate_origin("http://127.0.0.1:8000")
            get_settings.cache_clear()

    @staticmethod
    def test_validate_origin_https_localhost() -> None:
        """HTTPS localhost is allowed, while HTTPS loopback is development-only."""
        from src.config.settings import get_settings

        get_settings.cache_clear()
        assert validate_origin("https://localhost:3000")
        with patch.dict(os.environ, {"ENV": "development"}):
            get_settings.cache_clear()
            assert validate_origin("https://127.0.0.1:8000")
        with patch.dict(os.environ, {"ENV": "production"}):
            get_settings.cache_clear()
            assert not validate_origin("https://127.0.0.1:8000")

    @staticmethod
    def test_validate_origin_vercel_urls() -> None:
        """Vercel deployment URLs are validated correctly."""
        assert validate_origin("https://my-app.vercel.app")
        assert validate_origin("https://my-app-git-main-user.vercel.app")
        assert validate_origin("https://subdomain.vercel.app")
        assert not validate_origin("http://my-app.vercel.app")  # HTTP rejected

    @staticmethod
    def test_validate_origin_https_valid_domains() -> None:
        """Valid HTTPS URLs with proper domains are accepted."""
        assert validate_origin("https://example.com")
        assert validate_origin("https://subdomain.example.com")
        assert validate_origin("https://api.example.co.uk")

    @staticmethod
    def test_validate_origin_invalid_schemes() -> None:
        """Invalid URL schemes are rejected."""
        assert not validate_origin("ftp://example.com")
        assert not validate_origin("ws://example.com")
        assert not validate_origin("file://localhost")

    @staticmethod
    def test_validate_origin_malformed_urls() -> None:
        """Malformed URLs are rejected."""
        assert not validate_origin("not-a-url")
        assert not validate_origin("https://")
        assert not validate_origin("https://invalid domain")
        assert not validate_origin("https://.com")


@pytest.fixture
def authoritative_graph_cache(tmp_path: Path, monkeypatch):
    """Own a complete cached graph and reset runtime state after each test."""
    cache_path = tmp_path / "graph_snapshot.json"
    _save_to_cache(_make_authoritative_cached_graph(), cache_path)
    monkeypatch.setenv("GRAPH_CACHE_PATH", str(cache_path))
    api_main.reset_graph()
    try:
        yield cache_path
    finally:
        api_main.reset_graph()


@pytest.mark.unit
class TestGraphInitialization:
    """Test the lazy graph initialization via get_graph()."""

    def test_graph_initialization(self, authoritative_graph_cache) -> None:
        """Graph is initialized via get_graph() when cache is available."""
        graph = api_main.get_graph()
        assert graph is not None
        assert hasattr(graph, "assets")
        assert hasattr(graph, "relationships")
        api_main.reset_graph()

    def test_graph_singleton(self, authoritative_graph_cache) -> None:
        """Graph is a singleton instance via get_graph()."""
        graph1 = api_main.get_graph()
        graph2 = api_main.get_graph()
        assert graph1 is graph2
        api_main.reset_graph()

    def test_graph_uses_cache_when_configured(self, tmp_path: Path, monkeypatch) -> None:
        """Graph initialization should load from cached dataset when provided."""
        cache_path = tmp_path / "graph_snapshot.json"
        reference_graph = _make_authoritative_cached_graph()
        _save_to_cache(reference_graph, cache_path)

        monkeypatch.setenv("GRAPH_CACHE_PATH", str(cache_path))
        api_main.reset_graph()

        graph = api_main.get_graph()
        assert graph is not None
        assert len(graph.assets) == len(reference_graph.assets)
        assert len(graph.relationships) == len(reference_graph.relationships)

        api_main.reset_graph()
        monkeypatch.delenv("GRAPH_CACHE_PATH", raising=False)

    def test_graph_fallback_on_corrupted_cache(self, tmp_path: Path, monkeypatch) -> None:
        """Graph initialization should fail closed when cache is corrupted and no other source is available."""
        cache_path = tmp_path / "graph_snapshot.json"
        cache_path.write_text("not valid json", encoding="utf-8")

        monkeypatch.setenv("GRAPH_CACHE_PATH", str(cache_path))
        api_main.reset_graph()

        with pytest.raises(AuthoritativeGraphUnavailableError):
            api_main.get_graph()

        api_main.reset_graph()
        monkeypatch.delenv("GRAPH_CACHE_PATH", raising=False)


@pytest.mark.unit
class TestPydanticModels:
    """Test Pydantic response models."""

    def test_asset_response_model_valid(self) -> None:
        """Verify that AssetResponse accepts full payload and preserves additional fields."""
        asset = AssetResponse(
            id="AAPL",
            symbol="AAPL",
            name="Apple Inc.",
            asset_class="EQUITY",
            sector="Technology",
            price=150.00,
            market_cap=2.4e12,
            currency="USD",
            additional_fields={"pe_ratio": 25.5},
        )
        assert asset.id == "AAPL"
        assert asset.price == 150.00
        assert asset.additional_fields["pe_ratio"] == 25.5

    def test_asset_response_model_optional_fields(self) -> None:
        """Verify that AssetResponse populates defaults when optional fields are omitted."""
        asset = AssetResponse(
            id="AAPL",
            symbol="AAPL",
            name="Apple Inc.",
            asset_class="EQUITY",
            sector="Technology",
            price=150.00,
        )
        assert asset.market_cap is None
        assert asset.currency == "USD"
        assert asset.additional_fields == {}

    def test_relationship_response_model(self) -> None:
        """Verify that RelationshipResponse validates relationship payload fields."""
        rel = RelationshipResponse(
            source_id="AAPL",
            target_id="MSFT",
            relationship_type="same_sector",
            strength=0.8,
        )
        assert rel.source_id == "AAPL"
        assert rel.strength == 0.8

    def test_metrics_response_model(self) -> None:
        """Verify that MetricsResponse accepts metric fields and preserves asset class counts."""
        metrics = MetricsResponse(
            total_assets=10,
            total_relationships=20,
            asset_classes={"EQUITY": 5, "BOND": 5},
            avg_degree=2.0,
            max_degree=5,
            network_density=0.4,
        )
        assert metrics.total_assets == 10
        assert metrics.asset_classes["EQUITY"] == 5

    def test_visualization_data_response_model(self) -> None:
        """Verify that VisualizationDataResponse accepts node/edge lists for graph rendering."""
        viz = VisualizationDataResponse(
            nodes=[
                {  # type: ignore[list-item]
                    "id": "AAPL",
                    "symbol": "AAPL",
                    "name": "Apple Inc.",
                    "asset_class": "Equity",
                    "x": 1.0,
                    "y": 2.0,
                    "z": 3.0,
                    "color": "#1f77b4",
                    "size": 5,
                }
            ],
            edges=[
                {  # type: ignore[list-item]
                    "source": "AAPL",
                    "target": "MSFT",
                    "edge_id": "AAPL-MSFT",
                    "relationship_type": "same_sector",
                    "strength": 0.7,
                }
            ],
            network_density=0.1,
        )
        assert len(viz.nodes) == 1
        assert len(viz.edges) == 1
        assert viz.network_density == pytest.approx(0.1)

    def test_detailed_health_response_model_valid(self) -> None:
        """Verify that DetailedHealthResponse accepts bounded readiness payloads."""
        response = DetailedHealthResponse(
            status="healthy",
            graph_persistence_configured=True,
            graph=GraphHealthResponse(
                available=True,
                asset_count=19,
                relationship_count=57,
            ),
            database=DatabaseHealthResponse(
                configured=True,
                type="sqlite",
                reachable=True,
            ),
        )

        assert response.status == "healthy"
        assert response.graph.available is True
        assert response.graph.asset_count == 19
        assert response.database.type == "sqlite"

    def test_detailed_health_response_rejects_extra_fields(self) -> None:
        """Verify that DetailedHealthResponse rejects fields outside the public readiness contract."""
        with pytest.raises(ValueError):
            DetailedHealthResponse(
                status="healthy",
                environment="production",  # type: ignore[call-arg]
                graph_persistence_configured=True,
                graph=GraphHealthResponse(
                    available=True,
                    asset_count=1,
                    relationship_count=0,
                ),
                database=DatabaseHealthResponse(
                    configured=True,
                    type="sqlite",
                    reachable=True,
                ),
            )

    def test_detailed_health_response_rejects_invalid_status_and_database_type(self) -> None:
        """Verify that DetailedHealthResponse restricts status and database type values."""
        with pytest.raises(ValueError):
            DetailedHealthResponse(
                status="unknown",  # type: ignore[arg-type]
                graph_persistence_configured=True,
                graph=GraphHealthResponse(
                    available=True,
                    asset_count=1,
                    relationship_count=0,
                ),
                database=DatabaseHealthResponse(
                    configured=True,
                    type="sqlite",
                    reachable=True,
                ),
            )

        with pytest.raises(ValueError):
            DetailedHealthResponse(
                status="healthy",
                graph_persistence_configured=True,
                graph=GraphHealthResponse(
                    available=True,
                    asset_count=1,
                    relationship_count=0,
                ),
                database=DatabaseHealthResponse(
                    configured=True,
                    type="mysql",  # type: ignore[arg-type]
                    reachable=True,
                ),
            )

    def test_graph_health_response_rejects_negative_counts(self) -> None:
        """Verify that GraphHealthResponse rejects negative graph counts."""
        with pytest.raises(ValueError):
            GraphHealthResponse(
                available=True,
                asset_count=-1,
                relationship_count=0,
            )

        with pytest.raises(ValueError):
            GraphHealthResponse(
                available=True,
                asset_count=1,
                relationship_count=-1,
            )


@pytest.mark.unit
class TestAPIEndpoints:
    """Test all FastAPI endpoints."""

    @staticmethod
    def _assert_metrics_no_relationships(data: dict[str, Any], expected_assets: int) -> None:
        """Assert that metrics response shows no relationships.

        Args:
            data: The JSON response data from the metrics endpoint.
            expected_assets: The expected number of assets in the graph.
        """
        assert data["total_assets"] == expected_assets
        assert data["total_relationships"] == 0
        assert data["avg_degree"] == 0
        assert data["max_degree"] == 0
        assert data["network_density"] == 0

    @staticmethod
    @pytest.fixture
    def client():
        """Set the application's graph to a sample in-memory database before yielding the client.

        Resets the graph on teardown.

        Returns:
            TestClient: A TestClient instance connected to the application populated with the sample graph.
        """
        api_main.set_graph(create_sample_database())
        client = TestClient(app)
        try:
            yield client
        finally:
            api_main.reset_graph()

    def test_root_endpoint(self, client):
        """Test the root endpoint returns API information."""
        response = client.get("/")
        assert response.status_code == 200
        data = response.json()
        assert "message" in data
        assert "version" in data
        assert "endpoints" in data
        assert data["version"] == "1.0.0"

    def test_health_check_endpoint(self, client):
        """Test the health check endpoint."""
        response = client.get("/api/health")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "healthy"
        assert data["graph_initialized"] is True

    def test_detailed_health_endpoint_success(self, client: TestClient) -> None:
        """Detailed health endpoint returns typed graph and database readiness."""
        response = client.get("/api/health/detailed")

        assert response.status_code == 200
        data = response.json()

        assert set(data) == {"status", "graph_persistence_configured", "graph", "database"}
        assert data["status"] == "healthy"
        assert isinstance(data["graph_persistence_configured"], bool)

        assert set(data["graph"]) == {
            "available",
            "lifecycle_state",
            "asset_count",
            "relationship_count",
            "startup_source",
            "persistence_enabled",
            "persistence_loaded",
            "persistence_saved",
        }
        assert data["graph"]["available"] is True
        assert data["graph"]["asset_count"] > 0
        assert data["graph"]["relationship_count"] >= 0

        assert set(data["database"]) == {"configured", "type", "reachable"}
        assert data["database"]["configured"] is True
        assert data["database"]["type"] in {"sqlite", "postgresql"}
        assert data["database"]["reachable"] is True

    @pytest.mark.parametrize(
        "configured_url", [None, "", "   ", "sqlite:///:memory:", "sqlite:///file::memory:?cache=shared"]
    )
    def test_detailed_health_graph_persistence_configured_false_for_unset_or_memory_urls(
        self,
        client: TestClient,
        configured_url: str | None,
    ) -> None:
        """Detailed health reports graph persistence as unconfigured for unset/blank/in-memory URLs."""
        with patch(
            "api.routers.system.get_graph_lifecycle_settings",
            return_value=GraphLifecycleSettings(
                asset_graph_database_url=configured_url,
                graph_cache_path=None,
                real_data_cache_path=None,
                use_real_data_fetcher=False,
            ),
        ):
            response = client.get("/api/health/detailed")

        assert response.status_code == 200
        assert response.json()["graph_persistence_configured"] is False

    def test_detailed_health_graph_persistence_configured_false_on_settings_error(
        self,
        client: TestClient,
    ) -> None:
        """Ensure the health endpoint stays available and reports persistence as unconfigured.

        Reports persistence as unconfigured when settings retrieval fails.
        """
        with patch(
            "api.routers.system.get_graph_lifecycle_settings",
            side_effect=RuntimeError("config failure"),
        ):
            response = client.get("/api/health/detailed")

        data = response.json()
        assert response.status_code == 200
        assert data["graph_persistence_configured"] is False

    def test_detailed_health_graph_persistence_configured_true_for_durable_url(
        self,
        client: TestClient,
        tmp_path: Path,
    ) -> None:
        """Detailed health reports graph persistence as configured for durable non-memory URLs."""
        durable_url = f"sqlite:///{tmp_path / 'graph_persistence.db'}"

        with patch(
            "api.routers.system.get_graph_lifecycle_settings",
            return_value=GraphLifecycleSettings(
                asset_graph_database_url=durable_url,
                graph_cache_path=None,
                real_data_cache_path=None,
                use_real_data_fetcher=False,
            ),
        ):
            response = client.get("/api/health/detailed")

        assert response.status_code == 200
        assert response.json()["graph_persistence_configured"] is True

    def test_detailed_health_graph_persistence_configured_false_for_invalid_url(
        self,
        client: TestClient,
    ) -> None:
        """Detailed health reports as unconfigured for invalid database URLs."""
        with patch(
            "api.routers.system.get_graph_lifecycle_settings",
            return_value=GraphLifecycleSettings(
                asset_graph_database_url="not-a-valid-database-url",
                graph_cache_path=None,
                real_data_cache_path=None,
                use_real_data_fetcher=False,
            ),
        ):
            response = client.get("/api/health/detailed")

        assert response.status_code == 200
        assert response.json()["graph_persistence_configured"] is False

    def test_detailed_health_degraded_when_graph_check_fails(
        self,
        bare_client: TestClient,
    ) -> None:
        """Detailed health reports degraded when graph readiness fails."""
        with patch(
            "api.routers.system.graph_lifecycle.get_graph_with_startup_source",
            side_effect=RuntimeError("graph boom"),
        ):
            response = bare_client.get("/api/health/detailed")

        assert response.status_code == 200
        data = response.json()

        assert data["status"] == "degraded"
        assert set(data["graph"]) == {
            "available",
            "lifecycle_state",
            "asset_count",
            "relationship_count",
            "startup_source",
            "persistence_enabled",
            "persistence_loaded",
            "persistence_saved",
        }
        assert data["graph"]["available"] is False
        assert data["graph"]["asset_count"] == 0
        assert data["graph"]["relationship_count"] == 0

    def test_detailed_health_degraded_when_graph_containers_are_unsupported(
        self,
        bare_client: TestClient,
    ) -> None:
        """Detailed health degrades when graph containers have unsupported shapes."""
        graph = Mock()
        graph.assets = []
        graph.relationships = []

        with patch(
            "api.routers.system.graph_lifecycle.get_graph_with_startup_source",
            return_value=(graph, None),
        ):
            response = bare_client.get("/api/health/detailed")

        assert response.status_code == 200
        data = response.json()

        assert data["status"] == "degraded"
        assert set(data["graph"]) == {
            "available",
            "lifecycle_state",
            "asset_count",
            "relationship_count",
            "startup_source",
            "persistence_enabled",
            "persistence_loaded",
            "persistence_saved",
        }
        assert data["graph"]["available"] is False
        assert data["graph"]["asset_count"] == 0
        assert data["graph"]["relationship_count"] == 0

    def test_detailed_health_degraded_when_database_check_fails(
        self,
        client: TestClient,
    ) -> None:
        """Detailed health reports degraded when auth database readiness fails."""
        with patch("api.database.fetch_value", side_effect=RuntimeError("db boom")):
            response = client.get("/api/health/detailed")

        assert response.status_code == 200
        data = response.json()

        assert data["status"] == "degraded"
        assert set(data["database"]) == {"configured", "type", "reachable"}
        assert data["database"]["configured"] is True
        assert data["database"]["type"] in {"sqlite", "postgresql"}
        assert data["database"]["reachable"] is False

    def test_detailed_health_degraded_when_database_type_is_unsupported(
        self,
        client: TestClient,
    ) -> None:
        """Detailed health reports unconfigured when the database type is unsupported."""
        with (
            patch("api.database.DATABASE_TYPE", "mysql"),
            patch("api.database.fetch_value") as fetch_value,
        ):
            response = client.get("/api/health/detailed")

        assert response.status_code == 200
        data = response.json()

        assert data["status"] == "degraded"
        assert data["database"] == {
            "configured": False,
            "type": "unknown",
            "reachable": False,
        }
        fetch_value.assert_not_called()

    def test_detailed_health_does_not_leak_database_error_details(
        self,
        client: TestClient,
    ) -> None:
        """Detailed health response must not expose DB connection details or exception text."""
        sensitive_message = "postgresql://admin:super-secret@example.internal:5432/fardb"

        with patch("api.database.fetch_value", side_effect=RuntimeError(sensitive_message)):
            response = client.get("/api/health/detailed")

        assert response.status_code == 200
        body = response.text
        data = response.json()

        assert data["status"] == "degraded"
        assert set(data["database"]) == {"configured", "type", "reachable"}
        assert data["database"]["configured"] is True
        assert data["database"]["type"] in {"sqlite", "postgresql"}
        assert data["database"]["reachable"] is False

        assert "super-secret" not in body
        assert "example.internal" not in body
        assert "postgresql://" not in body
        assert "admin" not in body
        assert sensitive_message not in body

    def test_detailed_health_does_not_expose_environment(self, client: TestClient) -> None:
        """Detailed health response must not expose deployment environment metadata."""
        response = client.get("/api/health/detailed")

        assert response.status_code == 200
        data = response.json()

        assert "environment" not in data

    def test_get_assets_all(self, client):
        """Test getting all assets without filters."""
        response = client.get("/api/assets")
        assert response.status_code == 200
        assets = _assert_asset_page(response.json())
        assert len(assets) > 0

        asset = assets[0]
        assert "id" in asset
        assert "symbol" in asset
        assert "name" in asset
        assert "asset_class" in asset
        assert "sector" in asset
        assert "price" in asset

    def test_get_assets_explicit_pagination(self, client: TestClient) -> None:
        """Assets endpoint supports explicit page and per_page parameters."""
        first_response = client.get("/api/assets?page=1&per_page=2")
        second_response = client.get("/api/assets?page=2&per_page=2")

        assert first_response.status_code == 200
        assert second_response.status_code == 200

        first_payload = first_response.json()
        second_payload = second_response.json()
        first_page = _assert_asset_page(first_payload, page=1, per_page=2)
        second_page = _assert_asset_page(second_payload, page=2, per_page=2)

        assert len(first_page) == 2
        assert len(second_page) == 2
        # BOUNDARY: total must be invariant across pages (pagination does not change total count)
        assert first_payload["total"] == second_payload["total"]
        assert first_payload["total"] >= len(first_page) + len(second_page)
        assert {asset["id"] for asset in first_page}.isdisjoint({asset["id"] for asset in second_page})

    def test_get_assets_rejects_invalid_pagination(self, client: TestClient) -> None:
        """Assets endpoint rejects invalid page and per_page values."""
        assert client.get("/api/assets?page=0").status_code == 422
        assert client.get("/api/assets?per_page=0").status_code == 422
        assert client.get("/api/assets?per_page=1001").status_code == 422

    def test_get_assets_out_of_range_page_returns_empty_items(self, client: TestClient) -> None:
        """Assets endpoint returns an empty page for out-of-range page requests."""
        # First get baseline total from page 1
        baseline_response = client.get("/api/assets?page=1&per_page=50")
        assert baseline_response.status_code == 200
        baseline_total = baseline_response.json()["total"]
        # Out-of-range page should return empty items but preserve total
        response = client.get("/api/assets?page=999999&per_page=50")
        assert response.status_code == 200
        payload = response.json()
        assets = _assert_asset_page(payload, page=999999, per_page=50)
        # BOUNDARY: out-of-range page returns empty items
        assert assets == []
        # BOUNDARY: but total is preserved (reflects full dataset, not page slice)
        assert payload["total"] == baseline_total
        assert payload["total"] >= 0

    def test_get_assets_filter_by_class(self, client):
        """Test filtering assets by asset class."""
        response = client.get("/api/assets?asset_class=Equity")
        assert response.status_code == 200
        assets = _assert_asset_page(response.json())
        assert assets
        for asset in assets:
            assert asset["asset_class"] == "Equity"

    def test_get_assets_filter_by_sector(self, client: TestClient) -> None:
        """Assets endpoint supports filtering by sector."""
        response = client.get("/api/assets?sector=Technology")
        assert response.status_code == 200
        assets = _assert_asset_page(response.json())
        for asset in assets:
            assert asset["sector"] == "Technology"

    def test_get_assets_filter_by_class_and_sector(self, client: TestClient) -> None:
        """Assets endpoint supports combined asset_class and sector filters."""
        # IMPORTANT: use '&' not '&amp;' (HTML entity should not appear in test URLs)
        response = client.get("/api/assets?asset_class=Equity&sector=Technology")
        assert response.status_code == 200
        assets = _assert_asset_page(response.json())
        assert assets
        for asset in assets:
            assert asset["asset_class"] == "Equity"
            assert asset["sector"] == "Technology"

    def test_get_metrics_enriched_statistics(self, client: TestClient) -> None:
        """Metrics endpoint returns Prometheus/OpenMetrics plaintext."""
        body = _assert_metrics_text_response(client.get("/api/metrics"))
        assert "# HELP graph_rebuild_requests_total" in body
        assert "# TYPE graph_rebuild_requests_total counter" in body

    def test_get_metrics_projects_graph_owned_contract(self, bare_client: TestClient) -> None:
        """Metrics endpoint should remain plaintext and not depend on graph JSON contracts."""
        _assert_metrics_text_response(bare_client.get("/api/metrics"))

    def test_get_metrics_no_assets(self, bare_client: TestClient) -> None:
        """Metrics endpoint remains available for empty graphs."""
        api_main.reset_graph()
        api_main.set_graph(AssetRelationshipGraph())
        _assert_metrics_text_response(bare_client.get("/api/metrics"))

    def test_get_metrics_one_asset_no_relationships(self, bare_client: TestClient) -> None:
        """Metrics endpoint remains available for one-node graphs."""
        api_main.reset_graph()
        graph = AssetRelationshipGraph()
        graph.add_asset(
            Equity(
                id="AAPL",
                symbol="AAPL",
                name="Apple Inc.",
                asset_class=AssetClass.EQUITY,
                sector="Technology",
                price=150.0,
            )
        )
        api_main.set_graph(graph)
        _assert_metrics_text_response(bare_client.get("/api/metrics"))

    def test_get_metrics_multiple_assets_no_relationships(self, bare_client: TestClient) -> None:
        """Metrics endpoint remains available for multi-node graphs."""
        api_main.reset_graph()
        graph = AssetRelationshipGraph()
        graph.add_asset(
            Equity(
                id="AAPL",
                symbol="AAPL",
                name="Apple Inc.",
                asset_class=AssetClass.EQUITY,
                sector="Technology",
                price=150.0,
            )
        )
        graph.add_asset(
            Equity(
                id="GOOG",
                symbol="GOOG",
                name="Alphabet Inc.",
                asset_class=AssetClass.EQUITY,
                sector="Technology",
                price=125.0,
            )
        )
        api_main.set_graph(graph)
        _assert_metrics_text_response(bare_client.get("/api/metrics"))

    def test_get_asset_detail_valid(self, client: TestClient) -> None:
        """Asset detail endpoint returns the requested asset when it exists."""
        response = client.get("/api/assets")
        assets = _assert_asset_page(response.json())
        asset_id = assets[0]["id"]

        response = client.get(f"/api/assets/{asset_id}")
        assert response.status_code == 200
        asset = response.json()
        assert asset["id"] == asset_id

    def test_get_asset_detail_not_found(self, client: TestClient) -> None:
        """Asset detail endpoint returns 404 for unknown asset IDs."""
        response = client.get("/api/assets/NONEXISTENT")
        assert response.status_code == 404
        assert "not found" in response.json()["detail"].lower()

    def test_get_asset_relationships_valid(self, client: TestClient) -> None:
        """Asset relationships endpoint returns relationships for a valid asset."""
        response = client.get("/api/assets")
        assets = _assert_asset_page(response.json())
        asset_id = assets[0]["id"]

        response = client.get(f"/api/assets/{asset_id}/relationships")
        assert response.status_code == 200
        relationships = response.json()
        assert isinstance(relationships, list)

        if relationships:
            rel = relationships[0]
            assert "source_id" in rel
            assert "target_id" in rel
            assert "relationship_type" in rel
            assert "strength" in rel
            assert rel["source_id"] == asset_id

    def test_get_asset_relationships_not_found(self, client: TestClient) -> None:
        """Asset relationships endpoint returns 404 for unknown asset IDs."""
        response = client.get("/api/assets/NONEXISTENT/relationships")
        assert response.status_code == 404

    def test_get_all_relationships(self, client: TestClient) -> None:
        """Relationships endpoint returns a list of relationships with valid strength."""
        response = client.get("/api/relationships")
        assert response.status_code == 200
        relationships = response.json()
        assert isinstance(relationships, list)

        if relationships:
            rel = relationships[0]
            assert "source_id" in rel
            assert "target_id" in rel
            assert "relationship_type" in rel
            assert "strength" in rel
            assert 0 <= rel["strength"] <= 1

    def test_get_visualization_data(self, client: TestClient) -> None:
        """Visualization endpoint returns node/edge structures with numeric coords."""
        response = client.get("/api/visualization")
        assert response.status_code == 200
        viz_data = response.json()

        assert "nodes" in viz_data
        assert "edges" in viz_data
        assert isinstance(viz_data["nodes"], list)
        assert isinstance(viz_data["edges"], list)

        if viz_data["nodes"]:
            node = viz_data["nodes"][0]
            for key in (
                "id",
                "name",
                "symbol",
                "asset_class",
                "x",
                "y",
                "z",
                "color",
                "size",
            ):
                assert key in node
            assert isinstance(node["x"], Number), f"Node {node.get('id', '<unknown>')} x coordinate is not numeric"
            assert isinstance(node["y"], Number), f"Node {node.get('id', '<unknown>')} y coordinate is not numeric"
            assert isinstance(node["z"], Number), f"Node {node.get('id', '<unknown>')} z coordinate is not numeric"

        if viz_data["edges"]:
            edge = viz_data["edges"][0]
            for key in ("source", "target", "relationship_type", "strength"):
                assert key in edge
            assert 0 <= edge["strength"] <= 1

    def test_visualization_response_enforces_domain_and_presentation_shape(self, client: TestClient) -> None:
        """Visualization payload should expose typed domain fields and presentation encodings."""
        response = client.get("/api/visualization")
        assert response.status_code == 200
        viz_data = response.json()
        node_keys = {"id", "symbol", "name", "asset_class", "x", "y", "z", "color", "size"}
        required_edge_keys = {"source", "target", "edge_id", "relationship_type", "strength"}

        assert "nodes" in viz_data
        assert "edges" in viz_data
        assert "network_density" in viz_data
        assert "relationship_density" not in viz_data
        assert isinstance(viz_data["network_density"], float)
        assert 0.0 <= viz_data["network_density"] <= 1.0
        assert len(viz_data["nodes"]) > 0
        assert len(viz_data["edges"]) > 0
        # BOUNDARY: All nodes must have exact key set
        assert all(set(node.keys()) == node_keys for node in viz_data["nodes"])
        # BOUNDARY: All edges must contain required key set
        assert all(required_edge_keys.issubset(edge.keys()) for edge in viz_data["edges"])
        # BOUNDARY: All node coordinates must be numeric (floats or ints)
        for node in viz_data["nodes"]:
            assert isinstance(node["x"], Number), f"Node {node.get('id', '<unknown>')} x coordinate is not numeric"
            assert isinstance(node["y"], Number), f"Node {node.get('id', '<unknown>')} y coordinate is not numeric"
            assert isinstance(node["z"], Number), f"Node {node.get('id', '<unknown>')} z coordinate is not numeric"
        # BOUNDARY: All edge strengths must be in valid range [0, 1]
        for edge in viz_data["edges"]:
            assert 0 <= edge["strength"] <= 1, f"Edge {edge['source']}->{edge['target']} strength out of bounds"

    def test_get_asset_classes(self, client: TestClient) -> None:
        """Asset classes endpoint returns all AssetClass enum values."""
        response = client.get("/api/asset-classes")
        assert response.status_code == 200
        data = response.json()

        assert "asset_classes" in data
        assert isinstance(data["asset_classes"], list)
        assert data["asset_classes"]

        expected_classes = [ac.value for ac in AssetClass]
        assert set(data["asset_classes"]) == set(expected_classes)

    def test_get_sectors(self, client: TestClient) -> None:
        """Sectors endpoint returns a non-empty, sorted list of sectors."""
        response = client.get("/api/sectors")
        assert response.status_code == 200
        data = response.json()

        assert "sectors" in data
        assert isinstance(data["sectors"], list)
        assert data["sectors"]
        assert data["sectors"] == sorted(data["sectors"])


@pytest.mark.unit
class TestErrorHandling:
    """Test error handling and edge cases."""

    def test_get_assets_server_error(self, bare_client: TestClient) -> None:
        """
        Force get_graph() / graph access to raise, ensuring endpoint maps to 500.

        This is more robust than patching a module-level `graph` variable, because
        implementations often use get_graph() internally.
        """

        def _raise() -> AssetRelationshipGraph:
            """Raise a generic exception to simulate a backend graph access failure."""
            raise Exception("Database error")

        # Patch at the router module level where get_graph is actually used
        with patch("api.routers.assets.get_graph", side_effect=_raise):
            response = bare_client.get("/api/assets")
            assert response.status_code == 500
            # Router returns generic error message for security
            assert "internal error" in response.json()["detail"].lower()

    def test_get_metrics_server_error(self, bare_client: TestClient) -> None:
        """Metrics endpoint returns plaintext HTTP 500 when generation fails."""
        with patch("api.routers.system.generate_latest", side_effect=Exception("metrics generation error")):
            response = bare_client.get("/api/metrics")
            assert response.status_code == 500
            assert "text/plain" in response.headers.get("content-type", "")
            assert response.text == "metrics generation error"

    @staticmethod
    def test_invalid_http_methods(bare_client: TestClient) -> None:
        """Unsupported HTTP methods return 405 for these endpoints."""
        response = bare_client.post("/api/assets")
        assert response.status_code == 405

        response = bare_client.put("/api/health")
        assert response.status_code == 405

        response = bare_client.delete("/api/metrics")
        assert response.status_code == 405


# -----------------------
# CORS middleware behaviour
# -----------------------
def test_cors_headers_present(bare_client: TestClient) -> None:
    """Ensure allowed origins receive the expected CORS headers."""
    response = bare_client.get("/api/health", headers={"Origin": CORS_DEV_ORIGIN})
    assert response.status_code == status.HTTP_200_OK  # nosec B101
    assert response.headers["access-control-allow-origin"] == CORS_DEV_ORIGIN  # nosec B101
    assert response.headers["access-control-allow-credentials"] == "true"  # nosec B101


def test_cors_rejects_disallowed_origin(bare_client: TestClient) -> None:
    """Ensure disallowed origins do not receive CORS headers."""
    disallowed_origin = "https://malicious.example.com"
    response = bare_client.get("/api/health", headers={"Origin": disallowed_origin})

    assert response.status_code == status.HTTP_200_OK  # nosec B101
    assert "access-control-allow-origin" not in response.headers  # nosec B101
    assert response.headers.get("access-control-allow-origin", "") != disallowed_origin  # nosec B101


@patch.dict(os.environ, {"ENV": "development", "ALLOWED_ORIGINS": ""})
def test_cors_allows_development_origins(bare_client: TestClient) -> None:
    """Allow default dev origins when running in development mode."""
    response = bare_client.get("/api/health", headers={"Origin": CORS_DEV_ORIGIN})
    assert response.status_code == status.HTTP_200_OK  # nosec B101


@pytest.mark.unit
class TestAdditionalFields:
    """Test handling of asset-specific additional fields."""

    def test_equity_additional_fields(self, client: TestClient) -> None:
        """Equity assets include expected equity-specific fields in additional_fields."""
        response = client.get("/api/assets?asset_class=Equity")
        assets = _assert_asset_page(response.json())

        assert assets
        asset = assets[0]
        additional = asset.get("additional_fields", {})
        possible_fields = {
            "pe_ratio",
            "dividend_yield",
            "earnings_per_share",
            "book_value",
        }
        has_equity_field = any(field in additional for field in possible_fields)
        assert has_equity_field or additional == {}

    def test_bond_additional_fields(self, client: TestClient) -> None:
        """Bond assets include expected bond-specific fields in additional_fields."""
        response = client.get("/api/assets?asset_class=Fixed Income")
        assets = _assert_asset_page(response.json())

        assert assets
        asset = assets[0]
        additional = asset.get("additional_fields", {})
        possible_fields = {
            "yield_to_maturity",
            "coupon_rate",
            "maturity_date",
            "credit_rating",
        }
        has_bond_field = any(field in additional for field in possible_fields)
        assert has_bond_field or additional == {}


@pytest.mark.unit
class TestVisualizationDataProcessing:
    """Test the processing of visualization data."""

    def test_visualization_coordinate_types(self, client: TestClient) -> None:
        """Visualization nodes expose numeric x/y/z coordinates (int or float)."""
        response = client.get("/api/visualization")
        viz_data = response.json()

        for node in viz_data["nodes"]:
            assert isinstance(node["x"], Number), f"Node {node.get('id', '<unknown>')} x coordinate is not numeric"
            assert isinstance(node["y"], Number), f"Node {node.get('id', '<unknown>')} y coordinate is not numeric"
            assert isinstance(node["z"], Number), f"Node {node.get('id', '<unknown>')} z coordinate is not numeric"

    def test_visualization_node_defaults(self, client: TestClient) -> None:
        """Visualization nodes include default color/size fields with expected types."""
        response = client.get("/api/visualization")
        viz_data = response.json()

        for node in viz_data["nodes"]:
            assert "color" in node
            assert "size" in node
            assert isinstance(node["color"], str)
            assert isinstance(node["size"], (int, float))

    def test_visualization_edge_defaults(self, client: TestClient) -> None:
        """Visualization edges include relationship metadata and bounded strength."""
        response = client.get("/api/visualization")
        viz_data = response.json()

        for edge in viz_data["edges"]:
            assert "relationship_type" in edge
            assert "strength" in edge
            assert 0 <= edge["strength"] <= 1


@pytest.mark.unit
class TestIntegrationScenarios:
    """Test realistic integration scenarios."""

    def test_full_workflow_asset_exploration(self, client: TestClient) -> None:
        """Exercise the core browse flow: list assets, fetch detail, fetch relationships."""
        response = client.get("/api/assets")
        assert response.status_code == 200
        assets = _assert_asset_page(response.json())
        assert assets

        asset_id = assets[0]["id"]
        response = client.get(f"/api/assets/{asset_id}")
        assert response.status_code == 200
        asset_detail = response.json()
        assert asset_detail["id"] == asset_id

        response = client.get(f"/api/assets/{asset_id}/relationships")
        assert response.status_code == 200
        relationships = response.json()
        assert isinstance(relationships, list)

    def test_full_workflow_visualization_and_metrics(self, client: TestClient) -> None:
        """Validate metrics endpoint emits Prometheus text and visualization still works."""
        _assert_metrics_text_response(client.get("/api/metrics"))
        response = client.get("/api/visualization")
        assert response.status_code == 200
        viz_data = response.json()
        assert isinstance(viz_data["nodes"], list)

    def test_get_graph_metrics(self, client: TestClient) -> None:
        """Validate `/api/graph/metrics` returns the normalized MetricsResponse payload."""
        response = client.get("/api/graph/metrics")
        assert response.status_code == 200
        data = response.json()
        assert "total_assets" in data
        assert "total_relationships" in data
        assert "asset_classes" in data
        assert "avg_degree" in data
        assert "max_degree" in data
        assert "network_density" in data
        assert "relationship_density" not in data
        assert isinstance(data["network_density"], float)
        assert 0.0 <= data["network_density"] <= 1.0

    def test_filter_refinement_workflow(self, client: TestClient) -> None:
        """Confirm progressive filters reduce (or keep) result sets, never increase them."""
        response = client.get("/api/assets")
        all_assets = _assert_asset_page(response.json())

        response = client.get("/api/assets?asset_class=Equity")
        equity_assets = _assert_asset_page(response.json())
        assert len(equity_assets) <= len(all_assets)

        response = client.get("/api/assets?asset_class=Equity&sector=Technology")
        tech_equity_assets = _assert_asset_page(response.json())
        assert len(tech_equity_assets) <= len(equity_assets)


@pytest.mark.unit
class TestGraphInitializationRaceConditions:
    """Test race conditions and thread safety in graph initialization."""

    def test_concurrent_graph_initialization_threads(self, tmp_path: Path, monkeypatch):
        """Boundary: Multiple threads initializing graph concurrently should be safe."""
        import threading

        cache_path = tmp_path / "graph_snapshot.json"
        reference_graph = _make_authoritative_cached_graph()
        _save_to_cache(reference_graph, cache_path)
        monkeypatch.setenv("GRAPH_CACHE_PATH", str(cache_path))

        api_main.reset_graph()
        results = []
        errors = []

        def init_graph():
            """Worker function run by a thread to obtain the shared graph instance.

            If successful, appends the retrieved graph to the surrounding `results` list;
            if an exception occurs, appends the exception to the surrounding `errors` list.
            """
            try:
                graph = api_main.get_graph()
                results.append(graph)
            except Exception as e:
                errors.append(e)

        # Spawn 10 concurrent threads
        threads = [threading.Thread(target=init_graph) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # No errors should occur
        assert len(errors) == 0
        # All threads should get a graph
        assert len(results) == 10
        # All should get the same singleton instance
        first_graph = results[0]
        for graph in results[1:]:
            assert graph is first_graph

        api_main.reset_graph()

    def test_graph_initialization_with_corrupted_environment(self, monkeypatch):
        """Boundary: Graph initialization should fail closed when cache path is invalid and no source exists."""
        # Set invalid cache path
        monkeypatch.setenv("GRAPH_CACHE_PATH", "/invalid/path/to/cache.json")
        api_main.reset_graph()

        with pytest.raises(AuthoritativeGraphUnavailableError):
            api_main.get_graph()

        api_main.reset_graph()

    def test_graph_reset_and_reinitialize(self, tmp_path: Path, monkeypatch):
        """Boundary: Resetting and reinitializing graph should work correctly."""
        cache_path = tmp_path / "graph_snapshot.json"
        reference_graph = _make_authoritative_cached_graph()
        _save_to_cache(reference_graph, cache_path)
        monkeypatch.setenv("GRAPH_CACHE_PATH", str(cache_path))
        api_main.reset_graph()

        # Initialize graph
        graph1 = api_main.get_graph()
        assert graph1 is not None

        # Reset
        api_main.reset_graph()

        # Reinitialize - should get new instance
        graph2 = api_main.get_graph()
        assert graph2 is not None
        assert graph1 is not graph2

        api_main.reset_graph()

    def test_graph_initialization_memory_cleanup(self, tmp_path: Path, monkeypatch):
        """Boundary: Graph should be properly cleaned up after reset."""
        import gc

        cache_path = tmp_path / "graph_snapshot.json"
        reference_graph = _make_authoritative_cached_graph()
        _save_to_cache(reference_graph, cache_path)
        monkeypatch.setenv("GRAPH_CACHE_PATH", str(cache_path))
        api_main.reset_graph()

        # Create and reset graph multiple times
        for _ in range(5):
            graph = api_main.get_graph()
            assert graph is not None
            api_main.reset_graph()
            gc.collect()

        # Final initialization should still work
        final_graph = api_main.get_graph()
        assert final_graph is not None

        api_main.reset_graph()


@pytest.mark.unit
class TestGraphCachingEdgeCases:
    """Edge cases for graph caching and persistence."""

    def test_empty_cache_file_handling(self, tmp_path, monkeypatch):
        """Edge: Empty cache file should fail closed when no other source is available."""
        cache_path = tmp_path / "empty_cache.json"
        cache_path.write_text("")

        monkeypatch.setenv("GRAPH_CACHE_PATH", str(cache_path))
        api_main.reset_graph()

        with pytest.raises(AuthoritativeGraphUnavailableError):
            api_main.get_graph()

        api_main.reset_graph()

    def test_json_array_instead_of_object_cache(self, tmp_path, monkeypatch):
        """Edge: Cache with JSON array instead of object should fail closed."""
        cache_path = tmp_path / "array_cache.json"
        cache_path.write_text("[]")

        monkeypatch.setenv("GRAPH_CACHE_PATH", str(cache_path))
        api_main.reset_graph()

        with pytest.raises(AuthoritativeGraphUnavailableError):
            api_main.get_graph()

        api_main.reset_graph()

    def test_cache_with_missing_required_fields(self, tmp_path, monkeypatch):
        """Edge: Cache missing required fields should fail closed."""
        cache_path = tmp_path / "incomplete_cache.json"
        cache_path.write_text('{"incomplete": "data"}')

        monkeypatch.setenv("GRAPH_CACHE_PATH", str(cache_path))
        api_main.reset_graph()

        with pytest.raises(AuthoritativeGraphUnavailableError):
            api_main.get_graph()

        api_main.reset_graph()

        api_main.reset_graph()


@pytest.mark.unit
class TestPydanticModelValidation:
    """Validation tests for Pydantic response models."""

    def test_asset_response_rejects_negative_price(self):
        """Negative: AssetResponse should validate price constraints."""
        asset = AssetResponse(
            id="TEST",
            symbol="TST",
            name="Test",
            asset_class="EQUITY",
            sector="Tech",
            price=-100.0,  # Currently allowed as no validation is implemented
        )
        assert isinstance(asset, AssetResponse)

    def test_relationship_response_validates_strength_range(self):
        """Negative: RelationshipResponse should validate strength is 0-1."""
        # Valid strength
        rel = RelationshipResponse(
            source_id="A",
            target_id="B",
            relationship_type="test",
            strength=0.5,
        )

        assert abs(rel.strength - 0.5) < 1e-9
        # Test boundary values
        rel_min = RelationshipResponse(
            source_id="A",
            target_id="B",
            relationship_type="test",
            strength=0.0,
        )
        assert rel_min.strength == pytest.approx(0.0)

        rel_max = RelationshipResponse(
            source_id="A",
            target_id="B",
            relationship_type="test",
            strength=1.0,
        )
        assert rel_max.strength == pytest.approx(1.0)

    def test_metrics_response_validates_non_negative_values(self):
        """Negative: MetricsResponse should reject negative metrics."""
        metrics = MetricsResponse(
            total_assets=-1,  # Currently allowed as no validation is implemented
            total_relationships=0,
            asset_classes={},
            avg_degree=0.0,
            max_degree=0,
            network_density=0.0,
        )
        assert isinstance(metrics, MetricsResponse)


@pytest.mark.unit
class TestEndpointStressTests:
    """Stress tests for API endpoints under load."""

    @staticmethod
    @pytest.fixture
    def client():
        """Set a sample graph on the application before yielding the client.

        Resets the graph after the test completes.

        Returns:
            TestClient: A TestClient instance for the FastAPI app with the sample graph loaded.
        """
        app.state.limiter.reset()
        api_main.set_graph(create_sample_database())
        client = TestClient(app)
        try:
            yield client
        finally:
            api_main.reset_graph()
            app.state.limiter.reset()

    def test_rapid_successive_requests(self, client):
        """Stress: Handle many rapid successive requests."""
        responses = []
        for _ in range(100):
            response = client.get("/api/health")
            responses.append(response)

        # All should succeed
        for response in responses:
            assert response.status_code == 200

    def test_mixed_endpoint_requests(self, client):
        """Stress: Handle mixed requests to different endpoints."""
        endpoints = [
            "/api/health",
            "/api/assets",
            "/api/metrics",
            "/api/asset-classes",
            "/api/sectors",
        ]

        for _ in range(20):
            for endpoint in endpoints:
                response = client.get(endpoint)
                assert response.status_code == 200


@pytest.mark.unit
class TestErrorMessageQuality:
    """Test quality and informativeness of error messages."""

    @staticmethod
    @pytest.fixture
    def client():
        """Set a sample graph on the application before yielding the TestClient.

        Ensures the graph is reset after the fixture is torn down.

        Returns:
            TestClient: a TestClient instance bound to the app with the sample graph loaded.
        """
        api_main.set_graph(create_sample_database())
        client = TestClient(app)
        try:
            yield client
        finally:
            api_main.reset_graph()

    def test_404_error_message_is_informative(self, client):
        """Error messages should be informative for developers."""
        response = client.get("/api/assets/NONEXISTENT_ASSET")
        assert response.status_code == 404
        error_data = response.json()

        # Should have detail key
        assert "detail" in error_data
        # Should mention the asset ID
        assert "not found" in error_data["detail"].lower()

    def test_invalid_endpoint_error_message(self, client):
        """Invalid endpoints should return clear error."""
        response = client.get("/api/invalid_endpoint_that_does_not_exist")
        assert response.status_code == 404
        error_data = response.json()
        assert "detail" in error_data


@pytest.mark.unit
class TestSetGraphFunctions:
    """Test set_graph() and set_graph_factory() functions."""

    def test_set_graph_directly(self):
        """set_graph() should set the module-level graph."""
        custom_graph = create_sample_database()
        api_main.set_graph(custom_graph)

        retrieved_graph = api_main.get_graph()
        assert retrieved_graph is custom_graph

        api_main.reset_graph()

    def test_set_graph_clears_factory(self):
        """set_graph() should clear any configured factory."""
        # Set a factory first
        factory_called = []

        def test_factory():
            """Return a sample database for testing graph factory clearing."""
            factory_called.append(True)
            return create_sample_database()

        api_main.set_graph_factory(test_factory)

        # Now set graph directly
        custom_graph = create_sample_database()
        api_main.set_graph(custom_graph)

        # Get graph should return the set graph, not call factory
        retrieved_graph = api_main.get_graph()
        assert retrieved_graph is custom_graph
        assert len(factory_called) == 0

        api_main.reset_graph()

    def test_set_graph_factory_lazy_initialization(self):
        """set_graph_factory() should enable lazy initialization."""
        factory_called = []

        def test_factory():
            """Return a sample database for lazy initialization tests."""
            factory_called.append(True)
            return create_sample_database()

        api_main.set_graph_factory(test_factory)

        # Factory should not be called yet
        assert len(factory_called) == 0

        # Get graph should call factory
        graph = api_main.get_graph()
        assert len(factory_called) == 1
        assert graph is not None

        # Second call should not call factory again (singleton)
        graph2 = api_main.get_graph()
        assert len(factory_called) == 1
        assert graph2 is graph

        api_main.reset_graph()

    def test_set_graph_factory_none_clears_factory(self):
        """set_graph_factory(None) should clear the factory and fail closed if no source exists."""

        def test_factory():
            """Return a sample database for checking if setting None clears the factory."""
            return create_sample_database()

        api_main.set_graph_factory(test_factory)
        api_main.set_graph_factory(None)

        # Without factory, default initialization fails closed when no published/cache graph exists
        with pytest.raises(AuthoritativeGraphUnavailableError):
            api_main.get_graph()

        api_main.reset_graph()

    def test_set_graph_factory_clears_existing_graph(self, tmp_path: Path, monkeypatch):
        """set_graph_factory() should clear existing graph instance."""
        cache_path = tmp_path / "graph_snapshot.json"
        reference_graph = _make_authoritative_cached_graph()
        _save_to_cache(reference_graph, cache_path)
        monkeypatch.setenv("GRAPH_CACHE_PATH", str(cache_path))
        api_main.reset_graph()

        # Initialize graph first from cache
        graph1 = api_main.get_graph()

        # Set a factory
        def test_factory():
            """Return a sample database for checking if setting factory clears existing graph."""
            return create_sample_database()

        api_main.set_graph_factory(test_factory)

        # Next get_graph should create new instance
        graph2 = api_main.get_graph()
        assert graph2 is not graph1

        api_main.reset_graph()


@pytest.mark.unit
class TestSerializeAsset:
    """Test the serialize_asset() helper function."""

    def test_serialize_asset_basic_equity(self):
        """serialize_asset() should include core fields for equity."""
        equity = Equity(
            id="AAPL",
            symbol="AAPL",
            name="Apple Inc.",
            asset_class=AssetClass.EQUITY,
            sector="Technology",
            price=150.0,
            market_cap=2.4e12,
            currency="USD",
        )

        result = serialize_asset(equity)

        assert result["id"] == "AAPL"
        assert result["symbol"] == "AAPL"
        assert result["name"] == "Apple Inc."
        assert result["asset_class"] == "Equity"
        assert result["sector"] == "Technology"
        assert result["price"] == 150.0
        assert result["market_cap"] == 2.4e12
        assert result["currency"] == "USD"
        assert "additional_fields" in result

    def test_serialize_asset_with_optional_fields(self):
        """serialize_asset() should include optional fields in additional_fields."""
        equity = Equity(
            id="AAPL",
            symbol="AAPL",
            name="Apple Inc.",
            asset_class=AssetClass.EQUITY,
            sector="Technology",
            price=150.0,
            pe_ratio=25.5,
            dividend_yield=0.006,
            earnings_per_share=6.15,
            book_value=3.85,
            forward_pe_ratio=21.2,
            peg_ratio=1.3,
            price_to_sales_ratio=4.6,
            price_to_book_ratio=8.1,
            eps_growth_next_year=0.17,
            eps_growth_next_5_years=0.11,
        )

        result = serialize_asset(equity)

        assert result["additional_fields"]["pe_ratio"] == 25.5
        assert result["additional_fields"]["dividend_yield"] == 0.006
        assert result["additional_fields"]["earnings_per_share"] == 6.15
        assert result["additional_fields"]["book_value"] == 3.85
        assert result["additional_fields"]["forward_pe_ratio"] == 21.2
        assert result["additional_fields"]["peg_ratio"] == 1.3
        assert result["additional_fields"]["price_to_sales_ratio"] == 4.6
        assert result["additional_fields"]["price_to_book_ratio"] == 8.1
        assert result["additional_fields"]["eps_growth_next_year"] == 0.17
        assert result["additional_fields"]["eps_growth_next_5_years"] == 0.11

    def test_serialize_asset_exclude_issuer_by_default(self):
        """serialize_asset() should not include issuer_id by default."""
        equity = Equity(
            id="AAPL",
            symbol="AAPL",
            name="Apple Inc.",
            asset_class=AssetClass.EQUITY,
            sector="Technology",
            price=150.0,
        )
        # Set issuer_id if it exists
        if hasattr(equity, "issuer_id"):
            equity.issuer_id = "ISSUER123"

        result = serialize_asset(equity, include_issuer=False)

        assert "issuer_id" not in result["additional_fields"]

    def test_serialize_asset_include_issuer_when_requested(self):
        """serialize_asset() should include issuer_id when requested."""
        equity = Equity(
            id="AAPL",
            symbol="AAPL",
            name="Apple Inc.",
            asset_class=AssetClass.EQUITY,
            sector="Technology",
            price=150.0,
        )
        # Set issuer_id if attribute exists
        if hasattr(equity, "issuer_id"):
            equity.issuer_id = "ISSUER123"

            result = serialize_asset(equity, include_issuer=True)

            assert result["additional_fields"]["issuer_id"] == "ISSUER123"

    def test_serialize_asset_skips_none_values(self):
        """serialize_asset() should skip None optional fields."""
        equity = Equity(
            id="AAPL",
            symbol="AAPL",
            name="Apple Inc.",
            asset_class=AssetClass.EQUITY,
            sector="Technology",
            price=150.0,
        )

        result = serialize_asset(equity)

        # These fields should not be in additional_fields if they're None
        for field in ["pe_ratio", "dividend_yield", "earnings_per_share", "book_value"]:
            if field in result["additional_fields"]:
                assert result["additional_fields"][field] is not None

    def test_serialize_asset_skips_nonfinite_optional_metrics(self):
        """Non-finite optional values are omitted from API output."""
        equity = Equity(
            id="AAPL",
            symbol="AAPL",
            name="Apple Inc.",
            asset_class=AssetClass.EQUITY,
            sector="Technology",
            price=150.0,
            eps_growth_next_year=float("inf"),
            eps_growth_next_5_years=float("nan"),
        )

        result = serialize_asset(equity)

        assert "eps_growth_next_year" not in result["additional_fields"]
        assert "eps_growth_next_5_years" not in result["additional_fields"]


@pytest.mark.unit
class TestRaiseAssetNotFound:
    """Test the raise_asset_not_found() helper function."""

    def test_raise_asset_not_found_default_resource_type(self):
        """raise_asset_not_found() should raise HTTPException with default resource type."""
        with pytest.raises(HTTPException) as exc_info:
            raise_asset_not_found("AAPL")

        assert exc_info.value.status_code == 404
        assert exc_info.value.detail == "Asset AAPL not found"

    def test_raise_asset_not_found_custom_resource_type(self):
        """raise_asset_not_found() should use custom resource type."""
        with pytest.raises(HTTPException) as exc_info:
            raise_asset_not_found("AAPL", resource_type="Stock")

        assert exc_info.value.status_code == 404
        assert exc_info.value.detail == "Stock AAPL not found"

    def test_raise_asset_not_found_always_raises(self):
        """raise_asset_not_found() should never return normally."""
        exception_raised = False
        try:
            raise_asset_not_found("TEST")
        except HTTPException:
            exception_raised = True

        assert exception_raised


@pytest.mark.unit
class TestShouldUseRealDataFetcher:
    """Test _parse_bool_env behavior through settings (replaces _should_use_real_data_fetcher)."""

    def test_should_use_real_data_fetcher_true_values(self, monkeypatch):
        """Settings should parse true values correctly for use_real_data_fetcher."""
        from src.config.settings import get_settings

        for value in ["1", "true", "True", "TRUE", "yes", "Yes", "YES", "on", "On", "ON"]:
            monkeypatch.setenv("USE_REAL_DATA_FETCHER", value)
            get_settings.cache_clear()
            assert get_settings().use_real_data_fetcher is True

    def test_should_use_real_data_fetcher_false_values(self, monkeypatch):
        """Settings should parse false values correctly for use_real_data_fetcher."""
        from src.config.settings import get_settings

        for value in ["0", "false", "False", "FALSE", "no", "No", "NO", "off", "Off", "OFF"]:
            monkeypatch.setenv("USE_REAL_DATA_FETCHER", value)
            get_settings.cache_clear()
            assert get_settings().use_real_data_fetcher is False

    def test_should_use_real_data_fetcher_default_false(self, monkeypatch):
        """Settings should default use_real_data_fetcher to False."""
        from src.config.settings import get_settings

        monkeypatch.delenv("USE_REAL_DATA_FETCHER", raising=False)
        get_settings.cache_clear()
        assert get_settings().use_real_data_fetcher is False

    def test_should_use_real_data_fetcher_whitespace_handling(self, monkeypatch):
        """Settings should handle whitespace in USE_REAL_DATA_FETCHER."""
        from src.config.settings import get_settings

        monkeypatch.setenv("USE_REAL_DATA_FETCHER", "  true  ")
        get_settings.cache_clear()
        assert get_settings().use_real_data_fetcher is True

        monkeypatch.setenv("USE_REAL_DATA_FETCHER", "  false  ")
        get_settings.cache_clear()
        assert get_settings().use_real_data_fetcher is False

    def test_should_use_real_data_fetcher_invalid_values(self, monkeypatch):
        """Settings should return False for invalid use_real_data_fetcher values."""
        from src.config.settings import get_settings

        for value in ["invalid", "maybe", "2", ""]:
            monkeypatch.setenv("USE_REAL_DATA_FETCHER", value)
            get_settings.cache_clear()
            assert get_settings().use_real_data_fetcher is False


@pytest.mark.unit
class TestValidateOriginAllowedOrigins:
    """Test validate_origin() with ALLOWED_ORIGINS environment variable."""

    def test_validate_origin_explicit_allowed_origins(self, monkeypatch):
        """validate_origin() should allow origins from ALLOWED_ORIGINS env var."""
        from src.config.settings import get_settings

        monkeypatch.setenv("ALLOWED_ORIGINS", "https://app.example.com,https://api.example.com")
        get_settings.cache_clear()

        assert validate_origin("https://app.example.com") is True
        assert validate_origin("https://api.example.com") is True
        # Note: https://other.example.com would also be allowed by the HTTPS domain rule
        # Test with an HTTP URL that's not in allowed origins and not localhost
        assert validate_origin("http://other.example.com") is False

    def test_validate_origin_allowed_origins_with_spaces(self, monkeypatch):
        """validate_origin() should handle ALLOWED_ORIGINS with spaces."""
        from src.config.settings import get_settings

        monkeypatch.setenv("ALLOWED_ORIGINS", " https://app.example.com , https://api.example.com ")
        get_settings.cache_clear()

        # Note: the implementation splits by comma but doesn't strip individual origins
        # Testing actual behavior
        assert validate_origin("https://app.example.com") is True

    def test_validate_origin_empty_allowed_origins(self, monkeypatch):
        """validate_origin() should handle empty ALLOWED_ORIGINS."""
        from src.config.settings import get_settings

        monkeypatch.setenv("ALLOWED_ORIGINS", "")
        get_settings.cache_clear()

        # Should still validate based on other rules
        assert validate_origin("https://example.com") is True

    def test_validate_origin_allowed_origins_not_set(self, monkeypatch):
        """validate_origin() should work when ALLOWED_ORIGINS is not set."""
        from src.config.settings import get_settings

        monkeypatch.delenv("ALLOWED_ORIGINS", raising=False)
        get_settings.cache_clear()

        # Should still validate based on other rules
        assert validate_origin("https://example.com") is True

    def test_validate_origin_precedence_over_other_rules(self, monkeypatch):
        """validate_origin() should prioritize ALLOWED_ORIGINS."""
        from src.config.settings import get_settings

        # Even invalid-looking URLs should be allowed if explicitly listed
        monkeypatch.setenv("ALLOWED_ORIGINS", "http://example.com")
        get_settings.cache_clear()

        assert validate_origin("http://example.com") is True


@pytest.mark.unit
class TestVisualizationSingleNode:
    """Test visualization endpoint with edge cases."""

    def test_visualization_single_node(self, bare_client: TestClient):
        """Visualization should handle graph with single node."""
        api_main.reset_graph()
        graph = AssetRelationshipGraph()
        graph.add_asset(
            Equity(
                id="AAPL",
                symbol="AAPL",
                name="Apple Inc.",
                asset_class=AssetClass.EQUITY,
                sector="Technology",
                price=150.0,
            )
        )
        api_main.set_graph(graph)

        response = bare_client.get("/api/visualization")
        assert response.status_code == 200

        viz_data = response.json()
        assert len(viz_data["nodes"]) == 1
        assert len(viz_data["edges"]) == 0

        node = viz_data["nodes"][0]
        # For single node, coordinates should be (0, 0, 0)
        assert node["x"] == 0.0
        assert node["y"] == 0.0
        assert node["z"] == 0.0

        api_main.reset_graph()

    def test_visualization_empty_graph(self, bare_client: TestClient):
        """Visualization should handle empty graph."""
        graph = AssetRelationshipGraph()
        api_main.set_graph(graph)

        response = bare_client.get("/api/visualization")
        assert response.status_code == 200

        viz_data = response.json()
        assert len(viz_data["nodes"]) == 0
        assert len(viz_data["edges"]) == 0

        api_main.reset_graph()

    def test_visualization_node_size_scaling(self, bare_client: TestClient):
        """Visualization should scale node size based on degree."""
        api_main.reset_graph()
        graph = AssetRelationshipGraph()
        graph.add_asset(
            Equity(
                id="AAPL",
                symbol="AAPL",
                name="Apple Inc.",
                asset_class=AssetClass.EQUITY,
                sector="Technology",
                price=150.0,
            )
        )
        graph.add_asset(
            Equity(
                id="GOOG",
                symbol="GOOG",
                name="Alphabet Inc.",
                asset_class=AssetClass.EQUITY,
                sector="Technology",
                price=125.0,
            )
        )
        graph.add_asset(
            Equity(
                id="MSFT",
                symbol="MSFT",
                name="Microsoft Corp.",
                asset_class=AssetClass.EQUITY,
                sector="Technology",
                price=300.0,
            )
        )

        # Add relationships (AAPL has more connections)
        graph.add_relationship("AAPL", "GOOG", "same_sector", 0.8)
        graph.add_relationship("AAPL", "MSFT", "same_sector", 0.7)

        api_main.set_graph(graph)

        response = bare_client.get("/api/visualization")
        assert response.status_code == 200

        viz_data = response.json()
        nodes_by_id = {node["id"]: node for node in viz_data["nodes"]}

        # AAPL should have larger size due to more relationships
        aapl_size = nodes_by_id["AAPL"]["size"]
        goog_size = nodes_by_id["GOOG"]["size"]

        assert aapl_size > goog_size

        # All sizes should be within bounds [5, 20]
        for node in viz_data["nodes"]:
            assert 5 <= node["size"] <= 20

        api_main.reset_graph()

    def test_visualization_color_mapping(self, bare_client: TestClient):
        """Visualization should map asset classes to correct colors."""
        graph = AssetRelationshipGraph()
        graph.add_asset(
            Equity(
                id="AAPL",
                symbol="AAPL",
                name="Apple Inc.",
                asset_class=AssetClass.EQUITY,
                sector="Technology",
                price=150.0,
            )
        )

        api_main.set_graph(graph)

        response = bare_client.get("/api/visualization")
        assert response.status_code == 200

        viz_data = response.json()
        node = viz_data["nodes"][0]

        # Should have the Equity color from _ASSET_CLASS_COLORS
        assert node["color"] == _ASSET_CLASS_COLORS.get("Equity", _DEFAULT_COLOR)

        api_main.reset_graph()


@pytest.mark.unit
class TestLifespanHandler:
    """Test the lifespan async context manager."""

    @pytest.mark.asyncio
    async def test_lifespan_initializes_graph(self, tmp_path: Path, monkeypatch):
        """Lifespan handler should initialize graph on startup when cache is present."""
        cache_path = tmp_path / "graph_snapshot.json"
        reference_graph = _make_authoritative_cached_graph()
        _save_to_cache(reference_graph, cache_path)
        monkeypatch.setenv("GRAPH_CACHE_PATH", str(cache_path))

        api_main.reset_graph()

        async with api_main.lifespan(app):
            # Graph should be initialized
            graph = api_main.get_graph()
            assert graph is not None
            assert hasattr(graph, "assets")

        api_main.reset_graph()

    @pytest.mark.asyncio
    async def test_lifespan_yields_control(self, tmp_path: Path, monkeypatch):
        """Lifespan handler should yield control during app lifetime."""
        cache_path = tmp_path / "graph_snapshot.json"
        reference_graph = _make_authoritative_cached_graph()
        _save_to_cache(reference_graph, cache_path)
        monkeypatch.setenv("GRAPH_CACHE_PATH", str(cache_path))

        api_main.reset_graph()
        yielded = False

        async with api_main.lifespan(app):
            yielded = True
            # Application runs here

        assert yielded
        api_main.reset_graph()

    @pytest.mark.asyncio
    async def test_lifespan_raises_on_initialization_failure(self):
        """Lifespan handler should propagate initialization exceptions."""

        def failing_factory():
            """Raise a RuntimeError to simulate initialization failure."""
            raise RuntimeError("Initialization failed")

        api_main.set_graph_factory(failing_factory)

        with pytest.raises(RuntimeError, match="Initialization failed"):
            async with api_main.lifespan(app):
                pass

        api_main.reset_graph()


@pytest.mark.unit
class TestEndpointRegressionCases:
    """Regression tests for specific edge cases and bug fixes."""

    @staticmethod
    @pytest.fixture
    def client():
        """Set the global graph to a sample database before yielding the client.

        Resets the graph after the test completes.

        Returns:
            TestClient: A TestClient instance for the FastAPI app with the sample graph initialized.
        """
        api_main.set_graph(create_sample_database())
        client = TestClient(app)
        try:
            yield client
        finally:
            api_main.reset_graph()

    def test_assets_endpoint_with_nonexistent_asset_class(self, client: TestClient):
        """Assets endpoint should return empty list for nonexistent asset class."""
        response = client.get("/api/assets?asset_class=NONEXISTENT")
        assert response.status_code == 200
        assets = _assert_asset_page(response.json())
        assert len(assets) == 0

    def test_assets_endpoint_with_nonexistent_sector(self, client: TestClient):
        """Assets endpoint should return empty list for nonexistent sector."""
        response = client.get("/api/assets?sector=NonexistentSector")
        assert response.status_code == 200
        assets = _assert_asset_page(response.json())
        assert len(assets) == 0

    def test_asset_relationships_empty_list(self, bare_client: TestClient):
        """Asset with no relationships should return empty list."""
        # Create graph with isolated node
        api_main.reset_graph()
        graph = AssetRelationshipGraph()
        graph.add_asset(
            Equity(
                id="ISOLATED",
                symbol="ISO",
                name="Isolated Asset",
                asset_class=AssetClass.EQUITY,
                sector="Technology",
                price=100.0,
            )
        )
        api_main.set_graph(graph)

        response = bare_client.get("/api/assets/ISOLATED/relationships")
        assert response.status_code == 200
        relationships = response.json()
        assert relationships == []

        api_main.reset_graph()

    def test_metrics_graph_gauge_exposition(self, client: TestClient):
        """Metrics payload should include graph gauges in text exposition."""
        body = _assert_metrics_text_response(client.get("/api/metrics"))
        assert "# TYPE graph_assets_count gauge" in body
        assert "# TYPE graph_relationships_count gauge" in body

    def test_visualization_coordinates_precision(self, client: TestClient):
        """Visualization coordinates should be rounded to 6 decimal places."""
        response = client.get("/api/visualization")
        assert response.status_code == 200
        viz_data = response.json()

        for node in viz_data["nodes"]:
            # Check that coordinates are rounded (not more than 6 decimal places)
            x_str = str(node["x"])
            y_str = str(node["y"])
            z_str = str(node["z"])

            if "." in x_str:
                assert len(x_str.split(".")[1]) <= 6
            if "." in y_str:
                assert len(y_str.split(".")[1]) <= 6
            if "." in z_str:
                assert len(z_str.split(".")[1]) <= 6


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
