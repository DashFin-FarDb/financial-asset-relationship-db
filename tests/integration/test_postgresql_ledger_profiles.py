"""Clean-build proofs for every PostgreSQL ledger profile."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, Lock, Thread
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import psycopg2
import pytest
import sqlalchemy
from psycopg2 import sql

from api.database import (
    AUTH_RUNTIME_ROLE,
    bind_database_url,
    verify_runtime_access_catalog,
    verify_runtime_authority,
    verify_schema_compatibility,
)
from scripts import postgresql_preflight
from scripts.postgresql_drift import (
    CHECK_PASSED,
    DRIFT_DETECTED,
    EVALUATION_INCOMPLETE,
    HIGHER_PRIORITY_CHECK_NOT_EVALUATED,
    LEDGER_HISTORY_MISMATCH,
    NOT_EVALUATED,
    OUTSIDE_MANAGED_SCOPE,
    PASS,
    PROVIDER_SCHEMA_DRIFT,
    RUNTIME_COMPATIBILITY_MISMATCH,
    DriftReport,
    RuntimeCompatibilityMismatch,
    evaluate_profile_drift,
)
from scripts.postgresql_ledger import (
    EXPECTED_MANAGED_TABLES,
    EXPECTED_PROFILES,
    LOGICAL_TARGET_ORDER,
    TARGET_BINDING_VERSION,
    TARGET_FINGERPRINT_ALGORITHM,
    LedgerManifest,
    MigrationEntry,
    PlannedTarget,
    apply_profile_to_database,
    assert_profile_write_allowed,
    load_and_validate_manifest,
    target_fingerprint,
)
from src.data.database import (
    RUNTIME_CAPABILITY_ROLES,
    SchemaCompatibilityError,
    verify_database_schema,
    verify_runtime_database_authority,
)
from tests.integration.postgresql_disposable_cluster import (
    ContainerCliRunner,
    attested_connection,
    connect_owned_attested,
    create_attested_engine,
    execute_capability_bootstrap,
    invocation_id,
    owned_role_oid,
    record_created_role,
    verify_applied_profile,
)

pytestmark = pytest.mark.integration

_ENABLE_ENV = "FARDB_EPHEMERAL_POSTGRES_LEDGER_TESTS"
_URL_ENV = "FARDB_EPHEMERAL_POSTGRES_URL"


def _ephemeral_postgres_url() -> str:
    """Return the explicit disposable PostgreSQL service URL or skip."""
    if os.environ.get(_ENABLE_ENV) != "1":
        pytest.skip(f"set {_ENABLE_ENV}=1 to run disposable PostgreSQL ledger proofs")
    value = os.environ.get(_URL_ENV)
    if not value:
        pytest.fail(f"{_URL_ENV} is required when {_ENABLE_ENV}=1")
    assert value is not None
    target = PlannedTarget(
        logical_targets=("graph",),
        profile="graph",
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=value,
    )
    assert_profile_write_allowed(target)
    parsed = urlsplit(value)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["sslmode"] = "disable"
    value = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))
    assert_profile_write_allowed(replace(target, database_url=value))
    with attested_connection(value):
        pass
    return value


def _database_url(base_url: str, database_name: str) -> str:
    """Select a generated database while preserving the disposable service authority."""
    parsed = urlsplit(base_url)
    return urlunsplit((parsed.scheme, parsed.netloc, f"/{database_name}", parsed.query, parsed.fragment))


def _bootstrap_roles_and_create_database(base_url: str, database_name: str) -> None:
    """Create stable capability roles and one empty disposable database."""
    connection = connect_owned_attested(base_url)
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
                (["fardb_runtime_auth", "fardb_runtime_graph", "fardb_runtime_coordination"],),
            )
            preexisting_capabilities = {row[0] for row in cursor.fetchall()}
            execute_capability_bootstrap(cursor)
            cursor.execute(
                "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
                (["fardb_runtime_auth", "fardb_runtime_graph", "fardb_runtime_coordination"],),
            )
            for (name,) in cursor.fetchall():
                if name not in preexisting_capabilities:
                    record_created_role(connection, name, canonical_test_role=True)
            cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))
    finally:
        connection.close()


def _drop_database(base_url: str, database_name: str) -> None:
    """Remove one generated database after terminating only its own sessions."""
    connection = connect_owned_attested(base_url)
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (database_name,),
            )
            cursor.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database_name)))
    finally:
        connection.close()


def _runtime_url(database_url: str, login_name: str, password: str) -> str:
    """Return a runtime-login URL without changing the selected database."""
    return (
        sqlalchemy.engine.make_url(database_url)
        .set(username=login_name, password=password)
        .render_as_string(hide_password=False)
    )


def _create_runtime_login(base_url: str, login_name: str, capability_roles: tuple[str, ...], password: str) -> None:
    """Create one disposable restricted login with only its selected memberships."""
    connection = connect_owned_attested(base_url)
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL(
                    "CREATE ROLE {} LOGIN PASSWORD %s NOSUPERUSER NOCREATEDB " "NOCREATEROLE NOBYPASSRLS NOREPLICATION"
                ).format(sql.Identifier(login_name)),
                (password,),
            )
            record_created_role(connection, login_name, canonical_test_role=True)
            for capability_role in capability_roles:
                cursor.execute(
                    sql.SQL("GRANT {} TO {}").format(
                        sql.Identifier(capability_role),
                        sql.Identifier(login_name),
                    )
                )
    finally:
        connection.close()


def _drop_runtime_login(base_url: str, login_name: str) -> None:
    """Drop one disposable cluster login after its database has been removed."""
    connection = connect_owned_attested(base_url)
    connection.autocommit = True
    try:
        if owned_role_oid(login_name) is None:
            return
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(login_name)))
    finally:
        connection.close()


def _set_runtime_schema_create(database_url: str, login_name: str, *, enabled: bool) -> None:
    """Introduce or remove one deliberate direct-authority drift fixture."""
    connection = connect_owned_attested(database_url)
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            action = sql.SQL("GRANT") if enabled else sql.SQL("REVOKE")
            cursor.execute(
                sql.SQL("{} CREATE ON SCHEMA public {} {}").format(
                    action,
                    sql.SQL("TO") if enabled else sql.SQL("FROM"),
                    sql.Identifier(login_name),
                )
            )
    finally:
        connection.close()


def _set_runtime_table_select(database_url: str, login_name: str, table_name: str, *, enabled: bool) -> None:
    """Introduce or remove one direct cross-component table grant."""
    connection = connect_owned_attested(database_url)
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            action = sql.SQL("GRANT") if enabled else sql.SQL("REVOKE")
            cursor.execute(
                sql.SQL("{} SELECT ON TABLE {} {} {}").format(
                    action,
                    sql.Identifier("public", table_name),
                    sql.SQL("TO") if enabled else sql.SQL("FROM"),
                    sql.Identifier(login_name),
                )
            )
    finally:
        connection.close()


def _set_auth_cross_profile_view(database_url: str, login_name: str, *, enabled: bool) -> None:
    """Create or remove a managed-name view directly readable by the auth login."""
    connection = connect_owned_attested(database_url)
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            if enabled:
                cursor.execute("CREATE VIEW public.assets AS SELECT id FROM public.user_credentials")
                cursor.execute(sql.SQL("GRANT SELECT ON TABLE public.assets TO {}").format(sql.Identifier(login_name)))
            else:
                cursor.execute("DROP VIEW IF EXISTS public.assets")
    finally:
        connection.close()


def _expected_tables(profile: str) -> set[str]:
    """Return the exact public table set selected by one profile."""
    return {table_name for component in EXPECTED_PROFILES[profile] for table_name in EXPECTED_MANAGED_TABLES[component]}


def _assert_profile_catalog(engine: sqlalchemy.Engine, manifest: LedgerManifest, profile: str) -> None:
    """Verify exact public tables and one deterministic provider history."""
    with engine.connect() as connection:
        public_tables = set(
            connection.execute(
                sqlalchemy.text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
            ).scalars()
        )
        history = connection.execute(
            sqlalchemy.text("SELECT version, name FROM supabase_migrations.schema_migrations ORDER BY version")
        ).all()

    selected = manifest.migrations_for_profile(profile)
    assert public_tables == _expected_tables(profile)
    assert history == [(entry.timestamp, entry.filename[15:-4]) for entry in selected]
    assert [version for version, _name in history] == sorted(version for version, _name in history)


def _profile_capabilities(profile: str) -> set[str]:
    """Return graph/coordination capabilities selected by one ledger profile."""
    return set(EXPECTED_PROFILES[profile]).intersection({"graph", "coordination"})


def _verify_operator_contract(engine: sqlalchemy.Engine, target_url: str, profile: str) -> None:
    """Verify the operator-visible schema without mutating it."""
    capabilities = _profile_capabilities(profile)
    if capabilities:
        verify_database_schema(engine, required_capabilities=capabilities)
    if "auth" in EXPECTED_PROFILES[profile]:
        with bind_database_url(target_url):
            verify_schema_compatibility()
            verify_runtime_access_catalog(require_login_principals=False)


def _evaluate_drift(target_url: str, manifest: LedgerManifest, profile: str, runtime_check) -> DriftReport:
    """Run the read-only profile drift gate with an explicit compatibility check."""
    connection = connect_owned_attested(target_url)
    try:
        return evaluate_profile_drift(
            connection,
            manifest,
            profile,
            "fresh-v1",
            "loopback",
            runtime_check=runtime_check,
        )
    finally:
        connection.close()


class _HistoryUnavailableCursor:
    """Proxy one real disposable cursor while denying the required history read."""

    def __init__(self, cursor: object) -> None:
        self._cursor = cursor

    def __enter__(self) -> _HistoryUnavailableCursor:
        self._cursor.__enter__()  # type: ignore[attr-defined]
        return self

    def __exit__(self, *args: object) -> object:
        return self._cursor.__exit__(*args)  # type: ignore[attr-defined,no-any-return]

    def execute(self, query: object, parameters: object = None) -> object:
        """Deny only the provider-history read and delegate every catalog query."""
        if isinstance(query, str) and "supabase_migrations.schema_migrations" in query:
            raise psycopg2.OperationalError("deliberate unavailable history fixture")
        return self._cursor.execute(query, parameters)  # type: ignore[attr-defined,no-any-return]

    def __getattr__(self, name: str) -> object:
        return getattr(self._cursor, name)


class _HistoryUnavailableConnection:
    """Expose a real catalog while proving unavailable history fails closed."""

    def __init__(self, connection: object) -> None:
        self._connection = connection

    def cursor(self) -> _HistoryUnavailableCursor:
        """Return a cursor that makes the required history check unavailable."""
        return _HistoryUnavailableCursor(self._connection.cursor())  # type: ignore[attr-defined]

    def set_session(self, *, readonly: bool, autocommit: bool) -> None:
        """Delegate the evaluator's read-only transaction posture."""
        self._connection.set_session(readonly=readonly, autocommit=autocommit)  # type: ignore[attr-defined]

    def rollback(self) -> None:
        """Delegate evaluator transaction cleanup."""
        self._connection.rollback()  # type: ignore[attr-defined]


def _migration_history(target_url: str) -> tuple[tuple[str, str], ...]:
    """Read the exact disposable provider history for no-mutation comparison."""
    connection = connect_owned_attested(target_url)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT version, name FROM supabase_migrations.schema_migrations ORDER BY version")
            return tuple((str(version), str(name)) for version, name in cursor.fetchall())
    finally:
        connection.close()


def _execute_operator_sql(target_url: str, statement: object, parameters: tuple[object, ...] = ()) -> None:
    """Apply or restore one deliberate disposable drift fixture."""
    connection = connect_owned_attested(target_url)
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(statement, parameters)  # type: ignore[arg-type]
    finally:
        connection.close()


def _replace_migration_history(target_url: str, history: tuple[tuple[str, str], ...]) -> None:
    """Replace only disposable provider-history rows for adoption-prefix calibration."""
    connection = connect_owned_attested(target_url)
    try:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM supabase_migrations.schema_migrations")
            cursor.executemany(
                "INSERT INTO supabase_migrations.schema_migrations (version, statements, name) "
                "VALUES (%s, ARRAY[]::text[], %s)",
                history,
            )
        connection.commit()
    finally:
        connection.close()


def _verify_hosted_adoption_prefix(
    target_url: str,
    manifest: LedgerManifest,
    profile: str,
    runtime_check: Callable[[], None],
) -> None:
    """Prove every canonical marker accepts only its exact preceding hosted prefix."""

    def evaluate_marker(marker: MigrationEntry) -> DriftReport:
        """Evaluate one marker through a fresh read-only connection."""
        connection = connect_owned_attested(target_url)
        try:
            return evaluate_profile_drift(
                connection,
                manifest,
                profile,
                "hosted-legacy-v1",
                "hosted",
                runtime_check=runtime_check,
                adoption_timestamp=marker.timestamp,
            )
        finally:
            connection.close()

    selected = manifest.migrations_for_profile(profile)
    history_before = _migration_history(target_url)
    receipts = tuple(
        (str(receipt["timestamp"]), str(receipt["name"]))
        for receipt in manifest.data["lineages"]["hosted-legacy-v1"]["receipts"]
    )
    adopted_history = receipts
    _replace_migration_history(target_url, adopted_history)
    try:
        for marker in selected:
            adoption = evaluate_marker(marker)
            assert adoption.status == EVALUATION_INCOMPLETE, adoption.as_public_dict()
            assert adoption.history == CHECK_PASSED, adoption.as_public_dict()
            assert OUTSIDE_MANAGED_SCOPE in adoption.reason_codes
            assert _migration_history(target_url) == adopted_history
            adopted_history += ((marker.timestamp, marker.filename[15:-4]),)
            _replace_migration_history(target_url, adopted_history)
    finally:
        _replace_migration_history(target_url, history_before)
    assert _migration_history(target_url) == history_before


def _verify_history_and_catalog_drift(
    target_url: str,
    manifest: LedgerManifest,
    profile: str,
    runtime_check: Callable[[], None],
) -> None:
    """Prove provider-history/catalog classification and unavailable priority."""
    selected = manifest.migrations_for_profile(profile)
    original_version = selected[0].timestamp
    changed_version = "20991231235959"
    _execute_operator_sql(
        target_url,
        "UPDATE supabase_migrations.schema_migrations SET version = %s WHERE version = %s",
        (changed_version, original_version),
    )
    try:
        history_drift = _evaluate_drift(target_url, manifest, profile, runtime_check)
        assert history_drift.status == DRIFT_DETECTED
        assert history_drift.primary_category == LEDGER_HISTORY_MISMATCH
    finally:
        _execute_operator_sql(
            target_url,
            "UPDATE supabase_migrations.schema_migrations SET version = %s WHERE version = %s",
            (original_version, changed_version),
        )

    table_name = sorted(_expected_tables(profile))[0]
    _execute_operator_sql(
        target_url,
        sql.SQL("ALTER TABLE {} ADD COLUMN cq03c_unrecorded INTEGER").format(sql.Identifier("public", table_name)),
    )
    try:
        catalog_drift = _evaluate_drift(target_url, manifest, profile, runtime_check)
        assert catalog_drift.status == DRIFT_DETECTED
        assert catalog_drift.primary_category == PROVIDER_SCHEMA_DRIFT
        connection = connect_owned_attested(target_url)
        try:
            incomplete_history = evaluate_profile_drift(
                _HistoryUnavailableConnection(connection),  # type: ignore[arg-type]
                manifest,
                profile,
                "fresh-v1",
                "loopback",
                runtime_check=runtime_check,
            )
        finally:
            connection.close()
        assert incomplete_history.status == EVALUATION_INCOMPLETE
        assert incomplete_history.primary_category is None
        assert HIGHER_PRIORITY_CHECK_NOT_EVALUATED in incomplete_history.reason_codes
    finally:
        _execute_operator_sql(
            target_url,
            sql.SQL("ALTER TABLE {} DROP COLUMN cq03c_unrecorded").format(sql.Identifier("public", table_name)),
        )


def _verify_profile_drift_contract(
    engine: sqlalchemy.Engine,
    target_url: str,
    manifest: LedgerManifest,
    profile: str,
) -> None:
    """Prove clean, primary-category, incomplete, and no-mutation behavior."""

    def runtime_check() -> None:
        """Convert completed compatibility failures to the drift callback contract."""
        try:
            _verify_operator_contract(engine, target_url, profile)
        except SchemaCompatibilityError as exc:
            raise RuntimeCompatibilityMismatch from exc

    clean_before = _evaluate_drift(target_url, manifest, profile, runtime_check)
    assert clean_before.status == PASS, f"clean catalog digest for {profile}: {clean_before.actual_catalog_digest}"
    history_before = _migration_history(target_url)

    _verify_history_and_catalog_drift(target_url, manifest, profile, runtime_check)

    if "graph" in EXPECTED_PROFILES[profile]:
        owner_role = f"fdbt_{invocation_id()}_cq03c_owner_{uuid4().hex[:8]}"
        _execute_operator_sql(target_url, sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(owner_role)))
        try:
            _execute_operator_sql(
                target_url,
                sql.SQL("ALTER FUNCTION public.grac_v1_reject_mutation() OWNER TO {}").format(
                    sql.Identifier(owner_role)
                ),
            )
            owner_drift = _evaluate_drift(target_url, manifest, profile, runtime_check)
            assert owner_drift.status == DRIFT_DETECTED
            assert owner_drift.primary_category == PROVIDER_SCHEMA_DRIFT
        finally:
            try:
                _execute_operator_sql(
                    target_url,
                    sql.SQL("ALTER FUNCTION public.grac_v1_reject_mutation() OWNER TO CURRENT_USER"),
                )
            finally:
                _execute_operator_sql(target_url, sql.SQL("DROP ROLE {}").format(sql.Identifier(owner_role)))

    def incompatible_runtime() -> None:
        """Represent one completed required-invariant mismatch."""
        raise RuntimeCompatibilityMismatch

    runtime_drift = _evaluate_drift(target_url, manifest, profile, incompatible_runtime)
    assert runtime_drift.status == DRIFT_DETECTED
    assert runtime_drift.primary_category == RUNTIME_COMPATIBILITY_MISMATCH

    _execute_operator_sql(target_url, "CREATE TABLE public.cq03c_unknown_scope (id INTEGER PRIMARY KEY)")
    try:
        incomplete = _evaluate_drift(target_url, manifest, profile, runtime_check)
        assert incomplete.status == EVALUATION_INCOMPLETE
        assert incomplete.primary_category is None
        assert incomplete.unknown_count == 3
    finally:
        _execute_operator_sql(target_url, "DROP TABLE public.cq03c_unknown_scope")

    clean_after = _evaluate_drift(target_url, manifest, profile, runtime_check)
    assert clean_after.status == PASS, clean_after.as_public_dict()
    assert clean_after.expected_catalog_digest == clean_before.expected_catalog_digest
    assert clean_after.actual_catalog_digest == clean_before.actual_catalog_digest
    assert _migration_history(target_url) == history_before

    _verify_hosted_adoption_prefix(target_url, manifest, profile, runtime_check)


def _verify_graph_data_contract(engine: sqlalchemy.Engine, profile: str) -> None:
    """Exercise raw-writer defaults and append-only GRAC guards on ledger-built PostgreSQL."""
    if "graph" not in EXPECTED_PROFILES[profile]:
        return
    with engine.begin() as connection:
        connection.execute(
            sqlalchemy.text(
                "INSERT INTO assets (id, symbol, name, asset_class, sector, price, currency) "
                "VALUES ('RAW_A', 'RA', 'Raw A', 'equity', 'Test', 1.0, 'USD'), "
                "('RAW_B', 'RB', 'Raw B', 'equity', 'Test', 2.0, 'USD')"
            )
        )
        connection.execute(
            sqlalchemy.text(
                "INSERT INTO asset_relationships "
                "(source_asset_id, target_asset_id, relationship_type, strength) "
                "VALUES ('RAW_A', 'RAW_B', 'raw_default', 0.5)"
            )
        )
        assert (
            connection.execute(
                sqlalchemy.text(
                    "SELECT bidirectional FROM asset_relationships "
                    "WHERE source_asset_id = 'RAW_A' AND target_asset_id = 'RAW_B'"
                )
            ).scalar_one()
            is False
        )
        connection.execute(
            sqlalchemy.text(
                "INSERT INTO relationship_evidence "
                "(id, source_ref, content_sha256, media_type, visibility, custody_id, recorded_at) "
                "VALUES ('RAW_EVIDENCE', 'raw', :digest, 'text/plain', 'internal', 'raw', now())"
            ),
            {"digest": "a" * 64},
        )

    immutable_evidence_update = sqlalchemy.text(
        "UPDATE relationship_evidence SET source_ref = 'changed' WHERE id = 'RAW_EVIDENCE'"
    )
    with engine.connect() as connection:
        with pytest.raises(sqlalchemy.exc.DBAPIError):
            connection.execute(immutable_evidence_update)


def _verify_capability_runtime(
    base_url: str,
    target_url: str,
    database_name: str,
    profile: str,
    password: str,
    runtime_engines: list[sqlalchemy.Engine],
    runtime_logins: list[str],
) -> None:
    """Verify selected capability grants and deliberate authority drift."""
    capabilities = _profile_capabilities(profile)
    if not capabilities:
        return
    login_name = "fardb_login_graph" if "graph" in capabilities else "fardb_login_coordination"
    capability_roles = tuple(
        RUNTIME_CAPABILITY_ROLES[capability] for capability in ("graph", "coordination") if capability in capabilities
    )
    runtime_logins.append(login_name)
    _create_runtime_login(base_url, login_name, capability_roles, password)
    engine = sqlalchemy.create_engine(_runtime_url(target_url, login_name, password), future=True)
    runtime_engines.append(engine)

    verify_database_schema(engine, required_capabilities=capabilities)
    verify_runtime_database_authority(engine, required_capabilities=capabilities)
    _set_runtime_schema_create(target_url, login_name, enabled=True)
    try:
        with pytest.raises(SchemaCompatibilityError, match="retains schema-migration authority"):
            verify_runtime_database_authority(engine, required_capabilities=capabilities)
    finally:
        _set_runtime_schema_create(target_url, login_name, enabled=False)
    verify_runtime_database_authority(engine, required_capabilities=capabilities)

    if profile == "combined":
        _set_runtime_table_select(target_url, login_name, "user_credentials", enabled=True)
        try:
            with pytest.raises(SchemaCompatibilityError, match="cross-profile authority"):
                verify_runtime_database_authority(engine, required_capabilities=capabilities)
        finally:
            _set_runtime_table_select(target_url, login_name, "user_credentials", enabled=False)
        verify_runtime_database_authority(engine, required_capabilities=capabilities)

    if "graph" in capabilities:
        _verify_resource_authority_runtime_and_immutability(engine, target_url, login_name, password)
        _verify_resource_authority_negative_probes(engine, target_url, capabilities)


def _verify_zero_capability_runtime(
    base_url: str,
    target_url: str,
    database_name: str,
    profile: str,
    password: str,
    runtime_engines: list[sqlalchemy.Engine],
    runtime_logins: list[str],
) -> None:
    """Prove a no-capability login cannot retain direct managed-relation grants."""
    if "graph" not in EXPECTED_PROFILES[profile]:
        return
    login_name = f"fdbt_{invocation_id()}_zero_{uuid4().hex[:8]}"
    runtime_logins.append(login_name)
    _create_runtime_login(base_url, login_name, (), password)
    engine = sqlalchemy.create_engine(_runtime_url(target_url, login_name, password), future=True)
    runtime_engines.append(engine)

    verify_runtime_database_authority(engine)
    _set_runtime_table_select(target_url, login_name, "assets", enabled=True)
    try:
        with pytest.raises(SchemaCompatibilityError, match="runtime login grants are incompatible on assets"):
            verify_runtime_database_authority(engine)
    finally:
        _set_runtime_table_select(target_url, login_name, "assets", enabled=False)
    verify_runtime_database_authority(engine)


def _verify_auth_runtime(
    base_url: str,
    target_url: str,
    database_name: str,
    profile: str,
    password: str,
    runtime_logins: list[str],
) -> None:
    """Verify auth runtime authority, including table and view cross-profile drift."""
    if "auth" not in EXPECTED_PROFILES[profile]:
        return
    login_name = "fardb_login_auth"
    runtime_logins.append(login_name)
    _create_runtime_login(base_url, login_name, (AUTH_RUNTIME_ROLE,), password)
    runtime_url = _runtime_url(target_url, login_name, password)

    with bind_database_url(runtime_url):
        verify_schema_compatibility()
        verify_runtime_authority()
    _set_runtime_schema_create(target_url, login_name, enabled=True)
    try:
        with (
            bind_database_url(runtime_url),
            pytest.raises(SchemaCompatibilityError, match="retains schema-migration authority"),
        ):
            verify_runtime_authority()
    finally:
        _set_runtime_schema_create(target_url, login_name, enabled=False)
    with bind_database_url(runtime_url):
        verify_runtime_authority()

    if profile == "combined":
        _set_runtime_table_select(target_url, login_name, "assets", enabled=True)
        try:
            with bind_database_url(runtime_url), pytest.raises(SchemaCompatibilityError, match="cross-profile"):
                verify_runtime_authority()
        finally:
            _set_runtime_table_select(target_url, login_name, "assets", enabled=False)
        with bind_database_url(runtime_url):
            verify_runtime_authority()
    elif profile == "auth":
        _set_auth_cross_profile_view(target_url, login_name, enabled=True)
        try:
            with bind_database_url(runtime_url), pytest.raises(SchemaCompatibilityError, match="cross-profile"):
                verify_runtime_authority()
        finally:
            _set_auth_cross_profile_view(target_url, login_name, enabled=False)
        with bind_database_url(runtime_url):
            verify_runtime_authority()


@pytest.mark.parametrize("profile", ["auth", "graph", "coordination", "combined"])
def test_clean_profile_build_and_history(profile: str) -> None:
    """Each profile builds exactly its tables and ordered history from empty PostgreSQL."""
    base_url = _ephemeral_postgres_url()
    database_name = f"cq03b_{profile}_{uuid4().hex[:12]}"
    target_url = _database_url(base_url, database_name)
    manifest = load_and_validate_manifest()
    logical_targets = LOGICAL_TARGET_ORDER if profile == "combined" else (profile,)
    target = PlannedTarget(
        logical_targets=logical_targets,
        profile=profile,
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=target_url,
    )

    _bootstrap_roles_and_create_database(base_url, database_name)
    operator_engine = None
    runtime_engines: list[sqlalchemy.Engine] = []
    runtime_logins: list[str] = []
    try:
        with ContainerCliRunner(target_url) as runner:
            apply_profile_to_database(target, manifest, runner=runner)
            if profile in ("graph", "combined"):
                _capture_membership_catalog(target_url, profile)
            verify_applied_profile(target_url, manifest, profile)
            # A second projection must be an exact no-op, not a second history identity.
            apply_profile_to_database(target, manifest, runner=runner)
            verify_applied_profile(target_url, manifest, profile)

        operator_engine = create_attested_engine(target_url, future=True)
        _assert_profile_catalog(operator_engine, manifest, profile)
        _verify_operator_contract(operator_engine, target_url, profile)
        _verify_profile_drift_contract(operator_engine, target_url, manifest, profile)
        _verify_graph_data_contract(operator_engine, profile)
        password = f"cq03b-{uuid4().hex}"
        _verify_capability_runtime(
            base_url,
            target_url,
            database_name,
            profile,
            password,
            runtime_engines,
            runtime_logins,
        )
        _verify_zero_capability_runtime(
            base_url,
            target_url,
            database_name,
            profile,
            password,
            runtime_engines,
            runtime_logins,
        )
        _verify_auth_runtime(base_url, target_url, database_name, profile, password, runtime_logins)
    finally:
        for runtime_engine in runtime_engines:
            runtime_engine.dispose()
        if operator_engine is not None:
            operator_engine.dispose()
        try:
            _drop_database(base_url, database_name)
        finally:
            for runtime_login in runtime_logins:
                _drop_runtime_login(base_url, runtime_login)


def test_collection_only_runner_rejects_disposable_owner_on_hosted_scope(tmp_path: Path, monkeypatch) -> None:
    """The collection runner consumes once and rejects a local owner in hosted scope."""
    base_url = _ephemeral_postgres_url()
    database_name = f"cq03d_collect_{uuid4().hex[:12]}"
    target_url = _database_url(base_url, database_name)
    manifest = load_and_validate_manifest()
    target = PlannedTarget(
        logical_targets=LOGICAL_TARGET_ORDER,
        profile="combined",
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=target_url,
    )
    _bootstrap_roles_and_create_database(base_url, database_name)
    runtime_logins: list[str] = []
    try:
        with ContainerCliRunner(target_url) as runner:
            apply_profile_to_database(target, manifest, runner=runner)
        auth_login = "fardb_login_auth"
        graph_login = "fardb_login_graph"
        auth_password = f"cq03d-{uuid4().hex}"
        graph_password = f"cq03d-{uuid4().hex}"
        runtime_logins.extend((auth_login, graph_login))
        _create_runtime_login(base_url, auth_login, (AUTH_RUNTIME_ROLE,), auth_password)
        _create_runtime_login(
            base_url,
            graph_login,
            (RUNTIME_CAPABILITY_ROLES["graph"], RUNTIME_CAPABILITY_ROLES["coordination"]),
            graph_password,
        )

        receipts = tuple(
            (str(receipt["timestamp"]), str(receipt["name"]))
            for receipt in manifest.data["lineages"]["hosted-legacy-v1"]["receipts"]
        )
        _replace_migration_history(target_url, receipts)
        before_history = _migration_history(target_url)
        identity_connection = connect_owned_attested(target_url)
        try:
            with identity_connection.cursor() as cursor:
                cursor.execute(
                    "SELECT oid::text FROM pg_catalog.pg_database WHERE datname = pg_catalog.current_database()"
                )
                database_id = str(cursor.fetchone()[0])
        finally:
            identity_connection.close()

        project_ref = "abcdefghijklmnopqrst"
        canonical_identity = (postgresql_preflight.TARGET_ADAPTER_ID, project_ref, database_id)
        fingerprint = target_fingerprint(*canonical_identity)
        binding_path = tmp_path / "target-bindings.json"
        binding_path.write_text(
            json.dumps(
                {
                    "binding_version": TARGET_BINDING_VERSION,
                    "manifest_sha256": manifest.sha256,
                    "target_fingerprint_algorithm": TARGET_FINGERPRINT_ALGORITHM,
                    "targets": [
                        {
                            "logical_target": component,
                            "profile": "combined",
                            "lineage": "hosted-legacy-v1",
                            "execution_class": "hosted",
                            "identity_assurance": "operator-attested-immutable-v1",
                            "adapter_id": canonical_identity[0],
                            "authority_namespace_id": canonical_identity[1],
                            "database_id": canonical_identity[2],
                        }
                        for component in LOGICAL_TARGET_ORDER
                    ],
                }
            ),
            encoding="utf-8",
        )
        binding_path.chmod(0o600)

        def write_authorization(name: str, bound_fingerprint: str = fingerprint) -> Path:
            """Write a fresh disposable-only Stage 1 approval for this target fixture."""
            authorization_path = tmp_path / name
            authorization_path.write_text(
                json.dumps(
                    {
                        "version": postgresql_preflight.COLLECTION_AUTHORIZATION_VERSION,
                        "state": "unused",
                        "repository_sha": "1" * 40,
                        "manifest_sha256": manifest.sha256,
                        "profile": "combined",
                        "lineage": "hosted-legacy-v1",
                        "target_fingerprint_algorithm": TARGET_FINGERPRINT_ALGORITHM,
                        "target_fingerprint": bound_fingerprint,
                        "migration_timestamp": postgresql_preflight.COLLECTION_MARKER,
                        "expected_catalog_digest": manifest.catalog_digest_for_profile("combined"),
                        "operator": "disposable-test-operator",
                        "ratifier": "disposable-test-ratifier",
                        "approved_at": "2020-01-01T00:00:00Z",
                        "expires_at": "2099-01-01T00:00:00Z",
                        "scope": "read-only-evidence-collection",
                    }
                ),
                encoding="utf-8",
            )
            authorization_path.chmod(0o600)
            return authorization_path

        authorization_path = write_authorization("collection-authorization.json")
        monkeypatch.setattr(postgresql_preflight, "_repository_sha", lambda: "1" * 40)
        monkeypatch.setattr(
            postgresql_preflight,
            "_supabase_route_identity",
            lambda value: postgresql_preflight.RouteIdentity(value, project_ref),
        )
        monkeypatch.setenv(postgresql_preflight.TARGET_BINDINGS_ENV, str(binding_path))
        monkeypatch.setenv(postgresql_preflight.INSPECTION_DATABASE_URL_ENV, target_url)
        monkeypatch.setenv(
            postgresql_preflight.RUNTIME_DATABASE_URL_ENVS["auth"],
            _runtime_url(target_url, auth_login, auth_password),
        )
        graph_runtime_url = _runtime_url(target_url, graph_login, graph_password)
        monkeypatch.setenv(postgresql_preflight.RUNTIME_DATABASE_URL_ENVS["graph"], graph_runtime_url)
        monkeypatch.setenv(postgresql_preflight.RUNTIME_DATABASE_URL_ENVS["coordination"], graph_runtime_url)

        # Both runners load the unused record before either competes for its lock.
        real_loader = postgresql_preflight.load_collection_authorization
        loaded = Barrier(2)

        def synchronize_load(path: Path, selected_manifest: LedgerManifest):
            """Ensure competing disposable invocations both begin from the same unused record."""
            authorization = real_loader(path, selected_manifest)
            loaded.wait(timeout=30)
            return authorization

        monkeypatch.setattr(postgresql_preflight, "load_collection_authorization", synchronize_load)

        def collect_once():
            """Return the bounded runner result or expected single-use rejection."""
            try:
                return postgresql_preflight.run_collection(authorization_path)
            except postgresql_preflight.PreflightContractError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = [
                future.result(timeout=120) for future in (executor.submit(collect_once), executor.submit(collect_once))
            ]
        reports = [outcome for outcome in outcomes if not isinstance(outcome, Exception)]
        rejected = [outcome for outcome in outcomes if isinstance(outcome, postgresql_preflight.PreflightContractError)]

        assert len(reports) == len(rejected) == 1
        report = reports[0]
        assert report.status == EVALUATION_INCOMPLETE, json.dumps(report.as_public_dict(), sort_keys=True)
        assert OUTSIDE_MANAGED_SCOPE in report.reason_codes
        assert str(rejected[0]) == postgresql_preflight.PERMIT_INVALID
        assert report.identity == CHECK_PASSED
        assert report.history == CHECK_PASSED
        assert report.catalog == NOT_EVALUATED
        assert report.runtime_compatibility == CHECK_PASSED
        assert report.runtime_authority == NOT_EVALUATED
        assert report.required_check_count == 5
        assert report.evaluated_check_count == 3
        # Missing legacy inventory, incomplete extension inventory, and the disposable plpgsql owner.
        assert report.unknown_count == 3
        assert report.history_timestamp_count == 6
        assert "migration_parity" not in report.as_public_dict()
        assert report.expected_catalog_digest is report.actual_catalog_digest is None
        assert json.loads(authorization_path.read_text(encoding="utf-8"))["state"] == "consumed"

        # A failed first connection consumes a separate approval before trying to connect.
        monkeypatch.setattr(postgresql_preflight, "load_collection_authorization", real_loader)
        failed_path = write_authorization("failed-connection-authorization.json")
        parsed_target = urlsplit(target_url)
        monkeypatch.setenv(
            postgresql_preflight.INSPECTION_DATABASE_URL_ENV,
            urlunsplit((parsed_target.scheme, "127.0.0.1:1", parsed_target.path, parsed_target.query, "")),
        )
        with pytest.raises(postgresql_preflight.TargetIdentityError):
            postgresql_preflight.run_collection(failed_path)
        assert json.loads(failed_path.read_text(encoding="utf-8"))["state"] == "consumed"
        monkeypatch.setenv(postgresql_preflight.INSPECTION_DATABASE_URL_ENV, target_url)

        # A bound-but-wrong database OID fails on live identity before drift evidence starts.
        mismatch_database_id = str(int(database_id) + 1)
        mismatch_identity = (postgresql_preflight.TARGET_ADAPTER_ID, project_ref, mismatch_database_id)
        mismatch_fingerprint = target_fingerprint(*mismatch_identity)
        binding_document = json.loads(binding_path.read_text(encoding="utf-8"))
        for binding in binding_document["targets"]:
            binding["database_id"] = mismatch_database_id
        binding_path.write_text(json.dumps(binding_document), encoding="utf-8")
        binding_path.chmod(0o600)
        mismatch_path = write_authorization("identity-mismatch-authorization.json", mismatch_fingerprint)

        def fail_if_drift_runs(*_args, **_kwargs):
            """Prove no history, catalog, compatibility, or authority stage follows mismatch."""
            pytest.fail("identity mismatch must stop before later evidence queries")

        monkeypatch.setattr(postgresql_preflight, "evaluate_profile_drift", fail_if_drift_runs)
        monkeypatch.setattr(postgresql_preflight, "_runtime_authority", fail_if_drift_runs)
        with pytest.raises(postgresql_preflight.TargetIdentityError):
            postgresql_preflight.run_collection(mismatch_path)
        assert json.loads(mismatch_path.read_text(encoding="utf-8"))["state"] == "consumed"
        assert _migration_history(target_url) == before_history
    finally:
        try:
            _drop_database(base_url, database_name)
        finally:
            for runtime_login in runtime_logins:
                _drop_runtime_login(base_url, runtime_login)


def _execute_runtime_tx(runtime_engine: sqlalchemy.Engine, stmt: str) -> None:
    """Execute one SQL statement in a dedicated runtime transaction."""
    with runtime_engine.begin() as conn:
        conn.execute(sqlalchemy.text(stmt))


def _verify_resource_authority_valid_inserts(runtime_engine: sqlalchemy.Engine) -> None:
    """Seed parents and verify committed assertion and evidence bindings through the restricted runtime role."""
    with runtime_engine.begin() as conn:
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO relationship_assertions "
                "(id, predicate_id, subject_id, object_id, method_id, proposition, "
                "confidence_status, effective_from, recorded_at) VALUES "
                "('ra-shared', 'p@1', 'RAW_A', 'RAW_B', 'm@1', 'Shared prop', 'not_assessed', now(), now()), "
                "('ra-priv', 'p@1', 'RAW_A', 'RAW_B', 'm@1', 'Private prop', 'not_assessed', now(), now()), "
                "('ra-race', 'p@1', 'RAW_A', 'RAW_B', 'm@1', 'Race prop', 'not_assessed', now(), now())"
            )
        )
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO assertion_resource_authority "
                "(assertion_id, resource_class, owner_tenant_id, classified_by, classification_source) VALUES "
                "('ra-shared', 'shared', NULL, 'platform-op', 'c2:shared'), "
                "('ra-priv', 'tenant_private', 'tenant-alpha', 'alpha-op', 'c2:private')"
            )
        )
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO evidence_resource_authority "
                "(evidence_id, resource_class, owner_tenant_id, classified_by, classification_source) VALUES "
                "('RAW_EVIDENCE', 'tenant_private', 'tenant-alpha', 'alpha-op', 'c2:evidence')"
            )
        )

    # Read back committed assertion and evidence bindings in a fresh runtime transaction.
    with runtime_engine.connect() as conn:
        assertion_rows = conn.execute(
            sqlalchemy.text(
                "SELECT assertion_id, resource_class, owner_tenant_id, classified_by, "
                "classification_source, created_at "
                "FROM assertion_resource_authority ORDER BY assertion_id"
            )
        ).all()
        assert [(row[0], row[1], row[2], row[3], row[4]) for row in assertion_rows] == [
            ("ra-priv", "tenant_private", "tenant-alpha", "alpha-op", "c2:private"),
            ("ra-shared", "shared", None, "platform-op", "c2:shared"),
        ]
        assert all(row[5] is not None for row in assertion_rows)

        evidence_rows = conn.execute(
            sqlalchemy.text(
                "SELECT evidence_id, resource_class, owner_tenant_id, classified_by, "
                "classification_source, created_at "
                "FROM evidence_resource_authority ORDER BY evidence_id"
            )
        ).all()
        assert [(row[0], row[1], row[2], row[3], row[4]) for row in evidence_rows] == [
            ("RAW_EVIDENCE", "tenant_private", "tenant-alpha", "alpha-op", "c2:evidence"),
        ]
        assert all(row[5] is not None for row in evidence_rows)


def _verify_resource_authority_rollbacks(runtime_engine: sqlalchemy.Engine) -> None:
    """Verify rolled-back assertion and evidence parent+binding transactions persist zero rows."""
    with runtime_engine.connect() as conn:
        tx = conn.begin()
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO relationship_assertions "
                "(id, predicate_id, subject_id, object_id, method_id, proposition, "
                "confidence_status, effective_from, recorded_at) VALUES "
                "('ra-rb', 'p@1', 'RAW_A', 'RAW_B', 'm@1', 'Rollback', 'not_assessed', now(), now())"
            )
        )
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO assertion_resource_authority "
                "(assertion_id, resource_class, owner_tenant_id, classified_by, classification_source) "
                "VALUES ('ra-rb', 'shared', NULL, 'op', 'rb')"
            )
        )
        tx.rollback()
        assert (
            conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM relationship_assertions WHERE id = 'ra-rb'")
            ).scalar_one()
            == 0
        )
        assert (
            conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM assertion_resource_authority WHERE assertion_id = 'ra-rb'")
            ).scalar_one()
            == 0
        )

    with runtime_engine.connect() as conn:
        ev_tx = conn.begin()
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO relationship_evidence "
                "(id, source_ref, content_sha256, media_type, visibility, custody_id, recorded_at) "
                "VALUES ('ev-rb', 'rb', :digest, 'text/plain', 'internal', 'rb', now())"
            ),
            {"digest": "c" * 64},
        )
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO evidence_resource_authority "
                "(evidence_id, resource_class, owner_tenant_id, classified_by, classification_source) "
                "VALUES ('ev-rb', 'tenant_private', 'tenant-alpha', 'op', 'rb')"
            )
        )
        ev_tx.rollback()
        assert (
            conn.execute(sqlalchemy.text("SELECT COUNT(*) FROM relationship_evidence WHERE id = 'ev-rb'")).scalar_one()
            == 0
        )
        assert (
            conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM evidence_resource_authority WHERE evidence_id = 'ev-rb'")
            ).scalar_one()
            == 0
        )


def _verify_resource_authority_denied_mutations(runtime_engine: sqlalchemy.Engine, target_url: str) -> None:
    """Verify restricted runtime mutations, unauthorized GRANTs, and privileged owner mutations fail."""
    denied_runtime_sql = (
        (
            "INSERT INTO assertion_resource_authority "
            "(assertion_id, resource_class, owner_tenant_id, classified_by, classification_source) "
            "VALUES ('ra-race', 'tenant_private', 'BadTenant', 'op', 'src')"
        ),
        (
            "INSERT INTO assertion_resource_authority "
            "(assertion_id, resource_class, owner_tenant_id, classified_by, classification_source) "
            "VALUES ('missing-parent', 'shared', NULL, 'op', 'src')"
        ),
        (
            "INSERT INTO assertion_resource_authority "
            "(assertion_id, resource_class, owner_tenant_id, classified_by, classification_source) "
            "VALUES ('ra-priv', 'shared', NULL, 'attacker', 'src') "
            "ON CONFLICT (assertion_id) DO UPDATE SET resource_class = 'shared', owner_tenant_id = NULL"
        ),
        "UPDATE assertion_resource_authority SET owner_tenant_id = 'tenant-beta' WHERE assertion_id = 'ra-priv'",
        "UPDATE assertion_resource_authority SET assertion_id = 'ra-priv' WHERE assertion_id = 'ra-priv'",
        "DELETE FROM assertion_resource_authority WHERE assertion_id = 'ra-priv'",
        "TRUNCATE TABLE assertion_resource_authority",
        "SELECT assertion_id FROM assertion_resource_authority WHERE assertion_id = 'ra-priv' FOR UPDATE",
    )
    for stmt in denied_runtime_sql:
        with pytest.raises(sqlalchemy.exc.DBAPIError):
            _execute_runtime_tx(runtime_engine, stmt)

    with runtime_engine.begin() as conn:
        for table_name in ("assertion_resource_authority", "evidence_resource_authority"):
            conn.execute(sqlalchemy.text(f"GRANT SELECT ON TABLE public.{table_name} TO PUBLIC"))
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT has_table_privilege('public', :rel, 'SELECT')"),
                    {"rel": f"public.{table_name}"},
                ).scalar_one()
                is False
            )

    for owner_stmt in (
        "UPDATE assertion_resource_authority SET owner_tenant_id = 'tenant-beta' WHERE assertion_id = 'ra-priv'",
        "DELETE FROM assertion_resource_authority WHERE assertion_id = 'ra-priv'",
        "TRUNCATE TABLE assertion_resource_authority",
        "UPDATE evidence_resource_authority SET owner_tenant_id = 'tenant-beta' WHERE evidence_id = 'RAW_EVIDENCE'",
        "DELETE FROM evidence_resource_authority WHERE evidence_id = 'RAW_EVIDENCE'",
        "TRUNCATE TABLE evidence_resource_authority",
    ):
        with pytest.raises(psycopg2.Error):
            _execute_operator_sql(target_url, owner_stmt)


def _wait_for_pg_lock_contention(target_url: str, holder_pid: int, contender_pid: int, timeout_s: float = 5.0) -> bool:
    """Poll pg_stat_activity until PostgreSQL reports contender_pid waiting on holder_pid's lock."""
    deadline = time.monotonic() + timeout_s
    observer = connect_owned_attested(target_url)
    observer.autocommit = True
    try:
        while time.monotonic() < deadline:
            with observer.cursor() as cur:
                cur.execute(
                    "SELECT wait_event_type, wait_event, %s = ANY(pg_blocking_pids(pid)) "
                    "FROM pg_stat_activity WHERE pid = %s",
                    (holder_pid, contender_pid),
                )
                row = cur.fetchone()
            if row is not None and row[0] == "Lock" and bool(row[2]):
                return True
            time.sleep(0.025)
        return False
    finally:
        observer.close()


def _verify_resource_authority_concurrent_insert(
    runtime_engine: sqlalchemy.Engine,
    target_url: str,
    login_name: str,
    password: str,
) -> None:
    """Verify overlapping inserts to the same PK contend on PostgreSQL locks and commit exactly one binding."""
    runtime_url = _runtime_url(target_url, login_name, password)
    bounded_options = "-c statement_timeout=15000 -c lock_timeout=10000"
    contender_ready = Event()
    state_lock = Lock()
    worker_state: dict[str, object] = {"conn": None, "pid": None, "outcome": None, "error": None}

    def _contender_insert() -> None:
        """Attempt conflicting insert on a bounded connection while holder's transaction stays open."""
        conn_b = None
        try:
            conn_b = psycopg2.connect(runtime_url, connect_timeout=5, options=bounded_options)
            with conn_b.cursor() as cur:
                cur.execute("SELECT pg_backend_pid()")
                pid_b = int(cur.fetchone()[0])
            with state_lock:
                worker_state["conn"] = conn_b
                worker_state["pid"] = pid_b
            contender_ready.set()
            with conn_b.cursor() as cur:
                cur.execute(
                    "INSERT INTO assertion_resource_authority "
                    "(assertion_id, resource_class, owner_tenant_id, classified_by, classification_source) "
                    "VALUES (%s, 'tenant_private', %s, %s, 'race-test')",
                    ("ra-race", "tenant-beta", "actor-tenant-beta"),
                )
            conn_b.commit()
            with state_lock:
                worker_state["outcome"] = "tenant-beta"
        except psycopg2.errors.UniqueViolation:
            if conn_b is not None and not conn_b.closed:
                conn_b.rollback()
            with state_lock:
                worker_state["outcome"] = "conflict"
        except Exception as exc:  # noqa: BLE001 - propagate unexpected worker error to test thread
            if conn_b is not None and not conn_b.closed:
                try:
                    conn_b.rollback()
                except psycopg2.Error:
                    pass
            with state_lock:
                worker_state["error"] = exc
            contender_ready.set()
        finally:
            with state_lock:
                worker_state["conn"] = None
            if conn_b is not None and not conn_b.closed:
                conn_b.close()

    conn_a = psycopg2.connect(runtime_url, connect_timeout=5, options=bounded_options)
    worker = Thread(target=_contender_insert, name="c2-race-contender")
    committed = False
    try:
        with conn_a.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            holder_pid = int(cur.fetchone()[0])
            cur.execute(
                "INSERT INTO assertion_resource_authority "
                "(assertion_id, resource_class, owner_tenant_id, classified_by, classification_source) "
                "VALUES (%s, 'tenant_private', %s, %s, 'race-test')",
                ("ra-race", "tenant-alpha", "actor-tenant-alpha"),
            )

        worker.start()
        assert contender_ready.wait(timeout=10), "contender worker did not connect before deadline"
        with state_lock:
            contender_pid = worker_state["pid"]
            early_error = worker_state["error"]
        assert early_error is None, f"contender failed before insert: {early_error!r}"
        assert isinstance(contender_pid, int)

        # Hold transaction A open until PostgreSQL confirms transaction B is blocked on A's PK lock.
        assert _wait_for_pg_lock_contention(
            target_url, holder_pid, contender_pid
        ), "expected PostgreSQL lock contention between overlapping PK inserts"

        conn_a.commit()
        committed = True

        worker.join(timeout=15)
        assert not worker.is_alive(), "contender worker exceeded deadline after holder commit"
        with state_lock:
            assert worker_state["error"] is None, f"unexpected contender error: {worker_state['error']!r}"
            assert worker_state["outcome"] == "conflict"
    finally:
        if not committed and not conn_a.closed:
            try:
                conn_a.rollback()
            except psycopg2.Error:
                pass
        if not conn_a.closed:
            conn_a.close()
        if worker.is_alive():
            with state_lock:
                live_conn_b = worker_state["conn"]
            if live_conn_b is not None:
                try:
                    live_conn_b.cancel()  # type: ignore[attr-defined]
                except psycopg2.Error:
                    pass
            worker.join(timeout=5)
            assert not worker.is_alive(), "contender worker remained alive after cancellation"

    with runtime_engine.connect() as conn:
        bound_row = conn.execute(
            sqlalchemy.text(
                "SELECT resource_class, owner_tenant_id, classified_by, classification_source "
                "FROM assertion_resource_authority WHERE assertion_id = 'ra-race'"
            )
        ).one()
        assert tuple(bound_row) == ("tenant_private", "tenant-alpha", "actor-tenant-alpha", "race-test")


def _verify_resource_authority_runtime_and_immutability(
    runtime_engine: sqlalchemy.Engine,
    target_url: str,
    login_name: str,
    password: str,
) -> None:
    """Exercise restricted runtime SELECT/INSERT, immutability, rollback, and concurrency on PG."""
    _verify_resource_authority_valid_inserts(runtime_engine)
    _verify_resource_authority_rollbacks(runtime_engine)
    _verify_resource_authority_denied_mutations(runtime_engine, target_url)
    _verify_resource_authority_concurrent_insert(runtime_engine, target_url, login_name, password)


def _execute_operator_sequence(target_url: str, statements: tuple[str, ...]) -> None:
    """Execute an ordered tuple of operator SQL statements."""
    for statement in statements:
        _execute_operator_sql(target_url, statement)


def _verify_unrelated_column_acl_probe(
    runtime_engine: sqlalchemy.Engine,
    target_url: str,
    capabilities: set[str],
) -> None:
    """Verify any unexpected column ACL (even for an unrelated role) fails closed."""
    probe_role = f"fdbt_{invocation_id()}_colacl_{uuid4().hex[:8]}"
    _execute_operator_sql(target_url, sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(probe_role)))
    try:
        _execute_operator_sql(
            target_url,
            sql.SQL("GRANT SELECT (assertion_id) ON TABLE public.assertion_resource_authority TO {}").format(
                sql.Identifier(probe_role)
            ),
        )
        with pytest.raises(SchemaCompatibilityError, match="runtime privileges exceed SELECT/INSERT"):
            verify_database_schema(runtime_engine, required_capabilities=capabilities)
    finally:
        try:
            _execute_operator_sql(
                target_url,
                sql.SQL("REVOKE ALL PRIVILEGES ON TABLE public.assertion_resource_authority FROM {}").format(
                    sql.Identifier(probe_role)
                ),
            )
        finally:
            _execute_operator_sql(target_url, sql.SQL("DROP ROLE {}").format(sql.Identifier(probe_role)))


_CANONICAL_ASSERT_U_TRIGGER = (
    "CREATE TRIGGER fardb_imm_assertion_resource_authority_u "
    "BEFORE UPDATE ON public.assertion_resource_authority "
    "FOR EACH ROW EXECUTE FUNCTION public.grac_v1_reject_mutation()"
)
_CANONICAL_EVID_U_TRIGGER = (
    "CREATE TRIGGER fardb_imm_evidence_resource_authority_u "
    "BEFORE UPDATE ON public.evidence_resource_authority "
    "FOR EACH ROW EXECUTE FUNCTION public.grac_v1_reject_mutation()"
)
_CANONICAL_EVID_D_TRIGGER = (
    "CREATE TRIGGER fardb_imm_evidence_resource_authority_d "
    "BEFORE DELETE ON public.evidence_resource_authority "
    "FOR EACH ROW EXECUTE FUNCTION public.grac_v1_reject_mutation()"
)
_RESOURCE_AUTHORITY_PG_NEGATIVE_PROBES: tuple[tuple[tuple[str, ...], tuple[str, ...], str], ...] = (
    (
        ("ALTER TABLE public.assertion_resource_authority NO FORCE ROW LEVEL SECURITY",),
        ("ALTER TABLE public.assertion_resource_authority FORCE ROW LEVEL SECURITY",),
        "do not have forced RLS enabled",
    ),
    (
        ("GRANT UPDATE ON TABLE public.assertion_resource_authority TO fardb_runtime_graph",),
        ("REVOKE UPDATE ON TABLE public.assertion_resource_authority FROM fardb_runtime_graph",),
        "runtime privileges exceed SELECT/INSERT",
    ),
    (
        ("GRANT UPDATE (assertion_id) ON TABLE public.assertion_resource_authority TO fardb_runtime_graph",),
        ("REVOKE UPDATE (assertion_id) ON TABLE public.assertion_resource_authority FROM fardb_runtime_graph",),
        "runtime privileges exceed SELECT/INSERT",
    ),
    (
        ("GRANT SELECT ON TABLE public.assertion_resource_authority TO fardb_runtime_graph WITH GRANT OPTION",),
        ("REVOKE GRANT OPTION FOR SELECT ON TABLE public.assertion_resource_authority FROM fardb_runtime_graph",),
        "runtime privileges exceed SELECT/INSERT",
    ),
    (
        ("ALTER TABLE public.assertion_resource_authority DISABLE TRIGGER fardb_imm_assertion_resource_authority_u",),
        ("ALTER TABLE public.assertion_resource_authority ENABLE TRIGGER fardb_imm_assertion_resource_authority_u",),
        "immutability guards are incomplete",
    ),
    (
        (
            "DROP TRIGGER fardb_imm_assertion_resource_authority_u ON public.assertion_resource_authority",
            "CREATE TRIGGER fardb_imm_assertion_resource_authority_u "
            "BEFORE UPDATE ON public.assertion_resource_authority "
            "FOR EACH ROW WHEN (false) EXECUTE FUNCTION public.grac_v1_reject_mutation()",
        ),
        (
            "DROP TRIGGER fardb_imm_assertion_resource_authority_u ON public.assertion_resource_authority",
            _CANONICAL_ASSERT_U_TRIGGER,
        ),
        "immutability guards are incomplete",
    ),
    (
        (
            "DROP TRIGGER fardb_imm_assertion_resource_authority_u ON public.assertion_resource_authority",
            "CREATE TRIGGER fardb_imm_assertion_resource_authority_u "
            "BEFORE UPDATE OF classified_by ON public.assertion_resource_authority "
            "FOR EACH ROW EXECUTE FUNCTION public.grac_v1_reject_mutation()",
        ),
        (
            "DROP TRIGGER fardb_imm_assertion_resource_authority_u ON public.assertion_resource_authority",
            _CANONICAL_ASSERT_U_TRIGGER,
        ),
        "immutability guards are incomplete",
    ),
    (
        (
            "DROP TRIGGER fardb_imm_evidence_resource_authority_d ON public.evidence_resource_authority",
            "CREATE TRIGGER fardb_imm_evidence_resource_authority_d "
            "BEFORE DELETE ON public.evidence_resource_authority "
            "FOR EACH ROW WHEN (false) EXECUTE FUNCTION public.grac_v1_reject_mutation()",
        ),
        (
            "DROP TRIGGER fardb_imm_evidence_resource_authority_d ON public.evidence_resource_authority",
            _CANONICAL_EVID_D_TRIGGER,
        ),
        "immutability guards are incomplete",
    ),
    (
        (
            "CREATE FUNCTION public.c2_probe_noop_trigger() RETURNS trigger "
            "LANGUAGE plpgsql SET search_path TO pg_catalog AS 'BEGIN RETURN NEW; END;'",
            "DROP TRIGGER fardb_imm_evidence_resource_authority_u ON public.evidence_resource_authority",
            "CREATE TRIGGER fardb_imm_evidence_resource_authority_u "
            "BEFORE UPDATE ON public.evidence_resource_authority "
            "FOR EACH ROW EXECUTE FUNCTION public.c2_probe_noop_trigger()",
        ),
        (
            "DROP TRIGGER fardb_imm_evidence_resource_authority_u ON public.evidence_resource_authority",
            _CANONICAL_EVID_U_TRIGGER,
            "DROP FUNCTION public.c2_probe_noop_trigger()",
        ),
        "immutability guards are incomplete",
    ),
    (
        ("DROP POLICY fardb_graph_insert_v1 ON public.evidence_resource_authority",),
        (
            "CREATE POLICY fardb_graph_insert_v1 ON public.evidence_resource_authority "
            "FOR INSERT TO fardb_runtime_graph WITH CHECK (true)",
        ),
        "runtime RLS policy catalog does not match the capability contract",
    ),
    (
        ("ALTER TABLE public.assertion_resource_authority ALTER COLUMN resource_class SET DEFAULT 'shared'",),
        ("ALTER TABLE public.assertion_resource_authority ALTER COLUMN resource_class DROP DEFAULT",),
        "resource_class must not define a default",
    ),
    (
        (
            "ALTER TABLE public.assertion_resource_authority "
            "DROP CONSTRAINT fk_assertion_resource_authority_assertion_id",
            "ALTER TABLE public.assertion_resource_authority "
            "ADD CONSTRAINT fk_assertion_resource_authority_assertion_id "
            "FOREIGN KEY (assertion_id) REFERENCES public.relationship_assertions (id) ON DELETE CASCADE",
        ),
        (
            "ALTER TABLE public.assertion_resource_authority "
            "DROP CONSTRAINT fk_assertion_resource_authority_assertion_id",
            "ALTER TABLE public.assertion_resource_authority "
            "ADD CONSTRAINT fk_assertion_resource_authority_assertion_id "
            "FOREIGN KEY (assertion_id) REFERENCES public.relationship_assertions (id) ON DELETE RESTRICT",
        ),
        "missing validated ON DELETE RESTRICT FK",
    ),
    (
        (
            "ALTER TABLE public.assertion_resource_authority "
            "DROP CONSTRAINT ck_assertion_resource_authority_classified_by",
            "ALTER TABLE public.assertion_resource_authority "
            "ADD CONSTRAINT ck_assertion_resource_authority_classified_by "
            "CHECK (length(classified_by) >= 1 AND length(classified_by) <= 128 "
            "AND classified_by = ltrim(rtrim(classified_by))) NOT VALID",
        ),
        (
            "ALTER TABLE public.assertion_resource_authority "
            "VALIDATE CONSTRAINT ck_assertion_resource_authority_classified_by",
        ),
        "ck_assertion_resource_authority_classified_by missing or unvalidated",
    ),
)


def _verify_resource_authority_negative_probes(
    runtime_engine: sqlalchemy.Engine,
    target_url: str,
    capabilities: set[str],
) -> None:
    """Verify FORCE RLS, grants, column ACLs, policies, triggers, FK, CHECK, and defaults fail closed."""
    for break_sqls, restore_sqls, expected_match in _RESOURCE_AUTHORITY_PG_NEGATIVE_PROBES:
        _execute_operator_sequence(target_url, break_sqls)
        try:
            with pytest.raises(SchemaCompatibilityError, match=expected_match):
                verify_database_schema(runtime_engine, required_capabilities=capabilities)
        finally:
            _execute_operator_sequence(target_url, restore_sqls)
    for change, restore, expected_match in (
        (
            "ALTER TABLE publication_asset_membership DISABLE TRIGGER fardb_membership_seal_v1",
            "ALTER TABLE publication_asset_membership ENABLE TRIGGER fardb_membership_seal_v1",
            "^invalid publication membership trigger catalog$",
        ),
        (
            "ALTER FUNCTION public.fardb_verify_membership_v1() SECURITY DEFINER",
            "ALTER FUNCTION public.fardb_verify_membership_v1() SECURITY INVOKER",
            "^invalid publication membership verifier$",
        ),
        (
            "ALTER FUNCTION public.fardb_verify_membership_v1() SET search_path TO public",
            "ALTER FUNCTION public.fardb_verify_membership_v1() SET search_path TO pg_catalog",
            "^invalid publication membership verifier$",
        ),
        (
            "GRANT EXECUTE ON FUNCTION public.fardb_verify_membership_v1() TO PUBLIC",
            "REVOKE EXECUTE ON FUNCTION public.fardb_verify_membership_v1() FROM PUBLIC",
            "^invalid publication membership verifier$",
        ),
        (
            "GRANT TRUNCATE ON publication_asset_membership TO fardb_runtime_graph",
            "REVOKE TRUNCATE ON publication_asset_membership FROM fardb_runtime_graph",
            "^runtime grants do not match graph capability on publication_asset_membership$",
        ),
    ):
        _execute_operator_sql(target_url, change)
        try:
            with pytest.raises(SchemaCompatibilityError, match=expected_match):
                verify_database_schema(runtime_engine, required_capabilities=capabilities)
        finally:
            _execute_operator_sql(target_url, restore)
    _verify_membership_table_drift(runtime_engine, target_url, capabilities)
    _verify_unrelated_column_acl_probe(runtime_engine, target_url, capabilities)
    verify_database_schema(runtime_engine, required_capabilities=capabilities)


def _verify_membership_table_drift(runtime_engine, target_url: str, capabilities: set[str]) -> None:
    """Check fail-closed startup and complete restoration on a disposable target."""
    from scripts.postgresql_drift import catalog_digest, normalized_managed_catalog

    profile = "combined" if "coordination" in capabilities else "graph"
    verify_database_schema(runtime_engine, required_capabilities=capabilities)
    with attested_connection(target_url) as conn, conn.cursor() as cursor:
        original_digest = catalog_digest(normalized_managed_catalog(cursor, profile))
        cursor.execute("""
            SELECT conname, pg_catalog.pg_get_constraintdef(oid, false)
            FROM pg_catalog.pg_constraint
            WHERE conrelid='public.publication_asset_membership'::regclass AND contype='c'
        """)
        definitions = dict(cursor.fetchall())
    original_history = _migration_history(target_url)
    table = sql.SQL("ALTER TABLE public.publication_asset_membership")
    for name in ("ck_pam_identity", "ck_pam_inventory", "ck_pam_shape"):
        drop = table + sql.SQL(" DROP CONSTRAINT {}").format(sql.Identifier(name))
        add = table + sql.SQL(" ADD CONSTRAINT {} ").format(sql.Identifier(name))
        original = add + sql.SQL(definitions[name])
        # Restore from the independent, attested clean catalog, not verifier constants.
        for replacement in (None, add + sql.SQL("CHECK (true)"), original + sql.SQL(" NOT VALID")):
            _execute_operator_sql(target_url, drop)
            replaced = False
            try:
                if replacement is not None:
                    _execute_operator_sql(target_url, replacement)
                    replaced = True
                with pytest.raises(SchemaCompatibilityError, match=f"^invalid publication membership CHECK: {name}$"):
                    verify_database_schema(runtime_engine, required_capabilities=capabilities)
            finally:
                if replaced:
                    _execute_operator_sql(target_url, drop)
                _execute_operator_sql(target_url, original)
            verify_database_schema(runtime_engine, required_capabilities=capabilities)

    for change, restore in (
        ("ALTER COLUMN purpose DROP NOT NULL", "ALTER COLUMN purpose SET NOT NULL"),
        ("ALTER COLUMN purpose SET DEFAULT 'fixture'", "ALTER COLUMN purpose DROP DEFAULT"),
        ("ALTER COLUMN purpose TYPE VARCHAR(129)", "ALTER COLUMN purpose TYPE VARCHAR(128)"),
    ):
        _execute_operator_sql(target_url, table + sql.SQL(" " + change))
        try:
            with pytest.raises(SchemaCompatibilityError, match="^invalid publication membership column catalog$"):
                verify_database_schema(runtime_engine, required_capabilities=capabilities)
        finally:
            _execute_operator_sql(target_url, table + sql.SQL(" " + restore))
    verify_database_schema(runtime_engine, required_capabilities=capabilities)
    with attested_connection(target_url) as conn, conn.cursor() as cursor:
        assert catalog_digest(normalized_managed_catalog(cursor, profile)) == original_digest
    assert _migration_history(target_url) == original_history


def _snapshot_pg_legacy_grac_rows(target_url: str) -> tuple[list[tuple], list[tuple]]:
    """Return complete legacy GRAC assertion and evidence rows ordered by id."""
    conn = connect_owned_attested(target_url)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, predicate_id, subject_id, object_id, method_id, proposition, "
                "confidence_bp, confidence_type, confidence_method, confidence_status, "
                "effective_from, effective_to, recorded_at "
                "FROM relationship_assertions ORDER BY id"
            )
            assertions = [tuple(row) for row in cur.fetchall()]
            cur.execute(
                "SELECT id, source_ref, content_sha256, media_type, visibility, custody_id, recorded_at "
                "FROM relationship_evidence ORDER BY id"
            )
            evidence = [tuple(row) for row in cur.fetchall()]
        return assertions, evidence
    finally:
        conn.close()


@pytest.mark.parametrize("profile", ["graph", "combined"])
def test_resource_authority_upgrade_matches_fresh_catalog(profile: str) -> None:
    """Upgrading from the exact pre-C2 prefix produces the identical catalog digest without backfilling legacy rows."""
    base_url = _ephemeral_postgres_url()
    database_name = f"c2_upgrade_{profile}_{uuid4().hex[:12]}"
    target_url = _database_url(base_url, database_name)
    full_manifest = load_and_validate_manifest()
    prefix_migrations = tuple(entry for entry in full_manifest.migrations if entry.timestamp < "20261215235900")
    assert len(prefix_migrations) == len(full_manifest.migrations) - 2
    prefix_manifest = replace(full_manifest, migrations=prefix_migrations)

    logical_targets = LOGICAL_TARGET_ORDER if profile == "combined" else (profile,)
    target = PlannedTarget(
        logical_targets=logical_targets,
        profile=profile,
        lineage="fresh-v1",
        execution_class="loopback",
        fingerprint="0" * 64,
        database_url=target_url,
    )

    _bootstrap_roles_and_create_database(base_url, database_name)
    operator_engine = None
    try:
        with ContainerCliRunner(target_url) as runner:
            apply_profile_to_database(target, prefix_manifest, runner=runner)
            prefix_selected = prefix_manifest.migrations_for_profile(profile)
            assert _migration_history(target_url) == tuple(
                (entry.timestamp, entry.filename[15:-4]) for entry in prefix_selected
            )

            # Seed pre-C2 legacy GRAC rows that MUST remain untouched and unbound after upgrade.
            _execute_operator_sql(
                target_url,
                "INSERT INTO relationship_assertions "
                "(id, predicate_id, subject_id, object_id, method_id, proposition, "
                "confidence_status, effective_from, recorded_at) VALUES "
                "('legacy-a1', 'p@1', 'A', 'B', 'm@1', 'Legacy assertion', 'not_assessed', now(), now())",
            )
            _execute_operator_sql(
                target_url,
                "INSERT INTO relationship_evidence "
                "(id, source_ref, content_sha256, media_type, visibility, custody_id, recorded_at) VALUES "
                "('legacy-e1', 'src', %s, 'text/plain', 'internal', 'c1', now())",
                ("b" * 64,),
            )

            # Capture complete seeded legacy rows before applying C2 so upgrade proves exact preservation.
            assertions_before, evidence_before = _snapshot_pg_legacy_grac_rows(target_url)
            assert len(assertions_before) == 1
            assert assertions_before[0][0] == "legacy-a1"
            assert assertions_before[0][5] == "Legacy assertion"
            assert len(evidence_before) == 1
            assert evidence_before[0][0] == "legacy-e1"
            assert evidence_before[0][2] == "b" * 64

            # Stop at the exact pre-membership prefix before seeding nonempty historical evidence.
            pre_f2 = replace(
                full_manifest, migrations=tuple(m for m in full_manifest.migrations if m.timestamp < "20261220000100")
            )
            apply_profile_to_database(target, pre_f2, runner=runner)
            assert _migration_history(target_url) == tuple(
                (m.timestamp, m.filename[15:-4]) for m in pre_f2.migrations_for_profile(profile)
            )
            # Retain the owned cursor's single-statement guard and commit the seed as one unit.
            with closing(connect_owned_attested(target_url)) as seed, seed, seed.cursor() as cursor:
                cursor.execute(
                    """INSERT INTO rebuild_jobs (job_id,requested_by,status,created_at,updated_at,execution_id,snapshot_sha256)
                VALUES ('original-job','operator','succeeded',now(),now(),'original-exec',repeat('a',64))"""
                )
                cursor.execute(
                    """INSERT INTO relationship_projection_revisions
                    (id,purpose,effective_at,known_at,contract_version,projector_version,edge_set_hash,projection_hash,created_at)
                VALUES ('original-rev','financial_graph_current_view',now(),now(),'v1','v1',repeat('b',64),repeat('c',64),now())"""
                )
                cursor.execute("""INSERT INTO relationship_projection_publications
                    (id,revision_id,rebuild_job_id,published_at,execution_id,snapshot_sha256)
                VALUES ('original-pub','original-rev','original-job',now(),'original-exec',repeat('a',64))""")
            with attested_connection(target_url) as connection, connection.cursor() as cursor:
                cursor.execute("SELECT * FROM relationship_projection_publications")
                publications_before = cursor.fetchall()

            apply_profile_to_database(target, full_manifest, runner=runner)
            verify_applied_profile(target_url, full_manifest, profile)
            with attested_connection(target_url) as connection, connection.cursor() as cursor:
                cursor.execute("SELECT * FROM relationship_projection_publications")
                assert cursor.fetchall() == publications_before
                cursor.execute(
                    "SELECT publication_id,record_kind,snapshot_sha256,asset_ids_json,asset_count,manifest_sha256 FROM publication_asset_membership"
                )
                assert cursor.fetchall() == [("original-pub", "legacy_marker", "a" * 64, None, None, None)]
            apply_profile_to_database(target, full_manifest, runner=runner)
            verify_applied_profile(target_url, full_manifest, profile)

        operator_engine = create_attested_engine(target_url, future=True)
        _assert_profile_catalog(operator_engine, full_manifest, profile)
        _verify_operator_contract(operator_engine, target_url, profile)
        assertions_after, evidence_after = _snapshot_pg_legacy_grac_rows(target_url)
        assert assertions_after == assertions_before
        assert evidence_after == evidence_before
        with operator_engine.connect() as conn:
            assert conn.execute(sqlalchemy.text("SELECT COUNT(*) FROM assertion_resource_authority")).scalar_one() == 0
            assert conn.execute(sqlalchemy.text("SELECT COUNT(*) FROM evidence_resource_authority")).scalar_one() == 0
    finally:
        if operator_engine is not None:
            operator_engine.dispose()
        _drop_database(base_url, database_name)


def _capture_membership_catalog(target_url, profile):
    from scripts.postgresql_drift import catalog_digest, normalized_managed_catalog

    with attested_connection(target_url) as connection, connection.cursor() as cursor:
        doc = normalized_managed_catalog(cursor, profile)
        evidence = os.environ.get("FARDB_POSTGRES_EVIDENCE_DIR")
        if evidence:
            Path(evidence, f"membership-{profile}.json").write_text(
                json.dumps({"catalog": doc, "sha256": catalog_digest(doc)}, sort_keys=True)
            )
        functions = [r for r in doc["functions"] if r["function_name"] == "fardb_verify_membership_v1"]
        assert len(functions) == 1
        function = functions[0]
        assert function["owner_role"] == "managed-owner"
        assert function["identity_arguments"] == ""
        assert "SET search_path TO 'pg_catalog'" in function["definition"]
        cursor.execute(
            "SELECT proowner,prosecdef,proconfig,proacl FROM pg_catalog.pg_proc WHERE oid='public.fardb_verify_membership_v1()'::regprocedure"
        )
        owner, elevated, settings, acl = cursor.fetchone()
        assert owner and not elevated and settings == ["search_path=pg_catalog"] and acl
