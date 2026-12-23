"""End-to-end proof for atomic GRAC projection publication."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker

import api.main as api_main
import api.routers.graph_admin as graph_admin
from api import graph_lifecycle
from api.graph_lifecycle_providers import GraphLifecycleSettings
from api.main import reset_graph
from src.data.database import create_engine_from_url, create_session_factory, init_db
from src.data.db_models import RebuildJobORM, RebuildJobStatus
from src.data.relationship_assertion_db_models import (
    RelationshipProjectionPublicationORM,
    RelationshipProjectionRevisionORM,
)
from src.data.relationship_assertion_repository import (
    RelationshipAssertionRepository,
    RepositoryTransitionRequest,
)
from src.data.repository import AssetGraphRepository, CoordinationLockRepository, session_scope
from src.data.sample_data import create_sample_database
from src.data.scoped_assertion_repository import ScopedAssertionRepository
from src.governance.relationship_assertion import AssertionProposal, AuthorityContext, ValidationError
from src.logic.reconciliation_engine import RebuildCancelledError
from src.logic.snapshot_attestation import ATTESTATION_VERSION_V2, compute_graph_snapshot_hash

UTC = timezone.utc
PURPOSE = "financial_graph_current_view"
PREDICATE_ID = "financial.bond.issuer_reference@1"

pytestmark = pytest.mark.integration


@pytest.fixture
def publication_session_factory(tmp_path: Path) -> Iterator[sessionmaker]:
    """Create one durable SQLite database for publication/restart proof."""
    reset_graph()
    engine = create_engine_from_url(f"sqlite:///{tmp_path / 'grac-publication.db'}")
    init_db(engine)
    try:
        yield create_session_factory(engine)
    finally:
        reset_graph()
        engine.dispose()


def _authority(actor_id: str, role: str) -> AuthorityContext:
    """Build the test actor authority context."""
    return AuthorityContext(
        actor_id=actor_id,
        roles=frozenset({role}),  # type: ignore[arg-type]
        policy_version="grac.v1-policy",
        correlation_id="corr-publication",
    )


def _create_running_job(
    factory: sessionmaker,
    *,
    execution_id: str = "exec-publication",
    persist_graph: bool = True,
) -> str:
    """Create an owner-bound running rebuild with an optional prior snapshot."""
    with session_scope(factory) as session:
        repo = AssetGraphRepository(session)
        if persist_graph:
            repo.save_graph(create_sample_database())
        job_id = repo.create_rebuild_job(requested_by="integration-test")
        repo.mark_rebuild_job_running(job_id, execution_id)
        return job_id


def _finalize(
    factory: sessionmaker,
    job_id: str,
    **overrides: Any,
):
    """Invoke the production atomic publication boundary."""
    arguments: dict[str, Any] = {
        "session_factory": factory,
        "job_id": job_id,
        "execution_id": "exec-publication",
        "graph": create_sample_database(),
        "source": "real_data",
        "job_started_at": perf_counter(),
        "lock_lost": threading.Event(),
        "cancel_event": threading.Event(),
    }
    arguments.update(overrides)
    return graph_admin._finalize_rebuild_success(  # pylint: disable=protected-access
        **arguments,
    )


def _publication_count(session: Session) -> int:
    """Count durable projection publications."""
    count = session.execute(select(func.count()).select_from(RelationshipProjectionPublicationORM)).scalar_one()
    assert (
        session.scalar(text("SELECT count(*) FROM publication_asset_membership WHERE record_kind='sealed_v1'")) == count
    )
    return count


def _revision_count(session: Session) -> int:
    """Count durable projection revisions."""
    return session.execute(select(func.count()).select_from(RelationshipProjectionRevisionORM)).scalar_one()


def _canonical_relationships(relationships):
    """Return relationship tuples ordered for semantic snapshot comparison."""
    return {
        source_id: sorted(entries, key=lambda entry: (entry[0], entry[1], entry[2]))
        for source_id, entries in sorted(relationships.items())
    }


def test_empty_unestablished_store_preserves_legacy_graph_and_publishes_once(
    publication_session_factory: sessionmaker,
) -> None:
    """An empty unestablished assertion store leaves graph behaviour unchanged."""
    graph = create_sample_database()
    legacy_relationships = {source: list(entries) for source, entries in graph.relationships.items()}
    job_id = _create_running_job(publication_session_factory)

    response = _finalize(publication_session_factory, job_id, graph=graph)

    assert response.relationship_count == sum(len(entries) for entries in legacy_relationships.values())
    with session_scope(publication_session_factory) as session:
        job = session.get(RebuildJobORM, job_id)
        assert job is not None
        assert job.status == RebuildJobStatus.SUCCEEDED
        assert _publication_count(session) == 1
        assert _revision_count(session) == 1
        publication = session.execute(select(RelationshipProjectionPublicationORM)).scalar_one()
        assert publication.execution_id is not None
        assert publication.execution_id == job.execution_id
        assert publication.rebuild_job_id == job_id
        latest = RelationshipAssertionRepository(session).latest_published_projection(PURPOSE)
        assert latest is not None
        assert latest.revision.edges == ()
        assert latest.revision.governed_scopes == ()
        assert _canonical_relationships(AssetGraphRepository(session).load_graph().relationships) == (
            _canonical_relationships(legacy_relationships)
        )

    with pytest.raises(ValueError):
        _finalize(publication_session_factory, job_id)
    with session_scope(publication_session_factory) as session:
        assert _publication_count(session) == 1
        assert _revision_count(session) == 1


@pytest.mark.parametrize(
    ("execution_id", "expected_error"),
    [
        ("stale-owner", ValueError),
        (None, ValidationError),
        ("", ValidationError),
    ],
)
def test_invalid_publication_identity_rolls_back_everything(
    publication_session_factory: sessionmaker,
    execution_id: str | None,
    expected_error: type[Exception],
) -> None:
    """Null, empty, and mismatched identities cannot expose a candidate."""
    job_id = _create_running_job(publication_session_factory, execution_id="owner-execution")

    with pytest.raises(expected_error):
        _finalize(publication_session_factory, job_id, execution_id=execution_id)

    with session_scope(publication_session_factory) as session:
        job = session.get(RebuildJobORM, job_id)
        assert job is not None
        assert job.status == RebuildJobStatus.RUNNING
        assert _publication_count(session) == 0
        assert _revision_count(session) == 0


def test_dangling_assertion_endpoints_are_deferred_without_blocking_publication(
    publication_session_factory: sessionmaker,
) -> None:
    """Assertions outside the rebuilt asset universe stay dormant instead of violating graph FKs."""
    with session_scope(publication_session_factory) as session:
        repo = RelationshipAssertionRepository(session)
        repo.propose(
            AssertionProposal(
                assertion_id="assertion-missing-bond",
                predicate_id=PREDICATE_ID,
                subject_id="MISSING_BOND",
                object_id="AAPL",
                method_id="bond.issuer_id.resolution@1",
                proposition="AAPL is the issuer of a currently absent bond",
                effective_from=datetime.now(tz=UTC) - timedelta(days=1),
            ),
            _authority("actor-proposer", "proposer"),
            event_id="event-missing-proposed",
        )
        repo.transition(
            RepositoryTransitionRequest(
                assertion_id="assertion-missing-bond",
                to_state="Accepted",
                ctx=_authority("actor-determiner", "acceptor"),
                expected_sequence=1,
                rationale="independent determination",
                event_id="event-missing-accepted",
            )
        )

    job_id = _create_running_job(publication_session_factory)
    _finalize(publication_session_factory, job_id)

    with session_scope(publication_session_factory) as session:
        job = session.get(RebuildJobORM, job_id)
        latest = RelationshipAssertionRepository(session).latest_published_projection(PURPOSE)
        assert job is not None and job.status == RebuildJobStatus.SUCCEEDED
        assert latest is not None and latest.revision.edges == ()
        assert latest.revision.governed_scopes == ()
        restarted = AssetGraphRepository(session).load_graph()
        assert ("AAPL", "corporate_link", 0.9) in restarted.relationships["AAPL_BOND_2030"]
        assert _publication_count(session) == 1


def test_publication_time_is_monotonic_when_a_prior_worker_clock_is_ahead(
    publication_session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Database ordering keeps a later commit latest despite skewed prior publication time."""
    future_time = datetime.now(tz=UTC) + timedelta(days=1)
    original_next_time = RelationshipAssertionRepository.next_publication_time
    monkeypatch.setattr(
        RelationshipAssertionRepository,
        "next_publication_time",
        lambda _repo, _purpose: future_time,
    )
    first_job_id = _create_running_job(publication_session_factory)
    _finalize(publication_session_factory, first_job_id)
    monkeypatch.setattr(RelationshipAssertionRepository, "next_publication_time", original_next_time)

    second_job_id = _create_running_job(publication_session_factory, persist_graph=False)
    _finalize(publication_session_factory, second_job_id)

    with session_scope(publication_session_factory) as session:
        second = session.execute(
            select(RelationshipProjectionPublicationORM).where(
                RelationshipProjectionPublicationORM.rebuild_job_id == second_job_id
            )
        ).scalar_one()
        latest = RelationshipAssertionRepository(session).latest_published_projection(PURPOSE)
        assert second.published_at.replace(tzinfo=UTC) > future_time
        assert latest is not None and latest.revision_id == second.revision_id


def test_publication_guard_supports_a_separate_coordination_database(
    publication_session_factory: sessionmaker,
    tmp_path: Path,
) -> None:
    """A held coordination predicate can safely guard a separate domain commit."""
    coordination_engine = create_engine_from_url(f"sqlite:///{tmp_path / 'grac-coordination.db'}")
    init_db(coordination_engine)
    coordination_factory = create_session_factory(coordination_engine)
    try:
        with session_scope(coordination_factory) as session:
            result = CoordinationLockRepository(session).acquire_lock(
                lock_name="graph_rebuild",
                holder_id="split-worker",
                ttl_seconds=30,
            )
            assert result.success is True

        job_id = _create_running_job(publication_session_factory)
        _finalize(
            publication_session_factory,
            job_id,
            lock_holder_id="split-worker",
            lock_ttl_seconds=30,
            coordination_session_factory=coordination_factory,
            coordination_is_domain=False,
        )

        with session_scope(publication_session_factory) as session:
            job = session.get(RebuildJobORM, job_id)
            assert job is not None and job.status == RebuildJobStatus.SUCCEEDED
            assert _publication_count(session) == 1
    finally:
        coordination_engine.dispose()


class _TripGate:
    """Safety verifier that fails only at one named execution stage."""

    def __init__(self, verifier, *, target_stage: str, event_name: str, error_type: type[Exception]) -> None:
        self._verifier = verifier
        self._target_stage = target_stage
        self._event_name = event_name
        self._error_type = error_type

    def __call__(self, lock_lost, cancel_event, stage: str) -> None:
        if stage == self._target_stage:
            raise self._error_type(f"{self._event_name} at stage={stage}")
        self._verifier(lock_lost, cancel_event, stage)


@pytest.mark.parametrize(
    "gate_case",
    [
        ("lock_lost", graph_admin._DistributedLockLostError, "publication-pre-commit"),
        ("cancel_event", RebuildCancelledError, "publication-pre-commit"),
        ("lock_lost", graph_admin._DistributedLockLostError, "publication-domain-commit"),
        ("cancel_event", RebuildCancelledError, "publication-domain-commit"),
    ],
)
def test_final_safety_gate_rolls_back_graph_candidate_success_and_publication(
    publication_session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
    gate_case: tuple[str, type[Exception], str],
) -> None:
    """Lock loss or cancellation at the named final gate leaves no visible candidate."""
    event_name, expected_error, target_stage = gate_case
    initial_graph = create_sample_database()
    initial_relationships = {source: list(entries) for source, entries in initial_graph.relationships.items()}
    job_id = _create_running_job(publication_session_factory)
    monkeypatch.setattr(
        graph_admin,
        "_verify_execution_state",
        _TripGate(
            graph_admin._verify_execution_state,  # pylint: disable=protected-access
            target_stage=target_stage,
            event_name=event_name,
            error_type=expected_error,
        ),
    )

    with pytest.raises(expected_error):
        _finalize(publication_session_factory, job_id, graph=initial_graph)

    assert _canonical_relationships(initial_graph.relationships) == _canonical_relationships(initial_relationships)

    with session_scope(publication_session_factory) as session:
        job = session.get(RebuildJobORM, job_id)
        assert job is not None
        assert job.status == RebuildJobStatus.RUNNING
        assert _publication_count(session) == 0
        assert _revision_count(session) == 0
        assert _canonical_relationships(AssetGraphRepository(session).load_graph().relationships) == (
            _canonical_relationships(initial_relationships)
        )


def _vertical_slice_authority_harness(tmp_path: Path):
    """Create a verified T1 registry + custody harness for vertical-slice shared/private scopes."""
    from src.data.resource_authority import (
        authorize_human_principal,
        bind_tenant_identity_authority,
        mint_platform_shared_authority_scope,
        mint_tenant_authority_scope,
    )
    from src.data.tenant_identity_authority import insert_transition
    from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

    tid_shared = "tid_" + "0" * 32
    tid_slice = "tid_" + "9" * 32
    harness = T1CustodyHarness(tmp_path / "t4_vertical_slice")
    with harness.engine.begin() as db:
        insert_transition(db, "tenant_identity_registry", {"tenant_id": tid_shared, "registration_ref": "shared"})
        insert_transition(db, "tenant_identity_registry", {"tenant_id": tid_slice, "registration_ref": "slice"})
    for username, tid in (
        ("actor-proposer", tid_shared),
        ("actor-determiner", tid_shared),
        ("airlock-proposer", tid_slice),
        ("independent-reviewer", tid_slice),
    ):
        _, pid = harness.register_human(username)
        harness.grant(tid, pid, ref=f"g-{username}")
    harness.publish_checkpoint()
    return (
        harness,
        tid_shared,
        tid_slice,
        bind_tenant_identity_authority,
        authorize_human_principal,
        mint_platform_shared_authority_scope,
        mint_tenant_authority_scope,
    )


def _accept_issuer_assertion(publication_session_factory: sessionmaker, tmp_path: Path | None = None) -> None:
    """Create and independently accept an authorized shared canonical issuer assertion."""
    import tempfile

    ctx_dir = tmp_path if tmp_path is not None else Path(tempfile.mkdtemp(prefix="t4-vs-"))
    (
        harness,
        tid_shared,
        _tid_slice,
        bind_auth,
        auth_human,
        mint_shared,
        _mint_tenant,
    ) = _vertical_slice_authority_harness(ctx_dir)
    try:
        with bind_auth(harness.config()), session_scope(publication_session_factory) as session:
            proposer_scope = mint_shared(
                auth_human("actor-proposer", expected_tenant_id=tid_shared),
                principal_id="actor-proposer",
                classification_source="test:vertical_slice:propose",
            )
            proposer_repo = ScopedAssertionRepository(session, proposer_scope)
            proposer_repo.propose(
                AssertionProposal(
                    assertion_id="assertion-issuer",
                    predicate_id=PREDICATE_ID,
                    subject_id="AAPL_BOND_2030",
                    object_id="AAPL",
                    method_id="bond.issuer_id.resolution@1",
                    proposition="AAPL is the issuer of AAPL_BOND_2030",
                    effective_from=datetime.now(tz=UTC) - timedelta(days=1),
                ),
                _authority("actor-proposer", "proposer"),
                event_id="event-proposed",
            )
            determiner_scope = mint_shared(
                auth_human("actor-determiner", expected_tenant_id=tid_shared),
                principal_id="actor-determiner",
                classification_source="test:vertical_slice:accept",
            )
            ScopedAssertionRepository(session, determiner_scope).transition(
                RepositoryTransitionRequest(
                    assertion_id="assertion-issuer",
                    to_state="Accepted",
                    ctx=_authority("actor-determiner", "acceptor"),
                    expected_sequence=1,
                    rationale="independent determination",
                    event_id="event-accepted",
                )
            )
    finally:
        harness.close()


def test_ambiguous_shared_scope_refuses_publication_without_mutation(
    publication_session_factory: sessionmaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An incomplete shared scope cannot replace the previously persisted graph."""
    from src.logic.relationship_projection import ProjectionError

    contract, predicates, transitions = graph_admin.load_contract_bundle()
    original = predicates.predicates[0]
    extra = original.model_copy(update={"id": "financial.other@1"})
    expanded = predicates.model_copy(update={"predicates": [*predicates.predicates, extra]})
    monkeypatch.setattr(graph_admin, "load_contract_bundle", lambda: (contract, expanded, transitions))
    _accept_issuer_assertion(publication_session_factory)
    job_id = _create_running_job(publication_session_factory)
    with session_scope(publication_session_factory) as session:
        before = _canonical_relationships(AssetGraphRepository(session).load_graph().relationships)
    with pytest.raises(ProjectionError, match="financial.other@1"):
        _finalize(publication_session_factory, job_id)
    with session_scope(publication_session_factory) as session:
        assert _canonical_relationships(AssetGraphRepository(session).load_graph().relationships) == before
        assert _publication_count(session) == 0
        assert _revision_count(session) == 0
        assert session.get(RebuildJobORM, job_id).status == RebuildJobStatus.RUNNING


def test_airlock_ingested_proposal_shared_scope_rollback_and_publication(
    publication_session_factory: sessionmaker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Private airlock assertions are excluded from shared publications; authorized shared assertions roll back on incomplete scope and publish when complete."""
    import json

    from src.ingestion.entity_resolver import DeterministicEntityResolver
    from src.ingestion.pipeline import IngestionAirlockPipeline, build_proposer_authority_context
    from src.logic.relationship_projection import ProjectionError

    private_job_id = _create_running_job(publication_session_factory, execution_id="exec-private-excluded")
    (
        harness,
        _tid_shared,
        tid_slice,
        bind_auth,
        auth_human,
        _mint_shared,
        mint_tenant,
    ) = _vertical_slice_authority_harness(tmp_path)
    try:
        with bind_auth(harness.config()), session_scope(publication_session_factory) as session:
            persisted_graph = AssetGraphRepository(session).load_graph()
            resolver = DeterministicEntityResolver.from_fardb_assets(persisted_graph.assets.values())
            airlock = IngestionAirlockPipeline(entity_resolver=resolver, tenant_id=tid_slice)
            raw_dirty = json.dumps(
                {
                    "subjekt": "AAPL_BND_2030",
                    "issr": "Apple, Incorporated",
                    "pred": "bond_issuer",
                    "efective_from": (datetime.now(tz=UTC) - timedelta(days=1)).isoformat(),
                }
            ).encode("utf-8")
            proposer_scope = mint_tenant(
                auth_human("airlock-proposer", expected_tenant_id=tid_slice),
                principal_id="airlock-proposer",
                classification_source="test:vertical_slice:airlock_pub_test",
            )
            ingested = airlock.ingest_raw_packet(
                raw_dirty,
                source_id="airlock_pub_test",
                transport="rest_batch",
                proposer_ctx=build_proposer_authority_context("airlock-proposer"),
                session=session,
                authority_scope=proposer_scope,
            )
            assert ingested.outcome == "proposed"
            assert ingested.assertion_id is not None
            private_assertion_id = ingested.assertion_id

            reviewer_scope = mint_tenant(
                auth_human("independent-reviewer", expected_tenant_id=tid_slice),
                principal_id="independent-reviewer",
                classification_source="test:vertical_slice:airlock_accept",
            )
            ScopedAssertionRepository(session, reviewer_scope).transition(
                RepositoryTransitionRequest(
                    assertion_id=private_assertion_id,
                    to_state="Accepted",
                    ctx=_authority("independent-reviewer", "acceptor"),
                    expected_sequence=1,
                    rationale="verified airlock evidence digest",
                    event_id="event-airlock-accepted",
                )
            )
    finally:
        harness.close()

    # Tenant-private airlock assertions MUST NOT enter the shared publication.
    _finalize(publication_session_factory, private_job_id, execution_id="exec-private-excluded")
    with session_scope(publication_session_factory) as session:
        first_pub = RelationshipAssertionRepository(session).latest_published_projection(PURPOSE)
        assert first_pub is not None
        assert first_pub.revision.edges == ()
        assert first_pub.revision.governed_scopes == ()

    # Now add an authorized shared assertion and verify rollback on incomplete scope + publication when complete.
    _accept_issuer_assertion(publication_session_factory)
    job_id = _create_running_job(publication_session_factory, persist_graph=False)
    with session_scope(publication_session_factory) as session:
        before = _canonical_relationships(AssetGraphRepository(session).load_graph().relationships)

    contract, predicates, transitions = graph_admin.load_contract_bundle()
    original = predicates.predicates[0]
    extra = original.model_copy(update={"id": "financial.other_corporate@1"})
    expanded = predicates.model_copy(update={"predicates": [*predicates.predicates, extra]})

    with monkeypatch.context() as m_ctx:
        m_ctx.setattr(graph_admin, "load_contract_bundle", lambda: (contract, expanded, transitions))
        with pytest.raises(ProjectionError, match="financial.other_corporate@1"):
            _finalize(publication_session_factory, job_id)

    with session_scope(publication_session_factory) as session:
        assert _canonical_relationships(AssetGraphRepository(session).load_graph().relationships) == before
        assert _publication_count(session) == 1
        assert _revision_count(session) == 1

    # With the complete single-predicate scope, finalizing publishes ONLY the authorized shared assertion.
    _finalize(publication_session_factory, job_id)
    with session_scope(publication_session_factory) as session:
        assert _publication_count(session) == 2
        published = RelationshipAssertionRepository(session).latest_published_projection(PURPOSE)
        assert published is not None
        assert [edge.assertion_id for edge in published.revision.edges] == ["assertion-issuer"]
        assert private_assertion_id not in {edge.assertion_id for edge in published.revision.edges}
        restarted = AssetGraphRepository(session).load_graph()
        assert ("AAPL", "corporate_link", 0.8) in restarted.relationships["AAPL_BOND_2030"]


def _verify_first_publication_and_retract(publication_session_factory: sessionmaker) -> None:
    """Verify restart state and retract the accepted issuer assertion."""
    with session_scope(publication_session_factory) as session:
        repo = RelationshipAssertionRepository(session)
        first = repo.latest_published_projection(PURPOSE)
        assert first is not None
        assert first.revision.governed_scopes[0].predicate_id == PREDICATE_ID
        assert first.revision.edges[0].assertion_id == "assertion-issuer"
        restarted = AssetGraphRepository(session).load_graph()
        assert ("AAPL", "corporate_link", 0.8) in restarted.relationships["AAPL_BOND_2030"]
        history = repo.get_as_of("assertion-issuer", known_at=datetime.now(tz=UTC))
        assert history is not None
        assert [event.actor_id for event in history.events] == ["actor-proposer", "actor-determiner"]
        repo.transition(
            RepositoryTransitionRequest(
                assertion_id="assertion-issuer",
                to_state="Retracted",
                ctx=_authority("actor-retractor", "retractor"),
                expected_sequence=2,
                rationale="issuer relationship withdrawn",
                event_id="event-retracted",
            )
        )


def _run_and_verify_publication(
    factory: sessionmaker,
    job_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify a real rebuild publishes the attested governed graph exactly once."""
    raw_graph = create_sample_database()
    raw_digest = compute_graph_snapshot_hash(raw_graph, attestation_version=ATTESTATION_VERSION_V2)
    with monkeypatch.context() as patch:
        patch.setattr(graph_admin, "build_rebuild_graph", lambda *_args, **_kwargs: (raw_graph, "real_data"))
        sync = MagicMock(wraps=graph_admin.synchronize_runtime_graph)
        patch.setattr(graph_admin, "synchronize_runtime_graph", sync)
        response = graph_admin._run_rebuild_pipeline(  # pylint: disable=protected-access
            factory,
            GraphLifecycleSettings(),
            "sqlite:///unused",
            job_id,
            "exec-publication",
            perf_counter(),
            threading.Event(),
            threading.Event(),
        )

    runtime = graph_lifecycle.get_graph()
    with session_scope(factory) as session:
        publication = session.execute(
            select(RelationshipProjectionPublicationORM).where(
                RelationshipProjectionPublicationORM.rebuild_job_id == job_id
            )
        ).scalar_one()
        persisted = AssetGraphRepository(session).load_graph()
        job = session.get(RebuildJobORM, job_id)
        assert job is not None
        assert job.status == RebuildJobStatus.SUCCEEDED
        assert publication.execution_id == job.execution_id
        assert publication.snapshot_attestation_version == ATTESTATION_VERSION_V2
        assert job.snapshot_sha256 == publication.snapshot_sha256
        assert compute_graph_snapshot_hash(persisted, attestation_version=ATTESTATION_VERSION_V2) == (
            publication.snapshot_sha256
        )
        assert raw_digest != publication.snapshot_sha256
        assert compute_graph_snapshot_hash(runtime, attestation_version=ATTESTATION_VERSION_V2) == (
            publication.snapshot_sha256
        )
        assert _canonical_relationships(runtime.relationships) == _canonical_relationships(persisted.relationships)
        assert response.asset_count == len(persisted.assets)
        assert response.relationship_count == sum(len(items) for items in persisted.relationships.values())

    assert api_main.graph is runtime
    assert graph_lifecycle.graph_state.last_synced_job_id == job_id
    assert compute_graph_snapshot_hash(raw_graph, attestation_version=ATTESTATION_VERSION_V2) == raw_digest
    sync.assert_called_once_with(runtime, job_id=job_id)


def test_governed_issuer_slice_survives_restart_and_empty_successor(
    publication_session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run the full pipeline, reload, then retain governed scope after retraction."""
    _accept_issuer_assertion(publication_session_factory)
    first_job_id = _create_running_job(publication_session_factory)
    _run_and_verify_publication(publication_session_factory, first_job_id, monkeypatch)
    _verify_first_publication_and_retract(publication_session_factory)
    second_job_id = _create_running_job(publication_session_factory, persist_graph=False)
    _run_and_verify_publication(publication_session_factory, second_job_id, monkeypatch)

    with session_scope(publication_session_factory) as session:
        repo = RelationshipAssertionRepository(session)
        second = repo.latest_published_projection(PURPOSE)
        assert second is not None
        assert second.revision.edges == ()
        assert second.revision.governed_scopes[0].predicate_id == PREDICATE_ID
        restarted = AssetGraphRepository(session).load_graph()
        assert all(
            relationship_type != "corporate_link"
            for entries in restarted.relationships.values()
            for _target_id, relationship_type, _strength in entries
        )
        assert _publication_count(session) == 2
