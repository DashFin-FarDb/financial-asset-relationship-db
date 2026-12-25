"""Graph lifecycle management for the Financial Asset Relationship API.

This module provides thread-safe initialization and management of the global
AssetRelationshipGraph instance used by the API.
"""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from time import monotonic
from typing import Any, Final

from src.logic.asset_graph import AssetRelationshipGraph
from src.observability.events import ObservabilityEvent
from src.observability.logger import log_event

from . import graph_lifecycle_providers
from .graph_lifecycle_providers import (
    AuthoritativeGraphUnavailableError,
    LegacyPublicationNeedsRebuild,
    UnqualifiedPublicationNeedsRebuild,
    VerifiedPublicationBinding,
)

UTC = timezone.utc


logger = logging.getLogger(__name__)


# Global graph instance with thread-safe initialization and configurable
# factory.


class GraphStartupSource(str, Enum):  # noqa: UP042
    """Explicit startup source origins for graph persistence lifecycle."""

    PERSISTED = "persisted"
    REAL_DATA = "real_data"
    SAMPLE_DATA = "sample_data"
    EMPTY_PERSISTENCE_FALLBACK = "empty_persistence_fallback"
    REBUILD = "rebuild"
    FAILED = "failed"
    CACHE = "cache"
    EXPLICIT_FACTORY = "explicit_factory"
    UNKNOWN = "unknown"


_PROVIDER_SOURCE_TO_STARTUP_SOURCE: Final[dict[str, GraphStartupSource]] = {
    "cache": GraphStartupSource.CACHE,
    "real_data": GraphStartupSource.REAL_DATA,
}

_NO_AUTHORITATIVE_GRAPH_MESSAGE: Final[str] = "No authoritative published graph available."


def _resolve_provider_source(raw_source: str) -> GraphStartupSource:
    """Map a provider-reported GraphRebuildSource string to a GraphStartupSource enum value."""
    try:
        return _PROVIDER_SOURCE_TO_STARTUP_SOURCE[raw_source]
    except KeyError:
        try:
            return GraphStartupSource(raw_source)
        except ValueError:
            return GraphStartupSource.UNKNOWN


@dataclass
class GraphStartupMetadata:
    """Metadata detailing the graph startup resolution."""

    source: GraphStartupSource
    persistence_enabled: bool
    persistence_loaded: bool
    persistence_saved: bool
    fallback_reason: str | None
    loaded_asset_count: int
    loaded_relationship_count: int
    startup_timestamp: datetime


class RuntimeShuttingDownError(RuntimeError):
    """Raised when an operational admission is attempted while runtime is draining or stopped."""


class GraphRuntimeLifecycleState(str, Enum):  # noqa: UP042 - StrEnum requires Python 3.11+
    """Explicit hosted graph runtime lifecycle states."""

    UNINITIALIZED = "UNINITIALIZED"
    INITIALIZING = "INITIALIZING"
    READY = "READY"
    REBUILDING = "REBUILDING"
    FAILED = "FAILED"
    SHUTTING_DOWN = "SHUTTING_DOWN"
    STOPPED = "STOPPED"


_VALID_LIFECYCLE_TRANSITIONS: dict[GraphRuntimeLifecycleState, frozenset[GraphRuntimeLifecycleState]] = {
    GraphRuntimeLifecycleState.UNINITIALIZED: frozenset(
        {
            GraphRuntimeLifecycleState.INITIALIZING,
            GraphRuntimeLifecycleState.REBUILDING,
            GraphRuntimeLifecycleState.SHUTTING_DOWN,
        }
    ),
    GraphRuntimeLifecycleState.INITIALIZING: frozenset(
        {
            GraphRuntimeLifecycleState.READY,
            GraphRuntimeLifecycleState.FAILED,
            GraphRuntimeLifecycleState.SHUTTING_DOWN,
        }
    ),
    GraphRuntimeLifecycleState.READY: frozenset(
        {
            GraphRuntimeLifecycleState.REBUILDING,
            GraphRuntimeLifecycleState.SHUTTING_DOWN,
        }
    ),
    GraphRuntimeLifecycleState.REBUILDING: frozenset(
        {
            GraphRuntimeLifecycleState.READY,
            GraphRuntimeLifecycleState.FAILED,
            GraphRuntimeLifecycleState.SHUTTING_DOWN,
        }
    ),
    GraphRuntimeLifecycleState.FAILED: frozenset(
        {
            GraphRuntimeLifecycleState.INITIALIZING,
            GraphRuntimeLifecycleState.REBUILDING,
            GraphRuntimeLifecycleState.SHUTTING_DOWN,
        }
    ),
    # SHUTTING_DOWN progresses to STOPPED (normal shutdown) only.
    GraphRuntimeLifecycleState.SHUTTING_DOWN: frozenset({GraphRuntimeLifecycleState.STOPPED}),
    # STOPPED is terminal for the normal production lifecycle.
    # The only permitted outgoing transition is an explicit reset to UNINITIALIZED,
    # which is reserved for test isolation and administrative restart paths.
    GraphRuntimeLifecycleState.STOPPED: frozenset({GraphRuntimeLifecycleState.UNINITIALIZED}),
}


def _transition_lifecycle_state(next_state: GraphRuntimeLifecycleState) -> None:
    """Transition runtime lifecycle state while graph_lock is held."""
    current_state = graph_state.lifecycle_state
    if current_state == next_state:
        return

    if next_state not in _VALID_LIFECYCLE_TRANSITIONS[current_state]:
        raise RuntimeError(f"Invalid graph runtime lifecycle transition: {current_state.value} -> {next_state.value}")

    graph_state.lifecycle_state = next_state


def _normalize_shutdown_state() -> None:
    """Complete any in-progress shutdown sequence by advancing to UNINITIALIZED.

    SHUTTING_DOWN progresses to STOPPED, then STOPPED progresses to UNINITIALIZED,
    following the validated transition matrix. Used internally by restart/reset paths.
    Must be called while holding graph_lock.
    """
    if graph_state.lifecycle_state == GraphRuntimeLifecycleState.SHUTTING_DOWN:
        _transition_lifecycle_state(GraphRuntimeLifecycleState.STOPPED)
    if graph_state.lifecycle_state == GraphRuntimeLifecycleState.STOPPED:
        _transition_lifecycle_state(GraphRuntimeLifecycleState.UNINITIALIZED)


def _shutdown_to_uninitialized() -> None:
    """Return lifecycle to UNINITIALIZED from any non-UNINITIALIZED state.

    States already in the shutdown sequence (SHUTTING_DOWN, STOPPED) skip the
    initial transition to SHUTTING_DOWN and resume from their current position.
    Reserved for administrative reset and test isolation; must be called while
    holding graph_lock.
    """
    if graph_state.lifecycle_state == GraphRuntimeLifecycleState.UNINITIALIZED:
        return
    if graph_state.lifecycle_state not in (
        GraphRuntimeLifecycleState.SHUTTING_DOWN,
        GraphRuntimeLifecycleState.STOPPED,
    ):
        _transition_lifecycle_state(GraphRuntimeLifecycleState.SHUTTING_DOWN)
    _normalize_shutdown_state()


def get_runtime_lifecycle_state() -> GraphRuntimeLifecycleState:
    """Return the current hosted graph runtime lifecycle state via graph_lock."""
    with graph_lock:
        return graph_state.lifecycle_state


def is_runtime_shutting_down() -> bool:
    """Return True when the runtime lifecycle is draining (SHUTTING_DOWN) or STOPPED."""
    return get_runtime_lifecycle_state() in (
        GraphRuntimeLifecycleState.SHUTTING_DOWN,
        GraphRuntimeLifecycleState.STOPPED,
    )


def transition_runtime_lifecycle_state(next_state: GraphRuntimeLifecycleState) -> None:
    """Transition runtime lifecycle to the provided state with validation."""
    with graph_lock:
        _transition_lifecycle_state(next_state)


class _GraphState:
    """Mutable container for module graph lifecycle state."""

    def __init__(self) -> None:
        """Create empty graph lifecycle state."""
        self.provider_retry_after = 0.0
        self.graph: AssetRelationshipGraph | None = None
        self.graph_factory: Callable[[], AssetRelationshipGraph] | None = None

        self.startup_metadata: GraphStartupMetadata | None = None
        self.lifecycle_state = GraphRuntimeLifecycleState.UNINITIALIZED
        self.last_synced_job_id: str | None = None
        self.verified_publication_binding: VerifiedPublicationBinding | None = None

    def clear_graph_runtime_state(self) -> None:
        """Clear graph instance state that must not survive lifecycle resets."""
        self.provider_retry_after = 0.0
        self.graph = None
        self.startup_metadata = None
        self.last_synced_job_id = None
        self.verified_publication_binding = None


graph_state = _GraphState()
graph_lock = threading.Lock()


class _UnsetLastSyncedJobId:
    """Sentinel marker for omitted expected_last_synced_job_id."""


UNSET_LAST_SYNC: Final = _UnsetLastSyncedJobId()


def _settings_asset_graph_database_url(
    settings: graph_lifecycle_providers.GraphLifecycleSettings,
) -> str | None:
    """Return the durable graph database URL across old/new settings shapes."""
    return graph_lifecycle_providers.resolve_hosted_graph_database_url(settings)


def _sync_state_changed(expected_last_synced_job_id: str | None | _UnsetLastSyncedJobId) -> bool:
    """Return whether sync state has changed from the expected value."""
    if isinstance(expected_last_synced_job_id, _UnsetLastSyncedJobId):
        return False
    return graph_state.last_synced_job_id != expected_last_synced_job_id


def get_graph() -> AssetRelationshipGraph:
    """Get the module-global graph, initializing it when needed."""
    graph, _startup_source = get_graph_with_startup_source()
    return graph


def _require_serving_binding_locked(graph: AssetRelationshipGraph) -> None:
    """Check the graph and its publication as one snapshot while holding graph_lock."""
    binding = graph_state.verified_publication_binding
    if binding is None and graph_state.last_synced_job_id is None:
        settings = graph_lifecycle_providers.get_graph_lifecycle_settings()
        # Explicit local injections and dev providers have no publication. A persisted
        # snapshot must always carry proof, even when loaded by a development process.
        metadata = graph_state.startup_metadata
        if graph_lifecycle_providers.is_explicit_dev_or_test_environment(settings) and (
            metadata is None or metadata.source != GraphStartupSource.PERSISTED
        ):
            return

    if (
        not isinstance(binding, VerifiedPublicationBinding)
        or not binding.publication_id
        or not binding.revision_id
        or not binding.rebuild_job_id
        or not binding.execution_id
        or binding.rebuild_job_id != graph_state.last_synced_job_id
        or graph_lifecycle_providers.get_verified_binding_for_loaded_graph(graph) != binding
    ):
        raise AuthoritativeGraphUnavailableError(_NO_AUTHORITATIVE_GRAPH_MESSAGE)


def get_graph_with_startup_source() -> tuple[AssetRelationshipGraph, GraphStartupMetadata | None]:
    """
    Obtain the module-global AssetRelationshipGraph and its recorded startup source.

    This initializes the graph if necessary.

    If the global graph is uninitialized this function performs an atomic initialization under the module lock;
    on successful initialization the graph and its startup source are stored for future calls and an
    observability event is emitted.

    Returns:
        tuple[AssetRelationshipGraph, GraphStartupMetadata | None]: The active global graph and the metadata
            used to initialize it (or `None` if unknown).

    Raises:
        RuntimeError: If initialization completes but the global graph remains `None`.
        Exception: Propagates any exception raised during graph initialization.
    """
    with graph_lock:
        if graph_state.graph is None:
            if graph_state.lifecycle_state in (
                GraphRuntimeLifecycleState.SHUTTING_DOWN,
                GraphRuntimeLifecycleState.STOPPED,
            ):
                raise AuthoritativeGraphUnavailableError("Graph runtime is shutting down.")
            if graph_state.lifecycle_state == GraphRuntimeLifecycleState.REBUILDING:
                raise AuthoritativeGraphUnavailableError("Authoritative graph is currently rebuilding.")
            if graph_state.lifecycle_state == GraphRuntimeLifecycleState.READY:
                raise AuthoritativeGraphUnavailableError(_NO_AUTHORITATIVE_GRAPH_MESSAGE)
            settings = graph_lifecycle_providers.get_graph_lifecycle_settings()
            db_url = _settings_asset_graph_database_url(settings)
            if graph_state.lifecycle_state == GraphRuntimeLifecycleState.FAILED and (
                _is_persistence_enabled(db_url) or monotonic() < graph_state.provider_retry_after
            ):
                raise AuthoritativeGraphUnavailableError(_NO_AUTHORITATIVE_GRAPH_MESSAGE)
            _transition_lifecycle_state(GraphRuntimeLifecycleState.INITIALIZING)
            try:
                graph, startup_metadata = initialize_graph_runtime()
            except Exception:
                if not _is_persistence_enabled(db_url) and (
                    getattr(settings, "graph_cache_path", None) or getattr(settings, "use_real_data_fetcher", False)
                ):
                    graph_state.provider_retry_after = monotonic() + 5.0
                _transition_lifecycle_state(GraphRuntimeLifecycleState.FAILED)
                raise
            graph_state.graph = graph
            graph_state.startup_metadata = startup_metadata
            _transition_lifecycle_state(GraphRuntimeLifecycleState.READY)
            log_event(
                logger,
                logging.INFO,
                ObservabilityEvent(
                    event="graph_initialized",
                    message="Graph initialized successfully",
                    metadata={"startup_source": startup_metadata.source},
                ),
            )

        if graph_state.graph is None:
            raise RuntimeError("Global graph initialization failed; graph is None.")

        _require_serving_binding_locked(graph_state.graph)
        return graph_state.graph, graph_state.startup_metadata


def set_graph(graph_instance: AssetRelationshipGraph) -> None:
    """Register a global graph instance returned by get_graph()."""
    with graph_lock:
        _normalize_shutdown_state()
        if graph_state.lifecycle_state in (
            GraphRuntimeLifecycleState.UNINITIALIZED,
            GraphRuntimeLifecycleState.FAILED,
        ):
            _transition_lifecycle_state(GraphRuntimeLifecycleState.INITIALIZING)
        graph_state.graph = graph_instance
        graph_state.graph_factory = None
        graph_state.startup_metadata = None
        graph_state.last_synced_job_id = None
        graph_state.verified_publication_binding = None
        _transition_lifecycle_state(GraphRuntimeLifecycleState.READY)


def _evict_runtime_graph_if_unchanged(
    *,
    expected_graph: AssetRelationshipGraph | None,
    expected_last_synced_job_id: str | None,
    expected_binding: VerifiedPublicationBinding | None,
) -> bool:
    """Atomically evict an unverified/unqualified runtime graph only if runtime state has not advanced."""
    from .services.relationship_index import invalidate_governed_relationship_index_cache

    evicted = False
    with graph_lock:
        if graph_state.lifecycle_state in (
            GraphRuntimeLifecycleState.REBUILDING,
            GraphRuntimeLifecycleState.SHUTTING_DOWN,
            GraphRuntimeLifecycleState.STOPPED,
        ):
            return False
        if (
            graph_state.graph is not expected_graph
            or graph_state.last_synced_job_id != expected_last_synced_job_id
            or graph_state.verified_publication_binding != expected_binding
        ):
            return False
        graph_state.clear_graph_runtime_state()
        if graph_state.lifecycle_state == GraphRuntimeLifecycleState.READY:
            _transition_lifecycle_state(GraphRuntimeLifecycleState.REBUILDING)
            _transition_lifecycle_state(GraphRuntimeLifecycleState.FAILED)
        elif graph_state.lifecycle_state == GraphRuntimeLifecycleState.INITIALIZING:
            _transition_lifecycle_state(GraphRuntimeLifecycleState.FAILED)
        api_main = sys.modules.get("api.main")
        if api_main is not None:
            setattr(api_main, "graph", None)
        evicted = True
    if evicted:
        invalidate_governed_relationship_index_cache()
    return evicted


def synchronize_runtime_graph(
    graph_instance: AssetRelationshipGraph,
    *,
    job_id: str | None = None,
    expected_last_synced_job_id: str | None | _UnsetLastSyncedJobId = UNSET_LAST_SYNC,
) -> bool:
    """Publish a runtime graph and mirror it into legacy api.main.

    Rebuild callers publish the freshly persisted graph while lifecycle state is
    still REBUILDING. Preserve that state so complete_rebuild() remains the
    single transition point for REBUILDING -> READY/FAILED.

    Returns:
        bool: True if the graph is successfully published to runtime and mirrored into legacy api.main.
        False if publishing is skipped because runtime is SHUTTING_DOWN/STOPPED or
        expected_last_synced_job_id no longer matches current sync state.
    """
    verified_binding = graph_lifecycle_providers.get_verified_binding_for_loaded_graph(graph_instance)
    effective_job_id = verified_binding.rebuild_job_id if verified_binding is not None else job_id
    with graph_lock:
        if graph_state.lifecycle_state in (
            GraphRuntimeLifecycleState.SHUTTING_DOWN,
            GraphRuntimeLifecycleState.STOPPED,
        ):
            return False
        if _sync_state_changed(expected_last_synced_job_id):
            return False
        preserve_rebuild = graph_state.lifecycle_state == GraphRuntimeLifecycleState.REBUILDING
        if graph_state.lifecycle_state in (
            GraphRuntimeLifecycleState.UNINITIALIZED,
            GraphRuntimeLifecycleState.FAILED,
        ):
            _transition_lifecycle_state(GraphRuntimeLifecycleState.INITIALIZING)
        graph_state.graph = graph_instance
        graph_state.graph_factory = None
        graph_state.startup_metadata = None
        graph_state.verified_publication_binding = verified_binding
        if effective_job_id:
            graph_state.last_synced_job_id = effective_job_id
        else:
            graph_state.last_synced_job_id = None
        if not preserve_rebuild:
            _transition_lifecycle_state(GraphRuntimeLifecycleState.READY)

        api_main = sys.modules.get("api.main")
        if api_main is not None:
            setattr(api_main, "graph", graph_instance)

    from .services.relationship_index import register_runtime_graph_publication_binding

    register_runtime_graph_publication_binding(
        graph_instance,
        effective_job_id,
        publication_id=verified_binding.publication_id if verified_binding is not None else None,
        revision_id=verified_binding.revision_id if verified_binding is not None else None,
    )
    return True


def _query_latest_successful_rebuild_job_id(
    settings: graph_lifecycle_providers.GraphLifecycleSettings,
) -> str | None:
    """Return the latest succeeded publication's rebuild job id without skipping unattested rows."""
    from sqlalchemy import select

    from src.data.database import create_engine_from_url, create_session_factory
    from src.data.db_models import RebuildJobORM
    from src.data.relationship_assertion_db_models import RelationshipProjectionPublicationORM
    from src.data.repository import session_scope

    resolved_url = graph_lifecycle_providers.resolve_durable_graph_persistence_url(
        _settings_asset_graph_database_url(settings)
    )
    engine = create_engine_from_url(resolved_url)
    try:
        session_factory = create_session_factory(engine)
        with session_scope(session_factory) as session:
            stmt = (
                select(RelationshipProjectionPublicationORM.rebuild_job_id)
                .join(RebuildJobORM, RebuildJobORM.job_id == RelationshipProjectionPublicationORM.rebuild_job_id)
                .where(RebuildJobORM.status == "succeeded")
                .order_by(
                    RelationshipProjectionPublicationORM.published_at.desc(),
                    RelationshipProjectionPublicationORM.rebuild_job_id.desc(),
                    RelationshipProjectionPublicationORM.id.desc(),
                )
                .limit(1)
            )
            return session.execute(stmt).scalar_one_or_none()
    finally:
        engine.dispose()


def set_graph_factory(
    factory: Callable[[], AssetRelationshipGraph] | None,
) -> None:
    """Configure the callable used to lazily construct the global graph."""
    with graph_lock:
        graph_state.graph_factory = factory
        graph_state.provider_retry_after = 0.0
        graph_state.graph = None
        graph_state.startup_metadata = None
        graph_state.last_synced_job_id = None
        graph_state.verified_publication_binding = None
        _shutdown_to_uninitialized()


def reset_graph() -> None:
    """
    Reset module-level graph state so the graph will be recreated on next access.

    Clears the cached graph instance, any configured graph factory, and the
    settings cache to ensure environment variable changes are observed on the
    next initialization.
    """
    # Clear settings cache to preserve reset semantics: environment variable
    # changes made after reset should be picked up on next initialization.
    graph_lifecycle_providers.clear_graph_lifecycle_settings_cache()
    with graph_lock:
        graph_state.graph_factory = None
        graph_state.provider_retry_after = 0.0
        graph_state.graph = None
        graph_state.startup_metadata = None
        graph_state.last_synced_job_id = None
        graph_state.verified_publication_binding = None
        _shutdown_to_uninitialized()


def begin_rebuild() -> None:
    """Transition lifecycle state to REBUILDING before rebuild execution.

    Raises:
        RuntimeShuttingDownError: When the runtime is SHUTTING_DOWN or STOPPED;
            shutdown states must never be implicitly revived by rebuild admission.
    """
    with graph_lock:
        if graph_state.lifecycle_state in (
            GraphRuntimeLifecycleState.SHUTTING_DOWN,
            GraphRuntimeLifecycleState.STOPPED,
        ):
            raise RuntimeShuttingDownError("Graph runtime is shutting down; rebuild admission rejected.")
        # Rebuild can be the first hosted lifecycle operation after process start
        # (UNINITIALIZED), a recovery path after startup/rebuild failure (FAILED),
        # or a routine refresh while READY. Transition directly to REBUILDING without
        # transient intermediate hops through READY when uninitialized or failed.
        _transition_lifecycle_state(GraphRuntimeLifecycleState.REBUILDING)


def complete_rebuild(*, succeeded: bool) -> None:
    """
    Finalize the graph lifecycle after a rebuild attempt.

    If called when the runtime is not in the REBUILDING state, emits a warning event and returns without changing state.

    Successful completion requires a published graph before READY; otherwise transitions to FAILED.

    Parameters:
        succeeded (bool): Whether the rebuild succeeded; READY additionally requires a published graph.
    """
    with graph_lock:
        if graph_state.lifecycle_state != GraphRuntimeLifecycleState.REBUILDING:
            log_event(
                logger,
                logging.WARNING,
                ObservabilityEvent(
                    event="graph_rebuild_complete_invalid_state",
                    message=f"Ignoring complete_rebuild outside REBUILDING state: {graph_state.lifecycle_state}",
                    metadata={"lifecycle_state": str(graph_state.lifecycle_state)},
                ),
            )
            return
        if succeeded and graph_state.graph is not None:
            _transition_lifecycle_state(GraphRuntimeLifecycleState.READY)
            return
        _transition_lifecycle_state(GraphRuntimeLifecycleState.FAILED)


def begin_drain() -> None:
    """Transition lifecycle state to SHUTTING_DOWN to stop new admissions while draining in-flight work."""
    with graph_lock:
        if graph_state.lifecycle_state in (
            GraphRuntimeLifecycleState.SHUTTING_DOWN,
            GraphRuntimeLifecycleState.STOPPED,
        ):
            return
        _transition_lifecycle_state(GraphRuntimeLifecycleState.SHUTTING_DOWN)


def complete_shutdown() -> None:
    """Finalize an orderly drain by transitioning SHUTTING_DOWN (or active states) to STOPPED."""
    with graph_lock:
        if graph_state.lifecycle_state == GraphRuntimeLifecycleState.STOPPED:
            return
        if graph_state.lifecycle_state != GraphRuntimeLifecycleState.SHUTTING_DOWN:
            _transition_lifecycle_state(GraphRuntimeLifecycleState.SHUTTING_DOWN)
        _transition_lifecycle_state(GraphRuntimeLifecycleState.STOPPED)


def restart_runtime() -> None:
    """Explicitly transition a STOPPED runtime back to UNINITIALIZED for legitimate restart."""
    with graph_lock:
        if graph_state.lifecycle_state == GraphRuntimeLifecycleState.STOPPED:
            _transition_lifecycle_state(GraphRuntimeLifecycleState.UNINITIALIZED)


def begin_shutdown() -> None:
    """Transition lifecycle state to SHUTTING_DOWN then STOPPED."""
    complete_shutdown()


def _initialize_graph() -> AssetRelationshipGraph:
    """Initialize and return a graph without mutating lifecycle state."""
    graph, _startup_metadata = initialize_graph_runtime()
    return graph


def _create_metadata(
    source: GraphStartupSource,
    graph: AssetRelationshipGraph | None,
    **kwargs: Any,
) -> GraphStartupMetadata:
    """Create and populate a GraphStartupMetadata record for the initialized graph."""
    assets = getattr(graph, "assets", None) or {}
    relationships = getattr(graph, "relationships", None) or {}
    return GraphStartupMetadata(
        source=source,
        loaded_asset_count=len(assets),
        loaded_relationship_count=sum(len(edges) for edges in relationships.values()),
        startup_timestamp=datetime.now(UTC),
        persistence_enabled=kwargs.get("persistence_enabled", False),
        persistence_loaded=kwargs.get("persistence_loaded", False),
        persistence_saved=kwargs.get("persistence_saved", False),
        fallback_reason=kwargs.get("fallback_reason"),
    )


def _is_persistence_enabled(db_url: str | None) -> bool:
    """Determine if database persistence is enabled and durable."""
    if db_url is None:
        return False
    resolved = db_url.strip()
    if not resolved:
        return False
    if graph_lifecycle_providers._is_in_memory_sqlite_url(resolved):  # pylint: disable=protected-access
        return False
    return True


def _try_initialize_last_synced_job_id(settings: graph_lifecycle_providers.GraphLifecycleSettings) -> None:
    """Attempt to initialize last_synced_job_id from database when loading persisted graph."""
    try:
        latest_job_id = _query_latest_successful_rebuild_job_id(settings)
        if latest_job_id:
            graph_state.last_synced_job_id = latest_job_id
    except Exception as exc:
        log_event(
            logger,
            logging.WARNING,
            ObservabilityEvent(
                event="graph_startup_job_id_initialization_failed",
                message=(
                    "Failed to initialize last_synced_job_id during graph startup "
                    f"(exception_type={type(exc).__name__})"
                ),
                metadata={"error": type(exc).__name__},
            ),
        )


def initialize_graph_runtime() -> tuple[AssetRelationshipGraph, GraphStartupMetadata]:
    """
    Select and initialize an AssetRelationshipGraph and identify its startup source.

    The selection follows this precedence: explicit graph factory, persisted durable graph (when persistence
    is enabled), or configured cache / real-data sources (when persistence is disabled). If no authoritative
    published graph can be loaded, initialization fails closed with AuthoritativeGraphUnavailableError.

    Returns:
        tuple[AssetRelationshipGraph, GraphStartupMetadata]: The initialized graph and its startup metadata.

    Raises:
        AuthoritativeGraphUnavailableError: If no authoritative published graph is available.
    """
    settings = graph_lifecycle_providers.get_graph_lifecycle_settings()
    db_url = _settings_asset_graph_database_url(settings)
    persistence_enabled = _is_persistence_enabled(db_url)

    # 1. Explicit factory
    if graph_state.graph_factory is not None:
        factory_graph = graph_state.graph_factory()
        return factory_graph, _create_metadata(
            GraphStartupSource.EXPLICIT_FACTORY, factory_graph, persistence_enabled=persistence_enabled
        )

    # 2. Persisted graph (when persistence is enabled)
    if persistence_enabled:
        persisted_graph = graph_lifecycle_providers.load_persisted_graph_if_available(db_url)
        if persisted_graph is None:
            raise AuthoritativeGraphUnavailableError("No authoritative published graph found in persistent storage.")

        log_event(
            logger,
            logging.INFO,
            ObservabilityEvent(
                event="graph_startup_source_detected",
                message="Graph startup source: persisted_graph_store",
                metadata={"source": "persisted_graph_store"},
            ),
        )
        loaded_binding = graph_lifecycle_providers.get_verified_binding_for_loaded_graph(persisted_graph)
        if loaded_binding is not None:
            graph_state.last_synced_job_id = loaded_binding.rebuild_job_id
            graph_state.verified_publication_binding = loaded_binding
            from .services.relationship_index import register_runtime_graph_publication_binding

            register_runtime_graph_publication_binding(
                persisted_graph,
                loaded_binding.rebuild_job_id,
                publication_id=loaded_binding.publication_id,
                revision_id=loaded_binding.revision_id,
            )
        else:
            graph_state.verified_publication_binding = None
            _try_initialize_last_synced_job_id(settings)
        return persisted_graph, _create_metadata(
            GraphStartupSource.PERSISTED,
            persisted_graph,
            persistence_enabled=True,
            persistence_loaded=True,
        )

    # 3. Persistence disabled: unattested cache/real-data fallback is restricted to explicit dev/test modes.
    if not graph_lifecycle_providers.is_explicit_dev_or_test_environment(settings):
        raise AuthoritativeGraphUnavailableError(_NO_AUTHORITATIVE_GRAPH_MESSAGE)

    cache_path = getattr(settings, "graph_cache_path", None)
    use_real_data = bool(getattr(settings, "use_real_data_fetcher", False))

    graph: AssetRelationshipGraph | None = None
    source_id: GraphStartupSource | None = None

    if cache_path:
        try:
            graph, raw_source = graph_lifecycle_providers.load_graph_from_cache_path(
                cache_path,
                enable_network=False,
            )
            source_id = _resolve_provider_source(raw_source)
        except Exception as exc:
            log_event(
                logger,
                logging.WARNING,
                ObservabilityEvent(
                    event="graph_startup_cache_load_failed",
                    message=f"Failed to load graph from cache path: {exc.__class__.__name__}",
                    metadata={"error": exc.__class__.__name__},
                ),
            )

    if graph is None and use_real_data:
        try:
            real_data_cache_path = getattr(settings, "real_data_cache_path", None)
            graph, raw_source = graph_lifecycle_providers.load_graph_from_real_data_fetcher(
                real_data_cache_path,
            )
            source_id = _resolve_provider_source(raw_source)
        except Exception as exc:
            log_event(
                logger,
                logging.WARNING,
                ObservabilityEvent(
                    event="graph_startup_real_data_fetch_failed",
                    message=f"Failed to fetch real data: {exc.__class__.__name__}",
                    metadata={"error": exc.__class__.__name__},
                ),
            )

    if graph is None:
        raise AuthoritativeGraphUnavailableError(_NO_AUTHORITATIVE_GRAPH_MESSAGE)

    return graph, _create_metadata(
        source=source_id or GraphStartupSource.UNKNOWN,
        graph=graph,
        persistence_enabled=False,
        persistence_loaded=False,
        persistence_saved=False,
    )


def _handle_unqualified_sync_failure(
    *,
    resolved_url: str,
    observed_graph: AssetRelationshipGraph | None,
    expected_last_synced_job_id: str | None,
    observed_binding: VerifiedPublicationBinding | None,
) -> None:
    """Evict an unverified or no-longer-qualified runtime graph via CAS when replica adoption fails."""
    has_verified_binding = isinstance(observed_binding, VerifiedPublicationBinding)
    still_qualified = (
        has_verified_binding
        and observed_binding is not None
        and graph_lifecycle_providers.is_publication_qualified_in_store(
            resolved_url,
            observed_binding.publication_id,
        )
    )
    if not still_qualified:
        _evict_runtime_graph_if_unchanged(
            expected_graph=observed_graph,
            expected_last_synced_job_id=expected_last_synced_job_id,
            expected_binding=observed_binding if has_verified_binding else None,
        )


def _capture_sync_observation(
    latest_job_id: str | None,
) -> tuple[bool, AssetRelationshipGraph | None, str | None, VerifiedPublicationBinding | None]:
    """Snapshot current runtime state under ``graph_lock`` and decide whether sync should proceed."""
    with graph_lock:
        if graph_state.lifecycle_state in (
            GraphRuntimeLifecycleState.SHUTTING_DOWN,
            GraphRuntimeLifecycleState.STOPPED,
        ):
            return False, None, None, None
        observed_graph = graph_state.graph
        observed_binding = graph_state.verified_publication_binding
        expected_last_synced_job_id = graph_state.last_synced_job_id
        has_verified_binding = isinstance(observed_binding, VerifiedPublicationBinding)
        if latest_job_id is None and observed_graph is None:
            return False, None, None, None
        if (
            latest_job_id is not None
            and (has_verified_binding or observed_graph is None)
            and latest_job_id == expected_last_synced_job_id
        ):
            return False, None, None, None
        return True, observed_graph, expected_last_synced_job_id, observed_binding


def sync_with_latest_rebuild() -> None:
    """
    Check durable persistence for a newer successful rebuild.

    If found, this loads and synchronizes that graph into the running runtime.

    If the durable graph database is not configured or the runtime is rebuilding or shutting down, the function
    returns without action. When a newer rebuild job is detected it loads the persisted graph, attempts to
    publish it to the module runtime (and legacy `api.main.graph` if present), updates graph metrics on success,
    and emits observability events. Failures during the sync attempt are caught and emitted as a warning
    event; the function does not raise.
    """
    settings = graph_lifecycle_providers.get_graph_lifecycle_settings()
    if not _settings_asset_graph_database_url(settings):
        return

    lifecycle = get_runtime_lifecycle_state()
    if lifecycle in (
        GraphRuntimeLifecycleState.REBUILDING,
        GraphRuntimeLifecycleState.SHUTTING_DOWN,
        GraphRuntimeLifecycleState.STOPPED,
    ):
        return

    try:
        latest_job_id = _query_latest_successful_rebuild_job_id(settings)
        should_sync, observed_graph, expected_last_synced_job_id, observed_binding = _capture_sync_observation(
            latest_job_id
        )
        if not should_sync:
            return

        if latest_job_id is not None:
            log_event(
                logger,
                logging.INFO,
                ObservabilityEvent(
                    event="new_rebuild_detected",
                    message=f"New successful rebuild detected (job_id: {latest_job_id}). Synchronizing...",
                    metadata={"job_id": latest_job_id},
                ),
            )

        resolved_url = graph_lifecycle_providers.resolve_durable_graph_persistence_url(
            _settings_asset_graph_database_url(settings)
        )
        try:
            new_graph = graph_lifecycle_providers._load_persisted_graph_from_configured_store(resolved_url)
        except (LegacyPublicationNeedsRebuild, UnqualifiedPublicationNeedsRebuild) as exc:
            log_event(
                logger,
                logging.WARNING,
                ObservabilityEvent(
                    event="graph_sync_unqualified_publication",
                    message=f"Refused to adopt unqualified or legacy persisted publication: {type(exc).__name__}",
                    metadata={"error": type(exc).__name__},
                ),
            )
            _handle_unqualified_sync_failure(
                resolved_url=resolved_url,
                observed_graph=observed_graph,
                expected_last_synced_job_id=expected_last_synced_job_id,
                observed_binding=observed_binding,
            )
            return

        if new_graph is None:
            if observed_graph is not None and not isinstance(observed_binding, VerifiedPublicationBinding):
                _evict_runtime_graph_if_unchanged(
                    expected_graph=observed_graph,
                    expected_last_synced_job_id=expected_last_synced_job_id,
                    expected_binding=None,
                )
            return

        loaded_binding = graph_lifecycle_providers.get_verified_binding_for_loaded_graph(new_graph)
        resolved_job_id = loaded_binding.rebuild_job_id if loaded_binding is not None else latest_job_id
        from .metrics import update_graph_metrics
        from .services.relationship_index import invalidate_governed_relationship_index_cache

        if synchronize_runtime_graph(
            new_graph,
            job_id=resolved_job_id,
            expected_last_synced_job_id=expected_last_synced_job_id,
        ):
            invalidate_governed_relationship_index_cache()
            update_graph_metrics(
                len(new_graph.assets),
                sum(len(items) for items in new_graph.relationships.values()),
            )
    except Exception as exc:
        log_event(
            logger,
            logging.WARNING,
            ObservabilityEvent(
                event="graph_sync_failed",
                message=f"Failed to sync with latest rebuild from database: {type(exc).__name__}",
                metadata={"error": type(exc).__name__},
            ),
        )
