"""Deterministic isolated tests for the FARDB persisted-graph snapshot attestation gate.

Tests all gate invariants:
- Clean installation classification
- Successful publication & verified startup
- Tampered asset detection
- Tampered relationship detection
- Tampered regulatory event detection
- Same-count asset substitution rejection
- Missing publication rejection
- Missing attestation digest rejection
- Mismatched rebuild execution identity rejection
- Mismatched job/publication digest rejection
- Transaction rollback on failure
- Coordination failure isolation in split persistence
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update

from api.graph_lifecycle_providers import (
    SnapshotProvenanceClassification,
    _load_persisted_graph_from_configured_store,
    get_verified_binding_for_loaded_graph,
    load_persisted_graph_if_available,
    stage_graph_snapshot,
)
from src.data.database import init_db
from src.data.db_models import AssetORM, AssetRelationshipORM, RebuildJobORM, RegulatoryEventORM
from src.data.relationship_assertion_db_models import (
    RelationshipProjectionPublicationORM,
    RelationshipProjectionRevisionORM,
)
from src.data.relationship_assertion_repository import (
    FinalizeProjectionPublicationRequest,
    RelationshipAssertionRepository,
)
from src.data.relationship_projection_persistence import PersistProjectionRequest
from src.data.repository import AssetGraphRepository
from src.governance.relationship_assertion_contract import load_contract_bundle
from src.logic.asset_graph import AssetRelationshipGraph
from src.logic.relationship_projection import ProjectRequest, project
from src.logic.snapshot_attestation import (
    ATTESTATION_VERSION_V2,
    CanonicalizationValidationError,
    compute_graph_snapshot_hash,
    compute_repository_snapshot_hash,
)
from src.models.financial_models import AssetClass, Equity
from tests.helpers.snapshot_attestation_fixtures import (
    create_sample_test_graph,
    publish_test_graph_snapshot,
    setup_disposable_sqlite_db,
)

pytestmark = pytest.mark.unit

UTC = timezone.utc


def _create_sample_test_graph() -> AssetRelationshipGraph:
    """Create a deterministic graph with assets, relationships, and regulatory events."""
    return create_sample_test_graph()


def _setup_disposable_db(tmp_path: Path) -> tuple[str, Any]:
    """Initialize a disposable SQLite test database."""
    return setup_disposable_sqlite_db(tmp_path, "test_gate")


_UNSET = object()


def _publish_sample_graph(
    session_factory: Any,
    graph: AssetRelationshipGraph,
    *,
    job_id: str = "job-001",
    execution_id: str = "exec-001",
    publication_execution_id: Any = _UNSET,
    custom_snapshot_sha256: Any = _UNSET,
    attestation_version: str = "v2",
) -> str:
    """Helper to atomically persist a graph, rebuild job, and projection publication."""
    if publication_execution_id is _UNSET and custom_snapshot_sha256 is _UNSET and attestation_version == "v2":
        with session_factory() as session:
            digest = publish_test_graph_snapshot(
                session,
                graph,
                job_id=job_id,
                execution_id=execution_id,
                duration_ms=100,
            )
            session.commit()
            return digest

    now = datetime.now(UTC)
    with session_factory() as session:
        # 1. Create running job
        job = RebuildJobORM(
            job_id=job_id,
            requested_by="test-operator",
            status="running",
            source="test",
            created_at=now,
            updated_at=now,
            started_at=now,
            execution_id=execution_id,
        )
        session.add(job)
        session.commit()

    with session_factory() as session:
        stage_graph_snapshot(session, graph)
        session.flush()
        computed_sha = compute_repository_snapshot_hash(
            AssetGraphRepository(session), attestation_version=attestation_version
        )
        effective_sha = computed_sha if custom_snapshot_sha256 is _UNSET else custom_snapshot_sha256

        revision = project(
            ProjectRequest(
                assertions=(),
                events=(),
                evidence=(),
                evidence_links=(),
                predicate_registry=load_contract_bundle()[1],
                purpose="financial_graph_current_view",
                effective_at=now,
                known_at=now,
            )
        )
        assertion_repo = RelationshipAssertionRepository(session)
        if publication_execution_id is _UNSET:
            assertion_repo.finalize_projection_publication(
                FinalizeProjectionPublicationRequest(
                    asset_ids=tuple(sorted(graph.assets)),
                    projection=PersistProjectionRequest(
                        revision=revision,
                        revision_id=f"rev-{uuid4().hex[:8]}",
                        created_at=now,
                    ),
                    rebuild_job_id=job_id,
                    execution_id=execution_id,
                    node_count=len(graph.assets),
                    edge_count=sum(len(edges) for edges in graph.relationships.values()),
                    duration_ms=100,
                    published_at=now,
                    snapshot_sha256=effective_sha,
                    snapshot_attestation_version=attestation_version,
                ),
                pre_success_check=lambda: None,
                pre_commit_check=lambda: None,
            )
        else:
            persisted = assertion_repo.persist_projection_revision(
                PersistProjectionRequest(
                    revision=revision,
                    revision_id=f"rev-{uuid4().hex[:8]}",
                    created_at=now,
                )
            )
            graph_repo = AssetGraphRepository(session)
            graph_repo.mark_rebuild_job_succeeded(
                job_id,
                execution_id=execution_id,
                node_count=len(graph.assets),
                edge_count=sum(len(edges) for edges in graph.relationships.values()),
                duration_ms=100,
                snapshot_sha256=effective_sha,
                snapshot_attestation_version=attestation_version,
            )
            session.add(
                RelationshipProjectionPublicationORM(
                    id=str(uuid4()),
                    revision_id=persisted.revision_id,
                    rebuild_job_id=job_id,
                    execution_id=publication_execution_id,
                    published_at=now,
                    snapshot_sha256=effective_sha,
                    snapshot_attestation_version=attestation_version,
                )
            )
        session.commit()

    return effective_sha


def test_clean_installation_classification(tmp_path: Path) -> None:
    """Clean installation with no assets and no publications returns None."""
    db_url, _ = _setup_disposable_db(tmp_path)
    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is None
    assert load_persisted_graph_if_available(db_url) is None


def test_invalid_canonical_data_rejects_snapshot_without_retry(tmp_path: Path) -> None:
    """Invalid persisted entities must fail closed and retain the contamination classification."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    _publish_sample_graph(session_factory, _create_sample_test_graph())

    with (
        patch.object(
            AssetGraphRepository,
            "load_graph_with_attestation_hash",
            side_effect=CanonicalizationValidationError("invalid entity"),
        ) as load,
        patch("api.graph_lifecycle_providers.log_event") as log,
    ):
        assert _load_persisted_graph_from_configured_store(db_url) is None

    load.assert_called_once()
    event = log.call_args.args[2]
    assert event.metadata["classification"] == SnapshotProvenanceClassification.CONTAMINATION.value


def test_v2_valuation_attestation_survives_startup_validation(tmp_path: Path) -> None:
    """A v2 publication validates using its stored canonicalization version."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    assert isinstance(graph.assets["AAPL"], Equity)
    graph.assets["AAPL"].forward_pe_ratio = 24.2
    graph.assets["AAPL"].peg_ratio = 1.6
    graph.assets["AAPL"].price_to_sales_ratio = 8.4
    graph.assets["AAPL"].price_to_book_ratio = 10.2
    graph.assets["AAPL"].eps_growth_next_year = 0.13
    graph.assets["AAPL"].eps_growth_next_5_years = 0.09
    _publish_sample_graph(session_factory, graph, attestation_version=ATTESTATION_VERSION_V2)

    loaded = _load_persisted_graph_from_configured_store(db_url)

    assert loaded is not None
    assert isinstance(loaded.assets["AAPL"], Equity)
    assert loaded.assets["AAPL"].peg_ratio == pytest.approx(1.6)
    assert loaded.assets["AAPL"].price_to_sales_ratio == pytest.approx(8.4)
    assert loaded.assets["AAPL"].forward_pe_ratio == pytest.approx(24.2)
    assert loaded.assets["AAPL"].price_to_book_ratio == pytest.approx(10.2)
    assert loaded.assets["AAPL"].eps_growth_next_year == pytest.approx(0.13)
    assert loaded.assets["AAPL"].eps_growth_next_5_years == pytest.approx(0.09)


def test_authenticated_v1_legacy_publication_reloads(tmp_path: Path) -> None:
    """Upgrade a v1-attested publication and serve its verified original graph."""
    db_url, factory = _setup_disposable_db(tmp_path)
    with factory.begin() as session:
        engine = session.get_bind()
        session.execute(text("DROP TABLE publication_asset_membership"))
    digest = _publish_sample_graph(
        factory, _create_sample_test_graph(), publication_execution_id="exec-001", attestation_version="v1"
    )
    with factory() as session:
        publication = session.scalars(select(RelationshipProjectionPublicationORM)).one()
        original_binding = (
            publication.id,
            publication.revision_id,
            publication.rebuild_job_id,
            publication.execution_id,
        )
        assert publication.snapshot_attestation_version == "v1"
        assert publication.snapshot_sha256 == digest

    assert init_db(engine, upgrade_membership=True) == 1

    loaded = load_persisted_graph_if_available(db_url)
    assert loaded is not None
    assert compute_graph_snapshot_hash(loaded, attestation_version="v1") == digest
    binding = get_verified_binding_for_loaded_graph(loaded)
    assert binding is not None
    assert (
        binding.publication_id,
        binding.revision_id,
        binding.rebuild_job_id,
        binding.execution_id,
    ) == original_binding
    with factory() as session:
        assert session.execute(
            text(
                "SELECT record_kind, snapshot_attestation_version, snapshot_sha256, asset_ids_json "
                "FROM publication_asset_membership"
            )
        ).one() == ("legacy_marker", "v1", digest, None)


def test_mismatched_publication_attestation_version_fails_closed(tmp_path: Path) -> None:
    """Publication and rebuild job must bind the same canonicalization version."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    _publish_sample_graph(session_factory, _create_sample_test_graph())
    with session_factory() as session:
        session.execute(update(RebuildJobORM).values(snapshot_attestation_version="v1"))
        session.commit()

    assert _load_persisted_graph_from_configured_store(db_url) is None


def test_successful_publication_and_verified_startup(tmp_path: Path) -> None:
    """Properly published graph passes provenance gate and reloads successfully."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    digest = _publish_sample_graph(session_factory, graph)

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is not None
    assert len(loaded.assets) == 2
    assert "AAPL" in loaded.assets
    assert "MSFT" in loaded.assets
    assert compute_graph_snapshot_hash(loaded, attestation_version="v2") == digest

    # Also test through public boundary load_persisted_graph_if_available
    available = load_persisted_graph_if_available(db_url)
    assert available is not None
    assert compute_graph_snapshot_hash(available, attestation_version="v2") == digest


def test_tampered_asset_rejected(tmp_path: Path) -> None:
    """Mutating an asset property in the database breaks attestation and fails closed."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    _publish_sample_graph(session_factory, graph)

    # Tamper with asset price in database
    with session_factory() as session:
        session.execute(update(AssetORM).where(AssetORM.id == "AAPL").values(price=999.99))
        session.commit()

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is None
    assert load_persisted_graph_if_available(db_url) is None


def test_tampered_relationship_rejected(tmp_path: Path) -> None:
    """Mutating relationship strength in the database breaks attestation and fails closed."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    _publish_sample_graph(session_factory, graph)

    # Tamper with relationship strength in database
    with session_factory() as session:
        session.execute(
            update(AssetRelationshipORM).where(AssetRelationshipORM.source_asset_id == "AAPL").values(strength=0.99)
        )
        session.commit()

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is None
    assert load_persisted_graph_if_available(db_url) is None


def test_tampered_event_rejected(tmp_path: Path) -> None:
    """Mutating regulatory event description in the database breaks attestation and fails closed."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    _publish_sample_graph(session_factory, graph)

    # Tamper with regulatory event in database
    with session_factory() as session:
        session.execute(
            update(RegulatoryEventORM)
            .where(RegulatoryEventORM.id == "REG-001")
            .values(description="Altered description")
        )
        session.commit()

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is None
    assert load_persisted_graph_if_available(db_url) is None


def test_same_count_substitution_rejected(tmp_path: Path) -> None:
    """Replacing an asset with another asset of identical size/count fails attestation."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    _publish_sample_graph(session_factory, graph)

    # Substitute MSFT with GOOG (same count: 2 assets) while maintaining FK integrity
    with session_factory() as session:
        goog = AssetORM(
            id="GOOG",
            symbol="GOOG",
            name="Alphabet Inc.",
            asset_class="Equity",
            sector="Technology",
            price=150.0,
            market_cap=2000000000000.0,
            currency="USD",
        )
        session.add(goog)
        session.flush()

        session.execute(
            update(AssetRelationshipORM)
            .where(AssetRelationshipORM.source_asset_id == "MSFT")
            .values(source_asset_id="GOOG")
        )
        session.execute(
            update(AssetRelationshipORM)
            .where(AssetRelationshipORM.target_asset_id == "MSFT")
            .values(target_asset_id="GOOG")
        )
        session.flush()

        msft = session.get(AssetORM, "MSFT")
        if msft:
            session.delete(msft)
        session.commit()

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is None
    assert load_persisted_graph_if_available(db_url) is None


def test_missing_publication_rejected(tmp_path: Path) -> None:
    """Persisted assets without any publication record fail closed with missing provenance."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()

    # Save graph but do NOT publish
    with session_factory() as session:
        repo = AssetGraphRepository(session)
        repo.save_graph(graph)
        session.commit()

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is None
    assert load_persisted_graph_if_available(db_url) is None


def test_missing_attestation_digest_rejected(tmp_path: Path) -> None:
    """A legacy publication row lacking snapshot_sha256 fails closed."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    # Publish with empty/null digest (simulating legacy data)
    _publish_sample_graph(session_factory, graph, custom_snapshot_sha256="", publication_execution_id="exec-001")

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is None
    assert load_persisted_graph_if_available(db_url) is None


@pytest.mark.parametrize("digest", ["", "short", "g" * 64])
def test_invalid_publication_digest_cannot_mark_job_succeeded(tmp_path: Path, digest: str) -> None:
    from src.data.relationship_assertion_repository import ValidationError

    _, sessions = _setup_disposable_db(tmp_path)
    with pytest.raises(ValidationError, match="SHA-256"):
        _publish_sample_graph(sessions, _create_sample_test_graph(), custom_snapshot_sha256=digest)
    with sessions() as session:
        assert session.get(RebuildJobORM, "job-001").status == "running"
        assert session.execute(select(RelationshipProjectionPublicationORM)).first() is None


def test_legacy_publication_allows_rebuild_without_serving_old_graph(tmp_path: Path, monkeypatch) -> None:
    from api import app_factory, graph_lifecycle
    from api.graph_lifecycle_providers import AuthoritativeGraphUnavailableError

    url, sessions = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    _publish_sample_graph(sessions, graph, custom_snapshot_sha256=None, publication_execution_id="exec-001")
    monkeypatch.setenv("ASSET_GRAPH_DATABASE_URL", url)
    graph_lifecycle.reset_graph()
    try:
        app_factory._initialize_startup_graph(False, False)
        with pytest.raises(AuthoritativeGraphUnavailableError):
            graph_lifecycle.get_graph()
        _publish_sample_graph(sessions, graph, job_id="new-job", execution_id="new-execution")
        restored = load_persisted_graph_if_available(url)
        assert restored is not None
        assert compute_graph_snapshot_hash(restored, attestation_version="v2") == compute_graph_snapshot_hash(
            graph, attestation_version="v2"
        )
    finally:
        graph_lifecycle.reset_graph()


def test_mismatched_rebuild_identity_rejected(tmp_path: Path) -> None:
    """Publication with mismatched execution_id relative to rebuild_jobs fails closed."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    _publish_sample_graph(session_factory, graph)

    # Tamper with rebuild job execution_id
    with session_factory() as session:
        session.execute(update(RebuildJobORM).values(execution_id="wrong-exec-id"))
        session.commit()

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is None
    assert load_persisted_graph_if_available(db_url) is None


def test_missing_publication_execution_id_rejected(tmp_path: Path) -> None:
    """Publication with null execution_id fails closed."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    _publish_sample_graph(session_factory, graph, publication_execution_id=None)

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is None
    assert load_persisted_graph_if_available(db_url) is None


def test_missing_rebuild_job_execution_id_rejected(tmp_path: Path) -> None:
    """Rebuild job with null execution_id fails closed."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    _publish_sample_graph(session_factory, graph)

    with session_factory() as session:
        session.execute(update(RebuildJobORM).values(execution_id=None))
        session.commit()

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is None
    assert load_persisted_graph_if_available(db_url) is None


def test_both_missing_execution_id_rejected(tmp_path: Path) -> None:
    """Both publication and rebuild job with null execution_id fail closed."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    _publish_sample_graph(session_factory, graph, publication_execution_id=None)

    with session_factory() as session:
        session.execute(update(RebuildJobORM).values(execution_id=None))
        session.commit()

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is None
    assert load_persisted_graph_if_available(db_url) is None


def test_unequal_non_null_execution_ids_rejected(tmp_path: Path) -> None:
    """Unequal non-null execution IDs between publication and rebuild job fail closed."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    _publish_sample_graph(
        session_factory,
        graph,
        execution_id="exec-job-side",
        publication_execution_id="exec-pub-side",
    )

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is None
    assert load_persisted_graph_if_available(db_url) is None


def test_blank_execution_id_rejected(tmp_path: Path) -> None:
    """Blank or whitespace-only execution_id fails closed."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    _publish_sample_graph(
        session_factory,
        graph,
        execution_id="   ",
        publication_execution_id="   ",
    )

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is None
    assert load_persisted_graph_if_available(db_url) is None


@pytest.mark.parametrize("job_digest", [None, "", "0" * 64])
def test_mismatched_job_snapshot_sha256_rejected(tmp_path: Path, job_digest: str | None) -> None:
    """Job snapshot_sha256 differing from publication snapshot_sha256 fails closed."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    _publish_sample_graph(session_factory, graph)

    # Tamper with job snapshot_sha256
    with session_factory() as session:
        session.execute(update(RebuildJobORM).values(snapshot_sha256=job_digest))
        session.commit()

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is None
    assert load_persisted_graph_if_available(db_url) is None


def test_rollback_on_publication_failure(tmp_path: Path) -> None:
    """Simulated exception during publication rolls back graph rows and publication atomically."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()

    from api.routers.graph_admin import _publication_transactions

    def fail_before_commit() -> None:
        raise RuntimeError("Simulated publication error")

    with (
        pytest.raises(RuntimeError, match="Simulated publication error"),
        _publication_transactions(
            session_factory, None, coordination_is_domain=True, pre_domain_commit=fail_before_commit
        ) as (domain, _),
    ):
        publish_test_graph_snapshot(domain, graph)

    with session_factory() as session:
        for model in (AssetORM, RebuildJobORM, RelationshipProjectionPublicationORM, RelationshipProjectionRevisionORM):
            assert session.execute(select(model)).first() is None

    # Gate still fails closed cleanly
    assert _load_persisted_graph_from_configured_store(db_url) is None


def test_coordination_finalization_failure_resilience(tmp_path: Path) -> None:
    """In split persistence, coordination lease renewal failure after domain commit preserves durable graph."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()
    from api.routers.graph_admin import _publication_transactions

    coordination = session_factory()
    with patch.object(coordination, "commit", side_effect=RuntimeError("lease renewal failed")) as commit:
        with _publication_transactions(session_factory, lambda: coordination, coordination_is_domain=False) as (
            domain,
            _,
        ):
            digest = publish_test_graph_snapshot(domain, graph)
        commit.assert_called_once()

    loaded = _load_persisted_graph_from_configured_store(db_url)
    assert loaded is not None
    assert compute_graph_snapshot_hash(loaded, attestation_version="v2") == digest


def test_interleaved_publication_rollover_preserves_consistent_snapshot(tmp_path: Path) -> None:
    """A publication commit interleaved between publication query and graph loading does not produce a torn read."""
    db_url, session_factory = setup_disposable_sqlite_db(tmp_path, "test_concurrency", wal_mode=True)

    # 1. Publish Generation 1
    graph_1 = _create_sample_test_graph()
    digest_1 = _publish_sample_graph(session_factory, graph_1, job_id="job-1", execution_id="exec-1")

    # 2. Build Generation 2
    graph_2 = AssetRelationshipGraph()
    e2 = Equity(
        id="GOOGL",
        symbol="GOOGL",
        name="Alphabet Inc.",
        asset_class=AssetClass.EQUITY,
        sector="Technology",
        price=175.0,
        currency="USD",
    )
    graph_2.add_asset(e2)

    original_load = AssetGraphRepository.load_graph_with_attestation_hash
    interleaved_publish_executed = False

    def hook_load(self: AssetGraphRepository, *, attestation_version: str = "v1") -> tuple[AssetRelationshipGraph, str]:
        nonlocal interleaved_publish_executed
        if not interleaved_publish_executed:
            interleaved_publish_executed = True
            _publish_sample_graph(session_factory, graph_2, job_id="job-2", execution_id="exec-2")
        return original_load(self, attestation_version=attestation_version)

    with patch.object(AssetGraphRepository, "load_graph_with_attestation_hash", hook_load):
        loaded = _load_persisted_graph_from_configured_store(db_url)

    assert interleaved_publish_executed is True
    assert loaded is not None
    assert compute_graph_snapshot_hash(loaded, attestation_version="v2") == digest_1
    assert "AAPL" in loaded.assets
    assert "GOOGL" not in loaded.assets


def test_publication_rollover_after_verification_cannot_alter_returned_graph(tmp_path: Path) -> None:
    """Once verified, publication rollover cannot alter the returned in-memory graph object."""
    db_url, session_factory = setup_disposable_sqlite_db(tmp_path, "test_concurrency_after_verify", wal_mode=True)

    graph_1 = _create_sample_test_graph()
    digest_1 = _publish_sample_graph(session_factory, graph_1, job_id="job-1", execution_id="exec-1")

    graph_2 = AssetRelationshipGraph()
    e2 = Equity(
        id="NVDA",
        symbol="NVDA",
        name="NVIDIA Corp.",
        asset_class=AssetClass.EQUITY,
        sector="Technology",
        price=900.0,
        currency="USD",
    )
    graph_2.add_asset(e2)

    original_load = AssetGraphRepository.load_graph_with_attestation_hash
    interleaved_after_verify = False

    def hook_load_after_verify(
        self: AssetGraphRepository, *, attestation_version: str = "v1"
    ) -> tuple[AssetRelationshipGraph, str]:
        nonlocal interleaved_after_verify
        res = original_load(self, attestation_version=attestation_version)
        if not interleaved_after_verify:
            interleaved_after_verify = True
            # Publish Generation 2 to persistent store right after graph 1 is loaded and hashed
            _publish_sample_graph(session_factory, graph_2, job_id="job-2", execution_id="exec-2")
        return res

    with patch.object(AssetGraphRepository, "load_graph_with_attestation_hash", hook_load_after_verify):
        loaded = _load_persisted_graph_from_configured_store(db_url)

    assert interleaved_after_verify is True
    assert loaded is not None
    assert compute_graph_snapshot_hash(loaded, attestation_version="v2") == digest_1
    assert "AAPL" in loaded.assets
    assert "NVDA" not in loaded.assets


def test_no_mixed_generation_graph_under_concurrency(tmp_path: Path) -> None:
    """Repeated concurrent publications and reads never return a mixed-generation graph."""
    db_url, session_factory = setup_disposable_sqlite_db(tmp_path, "test_concurrent_generations", wal_mode=True)

    g1 = _create_sample_test_graph()
    d1 = _publish_sample_graph(session_factory, g1, job_id="job-1", execution_id="exec-1")

    g2 = AssetRelationshipGraph()
    e2 = Equity(
        id="AMZN",
        symbol="AMZN",
        name="Amazon.com Inc.",
        asset_class=AssetClass.EQUITY,
        sector="Consumer Discretionary",
        price=185.0,
        currency="USD",
    )
    g2.add_asset(e2)
    d2 = compute_graph_snapshot_hash(g2, attestation_version="v2")

    stop_event = threading.Event()
    observed_graphs: list[AssetRelationshipGraph] = []
    lock = threading.Lock()

    def reader() -> None:
        while not stop_event.is_set():
            loaded = _load_persisted_graph_from_configured_store(db_url)
            if loaded is not None:
                with lock:
                    observed_graphs.append(loaded)

    t_reader = threading.Thread(target=reader)
    t_reader.start()

    for i in range(10):
        target = g2 if i % 2 == 0 else g1
        _publish_sample_graph(session_factory, target, job_id=f"job-gen-{i}", execution_id=f"exec-gen-{i}")

    stop_event.set()
    t_reader.join()

    assert len(observed_graphs) > 0
    for g in observed_graphs:
        h = compute_graph_snapshot_hash(g, attestation_version="v2")
        if h == d1:
            assert "AAPL" in g.assets
            assert "AMZN" not in g.assets
        elif h == d2:
            assert "AMZN" in g.assets
            assert "AAPL" not in g.assets
        else:
            pytest.fail(f"Torn/mixed generation graph detected with hash: {h}")


def test_staged_repository_digest_matches_loader_digest(tmp_path: Path) -> None:
    """Flushed staged rows compute the exact same attestation digest as loader verification."""
    db_url, session_factory = _setup_disposable_db(tmp_path)
    graph = _create_sample_test_graph()

    job_id = "job-symmetry-test"
    execution_id = "exec-symmetry-test"

    staged_digest = _publish_sample_graph(
        session_factory,
        graph,
        job_id=job_id,
        execution_id=execution_id,
    )

    with session_factory() as session:
        _loaded_graph, loaded_digest = AssetGraphRepository(session).load_graph_with_attestation_hash(
            attestation_version="v2"
        )
        assert loaded_digest == staged_digest

    store_loaded = _load_persisted_graph_from_configured_store(db_url)
    assert store_loaded is not None
    assert compute_graph_snapshot_hash(store_loaded, attestation_version="v2") == staged_digest
