"""Stage C3 qualification tests for ScopedAssertionRepository (SQLite + PostgreSQL 15/16).

Verifies:
- ResourceAuthorityScope validation and absence of get_as_of() before Stage C4.
- SQLite enclosing outer transaction semantics before first savepoint and outer-work retention.
- 10-table durable state snapshots (7 GRAC + asset_relationships + 2 C2 authority registries).
- Ordinary and concurrent race-winner authorization (propose, register_evidence, supersede_atomic).
- Pre-state-inspection authorization, sanitized integrity errors, and supersession ownership inheritance.
- Strengthened AST architecture guard preventing raw repository or direct ORM writes in command handlers.
- Attested disposable PostgreSQL 15/16 contention, race-winner rechecks, rollbacks, and 10-table readback
  using actual restricted runtime logins (fardb_login_graph) over ledger-built databases.
"""

from __future__ import annotations

import ast
import os
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Lock, Thread
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from src.data.database import create_engine_from_url, create_session_factory, init_db
from src.data.db_models import AssetORM
from src.data.relationship_assertion_db_models import GRAC_TABLE_NAMES, RelationshipAssertionORM
from src.data.relationship_assertion_repository import (
    RegisterEvidenceRequest,
    RelationshipAssertionRepository,
    RepositoryTransitionRequest,
    SupersedeAtomicRequest,
)
from src.data.resource_authority import (
    ResourceAccessDeniedError,
    ResourceAuthorityConflictError,
    ResourceAuthorityScope,
    normalize_canonical_tenant_id,
)
from src.data.resource_authority_db_models import (
    RESOURCE_AUTHORITY_TABLE_NAMES,
    AssertionResourceAuthorityORM,
    EvidenceResourceAuthorityORM,
)
from src.data.scoped_assertion_repository import ScopedAssertionRepository
from src.governance.relationship_assertion import (
    AssertionProposal,
    AuthorityContext,
    ConcurrencyConflict,
    EvidenceRecord,
    ValidationError,
)

pytestmark = pytest.mark.integration

_UTC = timezone.utc
_NOW = datetime(2026, 12, 17, 10, 0, 0, tzinfo=_UTC)
_SHA_A = "a" * 64
_SHA_B = "b" * 64
_TEN_TABLES: tuple[str, ...] = (*GRAC_TABLE_NAMES, "asset_relationships", *RESOURCE_AUTHORITY_TABLE_NAMES)
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _ten_table_snapshot(session: Session) -> dict[str, list[tuple[object, ...]]]:
    """Capture complete durable rows across all 7 GRAC tables, asset_relationships, and both C2 registries."""
    metadata = RelationshipAssertionORM.metadata
    snapshot: dict[str, list[tuple[object, ...]]] = {}
    for table_name in _TEN_TABLES:
        table = metadata.tables[table_name]
        pk_cols = list(table.primary_key.columns)
        snapshot[table_name] = [tuple(row) for row in session.execute(select(table).order_by(*pk_cols)).all()]
    return snapshot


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


def _tenant_scope(tenant_id: str, principal_id: str, tag: str = "test") -> ResourceAuthorityScope:
    """Mint a tenant-private ResourceAuthorityScope for repository tests."""
    return ResourceAuthorityScope.for_tenant(
        tenant_id=tenant_id,
        principal_id=principal_id,
        classification_source=f"test:c3:{tag}:{uuid4()}",
    )


def _shared_scope(principal_id: str, tag: str = "shared") -> ResourceAuthorityScope:
    """Mint a platform-shared ResourceAuthorityScope for repository tests."""
    return ResourceAuthorityScope.for_platform_shared(
        principal_id=principal_id,
        classification_source=f"test:c3:{tag}:{uuid4()}",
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
        """Reserved default, malformed tenants, NULs, and invalid class/owner pairings fail closed."""
        for bad_tenant in ("default", "DEFAULT", "", "   ", "bad tenant", "a\x00b", "t" * 65, "١tenant", "-abc"):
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
    def test_scoped_repository_requires_scope_and_omits_get_as_of(sqlite_engine: Engine) -> None:
        """ScopedAssertionRepository rejects None scope and does not expose get_as_of before C4."""
        session_factory = create_session_factory(sqlite_engine)
        with session_factory() as session:
            with pytest.raises(TypeError, match="ResourceAuthorityScope"):
                ScopedAssertionRepository(session, None)  # type: ignore[arg-type]
            repo = ScopedAssertionRepository(session, _tenant_scope("tenant-alpha", "alpha-proposer"))
            assert not hasattr(repo, "get_as_of")


class TestScopedRepositorySQLiteQualification:
    """Qualify SQLite outer-tx rollback, savepoint retention, collisions, evidence, and supersession."""

    @staticmethod
    def test_sqlite_fresh_session_outer_rollback_leaves_zero_rows(sqlite_engine: Engine) -> None:
        """Successful scoped propose on a fresh session (after SELECT, no prior DML) rolls back cleanly."""
        session_factory = create_session_factory(sqlite_engine)
        assertion_id = str(uuid4())
        with session_factory() as session:
            # Execute a read first so SQLite legacy transaction control has NOT issued BEGIN yet.
            assert session.execute(text("SELECT 1")).scalar_one() == 1
            repo = ScopedAssertionRepository(session, _tenant_scope("tenant-alpha", "alpha-proposer"))
            repo.propose(_proposal(assertion_id), _ctx("alpha-proposer", "proposer"))
            session.rollback()

        with session_factory() as verify_session:
            snap = _ten_table_snapshot(verify_session)
            assert snap["relationship_assertions"] == []
            assert snap["relationship_assertion_events"] == []
            assert snap["assertion_resource_authority"] == []

    @staticmethod
    def test_late_evidence_link_failure_rolls_back_evidence_and_binding_retaining_outer_work(
        sqlite_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A late evidence link conflict rolls back newly inserted evidence + binding while preserving outer DML."""
        session_factory = create_session_factory(sqlite_engine)
        assertion_id = str(uuid4())
        ev_id_existing = str(uuid4())
        ev_id_late_fail = str(uuid4())
        alpha_scope = _tenant_scope("tenant-alpha", "alpha-proposer")

        with session_factory() as setup_session:
            repo = ScopedAssertionRepository(setup_session, alpha_scope)
            repo.propose(_proposal(assertion_id), _ctx("alpha-proposer", "proposer"))
            repo.register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=assertion_id,
                    evidence=_evidence(ev_id_existing, digest=_SHA_A),
                    polarity="supporting",
                    ctx=_ctx("alpha-proposer", "proposer"),
                )
            )
            setup_session.commit()

        with session_factory() as session:
            before_snap = _ten_table_snapshot(session)
            # Unrelated outer work that MUST survive a caught scoped command failure.
            session.add(
                AssetORM(
                    id="OUTER_RETAINED",
                    symbol="OUT",
                    name="Outer Asset",
                    asset_class="equity",
                    sector="Tech",
                    price=10.0,
                    currency="USD",
                )
            )
            session.flush()

            repo = ScopedAssertionRepository(session, alpha_scope)
            # Force a late failure AFTER evidence + binding insert: link polarity conflict on existing evidence
            # and FK/constraint failure on a brand-new evidence link via monkeypatched link insert failure.
            with pytest.raises(ValidationError, match="different polarity"):
                repo.register_evidence(
                    RegisterEvidenceRequest(
                        assertion_id=assertion_id,
                        evidence=_evidence(ev_id_existing, digest=_SHA_A),
                        polarity="opposing",
                        ctx=_ctx("alpha-proposer", "proposer"),
                    )
                )

            # Now prove a brand-new evidence row + binding rolls back when _insert_evidence_link fails late.
            def _fail_link_insert(_link: object) -> None:
                raise ConcurrencyConflict("simulated late link conflict")

            monkeypatch.setattr(repo._raw, "_insert_evidence_link", _fail_link_insert)  # noqa: SLF001
            with pytest.raises(ConcurrencyConflict, match="simulated late link conflict"):
                repo.register_evidence(
                    RegisterEvidenceRequest(
                        assertion_id=assertion_id,
                        evidence=_evidence(ev_id_late_fail, digest=_SHA_B),
                        polarity="supporting",
                        ctx=_ctx("alpha-proposer", "proposer"),
                    )
                )
            session.commit()

        with session_factory() as verify_session:
            assert verify_session.get(AssetORM, "OUTER_RETAINED") is not None
            after_snap = _ten_table_snapshot(verify_session)
            assert after_snap == before_snap
            assert verify_session.get(EvidenceResourceAuthorityORM, ev_id_late_fail) is None

    @staticmethod
    def test_ordinary_collisions_authorize_before_equivalence_and_never_disclose_foreign_data(
        sqlite_engine: Engine,
    ) -> None:
        """Foreign, cross-class, and unresolved collisions return ResourceAuthorityConflictError with 10 tables intact."""
        session_factory = create_session_factory(sqlite_engine)
        alpha_id = str(uuid4())
        unresolved_id = str(uuid4())
        alpha_ev_id = str(uuid4())
        unresolved_ev_id = str(uuid4())
        beta_assertion_id = str(uuid4())

        with session_factory() as setup_session:
            alpha_repo = ScopedAssertionRepository(setup_session, _tenant_scope("tenant-alpha", "alpha-proposer"))
            alpha_repo.propose(
                _proposal(alpha_id, proposition="Secret Alpha Proposition"), _ctx("alpha-proposer", "proposer")
            )
            alpha_repo.register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=alpha_id,
                    evidence=_evidence(alpha_ev_id, digest=_SHA_A, source_ref="s3://alpha-secret/doc.pdf"),
                    polarity="supporting",
                    ctx=_ctx("alpha-proposer", "proposer"),
                )
            )
            beta_repo = ScopedAssertionRepository(setup_session, _tenant_scope("tenant-beta", "beta-proposer"))
            beta_repo.propose(_proposal(beta_assertion_id, proposition="Beta Own"), _ctx("beta-proposer", "proposer"))
            # Seed unresolved raw GRAC assertion + evidence (no C2 authority rows).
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

        with session_factory() as session:
            before_snap = _ten_table_snapshot(session)
            beta_repo = ScopedAssertionRepository(session, _tenant_scope("tenant-beta", "beta-proposer"))
            shared_repo = ScopedAssertionRepository(session, _shared_scope("platform-op"))

            # 1. Foreign and unresolved propose collisions (even with DIFFERENT proposition -> never ValidationError!).
            for target_id in (alpha_id, unresolved_id):
                with pytest.raises(ResourceAuthorityConflictError, match="Resource access denied"):
                    beta_repo.propose(
                        _proposal(target_id, proposition="Different Probe"), _ctx("beta-proposer", "proposer")
                    )
                with pytest.raises(ResourceAuthorityConflictError, match="Resource access denied"):
                    shared_repo.propose(
                        _proposal(target_id, proposition="Shared Probe"), _ctx("platform-op", "proposer")
                    )

            # 2. Foreign/unresolved/absent transition with stale sequence=999 -> ResourceAccessDeniedError BEFORE sequence check.
            beta_reviewer = ScopedAssertionRepository(session, _tenant_scope("tenant-beta", "beta-reviewer"))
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

            # 3. Foreign and unresolved evidence reuse collisions (with DIFFERENT metadata -> never metadata error!).
            for foreign_ev_id in (alpha_ev_id, unresolved_ev_id):
                with pytest.raises(ResourceAuthorityConflictError, match="Resource access denied"):
                    beta_repo.register_evidence(
                        RegisterEvidenceRequest(
                            assertion_id=beta_assertion_id,
                            evidence=_evidence(foreign_ev_id, digest="c" * 64, source_ref="s3://probe/diff.pdf"),
                            polarity="supporting",
                            ctx=_ctx("beta-proposer", "proposer"),
                        )
                    )

            # 4. Scoped current_state / max_sequence fail closed on foreign/unresolved/absent.
            for target_id in (alpha_id, unresolved_id, str(uuid4())):
                with pytest.raises(ResourceAccessDeniedError):
                    beta_repo.current_state(target_id)
                with pytest.raises(ResourceAccessDeniedError):
                    beta_repo.max_sequence(target_id)

            assert _ten_table_snapshot(session) == before_snap

    @staticmethod
    def test_supersession_inherits_ownership_and_guards_foreign_successor_collision(sqlite_engine: Engine) -> None:
        """Private & shared supersessions inherit predecessor binding; foreign successor collisions fail closed."""
        session_factory = create_session_factory(sqlite_engine)
        priv_pred = str(uuid4())
        priv_succ = str(uuid4())
        shared_pred = str(uuid4())
        shared_succ = str(uuid4())
        beta_existing = str(uuid4())

        with session_factory() as session:
            # Seed tenant-alpha accepted assertion, tenant-beta assertion, and shared accepted assertion.
            a_prop = _tenant_scope("tenant-alpha", "alpha-proposer")
            a_rev = _tenant_scope("tenant-alpha", "alpha-reviewer")
            ScopedAssertionRepository(session, a_prop).propose(_proposal(priv_pred), _ctx("alpha-proposer", "proposer"))
            ScopedAssertionRepository(session, a_rev).transition(
                RepositoryTransitionRequest(
                    assertion_id=priv_pred,
                    to_state="Accepted",
                    ctx=_ctx("alpha-reviewer", "acceptor"),
                    expected_sequence=1,
                    rationale="accept",
                )
            )
            ScopedAssertionRepository(session, _tenant_scope("tenant-beta", "beta-proposer")).propose(
                _proposal(beta_existing), _ctx("beta-proposer", "proposer")
            )

            p_prop = _shared_scope("platform-proposer")
            p_rev = _shared_scope("platform-reviewer")
            ScopedAssertionRepository(session, p_prop).propose(
                _proposal(shared_pred), _ctx("platform-proposer", "proposer")
            )
            ScopedAssertionRepository(session, p_rev).transition(
                RepositoryTransitionRequest(
                    assertion_id=shared_pred,
                    to_state="Accepted",
                    ctx=_ctx("platform-reviewer", "acceptor"),
                    expected_sequence=1,
                    rationale="accept shared",
                )
            )
            session.commit()

        with session_factory() as session:
            before_collision = _ten_table_snapshot(session)
            a_prop = _tenant_scope("tenant-alpha", "alpha-proposer")
            a_rev = _tenant_scope("tenant-alpha", "alpha-reviewer")
            # Foreign successor ID collision -> ResourceAuthorityConflictError (never "already exists"!).
            with pytest.raises(ResourceAuthorityConflictError, match="Resource access denied"):
                ScopedAssertionRepository(session, a_rev).supersede_atomic(
                    SupersedeAtomicRequest(
                        predecessor_id=priv_pred,
                        successor_proposal=_proposal(beta_existing),
                        proposal_ctx=_ctx("alpha-proposer", "proposer"),
                        determination_ctx=_ctx("alpha-reviewer", "acceptor"),
                        expected_sequence=2,
                        rationale="collide",
                    ),
                    proposal_authority=a_prop,
                )
            assert _ten_table_snapshot(session) == before_collision

            # Private supersession inherits ("tenant_private", "tenant-alpha").
            ScopedAssertionRepository(session, a_rev).supersede_atomic(
                SupersedeAtomicRequest(
                    predecessor_id=priv_pred,
                    successor_proposal=_proposal(priv_succ, proposition="Updated Alpha"),
                    proposal_ctx=_ctx("alpha-proposer", "proposer"),
                    determination_ctx=_ctx("alpha-reviewer", "acceptor"),
                    expected_sequence=2,
                    rationale="update private",
                ),
                proposal_authority=a_prop,
            )

            # Shared supersession inherits ("shared", None) with two distinct platform principals.
            p_prop = _shared_scope("platform-proposer")
            p_rev = _shared_scope("platform-reviewer")
            ScopedAssertionRepository(session, p_rev).supersede_atomic(
                SupersedeAtomicRequest(
                    predecessor_id=shared_pred,
                    successor_proposal=_proposal(shared_succ, proposition="Updated Shared"),
                    proposal_ctx=_ctx("platform-proposer", "proposer"),
                    determination_ctx=_ctx("platform-reviewer", "acceptor"),
                    expected_sequence=2,
                    rationale="update shared",
                ),
                proposal_authority=p_prop,
            )
            session.commit()

        with session_factory() as verify_session:
            priv_binding = verify_session.get(AssertionResourceAuthorityORM, priv_succ)
            assert priv_binding is not None
            assert (priv_binding.resource_class, priv_binding.owner_tenant_id, priv_binding.classified_by) == (
                "tenant_private",
                "tenant-alpha",
                "alpha-proposer",
            )
            shared_binding = verify_session.get(AssertionResourceAuthorityORM, shared_succ)
            assert shared_binding is not None
            assert (shared_binding.resource_class, shared_binding.owner_tenant_id, shared_binding.classified_by) == (
                "shared",
                None,
                "platform-proposer",
            )


class TestCommandRouterArchitectureGuard:
    """Strengthened AST guard forbidding raw repository or direct ORM writes in assertion command routes."""

    @staticmethod
    def test_assertion_command_handlers_only_use_scoped_repository() -> None:
        """Command handlers in api/routers/assertions.py cannot use raw repo, aliases, or direct ORM writes."""
        router_path = _REPO_ROOT / "api" / "routers" / "assertions.py"
        tree = ast.parse(router_path.read_text(encoding="utf-8"))

        # Track any aliased imports of RelationshipAssertionRepository or GRAC/authority ORM classes.
        forbidden_raw_symbols = {
            "RelationshipAssertionRepository",
            "RelationshipAssertionORM",
            "RelationshipAssertionEventORM",
            "RelationshipEvidenceORM",
            "RelationshipAssertionEvidenceORM",
            "AssertionResourceAuthorityORM",
            "EvidenceResourceAuthorityORM",
        }
        aliased_forbidden: set[str] = set(forbidden_raw_symbols)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in forbidden_raw_symbols:
                        aliased_forbidden.add(alias.asname or alias.name)

        command_handlers = {"create_assertion", "decide_assertion", "supersede_assertion"}
        found_handlers: set[str] = set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in command_handlers:
                found_handlers.add(node.name)
                used_scoped = False
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call):
                        callee = sub.func
                        if isinstance(callee, ast.Name):
                            assert (
                                callee.id not in aliased_forbidden
                            ), f"Command handler {node.name} must not call {callee.id}"
                            if callee.id == "ScopedAssertionRepository":
                                used_scoped = True
                        elif isinstance(callee, ast.Attribute) and callee.attr in {"add", "add_all", "execute"}:
                            pytest.fail(f"Command handler {node.name} must not execute direct session.{callee.attr}()")
                    elif isinstance(sub, ast.Name) and sub.id in aliased_forbidden:
                        pytest.fail(f"Command handler {node.name} must not reference raw symbol {sub.id}")
                assert used_scoped, f"Command handler {node.name} must construct ScopedAssertionRepository"

        assert found_handlers == command_handlers


def _disposable_postgres_url() -> str | None:
    """Return attested disposable PostgreSQL URL when running inside the disposable cluster harness."""
    if os.environ.get("FARDB_EPHEMERAL_POSTGRES_LEDGER_TESTS") != "1":
        return None
    val = (os.environ.get("FARDB_EPHEMERAL_POSTGRES_URL") or "").strip()
    if not val:
        pytest.fail("FARDB_EPHEMERAL_POSTGRES_URL is required when FARDB_EPHEMERAL_POSTGRES_LEDGER_TESTS=1")
    from dataclasses import replace
    from urllib.parse import parse_qsl, urlencode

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


def _run_pg_contended_propose_race(
    runtime_url: str,
    target_url: str,
    *,
    assertion_id: str,
    holder_scope: ResourceAuthorityScope,
    holder_proposal: AssertionProposal,
    contender_scope: ResourceAuthorityScope,
    contender_proposal: AssertionProposal,
    expect_conflict: bool,
) -> None:
    """Prove genuine PG lock contention on overlapping ScopedAssertionRepository.propose() calls."""
    connect_args = {"connect_timeout": 5, "options": "-c statement_timeout=15000 -c lock_timeout=10000"}
    eng_a = create_engine(runtime_url, future=True, connect_args=connect_args)
    eng_b = create_engine(runtime_url, future=True, connect_args=connect_args)
    sf_a = create_session_factory(eng_a)
    sf_b = create_session_factory(eng_b)

    contender_ready = Event()
    state_lock = Lock()
    worker_state: dict[str, object] = {"pid": None, "raw_conn": None, "result": None, "error": None}

    def _contender() -> None:
        with sf_b() as session_b:
            try:
                pid_b = _pg_backend_pid(session_b)
                raw_conn_b = session_b.connection().connection.dbapi_connection
                with state_lock:
                    worker_state["pid"] = pid_b
                    worker_state["raw_conn"] = raw_conn_b
                contender_ready.set()
                repo_b = ScopedAssertionRepository(session_b, contender_scope)
                res = repo_b.propose(contender_proposal, _ctx(contender_scope.principal_id, "proposer"))
                session_b.commit()
                with state_lock:
                    worker_state["result"] = res
            except Exception as exc:  # noqa: BLE001
                session_b.rollback()
                with state_lock:
                    worker_state["error"] = exc
                contender_ready.set()
            finally:
                with state_lock:
                    worker_state["raw_conn"] = None

    worker = Thread(target=_contender, name=f"pg-race-{assertion_id[:8]}")
    committed = False
    try:
        with sf_a() as session_a:
            holder_pid = _pg_backend_pid(session_a)
            repo_a = ScopedAssertionRepository(session_a, holder_scope)
            repo_a.propose(holder_proposal, _ctx(holder_scope.principal_id, "proposer"))
            # Hold transaction A open (uncommitted) so worker B contends on the PK index lock!
            worker.start()
            assert contender_ready.wait(timeout=10)
            with state_lock:
                contender_pid = worker_state["pid"]
                early_err = worker_state["error"]
            assert early_err is None, f"contender failed before insert: {early_err!r}"
            assert isinstance(contender_pid, int)
            assert _wait_for_lock_wait(
                target_url, holder_pid, contender_pid
            ), "expected PostgreSQL PK lock contention between overlapping scoped proposals"
            session_a.commit()
            committed = True
            worker.join(timeout=15)
            assert not worker.is_alive()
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

    assert committed is True
    with state_lock:
        err = worker_state["error"]
        res = worker_state["result"]
    if expect_conflict:
        assert isinstance(err, ResourceAuthorityConflictError), f"expected conflict, got err={err!r} res={res!r}"
    else:
        assert err is None, f"expected same-scope idempotent reuse, got {err!r}"
        assert res is not None


def _run_pg_contended_evidence_race(
    runtime_url: str,
    target_url: str,
    *,
    holder_assertion_id: str,
    contender_assertion_id: str,
    evidence_id: str,
    holder_scope: ResourceAuthorityScope,
    contender_scope: ResourceAuthorityScope,
) -> None:
    """Prove genuine PG lock contention on overlapping cross-tenant register_evidence() calls."""
    connect_args = {"connect_timeout": 5, "options": "-c statement_timeout=15000 -c lock_timeout=10000"}
    eng_a = create_engine(runtime_url, future=True, connect_args=connect_args)
    eng_b = create_engine(runtime_url, future=True, connect_args=connect_args)
    sf_a = create_session_factory(eng_a)
    sf_b = create_session_factory(eng_b)

    contender_ready = Event()
    state_lock = Lock()
    worker_state: dict[str, object] = {"pid": None, "raw_conn": None, "error": None}

    def _contender() -> None:
        with sf_b() as session_b:
            try:
                pid_b = _pg_backend_pid(session_b)
                raw_conn_b = session_b.connection().connection.dbapi_connection
                with state_lock:
                    worker_state["pid"] = pid_b
                    worker_state["raw_conn"] = raw_conn_b
                contender_ready.set()
                ScopedAssertionRepository(session_b, contender_scope).register_evidence(
                    RegisterEvidenceRequest(
                        assertion_id=contender_assertion_id,
                        evidence=_evidence(evidence_id, digest=_SHA_B, source_ref="s3://beta/diff.pdf"),
                        polarity="supporting",
                        ctx=_ctx(contender_scope.principal_id, "proposer"),
                    )
                )
                session_b.commit()
            except Exception as exc:  # noqa: BLE001
                session_b.rollback()
                with state_lock:
                    worker_state["error"] = exc
                contender_ready.set()
            finally:
                with state_lock:
                    worker_state["raw_conn"] = None

    worker = Thread(target=_contender, name=f"pg-ev-race-{evidence_id[:8]}")
    try:
        with sf_a() as session_a:
            holder_pid = _pg_backend_pid(session_a)
            ScopedAssertionRepository(session_a, holder_scope).register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=holder_assertion_id,
                    evidence=_evidence(evidence_id, digest=_SHA_A, source_ref="s3://alpha/orig.pdf"),
                    polarity="supporting",
                    ctx=_ctx(holder_scope.principal_id, "proposer"),
                )
            )
            worker.start()
            assert contender_ready.wait(timeout=10)
            with state_lock:
                contender_pid = worker_state["pid"]
                early_err = worker_state["error"]
            assert early_err is None, f"evidence contender failed early: {early_err!r}"
            assert isinstance(contender_pid, int)
            assert _wait_for_lock_wait(
                target_url, holder_pid, contender_pid
            ), "expected PostgreSQL PK lock contention on overlapping evidence inserts"
            session_a.commit()
            worker.join(timeout=15)
            assert not worker.is_alive()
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
        assert isinstance(
            worker_state["error"], ResourceAuthorityConflictError
        ), f"expected ResourceAuthorityConflictError on foreign evidence race, got {worker_state['error']!r}"


def test_scoped_repository_postgresql_restricted_runtime_qualification(monkeypatch: pytest.MonkeyPatch) -> None:
    """Qualify ScopedAssertionRepository on attested disposable PG 15/16 via restricted fardb_login_graph login."""
    base_url = _disposable_postgres_url()
    if base_url is None:
        pytest.skip("PostgreSQL disposable cluster URL not configured")
    assert base_url is not None

    import psycopg2
    from psycopg2 import sql

    from scripts.postgresql_ledger import (
        PlannedTarget,
        apply_profile_to_database,
        load_and_validate_manifest,
    )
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

    # Bootstrap capability roles and create fresh disposable database.
    admin_conn = connect_owned_attested(base_url)
    admin_conn.autocommit = True
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
                (["fardb_runtime_auth", "fardb_runtime_graph", "fardb_runtime_coordination"],),
            )
            preexisting_capabilities = {row[0] for row in cur.fetchall()}
            execute_capability_bootstrap(cur)
            cur.execute(
                "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
                (["fardb_runtime_auth", "fardb_runtime_graph", "fardb_runtime_coordination"],),
            )
            for (role_name,) in cur.fetchall():
                if role_name not in preexisting_capabilities:
                    record_created_role(admin_conn, role_name, canonical_test_role=True)
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
            cur.execute(
                sql.SQL(
                    "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION PASSWORD %s"
                ).format(sql.Identifier(login_name)),
                (password,),
            )
            record_created_role(admin_conn, login_name, canonical_test_role=True)
            cur.execute(
                sql.SQL("GRANT {} TO {}").format(
                    sql.Identifier(RUNTIME_CAPABILITY_ROLES["graph"]),
                    sql.Identifier(login_name),
                )
            )
    finally:
        admin_conn.close()

    runtime_engine = None
    try:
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

        runtime_engine = create_engine(
            runtime_url,
            future=True,
            connect_args={"connect_timeout": 5, "options": "-c statement_timeout=15000 -c lock_timeout=10000"},
        )
        verify_database_schema(runtime_engine, required_capabilities={"graph"})
        verify_runtime_database_authority(runtime_engine, required_capabilities={"graph"})
        sf = create_session_factory(runtime_engine)

        # 1. Genuine PG contention: foreign propose race fails closed with ResourceAuthorityConflictError.
        race_foreign_id = str(uuid4())
        _run_pg_contended_propose_race(
            runtime_url,
            target_url,
            assertion_id=race_foreign_id,
            holder_scope=_tenant_scope("tenant-alpha", "alpha-proposer", "pg-race-a"),
            holder_proposal=_proposal(race_foreign_id, proposition="Alpha Winner"),
            contender_scope=_tenant_scope("tenant-beta", "beta-proposer", "pg-race-b"),
            contender_proposal=_proposal(race_foreign_id, proposition="Beta Different"),
            expect_conflict=True,
        )

        # 2. Genuine PG contention: same-scope idempotent propose race succeeds cleanly.
        race_same_id = str(uuid4())
        same_prop = _proposal(race_same_id, proposition="Same Scope Idempotent")
        _run_pg_contended_propose_race(
            runtime_url,
            target_url,
            assertion_id=race_same_id,
            holder_scope=_tenant_scope("tenant-alpha", "alpha-proposer", "pg-same-1"),
            holder_proposal=same_prop,
            contender_scope=_tenant_scope("tenant-alpha", "alpha-proposer", "pg-same-2"),
            contender_proposal=same_prop,
            expect_conflict=False,
        )

        # 3. Outer rollback on fresh session + late savepoint failure retaining outer work.
        rb_id = str(uuid4())
        with sf() as s:
            assert s.execute(text("SELECT 1")).scalar_one() == 1
            ScopedAssertionRepository(s, _tenant_scope("tenant-alpha", "alpha-proposer")).propose(
                _proposal(rb_id), _ctx("alpha-proposer", "proposer")
            )
            s.rollback()
        with sf() as s:
            assert s.get(AssertionResourceAuthorityORM, rb_id) is None

        # 4. Evidence registration + foreign evidence collision + private & shared supersession inheritance.
        ev_alpha = str(uuid4())
        beta_id = str(uuid4())
        alpha_succ = str(uuid4())
        shared_pred = str(uuid4())
        shared_succ = str(uuid4())

        with sf() as s:
            a_prop = _tenant_scope("tenant-alpha", "alpha-proposer")
            a_rev = _tenant_scope("tenant-alpha", "alpha-reviewer")
            b_prop = _tenant_scope("tenant-beta", "beta-proposer")
            p_prop = _shared_scope("platform-proposer")
            p_rev = _shared_scope("platform-reviewer")

            ScopedAssertionRepository(s, a_prop).register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=race_foreign_id,
                    evidence=_evidence(ev_alpha, digest=_SHA_A),
                    polarity="supporting",
                    ctx=_ctx("alpha-proposer", "proposer"),
                )
            )
            ScopedAssertionRepository(s, b_prop).propose(_proposal(beta_id), _ctx("beta-proposer", "proposer"))
            ScopedAssertionRepository(s, a_rev).transition(
                RepositoryTransitionRequest(
                    assertion_id=race_foreign_id,
                    to_state="Accepted",
                    ctx=_ctx("alpha-reviewer", "acceptor"),
                    expected_sequence=1,
                    rationale="accept alpha",
                )
            )
            ScopedAssertionRepository(s, p_prop).propose(_proposal(shared_pred), _ctx("platform-proposer", "proposer"))
            ScopedAssertionRepository(s, p_rev).transition(
                RepositoryTransitionRequest(
                    assertion_id=shared_pred,
                    to_state="Accepted",
                    ctx=_ctx("platform-reviewer", "acceptor"),
                    expected_sequence=1,
                    rationale="accept shared",
                )
            )
            s.commit()

        # Verify late failure inside register_evidence rolls back while outer AssetORM survives.
        ev_late_fail = str(uuid4())
        with sf() as s:
            s.add(
                AssetORM(
                    id="PG_OUTER_OK",
                    symbol="PGO",
                    name="PG Outer",
                    asset_class="equity",
                    sector="Tech",
                    price=1.0,
                    currency="USD",
                )
            )
            s.flush()
            repo_b = ScopedAssertionRepository(s, _tenant_scope("tenant-beta", "beta-proposer"))
            # Foreign evidence collision must fail closed BEFORE metadata comparison.
            with pytest.raises(ResourceAuthorityConflictError):
                repo_b.register_evidence(
                    RegisterEvidenceRequest(
                        assertion_id=beta_id,
                        evidence=_evidence(ev_alpha, digest=_SHA_B, source_ref="s3://probe/diff"),
                        polarity="supporting",
                        ctx=_ctx("beta-proposer", "proposer"),
                    )
                )

            # Simulate late link failure on brand-new evidence insert.
            def _fail_pg_link(_link: object) -> None:
                raise ConcurrencyConflict("pg late link conflict")

            monkeypatch.setattr(repo_b._raw, "_insert_evidence_link", _fail_pg_link)  # noqa: SLF001
            with pytest.raises(ConcurrencyConflict, match="pg late link conflict"):
                repo_b.register_evidence(
                    RegisterEvidenceRequest(
                        assertion_id=beta_id,
                        evidence=_evidence(ev_late_fail, digest=_SHA_B),
                        polarity="supporting",
                        ctx=_ctx("beta-proposer", "proposer"),
                    )
                )
            s.commit()

        # Genuine PG contention on overlapping cross-tenant register_evidence() calls.
        ev_race_foreign = str(uuid4())
        _run_pg_contended_evidence_race(
            runtime_url,
            target_url,
            holder_assertion_id=race_same_id,
            contender_assertion_id=beta_id,
            evidence_id=ev_race_foreign,
            holder_scope=_tenant_scope("tenant-alpha", "alpha-proposer", "pg-ev-a"),
            contender_scope=_tenant_scope("tenant-beta", "beta-proposer", "pg-ev-b"),
        )

        # Supersede both private & shared assertions + test foreign successor collision on PG.
        with sf() as s:
            a_prop = _tenant_scope("tenant-alpha", "alpha-proposer")
            a_rev = _tenant_scope("tenant-alpha", "alpha-reviewer")
            with pytest.raises(ResourceAuthorityConflictError):
                ScopedAssertionRepository(s, a_rev).supersede_atomic(
                    SupersedeAtomicRequest(
                        predecessor_id=race_foreign_id,
                        successor_proposal=_proposal(beta_id),
                        proposal_ctx=_ctx("alpha-proposer", "proposer"),
                        determination_ctx=_ctx("alpha-reviewer", "acceptor"),
                        expected_sequence=2,
                        rationale="foreign succ collision",
                    ),
                    proposal_authority=a_prop,
                )
            ScopedAssertionRepository(s, a_rev).supersede_atomic(
                SupersedeAtomicRequest(
                    predecessor_id=race_foreign_id,
                    successor_proposal=_proposal(alpha_succ, proposition="Alpha Successor"),
                    proposal_ctx=_ctx("alpha-proposer", "proposer"),
                    determination_ctx=_ctx("alpha-reviewer", "acceptor"),
                    expected_sequence=2,
                    rationale="alpha supersede",
                ),
                proposal_authority=a_prop,
            )
            ScopedAssertionRepository(s, _shared_scope("platform-reviewer")).supersede_atomic(
                SupersedeAtomicRequest(
                    predecessor_id=shared_pred,
                    successor_proposal=_proposal(shared_succ, proposition="Shared Successor"),
                    proposal_ctx=_ctx("platform-proposer", "proposer"),
                    determination_ctx=_ctx("platform-reviewer", "acceptor"),
                    expected_sequence=2,
                    rationale="shared supersede",
                ),
                proposal_authority=_shared_scope("platform-proposer"),
            )
            s.commit()

        # 5. Committed 10-table readback through restricted runtime role.
        with sf() as verify_session:
            assert verify_session.get(AssetORM, "PG_OUTER_OK") is not None
            assert verify_session.get(EvidenceResourceAuthorityORM, ev_late_fail) is None
            snap = _ten_table_snapshot(verify_session)
            assertion_bindings = {row[0]: (row[1], row[2]) for row in snap["assertion_resource_authority"]}
            assert assertion_bindings[race_foreign_id] == ("tenant_private", "tenant-alpha")
            assert assertion_bindings[race_same_id] == ("tenant_private", "tenant-alpha")
            assert assertion_bindings[beta_id] == ("tenant_private", "tenant-beta")
            assert assertion_bindings[alpha_succ] == ("tenant_private", "tenant-alpha")
            assert assertion_bindings[shared_pred] == ("shared", None)
            assert assertion_bindings[shared_succ] == ("shared", None)
            evidence_bindings = {row[0]: (row[1], row[2]) for row in snap["evidence_resource_authority"]}
            assert evidence_bindings == {
                ev_alpha: ("tenant_private", "tenant-alpha"),
                ev_race_foreign: ("tenant_private", "tenant-alpha"),
            }
    finally:
        if runtime_engine is not None:
            runtime_engine.dispose()
        drop_conn = connect_owned_attested(base_url)
        drop_conn.autocommit = True
        try:
            with drop_conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                    (db_name,),
                )
                cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))
                if owned_role_oid(login_name) is not None:
                    try:
                        cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(login_name)))
                    except psycopg2.Error:
                        pass
        finally:
            drop_conn.close()
