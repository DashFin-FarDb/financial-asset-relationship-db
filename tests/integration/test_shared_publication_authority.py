# ruff: noqa: S101
"""Stage C6 qualification tests for shared projection isolation and qualified historical serving.

Covers:
1. Narrow ScopedSharedPublicationRepository interface (zero assertion/evidence write methods, shared-only scope).
2. Shared-only projection & lifecycle fidelity (all lifecycle states of shared assertions, exclusion of
   tenant_private and unresolved assertions, unchanged canonical hashes & V2 snapshot attestation).
3. Fail-closed incompatible evidence and successor dependencies on shared projection.
4. Bitemporal published-edge explanation fidelity, public/restricted evidence redaction, and post-publication immutability.
5. Chronological governed-scope lineage & no-retirement invariant (Section 2):
   - Established governed scope with zero currently accepted edges (legacy edges stay suppressed).
   - Omission of a previously established governed scope fails qualification even with empty edges/scopes.
   - Unqualified intervening historical publication + recovery with provable legitimate scope continuity.
   - Unprovable historical scope continuity fails closed (UnprovableGovernedScopeContinuityError) and
     never silently retires scopes or resurrects raw legacy relationships; explicit shared classification
     of historical unresolved assertions restores provable continuity without mutating historical records.
   - Later or never-eligible (Proposed / post-known_at / future-effective_from) shared assertion matching
     a historical predicate never legitimizes historical scope continuity.
6. Canonical historical witness integrity (Section 3) & complete canonical projection verification (Section 7.1):
   - Misattributed persisted edge on an otherwise valid accepted shared assertion fails qualification & disclosure.
   - Valid scope witness alongside a second incorrectly derived edge fails qualification.
   - Omitted eligible accepted shared assertion fails qualification.
   - Persisted graph vs. stored revision disagreement (re-inserted raw legacy edge with recomputed digest) fails.
7. Authorization-first 503 non-disclosure oracle check (uniform 404 for unqualified publications even with
   malformed governed_scopes, Cache-Control: no-store, Vary, 401/403 optional auth).
8. Atomic runtime binding & concurrent replica adoption CAS safety (Section 7.2):
   - Interleaved concurrent publication binds graph + job_id + publication_id + revision_id atomically.
   - Failed older adoption cannot evict, invalidate, or relabel a concurrently adopted newer qualified publication.
   - Failed replica adoption evicts an unverified pre-C6 runtime graph when unchanged.
   - reset_graph(), set_graph(), and set_graph_factory() atomically clear verified_publication_binding.
9. Closure of unattested/unmanaged/unbound/non-durable graph fallbacks in production, staging, and preview modes.
10. AST static architecture guard verifying zero raw RelationshipAssertionRepository/ORM usage in C6 modules.
11. Real disposable PostgreSQL 15/16 qualification under the restricted fardb_runtime_graph login role.
"""

from __future__ import annotations

import ast
import hashlib
import os
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.orm import Session, sessionmaker

import api.graph_lifecycle as graph_lifecycle
import api.graph_lifecycle_providers as providers
import api.routers.assertions as assertions_router
import api.routers.graph_admin as graph_admin
import api.services.relationship_index as relationship_index_service
from api.app_factory import _initialize_startup_graph
from api.main import app
from src.config.settings import DeploymentEnvironment, get_settings
from src.data.database import (
    configure_sqlite_engine,
    create_engine_from_url,
    create_session_factory,
    init_db,
)
from src.data.db_models import RebuildJobORM, RebuildJobStatus
from src.data.relationship_assertion_db_models import (
    RelationshipProjectionEdgeORM,
    RelationshipProjectionPublicationORM,
    RelationshipProjectionRevisionORM,
)
from src.data.relationship_assertion_repository import (
    FinalizeProjectionPublicationRequest,
    RegisterEvidenceRequest,
    RelationshipAssertionRepository,
    RepositoryTransitionRequest,
    SupersedeAtomicRequest,
)
from src.data.relationship_projection_persistence import PersistProjectionRequest
from src.data.repository import AssetGraphRepository, session_scope
from src.data.resource_authority import (
    ResourceAccessDeniedError,
    ResourceAuthorityIntegrityError,
    ResourceAuthorityScope,
)
from src.data.resource_authority_db_models import (
    RESOURCE_CLASS_SHARED,
    AssertionResourceAuthorityORM,
    EvidenceResourceAuthorityORM,
)
from src.data.sample_data import create_sample_database
from src.data.scoped_assertion_repository import (
    ScopedAssertionRepository,
    ScopedSharedPublicationRepository,
    UnprovableGovernedScopeContinuityError,
)
from src.governance.relationship_assertion import (
    AssertionProposal,
    AuthorityContext,
    EvidenceRecord,
    Visibility,
)
from src.governance.relationship_assertion_contract import load_contract_bundle
from src.logic.asset_graph import AssetRelationshipGraph
from src.logic.relationship_projection import (
    GovernedScope,
    ProjectionEdge,
    ProjectionRevision,
    ProjectRequest,
    overlay_governed_relationships,
    project,
)
from src.logic.snapshot_attestation import ATTESTATION_VERSION_V2, compute_repository_snapshot_hash

pytestmark = pytest.mark.integration

_UTC = timezone.utc
_PURPOSE = "financial_graph_current_view"
_PREDICATE_ID = "financial.bond.issuer_reference@1"
_METHOD_ID = "bond.issuer_id.resolution@1"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_PG_CONNECT_ARGS = {"connect_timeout": 5, "options": "-c statement_timeout=15000 -c lock_timeout=10000"}
_UNIFORM_404_DETAIL = "unknown publication_id or projection_edge_id"


def _reset_c6_runtime(monkeypatch: pytest.MonkeyPatch, database_url: str | None = None) -> None:
    """Reset runtime graph, settings cache, relationship index cache, and assertion persistence engine."""
    if database_url is not None:
        monkeypatch.setenv("ASSET_GRAPH_DATABASE_URL", database_url)
    else:
        monkeypatch.delenv("ASSET_GRAPH_DATABASE_URL", raising=False)

    get_settings.cache_clear()
    providers.clear_graph_lifecycle_settings_cache()
    relationship_index_service._load_contract_predicates.cache_clear()
    relationship_index_service.invalidate_governed_relationship_index_cache()
    with relationship_index_service._persistence_runtime_lock:
        runtime_idx = relationship_index_service._persistence_runtime
        prev_idx_engine = runtime_idx.engine
        runtime_idx.url = None
        runtime_idx.engine = None
        runtime_idx.session_factory = None
        if prev_idx_engine is not None:
            prev_idx_engine.dispose()

    with assertions_router._assertion_persistence_lock:
        runtime_assert = assertions_router._assertion_persistence_runtime
        prev_assert_engine = runtime_assert.engine
        runtime_assert.url = None
        runtime_assert.engine = None
        runtime_assert.session_factory = None
        if prev_assert_engine is not None:
            prev_assert_engine.dispose()

    graph_lifecycle.reset_graph()


@pytest.fixture
def c6_sqlite_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[str, sessionmaker[Session]]]:
    """Create one isolated durable SQLite graph+assertion database and reset runtime around each test."""
    db_file = tmp_path / f"c6_shared_{uuid4().hex[:8]}.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    engine = create_engine_from_url(db_url)
    configure_sqlite_engine(engine)
    init_db(engine)
    factory = create_session_factory(engine)
    _reset_c6_runtime(monkeypatch, db_url)
    try:
        yield db_url, factory
    finally:
        _reset_c6_runtime(monkeypatch, None)
        engine.dispose()


def _ctx(actor_id: str, role: str) -> AuthorityContext:
    """Build a canonical GRAC authority context for tests."""
    return AuthorityContext(
        actor_id=actor_id,
        roles=frozenset({role}),  # type: ignore[arg-type]
        policy_version="grac.v1",
        correlation_id=f"corr-{actor_id}",
    )


def _canonical_c6_tenant(tenant_id: str) -> str:
    """Map a test tenant label onto a canonical opaque T1 tenant identifier."""
    import hashlib
    import re

    if re.fullmatch(r"tid_[0-9a-f]{32}", tenant_id):
        return tenant_id
    return "tid_" + hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()[:32]


class _C6ScopedAuthorityRegistry:
    """Thread-safe T1 registry + custody harness backing verified scopes in C6 tests."""

    def __init__(self, root: Path) -> None:
        from threading import Lock

        from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

        self._lock = Lock()
        self.harness = T1CustodyHarness(root / "t1_c6_pub")
        self._tenants: set[str] = set()
        self._principals: dict[str, str] = {}
        self._grants: set[tuple[str, str]] = set()
        self.harness.publish_checkpoint()

    def ensure_grant(self, tenant_id: str, principal_id: str) -> str:
        from src.data.tenant_identity_authority import insert_transition

        canonical_tid = _canonical_c6_tenant(tenant_id)
        with self._lock:
            changed = False
            if canonical_tid not in self._tenants:
                with self.harness.engine.begin() as db:
                    insert_transition(
                        db,
                        "tenant_identity_registry",
                        {"tenant_id": canonical_tid, "registration_ref": f"reg-{canonical_tid}"},
                    )
                self._tenants.add(canonical_tid)
                changed = True
            if principal_id not in self._principals:
                _, pid = self.harness.register_human(principal_id)
                self._principals[principal_id] = pid
                changed = True
            if (canonical_tid, principal_id) not in self._grants:
                self.harness.grant(
                    canonical_tid,
                    self._principals[principal_id],
                    ref=f"g-{canonical_tid}-{principal_id}",
                )
                self._grants.add((canonical_tid, principal_id))
                changed = True
            if changed:
                self.harness.publish_checkpoint()
        return canonical_tid

    def close(self) -> None:
        self.harness.close()


_ACTIVE_C6_REGISTRY: _C6ScopedAuthorityRegistry | None = None


@pytest.fixture(scope="module", autouse=True)
def _bind_c6_scoped_authority_harness(tmp_path_factory: pytest.TempPathFactory):
    """Bind a verified T1 registry + custody harness for all tests in this module."""
    global _ACTIVE_C6_REGISTRY  # noqa: PLW0603
    from src.data.resource_authority import bind_tenant_identity_authority

    registry = _C6ScopedAuthorityRegistry(tmp_path_factory.mktemp("c6_scoped_authority"))
    _ACTIVE_C6_REGISTRY = registry
    try:
        with bind_tenant_identity_authority(registry.harness.config()):
            yield
    finally:
        _ACTIVE_C6_REGISTRY = None
        registry.close()


def _shared_scope(principal_id: str, tag: str = "test") -> ResourceAuthorityScope:
    """Build a verified platform-shared scope."""
    from src.data.resource_authority import authorize_human_principal, mint_platform_shared_authority_scope

    assert _ACTIVE_C6_REGISTRY is not None
    shared_tid = _ACTIVE_C6_REGISTRY.ensure_grant("tid_" + "0" * 32, principal_id)
    verified = authorize_human_principal(
        principal_id,
        expected_tenant_id=shared_tid,
        config=_ACTIVE_C6_REGISTRY.harness.config(),
    )
    return mint_platform_shared_authority_scope(
        verified,
        principal_id=principal_id,
        classification_source=f"test:c6:{tag}",
    )


def _tenant_scope(tenant_id: str, principal_id: str, tag: str = "test") -> ResourceAuthorityScope:
    """Build a verified tenant-private scope."""
    from src.data.resource_authority import authorize_human_principal, mint_tenant_authority_scope

    assert _ACTIVE_C6_REGISTRY is not None
    canonical_tid = _ACTIVE_C6_REGISTRY.ensure_grant(tenant_id, principal_id)
    verified = authorize_human_principal(
        principal_id,
        expected_tenant_id=canonical_tid,
        config=_ACTIVE_C6_REGISTRY.harness.config(),
    )
    return mint_tenant_authority_scope(
        verified,
        principal_id=principal_id,
        classification_source=f"test:c6:{tag}",
    )


def _create_running_job(
    factory: sessionmaker[Session],
    *,
    execution_id: str | None = None,
    save_sample_graph: bool = False,
) -> tuple[str, str]:
    """Create a running rebuild job and return ``(job_id, execution_id)``."""
    exec_id = execution_id or f"exec-{uuid4().hex[:10]}"
    with session_scope(factory) as session:
        repo = AssetGraphRepository(session)
        if save_sample_graph:
            repo.save_graph(create_sample_database())
        job_id = repo.create_rebuild_job(requested_by="c6-test-operator")
        repo.mark_rebuild_job_running(job_id, exec_id)
    return job_id, exec_id


def _publish_via_c6(
    factory: sessionmaker[Session],
    *,
    graph: AssetRelationshipGraph | None = None,
    execution_id: str | None = None,
) -> tuple[str, str, str]:
    """Run production ``_finalize_rebuild_success`` and return ``(job_id, publication_id, revision_id)``."""
    target_graph = graph if graph is not None else create_sample_database()
    job_id, exec_id = _create_running_job(factory, execution_id=execution_id)
    graph_admin._finalize_rebuild_success(
        session_factory=factory,
        job_id=job_id,
        execution_id=exec_id,
        graph=target_graph,
        source="real_data",
        job_started_at=perf_counter(),
        lock_lost=threading.Event(),
        cancel_event=threading.Event(),
    )
    with session_scope(factory) as session:
        pub = session.execute(
            select(RelationshipProjectionPublicationORM).where(
                RelationshipProjectionPublicationORM.rebuild_job_id == job_id
            )
        ).scalar_one()
        return job_id, pub.id, pub.revision_id


def _seed_shared_accepted_assertion(
    session: Session,
    *,
    assertion_id: str,
    subject_id: str = "AAPL_BOND_2030",
    object_id: str = "AAPL",
    proposition: str = "Apple Inc. issues AAPL_BOND_2030",
    effective_from: datetime | None = None,
    evidence_specs: tuple[tuple[str, str, Visibility], ...] = (),
) -> None:
    """Propose, optionally attach shared evidence, and accept one authorized shared assertion."""
    now = datetime.now(tz=_UTC)
    proposer_repo = ScopedAssertionRepository(session, _shared_scope("platform-proposer", "propose"))
    proposer_repo.propose(
        AssertionProposal(
            assertion_id=assertion_id,
            predicate_id=_PREDICATE_ID,
            subject_id=subject_id,
            object_id=object_id,
            method_id=_METHOD_ID,
            proposition=proposition,
            effective_from=effective_from or (now - timedelta(days=1)),
        ),
        _ctx("platform-proposer", "proposer"),
    )
    for ev_id, source_ref, visibility in evidence_specs:
        digest = hashlib.sha256(f"{ev_id}:{source_ref}".encode()).hexdigest()
        proposer_repo.register_evidence(
            RegisterEvidenceRequest(
                assertion_id=assertion_id,
                evidence=EvidenceRecord(
                    evidence_id=ev_id,
                    source_ref=source_ref,
                    content_sha256=digest,
                    media_type="application/json",
                    visibility=visibility,
                    custody_id=f"custody-{ev_id}",
                    recorded_at=now - timedelta(hours=1),
                ),
                polarity="supporting",
                ctx=_ctx("platform-proposer", "proposer"),
            )
        )
    ScopedAssertionRepository(session, _shared_scope("platform-reviewer", "accept")).transition(
        RepositoryTransitionRequest(
            assertion_id=assertion_id,
            to_state="Accepted",
            ctx=_ctx("platform-reviewer", "acceptor"),
            expected_sequence=1,
            rationale="Shared governance approval",
        )
    )


def _persist_raw_historical_publication(
    factory: sessionmaker[Session],
    *,
    revision: ProjectionRevision,
    graph: AssetRelationshipGraph,
    published_at: datetime | None = None,
    attest: bool = True,
    direct: bool = False,
) -> tuple[str, str, str]:
    """Persist an arbitrary historical publication via raw repository to simulate pre-C6/corrupted states."""
    job_id, exec_id = _create_running_job(factory)
    with session_scope(factory) as session:
        if session.get_bind().dialect.name == "postgresql":
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        raw_repo = RelationshipAssertionRepository(session)
        pub_time = published_at or raw_repo.next_publication_time(_PURPOSE)
        providers.stage_graph_snapshot(session, graph)
        session.flush()
        digest = compute_repository_snapshot_hash(
            AssetGraphRepository(session),
            attestation_version=ATTESTATION_VERSION_V2,
        )
        if attest and not direct:
            published = raw_repo.finalize_projection_publication(
                FinalizeProjectionPublicationRequest(
                    projection=PersistProjectionRequest(revision=revision, created_at=pub_time),
                    rebuild_job_id=job_id,
                    execution_id=exec_id,
                    node_count=len(graph.assets),
                    asset_ids=tuple(sorted(graph.assets)),
                    edge_count=sum(len(v) for v in graph.relationships.values()),
                    duration_ms=25,
                    published_at=pub_time,
                    snapshot_sha256=digest,
                    snapshot_attestation_version=ATTESTATION_VERSION_V2,
                ),
                pre_success_check=lambda: None,
                pre_commit_check=lambda: None,
            )
            return job_id, published.publication_id, published.persisted.revision_id

        # Simulate a direct publication with or without attestation, never with membership.
        persisted = raw_repo.persist_projection_revision(
            PersistProjectionRequest(revision=revision, created_at=pub_time)
        )
        session.execute(
            update(RebuildJobORM)
            .where(RebuildJobORM.job_id == job_id)
            .values(
                status=RebuildJobStatus.SUCCEEDED,
                completed_at=pub_time,
                updated_at=pub_time,
                node_count=len(graph.assets),
                edge_count=sum(len(v) for v in graph.relationships.values()),
                duration_ms=25,
                snapshot_sha256=digest if attest else None,
                snapshot_attestation_version="v2" if attest else "v1",
            )
        )
        pub_id = str(uuid4())
        session.add(
            RelationshipProjectionPublicationORM(
                id=pub_id,
                revision_id=persisted.revision_id,
                rebuild_job_id=job_id,
                execution_id=exec_id,
                published_at=pub_time,
                snapshot_sha256=digest if attest else None,
                snapshot_attestation_version="v2" if attest else "v1",
            )
        )
        session.flush()
        return job_id, pub_id, persisted.revision_id


def _first_edge_id(factory: sessionmaker[Session], revision_id: str) -> str:
    """Return the first persisted projection_edge_id for ``revision_id``."""
    with session_scope(factory) as session:
        return session.execute(
            select(RelationshipProjectionEdgeORM.id)
            .where(RelationshipProjectionEdgeORM.revision_id == revision_id)
            .order_by(RelationshipProjectionEdgeORM.id)
            .limit(1)
        ).scalar_one()


def _assert_uniform_404_and_no_store(response, *, expect_origin: bool = False) -> None:
    """Assert uniform 404 body, Cache-Control: no-store, and required Vary tokens."""
    assert response.status_code == 404
    assert response.json() == {"detail": _UNIFORM_404_DETAIL}
    assert response.headers.get("cache-control") == "no-store"
    vary = {tok.strip().lower() for tok in (response.headers.get("vary") or "").split(",") if tok.strip()}
    expected = {"authorization", "x-tenant-id"}
    if expect_origin:
        expected.add("origin")
    assert expected <= vary


# =============================================================================
# 1. Narrow ScopedSharedPublicationRepository Interface & AST Boundary Guards
# =============================================================================


class TestScopedSharedPublicationInterfaceAndASTGuard:
    """Verify narrow shared-publication interface constraints and zero raw GRAC usage in C6 modules."""

    @staticmethod
    def test_narrow_publication_interface_has_zero_assertion_write_methods_and_rejects_tenant_scope(
        c6_sqlite_store: tuple[str, sessionmaker[Session]],
    ) -> None:
        """ScopedSharedPublicationRepository exposes no assertion/evidence write methods and rejects tenant scopes."""
        _db_url, factory = c6_sqlite_store
        forbidden_methods = (
            "propose",
            "transition",
            "register_evidence",
            "propose_with_evidence",
            "supersede_atomic",
        )
        for name in forbidden_methods:
            assert not hasattr(ScopedSharedPublicationRepository, name), f"Unexpected write method: {name}"

        with session_scope(factory) as session:
            with pytest.raises(TypeError):
                ScopedSharedPublicationRepository(session, "not-a-scope")  # type: ignore[arg-type]
            with pytest.raises(ResourceAccessDeniedError):
                ScopedSharedPublicationRepository(session, _tenant_scope("tenant-alpha", "alpha-op"))

    @staticmethod
    def test_c6_production_modules_contain_zero_raw_repository_or_assertion_orm_imports() -> None:
        """AST guard: graph_admin.py, relationship_index.py, and assertions.py never import raw GRAC repo/ORM."""
        forbidden = {"RelationshipAssertionRepository", "RelationshipAssertionORM"}
        c6_modules = (
            _REPO_ROOT / "api" / "routers" / "graph_admin.py",
            _REPO_ROOT / "api" / "services" / "relationship_index.py",
            _REPO_ROOT / "api" / "routers" / "assertions.py",
        )
        for path in c6_modules:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    imported = {alias.name for alias in node.names}
                    assert imported.isdisjoint(
                        forbidden
                    ), f"{path.name} imports forbidden raw symbols: {imported & forbidden}"
                elif isinstance(node, ast.Attribute):
                    assert node.attr != "_raw", f"{path.name} must not escape via ._raw"


# =============================================================================
# 2. Shared-Only Projection, Dependency Fail-Closed & Bitemporal Explanation
# =============================================================================


class TestSharedProjectionAndExplanationSQLite:
    """Verify shared-only projection, incompatible dependency rejection, and bitemporal redacted disclosure."""

    @staticmethod
    def test_shared_only_projection_excludes_private_and_unresolved_and_preserves_hashes_and_redaction(
        c6_sqlite_store: tuple[str, sessionmaker[Session]],
    ) -> None:
        """Only authorized shared assertions enter shared projection; explanation is bitemporal and visibility-redacted."""
        db_url, factory = c6_sqlite_store
        now = datetime.now(tz=_UTC)

        with session_scope(factory) as session:
            # 1. Authorized shared accepted assertion with BOTH public and restricted shared evidence.
            _seed_shared_accepted_assertion(
                session,
                assertion_id="shared-accepted-1",
                subject_id="AAPL_BOND_2030",
                object_id="AAPL",
                proposition="Authorized shared Apple bond issuer",
                evidence_specs=(
                    ("ev-shared-pub", "sec://edgar/aapl-public", "public"),
                    ("ev-shared-restr", "s3://private-vault/aapl-restricted", "restricted"),
                ),
            )
            # 2. Authorized shared Proposed (not Accepted) assertion — must enter snapshot but NOT emit edge.
            ScopedAssertionRepository(session, _shared_scope("platform-proposer", "prop")).propose(
                AssertionProposal(
                    assertion_id="shared-proposed-only",
                    predicate_id=_PREDICATE_ID,
                    subject_id="MSFT_BOND_2028",
                    object_id="MSFT",
                    method_id=_METHOD_ID,
                    proposition="Pending shared proposal",
                    effective_from=now - timedelta(days=1),
                ),
                _ctx("platform-proposer", "proposer"),
            )
            # 3. Tenant-private Accepted assertion — MUST BE EXCLUDED from shared projection.
            priv_prop = ScopedAssertionRepository(session, _tenant_scope("tenant-alpha", "alpha-prop"))
            priv_prop.propose(
                AssertionProposal(
                    assertion_id="private-accepted-1",
                    predicate_id=_PREDICATE_ID,
                    subject_id="MSFT_BOND_2028",
                    object_id="MSFT",
                    method_id=_METHOD_ID,
                    proposition="Private tenant alpha assertion",
                    effective_from=now - timedelta(days=1),
                ),
                _ctx("alpha-prop", "proposer"),
            )
            ScopedAssertionRepository(session, _tenant_scope("tenant-alpha", "alpha-rev")).transition(
                RepositoryTransitionRequest(
                    assertion_id="private-accepted-1",
                    to_state="Accepted",
                    ctx=_ctx("alpha-rev", "acceptor"),
                    expected_sequence=1,
                    rationale="Tenant alpha approval",
                )
            )
            # 4. Unresolved legacy Accepted assertion (no registry row) — MUST BE EXCLUDED.
            raw = RelationshipAssertionRepository(session)
            raw.propose(
                AssertionProposal(
                    assertion_id="unresolved-accepted-1",
                    predicate_id=_PREDICATE_ID,
                    subject_id="GOOGL_BOND_2032",
                    object_id="GOOGL",
                    method_id=_METHOD_ID,
                    proposition="Unresolved legacy assertion",
                    effective_from=now - timedelta(days=1),
                ),
                _ctx("legacy-prop", "proposer"),
            )
            raw.transition(
                RepositoryTransitionRequest(
                    assertion_id="unresolved-accepted-1",
                    to_state="Accepted",
                    ctx=_ctx("legacy-rev", "acceptor"),
                    expected_sequence=1,
                    rationale="Legacy approval",
                )
            )

        _job_id, pub_id, rev_id = _publish_via_c6(factory)
        edge_id = _first_edge_id(factory, rev_id)

        # Verify persisted edges contain ONLY shared-accepted-1.
        with session_scope(factory) as session:
            persisted_edges = (
                session.execute(
                    select(RelationshipProjectionEdgeORM).where(RelationshipProjectionEdgeORM.revision_id == rev_id)
                )
                .scalars()
                .all()
            )
            assert [edge.assertion_id for edge in persisted_edges] == ["shared-accepted-1"]

        # Verify startup reload from persistence passes full canonical qualification.
        reloaded = providers.load_persisted_graph_if_available(db_url)
        assert reloaded is not None
        assert ("AAPL", "corporate_link", 0.8) in reloaded.relationships["AAPL_BOND_2030"]
        assert all(
            target != "MSFT" or rtype != "corporate_link"
            for target, rtype, _ in reloaded.relationships.get("MSFT_BOND_2028", [])
        )

        # Retract shared-accepted-1 AFTER publication; historical explanation MUST remain Accepted at recorded bounds.
        with session_scope(factory) as session:
            ScopedAssertionRepository(session, _shared_scope("platform-retractor", "retract")).transition(
                RepositoryTransitionRequest(
                    assertion_id="shared-accepted-1",
                    to_state="Retracted",
                    ctx=_ctx("platform-retractor", "retractor"),
                    expected_sequence=2,
                    rationale="Post-publication retraction",
                )
            )

        with TestClient(app) as client:
            vis = client.get("/api/visualization")
            assert vis.status_code == 200
            gov_edges = [e for e in vis.json()["edges"] if e.get("governance_status") == "governed"]
            assert [e["assertion_id"] for e in gov_edges] == ["shared-accepted-1"]

            exp = client.get(
                f"/api/publications/{pub_id}/edges/{edge_id}/explanation",
                headers={"Origin": "http://localhost:3000"},
            )
            assert exp.status_code == 200
            assert exp.headers.get("cache-control") == "no-store"
            vary = {tok.strip().lower() for tok in (exp.headers.get("vary") or "").split(",") if tok.strip()}
            assert {"authorization", "x-tenant-id", "origin"} <= vary

            body = exp.json()
            assert body["publication"]["publication_id"] == pub_id
            assert body["edge"]["projection_edge_id"] == edge_id
            assert body["assertion"]["explanation"]["state"] == "Accepted"
            ev_by_id = {ev["evidence_id"]: ev for ev in body["assertion"]["explanation"]["evidence"]}
            assert set(ev_by_id) == {"ev-shared-pub", "ev-shared-restr"}
            assert ev_by_id["ev-shared-pub"]["redacted"] is False
            assert ev_by_id["ev-shared-pub"]["source_ref"] == "sec://edgar/aapl-public"
            assert ev_by_id["ev-shared-restr"]["redacted"] is True
            assert ev_by_id["ev-shared-restr"]["source_ref"] is None
            assert ev_by_id["ev-shared-restr"]["content_sha256"] is None

    @staticmethod
    @pytest.mark.parametrize("bad_kind", ["unresolved_evidence", "private_evidence", "private_successor"])
    def test_incompatible_shared_dependencies_fail_closed_with_atomic_rollback(
        c6_sqlite_store: tuple[str, sessionmaker[Session]],
        bad_kind: str,
    ) -> None:
        """Unresolved/private evidence or non-shared successor linked to a shared assertion aborts publication cleanly."""
        _db_url, factory = c6_sqlite_store
        now = datetime.now(tz=_UTC)

        with session_scope(factory) as session:
            _seed_shared_accepted_assertion(session, assertion_id="shared-base")
            raw = RelationshipAssertionRepository(session)
            if bad_kind in ("unresolved_evidence", "private_evidence"):
                ev_id = f"ev-{bad_kind}"
                raw.register_evidence(
                    RegisterEvidenceRequest(
                        assertion_id="shared-base",
                        evidence=EvidenceRecord(
                            evidence_id=ev_id,
                            source_ref="s3://bad/evidence",
                            content_sha256="f" * 64,
                            media_type="application/json",
                            visibility="public",
                            custody_id=f"custody-{ev_id}",
                            recorded_at=now - timedelta(minutes=30),
                        ),
                        polarity="supporting",
                        ctx=_ctx("platform-proposer", "proposer"),
                    )
                )
                if bad_kind == "private_evidence":
                    session.add(
                        EvidenceResourceAuthorityORM(
                            evidence_id=ev_id,
                            resource_class="tenant_private",
                            owner_tenant_id="tenant-alpha",
                            classified_by="alpha-op",
                            classification_source="test:bad-private-ev",
                        )
                    )
            else:
                # Private successor wired via raw supersede_atomic + private binding to simulate corrupted cross-scope link.
                raw.supersede_atomic(
                    SupersedeAtomicRequest(
                        predecessor_id="shared-base",
                        successor_proposal=AssertionProposal(
                            assertion_id="priv-succ",
                            predicate_id=_PREDICATE_ID,
                            subject_id="AAPL_BOND_2030",
                            object_id="AAPL",
                            method_id=_METHOD_ID,
                            proposition="Private successor",
                            effective_from=now - timedelta(days=1),
                        ),
                        proposal_ctx=_ctx("alpha-prop", "proposer"),
                        determination_ctx=_ctx("platform-reviewer", "acceptor"),
                        expected_sequence=2,
                        rationale="Corrupt cross-scope supersession",
                    )
                )
                session.add(
                    AssertionResourceAuthorityORM(
                        assertion_id="priv-succ",
                        resource_class="tenant_private",
                        owner_tenant_id="tenant-alpha",
                        classified_by="alpha-op",
                        classification_source="test:bad-private-succ",
                    )
                )

        job_id, exec_id = _create_running_job(factory, save_sample_graph=True)
        with pytest.raises(ResourceAuthorityIntegrityError):
            graph_admin._finalize_rebuild_success(
                session_factory=factory,
                job_id=job_id,
                execution_id=exec_id,
                graph=create_sample_database(),
                source="real_data",
                job_started_at=perf_counter(),
                lock_lost=threading.Event(),
                cancel_event=threading.Event(),
            )

        with session_scope(factory) as session:
            assert session.get(RebuildJobORM, job_id).status == RebuildJobStatus.RUNNING
            assert (
                session.execute(select(func.count()).select_from(RelationshipProjectionPublicationORM)).scalar_one()
                == 0
            )
            assert (
                session.execute(select(func.count()).select_from(RelationshipProjectionRevisionORM)).scalar_one() == 0
            )


# =============================================================================
# 3. Amended C6-3 / C6-5 Scope Lineage, No-Retirement & Legacy Non-Resurrection
# =============================================================================


class TestHistoricalScopeLineageAndCanonicalVerification:
    """Verify Sections 2, 3, and 7.1 invariants for historical qualification and recovery."""

    @staticmethod
    def test_established_scope_with_zero_accepted_edges_qualifies_and_suppresses_legacy_edge(
        c6_sqlite_store: tuple[str, sessionmaker[Session]],
    ) -> None:
        """P1 establishes scope -> shared assertion retracted -> P2 (0 edges, scope retained) qualifies; legacy edge stays absent."""
        db_url, factory = c6_sqlite_store
        with session_scope(factory) as session:
            _seed_shared_accepted_assertion(session, assertion_id="shared-p1")
        _publish_via_c6(factory)

        with session_scope(factory) as session:
            ScopedAssertionRepository(session, _shared_scope("platform-retractor", "retract")).transition(
                RepositoryTransitionRequest(
                    assertion_id="shared-p1",
                    to_state="Retracted",
                    ctx=_ctx("platform-retractor", "retractor"),
                    expected_sequence=2,
                    rationale="Retract after P1",
                )
            )
        _job2, _pub2, rev2 = _publish_via_c6(factory)

        with session_scope(factory) as session:
            edges2 = (
                session.execute(
                    select(RelationshipProjectionEdgeORM).where(RelationshipProjectionEdgeORM.revision_id == rev2)
                )
                .scalars()
                .all()
            )
            assert edges2 == []

        reloaded = providers.load_persisted_graph_if_available(db_url)
        assert reloaded is not None
        assert all(
            rtype != "corporate_link"
            for entries in reloaded.relationships.values()
            for _target, rtype, _strength in entries
        )

    @staticmethod
    def test_omitted_previously_established_scope_fails_qualification_even_when_empty(
        c6_sqlite_store: tuple[str, sessionmaker[Session]],
    ) -> None:
        """Section 2: P1 establishes scope; P2 omits it (empty edges/scopes + raw legacy corporate_link) -> P2 FAILS qualification."""
        db_url, factory = c6_sqlite_store
        with session_scope(factory) as session:
            _seed_shared_accepted_assertion(session, assertion_id="shared-establish")
        _publish_via_c6(factory)

        with session_scope(factory) as session:
            ScopedAssertionRepository(session, _shared_scope("platform-retractor", "retract")).transition(
                RepositoryTransitionRequest(
                    assertion_id="shared-establish",
                    to_state="Retracted",
                    ctx=_ctx("platform-retractor", "retractor"),
                    expected_sequence=2,
                    rationale="Retract so P2 has zero edges",
                )
            )

        # Build a rogue P2 revision that drops the established scope and attests a graph with raw legacy corporate_link.
        _contract, predicates, _transitions = load_contract_bundle()
        with session_scope(factory) as session:
            pub_time = RelationshipAssertionRepository(session).next_publication_time(_PURPOSE)
        empty_rogue_rev = project(
            ProjectRequest(
                assertions=(),
                events=(),
                evidence=(),
                evidence_links=(),
                predicate_registry=predicates,
                purpose=_PURPOSE,
                effective_at=pub_time,
                known_at=pub_time,
                previously_published_scopes=(),
            )
        )
        assert empty_rogue_rev.edges == ()
        assert empty_rogue_rev.governed_scopes == ()

        raw_graph_with_legacy = create_sample_database()
        assert ("AAPL", "corporate_link", 0.9) in raw_graph_with_legacy.relationships["AAPL_BOND_2030"]
        _persist_raw_historical_publication(
            factory,
            revision=empty_rogue_rev,
            graph=raw_graph_with_legacy,
            published_at=pub_time,
            attest=True,
        )

        with pytest.raises(providers.UnqualifiedPublicationNeedsRebuild):
            providers.load_persisted_graph_if_available(db_url)

    @staticmethod
    def test_unqualified_intervening_publication_and_recovery_preserves_scope_without_legacy_resurrection(
        c6_sqlite_store: tuple[str, sessionmaker[Session]],
    ) -> None:
        """P1 shared -> retracted -> P2 unqualified (private edge) -> P2 blocked; P3 recovery keeps scope & suppresses legacy edge."""
        db_url, factory = c6_sqlite_store
        now = datetime.now(tz=_UTC)

        with session_scope(factory) as session:
            _seed_shared_accepted_assertion(session, assertion_id="shared-lineage-1")
        _publish_via_c6(factory)

        with session_scope(factory) as session:
            ScopedAssertionRepository(session, _shared_scope("platform-retractor", "retract")).transition(
                RepositoryTransitionRequest(
                    assertion_id="shared-lineage-1",
                    to_state="Retracted",
                    ctx=_ctx("platform-retractor", "retractor"),
                    expected_sequence=2,
                    rationale="Retract shared assertion",
                )
            )
            ScopedAssertionRepository(session, _tenant_scope("tenant-alpha", "alpha-prop")).propose(
                AssertionProposal(
                    assertion_id="priv-intervening",
                    predicate_id=_PREDICATE_ID,
                    subject_id="AAPL_BOND_2030",
                    object_id="AAPL",
                    method_id=_METHOD_ID,
                    proposition="Private intervening assertion",
                    effective_from=now - timedelta(days=1),
                ),
                _ctx("alpha-prop", "proposer"),
            )
            ScopedAssertionRepository(session, _tenant_scope("tenant-alpha", "alpha-rev")).transition(
                RepositoryTransitionRequest(
                    assertion_id="priv-intervening",
                    to_state="Accepted",
                    ctx=_ctx("alpha-rev", "acceptor"),
                    expected_sequence=1,
                    rationale="Private accept",
                )
            )
            raw = RelationshipAssertionRepository(session)
            pub2_time = raw.next_publication_time(_PURPOSE)
            raw_snap = raw.load_projection_source_snapshot()
            _contract, predicates, _transitions = load_contract_bundle()
            base_graph = create_sample_database()
            eligible = tuple(
                a for a in raw_snap.assertions if a.subject_id in base_graph.assets and a.object_id in base_graph.assets
            )
            unqual_rev = project(
                ProjectRequest(
                    assertions=eligible,
                    events=raw_snap.events,
                    evidence=raw_snap.evidence,
                    evidence_links=raw_snap.evidence_links,
                    predicate_registry=predicates,
                    purpose=_PURPOSE,
                    effective_at=pub2_time,
                    known_at=pub2_time,
                    previously_published_scopes=raw.latest_published_scopes(_PURPOSE),
                )
            )
            unqual_graph = create_sample_database()
            unqual_graph.relationships = overlay_governed_relationships(
                unqual_graph.relationships, unqual_rev, predicates
            )

        _job2, pub2_id, rev2_id = _persist_raw_historical_publication(
            factory,
            revision=unqual_rev,
            graph=unqual_graph,
            published_at=pub2_time,
            attest=True,
        )
        edge2_id = _first_edge_id(factory, rev2_id)

        # P2 is blocked at startup, relationship_index, and /explanation.
        with pytest.raises(providers.UnqualifiedPublicationNeedsRebuild):
            providers.load_persisted_graph_if_available(db_url)
        with TestClient(app) as client:
            unqual_exp = client.get(f"/api/publications/{pub2_id}/edges/{edge2_id}/explanation")
            _assert_uniform_404_and_no_store(unqual_exp)

        # Simulate fresh process startup before executing the C6 recovery rebuild P3.
        graph_lifecycle.reset_graph()
        _job3, pub3_id, rev3_id = _publish_via_c6(factory)
        reloaded = providers.load_persisted_graph_if_available(db_url)
        assert reloaded is not None
        # Raw legacy corporate_link MUST NOT reappear!
        assert all(
            rtype != "corporate_link"
            for entries in reloaded.relationships.values()
            for _target, rtype, _strength in entries
        )
        with session_scope(factory) as session:
            rev3_edges = (
                session.execute(
                    select(RelationshipProjectionEdgeORM).where(RelationshipProjectionEdgeORM.revision_id == rev3_id)
                )
                .scalars()
                .all()
            )
            assert rev3_edges == []
            rev3_row = session.get(RelationshipProjectionRevisionORM, rev3_id)
            assert rev3_row is not None and _PREDICATE_ID in rev3_row.governed_scopes

        # Historical unqualified P2 MUST remain permanently inaccessible even after P3 recovers!
        with TestClient(app) as client:
            still_404 = client.get(f"/api/publications/{pub2_id}/edges/{edge2_id}/explanation")
            _assert_uniform_404_and_no_store(still_404)
            vis = client.get("/api/visualization")
            assert vis.status_code == 200
            assert vis.json()["publication"]["publication_id"] == pub3_id
            assert all(e["relationship_type"] != "corporate_link" for e in vis.json()["edges"])

    @staticmethod
    def test_unprovable_scope_continuity_fails_closed_even_with_later_or_never_eligible_shared_assertions(
        c6_sqlite_store: tuple[str, sessionmaker[Session]],
    ) -> None:
        """Unproven historical scope blocks serving & rebuild even if Proposed/future/post-known_at shared assertions exist; explicit historical classification restores recovery."""
        db_url, factory = c6_sqlite_store
        now = datetime.now(tz=_UTC)

        # P1 establishes scope EXCLUSIVELY via an unresolved legacy assertion (zero shared witnesses).
        with session_scope(factory) as session:
            raw = RelationshipAssertionRepository(session)
            raw.propose(
                AssertionProposal(
                    assertion_id="legacy-unres-sole",
                    predicate_id=_PREDICATE_ID,
                    subject_id="AAPL_BOND_2030",
                    object_id="AAPL",
                    method_id=_METHOD_ID,
                    proposition="Legacy unresolved sole witness",
                    effective_from=now - timedelta(days=2),
                ),
                _ctx("legacy-prop", "proposer"),
            )
            raw.transition(
                RepositoryTransitionRequest(
                    assertion_id="legacy-unres-sole",
                    to_state="Accepted",
                    ctx=_ctx("legacy-rev", "acceptor"),
                    expected_sequence=1,
                    rationale="Legacy accept",
                )
            )
            pub1_time = raw.next_publication_time(_PURPOSE)
            raw_snap = raw.load_projection_source_snapshot()
            _contract, predicates, _transitions = load_contract_bundle()
            base_graph = create_sample_database()
            eligible = tuple(
                a for a in raw_snap.assertions if a.subject_id in base_graph.assets and a.object_id in base_graph.assets
            )
            p1_rev = project(
                ProjectRequest(
                    assertions=eligible,
                    events=raw_snap.events,
                    evidence=raw_snap.evidence,
                    evidence_links=raw_snap.evidence_links,
                    predicate_registry=predicates,
                    purpose=_PURPOSE,
                    effective_at=pub1_time,
                    known_at=pub1_time,
                    previously_published_scopes=(),
                )
            )
            p1_graph = create_sample_database()
            p1_graph.relationships = overlay_governed_relationships(p1_graph.relationships, p1_rev, predicates)

        _job1, pub1_id, rev1_id = _persist_raw_historical_publication(
            factory,
            revision=p1_rev,
            graph=p1_graph,
            published_at=pub1_time,
            attest=True,
        )
        edge1_id = _first_edge_id(factory, rev1_id)

        # Add (a) Proposed shared assertion, (b) future-effective_from Accepted shared assertion, and
        # (c) post-known_at Accepted shared assertion with the SAME predicate — NONE may legitimize P1!
        with session_scope(factory) as session:
            ScopedAssertionRepository(session, _shared_scope("platform-proposer", "prop")).propose(
                AssertionProposal(
                    assertion_id="shared-never-accepted",
                    predicate_id=_PREDICATE_ID,
                    subject_id="AAPL_BOND_2030",
                    object_id="AAPL",
                    method_id=_METHOD_ID,
                    proposition="Proposed only",
                    effective_from=now - timedelta(days=2),
                ),
                _ctx("platform-proposer", "proposer"),
            )
            _seed_shared_accepted_assertion(
                session,
                assertion_id="shared-future-effective",
                subject_id="AAPL_BOND_2030",
                object_id="AAPL",
                proposition="Effective only in future",
                effective_from=pub1_time + timedelta(days=30),
            )
            _seed_shared_accepted_assertion(
                session,
                assertion_id="shared-recorded-later",
                subject_id="AAPL_BOND_2030",
                object_id="AAPL",
                proposition="Accepted after P1 known_at",
                effective_from=now - timedelta(days=2),
            )

        # P1 MUST still fail serving qualification and /explanation MUST return uniform 404.
        with pytest.raises(providers.UnqualifiedPublicationNeedsRebuild):
            providers.load_persisted_graph_if_available(db_url)
        with TestClient(app) as client:
            _assert_uniform_404_and_no_store(client.get(f"/api/publications/{pub1_id}/edges/{edge1_id}/explanation"))

        # Recovery rebuild MUST fail closed with UnprovableGovernedScopeContinuityError (no silent retirement or legacy resurrection).
        job_fail, exec_fail = _create_running_job(factory)
        with pytest.raises(UnprovableGovernedScopeContinuityError):
            graph_admin._finalize_rebuild_success(
                session_factory=factory,
                job_id=job_fail,
                execution_id=exec_fail,
                graph=create_sample_database(),
                source="real_data",
                job_started_at=perf_counter(),
                lock_lost=threading.Event(),
                cancel_event=threading.Event(),
            )
        with session_scope(factory) as session:
            assert (
                session.execute(select(func.count()).select_from(RelationshipProjectionPublicationORM)).scalar_one()
                == 1
            )
            assert session.get(RebuildJobORM, job_fail).status == RebuildJobStatus.RUNNING

        # Explicit out-of-band shared classification of the historical unresolved assertion restores provable continuity
        # WITHOUT mutating P1 or its stored hashes!
        with session_scope(factory) as session:
            p1_before = session.get(RelationshipProjectionRevisionORM, rev1_id)
            assert p1_before is not None
            before_hashes = (p1_before.edge_set_hash, p1_before.projection_hash)
            session.add(
                AssertionResourceAuthorityORM(
                    assertion_id="legacy-unres-sole",
                    resource_class=RESOURCE_CLASS_SHARED,
                    owner_tenant_id=None,
                    classified_by="governance-migration",
                    classification_source="test:explicit-historical-classification",
                )
            )
            # Retract shared-recorded-later so no conflict key collision occurs with legacy-unres-sole.
            ScopedAssertionRepository(session, _shared_scope("platform-retractor", "retract")).transition(
                RepositoryTransitionRequest(
                    assertion_id="shared-recorded-later",
                    to_state="Retracted",
                    ctx=_ctx("platform-retractor", "retractor"),
                    expected_sequence=2,
                    rationale="Resolve conflict before recovery",
                )
            )

        graph_lifecycle.reset_graph()
        graph_admin._finalize_rebuild_success(
            session_factory=factory,
            job_id=job_fail,
            execution_id=exec_fail,
            graph=create_sample_database(),
            source="real_data",
            job_started_at=perf_counter(),
            lock_lost=threading.Event(),
            cancel_event=threading.Event(),
        )
        reloaded = providers.load_persisted_graph_if_available(db_url)
        assert reloaded is not None
        with session_scope(factory) as session:
            p1_after = session.get(RelationshipProjectionRevisionORM, rev1_id)
            assert p1_after is not None
            assert (p1_after.edge_set_hash, p1_after.projection_hash) == before_hashes

    @staticmethod
    def test_misattributed_edge_second_bad_edge_omitted_edge_and_persisted_graph_disagreement_all_fail(
        c6_sqlite_store: tuple[str, sessionmaker[Session]],
    ) -> None:
        """Sections 3 & 7.1: misattributed witness, extra bad edge, omitted eligible edge, and graph disagreement all fail."""
        db_url, factory = c6_sqlite_store
        _contract, predicates, _transitions = load_contract_bundle()

        with session_scope(factory) as session:
            _seed_shared_accepted_assertion(session, assertion_id="shared-canon-1")
            raw = RelationshipAssertionRepository(session)
            t1 = raw.next_publication_time(_PURPOSE)

        # Case A (Section 3): Persisted edge incorrectly attributed to shared-canon-1 (tampered strength "0.42" != "0.8").
        bad_edge = ProjectionEdge(
            source_id="AAPL_BOND_2030",
            target_id="AAPL",
            edge_type="corporate_link",
            strength="0.42",
            direction="subject_to_object",
            assertion_id="shared-canon-1",
        )
        scope = (GovernedScope(purpose=_PURPOSE, predicate_id=_PREDICATE_ID),)
        bad_rev = ProjectionRevision(
            purpose=_PURPOSE,
            effective_at=t1,
            known_at=t1,
            contract_version="grac.v1",
            projector_version="projector.v2",
            edge_set_hash="a" * 64,
            projection_hash="b" * 64,
            edges=(bad_edge,),
            governed_scopes=scope,
        )
        g_bad = create_sample_database()
        g_bad.relationships = overlay_governed_relationships(g_bad.relationships, bad_rev, predicates)
        _j1, pub_bad_id, rev_bad_id = _persist_raw_historical_publication(
            factory, revision=bad_rev, graph=g_bad, published_at=t1, attest=True
        )
        edge_bad_id = _first_edge_id(factory, rev_bad_id)

        with pytest.raises(providers.UnqualifiedPublicationNeedsRebuild):
            providers.load_persisted_graph_if_available(db_url)
        with TestClient(app) as client:
            _assert_uniform_404_and_no_store(
                client.get(f"/api/publications/{pub_bad_id}/edges/{edge_bad_id}/explanation")
            )
        # Misattributed edge must NOT establish a shared scope!
        job_fail, exec_fail = _create_running_job(factory)
        with pytest.raises(UnprovableGovernedScopeContinuityError):
            graph_admin._finalize_rebuild_success(
                session_factory=factory,
                job_id=job_fail,
                execution_id=exec_fail,
                graph=create_sample_database(),
                source="real_data",
                job_started_at=perf_counter(),
                lock_lost=threading.Event(),
                cancel_event=threading.Event(),
            )

    @staticmethod
    def test_valid_witness_plus_second_bad_edge_and_omitted_eligible_edge_and_persisted_disagreement(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Section 7.1: (a) valid witness + second bad edge, (b) omitted eligible edge, (c) persisted graph disagreement."""
        _contract, predicates, _transitions = load_contract_bundle()

        def _make_store(label: str) -> tuple[str, sessionmaker[Session]]:
            p = tmp_path / f"sec71_{label}_{uuid4().hex[:6]}.db"
            u = f"sqlite:///{p.as_posix()}"
            eng = create_engine_from_url(u)
            configure_sqlite_engine(eng)
            init_db(eng)
            _reset_c6_runtime(monkeypatch, u)
            return u, create_session_factory(eng)

        # (a) Valid canonical witness alongside a SECOND incorrectly derived edge in the same publication.
        url_a, fac_a = _make_store("second_bad")
        with session_scope(fac_a) as session:
            _seed_shared_accepted_assertion(
                session, assertion_id="shared-good-a", subject_id="AAPL_BOND_2030", object_id="AAPL"
            )
            _seed_shared_accepted_assertion(
                session, assertion_id="shared-good-b", subject_id="MSFT_BOND_2028", object_id="MSFT"
            )
            ta = RelationshipAssertionRepository(session).next_publication_time(_PURPOSE)
        good_edge = ProjectionEdge(
            "AAPL_BOND_2030", "AAPL", "corporate_link", "0.8", "subject_to_object", "shared-good-a"
        )
        wrong_second_edge = ProjectionEdge(
            "MSFT_BOND_2028", "MSFT", "corporate_link", "0.33", "subject_to_object", "shared-good-b"
        )
        rev_a = ProjectionRevision(
            purpose=_PURPOSE,
            effective_at=ta,
            known_at=ta,
            contract_version="grac.v1",
            projector_version="projector.v2",
            edge_set_hash="c" * 64,
            projection_hash="d" * 64,
            edges=(good_edge, wrong_second_edge),
            governed_scopes=(GovernedScope(purpose=_PURPOSE, predicate_id=_PREDICATE_ID),),
        )
        ga = create_sample_database()
        ga.relationships = overlay_governed_relationships(ga.relationships, rev_a, predicates)
        _ja, pub_a, rev_a_id = _persist_raw_historical_publication(
            fac_a, revision=rev_a, graph=ga, published_at=ta, attest=True
        )
        edge_a_id = _first_edge_id(fac_a, rev_a_id)
        with pytest.raises(providers.UnqualifiedPublicationNeedsRebuild):
            providers.load_persisted_graph_if_available(url_a)
        with TestClient(app) as client:
            _assert_uniform_404_and_no_store(client.get(f"/api/publications/{pub_a}/edges/{edge_a_id}/explanation"))

        # (b) Omitted eligible accepted shared edge (two eligible shared assertions exist, revision emits only one).
        url_b, fac_b = _make_store("omitted")
        with session_scope(fac_b) as session:
            _seed_shared_accepted_assertion(
                session, assertion_id="shared-kept", subject_id="AAPL_BOND_2030", object_id="AAPL"
            )
            _seed_shared_accepted_assertion(
                session, assertion_id="shared-omitted", subject_id="MSFT_BOND_2028", object_id="MSFT"
            )
            raw_b = RelationshipAssertionRepository(session)
            tb = raw_b.next_publication_time(_PURPOSE)
            snap_b = raw_b.load_projection_source_snapshot()
        only_kept = tuple(a for a in snap_b.assertions if a.assertion_id == "shared-kept")
        rev_omitted = project(
            ProjectRequest(
                assertions=only_kept,
                events=snap_b.events,
                evidence=snap_b.evidence,
                evidence_links=snap_b.evidence_links,
                predicate_registry=predicates,
                purpose=_PURPOSE,
                effective_at=tb,
                known_at=tb,
                previously_published_scopes=(),
            )
        )
        gb = create_sample_database()
        gb.relationships = overlay_governed_relationships(gb.relationships, rev_omitted, predicates)
        _jb, pub_b, rev_b_id = _persist_raw_historical_publication(
            fac_b, revision=rev_omitted, graph=gb, published_at=tb, attest=True
        )
        edge_b_id = _first_edge_id(fac_b, rev_b_id)
        with pytest.raises(providers.UnqualifiedPublicationNeedsRebuild):
            providers.load_persisted_graph_if_available(url_b)
        with TestClient(app) as client:
            _assert_uniform_404_and_no_store(client.get(f"/api/publications/{pub_b}/edges/{edge_b_id}/explanation"))

        # (c) Valid canonical empty-edge revision after retraction, BUT raw legacy corporate_link re-inserted into
        # asset_relationships with a recomputed matching snapshot_sha256 -> persisted-graph agreement check fails!
        url_c, fac_c = _make_store("persisted_disagree")
        with session_scope(fac_c) as session:
            _seed_shared_accepted_assertion(session, assertion_id="shared-c1")
        _publish_via_c6(fac_c)
        with session_scope(fac_c) as session:
            ScopedAssertionRepository(session, _shared_scope("platform-retractor", "retract")).transition(
                RepositoryTransitionRequest(
                    assertion_id="shared-c1",
                    to_state="Retracted",
                    ctx=_ctx("platform-retractor", "retractor"),
                    expected_sequence=2,
                    rationale="Retract before P2",
                )
            )
            tc = RelationshipAssertionRepository(session).next_publication_time(_PURPOSE)
        empty_rev_c = project(
            ProjectRequest(
                assertions=(),
                events=(),
                evidence=(),
                evidence_links=(),
                predicate_registry=predicates,
                purpose=_PURPOSE,
                effective_at=tc,
                known_at=tc,
                previously_published_scopes=(GovernedScope(purpose=_PURPOSE, predicate_id=_PREDICATE_ID),),
            )
        )
        # Attest a graph that STILL contains raw legacy corporate_link despite governed_scopes owning corporate_link!
        gc_with_legacy = create_sample_database()
        assert ("AAPL", "corporate_link", 0.9) in gc_with_legacy.relationships["AAPL_BOND_2030"]
        _persist_raw_historical_publication(
            fac_c, revision=empty_rev_c, graph=gc_with_legacy, published_at=tc, attest=True
        )
        with pytest.raises(providers.UnqualifiedPublicationNeedsRebuild):
            providers.load_persisted_graph_if_available(url_c)


# =============================================================================
# 4. Authorization-First 503 Non-Disclosure, Atomic Binding, CAS & Fallbacks
# =============================================================================


class TestDisclosureAtomicBindingAndFallbackClosure:
    """Verify Section 4 & Section 7.2 invariants across disclosure, startup, replica sync, and environments."""

    @staticmethod
    def test_inaccessible_publication_with_malformed_metadata_returns_uniform_404_not_503(
        c6_sqlite_store: tuple[str, sessionmaker[Session]],
    ) -> None:
        """Corrupted governed_scopes on an unqualified private/unresolved publication must return 404, not 503."""
        _db_url, factory = c6_sqlite_store
        now = datetime.now(tz=_UTC)

        with session_scope(factory) as session:
            raw = RelationshipAssertionRepository(session)
            raw.propose(
                AssertionProposal(
                    assertion_id="unres-corrupt",
                    predicate_id=_PREDICATE_ID,
                    subject_id="AAPL_BOND_2030",
                    object_id="AAPL",
                    method_id=_METHOD_ID,
                    proposition="Unresolved corrupt metadata",
                    effective_from=now - timedelta(days=1),
                ),
                _ctx("legacy-prop", "proposer"),
            )
            raw.transition(
                RepositoryTransitionRequest(
                    assertion_id="unres-corrupt",
                    to_state="Accepted",
                    ctx=_ctx("legacy-rev", "acceptor"),
                    expected_sequence=1,
                    rationale="Legacy accept",
                )
            )
            t1 = raw.next_publication_time(_PURPOSE)
            snap = raw.load_projection_source_snapshot()
            _c, predicates, _t = load_contract_bundle()
            g = create_sample_database()
            rev = project(
                ProjectRequest(
                    assertions=tuple(
                        a for a in snap.assertions if a.subject_id in g.assets and a.object_id in g.assets
                    ),
                    events=snap.events,
                    evidence=snap.evidence,
                    evidence_links=snap.evidence_links,
                    predicate_registry=predicates,
                    purpose=_PURPOSE,
                    effective_at=t1,
                    known_at=t1,
                )
            )
        # Insert an attested historical publication for an unresolved assertion with malformed governed_scopes JSON.
        corrupt_job_id, corrupt_exec_id = _create_running_job(factory)
        pub_id = str(uuid4())
        rev_id = str(uuid4())
        edge_id = str(uuid4())
        with session_scope(factory) as session:
            providers.stage_graph_snapshot(session, g)
            session.flush()
            digest = compute_repository_snapshot_hash(
                AssetGraphRepository(session),
                attestation_version=ATTESTATION_VERSION_V2,
            )
            AssetGraphRepository(session).mark_rebuild_job_succeeded(
                corrupt_job_id,
                execution_id=corrupt_exec_id,
                node_count=len(g.assets),
                edge_count=sum(len(v) for v in g.relationships.values()),
                duration_ms=10,
                snapshot_sha256=digest,
                snapshot_attestation_version=ATTESTATION_VERSION_V2,
            )
            session.add(
                RelationshipProjectionRevisionORM(
                    id=rev_id,
                    purpose=_PURPOSE,
                    effective_at=t1,
                    known_at=t1,
                    contract_version="grac.v1",
                    projector_version="projector.v2",
                    edge_set_hash=rev.edge_set_hash,
                    governed_scopes="{not-valid-json",
                    projection_hash=rev.projection_hash,
                    created_at=t1,
                )
            )
            session.flush()
            session.add(
                RelationshipProjectionEdgeORM(
                    id=edge_id,
                    revision_id=rev_id,
                    source_id="AAPL_BOND_2030",
                    target_id="AAPL",
                    edge_type="corporate_link",
                    strength="0.8",
                    direction="subject_to_object",
                    assertion_id="unres-corrupt",
                )
            )
            session.add(
                RelationshipProjectionPublicationORM(
                    id=pub_id,
                    revision_id=rev_id,
                    rebuild_job_id=corrupt_job_id,
                    execution_id=corrupt_exec_id,
                    published_at=t1,
                    snapshot_sha256=digest,
                    snapshot_attestation_version=ATTESTATION_VERSION_V2,
                )
            )
            session.flush()

        # Also persist a legacy pre-attestation (snapshot_sha256=None) publication.
        _j_leg, pub_leg, rev_leg = _persist_raw_historical_publication(
            factory, revision=rev, graph=g, published_at=t1 + timedelta(seconds=1), attest=False
        )
        edge_leg = _first_edge_id(factory, rev_leg)

        with TestClient(app) as client:
            resp_nonexistent = client.get("/api/publications/nonexistent/edges/nonexistent/explanation")
            resp_corrupt_unqual = client.get(f"/api/publications/{pub_id}/edges/{edge_id}/explanation")
            resp_legacy = client.get(f"/api/publications/{pub_leg}/edges/{edge_leg}/explanation")
            for resp in (resp_nonexistent, resp_corrupt_unqual, resp_legacy):
                _assert_uniform_404_and_no_store(resp)
            assert resp_corrupt_unqual.json() == resp_nonexistent.json() == resp_legacy.json()

            # Invalid Bearer token -> 401 (never downgraded); anonymous X-Tenant-ID -> 403.
            bad_tok = client.get(
                f"/api/publications/{pub_id}/edges/{edge_id}/explanation",
                headers={"Authorization": "Bearer not-a-valid-jwt"},
            )
            assert bad_tok.status_code == 401
            assert bad_tok.headers.get("cache-control") == "no-store"

            anon_tenant = client.get(
                f"/api/publications/{pub_id}/edges/{edge_id}/explanation",
                headers={"X-Tenant-ID": "tenant-alpha"},
            )
            assert anon_tenant.status_code == 403
            assert anon_tenant.headers.get("cache-control") == "no-store"

    @staticmethod
    def test_startup_withholds_unqualified_graph_cleanly_without_crashing(
        c6_sqlite_store: tuple[str, sessionmaker[Session]],
    ) -> None:
        """_initialize_startup_graph catches UnqualifiedPublicationNeedsRebuild and leaves serving at 503."""
        _db_url, factory = c6_sqlite_store
        now = datetime.now(tz=_UTC)
        with session_scope(factory) as session:
            raw = RelationshipAssertionRepository(session)
            raw.propose(
                AssertionProposal(
                    assertion_id="unres-startup",
                    predicate_id=_PREDICATE_ID,
                    subject_id="AAPL_BOND_2030",
                    object_id="AAPL",
                    method_id=_METHOD_ID,
                    proposition="Unresolved startup row",
                    effective_from=now - timedelta(days=1),
                ),
                _ctx("legacy-prop", "proposer"),
            )
            raw.transition(
                RepositoryTransitionRequest(
                    assertion_id="unres-startup",
                    to_state="Accepted",
                    ctx=_ctx("legacy-rev", "acceptor"),
                    expected_sequence=1,
                    rationale="Legacy accept",
                )
            )
            t1 = raw.next_publication_time(_PURPOSE)
            snap = raw.load_projection_source_snapshot()
            _c, predicates, _t = load_contract_bundle()
            g = create_sample_database()
            rev = project(
                ProjectRequest(
                    assertions=tuple(
                        a for a in snap.assertions if a.subject_id in g.assets and a.object_id in g.assets
                    ),
                    events=snap.events,
                    evidence=snap.evidence,
                    evidence_links=snap.evidence_links,
                    predicate_registry=predicates,
                    purpose=_PURPOSE,
                    effective_at=t1,
                    known_at=t1,
                )
            )
        _persist_raw_historical_publication(factory, revision=rev, graph=g, published_at=t1, attest=True)

        # Startup withholds unqualified graph without raising even when clean_install=False and degradation=False.
        _initialize_startup_graph(is_clean_install=False, hosted_startup_degradation_allowed=False)
        assert graph_lifecycle.graph_state.graph is None
        assert graph_lifecycle.graph_state.verified_publication_binding is None

    @staticmethod
    def test_concurrent_publication_binds_graph_and_job_atomically_during_replica_sync(
        c6_sqlite_store: tuple[str, sessionmaker[Session]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Section 3.2: Interleaving P2 between initial probe (P1) and load atomically binds P2's graph and job_id."""
        _db_url, factory = c6_sqlite_store
        with session_scope(factory) as session:
            _seed_shared_accepted_assertion(session, assertion_id="shared-p1-atomic")
        job1, pub1, rev1 = _publish_via_c6(factory)

        # Reset replica state to simulate a cold replica syncing.
        graph_lifecycle.reset_graph()
        real_load = providers._load_persisted_graph_from_configured_store
        published_p2: dict[str, str] = {}

        def _interleave_p2_then_load(url: str) -> AssetRelationshipGraph | None:
            # Publish P2 concurrently after probe saw P1, BEFORE replica loads persisted snapshot!
            with session_scope(factory) as session:
                ScopedAssertionRepository(session, _shared_scope("platform-retractor", "retract")).transition(
                    RepositoryTransitionRequest(
                        assertion_id="shared-p1-atomic",
                        to_state="Retracted",
                        ctx=_ctx("platform-retractor", "retractor"),
                        expected_sequence=2,
                        rationale="Retract for P2",
                    )
                )
            j2, p2, r2 = _publish_via_c6(factory)
            published_p2.update({"job_id": j2, "pub_id": p2, "rev_id": r2})
            # Restore replica to uninitialized state before real_load simulates isolated replica process.
            graph_lifecycle.reset_graph()
            return real_load(url)

        monkeypatch.setattr(graph_lifecycle, "_query_latest_successful_rebuild_job_id", lambda _s: job1)
        monkeypatch.setattr(providers, "_load_persisted_graph_from_configured_store", _interleave_p2_then_load)

        graph_lifecycle.sync_with_latest_rebuild()

        assert graph_lifecycle.graph_state.graph is not None
        assert graph_lifecycle.graph_state.last_synced_job_id == published_p2["job_id"]
        assert graph_lifecycle.graph_state.last_synced_job_id != job1
        binding = graph_lifecycle.graph_state.verified_publication_binding
        assert binding is not None
        assert binding.rebuild_job_id == published_p2["job_id"]
        assert binding.publication_id == published_p2["pub_id"]
        assert binding.revision_id == published_p2["rev_id"]
        assert pub1 != published_p2["pub_id"] and rev1 != published_p2["rev_id"]

    @staticmethod
    def test_failed_older_replica_adoption_cannot_evict_or_relabel_concurrently_adopted_qualified_graph(
        c6_sqlite_store: tuple[str, sessionmaker[Session]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Section 7.2: Older failed adoption leaves concurrently adopted newer qualified graph & binding intact."""
        _db_url, factory = c6_sqlite_store
        with session_scope(factory) as session:
            _seed_shared_accepted_assertion(session, assertion_id="shared-cas-new")
        job_new, pub_new, rev_new = _publish_via_c6(factory)
        new_graph = providers.load_persisted_graph_if_available(_db_url)
        assert new_graph is not None
        new_binding = providers.get_verified_binding_for_loaded_graph(new_graph)
        assert new_binding is not None
        assert new_binding.publication_id == pub_new

        # Prime replica with an unverified pre-C6 graph (verified_publication_binding is None).
        unverified_graph = create_sample_database()
        graph_lifecycle.set_graph(unverified_graph)
        assert graph_lifecycle.graph_state.verified_publication_binding is None

        # Simulate adoption A starting against unverified_graph; while A is in flight, adoption B adopts new_graph,
        # and then adoption A fails with UnqualifiedPublicationNeedsRebuild.
        def _concurrent_adopt_then_fail(_url: str) -> AssetRelationshipGraph | None:
            adopted = graph_lifecycle.synchronize_runtime_graph(new_graph, job_id=job_new)
            assert adopted is True
            raise providers.UnqualifiedPublicationNeedsRebuild("Stale adoption failed")

        monkeypatch.setattr(graph_lifecycle, "_query_latest_successful_rebuild_job_id", lambda _s: "stale-unqual-job")
        monkeypatch.setattr(providers, "_load_persisted_graph_from_configured_store", _concurrent_adopt_then_fail)

        graph_lifecycle.sync_with_latest_rebuild()

        # Newer qualified graph & binding MUST be untouched!
        assert graph_lifecycle.graph_state.graph is new_graph
        assert graph_lifecycle.graph_state.last_synced_job_id == job_new
        assert graph_lifecycle.graph_state.verified_publication_binding == new_binding
        assert graph_lifecycle.graph_state.verified_publication_binding.revision_id == rev_new
        assert graph_lifecycle.get_runtime_lifecycle_state() == graph_lifecycle.GraphRuntimeLifecycleState.READY

        # Verify atomic clearing on set_graph, set_graph_factory, and reset_graph.
        graph_lifecycle.set_graph(create_sample_database())
        assert graph_lifecycle.graph_state.verified_publication_binding is None
        graph_lifecycle.synchronize_runtime_graph(new_graph, job_id=job_new)
        assert graph_lifecycle.graph_state.verified_publication_binding == new_binding
        graph_lifecycle.set_graph_factory(create_sample_database)
        assert graph_lifecycle.graph_state.verified_publication_binding is None
        graph_lifecycle.synchronize_runtime_graph(new_graph, job_id=job_new)
        assert graph_lifecycle.graph_state.verified_publication_binding == new_binding
        graph_lifecycle.reset_graph()
        assert graph_lifecycle.graph_state.verified_publication_binding is None

    @staticmethod
    def test_failed_replica_adoption_evicts_unverified_pre_c6_graph_when_unchanged(
        c6_sqlite_store: tuple[str, sessionmaker[Session]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Section 3.4: When unchanged runtime holds an unverified graph, failed adoption evicts it to FAILED/503."""
        _db_url, _factory = c6_sqlite_store
        graph_lifecycle.set_graph(create_sample_database())
        assert graph_lifecycle.graph_state.graph is not None
        assert graph_lifecycle.graph_state.verified_publication_binding is None

        monkeypatch.setattr(graph_lifecycle, "_query_latest_successful_rebuild_job_id", lambda _s: "unqual-job")
        monkeypatch.setattr(
            providers,
            "_load_persisted_graph_from_configured_store",
            lambda _u: (_ for _ in ()).throw(providers.UnqualifiedPublicationNeedsRebuild("Unqualified")),
        )

        graph_lifecycle.sync_with_latest_rebuild()

        assert graph_lifecycle.graph_state.graph is None
        assert graph_lifecycle.graph_state.verified_publication_binding is None
        assert graph_lifecycle.get_runtime_lifecycle_state() == graph_lifecycle.GraphRuntimeLifecycleState.FAILED

    @staticmethod
    @pytest.mark.parametrize(
        ("env_name", "vercel_env"),
        [
            (DeploymentEnvironment.PRODUCTION, None),
            (DeploymentEnvironment.STAGING, None),
            (DeploymentEnvironment.PREVIEW, None),
            (DeploymentEnvironment.DEVELOPMENT, DeploymentEnvironment.PREVIEW),
            (DeploymentEnvironment.DEVELOPMENT, DeploymentEnvironment.STAGING),
            (DeploymentEnvironment.DEVELOPMENT, DeploymentEnvironment.PRODUCTION),
        ],
    )
    def test_unattested_graph_and_index_fallbacks_closed_outside_explicit_dev_or_test(
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        env_name: DeploymentEnvironment,
        vercel_env: DeploymentEnvironment | None,
    ) -> None:
        """Section 4: Production, staging, and preview reject cache/real-data, unmanaged, and unbound fallbacks."""
        cache_file = tmp_path / "cache.json"
        cache_file.write_text("{}", encoding="utf-8")
        non_dev_settings = providers.GraphLifecycleSettings(
            asset_graph_database_url=None,
            database_url=None,
            env=env_name,
            vercel_env=vercel_env,
            graph_cache_path=str(cache_file),
            use_real_data_fetcher=True,
        )
        assert providers.is_explicit_dev_or_test_environment(non_dev_settings) is False

        graph_lifecycle.reset_graph()
        monkeypatch.setattr(providers, "get_graph_lifecycle_settings", lambda: non_dev_settings)
        monkeypatch.setattr(relationship_index_service, "get_graph_lifecycle_settings", lambda: non_dev_settings)

        # 1. initialize_graph_runtime refuses cache/real-data fallback.
        with pytest.raises(providers.AuthoritativeGraphUnavailableError):
            graph_lifecycle.initialize_graph_runtime()

        # 2. Unmanaged graph fails closed with 503 in relationship_index.
        unmanaged = AssetRelationshipGraph()
        with pytest.raises(HTTPException) as exc_unmanaged:
            relationship_index_service.load_governed_relationship_snapshot(unmanaged)
        assert exc_unmanaged.value.status_code == 503

        # 3. Unbound managed graph (rebuild_job_id is None) fails closed with 503 in relationship_index.
        graph_lifecycle.set_graph(unmanaged)
        try:
            with pytest.raises(graph_lifecycle.AuthoritativeGraphUnavailableError):
                graph_lifecycle.get_graph()
            with pytest.raises(graph_lifecycle.AuthoritativeGraphUnavailableError):
                graph_lifecycle.get_graph_with_startup_source()
            with pytest.raises(HTTPException) as exc_unbound:
                relationship_index_service.load_governed_relationship_snapshot(unmanaged)
            assert exc_unbound.value.status_code == 503
        finally:
            graph_lifecycle.reset_graph()

    @staticmethod
    def test_query_latest_successful_rebuild_job_id_ignores_unattested_jobs_without_publication(
        c6_sqlite_store: tuple[str, sessionmaker[Session]],
    ) -> None:
        """Path F-4: _query_latest_successful_rebuild_job_id never falls back to raw RebuildJobORM rows."""
        db_url, factory = c6_sqlite_store
        job_id, exec_id = _create_running_job(factory, save_sample_graph=True)
        with session_scope(factory) as session:
            AssetGraphRepository(session).mark_rebuild_job_succeeded(
                job_id,
                execution_id=exec_id,
                node_count=1,
                edge_count=0,
                duration_ms=5,
            )
        settings = providers.GraphLifecycleSettings(asset_graph_database_url=db_url)
        assert graph_lifecycle._query_latest_successful_rebuild_job_id(settings) is None


# =============================================================================
# 5. Real Disposable PostgreSQL 15/16 Restricted-Role Qualification
# =============================================================================


def _ephemeral_pg_base_url() -> str | None:
    """Return verified disposable PostgreSQL URL when enabled, else None."""
    if os.environ.get("FARDB_EPHEMERAL_POSTGRES_LEDGER_TESTS") != "1":
        return None
    val = (os.environ.get("FARDB_EPHEMERAL_POSTGRES_URL") or "").strip()
    if not val:
        pytest.fail("FARDB_EPHEMERAL_POSTGRES_URL is required when FARDB_EPHEMERAL_POSTGRES_LEDGER_TESTS=1")
    from scripts.postgresql_ledger import PlannedTarget, assert_profile_write_allowed
    from tests.integration.postgresql_disposable_cluster import attested_connection

    target = PlannedTarget(
        logical_targets=("graph",),
        profile="graph",
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=val,
    )
    assert_profile_write_allowed(target)
    parsed = urlsplit(val)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["sslmode"] = "disable"
    normalized = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))
    assert_profile_write_allowed(replace(target, database_url=normalized))
    with attested_connection(normalized):
        pass
    return normalized


@pytest.fixture
def pg_c6_restricted_store(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[str, str, sessionmaker[Session], sessionmaker[Session]]]:
    """Create a disposable PostgreSQL graph database with ledger applied and a restricted fardb_runtime_graph login."""
    base_url = _ephemeral_pg_base_url()
    if base_url is None:
        pytest.skip("Set FARDB_EPHEMERAL_POSTGRES_LEDGER_TESTS=1 to run PostgreSQL C6 qualification")
    assert isinstance(base_url, str)

    import time

    from psycopg2 import sql

    from scripts.postgresql_ledger import (
        PlannedTarget,
        apply_profile_to_database,
        load_and_validate_manifest,
    )
    from src.data.database import (
        RUNTIME_CAPABILITY_ROLES,
        verify_database_schema,
        verify_runtime_database_authority,
    )
    from tests.integration.postgresql_disposable_cluster import (
        ContainerCliRunner,
        connect_owned_attested,
        execute_capability_bootstrap,
        owned_role_oid,
        record_created_role,
    )

    suffix = uuid4().hex[:10]
    db_name = f"c6_pub_{suffix}"
    login_role = "fardb_login_graph"
    login_pw = f"pw_{uuid4().hex}"
    parts = urlsplit(base_url)
    admin_db_url = urlunsplit((parts.scheme, parts.netloc, f"/{db_name}", parts.query, parts.fragment))
    host = parts.hostname or "127.0.0.1"
    port = f":{parts.port}" if parts.port is not None else ""
    runtime_db_url = urlunsplit(
        (parts.scheme, f"{login_role}:{login_pw}@{host}{port}", f"/{db_name}", parts.query, parts.fragment)
    )

    db_created = False
    role_created = False
    admin_engine = None
    runtime_engine = None
    try:
        conn = connect_owned_attested(base_url)
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
                    (["fardb_runtime_auth", "fardb_runtime_graph", "fardb_runtime_coordination"],),
                )
                preexisting = {row[0] for row in cur.fetchall()}
                execute_capability_bootstrap(cur)
                cur.execute(
                    "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
                    (["fardb_runtime_auth", "fardb_runtime_graph", "fardb_runtime_coordination"],),
                )
                for (rname,) in cur.fetchall():
                    if rname not in preexisting:
                        record_created_role(conn, rname, canonical_test_role=True)
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
                db_created = True
                cur.execute(
                    sql.SQL(
                        "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION PASSWORD %s"
                    ).format(sql.Identifier(login_role)),
                    (login_pw,),
                )
                role_created = True
                record_created_role(conn, login_role, canonical_test_role=True)
                cur.execute(
                    sql.SQL("GRANT {} TO {}").format(
                        sql.Identifier(RUNTIME_CAPABILITY_ROLES["graph"]),
                        sql.Identifier(login_role),
                    )
                )
                cur.execute(
                    sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                        sql.Identifier(db_name),
                        sql.Identifier(login_role),
                    )
                )
        finally:
            conn.close()

        manifest = load_and_validate_manifest()
        target = PlannedTarget(
            logical_targets=("graph",),
            profile="graph",
            lineage="fresh-v1",
            execution_class="loopback",
            fingerprint="0" * 64,
            database_url=admin_db_url,
        )
        with ContainerCliRunner(admin_db_url) as runner:
            apply_profile_to_database(target, manifest, runner=runner)

        admin_engine = create_engine(admin_db_url, future=True, connect_args=_PG_CONNECT_ARGS)
        runtime_engine = create_engine(runtime_db_url, future=True, connect_args=_PG_CONNECT_ARGS)
        verify_database_schema(runtime_engine, required_capabilities={"graph"})
        verify_runtime_database_authority(runtime_engine, required_capabilities={"graph"})
        admin_factory = create_session_factory(admin_engine)
        runtime_factory = create_session_factory(runtime_engine)
        _reset_c6_runtime(monkeypatch, runtime_db_url)
        yield runtime_db_url, admin_db_url, runtime_factory, admin_factory
    finally:
        _reset_c6_runtime(monkeypatch, None)
        if runtime_engine is not None:
            runtime_engine.dispose()
        if admin_engine is not None:
            admin_engine.dispose()
        if db_created or role_created:
            cleanup_conn = connect_owned_attested(base_url)
            cleanup_conn.autocommit = True
            try:
                with cleanup_conn.cursor() as cur:
                    if db_created:
                        cur.execute(
                            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE datname = %s AND pid <> pg_backend_pid()",
                            (db_name,),
                        )
                        deadline = time.monotonic() + 5.0
                        while time.monotonic() < deadline:
                            cur.execute(
                                "SELECT count(*) FROM pg_stat_activity "
                                "WHERE datname = %s AND pid <> pg_backend_pid()",
                                (db_name,),
                            )
                            row = cur.fetchone()
                            if row is not None and int(row[0]) == 0:
                                break
                            time.sleep(0.05)
                        cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))
                    if role_created and owned_role_oid(login_role) is not None:
                        cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(login_role)))
            finally:
                cleanup_conn.close()


class TestSharedPublicationAuthorityPostgreSQL:
    """Real PostgreSQL 15/16 qualification under restricted fardb_runtime_graph capability role."""

    @staticmethod
    def test_pg_restricted_role_shared_projection_reload_explanation_read_committed_and_recovery(
        pg_c6_restricted_store: tuple[str, str, sessionmaker[Session], sessionmaker[Session]],
    ) -> None:
        """Prove full C6 chain, READ COMMITTED rejection, unqualified historical denial, and recovery on PostgreSQL."""
        runtime_url, _admin_url, runtime_factory, _admin_factory = pg_c6_restricted_store
        now = datetime.now(tz=_UTC)

        # 1. Under restricted fardb_runtime_graph login: seed shared + private + unresolved assertions.
        with session_scope(runtime_factory) as session:
            _seed_shared_accepted_assertion(
                session,
                assertion_id="pg-shared-1",
                evidence_specs=(
                    ("pg-ev-pub", "sec://edgar/pg-public", "public"),
                    ("pg-ev-restr", "s3://vault/pg-secret", "restricted"),
                ),
            )
            ScopedAssertionRepository(session, _tenant_scope("tenant-alpha", "alpha-prop")).propose(
                AssertionProposal(
                    assertion_id="pg-priv-1",
                    predicate_id=_PREDICATE_ID,
                    subject_id="MSFT_BOND_2028",
                    object_id="MSFT",
                    method_id=_METHOD_ID,
                    proposition="PG tenant alpha private assertion",
                    effective_from=now - timedelta(days=1),
                ),
                _ctx("alpha-prop", "proposer"),
            )
            ScopedAssertionRepository(session, _tenant_scope("tenant-alpha", "alpha-rev")).transition(
                RepositoryTransitionRequest(
                    assertion_id="pg-priv-1",
                    to_state="Accepted",
                    ctx=_ctx("alpha-rev", "acceptor"),
                    expected_sequence=1,
                    rationale="Private accept",
                )
            )
            raw = RelationshipAssertionRepository(session)
            raw.propose(
                AssertionProposal(
                    assertion_id="pg-unres-1",
                    predicate_id=_PREDICATE_ID,
                    subject_id="GOOGL_BOND_2032",
                    object_id="GOOGL",
                    method_id=_METHOD_ID,
                    proposition="PG unresolved assertion",
                    effective_from=now - timedelta(days=1),
                ),
                _ctx("legacy-prop", "proposer"),
            )
            raw.transition(
                RepositoryTransitionRequest(
                    assertion_id="pg-unres-1",
                    to_state="Accepted",
                    ctx=_ctx("legacy-rev", "acceptor"),
                    expected_sequence=1,
                    rationale="Legacy accept",
                )
            )

        # 2. Publish P1 via C6 under restricted runtime role.
        job1, pub1_id, rev1_id = _publish_via_c6(runtime_factory)
        edge1_id = _first_edge_id(runtime_factory, rev1_id)

        # 3. Verify startup reload under REPEATABLE READ + atomic binding + private/unresolved exclusion.
        reloaded = providers.load_persisted_graph_if_available(runtime_url)
        assert reloaded is not None
        binding = providers.get_verified_binding_for_loaded_graph(reloaded)
        assert binding is not None
        assert binding.rebuild_job_id == job1 and binding.publication_id == pub1_id and binding.revision_id == rev1_id
        assert ("AAPL", "corporate_link", 0.8) in reloaded.relationships["AAPL_BOND_2030"]

        # 4. Verify READ COMMITTED caller-owned transaction is rejected fail-closed!
        with runtime_factory() as rc_session:
            rc_session.execute(text("SELECT 1")).scalar_one()
            with pytest.raises(ResourceAuthorityIntegrityError):
                ScopedSharedPublicationRepository.qualify_shared_publication(rc_session, pub1_id)

        # 5. Verify /api/visualization & /explanation work under restricted runtime role with redaction.
        with TestClient(app) as client:
            vis = client.get("/api/visualization")
            assert vis.status_code == 200
            gov_edges = [e for e in vis.json()["edges"] if e.get("governance_status") == "governed"]
            assert [e["assertion_id"] for e in gov_edges] == ["pg-shared-1"]

            exp = client.get(f"/api/publications/{pub1_id}/edges/{edge1_id}/explanation")
            assert exp.status_code == 200
            assert exp.headers.get("cache-control") == "no-store"
            ev_map = {ev["evidence_id"]: ev for ev in exp.json()["assertion"]["explanation"]["evidence"]}
            assert ev_map["pg-ev-pub"]["redacted"] is False
            assert ev_map["pg-ev-restr"]["redacted"] is True
            assert ev_map["pg-ev-restr"]["source_ref"] is None

        # 6. Retract pg-shared-1, insert an intervening unqualified P2 (containing pg-priv-1), prove P2 is blocked,
        # and prove C6 recovery P3 succeeds without resurrecting raw legacy corporate_link!
        with session_scope(runtime_factory) as session:
            ScopedAssertionRepository(session, _shared_scope("platform-retractor", "retract")).transition(
                RepositoryTransitionRequest(
                    assertion_id="pg-shared-1",
                    to_state="Retracted",
                    ctx=_ctx("platform-retractor", "retractor"),
                    expected_sequence=2,
                    rationale="Retract before P2",
                )
            )
            raw = RelationshipAssertionRepository(session)
            t2 = raw.next_publication_time(_PURPOSE)
            snap = raw.load_projection_source_snapshot()
            _c, predicates, _t = load_contract_bundle()
            g_base = create_sample_database()
            rev_p2 = project(
                ProjectRequest(
                    assertions=tuple(
                        a for a in snap.assertions if a.subject_id in g_base.assets and a.object_id in g_base.assets
                    ),
                    events=snap.events,
                    evidence=snap.evidence,
                    evidence_links=snap.evidence_links,
                    predicate_registry=predicates,
                    purpose=_PURPOSE,
                    effective_at=t2,
                    known_at=t2,
                    previously_published_scopes=raw.latest_published_scopes(_PURPOSE),
                )
            )
            g_p2 = create_sample_database()
            g_p2.relationships = overlay_governed_relationships(g_p2.relationships, rev_p2, predicates)

        _j2, pub2_id, rev2_id = _persist_raw_historical_publication(
            runtime_factory, revision=rev_p2, graph=g_p2, published_at=t2, attest=True
        )
        edge2_id = _first_edge_id(runtime_factory, rev2_id)

        with pytest.raises(providers.UnqualifiedPublicationNeedsRebuild):
            providers.load_persisted_graph_if_available(runtime_url)
        with TestClient(app) as client:
            _assert_uniform_404_and_no_store(client.get(f"/api/publications/{pub2_id}/edges/{edge2_id}/explanation"))

        graph_lifecycle.reset_graph()
        _j3, pub3_id, _rev3_id = _publish_via_c6(runtime_factory)
        reloaded_p3 = providers.load_persisted_graph_if_available(runtime_url)
        assert reloaded_p3 is not None
        assert all(
            rtype != "corporate_link" for entries in reloaded_p3.relationships.values() for _t, rtype, _s in entries
        )
        with TestClient(app) as client:
            _assert_uniform_404_and_no_store(client.get(f"/api/publications/{pub2_id}/edges/{edge2_id}/explanation"))
            vis3 = client.get("/api/visualization")
            assert vis3.status_code == 200
            assert vis3.json()["publication"]["publication_id"] == pub3_id


def test_lifecycle_serving_requires_verified_publication(
    c6_sqlite_store: tuple[str, sessionmaker[Session]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real successful job cannot qualify a replacement graph for any reader."""
    from unittest.mock import Mock

    from api import router_helpers
    from api.routers import onboarding, system

    _, factory = c6_sqlite_store
    job_id, _, _ = _publish_via_c6(factory)
    verifier = Mock(wraps=onboarding.get_active_agc_verifier())
    verifier.verifier_id = "test-verifier"
    monkeypatch.setattr(onboarding, "get_active_agc_verifier", lambda: verifier)
    graph_lifecycle.set_graph(create_sample_database())
    with graph_lifecycle.graph_lock:
        graph_lifecycle.graph_state.last_synced_job_id = job_id

    for read in (graph_lifecycle.get_graph, graph_lifecycle.get_graph_with_startup_source, router_helpers.get_graph):
        with pytest.raises(graph_lifecycle.AuthoritativeGraphUnavailableError):
            read()
    assert not system._get_graph_health().available
    assert onboarding._evaluate_agc_summary().certificate_status == "failed"
    verifier.evaluate_graph_readiness.assert_not_called()

    graph_lifecycle.reset_graph()
    graph, source = graph_lifecycle.get_graph_with_startup_source()
    assert source is not None and source.persistence_loaded
    assert graph_lifecycle.get_graph() is graph
    assert router_helpers.get_graph() is graph
    assert system._get_graph_health().available
    onboarding._evaluate_agc_summary()
    verifier.evaluate_graph_readiness.assert_called_once_with(graph)
    relationship_index_service.load_governed_relationship_snapshot(graph)

    # A valid binding copied onto a different graph must not authorize it.
    with graph_lifecycle.graph_lock:
        graph_lifecycle.graph_state.graph = create_sample_database()
    with pytest.raises(graph_lifecycle.AuthoritativeGraphUnavailableError):
        graph_lifecycle.get_graph()


def _raw_replay_revision(factory: sessionmaker[Session], *, declare_prior: bool = False) -> ProjectionRevision:
    """Build a canonical revision independently of the serving qualification gate."""
    with session_scope(factory) as session:
        raw = RelationshipAssertionRepository(session)
        moment = raw.next_publication_time(_PURPOSE)
        snap = raw.load_projection_source_snapshot()
    return project(
        ProjectRequest(
            assertions=snap.assertions,
            events=snap.events,
            evidence=snap.evidence,
            evidence_links=snap.evidence_links,
            predicate_registry=load_contract_bundle()[1],
            purpose=_PURPOSE,
            effective_at=moment,
            known_at=moment,
            previously_published_scopes=(
                (GovernedScope(purpose=_PURPOSE, predicate_id=_PREDICATE_ID),) if declare_prior else ()
            ),
        )
    )


def test_later_corrupt_metadata_does_not_hide_qualified_history(
    c6_sqlite_store: tuple[str, sessionmaker[Session]],
) -> None:
    """Only the target and its predecessors participate in historical validation."""
    from sqlalchemy import event

    _, factory = c6_sqlite_store
    with session_scope(factory) as session:
        _seed_shared_accepted_assertion(session, assertion_id="historical-edge")
    _, first, rev = _publish_via_c6(factory)
    edge = _first_edge_id(factory, rev)
    url = f"/api/publications/{first}/edges/{edge}/explanation"
    with TestClient(app) as client:
        before = client.get(url)
        assert before.status_code == 200

        def corrupt_insert(_mapper, _connection, row):
            row.governed_scopes = "{"

        event.listen(RelationshipProjectionRevisionORM, "before_insert", corrupt_insert)
        try:
            _, second, _ = _persist_raw_historical_publication(
                factory, revision=_raw_replay_revision(factory), graph=create_sample_database()
            )
        finally:
            event.remove(RelationshipProjectionRevisionORM, "before_insert", corrupt_insert)
        after = client.get(url)
        assert after.status_code == 200
        assert after.json() == before.json()
    _, third, _ = _persist_raw_historical_publication(
        factory, revision=_raw_replay_revision(factory), graph=create_sample_database()
    )
    with session_scope(factory) as session:
        for target in (second, third):
            assert (
                ScopedSharedPublicationRepository.qualify_shared_publication(
                    session, target, fail_on_corrupt_metadata=False
                )
                is None
            )


def test_later_witness_cannot_repair_unsupported_prefix(
    c6_sqlite_store: tuple[str, sessionmaker[Session]],
) -> None:
    """An unsupported scope in P1 blocks P2 qualification and P3 recovery despite a real P2 witness."""
    _, factory = c6_sqlite_store
    first = _raw_replay_revision(factory, declare_prior=True)
    assert first.governed_scopes and not first.edges
    _persist_raw_historical_publication(factory, revision=first, graph=create_sample_database())
    with session_scope(factory) as session:
        _seed_shared_accepted_assertion(session, assertion_id="later-witness")
    second = _raw_replay_revision(factory, declare_prior=True)
    assert len(second.edges) == 1
    _, target, _ = _persist_raw_historical_publication(factory, revision=second, graph=create_sample_database())
    with session_scope(factory) as session:
        assert ScopedSharedPublicationRepository.qualify_shared_publication(session, target) is None
    with pytest.raises(UnprovableGovernedScopeContinuityError):
        _publish_via_c6(factory)
    with session_scope(factory) as session:
        assert len(session.execute(select(RelationshipProjectionPublicationORM)).all()) == 2


@pytest.mark.parametrize(
    "invalid", ["purpose", "projection_hash", "edge_set_hash", "contract_version", "projector_version"]
)
def test_empty_publication_requires_registered_canonical_replay(
    c6_sqlite_store: tuple[str, sessionmaker[Session]], invalid: str
) -> None:
    """Even an empty publication must match the frozen financial projector."""
    _, factory = c6_sqlite_store
    original = _raw_replay_revision(factory)
    _, valid, _ = _persist_raw_historical_publication(factory, revision=original, graph=create_sample_database())
    with session_scope(factory) as session:
        assert ScopedSharedPublicationRepository.qualify_shared_publication(session, valid) is not None
    revision = _raw_replay_revision(factory)
    if invalid == "purpose":
        revision = replace(revision, purpose="unregistered")
    elif invalid == "projection_hash":
        revision = replace(revision, projection_hash="0" * 64)
    elif invalid == "edge_set_hash":
        revision = replace(revision, edge_set_hash="0" * 64)
    elif invalid == "contract_version":
        revision = replace(revision, contract_version="unregistered")
    else:
        revision = replace(revision, projector_version="unregistered")
    _, target, _ = _persist_raw_historical_publication(
        factory, revision=revision, graph=create_sample_database(), direct=invalid == "purpose"
    )
    with session_scope(factory) as session:
        assert ScopedSharedPublicationRepository.qualify_shared_publication(session, target) is None
    if invalid == "purpose":
        with pytest.raises(ValueError, match="publication membership"):
            _persist_raw_historical_publication(factory, revision=revision, graph=create_sample_database())


def test_pg_membership_transaction_boundary(pg_c6_restricted_store):
    """Race independent restricted writers against snapshots, savepoints and deferred checks."""
    from sqlalchemy.exc import DBAPIError

    from src.data.publication_asset_membership import manifest_digest

    url, _, factory, _ = pg_c6_restricted_store
    original_job, original, revision = _publish_via_c6(factory)
    with factory() as session:
        assert ScopedSharedPublicationRepository.qualify_shared_publication(session, original) is not None
        row = (
            session.execute(text("SELECT * FROM publication_asset_membership WHERE publication_id=:p"), {"p": original})
            .mappings()
            .one()
        )
    import json

    ids = json.loads(row.asset_ids_json)
    parent = text("""INSERT INTO relationship_projection_publications
        (id,revision_id,rebuild_job_id,published_at,execution_id,snapshot_sha256,snapshot_attestation_version)
        VALUES (:p,:r,:j,clock_timestamp(),:e,:d,'v2')""")
    member = text("""INSERT INTO publication_asset_membership
        VALUES (:p,'sealed_v1',:r,:j,:e,'v2',:d,:purpose,1,:n,:ids,:digest)""")

    def candidate():
        pid, job = str(uuid4()), str(uuid4())
        ident = (pid, revision, job, row.execution_id, "v2", row.snapshot_sha256, _PURPOSE)
        with session_scope(factory) as session:
            session.execute(
                text("""INSERT INTO rebuild_jobs
                (job_id,status,requested_by,created_at,updated_at,execution_id,node_count,edge_count,
                 snapshot_sha256,snapshot_attestation_version,completed_at)
                SELECT :j,status,requested_by,created_at,updated_at,execution_id,node_count,edge_count,
                 snapshot_sha256,snapshot_attestation_version,completed_at FROM rebuild_jobs WHERE job_id=:src"""),
                {"j": job, "src": original_job},
            )
        return dict(
            p=pid,
            r=revision,
            j=job,
            e=row.execution_id,
            d=row.snapshot_sha256,
            purpose=_PURPOSE,
            n=len(ids),
            ids=row.asset_ids_json,
            digest=manifest_digest(ident, ids),
        )

    def fixed(session, level="REPEATABLE READ"):
        session.connection(execution_options={"isolation_level": level})
        assert session.scalar(text("SHOW transaction_isolation")) == level.lower()

    def denied(operation, *codes, message=None, constraint=None):
        with pytest.raises(DBAPIError) as error:
            operation()
        diagnostic = error.value.orig.diag
        assert error.value.orig.pgcode in codes
        if message is not None:
            assert diagnostic.message_primary == message
        if constraint is not None:
            assert diagnostic.constraint_name == constraint

    for level in ("READ COMMITTED", "READ UNCOMMITTED"):
        values = candidate()
        with factory() as a:
            fixed(a, level)
            denied(
                lambda values=values: a.execute(member, values), "23514", message="fixed publication snapshot required"
            )
    for level in ("REPEATABLE READ", "SERIALIZABLE"):
        for order in ("member-first", "parent-first", "stale", "imported"):
            values = candidate()
            with factory() as a, factory() as b:
                fixed(a, level)
                fixed(b, level)
                if order == "imported":
                    snapshot = b.scalar(text("SELECT pg_export_snapshot()"))
                    a.execute(text("SET TRANSACTION SNAPSHOT :snapshot"), {"snapshot": snapshot})
                assert a.scalar(text("SELECT pg_backend_pid()")) != b.scalar(text("SELECT pg_backend_pid()"))
                if order == "member-first":
                    a.execute(member, values)
                b.execute(parent, values)
                if order == "parent-first":
                    a.execute(member, values)
                b.commit()
                assert (
                    a.scalar(text("SELECT count(*) FROM relationship_projection_publications WHERE id=:p"), values) == 0
                )
                if order in ("stale", "imported"):
                    a.execute(member, values)
                denied(
                    lambda: a.execute(text("SET CONSTRAINTS fardb_membership_seal_v1 IMMEDIATE")),
                    "23514",
                    message="unsealed publication",
                )
            with factory() as fresh:
                fixed(fresh)
                assert (
                    fresh.scalar(
                        text("SELECT count(*) FROM publication_asset_membership WHERE publication_id=:p"), values
                    )
                    == 0
                )
                assert ScopedSharedPublicationRepository.qualify_shared_publication(fresh, values["p"]) is None
                denied(
                    lambda values=values: fresh.execute(member, values), "23514", message="publication already exists"
                )
    with pytest.raises(providers.UnqualifiedPublicationNeedsRebuild):
        providers.load_persisted_graph_if_available(url)
    values = candidate()
    with factory() as a:
        fixed(a)
        a.execute(member, values)
        denied(
            lambda: a.execute(text("SET CONSTRAINTS fk_pam_publication IMMEDIATE")),
            "23503",
            constraint="fk_pam_publication",
        )
    with factory() as a:
        fixed(a)
        a.execute(member, values)
        denied(lambda: a.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")), "25001")
    with factory() as a, factory() as b:
        fixed(a)
        fixed(b)
        a.execute(member, values)
        b.execute(text("SET LOCAL lock_timeout='250ms'"))
        denied(lambda: b.execute(member, values), "55P03")
        a.rollback()
    with factory() as a:
        fixed(a)
        savepoint = a.begin_nested()
        a.execute(member, values)
        a.execute(parent, values)
        savepoint.rollback()
        a.commit()
    with factory() as a:
        fixed(a)
        a.execute(member, values)
        a.execute(parent, values)
        a.execute(text("SET LOCAL statement_timeout='100ms'"))
        denied(lambda: a.execute(text("SELECT pg_sleep(1)")), "57014")
        a.rollback()
    with factory() as a:
        fixed(a)
        a.execute(member, values)
        a.execute(parent, values)
        a.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        a.commit()
    with factory() as a:
        fixed(a)
        assert ScopedSharedPublicationRepository.qualify_shared_publication(a, values["p"]) is not None
        denied(lambda: a.execute(member, values), "23514", message="publication already exists")


def test_nonempty_legacy_membership_recovery(c6_sqlite_store):
    """Keep P1 scope proof after losing payload evidence, then rebuild without inferred membership."""
    from src.data.publication_asset_membership_schema import install_sqlite

    url, factory = c6_sqlite_store
    with session_scope(factory) as session:
        _seed_shared_accepted_assertion(session, assertion_id="legacy-authority")
    _, first, _ = _publish_via_c6(factory)
    with session_scope(factory) as session:
        ScopedAssertionRepository(session, _shared_scope("platform-retractor", "retract")).transition(
            RepositoryTransitionRequest(
                assertion_id="legacy-authority",
                to_state="Retracted",
                ctx=_ctx("platform-retractor", "retractor"),
                expected_sequence=2,
                rationale="Retract before upgrade",
            )
        )
    _, second, _ = _publish_via_c6(factory)
    with factory() as session:
        engine = session.get_bind()
        before = session.execute(text("SELECT * FROM relationship_projection_publications ORDER BY id")).all()
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE publication_asset_membership")
    with pytest.raises(RuntimeError, match="explicit legacy"):
        init_db(engine)
    assert init_db(engine, upgrade_membership=True) == 2
    with pytest.raises(RuntimeError, match="already installed"):
        install_sqlite(engine, upgrade=True)
    with factory() as session:
        assert session.execute(text("SELECT * FROM relationship_projection_publications ORDER BY id")).all() == before
        assert (
            session.scalar(
                text(
                    "SELECT count(*) FROM publication_asset_membership WHERE record_kind='legacy_marker' AND asset_ids_json IS NULL"
                )
            )
            == 2
        )
        assert ScopedSharedPublicationRepository.qualify_shared_publication(session, first) is None
        assert ScopedSharedPublicationRepository.qualify_shared_publication(session, second) is not None
    assert providers.load_persisted_graph_if_available(url) is not None
    _, third, _ = _publish_via_c6(factory)
    with factory() as session:
        result = ScopedSharedPublicationRepository.qualify_shared_publication(session, third)
        assert (
            result is not None
            and result.published.persisted.revision.governed_scopes
            and not result.published.persisted.revision.edges
        )
        assert ScopedSharedPublicationRepository.qualify_shared_publication(session, first) is None
        assert (
            session.scalar(
                text("SELECT record_kind FROM publication_asset_membership WHERE publication_id=:p"), dict(p=third)
            )
            == "sealed_v1"
        )


def test_history_keeps_isolated_eligibility_after_removal(c6_sqlite_store):
    """A sealed target survives legitimate asset deletion and later introduction of an endpoint."""
    from tests.helpers.snapshot_attestation_fixtures import create_sample_equity_pair

    _, factory = c6_sqlite_store
    graph = AssetRelationshipGraph()
    first_asset, second_asset = create_sample_equity_pair()
    graph.add_asset(first_asset)
    _, first, _ = _publish_via_c6(factory, graph=graph)
    successor = AssetRelationshipGraph()
    successor.add_asset(second_asset)
    _, second, _ = _publish_via_c6(factory, graph=successor)
    with factory() as session:
        for pid, expected in ((first, '["AAPL"]'), (second, '["MSFT"]')):
            assert ScopedSharedPublicationRepository.qualify_shared_publication(session, pid) is not None
            assert (
                session.scalar(
                    text("SELECT asset_ids_json FROM publication_asset_membership WHERE publication_id=:p"), dict(p=pid)
                )
                == expected
            )
        assert set(AssetGraphRepository(session).load_graph().assets) == {"MSFT"}
