"""Unit tests for graph lifecycle provider persistence helpers."""

from __future__ import annotations

import threading
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import api.graph_lifecycle_providers as providers
from src.config.settings import Settings, get_settings, load_settings
from src.logic.asset_graph import AssetRelationshipGraph

pytestmark = pytest.mark.unit


def test_get_graph_lifecycle_settings_maps_rebuild_lock_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify that GraphLifecycleSettings mirrors rebuild_lock_ttl_seconds from base Settings."""
    base_settings = Settings(rebuild_lock_ttl_seconds=450)

    monkeypatch.setattr(providers, "get_settings", lambda: base_settings)
    lifecycle_settings = providers.get_graph_lifecycle_settings()

    assert lifecycle_settings.rebuild_lock_ttl_seconds == base_settings.rebuild_lock_ttl_seconds


def test_get_graph_lifecycle_settings_maps_rebuild_lock_ttl_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default rebuild_lock_ttl_seconds should propagate unchanged through the lifecycle boundary."""
    base_settings = Settings()

    monkeypatch.setattr(providers, "get_settings", lambda: base_settings)
    lifecycle_settings = providers.get_graph_lifecycle_settings()

    assert lifecycle_settings.rebuild_lock_ttl_seconds == base_settings.rebuild_lock_ttl_seconds
    assert lifecycle_settings.rebuild_lock_ttl_seconds == 300


def test_graph_lifecycle_settings_is_frozen() -> None:
    """Verify that GraphLifecycleSettings remains an immutable configuration boundary."""
    lifecycle_settings = providers.GraphLifecycleSettings(rebuild_lock_ttl_seconds=120)

    with pytest.raises(FrozenInstanceError):
        lifecycle_settings.rebuild_lock_ttl_seconds = 999  # type: ignore[misc]


def test_get_graph_lifecycle_settings_propagates_ttl_from_loaded_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify that get_graph_lifecycle_settings propagates the TTL from the loaded settings."""
    monkeypatch.setenv("REBUILD_LOCK_TTL_SECONDS", "600")
    get_settings.cache_clear()
    providers.clear_graph_lifecycle_settings_cache()
    base_settings = load_settings()
    lifecycle_settings = providers.get_graph_lifecycle_settings()
    assert base_settings.rebuild_lock_ttl_seconds == 600
    assert lifecycle_settings.rebuild_lock_ttl_seconds == base_settings.rebuild_lock_ttl_seconds


def test_resolve_hosted_graph_database_url_prefers_explicit_asset_graph_url() -> None:
    """Explicit graph persistence should override any shared hosted fallback."""
    settings = providers.GraphLifecycleSettings(
        asset_graph_database_url="postgresql://graph",
        database_url="postgresql://app",
        env=providers.DeploymentEnvironment.PREVIEW,
    )

    assert providers.resolve_hosted_graph_database_url(settings) == "postgresql://graph"


def test_resolve_hosted_graph_database_url_uses_shared_hosted_database_fallback() -> None:
    """Preview/staging deployments may fall back to the shared hosted database boundary."""
    settings = providers.GraphLifecycleSettings(
        asset_graph_database_url=None,
        database_url="postgresql://shared",
        env=providers.DeploymentEnvironment.PREVIEW,
    )

    assert providers.resolve_hosted_graph_database_url(settings) == "postgresql://shared"


@pytest.mark.parametrize(
    ("vercel_env", "expected_url"),
    [
        (providers.DeploymentEnvironment.PREVIEW, "postgresql://shared"),
        (None, None),
    ],
    ids=["vercel-preview", "no-hosted-marker"],
)
def test_resolve_hosted_graph_database_url_honors_vercel_environment(
    vercel_env: providers.DeploymentEnvironment | None,
    expected_url: str | None,
) -> None:
    """Vercel deployments should fall back only when the hosted env marker is present."""
    settings = providers.GraphLifecycleSettings(
        asset_graph_database_url=None,
        database_url="postgresql://shared",
        env=providers.DeploymentEnvironment.DEVELOPMENT,
        vercel_env=vercel_env,
    )

    assert providers.resolve_hosted_graph_database_url(settings) == expected_url


def test_resolve_hosted_graph_database_url_supports_legacy_settings_objects() -> None:
    """Legacy settings objects should keep the old database_url compatibility seam."""

    class LegacySettings:
        """Mock settings object representing legacy configuration."""

        database_url = "postgresql://legacy"
        vercel_env = providers.DeploymentEnvironment.PREVIEW

    assert providers.resolve_hosted_graph_database_url(LegacySettings()) == "postgresql://legacy"


def test_save_graph_with_session_runs_pre_commit_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pre-commit check should execute before committing graph persistence."""
    session = MagicMock()
    pre_commit_check = MagicMock()
    graph = AssetRelationshipGraph()

    monkeypatch.setattr(providers.AssetGraphRepository, "save_graph", lambda self, _graph: None)

    providers._save_graph_with_session(
        session, graph, pre_commit_check=pre_commit_check
    )  # pylint: disable=protected-access

    pre_commit_check.assert_called_once_with()
    session.commit.assert_called_once_with()


def test_save_graph_with_session_rolls_back_when_pre_commit_check_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-commit check failure should roll back and raise GraphPersistenceSaveError."""
    session = MagicMock()
    graph = AssetRelationshipGraph()

    monkeypatch.setattr(providers.AssetGraphRepository, "save_graph", lambda self, _graph: None)

    def fail_pre_commit() -> None:
        """Raise a RuntimeError to simulate a pre-commit check failure."""
        raise RuntimeError("lost lock")

    with pytest.raises(RuntimeError):
        providers._save_graph_with_session(
            session, graph, pre_commit_check=fail_pre_commit
        )  # pylint: disable=protected-access

    session.rollback.assert_called_once_with()
    session.commit.assert_not_called()


def test_build_rebuild_graph_fails_closed_when_no_source_available() -> None:
    """build_rebuild_graph must fail closed when neither cache nor real data is available."""
    settings = providers.GraphLifecycleSettings(
        graph_cache_path=None,
        use_real_data_fetcher=False,
    )

    with pytest.raises(
        providers.AuthoritativeGraphUnavailableError,
        match="No valid rebuild source available.",
    ):
        providers.build_rebuild_graph(settings)


def test_build_rebuild_graph_uses_cache_when_available(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_rebuild_graph must load cache when configured cache path exists."""
    cache_file = tmp_path / "cache.json"
    cache_file.write_text("{}", encoding="utf-8")
    expected_graph = AssetRelationshipGraph()

    monkeypatch.setattr(
        providers,
        "load_graph_from_cache_path",
        lambda path, enable_network, cancel_event=None: (expected_graph, "cache"),
    )

    settings = providers.GraphLifecycleSettings(
        graph_cache_path=str(cache_file),
        use_real_data_fetcher=False,
    )
    graph, source = providers.build_rebuild_graph(settings)

    assert graph is expected_graph
    assert source == "cache"


@pytest.mark.parametrize("cache_path", [None, "real-data.json"])
def test_build_rebuild_graph_uses_real_data_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
    cache_path: str | None,
) -> None:
    """build_rebuild_graph must use real data fetcher when enabled."""
    expected_graph = AssetRelationshipGraph()
    cancel = threading.Event()
    checkpoint = {"position": 3}
    callback = MagicMock()
    assets = {"bond": object()}
    events = [object()]
    persisted: list[object] = []

    class MockFetcher:
        """Mock RealDataFetcher for unit testing."""

        def __init__(self, *args: object, **kwargs: object) -> None:
            """Check network and cache settings without making requests."""
            assert kwargs == {"cache_path": cache_path, "enable_network": True}

        def fetch_raw_data_with_source(self, cancel_event: object = None) -> tuple[dict, list, str]:
            """Return mock raw data."""
            assert cancel_event is cancel
            return (assets, events, "real_data")

        def _persist_cache(self, graph: object) -> None:
            """Record cache writes without disk access."""
            persisted.append(graph)

    class MockExecutor:
        """Mock RebuildExecutor for unit testing."""

        def run_rebuild(self, **kwargs: object) -> AssetRelationshipGraph:
            """Return the test graph from the mocked executor."""
            assert kwargs["assets"] is assets
            assert kwargs["regulatory_events"] is events
            assert kwargs["cancel_event"] is cancel
            assert kwargs["on_checkpoint"] is callback
            assert kwargs["initial_checkpoint"] is checkpoint
            return expected_graph

    monkeypatch.setattr("src.data.real_data_fetcher.RealDataFetcher", MockFetcher)
    monkeypatch.setattr("src.logic.rebuild_executor.RebuildExecutor", MockExecutor)

    settings = providers.GraphLifecycleSettings(
        graph_cache_path=None,
        use_real_data_fetcher=True,
        real_data_cache_path=cache_path,
    )
    graph, source = providers.build_rebuild_graph(
        settings, on_checkpoint=callback, initial_checkpoint=checkpoint, cancel_event=cancel
    )

    assert persisted == ([expected_graph] if cache_path else [])
    assert graph is expected_graph
    assert source == "real_data"


def test_build_rebuild_graph_cancels_before_cache_load(tmp_path: object) -> None:
    """build_rebuild_graph must raise RebuildCancelledError when cancel_event is set prior to loading cache."""
    cache_file = tmp_path / "cache.json"  # type: ignore[operator]
    cache_file.write_text("{}", encoding="utf-8")

    settings = providers.GraphLifecycleSettings(
        graph_cache_path=str(cache_file),
        use_real_data_fetcher=False,
    )
    cancel_event = threading.Event()
    cancel_event.set()

    with pytest.raises(providers.RebuildCancelledError, match="Rebuild cancelled"):
        providers.build_rebuild_graph(settings, cancel_event=cancel_event)


def test_build_rebuild_graph_propagates_cancellation_during_cache_validation(
    tmp_path: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_rebuild_graph must propagate RebuildCancelledError when cancelled during cache loading."""
    cache_file = tmp_path / "cache.json"  # type: ignore[operator]
    cache_file.write_text("{}", encoding="utf-8")

    cancel_event = threading.Event()

    def mock_load_cache(path: str, enable_network: bool, cancel_event: threading.Event | None = None):
        """Simulate cancellation while validating cached data."""
        raise providers.RebuildCancelledError("Cancelled in cache validation")

    monkeypatch.setattr(providers, "load_graph_from_cache_path", mock_load_cache)

    settings = providers.GraphLifecycleSettings(
        graph_cache_path=str(cache_file),
        use_real_data_fetcher=False,
    )

    with pytest.raises(providers.RebuildCancelledError, match="Cancelled in cache validation"):
        providers.build_rebuild_graph(settings, cancel_event=cancel_event)


def test_internal_cache_type_error_is_not_retried_without_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A loader failure invokes the loader once and follows the sanitized error path."""
    cache_file = tmp_path / "cache.json"
    cache_file.write_text("{}", encoding="utf-8")
    cancel_event = threading.Event()
    loader = MagicMock(side_effect=TypeError("private loader failure"))
    monkeypatch.setattr(providers, "load_graph_from_cache_path", loader)
    settings = providers.GraphLifecycleSettings(graph_cache_path=str(cache_file), use_real_data_fetcher=True)

    with pytest.raises(providers.GraphRebuildSourceError, match="Failed to build rebuild graph") as raised:
        providers.build_rebuild_graph(settings, cancel_event=cancel_event)

    loader.assert_called_once_with(str(cache_file), enable_network=True, cancel_event=cancel_event)
    assert "private loader failure" not in str(raised.value)


@pytest.mark.parametrize("source", ["cache", "real_data"])
def test_incomplete_rebuild_acquisition_is_typed_unavailable(
    source: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Incomplete acquisition cannot become an unexpected rebuild error or expose provider details."""
    incomplete = providers.DataAcquisitionIncompleteError("private acquisition detail")
    loader = MagicMock(side_effect=incomplete)
    cache_path = None
    if source == "cache":
        cache_file = tmp_path / "cache.json"
        cache_file.write_text("{}", encoding="utf-8")
        cache_path = str(cache_file)
        monkeypatch.setattr(providers, "load_graph_from_cache_path", loader)
    else:
        fetcher = MagicMock()
        fetcher.fetch_raw_data_with_source = loader
        monkeypatch.setattr("src.data.real_data_fetcher.RealDataFetcher", lambda **kwargs: fetcher)
    settings = providers.GraphLifecycleSettings(graph_cache_path=cache_path, use_real_data_fetcher=True)

    with pytest.raises(providers.AuthoritativeGraphUnavailableError, match="No complete authoritative rebuild source"):
        providers.build_rebuild_graph(settings)

    assert loader.call_count == 1
