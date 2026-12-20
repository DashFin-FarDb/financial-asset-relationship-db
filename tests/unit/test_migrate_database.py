"""Tests for the explicit database migration operator command."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, call

import pytest
from sqlalchemy.exc import ArgumentError

import scripts.migrate_database as migrate_database
from scripts.postgresql_ledger import (
    TARGET_BINDINGS_ENV,
    TARGET_IDENTITY_INDETERMINATE,
    HostedWriteBarrierError,
    PlannedTarget,
    SupabaseCliError,
    TargetIdentityError,
    TargetProfileConflictError,
)
from src.config.settings import Settings
from src.data.database import CapabilityRoleBootstrapRequiredError

pytestmark = pytest.mark.unit
_TEST_ADMIN_PASSWORD = "strong-test-password"  # nosec B105 - synthetic unit-test value


def _settings(**overrides: Any) -> Settings:
    """Build minimal operator settings with caller-selected database URLs."""
    values: dict[str, Any] = {
        "secret_key": "s" * 32,
        "database_url": "sqlite:///auth.db",
    }
    values.update(overrides)
    return Settings(**values)


def _engine(url: str) -> MagicMock:
    """Build a disposable engine double with a stable URL string."""
    engine = MagicMock()
    engine.url = url
    return engine


@contextmanager
def _null_binding(_url: str):
    """Provide a no-op API database binding for unit tests."""
    yield


def _stub_auth_success(monkeypatch) -> None:
    """Stub credential provisioning while preserving operator call boundaries."""
    monkeypatch.setattr(migrate_database, "bind_database_url", _null_binding)
    monkeypatch.setattr(migrate_database, "initialize_schema", MagicMock())
    monkeypatch.setattr(migrate_database, "verify_schema_compatibility", MagicMock())
    monkeypatch.setattr(migrate_database, "verify_runtime_access_catalog", MagicMock())
    monkeypatch.setattr(migrate_database, "seed_credentials_from_settings", MagicMock())
    monkeypatch.setattr(migrate_database, "_has_usable_credentials", lambda: True)


@pytest.mark.parametrize(
    "url",
    (
        "postgresql://operator@localhost/fardb",
        "postgres://operator@localhost/fardb",
        "postgresql+psycopg2://operator@localhost/fardb",
        "postgres+psycopg2://operator@localhost/fardb",
        "postgresql+psycopg://operator@localhost/fardb",
    ),
)
def test_postgresql_url_detection_accepts_sqlalchemy_driver_suffixes(url: str) -> None:
    """Driver-qualified SQLAlchemy URLs still select the PostgreSQL operator path."""
    assert migrate_database._is_postgresql_url(url)  # pylint: disable=protected-access


def test_postgresql_cli_url_removes_sqlalchemy_driver_suffix() -> None:
    """Supabase receives a standard PostgreSQL URL rather than a SQLAlchemy dialect URL."""
    value = "postgresql+psycopg2://operator@localhost/fardb?sslmode=disable"

    result = migrate_database._postgresql_cli_url(value)  # pylint: disable=protected-access

    assert result == "postgresql://operator@localhost/fardb?sslmode=disable"


@pytest.mark.parametrize(
    ("value", "expected"),
    (
        ("postgresql+psycopg://operator@localhost/fardb", "postgresql://operator@localhost/fardb"),
        ("sqlite:///auth.db", "sqlite:///auth.db"),
    ),
)
def test_auth_binding_url_is_dbapi_compatible(value: str, expected: str) -> None:
    """API auth binding strips PostgreSQL SQLAlchemy drivers and preserves SQLite."""
    assert migrate_database._auth_binding_url(value) == expected  # pylint: disable=protected-access


def test_implicit_coordination_fallback_does_not_create_partial_shared_profile() -> None:
    """DATABASE_URL alone selects auth instead of an unsupported auth/coordination alias."""
    database_url = "postgresql://operator@localhost/auth"
    settings = _settings(database_url=database_url, coordination_database_url=database_url)

    configured = migrate_database._configured_database_urls(settings)  # pylint: disable=protected-access

    assert configured == {"auth": database_url}


def test_sqlite_operator_path_preserves_local_initialization(monkeypatch) -> None:
    """SQLite targets retain explicit local initialization and stable output order."""
    settings = _settings(
        asset_graph_database_url="sqlite:///graph.db",
        coordination_database_url="sqlite:///coordination.db",
        admin_username="admin",
        admin_password=_TEST_ADMIN_PASSWORD,
    )
    engines = {
        "sqlite:///graph.db": _engine("sqlite:///graph.db"),
        "sqlite:///coordination.db": _engine("sqlite:///coordination.db"),
    }
    init_db = MagicMock()
    verify_schema = MagicMock()
    _stub_auth_success(monkeypatch)
    monkeypatch.setattr(migrate_database, "init_db", init_db)
    monkeypatch.setattr(migrate_database, "verify_database_schema", verify_schema)

    migrated = migrate_database.migrate_configured_databases(settings, engine_factory=lambda url: engines[url])

    assert migrated == ("graph", "coordination", "auth")
    assert init_db.call_count == 2
    assert verify_schema.call_args_list == [
        call(engines["sqlite:///graph.db"], required_capabilities={"graph"}),
        call(engines["sqlite:///coordination.db"], required_capabilities={"coordination"}),
    ]
    cast(MagicMock, migrate_database.initialize_schema).assert_called_once_with()
    cast(MagicMock, migrate_database.verify_runtime_access_catalog).assert_not_called()
    for engine in engines.values():
        engine.dispose.assert_called_once_with()


def test_postgresql_targets_apply_after_global_preflight_and_before_engines(monkeypatch, tmp_path) -> None:
    """All identities and barriers resolve before profile application or connection creation."""
    settings = _settings(
        database_url="postgresql://operator@localhost/auth",
        asset_graph_database_url="postgresql://operator@localhost/graph",
        coordination_database_url="postgresql://operator@localhost/coordination",
        admin_username="admin",
        admin_password=_TEST_ADMIN_PASSWORD,
    )
    binding_path = tmp_path / "bindings.json"
    binding_path.write_text("{}", encoding="utf-8")
    binding_path.chmod(0o600)
    monkeypatch.setenv(TARGET_BINDINGS_ENV, str(binding_path))
    manifest = object()
    plan = tuple(
        PlannedTarget(
            logical_targets=(component,),
            profile=component,
            lineage="fresh-v1",
            execution_class="loopback",
            fingerprint=component[0] * 64,
            database_url=f"postgresql://operator@localhost/{component}",
        )
        for component in ("auth", "graph", "coordination")
    )
    events: list[str] = []
    monkeypatch.setattr(migrate_database, "load_and_validate_manifest", lambda: manifest)
    monkeypatch.setattr(migrate_database, "resolve_target_plan", lambda *_args: plan)
    monkeypatch.setattr(
        migrate_database,
        "assert_profile_write_allowed",
        lambda target: events.append(f"barrier:{target.profile}"),
    )
    monkeypatch.setattr(
        migrate_database,
        "apply_profile_to_database",
        lambda target, _manifest: events.append(f"apply:{target.profile}"),
    )
    engines = {
        plan[1].database_url: _engine(plan[1].database_url),
        plan[2].database_url: _engine(plan[2].database_url),
    }

    def engine_factory(url: str) -> MagicMock:
        """Record engine construction without opening a connection."""
        events.append(f"engine:{url.rsplit('/', 1)[-1]}")
        return engines[url]

    _stub_auth_success(monkeypatch)
    verify_schema = MagicMock()
    monkeypatch.setattr(migrate_database, "verify_database_schema", verify_schema)
    monkeypatch.setattr(migrate_database, "init_db", MagicMock())

    migrated = migrate_database.migrate_configured_databases(settings, engine_factory=engine_factory)

    assert migrated == ("graph", "coordination", "auth")
    assert events[:3] == ["barrier:auth", "barrier:graph", "barrier:coordination"]
    assert events[3:6] == ["apply:auth", "apply:graph", "apply:coordination"]
    assert events[6:] == ["engine:graph", "engine:coordination"]
    cast(MagicMock, migrate_database.init_db).assert_not_called()
    assert verify_schema.call_args_list == [
        call(engines[plan[1].database_url], required_capabilities={"graph"}),
        call(engines[plan[2].database_url], required_capabilities={"coordination"}),
    ]
    cast(MagicMock, migrate_database.initialize_schema).assert_not_called()
    cast(MagicMock, migrate_database.verify_runtime_access_catalog).assert_called_once_with(
        require_login_principals=False
    )
    cast(MagicMock, migrate_database.verify_schema_compatibility).assert_called_once_with()


def test_missing_postgresql_binding_fails_before_engine_or_subprocess(monkeypatch) -> None:
    """PostgreSQL cannot run without a protected target identity document."""
    monkeypatch.delenv(TARGET_BINDINGS_ENV, raising=False)
    engine_factory = MagicMock()
    apply_profile = MagicMock()
    monkeypatch.setattr(migrate_database, "apply_profile_to_database", apply_profile)
    settings = _settings(database_url="postgresql://operator@localhost/auth")

    with pytest.raises(TargetIdentityError, match=TARGET_IDENTITY_INDETERMINATE):
        migrate_database.migrate_configured_databases(settings, engine_factory=engine_factory)

    engine_factory.assert_not_called()
    apply_profile.assert_not_called()


def test_malformed_postgresql_url_fails_with_protected_identity_error(monkeypatch) -> None:
    """PostgreSQL URL normalization cannot escape the fixed protected diagnostic."""
    monkeypatch.setenv(TARGET_BINDINGS_ENV, "/operator/bindings.json")
    load_manifest = MagicMock()
    monkeypatch.setattr(migrate_database, "load_and_validate_manifest", load_manifest)

    with pytest.raises(TargetIdentityError, match=TARGET_IDENTITY_INDETERMINATE):
        migrate_database._resolve_postgresql_plan(  # pylint: disable=protected-access
            {"auth": "postgresql://operator@localhost:invalid/auth"}
        )

    load_manifest.assert_not_called()


def test_sqlalchemy_url_parser_error_fails_with_protected_identity_error(monkeypatch) -> None:
    """SQLAlchemy parser failures cannot escape the fixed protected diagnostic."""
    monkeypatch.setattr(
        migrate_database,
        "_postgresql_cli_url",
        MagicMock(side_effect=ArgumentError("synthetic parser failure")),
    )

    with pytest.raises(TargetIdentityError, match=TARGET_IDENTITY_INDETERMINATE):
        migrate_database._resolve_postgresql_plan(  # pylint: disable=protected-access
            {"auth": "postgresql://operator@localhost/auth"}
        )


def test_target_profile_conflict_fails_before_engine_or_subprocess(monkeypatch, tmp_path) -> None:
    """A resolver conflict cannot be recovered by inferring a broader profile."""
    binding_path = tmp_path / "bindings.json"
    binding_path.write_text("{}", encoding="utf-8")
    binding_path.chmod(0o600)
    monkeypatch.setenv(TARGET_BINDINGS_ENV, str(binding_path))
    monkeypatch.setattr(migrate_database, "load_and_validate_manifest", object)
    monkeypatch.setattr(
        migrate_database,
        "resolve_target_plan",
        MagicMock(side_effect=TargetProfileConflictError("conflicting profiles")),
    )
    engine_factory = MagicMock()
    apply_profile = MagicMock()
    monkeypatch.setattr(migrate_database, "apply_profile_to_database", apply_profile)
    settings = _settings(database_url="postgresql://operator@localhost/auth")

    with pytest.raises(TargetProfileConflictError, match="conflicting profiles"):
        migrate_database.migrate_configured_databases(settings, engine_factory=engine_factory)

    engine_factory.assert_not_called()
    apply_profile.assert_not_called()


def test_all_write_barriers_run_before_first_profile_application(monkeypatch, tmp_path) -> None:
    """A later unsafe target cannot leave an earlier target partially applied."""
    binding_path = tmp_path / "bindings.json"
    binding_path.write_text("{}", encoding="utf-8")
    binding_path.chmod(0o600)
    monkeypatch.setenv(TARGET_BINDINGS_ENV, str(binding_path))
    safe = PlannedTarget(
        ("auth",),
        "auth",
        "fresh-v1",
        "loopback",
        "a" * 64,
        "postgresql://operator@localhost/auth",
    )
    unsafe = PlannedTarget(
        ("graph",),
        "graph",
        "fresh-v1",
        "hosted",
        "b" * 64,
        "postgresql://operator@project.supabase.co/postgres",
    )
    monkeypatch.setattr(migrate_database, "load_and_validate_manifest", object)
    monkeypatch.setattr(migrate_database, "resolve_target_plan", lambda *_args: (safe, unsafe))
    apply_profile = MagicMock()
    monkeypatch.setattr(migrate_database, "apply_profile_to_database", apply_profile)
    engine_factory = MagicMock()
    settings = _settings(
        database_url=safe.database_url,
        asset_graph_database_url=unsafe.database_url,
        coordination_database_url="sqlite:///coordination.db",
    )

    with pytest.raises(HostedWriteBarrierError):
        migrate_database.migrate_configured_databases(settings, engine_factory=engine_factory)

    apply_profile.assert_not_called()
    engine_factory.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    (SupabaseCliError("protected dependency output"), OSError("protected filesystem output")),
    ids=("cli", "filesystem"),
)
def test_partial_postgresql_apply_reports_bounded_progress(monkeypatch, tmp_path, failure: Exception) -> None:
    """Every later target failure reports bounded progress without creating engines."""
    binding_path = tmp_path / "bindings.json"
    binding_path.write_text("{}", encoding="utf-8")
    binding_path.chmod(0o600)
    monkeypatch.setenv(TARGET_BINDINGS_ENV, str(binding_path))
    manifest = object()
    plan = (
        PlannedTarget(("auth",), "auth", "fresh-v1", "loopback", "a" * 64, "postgresql://operator@localhost/auth"),
        PlannedTarget(("graph",), "graph", "fresh-v1", "loopback", "b" * 64, "postgresql://operator@localhost/graph"),
    )
    monkeypatch.setattr(migrate_database, "load_and_validate_manifest", MagicMock(return_value=manifest))
    monkeypatch.setattr(migrate_database, "resolve_target_plan", MagicMock(return_value=plan))
    monkeypatch.setattr(migrate_database, "assert_profile_write_allowed", MagicMock())
    attempted: list[str] = []

    def apply_profile(target: PlannedTarget, _manifest: object) -> None:
        """Succeed once, then raise one representative target failure."""
        attempted.append(target.profile)
        if target.profile == "graph":
            raise failure

    monkeypatch.setattr(migrate_database, "apply_profile_to_database", apply_profile)
    engine_factory = MagicMock()
    settings = _settings(
        database_url=plan[0].database_url,
        asset_graph_database_url=plan[1].database_url,
        coordination_database_url="sqlite:///coordination.db",
    )

    with pytest.raises(migrate_database.PostgreSQLPlanApplyError) as captured:
        migrate_database.migrate_configured_databases(settings, engine_factory=engine_factory)

    assert attempted == ["auth", "graph"]
    assert captured.value.completed_profiles == ("auth",)
    assert captured.value.failed_profile == "graph"
    engine_factory.assert_not_called()


def test_shared_sqlite_graph_and_coordination_verify_once_with_union(monkeypatch) -> None:
    """A shared local target is initialized once with explicit combined capabilities."""
    shared_url = "sqlite:///shared.db"
    settings = _settings(asset_graph_database_url=shared_url)
    shared_engine = _engine(shared_url)
    _stub_auth_success(monkeypatch)
    init_db = MagicMock()
    verify_schema = MagicMock()
    monkeypatch.setattr(migrate_database, "init_db", init_db)
    monkeypatch.setattr(migrate_database, "verify_database_schema", verify_schema)

    migrated = migrate_database.migrate_configured_databases(settings, engine_factory=lambda _url: shared_engine)

    assert migrated == ("graph", "coordination", "auth")
    init_db.assert_called_once_with(shared_engine)
    verify_schema.assert_called_once_with(shared_engine, required_capabilities={"graph", "coordination"})
    shared_engine.dispose.assert_called_once_with()


def test_missing_auth_fails_before_other_targets(monkeypatch) -> None:
    """A missing auth target must fail before any engine or profile execution."""
    engine_factory = MagicMock()
    apply_profile = MagicMock()
    monkeypatch.setattr(migrate_database, "apply_profile_to_database", apply_profile)
    settings = _settings(database_url=None, coordination_database_url="sqlite:///coordination.db")

    with pytest.raises(RuntimeError, match="configured auth database is missing"):
        migrate_database.migrate_configured_databases(settings, engine_factory=engine_factory)

    engine_factory.assert_not_called()
    apply_profile.assert_not_called()


def test_requires_usable_credentials(monkeypatch) -> None:
    """Auth provisioning remains incomplete without an enabled supported password hash."""
    _stub_auth_success(monkeypatch)
    monkeypatch.setattr(migrate_database, "_has_usable_credentials", lambda: False)
    settings = _settings()

    with pytest.raises(RuntimeError, match="credential provisioning incomplete"):
        migrate_database.migrate_configured_databases(settings)


def test_configured_engines_disposes_partial_construction_on_failure() -> None:
    """A later engine-construction failure disposes every earlier engine."""
    database_urls = {
        "auth": "sqlite:///auth.db",
        "graph": "sqlite:///graph.db",
        "coordination": "sqlite:///coordination.db",
    }
    first_engine = _engine("sqlite:///graph.db")
    engine_factory = MagicMock(side_effect=[first_engine, RuntimeError("engine factory failed")])

    with pytest.raises(RuntimeError, match="engine factory failed"):
        migrate_database._configured_engines(database_urls, engine_factory)  # pylint: disable=protected-access

    first_engine.dispose.assert_called_once_with()


def test_configured_engines_uses_normalized_target_set() -> None:
    """An implicit auth-only coordination fallback must not be reintroduced."""
    engine_factory = MagicMock()

    graph_url, engines = migrate_database._configured_engines(  # pylint: disable=protected-access
        {"auth": "postgresql://operator@localhost/auth"},
        engine_factory,
    )

    assert graph_url is None
    assert engines == {}
    engine_factory.assert_not_called()


def test_main_sanitizes_dependency_errors(monkeypatch, capsys) -> None:
    """The CLI boundary never echoes a DSN-bearing dependency error."""
    secret_dsn = "postgresql://operator:not-a-credential@database.invalid/fardb"  # nosec B105
    monkeypatch.setattr(
        migrate_database,
        "migrate_configured_databases",
        MagicMock(side_effect=RuntimeError(f"connection failed for {secret_dsn}")),
    )

    assert migrate_database.main([]) == 1
    captured = capsys.readouterr()
    assert "Database migration failed (RuntimeError)" in captured.err
    assert secret_dsn not in captured.err


def test_main_emits_fixed_target_identity_reason(monkeypatch, capsys) -> None:
    """Indeterminate protected identity has one non-sensitive public diagnostic."""
    monkeypatch.setattr(
        migrate_database,
        "migrate_configured_databases",
        MagicMock(side_effect=TargetIdentityError()),
    )

    assert migrate_database.main([]) == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == f"Database migration failed: {TARGET_IDENTITY_INDETERMINATE}"


def test_main_emits_bounded_hosted_barrier_reason(monkeypatch, capsys) -> None:
    """Hosted-write denial does not echo its URL or protected inputs."""
    monkeypatch.setattr(
        migrate_database,
        "migrate_configured_databases",
        MagicMock(side_effect=HostedWriteBarrierError("secret target detail")),
    )

    assert migrate_database.main([]) == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == "Database migration failed: PostgreSQL hosted write barrier blocked execution"
    assert "secret target detail" not in captured.err


def test_main_emits_bounded_partial_apply_progress(monkeypatch, capsys) -> None:
    """Partial-plan diagnostics contain only fixed profile names."""
    error = migrate_database.PostgreSQLPlanApplyError(("auth",), "graph")
    monkeypatch.setattr(
        migrate_database,
        "migrate_configured_databases",
        MagicMock(side_effect=error),
    )

    assert migrate_database.main([]) == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == (
        "Database migration failed: PostgreSQL profile application incomplete " "(completed=auth; failed=graph)"
    )


def test_main_reports_safe_capability_bootstrap_diagnostic(monkeypatch, capsys) -> None:
    """The legacy public exception retains a bounded bootstrap action diagnostic."""
    monkeypatch.setattr(
        migrate_database,
        "migrate_configured_databases",
        MagicMock(side_effect=CapabilityRoleBootstrapRequiredError("fardb_runtime_graph")),
    )

    assert migrate_database.main([]) == 1
    captured = capsys.readouterr()
    assert "required PostgreSQL capability role fardb_runtime_graph is missing" in captured.err
    assert "bootstrap_database_capability_roles.sql as a PostgreSQL superuser" in captured.err


def test_membership_upgrade_rejects_postgres_before_preflight(monkeypatch):
    """The explicit local upgrade never routes to a hosted migration."""
    monkeypatch.setattr(migrate_database, "_resolve_postgresql_plan", lambda *_: pytest.fail("preflight reached"))
    with pytest.raises(ValueError, match="local SQLite only"):
        migrate_database.migrate_configured_databases(
            _settings(asset_graph_database_url="postgresql://localhost/example"), upgrade_membership=True
        )


def test_unknown_migration_argument_never_starts_migration(monkeypatch, capsys) -> None:
    """Unknown CLI arguments fail before migration preflight."""
    migrate = MagicMock()
    monkeypatch.setattr(migrate_database, "migrate_configured_databases", migrate)
    with pytest.raises(SystemExit) as error:
        migrate_database.main(["--unknown"])
    assert error.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err
    migrate.assert_not_called()


def test_membership_upgrade_from_pre_attestation_schema(tmp_path) -> None:
    """Run the real SQLite prerequisites over a nonempty pre-007/008 schema."""
    from sqlalchemy import create_engine, inspect, text

    from src.data.database import configure_sqlite_engine, init_db
    from src.data.relationship_assertion_db_models import RelationshipProjectionRevisionORM

    engine = configure_sqlite_engine(create_engine(f"sqlite:///{tmp_path / 'pre-attestation.db'}"))
    try:
        with engine.begin() as conn:
            initial = Path(__file__).resolve().parents[2] / "migrations" / "001_initial.sql"
            conn.connection.driver_connection.executescript(initial.read_text(encoding="utf-8"))
            RelationshipProjectionRevisionORM.__table__.create(conn)
            # Publication table shape at 588666500^, before migration 007 added the digest.
            conn.exec_driver_sql("""
                CREATE TABLE relationship_projection_publications (
                    id VARCHAR(36) PRIMARY KEY,
                    revision_id VARCHAR(36) NOT NULL REFERENCES relationship_projection_revisions(id) ON DELETE RESTRICT,
                    rebuild_job_id VARCHAR NOT NULL REFERENCES rebuild_jobs(job_id) ON DELETE RESTRICT,
                    published_at DATETIME NOT NULL,
                    execution_id VARCHAR(64),
                    CONSTRAINT uq_relationship_projection_publications_rev_job UNIQUE(revision_id,rebuild_job_id)
                )
            """)
            conn.exec_driver_sql("""
                INSERT INTO rebuild_jobs(job_id,requested_by,status,created_at,updated_at,execution_id)
                VALUES ('old-job','operator','succeeded','2026-01-01','2026-01-01','old-execution')
            """)
            conn.exec_driver_sql(
                """
                INSERT INTO relationship_projection_revisions
                (id,purpose,effective_at,known_at,contract_version,projector_version,edge_set_hash,projection_hash,created_at)
                VALUES ('old-revision','financial_graph_current_view','2026-01-01','2026-01-01',
                        'v1','v1',:digest,:digest,'2026-01-01')
            """,
                {"digest": "a" * 64},
            )
            conn.exec_driver_sql("""
                INSERT INTO relationship_projection_publications VALUES
                ('old-publication','old-revision','old-job','2026-01-01','old-execution')
            """)
        for table in ("rebuild_jobs", "relationship_projection_publications"):
            columns = {column["name"] for column in inspect(engine).get_columns(table)}
            assert not {"snapshot_sha256", "snapshot_attestation_version"} & columns
        assert not inspect(engine).has_table("publication_asset_membership")

        assert init_db(engine, upgrade_membership=True) == 1

        with engine.connect() as conn:
            for table in ("rebuild_jobs", "relationship_projection_publications"):
                columns = {column["name"] for column in inspect(conn).get_columns(table)}
                assert {"snapshot_sha256", "snapshot_attestation_version"} <= columns
            assert (
                conn.execute(text("""
                SELECT publication_id, revision_id, rebuild_job_id, execution_id, record_kind,
                       snapshot_sha256, snapshot_attestation_version, asset_ids_json, manifest_sha256
                  FROM publication_asset_membership
            """)).one()
                == (
                    "old-publication",
                    "old-revision",
                    "old-job",
                    "old-execution",
                    "legacy_marker",
                    None,
                    "v1",
                    None,
                    None,
                )
            )
            assert conn.execute(text("""
                SELECT id, revision_id, rebuild_job_id, execution_id, snapshot_sha256
                  FROM relationship_projection_publications
            """)).one() == ("old-publication", "old-revision", "old-job", "old-execution", None)
    finally:
        engine.dispose()
