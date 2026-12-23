"""Stage C3–C4 qualification tests for ScopedAssertionRepository (SQLite + PostgreSQL 15/16).

Verifies:
- ResourceAuthorityScope validation (including ASCII-before-casefolding) and mandatory scoped get_as_of() (C4).
- SQLite enclosing outer transaction semantics and outer-work retention across late failures.
- 10-table durable state snapshots (7 GRAC + asset_relationships + 2 C2 authority registries).
- Pre-lock registry preflight preventing absent/unresolved/foreign targets from taking graph or row locks.
- Authority-before-access SQL query spies, evidence-registry-before-payload enforcement, chunked IN (>400),
  bitemporal bounds, deferred SQLite read snapshots (BEGIN, not BEGIN IMMEDIATE), and PG REPEATABLE READ.
- Ordinary and genuinely contended PostgreSQL 15/16 races (propose, register_evidence, supersede_atomic)
  across same-scope, foreign, and unresolved raw winners using restricted runtime login (fardb_login_graph).
- Strengthened AST architecture guard preventing raw repository, _raw escape, or direct ORM access in handlers.
"""

from __future__ import annotations

import ast
import hashlib
import os
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Lock, Thread
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from src.data.database import create_engine_from_url, create_session_factory, init_db
from src.data.db_models import AssetORM
from src.data.relationship_assertion_db_models import GRAC_TABLE_NAMES, RelationshipAssertionORM
from src.data.relationship_assertion_repository import (
    _SUPERSESSION_LOCK_NAMESPACE,
    _SUPERSESSION_LOCK_RESOURCE,
    RegisterEvidenceRequest,
    RelationshipAssertionRepository,
    RepositoryTransitionRequest,
    SupersedeAtomicRequest,
)
from src.data.resource_authority import (
    ResourceAccessDeniedError,
    ResourceAuthorityConflictError,
    ResourceAuthorityIntegrityError,
    ResourceAuthorityScope,
    authorize_human_principal,
    bind_tenant_identity_authority,
    mint_platform_shared_authority_scope,
    mint_tenant_authority_scope,
    normalize_canonical_tenant_id,
)
from src.data.resource_authority_db_models import (
    RESOURCE_AUTHORITY_TABLE_NAMES,
    AssertionResourceAuthorityORM,
)
from src.data.scoped_assertion_repository import ScopedAssertionRepository, ScopedIngestProposalRequest
from src.data.tenant_identity_authority import insert_transition
from src.governance.relationship_assertion import (
    AssertionProposal,
    AuthorityContext,
    ConcurrencyConflict,
    EvidenceRecord,
    ValidationError,
)
from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

pytestmark = pytest.mark.integration

_UTC = timezone.utc
_NOW = datetime(2026, 12, 17, 10, 0, 0, tzinfo=_UTC)
_SHA_A = "a" * 64
_SHA_B = "b" * 64
_SHA_C = "c" * 64
_TEN_TABLES: tuple[str, ...] = (*GRAC_TABLE_NAMES, "asset_relationships", *RESOURCE_AUTHORITY_TABLE_NAMES)
_REPO_ROOT = Path(__file__).resolve().parents[2]
_PG_CONNECT_ARGS = {"connect_timeout": 5, "options": "-c statement_timeout=15000 -c lock_timeout=10000"}
_FORBIDDEN_RAW_SYMBOLS = frozenset(
    {
        "RelationshipAssertionRepository",
        "RelationshipAssertionORM",
        "RelationshipAssertionEventORM",
        "RelationshipEvidenceORM",
        "RelationshipAssertionEvidenceORM",
        "AssertionResourceAuthorityORM",
        "EvidenceResourceAuthorityORM",
    }
)
_FORBIDDEN_SESSION_METHODS = frozenset({"add", "add_all", "execute", "merge", "delete", "flush", "commit"})


@dataclass(frozen=True, slots=True)
class _PgClusterContext:
    """Target URLs and session factory for one disposable PostgreSQL qualification database."""

    target_url: str
    runtime_url: str
    session_factory: sessionmaker[Session]


def _ten_table_snapshot(session: Session) -> dict[str, list[tuple[object, ...]]]:
    """Capture complete durable rows across all 7 GRAC tables, asset_relationships, and both C2 registries."""
    metadata = RelationshipAssertionORM.metadata
    snapshot: dict[str, list[tuple[object, ...]]] = {}
    for table_name in _TEN_TABLES:
        table = metadata.tables[table_name]
        pk_cols = list(table.primary_key.columns)
        snapshot[table_name] = [tuple(row) for row in session.execute(select(table).order_by(*pk_cols)).all()]
    return snapshot


def _make_outer_asset(asset_id: str) -> AssetORM:
    """Build an unrelated AssetORM row used to prove outer-transaction work survives caught savepoint rollbacks."""
    return AssetORM(
        id=asset_id,
        symbol=asset_id[:10],
        name=f"Outer {asset_id}",
        asset_class="equity",
        sector="Tech",
        price=10.0,
        currency="USD",
    )


def _proposal(
    assertion_id: str,
    *,
    proposition: str = "Bond issuer_id references AAPL",
    subject_id: str = "AAPL_BOND_2030",
    object_id: str = "AAPL",
) -> AssertionProposal:
    """Build a valid GRAC v1 proposal."""
    return AssertionProposal(
        assertion_id=assertion_id,
        predicate_id="financial.bond.issuer_reference@1",
        subject_id=subject_id,
        object_id=object_id,
        method_id="bond.issuer_id.resolution@1",
        proposition=proposition,
        effective_from=_NOW,
    )


def _ctx(actor_id: str, role: str) -> AuthorityContext:
    """Build a GRAC v1 AuthorityContext for one actor and role."""
    return AuthorityContext(
        actor_id=actor_id,
        roles=frozenset({role}),  # type: ignore[arg-type]
        policy_version="grac.v1",
    )


def _evidence(
    evidence_id: str,
    *,
    digest: str = _SHA_A,
    source_ref: str = "https://example.invalid/evidence.pdf",
    visibility: str = "internal",
) -> EvidenceRecord:
    """Build a valid GRAC v1 EvidenceRecord."""
    return EvidenceRecord(
        evidence_id=evidence_id,
        source_ref=source_ref,
        content_sha256=digest,
        media_type="application/pdf",
        visibility=visibility,  # type: ignore[arg-type]
        custody_id="custody-c3",
        recorded_at=_NOW,
    )


_TENANT_ALPHA = "tid_" + "a" * 32
_TENANT_BETA = "tid_" + "b" * 32
_TENANT_ALIASES: dict[str, str] = {
    "tenant-alpha": _TENANT_ALPHA,
    "tenant-beta": _TENANT_BETA,
}


def _canonical_test_tenant(tenant_id: str) -> str:
    """Map legacy human-readable test tenant labels deterministically to canonical tid_<32 hex> IDs."""
    if tenant_id.startswith("tid_") and len(tenant_id) == 36:
        return tenant_id
    if tenant_id in _TENANT_ALIASES:
        return _TENANT_ALIASES[tenant_id]
    return "tid_" + hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()[:32]


class _T4ScopedAuthorityRegistry:
    """Thread-safe T1 registry + custody harness backing verified scopes in C3-C4 repository tests."""

    def __init__(self, root: Path) -> None:
        self._lock = Lock()
        self.harness = T1CustodyHarness(root / "t1_scoped_repo")
        self._tenants: set[str] = set()
        self._principals: dict[str, str] = {}
        self._grants: set[tuple[str, str]] = set()
        self.harness.publish_checkpoint()

    def ensure_grant(self, tenant_id: str, principal_id: str) -> str:
        canonical_tid = _canonical_test_tenant(tenant_id)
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


_ACTIVE_T4_REGISTRY: _T4ScopedAuthorityRegistry | None = None


@pytest.fixture(scope="module", autouse=True)
def _bind_t4_scoped_authority_harness(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Bind a verified T1 registry + custody harness for all tests in this module."""
    global _ACTIVE_T4_REGISTRY  # noqa: PLW0603
    registry = _T4ScopedAuthorityRegistry(tmp_path_factory.mktemp("t4_scoped_authority"))
    _ACTIVE_T4_REGISTRY = registry
    try:
        with bind_tenant_identity_authority(registry.harness.config()):
            yield
    finally:
        _ACTIVE_T4_REGISTRY = None
        registry.close()


def _tenant_scope(tenant_id: str, principal_id: str, tag: str = "test") -> ResourceAuthorityScope:
    """Mint a live T2-verified tenant-private ResourceAuthorityScope for repository tests."""
    assert _ACTIVE_T4_REGISTRY is not None
    canonical_tid = _ACTIVE_T4_REGISTRY.ensure_grant(tenant_id, principal_id)
    verified = authorize_human_principal(
        principal_id,
        expected_tenant_id=canonical_tid,
        config=_ACTIVE_T4_REGISTRY.harness.config(),
    )
    return mint_tenant_authority_scope(
        verified,
        principal_id=principal_id,
        classification_source=f"test:c3:{tag}:{uuid4()}",
    )


def _shared_scope(principal_id: str, tag: str = "shared") -> ResourceAuthorityScope:
    """Mint a live T2-verified platform-shared ResourceAuthorityScope for repository tests."""
    assert _ACTIVE_T4_REGISTRY is not None
    shared_tid = _ACTIVE_T4_REGISTRY.ensure_grant("tid_" + "0" * 32, principal_id)
    verified = authorize_human_principal(
        principal_id,
        expected_tenant_id=shared_tid,
        config=_ACTIVE_T4_REGISTRY.harness.config(),
    )
    return mint_platform_shared_authority_scope(
        verified,
        principal_id=principal_id,
        classification_source=f"test:c3:{tag}:{uuid4()}",
    )


def _accept_request(assertion_id: str, actor_id: str, rationale: str = "accept") -> RepositoryTransitionRequest:
    """Build a standard sequence-1 acceptance transition request."""
    return RepositoryTransitionRequest(
        assertion_id=assertion_id,
        to_state="Accepted",
        ctx=_ctx(actor_id, "acceptor"),
        expected_sequence=1,
        rationale=rationale,
    )


def _supersede_request(
    predecessor_id: str,
    successor_id: str,
    *,
    proposer: str,
    reviewer: str,
    proposition: str = "Superseding Proposition",
    rationale: str = "supersede",
) -> SupersedeAtomicRequest:
    """Build a standard sequence-2 atomic supersession request."""
    return SupersedeAtomicRequest(
        predecessor_id=predecessor_id,
        successor_proposal=_proposal(successor_id, proposition=proposition),
        proposal_ctx=_ctx(proposer, "proposer"),
        determination_ctx=_ctx(reviewer, "acceptor"),
        expected_sequence=2,
        rationale=rationale,
    )


@pytest.fixture
def sqlite_engine(tmp_path: Path) -> Iterator[Engine]:
    """Create a fresh initialized SQLite store per test."""
    db_path = tmp_path / f"c3_scoped_{uuid4().hex[:8]}.db"
    engine = create_engine_from_url(f"sqlite:///{db_path.as_posix()}")
    try:
        init_db(engine)
        yield engine
    finally:
        engine.dispose()


class TestResourceAuthorityScopeContract:
    """Verify scope value-object invariants and absence of unfiltered get_as_of() in C3."""

    @staticmethod
    def test_scope_validation_and_reserved_default_rejection() -> None:
        """Reserved default, non-ASCII casefold aliases, malformed tenants, and NULs fail closed."""
        bad_tenants = (
            "default",
            "DEFAULT",
            "",
            "   ",
            "bad tenant",
            "a\x00b",
            "t" * 65,
            "١tenant",
            "-abc",
            "\u212aey-tenant",
        )
        for bad_tenant in bad_tenants:
            with pytest.raises(ResourceAccessDeniedError):
                normalize_canonical_tenant_id(bad_tenant)

        with pytest.raises(ValueError, match="must not carry tenant_id"):
            ResourceAuthorityScope(
                resource_class="shared",
                tenant_id="tenant-alpha",
                principal_id="platform-op",
                classification_source="test:src",
            )
        with pytest.raises(ValueError, match="reserved tenant_id"):
            ResourceAuthorityScope(
                resource_class="tenant_private",
                tenant_id="default",
                principal_id="alpha-op",
                classification_source="test:src",
            )
        with pytest.raises(ValueError, match="NUL-free"):
            ResourceAuthorityScope.for_platform_shared(
                principal_id="op\x00x",
                classification_source="test:src",
            )

    @staticmethod
    def test_scoped_repository_requires_scope_for_commands_and_reads(sqlite_engine: Engine) -> None:
        """ScopedAssertionRepository rejects None/non-scope arguments on constructor and get_as_of_for_scopes."""
        session_factory = create_session_factory(sqlite_engine)
        with session_factory() as session:
            with pytest.raises(TypeError, match="ResourceAuthorityScope"):
                ScopedAssertionRepository(session, None)  # type: ignore[arg-type]
            with pytest.raises((TypeError, ResourceAccessDeniedError)):
                ScopedAssertionRepository.get_as_of_for_scopes(
                    session,
                    [None],  # type: ignore[list-item]
                    str(uuid4()),
                    known_at=_NOW,
                )
            repo = ScopedAssertionRepository(session, _tenant_scope("tenant-alpha", "alpha-proposer"))
            assert repo.get_as_of(str(uuid4()), known_at=_NOW) is None
            assert ScopedAssertionRepository.get_as_of_for_scopes(session, (), str(uuid4()), known_at=_NOW) is None


def _run_late_failure_rollback_matrix(
    sf: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    *,
    accepted_assertion_id: str,
    prefix: str,
) -> None:
    """Prove late proposal, binding, evidence-link, and supersession rollbacks preserve outer AssetORM work."""
    alpha_prop = _tenant_scope("tenant-alpha", "alpha-proposer")
    alpha_rev = _tenant_scope("tenant-alpha", "alpha-reviewer")
    outer_assets = [f"{prefix}_PROP", f"{prefix}_BIND", f"{prefix}_EV", f"{prefix}_SUP"]

    with sf() as before_session:
        before_snap = _ten_table_snapshot(before_session)

    # 1. Late proposal event failure (after parent row flushed).
    with sf() as session:
        session.add(_make_outer_asset(outer_assets[0]))
        session.flush()
        repo = ScopedAssertionRepository(session, alpha_prop)

        def _fail_event_insert(_event: object) -> None:
            """Simulate a late failure inserting the Proposed event."""
            raise ConcurrencyConflict("simulated late proposal event failure")

        monkeypatch.setattr(repo._raw, "_insert_event_orm", _fail_event_insert)  # noqa: SLF001
        with pytest.raises(ConcurrencyConflict, match="simulated late proposal event failure"):
            repo.propose(_proposal(str(uuid4())), _ctx("alpha-proposer", "proposer"))
        session.commit()

    # 2. Late proposal binding failure (after parent + event flushed).
    with sf() as session:
        session.add(_make_outer_asset(outer_assets[1]))
        session.flush()
        repo = ScopedAssertionRepository(session, alpha_prop)

        def _fail_binding_insert(*_args: object, **_kwargs: object) -> None:
            """Simulate a late failure staging the assertion authority binding."""
            raise ConcurrencyConflict("simulated late binding failure")

        monkeypatch.setattr(repo._raw, "_add_assertion_binding", _fail_binding_insert)  # noqa: SLF001
        with pytest.raises(ConcurrencyConflict, match="simulated late binding failure"):
            repo.propose(_proposal(str(uuid4())), _ctx("alpha-proposer", "proposer"))
        session.commit()

    # 3. Late evidence link failure (after brand-new evidence + binding flushed).
    with sf() as session:
        session.add(_make_outer_asset(outer_assets[2]))
        session.flush()
        repo = ScopedAssertionRepository(session, alpha_prop)

        def _fail_link_insert(_link: object) -> None:
            """Simulate a late failure inserting the evidence link."""
            raise ConcurrencyConflict("simulated late link conflict")

        monkeypatch.setattr(repo._raw, "_insert_evidence_link", _fail_link_insert)  # noqa: SLF001
        with pytest.raises(ConcurrencyConflict, match="simulated late link conflict"):
            repo.register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=accepted_assertion_id,
                    evidence=_evidence(str(uuid4()), digest=_SHA_B),
                    polarity="supporting",
                    ctx=_ctx("alpha-proposer", "proposer"),
                )
            )
        session.commit()

    # 4. Late supersession final-event failure (3rd event: after successor parent, binding, Proposed & Accepted).
    with sf() as session:
        session.add(_make_outer_asset(outer_assets[3]))
        session.flush()
        repo = ScopedAssertionRepository(session, alpha_rev)
        original_insert_event = repo._raw._insert_event_orm  # noqa: SLF001
        calls = {"count": 0}

        def _fail_third_event(event: object) -> None:
            """Fail on the 3rd event (predecessor Superseded) after successor creation & acceptance succeeded."""
            calls["count"] += 1
            if calls["count"] == 3:
                raise ConcurrencyConflict("simulated late supersession final-event failure")
            original_insert_event(event)  # type: ignore[arg-type]

        monkeypatch.setattr(repo._raw, "_insert_event_orm", _fail_third_event)  # noqa: SLF001
        with pytest.raises(ConcurrencyConflict, match="simulated late supersession final-event failure"):
            repo.supersede_atomic(
                _supersede_request(
                    accepted_assertion_id,
                    str(uuid4()),
                    proposer="alpha-proposer",
                    reviewer="alpha-reviewer",
                ),
                proposal_authority=alpha_prop,
            )
        assert calls["count"] == 3
        session.commit()

    with sf() as verify_session:
        for asset_id in outer_assets:
            assert verify_session.get(AssetORM, asset_id) is not None
        assert _ten_table_snapshot(verify_session) == before_snap


class TestScopedRepositorySQLiteQualification:
    """Qualify SQLite outer rollback, late-failure atomicity, preflight lock avoidance, collisions, and supersession."""

    @staticmethod
    def test_sqlite_fresh_session_outer_rollback_leaves_zero_rows(sqlite_engine: Engine) -> None:
        """Successful scoped propose on a fresh session (after SELECT, no prior DML) rolls back all 10 tables."""
        session_factory = create_session_factory(sqlite_engine)
        with session_factory() as init_session:
            before_snap = _ten_table_snapshot(init_session)

        assertion_id = str(uuid4())
        with session_factory() as session:
            assert session.execute(text("SELECT 1")).scalar_one() == 1
            repo = ScopedAssertionRepository(session, _tenant_scope("tenant-alpha", "alpha-proposer"))
            repo.propose(_proposal(assertion_id), _ctx("alpha-proposer", "proposer"))
            session.rollback()

        with session_factory() as verify_session:
            assert _ten_table_snapshot(verify_session) == before_snap

    @staticmethod
    def test_late_failure_rollbacks_preserve_outer_work_across_proposal_evidence_and_supersession(
        sqlite_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Late proposal, binding, evidence-link, and supersession failures leave 10 tables clean and retain outer DML."""
        sf = create_session_factory(sqlite_engine)
        accepted_id = str(uuid4())
        with sf() as setup_session:
            ScopedAssertionRepository(setup_session, _tenant_scope("tenant-alpha", "alpha-proposer")).propose(
                _proposal(accepted_id), _ctx("alpha-proposer", "proposer")
            )
            ScopedAssertionRepository(setup_session, _tenant_scope("tenant-alpha", "alpha-reviewer")).transition(
                _accept_request(accepted_id, "alpha-reviewer")
            )
            setup_session.commit()

        _run_late_failure_rollback_matrix(sf, monkeypatch, accepted_assertion_id=accepted_id, prefix="SQLITE_OUT")

    @staticmethod
    def test_preflight_denials_never_acquire_locks_or_scan_foreign_successor_lineage(
        sqlite_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Absent, unresolved, and foreign targets fail closed before graph/row locking or successor cycle scans."""
        sf = create_session_factory(sqlite_engine)
        alpha_id = str(uuid4())
        beta_id = str(uuid4())
        unresolved_id = str(uuid4())

        with sf() as setup_session:
            a_prop = _tenant_scope("tenant-alpha", "alpha-proposer")
            a_rev = _tenant_scope("tenant-alpha", "alpha-reviewer")
            ScopedAssertionRepository(setup_session, a_prop).propose(
                _proposal(alpha_id), _ctx("alpha-proposer", "proposer")
            )
            ScopedAssertionRepository(setup_session, a_rev).transition(_accept_request(alpha_id, "alpha-reviewer"))
            ScopedAssertionRepository(setup_session, _tenant_scope("tenant-beta", "beta-proposer")).propose(
                _proposal(beta_id), _ctx("beta-proposer", "proposer")
            )
            RelationshipAssertionRepository(setup_session).propose(
                _proposal(unresolved_id), _ctx("legacy-actor", "proposer")
            )
            setup_session.commit()

        with sf() as session:
            before_snap = _ten_table_snapshot(session)
            lock_calls: list[str] = []
            cycle_calls: list[str] = []

            def _record_graph_lock(self: RelationshipAssertionRepository) -> None:
                """Spy detecting unexpected whole-graph supersession lock acquisition."""
                del self
                lock_calls.append("graph")

            def _record_row_lock(self: RelationshipAssertionRepository, *ids: str) -> None:
                """Spy detecting unexpected parent row lock acquisition."""
                del self
                lock_calls.append(f"rows:{','.join(ids)}")

            def _record_cycle_lookup(self: RelationshipAssertionRepository, target_id: str) -> list[str]:
                """Spy detecting unexpected successor lineage lookup."""
                del self
                cycle_calls.append(target_id)
                return []

            monkeypatch.setattr(RelationshipAssertionRepository, "_lock_supersession_graph", _record_graph_lock)
            monkeypatch.setattr(RelationshipAssertionRepository, "_lock_assertions", _record_row_lock)
            monkeypatch.setattr(RelationshipAssertionRepository, "_successor_chain_lookup", _record_cycle_lookup)

            beta_rev = ScopedAssertionRepository(session, _tenant_scope("tenant-beta", "beta-reviewer"))
            beta_prop = _tenant_scope("tenant-beta", "beta-proposer")
            for denied_target in (alpha_id, unresolved_id, str(uuid4())):
                with pytest.raises(ResourceAccessDeniedError):
                    beta_rev.supersede_atomic(
                        _supersede_request(
                            denied_target, str(uuid4()), proposer="beta-proposer", reviewer="beta-reviewer"
                        ),
                        proposal_authority=beta_prop,
                    )
                with pytest.raises(ResourceAccessDeniedError):
                    beta_rev.transition(_accept_request(denied_target, "beta-reviewer"))
                with pytest.raises(ResourceAccessDeniedError):
                    ScopedAssertionRepository(session, beta_prop).register_evidence(
                        RegisterEvidenceRequest(
                            assertion_id=denied_target,
                            evidence=_evidence(str(uuid4()), digest=_SHA_B),
                            polarity="supporting",
                            ctx=_ctx("beta-proposer", "proposer"),
                        )
                    )

            # Foreign existing successor fails closed BEFORE whole-graph locking AND BEFORE cycle scan.
            alpha_rev = ScopedAssertionRepository(session, _tenant_scope("tenant-alpha", "alpha-reviewer"))
            alpha_prop = _tenant_scope("tenant-alpha", "alpha-proposer")
            with pytest.raises(ResourceAuthorityConflictError):
                alpha_rev.supersede_atomic(
                    _supersede_request(alpha_id, beta_id, proposer="alpha-proposer", reviewer="alpha-reviewer"),
                    proposal_authority=alpha_prop,
                )

            # Even under lock (direct _validate_supersede_preconditions call), foreign successor fails BEFORE cycle scan.
            with pytest.raises(ResourceAuthorityConflictError):
                alpha_rev._raw._validate_supersede_preconditions(  # noqa: SLF001
                    _supersede_request(alpha_id, beta_id, proposer="alpha-proposer", reviewer="alpha-reviewer"),
                    "Accepted",
                    authority=alpha_prop,
                )

            assert lock_calls == []
            assert cycle_calls == []
            assert _ten_table_snapshot(session) == before_snap

    @staticmethod
    def test_explicit_internal_integrity_guards_and_pre_lock_invalid_proposal_rejection(
        sqlite_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Internal authority guards fail closed without assert, and invalid proposals avoid BEGIN IMMEDIATE."""
        sf = create_session_factory(sqlite_engine)
        alpha_prop = _tenant_scope("tenant-alpha", "alpha-proposer")
        alpha_rev = _tenant_scope("tenant-alpha", "alpha-reviewer")
        with sf() as session:
            before_snap = _ten_table_snapshot(session)
            raw = RelationshipAssertionRepository(session)

            # 1. Explicit fail-closed internal checks survive python -O (not bare assert).
            with pytest.raises(ResourceAuthorityIntegrityError, match="assertion authority binding"):
                raw._upsert_evidence(  # noqa: SLF001
                    _evidence(str(uuid4()), digest=_SHA_A),
                    authority=alpha_prop,
                    assertion_binding=None,
                )
            with pytest.raises(ResourceAccessDeniedError):
                raw._execute_supersede_atomic(  # noqa: SLF001
                    _supersede_request(
                        str(uuid4()), str(uuid4()), proposer="alpha-proposer", reviewer="alpha-reviewer"
                    ),
                    determination_authority=alpha_rev,
                    proposal_authority=None,
                )

            # 2. Invalid brand-new proposal fails canonical validation BEFORE SQLite BEGIN IMMEDIATE.
            begin_calls: list[str] = []

            def _record_begin(self: RelationshipAssertionRepository) -> None:
                """Spy confirming invalid proposals do not reserve a SQLite write transaction."""
                del self
                begin_calls.append("begin")

            monkeypatch.setattr(RelationshipAssertionRepository, "_ensure_sqlite_enclosing_transaction", _record_begin)
            scoped = ScopedAssertionRepository(session, alpha_prop)
            with pytest.raises(ValidationError):
                scoped.propose(_proposal(str(uuid4()), proposition="   "), _ctx("alpha-proposer", "proposer"))
            assert begin_calls == []
            assert _ten_table_snapshot(session) == before_snap

    @staticmethod
    def test_ordinary_collisions_authorize_before_equivalence_and_never_disclose_foreign_data(
        sqlite_engine: Engine,
    ) -> None:
        """Foreign, cross-class, and unresolved collisions fail closed with all 10 tables intact."""
        sf = create_session_factory(sqlite_engine)
        alpha_id, unresolved_id = str(uuid4()), str(uuid4())
        alpha_ev_id, unresolved_ev_id = str(uuid4()), str(uuid4())
        beta_assertion_id = str(uuid4())

        with sf() as setup_session:
            alpha_repo = ScopedAssertionRepository(setup_session, _tenant_scope("tenant-alpha", "alpha-proposer"))
            alpha_repo.propose(_proposal(alpha_id, proposition="Secret Alpha"), _ctx("alpha-proposer", "proposer"))
            alpha_repo.register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=alpha_id,
                    evidence=_evidence(alpha_ev_id, digest=_SHA_A, source_ref="s3://alpha-secret/doc.pdf"),
                    polarity="supporting",
                    ctx=_ctx("alpha-proposer", "proposer"),
                )
            )
            ScopedAssertionRepository(setup_session, _tenant_scope("tenant-beta", "beta-proposer")).propose(
                _proposal(beta_assertion_id, proposition="Beta Own"), _ctx("beta-proposer", "proposer")
            )
            raw_repo = RelationshipAssertionRepository(setup_session)
            raw_repo.propose(_proposal(unresolved_id, proposition="Legacy Unbound"), _ctx("legacy-actor", "proposer"))
            raw_repo.register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=unresolved_id,
                    evidence=_evidence(unresolved_ev_id, digest=_SHA_B, source_ref="s3://legacy/doc.pdf"),
                    polarity="supporting",
                    ctx=_ctx("legacy-actor", "proposer"),
                )
            )
            setup_session.commit()

        with sf() as session:
            before_snap = _ten_table_snapshot(session)
            beta_repo = ScopedAssertionRepository(session, _tenant_scope("tenant-beta", "beta-proposer"))
            shared_repo = ScopedAssertionRepository(session, _shared_scope("platform-op"))
            beta_reviewer = ScopedAssertionRepository(session, _tenant_scope("tenant-beta", "beta-reviewer"))

            for target_id in (alpha_id, unresolved_id):
                with pytest.raises(ResourceAuthorityConflictError, match="Resource access denied"):
                    beta_repo.propose(_proposal(target_id, proposition="Diff Probe"), _ctx("beta-proposer", "proposer"))
                with pytest.raises(ResourceAuthorityConflictError, match="Resource access denied"):
                    shared_repo.propose(
                        _proposal(target_id, proposition="Shared Probe"), _ctx("platform-op", "proposer")
                    )

            for target_id in (alpha_id, unresolved_id, str(uuid4())):
                with pytest.raises(ResourceAccessDeniedError, match="Resource access denied"):
                    beta_reviewer.transition(
                        RepositoryTransitionRequest(
                            assertion_id=target_id,
                            to_state="Accepted",
                            ctx=_ctx("beta-reviewer", "acceptor"),
                            expected_sequence=999,
                            rationale="Probe stale sequence",
                        )
                    )
                with pytest.raises(ResourceAccessDeniedError):
                    beta_repo.current_state(target_id)
                with pytest.raises(ResourceAccessDeniedError):
                    beta_repo.max_sequence(target_id)

            for foreign_ev_id in (alpha_ev_id, unresolved_ev_id):
                with pytest.raises(ResourceAuthorityConflictError, match="Resource access denied"):
                    beta_repo.register_evidence(
                        RegisterEvidenceRequest(
                            assertion_id=beta_assertion_id,
                            evidence=_evidence(foreign_ev_id, digest=_SHA_C, source_ref="s3://probe/diff.pdf"),
                            polarity="supporting",
                            ctx=_ctx("beta-proposer", "proposer"),
                        )
                    )

            assert _ten_table_snapshot(session) == before_snap

    @staticmethod
    def test_supersession_inherits_ownership_and_guards_foreign_successor_collision(sqlite_engine: Engine) -> None:
        """Private & shared supersessions inherit predecessor binding; foreign successor collisions fail closed."""
        sf = create_session_factory(sqlite_engine)
        priv_pred, priv_succ = str(uuid4()), str(uuid4())
        shared_pred, shared_succ = str(uuid4()), str(uuid4())
        beta_existing = str(uuid4())

        with sf() as session:
            ScopedAssertionRepository(session, _tenant_scope("tenant-alpha", "alpha-proposer")).propose(
                _proposal(priv_pred), _ctx("alpha-proposer", "proposer")
            )
            ScopedAssertionRepository(session, _tenant_scope("tenant-alpha", "alpha-reviewer")).transition(
                _accept_request(priv_pred, "alpha-reviewer")
            )
            ScopedAssertionRepository(session, _tenant_scope("tenant-beta", "beta-proposer")).propose(
                _proposal(beta_existing), _ctx("beta-proposer", "proposer")
            )
            ScopedAssertionRepository(session, _shared_scope("platform-proposer")).propose(
                _proposal(shared_pred), _ctx("platform-proposer", "proposer")
            )
            ScopedAssertionRepository(session, _shared_scope("platform-reviewer")).transition(
                _accept_request(shared_pred, "platform-reviewer", rationale="accept shared")
            )
            session.commit()

        with sf() as session:
            before_collision = _ten_table_snapshot(session)
            a_prop = _tenant_scope("tenant-alpha", "alpha-proposer")
            a_rev = _tenant_scope("tenant-alpha", "alpha-reviewer")
            with pytest.raises(ResourceAuthorityConflictError, match="Resource access denied"):
                ScopedAssertionRepository(session, a_rev).supersede_atomic(
                    _supersede_request(priv_pred, beta_existing, proposer="alpha-proposer", reviewer="alpha-reviewer"),
                    proposal_authority=a_prop,
                )
            assert _ten_table_snapshot(session) == before_collision

            ScopedAssertionRepository(session, a_rev).supersede_atomic(
                _supersede_request(
                    priv_pred,
                    priv_succ,
                    proposer="alpha-proposer",
                    reviewer="alpha-reviewer",
                    proposition="Updated Alpha",
                ),
                proposal_authority=a_prop,
            )
            ScopedAssertionRepository(session, _shared_scope("platform-reviewer")).supersede_atomic(
                _supersede_request(
                    shared_pred,
                    shared_succ,
                    proposer="platform-proposer",
                    reviewer="platform-reviewer",
                    proposition="Updated Shared",
                ),
                proposal_authority=_shared_scope("platform-proposer"),
            )
            session.commit()

        with sf() as verify_session:
            priv_binding = verify_session.get(AssertionResourceAuthorityORM, priv_succ)
            assert priv_binding is not None
            assert (priv_binding.resource_class, priv_binding.owner_tenant_id, priv_binding.classified_by) == (
                "tenant_private",
                _TENANT_ALPHA,
                "alpha-proposer",
            )
            shared_binding = verify_session.get(AssertionResourceAuthorityORM, shared_succ)
            assert shared_binding is not None
            assert (shared_binding.resource_class, shared_binding.owner_tenant_id, shared_binding.classified_by) == (
                "shared",
                None,
                "platform-proposer",
            )


def _collect_aliased_forbidden(tree: ast.Module) -> set[str]:
    """Collect forbidden raw repository/ORM identifiers including any import aliases."""
    aliased = set(_FORBIDDEN_RAW_SYMBOLS)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in _FORBIDDEN_RAW_SYMBOLS:
                    aliased.add(alias.asname or alias.name)
    return aliased


def _assert_ast_node_free_of_raw_bypass(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    aliased_forbidden: set[str],
) -> bool:
    """Inspect one AST function body for raw repository, _raw escape, or direct session write calls."""
    used_scoped = False
    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Name) and sub.id in aliased_forbidden:
            pytest.fail(f"{fn_node.name} must not reference raw symbol {sub.id}")
        if isinstance(sub, ast.Attribute):
            if sub.attr == "_raw" or sub.attr in _FORBIDDEN_RAW_SYMBOLS:
                pytest.fail(f"{fn_node.name} must not access forbidden attribute .{sub.attr}")
            if sub.attr in _FORBIDDEN_SESSION_METHODS:
                pytest.fail(f"{fn_node.name} must not execute direct session.{sub.attr}()")
        if isinstance(sub, ast.Call) and (
            (isinstance(sub.func, ast.Name) and sub.func.id == "ScopedAssertionRepository")
            or (
                isinstance(sub.func, ast.Attribute)
                and isinstance(sub.func.value, ast.Name)
                and sub.func.value.id == "ScopedAssertionRepository"
            )
        ):
            used_scoped = True
    return used_scoped


def _called_local_helpers(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    local_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
) -> set[str]:
    """Return names of module-local helper functions directly called by ``fn_node``."""
    return {
        sub.func.id
        for sub in ast.walk(fn_node)
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id in local_funcs
    }


class TestScopedAssertionReadIsolationSQLite:
    """Stage C4 SQLite tests for authority-before-access, chunked IN, bitemporal bounds, and coherent snapshots."""

    @staticmethod
    def test_authority_checked_before_parent_event_link_and_evidence_queries(sqlite_engine: Engine) -> None:
        """Denied/unresolved/missing/empty-scope reads never query GRAC content or evidence payload tables."""
        sf = create_session_factory(sqlite_engine)
        alpha_id, shared_id, unresolved_id = str(uuid4()), str(uuid4()), str(uuid4())
        bad_ev_id = str(uuid4())

        with sf() as s:
            ScopedAssertionRepository(s, _tenant_scope("tenant-alpha", "alpha-proposer")).propose(
                _proposal(alpha_id, proposition="Alpha Private"), _ctx("alpha-proposer", "proposer")
            )
            ScopedAssertionRepository(s, _shared_scope("platform-proposer")).propose(
                _proposal(shared_id, proposition="Platform Shared"), _ctx("platform-proposer", "proposer")
            )
            RelationshipAssertionRepository(s).propose(
                _proposal(unresolved_id, proposition="Legacy Unbound"), _ctx("legacy-proposer", "proposer")
            )
            s.commit()

        executed_sql: list[str] = []

        def _capture_sql(
            _conn: object, _cursor: object, statement: str, _params: object, _ctx_arg: object, _many: bool
        ) -> None:
            executed_sql.append(statement)

        event.listen(sqlite_engine, "before_cursor_execute", _capture_sql)
        try:
            # 1. Empty scope list -> zero SQL queries at all.
            executed_sql.clear()
            with sf() as s:
                assert ScopedAssertionRepository.get_as_of_for_scopes(s, (), alpha_id, known_at=_NOW) is None
            assert executed_sql == []

            # 2. Foreign, unauthorized shared, unresolved, and missing -> ONLY assertion_resource_authority queried.
            beta_scope = _tenant_scope("tenant-beta", "beta-proposer")
            for target_id in (alpha_id, shared_id, unresolved_id, str(uuid4())):
                executed_sql.clear()
                with sf() as s:
                    assert ScopedAssertionRepository(s, beta_scope).get_as_of(target_id, known_at=_NOW) is None
                joined = "\n".join(executed_sql).lower()
                assert "assertion_resource_authority" in joined
                assert "relationship_assertions" not in joined
                assert "relationship_assertion_events" not in joined
                assert "relationship_assertion_evidence" not in joined
                assert "relationship_evidence" not in joined

            # 3. Link an UNRESOLVED evidence row to alpha_id; owner read must fail BEFORE touching relationship_evidence.
            with sf() as s:
                RelationshipAssertionRepository(s).register_evidence(
                    RegisterEvidenceRequest(
                        assertion_id=alpha_id,
                        evidence=_evidence(bad_ev_id, digest=_SHA_B, source_ref="s3://secret/unbound.pdf"),
                        polarity="supporting",
                        ctx=_ctx("alpha-proposer", "proposer"),
                    )
                )
                s.commit()

            executed_sql.clear()
            with sf() as s:
                with pytest.raises(ResourceAuthorityIntegrityError) as exc_info:
                    ScopedAssertionRepository(s, _tenant_scope("tenant-alpha", "alpha-proposer")).get_as_of(
                        alpha_id,
                        known_at=datetime.now(tz=_UTC) + timedelta(days=1),
                    )
            assert bad_ev_id not in str(exc_info.value)
            assert "secret" not in str(exc_info.value)
            joined = "\n".join(executed_sql).lower()
            assert "evidence_resource_authority" in joined
            assert "from relationship_evidence" not in joined
        finally:
            event.remove(sqlite_engine, "before_cursor_execute", _capture_sql)

    @staticmethod
    def test_chunked_evidence_over_400_and_deferred_sqlite_snapshot_zero_mutation(sqlite_engine: Engine) -> None:
        """Chunked IN (>400 evidence) succeeds with exact coverage, fails on 405th unbound row, and uses BEGIN."""
        sf = create_session_factory(sqlite_engine)
        alpha_scope = _tenant_scope("tenant-alpha", "alpha-proposer")
        assertion_id = str(uuid4())
        evidence_ids = [str(uuid4()) for _ in range(405)]

        with sf() as s:
            repo = ScopedAssertionRepository(s, alpha_scope)
            repo.propose(
                _proposal(assertion_id, proposition="Bulk Evidence Assertion"), _ctx("alpha-proposer", "proposer")
            )
            for idx, ev_id in enumerate(evidence_ids):
                digest = f"{idx:064x}"
                repo.register_evidence(
                    RegisterEvidenceRequest(
                        assertion_id=assertion_id,
                        evidence=_evidence(ev_id, digest=digest, source_ref=f"https://alpha.test/ev-{idx}.json"),
                        polarity="supporting",
                        ctx=_ctx("alpha-proposer", "proposer"),
                    )
                )
            s.commit()

        # Verify SQLite fresh read starts deferred BEGIN (never BEGIN IMMEDIATE) and leaves all 10 tables unchanged.
        executed_sql: list[str] = []

        def _capture_sql(
            _conn: object, _cursor: object, statement: str, _params: object, _ctx_arg: object, _many: bool
        ) -> None:
            executed_sql.append(statement.strip().upper())

        with sf() as snap_s:
            before_snap = _ten_table_snapshot(snap_s)

        event.listen(sqlite_engine, "before_cursor_execute", _capture_sql)
        try:
            with sf() as read_session:
                authorized = ScopedAssertionRepository(read_session, alpha_scope).get_as_of(
                    assertion_id,
                    known_at=datetime.now(tz=_UTC) + timedelta(days=1),
                )
                assert authorized is not None
                assert len(authorized.evidence_by_id) == 405
                assert set(authorized.evidence_by_id) == set(evidence_ids)
                assert any(stmt == "BEGIN" for stmt in executed_sql)
                assert not any("BEGIN IMMEDIATE" in stmt for stmt in executed_sql)
        finally:
            event.remove(sqlite_engine, "before_cursor_execute", _capture_sql)

        with sf() as snap_s:
            assert _ten_table_snapshot(snap_s) == before_snap

        # Add a 406th evidence row via raw repository (unbound) -> fails closed with generic integrity error.
        unbound_406 = str(uuid4())
        with sf() as s:
            RelationshipAssertionRepository(s).register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=assertion_id,
                    evidence=_evidence(unbound_406, digest="f" * 64, source_ref="https://secret.test/406.json"),
                    polarity="supporting",
                    ctx=_ctx("alpha-proposer", "proposer"),
                )
            )
            s.commit()

        with sf() as read_session:
            with pytest.raises(ResourceAuthorityIntegrityError) as exc_info:
                ScopedAssertionRepository(read_session, alpha_scope).get_as_of(
                    assertion_id,
                    known_at=datetime.now(tz=_UTC) + timedelta(days=1),
                )
            assert unbound_406 not in str(exc_info.value)

    @staticmethod
    def test_sqlite_prior_select_autobegin_caller_txn_and_unsupported_connection_guards(
        sqlite_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """SQLite establishes deferred BEGIN after prior SELECT autobegin, preserves caller work, and rejects broken DBAPI."""
        with sqlite_engine.connect() as wal_conn:
            wal_conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        sf = create_session_factory(sqlite_engine)
        alpha_scope = _tenant_scope("tenant-alpha", "alpha-proposer")
        alpha_rev = _tenant_scope("tenant-alpha", "alpha-reviewer")
        assertion_id = str(uuid4())

        with sf() as s:
            ScopedAssertionRepository(s, alpha_scope).propose(
                _proposal(assertion_id, proposition="SQLite Snapshot Proof"),
                _ctx("alpha-proposer", "proposer"),
            )
            s.commit()

        # 1. Prior SELECT triggers SQLAlchemy autobegin (in_transaction=True) while sqlite3 raw_conn.in_transaction=False.
        # Scoped read MUST establish deferred BEGIN so a concurrent commit mid-read cannot bleed into the snapshot.
        original_reconstruct = RelationshipAssertionRepository._reconstruct_as_of
        concurrent_ev_id = str(uuid4())
        fired = False

        def _commit_mid_read(
            self_repo: RelationshipAssertionRepository,
            target_id: str,
            *,
            known_at: datetime,
            effective_at: datetime | None = None,
        ):
            nonlocal fired
            if target_id == assertion_id and not fired:
                fired = True
                err: list[BaseException] = []

                def _concurrent_writer() -> None:
                    try:
                        assert _ACTIVE_T4_REGISTRY is not None
                        with bind_tenant_identity_authority(_ACTIVE_T4_REGISTRY.harness.config()), sf() as writer_s:
                            ScopedAssertionRepository(writer_s, alpha_rev).transition(
                                _accept_request(assertion_id, "alpha-reviewer")
                            )
                            ScopedAssertionRepository(writer_s, alpha_scope).register_evidence(
                                RegisterEvidenceRequest(
                                    assertion_id=assertion_id,
                                    evidence=_evidence(
                                        concurrent_ev_id, digest=_SHA_C, source_ref="s3://alpha/sqlite-c.pdf"
                                    ),
                                    polarity="supporting",
                                    ctx=_ctx("alpha-proposer", "proposer"),
                                )
                            )
                            writer_s.commit()
                    except BaseException as exc:  # noqa: BLE001
                        err.append(exc)

                writer_thread = Thread(target=_concurrent_writer)
                writer_thread.start()
                writer_thread.join(timeout=15)
                if err:
                    raise err[0]
            return original_reconstruct(self_repo, target_id, known_at=known_at, effective_at=effective_at)

        with sf() as reader_s:
            reader_s.execute(text("SELECT 1")).scalar_one()
            assert reader_s.in_transaction()
            raw_before = reader_s.connection().connection.dbapi_connection
            assert raw_before is not None and not raw_before.in_transaction
            with monkeypatch.context() as mp:
                mp.setattr(RelationshipAssertionRepository, "_reconstruct_as_of", _commit_mid_read)
                snap_read = ScopedAssertionRepository(reader_s, alpha_scope).get_as_of(
                    assertion_id,
                    known_at=datetime.now(tz=_UTC) + timedelta(days=1),
                )
            assert raw_before.in_transaction is True
            assert fired is True
            assert snap_read is not None
            assert snap_read.as_of.state == "Proposed"
            assert snap_read.evidence_by_id == {}
            reader_s.rollback()

        # 2. Genuine caller-owned SQLite transaction with uncommitted AssetORM is preserved without committing caller work.
        outer_id = f"SQLITE_OUTER_{uuid4().hex[:6]}"
        with sf() as caller_s:
            caller_s.add(_make_outer_asset(outer_id))
            caller_s.flush()
            caller_raw = caller_s.connection().connection.dbapi_connection
            assert caller_raw is not None and caller_raw.in_transaction is True
            post_read = ScopedAssertionRepository(caller_s, alpha_scope).get_as_of(
                assertion_id,
                known_at=datetime.now(tz=_UTC) + timedelta(days=1),
            )
            assert post_read is not None and post_read.as_of.state == "Accepted"
            assert set(post_read.evidence_by_id) == {concurrent_ev_id}
            caller_s.rollback()
        with sf() as verify_s:
            assert verify_s.get(AssetORM, outer_id) is None

        # 3. Unsupported SQLite connection unable to enter DBAPI transaction fails closed explicitly.
        with sf() as bad_s:
            fake_raw = type("_NoTxnRaw", (), {"in_transaction": False})()
            fake_conn = type(
                "_NoTxnConn",
                (),
                {
                    "connection": type("_Fairy", (), {"dbapi_connection": fake_raw})(),
                    "exec_driver_sql": staticmethod(lambda _sql: None),
                },
            )()
            with monkeypatch.context() as mp:
                mp.setattr(bad_s, "connection", lambda **_kw: fake_conn)
                with pytest.raises(ResourceAuthorityIntegrityError):
                    ScopedAssertionRepository(bad_s, alpha_scope).get_as_of(
                        assertion_id,
                        known_at=datetime.now(tz=_UTC) + timedelta(days=1),
                    )

    @staticmethod
    def test_history_id_only_evidence_verification_avoids_payload_materialization(sqlite_engine: Engine) -> None:
        """History mode (include_evidence_payloads=False) verifies bindings + parent IDs without loading payloads."""
        sf = create_session_factory(sqlite_engine)
        alpha_scope = _tenant_scope("tenant-alpha", "alpha-proposer")
        assertion_id = str(uuid4())
        ev_id = str(uuid4())

        with sf() as s:
            repo = ScopedAssertionRepository(s, alpha_scope)
            repo.propose(_proposal(assertion_id, proposition="History ID-Only"), _ctx("alpha-proposer", "proposer"))
            repo.register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=assertion_id,
                    evidence=_evidence(ev_id, digest=_SHA_A, source_ref="https://alpha.test/heavy-payload.pdf"),
                    polarity="supporting",
                    ctx=_ctx("alpha-proposer", "proposer"),
                )
            )
            s.commit()

        executed_sql: list[str] = []

        def _capture(
            _conn: object, _cursor: object, statement: str, _params: object, _ctx_arg: object, _many: bool
        ) -> None:
            executed_sql.append(statement.lower())

        event.listen(sqlite_engine, "before_cursor_execute", _capture)
        try:
            with sf() as s:
                hist_read = ScopedAssertionRepository(s, alpha_scope).get_as_of(
                    assertion_id,
                    known_at=datetime.now(tz=_UTC) + timedelta(days=1),
                    include_evidence_payloads=False,
                )
        finally:
            event.remove(sqlite_engine, "before_cursor_execute", _capture)

        assert hist_read is not None
        assert hist_read.evidence_by_id == {}
        assert len(hist_read.as_of.evidence_links) == 1
        joined = "\n".join(executed_sql)
        assert "evidence_resource_authority" in joined
        assert "relationship_evidence.id" in joined
        assert "relationship_evidence.source_ref" not in joined
        assert "relationship_evidence.content_sha256" not in joined

        # Unresolved evidence still fails closed under include_evidence_payloads=False.
        with sf() as s:
            RelationshipAssertionRepository(s).register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=assertion_id,
                    evidence=_evidence(str(uuid4()), digest=_SHA_B, source_ref="s3://secret/bad.pdf"),
                    polarity="supporting",
                    ctx=_ctx("alpha-proposer", "proposer"),
                )
            )
            s.commit()
        with sf() as s:
            with pytest.raises(ResourceAuthorityIntegrityError):
                ScopedAssertionRepository(s, alpha_scope).get_as_of(
                    assertion_id,
                    known_at=datetime.now(tz=_UTC) + timedelta(days=1),
                    include_evidence_payloads=False,
                )


class TestCommandRouterArchitectureGuard:
    """Strengthened AST guard forbidding raw repository, _raw escape, or direct ORM access in assertion routes."""

    @staticmethod
    def test_assertion_command_and_read_handlers_only_use_scoped_repository() -> None:
        """All command and read handlers (and helpers) in assertions.py cannot bypass ScopedAssertionRepository."""
        router_path = _REPO_ROOT / "api" / "routers" / "assertions.py"
        tree = ast.parse(router_path.read_text(encoding="utf-8"))
        aliased_forbidden = _collect_aliased_forbidden(tree)
        # Module-level imports must not import raw RelationshipAssertionRepository or RelationshipEvidenceORM.
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                imported = {alias.name for alias in node.names}
                assert imported.isdisjoint(_FORBIDDEN_RAW_SYMBOLS), (
                    f"assertions.py must not import raw symbols: {imported & _FORBIDDEN_RAW_SYMBOLS}"
                )

        local_funcs = {
            node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        scoped_handlers = {
            "create_assertion",
            "decide_assertion",
            "supersede_assertion",
            "get_assertion",
            "get_assertion_history",
        }
        all_handlers = scoped_handlers | {"get_published_edge_explanation"}
        assert all_handlers <= set(local_funcs)

        visited_helpers: set[str] = set()
        for handler_name in sorted(all_handlers):
            handler = local_funcs[handler_name]
            used_scoped = _assert_ast_node_free_of_raw_bypass(handler, aliased_forbidden)
            if handler_name in scoped_handlers:
                assert used_scoped, f"Handler {handler_name} must use ScopedAssertionRepository"
            pending = list(_called_local_helpers(handler, local_funcs))
            while pending:
                helper_name = pending.pop()
                if helper_name in visited_helpers:
                    continue
                visited_helpers.add(helper_name)
                helper_node = local_funcs[helper_name]
                _assert_ast_node_free_of_raw_bypass(helper_node, aliased_forbidden)
                pending.extend(_called_local_helpers(helper_node, local_funcs))

    @staticmethod
    def test_ingestion_router_pipeline_and_staging_repo_only_use_scoped_repository() -> None:
        """C5 AST guard: ingestion router, pipeline, and staging repository cannot import or call raw GRAC symbols."""
        c5_modules = (
            _REPO_ROOT / "api" / "routers" / "ingestion.py",
            _REPO_ROOT / "src" / "ingestion" / "pipeline.py",
            _REPO_ROOT / "src" / "ingestion" / "staging_repository.py",
        )
        for module_path in c5_modules:
            tree = ast.parse(module_path.read_text(encoding="utf-8"))
            aliased_forbidden = _collect_aliased_forbidden(tree)
            forbidden_names = _FORBIDDEN_RAW_SYMBOLS | aliased_forbidden
            used_scoped = False
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    imported = {alias.name for alias in node.names}
                    assert imported.isdisjoint(_FORBIDDEN_RAW_SYMBOLS), (
                        f"{module_path.name} must not import raw symbols: {imported & _FORBIDDEN_RAW_SYMBOLS}"
                    )
                elif isinstance(node, ast.Name):
                    assert node.id not in forbidden_names, f"{module_path.name} references raw symbol {node.id!r}"
                    if node.id == "ScopedAssertionRepository":
                        used_scoped = True
                elif isinstance(node, ast.Attribute):
                    assert node.attr != "_raw", f"{module_path.name} must not escape via ._raw"
                    assert node.attr not in _FORBIDDEN_RAW_SYMBOLS, (
                        f"{module_path.name} accesses raw symbol {node.attr!r}"
                    )
                    if node.attr == "ScopedAssertionRepository":
                        used_scoped = True
            assert used_scoped, f"{module_path.name} must use ScopedAssertionRepository"


class TestScopedIngestionAndOutboxSQLite:
    """Verify C5 propose_with_evidence tenant-private exclusivity, V1 historical reuse/collision, and savepoint rollback."""

    @staticmethod
    def test_propose_with_evidence_rejects_shared_scope_and_guards_v1_historical_reuse(
        sqlite_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """propose_with_evidence enforces tenant-private scope, V1 authority/identity verification, and atomic rollback."""
        sqlite_sf = create_session_factory(sqlite_engine)
        alpha_scope = _tenant_scope("tenant-alpha", "alpha-proposer", "c5-ingest")
        beta_scope = _tenant_scope("tenant-beta", "beta-proposer", "c5-ingest")
        shared_scope = _shared_scope("platform-proposer", "c5-ingest")

        # 1. Shared scope is rejected fail-closed before any DB mutation.
        with sqlite_sf() as s:
            before = _ten_table_snapshot(s)
            with pytest.raises(ResourceAccessDeniedError):
                ScopedAssertionRepository(s, shared_scope).propose_with_evidence(
                    ScopedIngestProposalRequest(
                        proposal=_proposal(str(uuid4()), proposition="Shared attempt"),
                        ctx=_ctx("platform-proposer", "proposer"),
                        evidence=_evidence(str(uuid4())),
                        polarity="supporting",
                    )
                )
            assert _ten_table_snapshot(s) == before

        # 2. Authorized V1 assertion + linked V1 evidence reuse returns actual V1 IDs with zero V2 duplicates.
        v1_aid = str(uuid4())
        v1_eid = str(uuid4())
        v2_aid = str(uuid4())
        v2_eid = str(uuid4())
        with sqlite_sf() as s:
            ScopedAssertionRepository(s, alpha_scope).propose(
                _proposal(v1_aid, proposition="Historical V1 proposition"),
                _ctx("alpha-proposer", "proposer"),
            )
            ScopedAssertionRepository(s, alpha_scope).register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=v1_aid,
                    evidence=_evidence(v1_eid, digest=_SHA_A, source_ref="s3://hist/v1.pdf"),
                    polarity="supporting",
                    ctx=_ctx("alpha-proposer", "proposer"),
                )
            )
            s.commit()

        with sqlite_sf() as s:
            before_reuse = _ten_table_snapshot(s)
            reused_a, _reused_ev, reused_e, reused_l = ScopedAssertionRepository(s, alpha_scope).propose_with_evidence(
                ScopedIngestProposalRequest(
                    proposal=_proposal(v2_aid, proposition="Historical V1 proposition"),
                    ctx=_ctx("alpha-proposer", "proposer"),
                    evidence=_evidence(v2_eid, digest=_SHA_A, source_ref="s3://hist/v1.pdf"),
                    polarity="supporting",
                    legacy_assertion_id=v1_aid,
                    legacy_evidence_id=v1_eid,
                )
            )
            s.commit()
            assert reused_a.assertion_id == v1_aid
            assert reused_e is not None and reused_e.evidence_id == v1_eid
            assert reused_l is not None and reused_l.evidence_id == v1_eid
            assert _ten_table_snapshot(s) == before_reuse

        # 3. Authorized V1 assertion with mismatched proposition fails closed (zero V2 duplicate).
        with sqlite_sf() as s:
            before_bad_prop = _ten_table_snapshot(s)
            with pytest.raises(ValidationError):
                ScopedAssertionRepository(s, alpha_scope).propose_with_evidence(
                    ScopedIngestProposalRequest(
                        proposal=_proposal(str(uuid4()), proposition="Different proposition"),
                        ctx=_ctx("alpha-proposer", "proposer"),
                        evidence=_evidence(str(uuid4()), digest=_SHA_A, source_ref="s3://hist/v1.pdf"),
                        polarity="supporting",
                        legacy_assertion_id=v1_aid,
                        legacy_evidence_id=v1_eid,
                    )
                )
            assert _ten_table_snapshot(s) == before_bad_prop

        # 4. Authorized V1 assertion with linked UNRESOLVED V1 evidence fails closed (never infers evidence authority).
        v1_unres_ev_aid = str(uuid4())
        v1_unres_eid = str(uuid4())
        with sqlite_sf() as s:
            ScopedAssertionRepository(s, alpha_scope).propose(
                _proposal(v1_unres_ev_aid, proposition="V1 assertion with unresolved evidence"),
                _ctx("alpha-proposer", "proposer"),
            )
            RelationshipAssertionRepository(s).register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=v1_unres_ev_aid,
                    evidence=_evidence(v1_unres_eid, digest=_SHA_B, source_ref="s3://hist/unres-ev.pdf"),
                    polarity="supporting",
                    ctx=_ctx("alpha-proposer", "proposer"),
                )
            )
            s.commit()

        with sqlite_sf() as s:
            before_unres_ev = _ten_table_snapshot(s)
            with pytest.raises(ResourceAuthorityConflictError):
                ScopedAssertionRepository(s, alpha_scope).propose_with_evidence(
                    ScopedIngestProposalRequest(
                        proposal=_proposal(str(uuid4()), proposition="V1 assertion with unresolved evidence"),
                        ctx=_ctx("alpha-proposer", "proposer"),
                        evidence=_evidence(str(uuid4()), digest=_SHA_B, source_ref="s3://hist/unres-ev.pdf"),
                        polarity="supporting",
                        legacy_assertion_id=v1_unres_ev_aid,
                        legacy_evidence_id=v1_unres_eid,
                    )
                )
            assert _ten_table_snapshot(s) == before_unres_ev

        # 5. Foreign-owned V1 assertion fails closed for beta without creating V2 duplicate.
        with sqlite_sf() as s:
            before_foreign = _ten_table_snapshot(s)
            with pytest.raises(ResourceAuthorityConflictError):
                ScopedAssertionRepository(s, beta_scope).propose_with_evidence(
                    ScopedIngestProposalRequest(
                        proposal=_proposal(str(uuid4()), proposition="Historical V1 proposition"),
                        ctx=_ctx("beta-proposer", "proposer"),
                        evidence=_evidence(str(uuid4()), digest=_SHA_A, source_ref="s3://hist/v1.pdf"),
                        polarity="supporting",
                        legacy_assertion_id=v1_aid,
                        legacy_evidence_id=v1_eid,
                    )
                )
            assert _ten_table_snapshot(s) == before_foreign

        # 6. Late evidence-registration failure rolls back ENTIRE savepoint while outer sentinel work commits.
        with sqlite_sf() as s:
            before_late = _ten_table_snapshot(s)
        fail_aid = str(uuid4())

        def _boom_register(self: RelationshipAssertionRepository, *_args: object, **_kwargs: object) -> object:
            raise RuntimeError("simulated late evidence persistence failure")

        monkeypatch.setattr(RelationshipAssertionRepository, "_execute_register_evidence", _boom_register)
        with sqlite_sf() as s:
            s.add(_make_outer_asset("C5_SQLITE_SENTINEL"))
            s.flush()
            with pytest.raises(RuntimeError, match="simulated late evidence"):
                ScopedAssertionRepository(s, alpha_scope).propose_with_evidence(
                    ScopedIngestProposalRequest(
                        proposal=_proposal(fail_aid, proposition="Must rollback atomically"),
                        ctx=_ctx("alpha-proposer", "proposer"),
                        evidence=_evidence(str(uuid4())),
                        polarity="supporting",
                    )
                )
            s.commit()

        with sqlite_sf() as s:
            after_late = _ten_table_snapshot(s)
            assert after_late == before_late
            assert s.get(AssetORM, "C5_SQLITE_SENTINEL") is not None


def _disposable_postgres_url() -> str | None:
    """Return attested disposable PostgreSQL URL when running inside the disposable cluster harness."""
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


def _replace_db_name(base_url: str, db_name: str) -> str:
    """Return a PostgreSQL URL targeting ``db_name`` on the same attested loopback server."""
    parts = urlsplit(base_url)
    return urlunsplit((parts.scheme, parts.netloc, f"/{db_name}", parts.query, parts.fragment))


def _runtime_login_url(target_url: str, username: str, password: str) -> str:
    """Build a PostgreSQL URL authenticating as a restricted runtime login."""
    parts = urlsplit(target_url)
    host = parts.hostname or "127.0.0.1"
    port = f":{parts.port}" if parts.port is not None else ""
    return urlunsplit((parts.scheme, f"{username}:{password}@{host}{port}", parts.path, parts.query, parts.fragment))


def _wait_for_lock_wait(target_url: str, holder_pid: int, contender_pid: int, timeout_s: float = 5.0) -> bool:
    """Poll pg_stat_activity until PostgreSQL reports contender_pid blocked on holder_pid."""
    from tests.integration.postgresql_disposable_cluster import connect_owned_attested

    deadline = time.monotonic() + timeout_s
    observer = connect_owned_attested(target_url)
    observer.autocommit = True
    try:
        while time.monotonic() < deadline:
            with observer.cursor() as cur:
                cur.execute(
                    "SELECT wait_event_type, %s = ANY(pg_blocking_pids(pid)) FROM pg_stat_activity WHERE pid = %s",
                    (holder_pid, contender_pid),
                )
                row = cur.fetchone()
            if row is not None and row[0] == "Lock" and bool(row[1]):
                return True
            time.sleep(0.025)
        return False
    finally:
        observer.close()


def _pg_backend_pid(session: Session) -> int:
    """Return the PostgreSQL backend PID for one SQLAlchemy session."""
    return int(session.execute(text("SELECT pg_backend_pid()")).scalar_one())


def _assert_pg_ten_table_delta(
    before_snap: dict[str, list[tuple[object, ...]]],
    after_snap: dict[str, list[tuple[object, ...]]],
    expected_additions: dict[str, int],
) -> dict[str, list[tuple[object, ...]]]:
    """Assert zero row mutations/deletions and exact per-table new-row counts across all 10 durable tables."""
    added_by_table: dict[str, list[tuple[object, ...]]] = {}
    for table_name in _TEN_TABLES:
        before_set = set(before_snap[table_name])
        after_set = set(after_snap[table_name])
        assert before_set <= after_set, f"{table_name}: existing committed rows were altered or removed"
        added = sorted(after_set - before_set)
        expected = expected_additions.get(table_name, 0)
        assert len(added) == expected, f"{table_name}: expected +{expected} rows, observed +{len(added)}: {added!r}"
        added_by_table[table_name] = added
    return added_by_table


def _run_pg_synchronized_race(
    pg: _PgClusterContext,
    *,
    label: str,
    holder_action: Callable[[Session], object],
    contender_action: Callable[[Session], object],
    expected_error: type[Exception] | None = None,
    sentinel_asset_id: str | None = None,
) -> tuple[object, object, Exception | None]:
    """Run two real PostgreSQL connections, prove pg_blocking_pids Lock wait, and commit contender sentinel on denial.

    When ``expected_error`` is set, the contender catches ONLY that exact exception inside its
    transaction, commits an unrelated sentinel AssetORM row (instead of rolling back), and leaves
    any leaked partial mutation visible to the caller's 10-table verification.
    """
    eng_a = create_engine(pg.runtime_url, future=True, connect_args=_PG_CONNECT_ARGS)
    eng_b = create_engine(pg.runtime_url, future=True, connect_args=_PG_CONNECT_ARGS)
    sf_a = create_session_factory(eng_a)
    sf_b = create_session_factory(eng_b)

    contender_ready = Event()
    state_lock = Lock()
    worker_state: dict[str, object] = {
        "pid": None,
        "raw_conn": None,
        "result": None,
        "error": None,
        "unexpected": None,
    }

    def _contender() -> None:
        """Execute contender on a second restricted PostgreSQL connection and commit sentinel on expected denial."""
        with sf_b() as session_b:
            try:
                pid_b = _pg_backend_pid(session_b)
                raw_conn_b = session_b.connection().connection.dbapi_connection
                if sentinel_asset_id is not None:
                    session_b.add(_make_outer_asset(sentinel_asset_id))
                    session_b.flush()
                with state_lock:
                    worker_state["pid"] = pid_b
                    worker_state["raw_conn"] = raw_conn_b
                contender_ready.set()
                assert _ACTIVE_T4_REGISTRY is not None
                with bind_tenant_identity_authority(_ACTIVE_T4_REGISTRY.harness.config()):
                    if expected_error is not None:
                        try:
                            res = contender_action(session_b)
                        except expected_error as exc:
                            session_b.commit()
                            with state_lock:
                                worker_state["error"] = exc
                            return
                        session_b.commit()
                        with state_lock:
                            worker_state["result"] = res
                        return
                    res = contender_action(session_b)
                session_b.commit()
                with state_lock:
                    worker_state["result"] = res
            except Exception as exc:  # noqa: BLE001
                session_b.rollback()
                with state_lock:
                    worker_state["unexpected"] = exc
                contender_ready.set()
            finally:
                with state_lock:
                    worker_state["raw_conn"] = None

    worker = Thread(target=_contender, name=f"pg-race-{label}")
    holder_result: object = None
    try:
        with sf_a() as session_a:
            holder_pid = _pg_backend_pid(session_a)
            holder_result = holder_action(session_a)
            worker.start()
            assert contender_ready.wait(timeout=10), f"{label}: contender did not reach ready barrier"
            with state_lock:
                contender_pid = worker_state["pid"]
                early_err = worker_state["unexpected"]
            assert early_err is None, f"{label}: contender failed before lock wait: {early_err!r}"
            assert isinstance(contender_pid, int)
            assert _wait_for_lock_wait(pg.target_url, holder_pid, contender_pid), (
                f"{label}: expected genuine PostgreSQL Lock contention in pg_stat_activity"
            )
            session_a.commit()
            worker.join(timeout=15)
            assert not worker.is_alive(), f"{label}: contender thread did not exit cleanly"
    finally:
        if worker.is_alive():
            with state_lock:
                raw_b = worker_state["raw_conn"]
            if raw_b is not None:
                try:
                    raw_b.cancel()  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001
                    pass
            worker.join(timeout=5)
        eng_a.dispose()
        eng_b.dispose()

    with state_lock:
        unexpected = worker_state["unexpected"]
        err = worker_state["error"]
        contender_result = worker_state["result"]
    assert unexpected is None, f"{label}: unexpected contender exception: {unexpected!r}"
    assert err is None or isinstance(err, Exception)
    if sentinel_asset_id is not None:
        with pg.session_factory() as check_session:
            assert check_session.get(AssetORM, sentinel_asset_id) is not None, f"{label}: sentinel not committed"
    return holder_result, contender_result, err


def _verify_pg_blocked_holder_preflight(
    pg: _PgClusterContext,
    *,
    alpha_id: str,
    unresolved_id: str,
) -> None:
    """Prove unauthorized targets fail immediately without waiting on active graph/row locks."""
    eng_holder = create_engine(pg.runtime_url, future=True, connect_args=_PG_CONNECT_ARGS)
    eng_caller = create_engine(pg.runtime_url, future=True, connect_args=_PG_CONNECT_ARGS)
    sf_holder = create_session_factory(eng_holder)
    sf_caller = create_session_factory(eng_caller)
    try:
        with sf_holder() as holder_session:
            # Hold BOTH the supersession advisory lock AND a FOR UPDATE row lock on tenant-alpha's assertion.
            holder_session.execute(
                select(func.pg_advisory_xact_lock(_SUPERSESSION_LOCK_NAMESPACE, _SUPERSESSION_LOCK_RESOURCE))
            ).scalar_one()
            holder_session.execute(
                select(RelationshipAssertionORM.id).where(RelationshipAssertionORM.id == alpha_id).with_for_update()
            ).scalar_one()

            with sf_caller() as caller_session:
                before_snap = _ten_table_snapshot(caller_session)
                beta_rev = ScopedAssertionRepository(caller_session, _tenant_scope("tenant-beta", "beta-reviewer"))
                beta_prop = _tenant_scope("tenant-beta", "beta-proposer")
                started = time.monotonic()
                for target_id in (alpha_id, unresolved_id, str(uuid4())):
                    with pytest.raises(ResourceAccessDeniedError):
                        beta_rev.supersede_atomic(
                            _supersede_request(
                                target_id, str(uuid4()), proposer="beta-proposer", reviewer="beta-reviewer"
                            ),
                            proposal_authority=beta_prop,
                        )
                    with pytest.raises(ResourceAccessDeniedError):
                        beta_rev.transition(_accept_request(target_id, "beta-reviewer"))
                    with pytest.raises(ResourceAccessDeniedError):
                        ScopedAssertionRepository(caller_session, beta_prop).register_evidence(
                            RegisterEvidenceRequest(
                                assertion_id=target_id,
                                evidence=_evidence(str(uuid4()), digest=_SHA_C),
                                polarity="supporting",
                                ctx=_ctx("beta-proposer", "proposer"),
                            )
                        )
                elapsed = time.monotonic() - started
                assert elapsed < 2.0, f"denied requests waited on locks ({elapsed:.2f}s)"
                assert _ten_table_snapshot(caller_session) == before_snap
            holder_session.rollback()
    finally:
        eng_holder.dispose()
        eng_caller.dispose()


def _verify_pg_propose_races(pg: _PgClusterContext) -> tuple[str, str, str]:
    """Prove foreign, same-scope (matching event_id), and unresolved-raw propose races with committed sentinels."""
    race_foreign_id, race_same_id, race_unresolved_id = str(uuid4()), str(uuid4()), str(uuid4())

    # 1. Foreign winner -> ResourceAuthorityConflictError; contender commits sentinel with zero leaked rows.
    with pg.session_factory() as s:
        before_foreign = _ten_table_snapshot(s)
    _, _, err = _run_pg_synchronized_race(
        pg,
        label="prop-foreign",
        holder_action=lambda s: ScopedAssertionRepository(
            s, _tenant_scope("tenant-alpha", "alpha-proposer", "pg-a")
        ).propose(_proposal(race_foreign_id, proposition="Alpha Winner"), _ctx("alpha-proposer", "proposer")),
        contender_action=lambda s: ScopedAssertionRepository(
            s, _tenant_scope("tenant-beta", "beta-proposer", "pg-b")
        ).propose(_proposal(race_foreign_id, proposition="Beta Different"), _ctx("beta-proposer", "proposer")),
        expected_error=ResourceAuthorityConflictError,
        sentinel_asset_id="PG_SENT_PF",
    )
    assert isinstance(err, ResourceAuthorityConflictError)
    assert "Alpha Winner" not in str(err) and "tenant-alpha" not in str(err)
    with pg.session_factory() as s:
        added = _assert_pg_ten_table_delta(
            before_foreign,
            _ten_table_snapshot(s),
            {"relationship_assertions": 1, "relationship_assertion_events": 1, "assertion_resource_authority": 1},
        )
        assert added["relationship_assertions"][0][0] == race_foreign_id
        assert added["assertion_resource_authority"][0][:3] == (race_foreign_id, "tenant_private", _TENANT_ALPHA)

    # 2. Same-scope winner -> idempotent reuse returning the EXACT committed winner event_id.
    with pg.session_factory() as s:
        before_same = _ten_table_snapshot(s)
    same_prop = _proposal(race_same_id, proposition="Same Scope Idempotent")
    holder_res, contender_res, err = _run_pg_synchronized_race(
        pg,
        label="prop-same",
        holder_action=lambda s: ScopedAssertionRepository(
            s, _tenant_scope("tenant-alpha", "alpha-proposer", "pg-same-1")
        ).propose(same_prop, _ctx("alpha-proposer", "proposer")),
        contender_action=lambda s: ScopedAssertionRepository(
            s, _tenant_scope("tenant-alpha", "alpha-proposer", "pg-same-2")
        ).propose(same_prop, _ctx("alpha-proposer", "proposer")),
    )
    assert err is None
    assert isinstance(holder_res, tuple) and isinstance(contender_res, tuple)
    assert contender_res[1].event_id == holder_res[1].event_id
    with pg.session_factory() as s:
        _assert_pg_ten_table_delta(
            before_same,
            _ten_table_snapshot(s),
            {"relationship_assertions": 1, "relationship_assertion_events": 1, "assertion_resource_authority": 1},
        )

    # 3. Unresolved raw winner (no authority row) -> ResourceAuthorityConflictError; contender commits sentinel cleanly.
    with pg.session_factory() as s:
        before_raw = _ten_table_snapshot(s)
    _, _, err = _run_pg_synchronized_race(
        pg,
        label="prop-raw",
        holder_action=lambda s: RelationshipAssertionRepository(s).propose(
            _proposal(race_unresolved_id, proposition="Raw Unresolved"), _ctx("legacy-actor", "proposer")
        ),
        contender_action=lambda s: ScopedAssertionRepository(
            s, _tenant_scope("tenant-alpha", "alpha-proposer", "pg-raw-contend")
        ).propose(_proposal(race_unresolved_id, proposition="Alpha Contend"), _ctx("alpha-proposer", "proposer")),
        expected_error=ResourceAuthorityConflictError,
        sentinel_asset_id="PG_SENT_PR",
    )
    assert isinstance(err, ResourceAuthorityConflictError)
    assert "Raw Unresolved" not in str(err) and "legacy-actor" not in str(err)
    with pg.session_factory() as s:
        _assert_pg_ten_table_delta(
            before_raw,
            _ten_table_snapshot(s),
            {"relationship_assertions": 1, "relationship_assertion_events": 1, "assertion_resource_authority": 0},
        )

    return race_foreign_id, race_same_id, race_unresolved_id


def _verify_pg_evidence_races(
    pg: _PgClusterContext,
    *,
    alpha_id_1: str,
    alpha_id_2: str,
    beta_id: str,
    unresolved_id: str,
) -> tuple[str, str, str]:
    """Prove foreign, same-scope reuse, and unresolved-raw register_evidence races with committed sentinels."""
    ev_foreign, ev_same, ev_unresolved = str(uuid4()), str(uuid4()), str(uuid4())

    # 1. Foreign winner -> ResourceAuthorityConflictError; contender commits sentinel with zero leaked rows/links.
    with pg.session_factory() as s:
        before_ev_foreign = _ten_table_snapshot(s)
    _, _, err = _run_pg_synchronized_race(
        pg,
        label="ev-foreign",
        holder_action=lambda s: ScopedAssertionRepository(
            s, _tenant_scope("tenant-alpha", "alpha-proposer", "pg-ev-a")
        ).register_evidence(
            RegisterEvidenceRequest(
                assertion_id=alpha_id_1,
                evidence=_evidence(ev_foreign, digest=_SHA_A, source_ref="s3://alpha/orig.pdf"),
                polarity="supporting",
                ctx=_ctx("alpha-proposer", "proposer"),
            )
        ),
        contender_action=lambda s: ScopedAssertionRepository(
            s, _tenant_scope("tenant-beta", "beta-proposer", "pg-ev-b")
        ).register_evidence(
            RegisterEvidenceRequest(
                assertion_id=beta_id,
                evidence=_evidence(ev_foreign, digest=_SHA_B, source_ref="s3://beta/diff.pdf"),
                polarity="supporting",
                ctx=_ctx("beta-proposer", "proposer"),
            )
        ),
        expected_error=ResourceAuthorityConflictError,
        sentinel_asset_id="PG_SENT_EF",
    )
    assert isinstance(err, ResourceAuthorityConflictError)
    assert "s3://alpha/orig.pdf" not in str(err) and "tenant-alpha" not in str(err)
    with pg.session_factory() as s:
        added = _assert_pg_ten_table_delta(
            before_ev_foreign,
            _ten_table_snapshot(s),
            {"relationship_evidence": 1, "evidence_resource_authority": 1, "relationship_assertion_evidence": 1},
        )
        assert added["relationship_assertion_evidence"][0][1] == alpha_id_1
        assert added["evidence_resource_authority"][0][:3] == (ev_foreign, "tenant_private", _TENANT_ALPHA)

    # 2. Same-scope winner -> contender reuses committed winner evidence and links to alpha_id_2.
    with pg.session_factory() as s:
        before_ev_same = _ten_table_snapshot(s)
    same_ev = _evidence(ev_same, digest=_SHA_A, source_ref="s3://alpha/shared-ev.pdf")
    holder_ev, contender_ev, err = _run_pg_synchronized_race(
        pg,
        label="ev-same",
        holder_action=lambda s: ScopedAssertionRepository(
            s, _tenant_scope("tenant-alpha", "alpha-proposer", "pg-ev-same-1")
        ).register_evidence(
            RegisterEvidenceRequest(
                assertion_id=alpha_id_1,
                evidence=same_ev,
                polarity="supporting",
                ctx=_ctx("alpha-proposer", "proposer"),
            )
        ),
        contender_action=lambda s: ScopedAssertionRepository(
            s, _tenant_scope("tenant-alpha", "alpha-proposer", "pg-ev-same-2")
        ).register_evidence(
            RegisterEvidenceRequest(
                assertion_id=alpha_id_2,
                evidence=same_ev,
                polarity="supporting",
                ctx=_ctx("alpha-proposer", "proposer"),
            )
        ),
    )
    assert err is None
    assert isinstance(holder_ev, tuple) and isinstance(contender_ev, tuple)
    assert contender_ev[0].evidence_id == holder_ev[0].evidence_id == ev_same
    assert contender_ev[0].recorded_at == holder_ev[0].recorded_at
    with pg.session_factory() as s:
        _assert_pg_ten_table_delta(
            before_ev_same,
            _ten_table_snapshot(s),
            {"relationship_evidence": 1, "evidence_resource_authority": 1, "relationship_assertion_evidence": 2},
        )

    # 3. Unresolved raw winner -> ResourceAuthorityConflictError; contender commits sentinel with zero binding/link.
    with pg.session_factory() as s:
        before_ev_raw = _ten_table_snapshot(s)
    _, _, err = _run_pg_synchronized_race(
        pg,
        label="ev-raw",
        holder_action=lambda s: RelationshipAssertionRepository(s).register_evidence(
            RegisterEvidenceRequest(
                assertion_id=unresolved_id,
                evidence=_evidence(ev_unresolved, digest=_SHA_B, source_ref="s3://legacy/raw-ev.pdf"),
                polarity="supporting",
                ctx=_ctx("legacy-actor", "proposer"),
            )
        ),
        contender_action=lambda s: ScopedAssertionRepository(
            s, _tenant_scope("tenant-alpha", "alpha-proposer", "pg-ev-raw-contend")
        ).register_evidence(
            RegisterEvidenceRequest(
                assertion_id=alpha_id_1,
                evidence=_evidence(ev_unresolved, digest=_SHA_B, source_ref="s3://legacy/raw-ev.pdf"),
                polarity="supporting",
                ctx=_ctx("alpha-proposer", "proposer"),
            )
        ),
        expected_error=ResourceAuthorityConflictError,
        sentinel_asset_id="PG_SENT_ER",
    )
    assert isinstance(err, ResourceAuthorityConflictError)
    assert "s3://legacy/raw-ev.pdf" not in str(err) and "legacy-actor" not in str(err)
    with pg.session_factory() as s:
        added = _assert_pg_ten_table_delta(
            before_ev_raw,
            _ten_table_snapshot(s),
            {"relationship_evidence": 1, "evidence_resource_authority": 0, "relationship_assertion_evidence": 1},
        )
        assert added["relationship_assertion_evidence"][0][1] == unresolved_id

    return ev_foreign, ev_same, ev_unresolved


def _verify_pg_concurrent_successor_races(
    pg: _PgClusterContext,
    *,
    alpha_accepted_id: str,
) -> tuple[str, str, str]:
    """Prove genuine concurrent successor insertion races (reuse_existing=False) with committed sentinels."""
    succ_foreign, succ_raw, succ_same = str(uuid4()), str(uuid4()), str(uuid4())

    def _alpha_supersede(session: Session, successor_id: str) -> object:
        """Execute an authorized tenant-alpha supersession targeting ``successor_id``."""
        return ScopedAssertionRepository(session, _tenant_scope("tenant-alpha", "alpha-reviewer")).supersede_atomic(
            _supersede_request(alpha_accepted_id, successor_id, proposer="alpha-proposer", reviewer="alpha-reviewer"),
            proposal_authority=_tenant_scope("tenant-alpha", "alpha-proposer"),
        )

    def _assert_predecessor_stream_intact(session: Session) -> None:
        """Assert the predecessor event stream remained strictly [(1, Proposed), (2, Accepted)]."""
        rows = session.execute(
            text(
                "SELECT sequence, to_state FROM relationship_assertion_events "
                "WHERE assertion_id = :aid ORDER BY sequence"
            ),
            {"aid": alpha_accepted_id},
        ).all()
        assert [(int(seq), str(state)) for seq, state in rows] == [(1, "Proposed"), (2, "Accepted")]

    # 1. Foreign concurrent successor insertion -> ResourceAuthorityConflictError + sentinel committed.
    with pg.session_factory() as s:
        before_sf = _ten_table_snapshot(s)
    _, _, err = _run_pg_synchronized_race(
        pg,
        label="succ-foreign",
        holder_action=lambda s: ScopedAssertionRepository(
            s, _tenant_scope("tenant-beta", "beta-proposer", "pg-succ-beta")
        ).propose(_proposal(succ_foreign, proposition="Beta Concurrent Winner"), _ctx("beta-proposer", "proposer")),
        contender_action=lambda s: _alpha_supersede(s, succ_foreign),
        expected_error=ResourceAuthorityConflictError,
        sentinel_asset_id="PG_SENT_SF",
    )
    assert isinstance(err, ResourceAuthorityConflictError)
    assert "Beta Concurrent Winner" not in str(err) and "tenant-beta" not in str(err)
    with pg.session_factory() as s:
        added = _assert_pg_ten_table_delta(
            before_sf,
            _ten_table_snapshot(s),
            {"relationship_assertions": 1, "relationship_assertion_events": 1, "assertion_resource_authority": 1},
        )
        assert added["assertion_resource_authority"][0][:3] == (succ_foreign, "tenant_private", _TENANT_BETA)
        _assert_predecessor_stream_intact(s)

    # 2. Unresolved raw concurrent successor insertion -> ResourceAuthorityConflictError + sentinel committed.
    with pg.session_factory() as s:
        before_sr = _ten_table_snapshot(s)
    _, _, err = _run_pg_synchronized_race(
        pg,
        label="succ-raw",
        holder_action=lambda s: RelationshipAssertionRepository(s).propose(
            _proposal(succ_raw, proposition="Raw Concurrent Winner"), _ctx("legacy-actor", "proposer")
        ),
        contender_action=lambda s: _alpha_supersede(s, succ_raw),
        expected_error=ResourceAuthorityConflictError,
        sentinel_asset_id="PG_SENT_SR",
    )
    assert isinstance(err, ResourceAuthorityConflictError)
    assert "Raw Concurrent Winner" not in str(err) and "legacy-actor" not in str(err)
    with pg.session_factory() as s:
        _assert_pg_ten_table_delta(
            before_sr,
            _ten_table_snapshot(s),
            {"relationship_assertions": 1, "relationship_assertion_events": 1, "assertion_resource_authority": 0},
        )
        _assert_predecessor_stream_intact(s)

    # 3. Same-scope concurrent successor insertion -> ConcurrencyConflict (reuse_existing=False) + sentinel committed.
    with pg.session_factory() as s:
        before_ss = _ten_table_snapshot(s)
    _, _, err = _run_pg_synchronized_race(
        pg,
        label="succ-same",
        holder_action=lambda s: ScopedAssertionRepository(
            s, _tenant_scope("tenant-alpha", "alpha-proposer", "pg-succ-alpha")
        ).propose(_proposal(succ_same, proposition="Alpha Concurrent Winner"), _ctx("alpha-proposer", "proposer")),
        contender_action=lambda s: _alpha_supersede(s, succ_same),
        expected_error=ConcurrencyConflict,
        sentinel_asset_id="PG_SENT_SS",
    )
    assert isinstance(err, ConcurrencyConflict)
    with pg.session_factory() as s:
        added = _assert_pg_ten_table_delta(
            before_ss,
            _ten_table_snapshot(s),
            {"relationship_assertions": 1, "relationship_assertion_events": 1, "assertion_resource_authority": 1},
        )
        assert added["assertion_resource_authority"][0][:3] == (succ_same, "tenant_private", _TENANT_ALPHA)
        _assert_predecessor_stream_intact(s)

    return succ_foreign, succ_raw, succ_same


def _verify_pg_scoped_reads_and_repeatable_read_snapshot(
    pg: _PgClusterContext,
    monkeypatch: pytest.MonkeyPatch,
    *,
    alpha_id: str,
    alpha_succ_id: str,
    beta_id: str,
    shared_id: str,
    shared_succ_id: str,
    unresolved_id: str,
    expected_alpha_evidence: set[str],
) -> None:
    """Prove Stage C4 restricted-runtime reads, integrity failures, and PG REPEATABLE READ snapshot isolation."""
    alpha_scope = _tenant_scope("tenant-alpha", "alpha-proposer", "pg-c4-read")
    beta_scope = _tenant_scope("tenant-beta", "beta-proposer", "pg-c4-read")
    platform_scope = _shared_scope("platform-proposer", "pg-c4-read")
    future_bound = datetime.now(tz=_UTC) + timedelta(days=1)

    with pg.session_factory() as snap_s:
        before_snap = _ten_table_snapshot(snap_s)

    # 1. Authorized private + shared reads (with linked evidence and superseded successor) succeed under restricted role.
    with pg.session_factory() as read_s:
        alpha_read = ScopedAssertionRepository(read_s, alpha_scope).get_as_of(alpha_id, known_at=future_bound)
        assert alpha_read is not None
        assert alpha_read.as_of.state == "Superseded"
        assert alpha_read.as_of.events[-1].successor_assertion_id == alpha_succ_id
        assert set(alpha_read.evidence_by_id) == expected_alpha_evidence
        assert (alpha_read.resource_class, alpha_read.owner_tenant_id) == ("tenant_private", _TENANT_ALPHA)

    with pg.session_factory() as read_s:
        shared_read = ScopedAssertionRepository.get_as_of_for_scopes(
            read_s, (alpha_scope, platform_scope), shared_id, known_at=future_bound
        )
        assert shared_read is not None
        assert shared_read.as_of.state == "Superseded"
        assert shared_read.as_of.events[-1].successor_assertion_id == shared_succ_id
        assert (shared_read.resource_class, shared_read.owner_tenant_id) == ("shared", None)

    # 2. Foreign, unauthorized shared, unresolved, and missing return None with zero mutation across 10 tables.
    with pg.session_factory() as read_s:
        beta_repo = ScopedAssertionRepository(read_s, beta_scope)
        for denied_id in (alpha_id, shared_id, unresolved_id, str(uuid4())):
            assert beta_repo.get_as_of(denied_id, known_at=future_bound) is None
        assert ScopedAssertionRepository(read_s, alpha_scope).get_as_of(shared_id, known_at=future_bound) is None
        assert ScopedAssertionRepository(read_s, alpha_scope).get_as_of(beta_id, known_at=future_bound) is None

    with pg.session_factory() as snap_s:
        assert _ten_table_snapshot(snap_s) == before_snap

    # 3. Real PostgreSQL REPEATABLE READ concurrent-commit snapshot proof on a fresh restricted session.
    snap_assertion_id = str(uuid4())
    with pg.session_factory() as seed_s:
        ScopedAssertionRepository(seed_s, alpha_scope).propose(
            _proposal(snap_assertion_id, proposition="PG Snapshot Proof"),
            _ctx("alpha-proposer", "proposer"),
        )
        seed_s.commit()

    eng_reader = create_engine(pg.runtime_url, future=True, connect_args=_PG_CONNECT_ARGS)
    eng_writer = create_engine(pg.runtime_url, future=True, connect_args=_PG_CONNECT_ARGS)
    sf_reader = create_session_factory(eng_reader)
    sf_writer = create_session_factory(eng_writer)
    concurrent_ev_id = str(uuid4())
    original_reconstruct = RelationshipAssertionRepository._reconstruct_as_of
    observed_isolation: list[str] = []

    def _commit_concurrent_update_before_reconstruct(
        self_repo: RelationshipAssertionRepository,
        assertion_id: str,
        *,
        known_at: datetime,
        effective_at: datetime | None = None,
    ):
        """Commit a concurrent transition + evidence link on a second PG connection mid-read."""
        iso = str(self_repo._session.execute(text("SHOW transaction_isolation")).scalar_one()).lower()
        observed_isolation.append(iso)
        if assertion_id == snap_assertion_id and len(observed_isolation) == 1:
            err: list[BaseException] = []

            def _pg_concurrent_writer() -> None:
                try:
                    assert _ACTIVE_T4_REGISTRY is not None
                    with bind_tenant_identity_authority(_ACTIVE_T4_REGISTRY.harness.config()), sf_writer() as writer_s:
                        ScopedAssertionRepository(writer_s, _tenant_scope("tenant-alpha", "alpha-reviewer")).transition(
                            _accept_request(snap_assertion_id, "alpha-reviewer")
                        )
                        ScopedAssertionRepository(writer_s, alpha_scope).register_evidence(
                            RegisterEvidenceRequest(
                                assertion_id=snap_assertion_id,
                                evidence=_evidence(
                                    concurrent_ev_id, digest=_SHA_C, source_ref="s3://alpha/concurrent.pdf"
                                ),
                                polarity="supporting",
                                ctx=_ctx("alpha-proposer", "proposer"),
                            )
                        )
                        writer_s.commit()
                except BaseException as exc:  # noqa: BLE001
                    err.append(exc)

            writer_thread = Thread(target=_pg_concurrent_writer)
            writer_thread.start()
            writer_thread.join(timeout=15)
            if err:
                raise err[0]
        return original_reconstruct(self_repo, assertion_id, known_at=known_at, effective_at=effective_at)

    try:
        with monkeypatch.context() as mp:
            mp.setattr(
                RelationshipAssertionRepository,
                "_reconstruct_as_of",
                _commit_concurrent_update_before_reconstruct,
            )
            with sf_reader() as reader_s:
                snap_read = ScopedAssertionRepository(reader_s, alpha_scope).get_as_of(
                    snap_assertion_id,
                    known_at=datetime.now(tz=_UTC) + timedelta(days=2),
                )
        assert observed_isolation == ["repeatable read"]
        assert snap_read is not None
        # Fresh REPEATABLE READ snapshot MUST observe pre-commit Proposed state & zero concurrent evidence links!
        assert snap_read.as_of.state == "Proposed"
        assert len(snap_read.as_of.events) == 1
        assert snap_read.evidence_by_id == {}

        # A subsequent new read session DOES see the committed Accepted state + evidence link.
        with sf_reader() as after_s:
            after_read = ScopedAssertionRepository(after_s, alpha_scope).get_as_of(
                snap_assertion_id,
                known_at=datetime.now(tz=_UTC) + timedelta(days=2),
            )
        assert after_read is not None
        assert after_read.as_of.state == "Accepted"
        assert set(after_read.evidence_by_id) == {concurrent_ev_id}

        # 3b. History ID-only evidence check on live PG restricted role avoids payload materialization.
        with sf_reader() as hist_s:
            hist_pg = ScopedAssertionRepository(hist_s, alpha_scope).get_as_of(
                snap_assertion_id,
                known_at=datetime.now(tz=_UTC) + timedelta(days=2),
                include_evidence_payloads=False,
            )
            assert hist_pg is not None
            assert hist_pg.as_of.state == "Accepted"
            assert hist_pg.evidence_by_id == {}
            assert len(hist_pg.as_of.evidence_links) == 1

        # 3c. Existing caller-owned READ COMMITTED transaction (prior SELECT autobegin) MUST be rejected explicitly.
        with sf_reader() as rc_s:
            rc_s.execute(text("SELECT 1")).scalar_one()
            assert rc_s.in_transaction()
            assert (
                str(rc_s.execute(text("SHOW transaction_isolation")).scalar_one()).strip().lower() == "read committed"
            )
            with pytest.raises(ResourceAuthorityIntegrityError):
                ScopedAssertionRepository(rc_s, alpha_scope).get_as_of(
                    snap_assertion_id,
                    known_at=datetime.now(tz=_UTC) + timedelta(days=2),
                )
            rc_s.rollback()

        # 3d. Correctly isolated caller-owned REPEATABLE READ and SERIALIZABLE transactions succeed without committing caller work.
        for iso_level in ("REPEATABLE READ", "SERIALIZABLE"):
            outer_pg_asset = f"PG_ISO_{iso_level[0]}_{uuid4().hex[:6]}"
            with sf_reader() as iso_s:
                iso_s.connection(execution_options={"isolation_level": iso_level})
                iso_s.add(_make_outer_asset(outer_pg_asset))
                iso_s.flush()
                assert iso_s.in_transaction()
                iso_read = ScopedAssertionRepository(iso_s, alpha_scope).get_as_of(
                    snap_assertion_id,
                    known_at=datetime.now(tz=_UTC) + timedelta(days=2),
                )
                assert iso_read is not None and iso_read.as_of.state == "Accepted"
                iso_s.rollback()
            with sf_reader() as verify_s:
                assert verify_s.get(AssetORM, outer_pg_asset) is None

        # 4. Link an UNRESOLVED evidence row to snap_assertion_id; owner read fails closed in both full and history modes.
        unbound_pg_ev = str(uuid4())
        with sf_writer() as raw_s:
            RelationshipAssertionRepository(raw_s).register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=snap_assertion_id,
                    evidence=_evidence(unbound_pg_ev, digest=_SHA_B, source_ref="s3://secret/pg-unbound.pdf"),
                    polarity="supporting",
                    ctx=_ctx("alpha-proposer", "proposer"),
                )
            )
            raw_s.commit()

        for include_payloads in (True, False):
            with sf_reader() as err_s:
                with pytest.raises(ResourceAuthorityIntegrityError) as exc_info:
                    ScopedAssertionRepository(err_s, alpha_scope).get_as_of(
                        snap_assertion_id,
                        known_at=datetime.now(tz=_UTC) + timedelta(days=2),
                        include_evidence_payloads=include_payloads,
                    )
                assert unbound_pg_ev not in str(exc_info.value)
                assert "secret" not in str(exc_info.value)
    finally:
        eng_reader.dispose()
        eng_writer.dispose()


def _verify_pg_c5_ingestion_and_outbox_qualification(
    pg: _PgClusterContext,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Prove Stage C5 V1/V2 ingestion, concurrency, savepoint rollback, and outbox recovery on real PostgreSQL."""
    from src.ingestion.entity_resolver import CanonicalEntity, DeterministicEntityResolver
    from src.ingestion.outbox_emitter import derive_deterministic_assertion_id as derive_outbox_assertion_id
    from src.ingestion.pipeline import (
        IngestionAirlockPipeline,
        build_proposer_authority_context,
    )
    from src.ingestion.staging_models import AirlockConflictError, AirlockStagingCreate, AirlockStagingItem
    from src.ingestion.staging_repository import AirlockStagingRepository

    alpha_scope = _tenant_scope("tenant-alpha", "alpha-proposer", "pg-c5-ingest")
    beta_scope = _tenant_scope("tenant-beta", "beta-proposer", "pg-c5-ingest")
    resolver = DeterministicEntityResolver(
        [
            CanonicalEntity("AAPL_BOND_2030", "AAPL_BOND_2030", "Apple Bond 2030", "Bond"),
            CanonicalEntity("AAPL", "AAPL", "Apple Inc.", "Equity"),
        ]
    )
    raw_pkt = (
        b'{"subject":"AAPL_BOND_2030","object":"AAPL","predicate":"bond_issuer",'
        b'"effective_from":"2026-12-12T00:00:00Z","proposition":"PG C5 cross-tenant test"}'
    )

    # 1. Cross-tenant same-payload V2 direct ingestion under restricted PostgreSQL role.
    with pg.session_factory() as s:
        out_a = IngestionAirlockPipeline(entity_resolver=resolver, tenant_id=_TENANT_ALPHA).ingest_raw_packet(
            raw_pkt,
            source_id="pg_c5_feed",
            transport="rest_batch",
            proposer_ctx=build_proposer_authority_context("alpha-proposer"),
            session=s,
            authority_scope=alpha_scope,
        )
        out_b = IngestionAirlockPipeline(entity_resolver=resolver, tenant_id=_TENANT_BETA).ingest_raw_packet(
            raw_pkt,
            source_id="pg_c5_feed",
            transport="rest_batch",
            proposer_ctx=build_proposer_authority_context("beta-proposer"),
            session=s,
            authority_scope=beta_scope,
        )
        s.commit()
    assert out_a.outcome == "proposed" and out_b.outcome == "proposed"
    assert out_a.assertion_id != out_b.assertion_id
    assert out_a.evidence_id != out_b.evidence_id

    # 2. Historical V1 authorized reuse vs unresolved/foreign collision on real PostgreSQL.
    v1_aid = str(uuid4())
    v1_eid = str(uuid4())
    v1_unres_aid = str(uuid4())
    with pg.session_factory() as s:
        ScopedAssertionRepository(s, alpha_scope).propose(
            _proposal(v1_aid, proposition="PG V1 Authorized"),
            _ctx("alpha-proposer", "proposer"),
        )
        ScopedAssertionRepository(s, alpha_scope).register_evidence(
            RegisterEvidenceRequest(
                assertion_id=v1_aid,
                evidence=_evidence(v1_eid, digest=_SHA_A, source_ref="s3://pg-v1/auth.pdf"),
                polarity="supporting",
                ctx=_ctx("alpha-proposer", "proposer"),
            )
        )
        RelationshipAssertionRepository(s).propose(
            _proposal(v1_unres_aid, proposition="PG V1 Unresolved"),
            _ctx("alpha-proposer", "proposer"),
        )
        s.commit()

    with pg.session_factory() as s:
        before_v1 = _ten_table_snapshot(s)
        ra, _rev, re_rec, _rl = ScopedAssertionRepository(s, alpha_scope).propose_with_evidence(
            ScopedIngestProposalRequest(
                proposal=_proposal(str(uuid4()), proposition="PG V1 Authorized"),
                ctx=_ctx("alpha-proposer", "proposer"),
                evidence=_evidence(str(uuid4()), digest=_SHA_A, source_ref="s3://pg-v1/auth.pdf"),
                polarity="supporting",
                legacy_assertion_id=v1_aid,
                legacy_evidence_id=v1_eid,
            )
        )
        s.commit()
        assert ra.assertion_id == v1_aid
        assert re_rec is not None and re_rec.evidence_id == v1_eid
        assert _ten_table_snapshot(s) == before_v1

        with pytest.raises(ResourceAuthorityConflictError):
            ScopedAssertionRepository(s, alpha_scope).propose_with_evidence(
                ScopedIngestProposalRequest(
                    proposal=_proposal(str(uuid4()), proposition="PG V1 Unresolved"),
                    ctx=_ctx("alpha-proposer", "proposer"),
                    evidence=_evidence(str(uuid4()), digest=_SHA_B, source_ref="s3://pg-v1/unres.pdf"),
                    polarity="supporting",
                    legacy_assertion_id=v1_unres_aid,
                )
            )
        s.rollback()
        assert _ten_table_snapshot(s) == before_v1

    # 3. Late evidence-registration failure rolls back entire savepoint on real PostgreSQL while outer sentinel commits.
    with pg.session_factory() as s:
        before_late = _ten_table_snapshot(s)
    with monkeypatch.context() as m_ctx:
        m_ctx.setattr(
            RelationshipAssertionRepository,
            "_execute_register_evidence",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("pg simulated late evidence failure")),
        )
        with pg.session_factory() as s:
            s.add(_make_outer_asset("PG_C5_LATE_SENTINEL"))
            s.flush()
            with pytest.raises(RuntimeError, match="pg simulated late evidence failure"):
                ScopedAssertionRepository(s, alpha_scope).propose_with_evidence(
                    ScopedIngestProposalRequest(
                        proposal=_proposal(str(uuid4()), proposition="PG Late Rollback"),
                        ctx=_ctx("alpha-proposer", "proposer"),
                        evidence=_evidence(str(uuid4())),
                        polarity="supporting",
                    )
                )
            s.commit()
    with pg.session_factory() as s:
        assert _ten_table_snapshot(s) == before_late
        assert s.get(AssetORM, "PG_C5_LATE_SENTINEL") is not None

    # 4. Concurrent V2 propose_with_evidence insert race on two real PostgreSQL connections.
    race_v2_aid = str(uuid4())
    race_v2_eid = str(uuid4())
    with pg.session_factory() as s:
        before_c5_race = _ten_table_snapshot(s)
    r_hold, r_cont, r_err = _run_pg_synchronized_race(
        pg,
        label="c5-v2-ingest",
        holder_action=lambda s: ScopedAssertionRepository(s, alpha_scope).propose_with_evidence(
            ScopedIngestProposalRequest(
                proposal=_proposal(race_v2_aid, proposition="PG C5 Concurrent V2"),
                ctx=_ctx("alpha-proposer", "proposer"),
                evidence=_evidence(race_v2_eid, digest=_SHA_A, source_ref="s3://pg-c5/race.pdf"),
                polarity="supporting",
            )
        ),
        contender_action=lambda s: ScopedAssertionRepository(s, alpha_scope).propose_with_evidence(
            ScopedIngestProposalRequest(
                proposal=_proposal(race_v2_aid, proposition="PG C5 Concurrent V2"),
                ctx=_ctx("alpha-proposer", "proposer"),
                evidence=_evidence(race_v2_eid, digest=_SHA_A, source_ref="s3://pg-c5/race.pdf"),
                polarity="supporting",
            )
        ),
    )
    assert r_err is None
    assert r_hold is not None and r_cont is not None
    with pg.session_factory() as s:
        _assert_pg_ten_table_delta(
            before_c5_race,
            _ten_table_snapshot(s),
            {
                "relationship_assertions": 1,
                "relationship_assertion_events": 1,
                "relationship_evidence": 1,
                "relationship_assertion_evidence": 1,
                "assertion_resource_authority": 1,
                "evidence_resource_authority": 1,
            },
        )

    # 5. Outbox emit, crash recovery (idempotent_ack), unresolved collision, already_emitted preservation,
    #    and PostgreSQL REPEATABLE READ concurrent-insert conflict rollback & retry without premature ack.
    from src.ingestion.staging_repository import StagingTenantBinding

    alpha_staging_binding = StagingTenantBinding(alpha_scope)
    alpha_reviewer_binding = StagingTenantBinding(_tenant_scope("tenant-alpha", "alpha-reviewer"))
    staging_engine = create_engine(f"sqlite:///{(tmp_path / 'pg_c5_staging.db').as_posix()}")
    staging_repo = AirlockStagingRepository(staging_engine)
    staging_repo.ensure_sqlite_schema()
    try:

        def _outbox_proposal(item: AirlockStagingItem, aid: str) -> AssertionProposal:
            return _proposal(aid, proposition=f"PG outbox {item.delivery_key}")

        # 5a. Normal emit + crash-before-ack recovery (idempotent_ack) + already_emitted mismatch preservation.
        dk_crash = "pg-outbox-crash-1"
        staged_crash = staging_repo.stage_item(
            AirlockStagingCreate(
                tenant_id=_TENANT_ALPHA,
                delivery_key=dk_crash,
                raw_packet_sha256=_SHA_A,
                source_id="pg_outbox",
                actor_id="alpha-proposer",
                payload_metadata={},
            ),
            tenant_binding=alpha_staging_binding,
        )
        staging_repo.approve_for_emission(
            tenant_id=alpha_reviewer_binding,
            staging_id=staged_crash.staging_id,
            reviewer_ctx=_ctx("alpha-reviewer", "acceptor"),
            rationale="approved for pg outbox recovery",
        )
        with pg.session_factory() as gs, pytest.raises(RuntimeError, match="pg simulated crash before ack"):
            staging_repo.emit_approved_to_grac_with_outcome(
                tenant_id=alpha_staging_binding,
                delivery_key=dk_crash,
                proposal_builder=_outbox_proposal,
                proposer_ctx=_ctx("alpha-proposer", "proposer"),
                graph_repo=ScopedAssertionRepository(gs, alpha_scope),
                commit_graph=gs.commit,
                on_graph_committed=lambda _aid: (_ for _ in ()).throw(RuntimeError("pg simulated crash before ack")),
            )
        mid = staging_repo.get_by_delivery_key(tenant_id=alpha_staging_binding, delivery_key=dk_crash)
        assert mid is not None and mid.state == "APPROVED_PENDING_EMIT"

        with pg.session_factory() as gs:
            emitted, _a, _e, act = staging_repo.emit_approved_to_grac_with_outcome(
                tenant_id=alpha_staging_binding,
                delivery_key=dk_crash,
                proposal_builder=_outbox_proposal,
                proposer_ctx=_ctx("alpha-proposer", "proposer"),
                graph_repo=ScopedAssertionRepository(gs, alpha_scope),
                commit_graph=gs.commit,
            )
        assert act == "idempotent_ack"
        assert emitted.state == "EMITTED"

        # already_emitted mismatch must preserve EMITTED unchanged.
        with pg.session_factory() as gs, pytest.raises(AirlockConflictError):
            staging_repo.emit_approved_to_grac_with_outcome(
                tenant_id=alpha_staging_binding,
                delivery_key=dk_crash,
                proposal_builder=lambda _item, aid: _proposal(aid, proposition="tampered replay"),
                proposer_ctx=_ctx("alpha-proposer", "proposer"),
                graph_repo=ScopedAssertionRepository(gs, alpha_scope),
                commit_graph=gs.commit,
            )
        still_emitted = staging_repo.get_by_delivery_key(tenant_id=alpha_staging_binding, delivery_key=dk_crash)
        assert still_emitted == emitted

        # 5b. Unresolved graph collision preserves APPROVED_PENDING_EMIT.
        dk_unres = "pg-outbox-unres-1"
        unres_target_id = derive_outbox_assertion_id(_TENANT_ALPHA, dk_unres)
        with pg.session_factory() as gs:
            RelationshipAssertionRepository(gs).propose(
                _proposal(unres_target_id, proposition=f"PG outbox {dk_unres}"),
                _ctx("alpha-proposer", "proposer"),
            )
            gs.commit()
        staged_unres = staging_repo.stage_item(
            AirlockStagingCreate(
                tenant_id=_TENANT_ALPHA,
                delivery_key=dk_unres,
                raw_packet_sha256=_SHA_B,
                source_id="pg_outbox",
                actor_id="alpha-proposer",
                payload_metadata={},
            ),
            tenant_binding=alpha_staging_binding,
        )
        staging_repo.approve_for_emission(
            tenant_id=alpha_reviewer_binding,
            staging_id=staged_unres.staging_id,
            reviewer_ctx=_ctx("alpha-reviewer", "acceptor"),
            rationale="approved before unresolved check",
        )
        with pg.session_factory() as gs, pytest.raises(AirlockConflictError):
            staging_repo.emit_approved_to_grac_with_outcome(
                tenant_id=alpha_staging_binding,
                delivery_key=dk_unres,
                proposal_builder=_outbox_proposal,
                proposer_ctx=_ctx("alpha-proposer", "proposer"),
                graph_repo=ScopedAssertionRepository(gs, alpha_scope),
                commit_graph=gs.commit,
            )
        unres_item = staging_repo.get_by_delivery_key(tenant_id=alpha_staging_binding, delivery_key=dk_unres)
        assert unres_item is not None and unres_item.state == "APPROVED_PENDING_EMIT"

        # 5c. Real PostgreSQL REPEATABLE READ concurrent-insert conflict -> rollback, no premature ack, retry recovers!
        dk_rr = "pg-outbox-rr-race-1"
        staged_rr = staging_repo.stage_item(
            AirlockStagingCreate(
                tenant_id=_TENANT_ALPHA,
                delivery_key=dk_rr,
                raw_packet_sha256=_SHA_A,
                source_id="pg_outbox",
                actor_id="alpha-proposer",
                payload_metadata={},
            ),
            tenant_binding=alpha_staging_binding,
        )
        staging_repo.approve_for_emission(
            tenant_id=alpha_reviewer_binding,
            staging_id=staged_rr.staging_id,
            reviewer_ctx=_ctx("alpha-reviewer", "acceptor"),
            rationale="approved for pg repeatable read conflict proof",
        )

        def _inject_concurrent_commit_before_propose(item: AirlockStagingItem, aid: str) -> AssertionProposal:
            """Commit the exact authorized assertion on a second connection after REPEATABLE READ snapshot begins."""
            err: list[BaseException] = []

            def _other_worker() -> None:
                try:
                    assert _ACTIVE_T4_REGISTRY is not None
                    with (
                        bind_tenant_identity_authority(_ACTIVE_T4_REGISTRY.harness.config()),
                        pg.session_factory() as other_s,
                    ):
                        ScopedAssertionRepository(other_s, alpha_scope).propose(
                            _proposal(aid, proposition=f"PG outbox {item.delivery_key}"),
                            _ctx("alpha-proposer", "proposer"),
                        )
                        other_s.commit()
                except BaseException as exc:  # noqa: BLE001
                    err.append(exc)

            worker = Thread(target=_other_worker)
            worker.start()
            worker.join(timeout=15)
            if err:
                raise err[0]
            return _proposal(aid, proposition=f"PG outbox {item.delivery_key}")

        with pg.session_factory() as gs:
            with pytest.raises(ValidationError, match="violated persistence integrity constraints") as rr_exc:
                staging_repo.emit_approved_to_grac_with_outcome(
                    tenant_id=alpha_staging_binding,
                    delivery_key=dk_rr,
                    proposal_builder=_inject_concurrent_commit_before_propose,
                    proposer_ctx=_ctx("alpha-proposer", "proposer"),
                    graph_repo=ScopedAssertionRepository(gs, alpha_scope),
                    commit_graph=gs.commit,
                )
            assert isinstance(rr_exc.value.__cause__, IntegrityError)
            gs.rollback()
        rr_after_conflict = staging_repo.get_by_delivery_key(tenant_id=alpha_staging_binding, delivery_key=dk_rr)
        assert rr_after_conflict is not None and rr_after_conflict.state == "APPROVED_PENDING_EMIT"

        # Fresh retry observes the committed authorized assertion and completes idempotent_ack cleanly.
        with pg.session_factory() as gs:
            rr_emitted, _a, _e, rr_act = staging_repo.emit_approved_to_grac_with_outcome(
                tenant_id=alpha_staging_binding,
                delivery_key=dk_rr,
                proposal_builder=_outbox_proposal,
                proposer_ctx=_ctx("alpha-proposer", "proposer"),
                graph_repo=ScopedAssertionRepository(gs, alpha_scope),
                commit_graph=gs.commit,
            )
        assert rr_act == "idempotent_ack"
        assert rr_emitted.state == "EMITTED"
    finally:
        staging_engine.dispose()


def test_scoped_repository_postgresql_restricted_runtime_qualification(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Qualify ScopedAssertionRepository on attested disposable PG 15/16 via restricted fardb_login_graph login."""
    base_url = _disposable_postgres_url()
    if base_url is None:
        pytest.skip("PostgreSQL disposable cluster URL not configured")
    assert base_url is not None

    import psycopg2
    from psycopg2 import sql

    from scripts.postgresql_ledger import PlannedTarget, apply_profile_to_database, load_and_validate_manifest
    from src.data.database import RUNTIME_CAPABILITY_ROLES, verify_database_schema, verify_runtime_database_authority
    from tests.integration.postgresql_disposable_cluster import (
        ContainerCliRunner,
        connect_owned_attested,
        execute_capability_bootstrap,
        owned_role_oid,
        record_created_role,
    )

    manifest = load_and_validate_manifest()
    db_name = f"c3_scoped_{uuid4().hex[:12]}"
    login_name = "fardb_login_graph"
    password = f"c3-{uuid4().hex}"
    target_url = _replace_db_name(base_url, db_name)
    runtime_url = _runtime_login_url(target_url, login_name, password)

    db_created = False
    role_created = False
    runtime_engine = None
    test_failed = False
    try:
        admin_conn = connect_owned_attested(base_url)
        admin_conn.autocommit = True
        try:
            with admin_conn.cursor() as cur:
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
                for (role_name,) in cur.fetchall():
                    if role_name not in preexisting:
                        record_created_role(admin_conn, role_name, canonical_test_role=True)
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
                db_created = True
                cur.execute(
                    sql.SQL(
                        "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION PASSWORD %s"
                    ).format(sql.Identifier(login_name)),
                    (password,),
                )
                role_created = True
                record_created_role(admin_conn, login_name, canonical_test_role=True)
                cur.execute(
                    sql.SQL("GRANT {} TO {}").format(
                        sql.Identifier(RUNTIME_CAPABILITY_ROLES["graph"]),
                        sql.Identifier(login_name),
                    )
                )
        finally:
            admin_conn.close()

        target = PlannedTarget(
            logical_targets=("graph",),
            profile="graph",
            lineage="fresh-v1",
            execution_class="loopback",
            fingerprint="0" * 64,
            database_url=target_url,
        )
        with ContainerCliRunner(target_url) as runner:
            apply_profile_to_database(target, manifest, runner=runner)

        runtime_engine = create_engine(runtime_url, future=True, connect_args=_PG_CONNECT_ARGS)
        verify_database_schema(runtime_engine, required_capabilities={"graph"})
        verify_runtime_database_authority(runtime_engine, required_capabilities={"graph"})
        sf = create_session_factory(runtime_engine)
        pg = _PgClusterContext(target_url=target_url, runtime_url=runtime_url, session_factory=sf)

        # 1. Fresh-session outer rollback verified across ALL 10 tables.
        with sf() as init_session:
            empty_snap = _ten_table_snapshot(init_session)
        with sf() as s:
            assert s.execute(text("SELECT 1")).scalar_one() == 1
            ScopedAssertionRepository(s, _tenant_scope("tenant-alpha", "alpha-proposer")).propose(
                _proposal(str(uuid4())), _ctx("alpha-proposer", "proposer")
            )
            s.rollback()
        with sf() as check_session:
            assert _ten_table_snapshot(check_session) == empty_snap

        # 2. Genuine PG propose races: foreign, same-scope (matching event_id), and unresolved raw.
        race_foreign_id, race_same_id, race_unresolved_id = _verify_pg_propose_races(pg)

        # Seed beta + shared accepted assertions and accept alpha assertion for downstream tests.
        beta_id, shared_pred = str(uuid4()), str(uuid4())
        with sf() as s:
            ScopedAssertionRepository(s, _tenant_scope("tenant-beta", "beta-proposer")).propose(
                _proposal(beta_id), _ctx("beta-proposer", "proposer")
            )
            ScopedAssertionRepository(s, _tenant_scope("tenant-alpha", "alpha-reviewer")).transition(
                _accept_request(race_foreign_id, "alpha-reviewer")
            )
            ScopedAssertionRepository(s, _shared_scope("platform-proposer")).propose(
                _proposal(shared_pred), _ctx("platform-proposer", "proposer")
            )
            ScopedAssertionRepository(s, _shared_scope("platform-reviewer")).transition(
                _accept_request(shared_pred, "platform-reviewer", rationale="accept shared")
            )
            s.commit()

        # 3. Tessl availability proof: blocked holder does NOT delay denied requests.
        _verify_pg_blocked_holder_preflight(pg, alpha_id=race_foreign_id, unresolved_id=race_unresolved_id)

        # 4. Genuine PG register_evidence races: foreign, same-scope reuse, and unresolved raw.
        ev_foreign, ev_same, _ev_unresolved = _verify_pg_evidence_races(
            pg,
            alpha_id_1=race_foreign_id,
            alpha_id_2=race_same_id,
            beta_id=beta_id,
            unresolved_id=race_unresolved_id,
        )

        # 5. Late proposal, binding, evidence-link, and supersession failure rollbacks (complete 10-table checks).
        _run_late_failure_rollback_matrix(sf, monkeypatch, accepted_assertion_id=race_foreign_id, prefix="PG_OUT")

        # 6. Genuine PG concurrent successor insertion races (reuse_existing=False): foreign, raw, and same-scope.
        succ_foreign, _succ_raw, succ_same = _verify_pg_concurrent_successor_races(
            pg, alpha_accepted_id=race_foreign_id
        )

        # 7. Authorized private & shared supersessions inheriting predecessor ownership.
        alpha_succ, shared_succ = str(uuid4()), str(uuid4())
        with sf() as s:
            ScopedAssertionRepository(s, _tenant_scope("tenant-alpha", "alpha-reviewer")).supersede_atomic(
                _supersede_request(
                    race_foreign_id,
                    alpha_succ,
                    proposer="alpha-proposer",
                    reviewer="alpha-reviewer",
                    proposition="Alpha Successor",
                ),
                proposal_authority=_tenant_scope("tenant-alpha", "alpha-proposer"),
            )
            ScopedAssertionRepository(s, _shared_scope("platform-reviewer")).supersede_atomic(
                _supersede_request(
                    shared_pred,
                    shared_succ,
                    proposer="platform-proposer",
                    reviewer="platform-reviewer",
                    proposition="Shared Successor",
                ),
                proposal_authority=_shared_scope("platform-proposer"),
            )
            s.commit()

        # 8. Final committed 10-table readback through restricted runtime role.
        with sf() as verify_session:
            snap = _ten_table_snapshot(verify_session)
            assertion_bindings = {row[0]: (row[1], row[2]) for row in snap["assertion_resource_authority"]}
            assert assertion_bindings[race_foreign_id] == ("tenant_private", _TENANT_ALPHA)
            assert assertion_bindings[race_same_id] == ("tenant_private", _TENANT_ALPHA)
            assert assertion_bindings[beta_id] == ("tenant_private", _TENANT_BETA)
            assert assertion_bindings[succ_foreign] == ("tenant_private", _TENANT_BETA)
            assert assertion_bindings[succ_same] == ("tenant_private", _TENANT_ALPHA)
            assert assertion_bindings[alpha_succ] == ("tenant_private", _TENANT_ALPHA)
            assert assertion_bindings[shared_pred] == ("shared", None)
            assert assertion_bindings[shared_succ] == ("shared", None)
            assert race_unresolved_id not in assertion_bindings

            evidence_bindings = {row[0]: (row[1], row[2]) for row in snap["evidence_resource_authority"]}
            assert evidence_bindings == {
                ev_foreign: ("tenant_private", _TENANT_ALPHA),
                ev_same: ("tenant_private", _TENANT_ALPHA),
            }
            ev_same_links = {row[1] for row in snap["relationship_assertion_evidence"] if row[2] == ev_same}
            assert ev_same_links == {race_foreign_id, race_same_id}

        # 9. Stage C4 restricted-runtime scoped reads + real PostgreSQL REPEATABLE READ snapshot proof.
        _verify_pg_scoped_reads_and_repeatable_read_snapshot(
            pg,
            monkeypatch,
            alpha_id=race_foreign_id,
            alpha_succ_id=alpha_succ,
            beta_id=beta_id,
            shared_id=shared_pred,
            shared_succ_id=shared_succ,
            unresolved_id=race_unresolved_id,
            expected_alpha_evidence={ev_foreign, ev_same},
        )

        # 10. Stage C5 restricted-runtime direct ingestion, V1/V2 historical safety, savepoint rollback & outbox proofs.
        _verify_pg_c5_ingestion_and_outbox_qualification(pg, monkeypatch, tmp_path)
    except Exception:
        test_failed = True
        raise
    finally:
        cleanup_errors: list[str] = []
        if runtime_engine is not None:
            runtime_engine.dispose()
        if db_created or role_created:
            drop_conn = None
            try:
                drop_conn = connect_owned_attested(base_url)
                drop_conn.autocommit = True
                if db_created:
                    try:
                        with drop_conn.cursor() as cur:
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
                            else:
                                cleanup_errors.append(
                                    f"timed out waiting for backends on disposable database {db_name} to exit"
                                )
                            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))
                    except psycopg2.Error as exc:
                        cleanup_errors.append(f"failed dropping disposable database {db_name}: {exc}")
                if role_created:
                    try:
                        if owned_role_oid(login_name) is not None:
                            with drop_conn.cursor() as cur:
                                cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(login_name)))
                    except (psycopg2.Error, RuntimeError) as exc:
                        cleanup_errors.append(f"failed dropping owned runtime login {login_name}: {exc}")
            except Exception as exc:  # noqa: BLE001
                cleanup_errors.append(f"cleanup connection failed: {exc}")
            finally:
                if drop_conn is not None:
                    drop_conn.close()
        if cleanup_errors and not test_failed:
            raise RuntimeError("PostgreSQL disposable cleanup failed: " + "; ".join(cleanup_errors))
