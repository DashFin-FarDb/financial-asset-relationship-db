"""Focused tests for governed relationship and visualization response metadata."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from types import ModuleType, SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from api.main import app, reset_graph
from api.routers import graph_admin
from api.routers import relationships as relationships_router
from api.routers import visualization as visualization_router
from api.services import relationship_index as relationship_index_service
from src.data.relationship_assertion_repository import PublishedProjectionRevision
from src.data.relationship_projection_persistence import PersistedProjectionRevision
from src.data.scoped_assertion_repository import QualifiedSharedPublication, ScopedSharedPublicationRepository
from src.governance.relationship_assertion_contract import (
    ContractDocument,
    PredicatesDocument,
    TransitionsDocument,
)
from src.logic.asset_graph import AssetRelationshipGraph

# Autouse fixtures are imported directly (rather than via `pytest_plugins`) so
# their autouse behavior stays scoped to this module instead of leaking into
# every test in the session (`pytest_plugins` registers fixtures
# session-wide even when declared in a test module). The `client` fixture is
# redeclared locally instead of imported, since importing it would collide
# with the `client` parameter name used throughout this module's tests.
from .api_assertion_test_support import (
    _assert_error_response,
    configure_graph_persistence,
    initialize_assertion_store,
    seed_users,
)

# `configure_graph_persistence`, `initialize_assertion_store`, and `seed_users` are
# pytest autouse fixtures used implicitly by every test in this module. Reference
# them here (rather than a per-import noqa comment) so the import stays a single,
# lint-stable block instead of flip-flopping between merged/split import styles.
_ = (configure_graph_persistence, initialize_assertion_store, seed_users)


@pytest.fixture
def client() -> Iterator[TestClient]:
    """Return a lifespan-managed client with isolated graph lifecycle state."""
    from api.graph_lifecycle import set_graph
    from src.data.sample_data import create_sample_database

    reset_graph()
    set_graph(create_sample_database())
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        reset_graph()


@dataclass(frozen=True)
class _GovernanceRouteCase:
    """One public route that consumes governed relationship metadata."""

    route_module: ModuleType
    path: str


@pytest.mark.unit
def test_governance_contract_failure_propagates_from_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unexpected contract failures propagate instead of producing legacy metadata."""
    now = datetime.now(tz=timezone.utc)
    persisted = cast(
        PersistedProjectionRevision,
        SimpleNamespace(
            revision_id="revision-test",
            edge_ids=(),
            revision=SimpleNamespace(
                purpose="financial_graph_current_view",
                effective_at=now,
                known_at=now,
                contract_version="contract.v1",
                projector_version="projector.v1",
                edge_set_hash="0" * 64,
                projection_hash="1" * 64,
                governed_scopes=(),
                edges=(),
            ),
        ),
    )
    published = SimpleNamespace(
        persisted=persisted,
        publication_id="publication-test",
        rebuild_job_id="job-test",
        execution_id="exec-test",
        published_at=now,
    )
    legacy_settings = SimpleNamespace(database_url="unused", env="development", vercel_env=None)
    monkeypatch.setattr(relationship_index_service, "get_graph_lifecycle_settings", lambda: legacy_settings)
    monkeypatch.setattr(relationship_index_service, "resolve_hosted_graph_database_url", lambda _settings: None)
    monkeypatch.setattr(
        relationship_index_service,
        "resolve_durable_graph_persistence_url",
        lambda _url: "sqlite:///:memory:",
    )
    qualified = QualifiedSharedPublication(
        published=cast(PublishedProjectionRevision, published),
        assertion_predicates={},
    )
    monkeypatch.setattr(
        ScopedSharedPublicationRepository,
        "latest_qualified_shared_publication_record",
        classmethod(lambda _cls, _session, _purpose: qualified),
    )

    def fail_contract_load() -> None:
        """Simulate an unexpected governed-contract failure."""
        raise RuntimeError("contract load failed")

    monkeypatch.setattr(relationship_index_service, "load_contract_bundle", fail_contract_load)
    graph = AssetRelationshipGraph()

    with pytest.raises(RuntimeError, match="contract load failed"):
        relationship_index_service.load_governed_relationship_index(graph)


@pytest.mark.unit
def test_runtime_graph_replacement_invalidates_index_while_contract_stays_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh runtime graph reloads governance while reusing the immutable contract bundle."""
    now = datetime.now(tz=timezone.utc)
    persisted = cast(
        PersistedProjectionRevision,
        SimpleNamespace(
            revision_id="revision-test",
            edge_ids=(),
            revision=SimpleNamespace(
                purpose="financial_graph_current_view",
                effective_at=now,
                known_at=now,
                contract_version="contract.v1",
                projector_version="projector.v1",
                edge_set_hash="0" * 64,
                projection_hash="1" * 64,
                governed_scopes=(),
                edges=(),
            ),
        ),
    )
    settings = SimpleNamespace(asset_graph_database_url="unused", database_url=None, env="development", vercel_env=None)
    monkeypatch.setattr(relationship_index_service, "get_graph_lifecycle_settings", lambda: settings)
    monkeypatch.setattr(
        relationship_index_service,
        "resolve_durable_graph_persistence_url",
        lambda _url: "sqlite:///:memory:",
    )
    published = SimpleNamespace(
        persisted=persisted,
        publication_id="publication-test",
        rebuild_job_id="job-test",
        execution_id="exec-test",
        published_at=now,
    )
    qualified = QualifiedSharedPublication(
        published=cast(PublishedProjectionRevision, published),
        assertion_predicates={},
    )
    bundle = relationship_index_service.load_contract_bundle()
    contract_loads = 0
    projection_loads = 0

    def recording_load() -> tuple[ContractDocument, PredicatesDocument, TransitionsDocument]:
        """Count contract loads while returning the validated test bundle."""
        nonlocal contract_loads
        contract_loads += 1
        return bundle

    def load_projection_record(
        _cls: object,
        _session: object,
        _purpose: str,
    ) -> QualifiedSharedPublication:
        """Count published projection loads while returning the bounded test revision."""
        nonlocal projection_loads
        projection_loads += 1
        return qualified

    monkeypatch.setattr(relationship_index_service, "load_contract_bundle", recording_load)
    monkeypatch.setattr(
        ScopedSharedPublicationRepository,
        "latest_qualified_shared_publication_record",
        classmethod(load_projection_record),
    )
    first_graph = AssetRelationshipGraph()
    replacement_graph = AssetRelationshipGraph()

    assert relationship_index_service.load_governed_relationship_index(first_graph) == {}
    assert relationship_index_service.load_governed_relationship_index(first_graph) == {}
    assert relationship_index_service.load_governed_relationship_index(replacement_graph) == {}
    assert projection_loads == 2
    assert contract_loads == 1


@pytest.mark.unit
def test_cache_primed_read_is_refreshed_after_admin_publication(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """A cached metadata read is invalidated by successful admin publication."""
    graph = AssetRelationshipGraph()
    graph.relationships = {"BOND": [("ISSUER", "issuer_link", 0.9)]}
    monkeypatch.setattr(relationships_router, "get_graph", lambda: graph)
    monkeypatch.setattr(visualization_router, "get_graph", lambda: graph)

    state = {"assertion_id": "assertion-v1", "revision_id": "revision-v1"}
    now = datetime.now(tz=timezone.utc)

    def load_published_snapshot() -> relationship_index_service.PublishedRelationshipSnapshot:
        """Return currently published relationship metadata for cache behavior checks."""
        meta: relationship_index_service.GovernanceMetadata = {
            "assertion_id": state["assertion_id"],
            "governance_status": "governed",
            "revision_id": state["revision_id"],
            "scope_refs": ["financial.bond.issuer_reference@1"],
        }
        index: relationship_index_service.GovernedRelationshipIndex = {("BOND", "ISSUER", "issuer_link"): meta}
        publication = relationship_index_service.PublishedProjectionContext(
            publication_id="publication-test",
            revision_id=state["revision_id"],
            rebuild_job_id="job-test",
            execution_id="exec-test",
            published_at=now,
            purpose="financial_graph_current_view",
            effective_at=now,
            known_at=now,
            contract_version="contract.v1",
            projector_version="projector.v1",
            edge_set_hash="0" * 64,
            projection_hash="1" * 64,
            governed_scopes=(),
        )
        bindings = {
            ("BOND", "ISSUER", "issuer_link"): relationship_index_service.ProjectionEdgeBinding(
                projection_edge_id="projection-edge-test",
                orientation="canonical",
                metadata=index[("BOND", "ISSUER", "issuer_link")],
            )
        }
        return relationship_index_service.PublishedRelationshipSnapshot(
            publication=publication,
            governance_index=index,
            projection_bindings=bindings,
        )

    monkeypatch.setattr(
        relationship_index_service,
        "_load_governed_relationship_snapshot_from_persistence",
        load_published_snapshot,
    )
    relationship_index_service.invalidate_governed_relationship_index_cache()

    first = client.get("/api/relationships")
    assert first.status_code == 200
    assert first.json()[0]["assertion_id"] == "assertion-v1"
    assert first.json()[0]["revision_id"] == "revision-v1"

    first_visualization = client.get("/api/visualization")
    assert first_visualization.status_code == 200
    assert first_visualization.json()["edges"][0]["assertion_id"] == "assertion-v1"
    assert first_visualization.json()["edges"][0]["revision_id"] == "revision-v1"
    state["assertion_id"] = "assertion-v2"
    state["revision_id"] = "revision-v2"

    session_mock = MagicMock()

    @contextmanager
    def fake_publication_transactions(*_args: object, **_kwargs: object):
        """Return a bounded publication context with no database dependency."""
        yield session_mock, None

    class _FakeAssertionRepository:
        """Minimal scoped shared publication repository double for finalize flow tests."""

        def __init__(self, _session: object, _authority: object) -> None:
            """Accept the session and shared scope dependencies used by the production facade."""

        def next_publication_time(self, _purpose: str) -> datetime:
            """Return the publication timestamp for this test double."""
            return datetime.now(tz=timezone.utc)

        def finalize_projection_publication(self, *_args: object, **_kwargs: object) -> SimpleNamespace:
            """Simulate successful projection publication."""
            return SimpleNamespace(
                publication_id="publication-v2",
                execution_id="exec-test",
                persisted=SimpleNamespace(revision_id="revision-v2"),
            )

    publication_graph = AssetRelationshipGraph()
    publication_graph.relationships = graph.relationships

    monkeypatch.setattr(graph_admin, "_verify_execution_state", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(graph_admin, "_publication_transactions", fake_publication_transactions)
    monkeypatch.setattr(graph_admin, "_guard_publication_lock", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(graph_admin, "ScopedSharedPublicationRepository", _FakeAssertionRepository)
    monkeypatch.setattr(graph_admin, "stage_graph_snapshot", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(graph_admin, "compute_repository_snapshot_hash", lambda *_args, **_kwargs: "0" * 64)
    monkeypatch.setattr(
        graph_admin,
        "_prepare_projection_publication",
        lambda *_args, **_kwargs: (
            SimpleNamespace(),
            publication_graph,
            SimpleNamespace(asset_count=1, relationship_count=1),
            tuple(sorted(publication_graph.assets)),
        ),
    )

    try:
        graph_admin._finalize_rebuild_success(
            session_factory=MagicMock(),
            job_id="job-test",
            execution_id="exec-test",
            graph=graph,
            source="real_data",
            job_started_at=0.0,
            lock_lost=threading.Event(),
            cancel_event=threading.Event(),
        )

        second = client.get("/api/relationships")
        assert second.status_code == 200
        assert second.json()[0]["assertion_id"] == "assertion-v2"
        assert second.json()[0]["revision_id"] == "revision-v2"

        second_visualization = client.get("/api/visualization")
        assert second_visualization.status_code == 200
        assert second_visualization.json()["edges"][0]["assertion_id"] == "assertion-v2"
        assert second_visualization.json()["edges"][0]["revision_id"] == "revision-v2"
    finally:
        from api.graph_lifecycle import reset_graph

        reset_graph()


@pytest.mark.unit
@pytest.mark.parametrize(
    "case",
    [
        _GovernanceRouteCase(relationships_router, "/api/relationships"),
        _GovernanceRouteCase(visualization_router, "/api/visualization"),
    ],
    ids=["relationships", "visualization"],
)
def test_governance_failure_reaches_route_error_handler(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    case: _GovernanceRouteCase,
) -> None:
    """Public graph routes convert governance-loader failures to bounded 500s."""

    def fail_governance_load(_graph: AssetRelationshipGraph) -> None:
        """Simulate a governance persistence or contract outage."""
        raise RuntimeError("governance load failed")

    attribute_name = (
        "load_governed_relationship_snapshot"
        if case.route_module is visualization_router
        else "load_governed_relationship_index"
    )
    monkeypatch.setattr(case.route_module, attribute_name, fail_governance_load)

    response = client.get(case.path)
    _assert_error_response(response, 500, "An internal error occurred. Please try again later.")


@pytest.mark.unit
@pytest.mark.parametrize("path", ["/api/relationships", "/api/visualization"])
def test_invalid_governance_url_returns_service_unavailable(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """Malformed configured governance persistence fails closed with a 503."""
    settings = SimpleNamespace(asset_graph_database_url="not a database url", database_url=None)
    monkeypatch.setattr(relationship_index_service, "get_graph_lifecycle_settings", lambda: settings)

    response = client.get(path)

    _assert_error_response(response, 503, "Graph persistence database is misconfigured")


@pytest.mark.unit
def test_bidirectional_governed_edge_indexes_both_runtime_directions() -> None:
    """A canonical bidirectional projection enriches both runtime graph directions."""
    edge = SimpleNamespace(
        source_id="BOND",
        target_id="ISSUER",
        edge_type="issuer_link",
        direction="bidirectional",
        assertion_id="assertion-test",
    )
    now = datetime.now(tz=timezone.utc)
    persisted = cast(
        PersistedProjectionRevision,
        SimpleNamespace(
            revision_id="revision-test",
            edge_ids=("projection-edge-id",),
            revision=SimpleNamespace(
                purpose="financial_graph_current_view",
                effective_at=now,
                known_at=now,
                contract_version="contract.v1",
                projector_version="projector.v1",
                edge_set_hash="0" * 64,
                projection_hash="1" * 64,
                edges=(edge,),
                governed_scopes=(SimpleNamespace(predicate_id="predicate-test"),),
            ),
        ),
    )
    predicates = SimpleNamespace(
        predicates=(
            SimpleNamespace(
                id="predicate-test",
                projection=SimpleNamespace(edge_type="issuer_link"),
            ),
        )
    )
    publication = relationship_index_service.PublishedProjectionContext(
        publication_id="publication-test",
        revision_id="revision-test",
        rebuild_job_id="job-test",
        execution_id="exec-test",
        published_at=now,
        purpose="financial_graph_current_view",
        effective_at=now,
        known_at=now,
        contract_version="contract.v1",
        projector_version="projector.v1",
        edge_set_hash="0" * 64,
        projection_hash="1" * 64,
        governed_scopes=(),
    )

    snapshot = relationship_index_service._published_relationship_snapshot(
        persisted,
        publication,
        cast(PredicatesDocument, predicates),
        {"assertion-test": "predicate-test"},
    )
    index = snapshot.governance_index

    assert index[("BOND", "ISSUER", "issuer_link")] == index[("ISSUER", "BOND", "issuer_link")]
    assert index[("ISSUER", "BOND", "issuer_link")]["assertion_id"] == "assertion-test"


@pytest.mark.unit
def test_legacy_relationship_and_visualization_payloads_omit_new_optional_fields(client: TestClient) -> None:
    """Legacy graph payloads omit every optional governance field."""
    relationships = client.get("/api/relationships")
    assert relationships.status_code == 200
    if relationships.json():
        row = relationships.json()[0]
        assert "assertion_id" not in row
        assert "governance_status" not in row
        assert "revision_id" not in row
        assert "scope_refs" not in row

    visualization = client.get("/api/visualization")
    assert visualization.status_code == 200
    if visualization.json()["edges"]:
        edge = visualization.json()["edges"][0]
        assert "assertion_id" not in edge
        assert "governance_status" not in edge
        assert "revision_id" not in edge
        assert "scope_refs" not in edge


@pytest.mark.unit
def test_in_flight_load_from_prior_generation_cannot_restore_stale_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An in-flight pre-invalidation load cannot satisfy later-generation reads."""
    graph = AssetRelationshipGraph()
    load_started = threading.Event()
    release_stale_load = threading.Event()

    stale_index: relationship_index_service.GovernedRelationshipIndex = {
        ("BOND", "ISSUER", "issuer_link"): {
            "assertion_id": "assertion-v1",
            "governance_status": "governed",
            "revision_id": "revision-v1",
            "scope_refs": ["financial.bond.issuer_reference@1"],
        }
    }
    fresh_index: relationship_index_service.GovernedRelationshipIndex = {
        ("BOND", "ISSUER", "issuer_link"): {
            "assertion_id": "assertion-v2",
            "governance_status": "governed",
            "revision_id": "revision-v2",
            "scope_refs": ["financial.bond.issuer_reference@1"],
        }
    }

    persistence_loads = 0
    worker_results: list[relationship_index_service.GovernedRelationshipIndex] = []
    worker_errors: list[Exception] = []

    def load_from_persistence() -> relationship_index_service.PublishedRelationshipSnapshot:
        """Block first persistence read and return fresh governed snapshots thereafter."""
        nonlocal persistence_loads
        persistence_loads += 1

        if persistence_loads == 1:
            load_started.set()
            if not release_stale_load.wait(timeout=5):
                raise TimeoutError("Timed out waiting to release stale load")
            return relationship_index_service.PublishedRelationshipSnapshot(
                publication=None,
                governance_index=stale_index,
                projection_bindings={},
            )

        return relationship_index_service.PublishedRelationshipSnapshot(
            publication=None,
            governance_index=fresh_index,
            projection_bindings={},
        )

    def run_in_flight_load() -> None:
        """Capture the result or exception from the pre-invalidation load."""
        try:
            worker_results.append(relationship_index_service.load_governed_relationship_index(graph))
        except Exception as exc:  # pragma: no cover - asserted below
            worker_errors.append(exc)

    monkeypatch.setattr(
        relationship_index_service,
        "_load_governed_relationship_snapshot_from_persistence",
        load_from_persistence,
    )

    # Begin from an empty cache and a known current generation.
    relationship_index_service.invalidate_governed_relationship_index_cache()

    loader = threading.Thread(target=run_in_flight_load, daemon=True)
    loader.start()

    try:
        assert load_started.wait(timeout=5), "The pre-invalidation persistence load did not start"

        # Advance the generation while the old-generation load is still blocked.
        relationship_index_service.invalidate_governed_relationship_index_cache()

        # Allow the stale load to finish after invalidation.
        release_stale_load.set()
        loader.join(timeout=5)

        assert not loader.is_alive(), "The in-flight loader did not terminate"
        assert worker_errors == []
        assert worker_results == [stale_index]
        assert persistence_loads == 1

        # The stale result may complete for its original caller, but it must not
        # satisfy a read made against the new cache generation.
        assert relationship_index_service.load_governed_relationship_index(graph) == fresh_index
        assert persistence_loads == 2

        # Confirm that the fresh result, rather than the stale result, is cached.
        assert relationship_index_service.load_governed_relationship_index(graph) == fresh_index
        assert persistence_loads == 2
    finally:
        release_stale_load.set()
        loader.join(timeout=5)
        relationship_index_service.invalidate_governed_relationship_index_cache()


@pytest.mark.unit
@pytest.mark.parametrize("path", ["/api/relationships", "/api/visualization"])
def test_validation_error_in_governance_persistence_returns_503(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """A ValidationError during governance load fails closed with a 503."""
    from src.governance.relationship_assertion import ValidationError

    settings = SimpleNamespace(
        asset_graph_database_url="sqlite:///durable_test.db",
        database_url=None,
        env="development",
        vercel_env=None,
    )
    monkeypatch.setattr(relationship_index_service, "get_graph_lifecycle_settings", lambda: settings)
    monkeypatch.setattr(
        relationship_index_service,
        "_runtime_graph_publication_binding",
        lambda graph: (False, None),
    )

    def mock_latest_published_projection_record(*args: object, **kwargs: object) -> None:
        """Mock function to simulate raising ValidationError when retrieving the latest published projection record."""
        raise ValidationError("inconsistent publication data")

    monkeypatch.setattr(
        ScopedSharedPublicationRepository,
        "latest_qualified_shared_publication_record",
        classmethod(mock_latest_published_projection_record),
    )
    relationship_index_service.invalidate_governed_relationship_index_cache()

    try:
        response = client.get(path)
        _assert_error_response(response, 503, "Graph publication metadata is inconsistent")
    finally:
        relationship_index_service.invalidate_governed_relationship_index_cache()


@pytest.mark.unit
@pytest.mark.parametrize("path", ["/api/relationships", "/api/visualization"])
def test_pydantic_validation_error_in_governance_persistence_returns_503(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """A Pydantic ValidationError during governance load fails closed with a 503."""
    from pydantic import BaseModel
    from pydantic import ValidationError as PydanticValidationError

    settings = SimpleNamespace(
        asset_graph_database_url="sqlite:///durable_test.db",
        database_url=None,
        env="development",
        vercel_env=None,
    )
    monkeypatch.setattr(relationship_index_service, "get_graph_lifecycle_settings", lambda: settings)
    monkeypatch.setattr(
        relationship_index_service,
        "_runtime_graph_publication_binding",
        lambda graph: (False, None),
    )

    class Dummy(BaseModel):
        """Dummy Pydantic model used to test validation error handling."""

        x: int

    # Capture the PydanticValidationError into a separate variable to prevent Python
    # from deleting the variable when exiting the except block
    captured_err: PydanticValidationError | None = None
    try:
        Dummy(x="invalid")  # type: ignore[arg-type]
    except PydanticValidationError as err:
        captured_err = err

    assert captured_err is not None

    def mock_latest_published_projection_record(*args: object, **kwargs: object) -> None:
        """Raise the captured Pydantic ValidationError to exercise 503 mapping."""
        raise captured_err

    monkeypatch.setattr(
        ScopedSharedPublicationRepository,
        "latest_qualified_shared_publication_record",
        classmethod(mock_latest_published_projection_record),
    )
    relationship_index_service.invalidate_governed_relationship_index_cache()

    try:
        response = client.get(path)
        _assert_error_response(response, 503, "Graph publication metadata is inconsistent")
    finally:
        relationship_index_service.invalidate_governed_relationship_index_cache()
