"""Database configuration helpers for the asset relationship store."""

from __future__ import annotations

import os
from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext

from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    UniqueConstraint,
    bindparam,
    create_engine,
    event,
    inspect,
    text,
)
from sqlalchemy.engine import URL, Connection, Engine, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from src.config.settings import get_settings

from . import publication_asset_membership_schema as membership
from .base import Base
from .check_constraint_normalization import normalize_check_definition as _normalize_check_definition
from .relationship_assertion_schema import SchemaCompatibilityError

# Canonical transaction helper lives in repository.py per tech spec.
# Re-export here for backward compatibility with older imports.
from .repository import session_scope  # noqa: F401, E402
from .runtime_role_membership import get_approved_login_principals, login_membership_sql
from .tenant_identity_db_models import TENANT_IDENTITY_TABLES

DEFAULT_DATABASE_URL = "sqlite:///./asset_graph.db"
ASSET_GRAPH_DATABASE_URL_ENV_VAR = "ASSET_GRAPH_DATABASE_URL"
SQLITE_MEMORY_DATABASE = ":memory:"

GRAPH_RUNTIME_CAPABILITY = "graph"
COORDINATION_RUNTIME_CAPABILITY = "coordination"
GRAPH_RUNTIME_ROLE = "fardb_runtime_graph"
COORDINATION_RUNTIME_ROLE = "fardb_runtime_coordination"
AUTH_RUNTIME_TABLE = "user_credentials"
GRAPH_RUNTIME_TABLES = (
    "assets",
    "asset_relationships",
    "regulatory_events",
    "regulatory_event_assets",
    "rebuild_jobs",
    "relationship_evidence",
    "relationship_assertions",
    "relationship_assertion_evidence",
    "relationship_assertion_events",
    "relationship_projection_revisions",
    "relationship_projection_edges",
    "relationship_projection_publications",
    "assertion_resource_authority",
    "evidence_resource_authority",
    membership.NAME,
)
COORDINATION_RUNTIME_TABLES = (
    "distributed_locks",
    "airlock_staging_items",
    "airlock_staging_authority",
)
POSTGRESQL_MANAGED_TABLES = (
    AUTH_RUNTIME_TABLE,
    *TENANT_IDENTITY_TABLES,
    *GRAPH_RUNTIME_TABLES,
    *COORDINATION_RUNTIME_TABLES,
)
RUNTIME_CAPABILITY_ROLES = {
    GRAPH_RUNTIME_CAPABILITY: GRAPH_RUNTIME_ROLE,
    COORDINATION_RUNTIME_CAPABILITY: COORDINATION_RUNTIME_ROLE,
}

_GRAPH_MUTABLE_TABLES = (
    "assets",
    "asset_relationships",
    "regulatory_events",
    "regulatory_event_assets",
)
_GRAPH_JOB_TABLE = "rebuild_jobs"
_COORDINATION_TABLE = "distributed_locks"
_AIRLOCK_STAGING_TABLE = "airlock_staging_items"
_AIRLOCK_AUTHORITY_TABLE = "airlock_staging_authority"
_AIRLOCK_TABLES = (_AIRLOCK_STAGING_TABLE, _AIRLOCK_AUTHORITY_TABLE)
_AIRLOCK_LIFECYCLE_UPDATE_COLUMNS = frozenset(
    {
        "state",
        "reviewer_id",
        "decision_rationale",
        "emitted_assertion_id",
        "emitted_event_id",
        "updated_at",
        "emitted_at",
    }
)
_GUARD_FUNCTION_NAMES = (
    "grac_v1_reject_mutation",
    "fardb_airlock_staging_guard",
    "fardb_airlock_authority_guard",
)
_GRAPH_SEQUENCE_TABLE_COLUMNS = (
    ("asset_relationships", "id"),
    ("regulatory_event_assets", "id"),
)
_RLS_COMMANDS = {
    "SELECT": "r",
    "INSERT": "a",
    "UPDATE": "w",
    "DELETE": "d",
}
_TABLE_PRIVILEGES = (*_RLS_COMMANDS, "TRUNCATE", "REFERENCES", "TRIGGER")
_COLUMN_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "REFERENCES")
_SEQUENCE_PRIVILEGES = ("USAGE", "SELECT", "UPDATE")
_GRAPH_SEQUENCE_PRIVILEGES = frozenset({"USAGE", "SELECT"})


class CapabilityRoleBootstrapRequiredError(SchemaCompatibilityError):
    """Raised when a non-superuser migration owner finds a missing capability role."""

    def __init__(self, role_name: str) -> None:
        """Build the fixed operator diagnostic for one missing capability role."""
        super().__init__(
            f"required PostgreSQL capability role {role_name} is missing; run "
            "scripts/bootstrap_database_capability_roles.sql as a PostgreSQL superuser "
            "before the normal database migration"
        )


def _sqlite_translate(value: str | None, from_chars: str | None, to_chars: str | None) -> str | None:
    """PostgreSQL-compatible ``translate`` for SQLite CHECK constraints."""
    if value is None:
        return None
    if from_chars is None:
        return None
    if to_chars is None:
        return None
    mapped: dict[str, str | None] = {}
    for index, char in enumerate(from_chars):
        if index < len(to_chars):
            mapped[char] = to_chars[index]
        else:
            mapped[char] = None
    pieces: list[str] = []
    for char in value:
        if char not in mapped:
            pieces.append(char)
            continue
        replacement = mapped[char]
        if replacement is None:
            continue
        pieces.append(replacement)
    return "".join(pieces)


def _configure_sqlite_connection(dbapi_connection, _connection_record) -> None:
    """Enable FK enforcement and Postgres-compatible helpers on SQLite connects."""
    dbapi_connection.create_function("translate", 3, _sqlite_translate)
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def configure_sqlite_engine(engine: Engine) -> Engine:
    """Attach SQLite connection hooks required for GRAC FK + CHECK integrity.

    Registers a Postgres-compatible ``translate`` UDF and enables
    ``PRAGMA foreign_keys=ON`` on every new DB-API connection. File-backed
    engines dispose pooled connections so the next checkout picks up the hooks;
    in-memory engines configure the live connection in place so StaticPool
    state is preserved.
    """
    if event.contains(engine, "connect", _configure_sqlite_connection):
        return engine
    event.listen(engine, "connect", _configure_sqlite_connection)

    url = make_url(str(engine.url))
    database = url.database or ""
    query: dict = dict(url.query) if getattr(url, "query", None) else {}
    is_memory = database == SQLITE_MEMORY_DATABASE or query.get("mode") == "memory"
    if is_memory:
        with engine.connect() as connection:
            dbapi_connection = connection.connection.dbapi_connection
            _configure_sqlite_connection(dbapi_connection, None)
    else:
        engine.dispose()
    return engine


# Backward-compatible private alias.
_configure_sqlite_engine = configure_sqlite_engine


def _normalize_postgresql_driver(url: URL) -> URL:
    """Canonicalize PostgreSQL URL aliases and select psycopg2 for bare schemes."""
    backend, separator, driver = url.drivername.partition("+")
    if backend not in {"postgres", "postgresql"}:
        return url
    if not separator:
        return url.set(drivername="postgresql+psycopg2")
    if backend == "postgres":
        return url.set(drivername=f"postgresql+{driver}")
    return url


def _read_pool_int(env_var: str, default: int, *, minimum: int = 1) -> int:
    """Parse a bounded integer pool setting from the environment, falling back to default."""
    raw = os.getenv(env_var)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, parsed)


def _selected_engine_url(url: str | None) -> tuple[str, bool]:
    """Select the configured or explicit URL and whether parse errors must propagate."""
    if url is None:
        settings = get_settings()
        return settings.asset_graph_database_url or DEFAULT_DATABASE_URL, False
    if url == "":
        return DEFAULT_DATABASE_URL, False
    return url, True


def create_engine_from_url(url: str | None = None) -> Engine:
    """
    Resolve a database URL and create a SQLAlchemy Engine for the asset store.

    If ``url`` is None, reads ``settings.asset_graph_database_url`` and falls
    back to ``DEFAULT_DATABASE_URL`` when unset. An empty string forces the
    default file-based SQLite URL; otherwise the provided ``url`` is used.

    For SQLite in-memory databases (``database == SQLITE_MEMORY_DATABASE`` or
    query ``mode=memory``), the engine uses ``check_same_thread=False`` and
    ``StaticPool``.

    Parameters:
        url: Optional database URL. None uses settings; empty string uses the
            default file-based SQLite URL.

    Returns:
        Engine configured for the resolved URL, including SQLite in-memory
        connection arguments and a static pool when applicable.

    Raises:
        ArgumentError: If an explicit ``url`` cannot be parsed as a SQLAlchemy URL.
    """
    resolved_url, is_explicit_url = _selected_engine_url(url)
    try:
        parsed_url = make_url(resolved_url)
    except ArgumentError:
        if is_explicit_url:
            raise
        return _configure_sqlite_engine(create_engine(DEFAULT_DATABASE_URL, future=True))

    parsed_url = _normalize_postgresql_driver(parsed_url)
    is_sqlite = parsed_url.get_backend_name() == "sqlite"
    database = parsed_url.database or ""
    query: dict = dict(parsed_url.query) if getattr(parsed_url, "query", None) else {}

    is_sqlite_memory = is_sqlite and (database == SQLITE_MEMORY_DATABASE or query.get("mode") == "memory")

    if is_sqlite:
        connect_args = {"check_same_thread": False}
        if is_sqlite_memory:
            return _configure_sqlite_engine(
                create_engine(
                    resolved_url,
                    future=True,
                    connect_args=connect_args,
                    poolclass=StaticPool,
                )
            )
        return _configure_sqlite_engine(
            create_engine(
                resolved_url,
                future=True,
                connect_args=connect_args,
            )
        )

    return create_engine(
        parsed_url,
        future=True,
        pool_pre_ping=True,
        pool_size=_read_pool_int("DB_POOL_SIZE", 5, minimum=1),
        max_overflow=_read_pool_int("DB_MAX_OVERFLOW", 10, minimum=0),
        pool_recycle=_read_pool_int("DB_POOL_RECYCLE_SECONDS", 300, minimum=1),
        pool_timeout=_read_pool_int("DB_POOL_TIMEOUT_SECONDS", 30, minimum=1),
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """
    Create a SQLAlchemy session factory bound to the provided engine.

    Produced sessions use autocommit disabled, autoflush disabled, and
    SQLAlchemy 2.0 ``future`` behavior.

    Parameters:
        engine: Engine to bind produced Session instances to.

    Returns:
        A sessionmaker that produces Session objects bound to ``engine``.
    """
    return sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        future=True,
    )


def _initialize_sqlite_tables(engine: Engine) -> None:
    """Configure SQLite connections, create tables, and migrate file databases."""
    from src.ingestion.staging_models import AirlockBase

    from .migrations import apply_migrations

    # Apply SQL migrations (e.g., adding heartbeat columns to rebuild_jobs)
    # Extract database path from engine URL for SQLite databases
    # For non-SQLite or in-memory databases, skip migrations (they use create_all only)
    url = make_url(engine.url)
    backend = url.get_backend_name()
    query: dict = dict(url.query) if getattr(url, "query", None) else {}
    is_sqlite_memory = backend == "sqlite" and (url.database == SQLITE_MEMORY_DATABASE or query.get("mode") == "memory")

    # GRAC CHECKs use translate(); attach UDF + FK pragma before create_all.
    if backend == "sqlite":
        configure_sqlite_engine(engine)

    Base.metadata.create_all(engine, tables=[t for t in Base.metadata.sorted_tables if t.name != membership.NAME])
    AirlockBase.metadata.create_all(engine)

    if backend == "sqlite" and url.database and not is_sqlite_memory:
        apply_migrations(url.database)


def init_db(engine: Engine, *, upgrade_membership: bool = False) -> int:
    """
    Create database tables for all ORM models declared on Base.metadata.

    Creates any missing tables in the database referenced by the provided SQLAlchemy Engine.
    Also applies any pending SQL migrations to ensure schema is up-to-date, then installs
    GRAC v1 assertion immutability guards.

    Parameters:
        engine (Engine): SQLAlchemy Engine connected to the target database where tables will be created.
        upgrade_membership: Authorize marking preexisting SQLite publications after schema preparation.

    Returns:
        The number of publications present during membership installation.
    """
    backend = make_url(engine.url).get_backend_name()
    if backend == "postgresql":
        raise SchemaCompatibilityError("PostgreSQL schema mutation is owned by the profile-scoped Supabase ledger")

    # Register GRAC and resource authority ORM tables on Base.metadata before SQLite create_all.
    from . import relationship_assertion_db_models as _relationship_assertion_db_models  # noqa: F401
    from . import resource_authority_db_models as _resource_authority_db_models  # noqa: F401
    from .relationship_assertion_schema import ensure_relationship_assertion_schema
    from .resource_authority_schema import ensure_resource_authority_schema

    _initialize_sqlite_tables(engine)
    ensure_relationship_assertion_schema(engine)
    ensure_resource_authority_schema(engine)
    return membership.install_sqlite(engine, upgrade=upgrade_membership)


def _verify_table_constraints(inspector, table_name: str, expected_table) -> None:
    """Verify key and uniqueness invariants for one reflected table."""
    expected_primary_key = tuple(column.name for column in expected_table.primary_key.columns)
    actual_primary_key = tuple(inspector.get_pk_constraint(table_name).get("constrained_columns") or ())
    if expected_primary_key != actual_primary_key:
        raise SchemaCompatibilityError(f"database table {table_name} missing primary-key invariant")

    expected_unique = {
        frozenset(column.name for column in constraint.columns)
        for constraint in expected_table.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    actual_unique = {
        frozenset(constraint.get("column_names") or ()) for constraint in inspector.get_unique_constraints(table_name)
    }
    if expected_unique - actual_unique:
        raise SchemaCompatibilityError(f"database table {table_name} missing uniqueness invariants")

    expected_foreign_keys = {
        (
            tuple(column.name for column in constraint.columns),
            constraint.referred_table.name,
            tuple(element.column.name for element in constraint.elements),
        )
        for constraint in expected_table.constraints
        if isinstance(constraint, ForeignKeyConstraint)
    }
    actual_foreign_keys = {
        (
            tuple(constraint.get("constrained_columns") or ()),
            constraint.get("referred_table"),
            tuple(constraint.get("referred_columns") or ()),
        )
        for constraint in inspector.get_foreign_keys(table_name)
    }
    if expected_foreign_keys - actual_foreign_keys:
        raise SchemaCompatibilityError(f"database table {table_name} missing foreign-key invariants")


def _verify_table_checks(inspector, table_name: str, expected_table) -> None:
    """Verify named CHECK constraints for one ORM table."""
    expected_checks = {
        str(constraint.name): _normalize_check_definition(constraint.sqltext)
        for constraint in expected_table.constraints
        if isinstance(constraint, CheckConstraint) and constraint.name
    }
    actual_checks = {
        str(constraint["name"]): _normalize_check_definition(constraint.get("sqltext"))
        for constraint in inspector.get_check_constraints(table_name)
        if constraint.get("name")
    }
    missing_checks = sorted(set(expected_checks) - set(actual_checks))
    if missing_checks:
        raise SchemaCompatibilityError(
            f"database table {table_name} missing required constraints: {', '.join(missing_checks)}"
        )
    mismatched_checks = sorted(
        name for name, definition in expected_checks.items() if actual_checks[name] != definition
    )
    if mismatched_checks:
        raise SchemaCompatibilityError(
            f"database table {table_name} has incompatible constraints: {', '.join(mismatched_checks)}"
        )


def _expected_table_indexes(expected_table) -> dict[str, tuple[tuple[str, ...], bool]]:
    """Return named ORM index definitions."""
    return {
        str(index.name): (tuple(column.name for column in index.columns), bool(index.unique))
        for index in expected_table.indexes
        if index.name
    }


def _reflected_table_indexes(inspector, table_name: str) -> dict[str, tuple[tuple[str, ...], bool]]:
    """Return named reflected index definitions."""
    return {
        str(index["name"]): (tuple(index.get("column_names") or ()), bool(index.get("unique")))
        for index in inspector.get_indexes(table_name)
        if index.get("name")
    }


def _verify_table_indexes(inspector, table_name: str, expected_table) -> None:
    """Verify named indexes for one ORM table."""
    expected_indexes = _expected_table_indexes(expected_table)
    actual_indexes = _reflected_table_indexes(inspector, table_name)
    missing_indexes = sorted(set(expected_indexes) - set(actual_indexes))
    if missing_indexes:
        raise SchemaCompatibilityError(
            f"database table {table_name} missing required indexes: {', '.join(missing_indexes)}"
        )
    mismatched_indexes = sorted(
        name for name, definition in expected_indexes.items() if actual_indexes[name] != definition
    )
    if mismatched_indexes:
        raise SchemaCompatibilityError(
            f"database table {table_name} has incompatible indexes: {', '.join(mismatched_indexes)}"
        )


def _expected_orm_table(table_name: str):
    """Resolve one managed ORM table across ``Base`` and isolated ``AirlockBase``."""
    if table_name in Base.metadata.tables:
        return Base.metadata.tables[table_name]
    from src.ingestion.staging_models import AirlockBase

    if table_name in AirlockBase.metadata.tables:
        return AirlockBase.metadata.tables[table_name]
    raise SchemaCompatibilityError(f"unknown managed database table: {table_name}")


def _verify_table_schema(inspector, table_name: str) -> None:
    """Verify columns and named schema invariants for one ORM table."""
    expected_table = _expected_orm_table(table_name)
    actual_columns = {column["name"] for column in inspector.get_columns(table_name)}
    missing_columns = sorted(set(expected_table.columns.keys()) - actual_columns)
    if missing_columns:
        raise SchemaCompatibilityError(
            f"database table {table_name} missing required columns: {', '.join(missing_columns)}"
        )

    _verify_table_checks(inspector, table_name, expected_table)
    _verify_table_indexes(inspector, table_name, expected_table)
    _verify_table_constraints(inspector, table_name, expected_table)


def _normalized_runtime_capabilities(capabilities: tuple[str, ...] | set[str] | frozenset[str]) -> tuple[str, ...]:
    """Validate and order repository-owned runtime capability names."""
    unknown = sorted(set(capabilities) - set(RUNTIME_CAPABILITY_ROLES))
    if unknown:
        raise ValueError(f"unknown runtime database capabilities: {', '.join(unknown)}")
    return tuple(capability for capability in RUNTIME_CAPABILITY_ROLES if capability in capabilities)


def _managed_table_names(capabilities: tuple[str, ...]) -> list[str]:
    """Return profile-scoped SQLAlchemy table names for ordered capabilities."""
    names: list[str] = []
    if GRAPH_RUNTIME_CAPABILITY in capabilities:
        names.extend(GRAPH_RUNTIME_TABLES)
    if COORDINATION_RUNTIME_CAPABILITY in capabilities:
        names.extend(COORDINATION_RUNTIME_TABLES)
    return sorted(names)


def _runtime_table_privileges(capabilities: tuple[str, ...]) -> dict[tuple[str, str], frozenset[str]]:
    """Return exact table privileges keyed by capability and table."""
    from .relationship_assertion_db_models import GRAC_TABLE_NAMES
    from .resource_authority_db_models import RESOURCE_AUTHORITY_TABLE_NAMES

    privileges: dict[tuple[str, str], frozenset[str]] = {}
    if GRAPH_RUNTIME_CAPABILITY in capabilities:
        for table_name in _GRAPH_MUTABLE_TABLES:
            privileges[(GRAPH_RUNTIME_CAPABILITY, table_name)] = frozenset(_RLS_COMMANDS)
        privileges[(GRAPH_RUNTIME_CAPABILITY, _GRAPH_JOB_TABLE)] = frozenset({"SELECT", "INSERT", "UPDATE"})
        for table_name in GRAC_TABLE_NAMES:
            privileges[(GRAPH_RUNTIME_CAPABILITY, table_name)] = frozenset({"SELECT", "INSERT"})
        for table_name in (*RESOURCE_AUTHORITY_TABLE_NAMES, membership.NAME):
            privileges[(GRAPH_RUNTIME_CAPABILITY, table_name)] = frozenset({"SELECT", "INSERT"})
    if COORDINATION_RUNTIME_CAPABILITY in capabilities:
        privileges[(COORDINATION_RUNTIME_CAPABILITY, _COORDINATION_TABLE)] = frozenset(_RLS_COMMANDS)
        privileges[(COORDINATION_RUNTIME_CAPABILITY, _AIRLOCK_STAGING_TABLE)] = frozenset({"SELECT"})
        privileges[(COORDINATION_RUNTIME_CAPABILITY, _AIRLOCK_AUTHORITY_TABLE)] = frozenset({"SELECT"})
    return privileges


def _runtime_policy_specs(
    capabilities: tuple[str, ...],
) -> dict[tuple[str, str], tuple[str, str | None, str | None]]:
    """Return exact policy contracts as command, USING, and WITH CHECK expressions."""
    from .relationship_assertion_db_models import GRAC_TABLE_NAMES

    specs: dict[tuple[str, str], tuple[str, str | None, str | None]] = {}
    for (capability, table_name), privileges in _runtime_table_privileges(capabilities).items():
        for command in _RLS_COMMANDS:
            if command not in privileges:
                continue
            policy_name = f"fardb_{capability}_{command.lower()}_v1"
            if command == "SELECT":
                specs[(table_name, policy_name)] = (_RLS_COMMANDS[command], "true", None)
            elif command == "INSERT":
                specs[(table_name, policy_name)] = (
                    _RLS_COMMANDS[command],
                    None,
                    membership.INSERT_CHECK if table_name == membership.NAME else "true",
                )
            elif command == "UPDATE":
                specs[(table_name, policy_name)] = (_RLS_COMMANDS[command], "true", "true")
            else:
                specs[(table_name, policy_name)] = (_RLS_COMMANDS[command], "true", None)
        if capability == GRAPH_RUNTIME_CAPABILITY and table_name in GRAC_TABLE_NAMES:
            # PostgreSQL requires UPDATE authority and an UPDATE policy for
            # SELECT ... FOR UPDATE. Only the immutable primary-key column is
            # granted, while WITH CHECK (false) makes actual writes unusable.
            specs[(table_name, "fardb_graph_lock_v1")] = ("w", "true", "false")
        if capability == COORDINATION_RUNTIME_CAPABILITY and table_name == _AIRLOCK_STAGING_TABLE:
            # Lifecycle state updates are restricted to explicit column-level UPDATE
            # grants; envelope fields remain immutable via column grants + trigger.
            specs[(table_name, "fardb_coordination_update_v1")] = ("w", "true", "true")
    return specs


# The explicit capability matrix is intentionally kept together for fail-closed auditability.
def ensure_runtime_database_capabilities(
    engine: Engine,
    capabilities: tuple[str, ...] | set[str] | frozenset[str],
) -> None:
    """Reject legacy imperative PostgreSQL capability provisioning.

    SQLite does not use PostgreSQL capability roles. PostgreSQL grants, policies,
    and roles are owned exclusively by the profile-scoped Supabase ledger.
    """
    _normalized_runtime_capabilities(capabilities)
    if make_url(engine.url).get_backend_name() != "postgresql":
        return
    raise SchemaCompatibilityError(
        "PostgreSQL runtime capability mutation is owned by the profile-scoped Supabase ledger"
    )


def _verify_runtime_capability_roles(
    connection,
    capabilities: tuple[str, ...],
    managed_tables: list[str],
    *,
    combined_topology: bool | None = None,
    require_login_principals: bool = True,
) -> None:
    """Verify capability-role safety and schema access."""
    if combined_topology is not None:
        is_combined = combined_topology
    else:
        is_combined = {GRAPH_RUNTIME_CAPABILITY, COORDINATION_RUNTIME_CAPABILITY}.issubset(capabilities)
    for capability in capabilities:
        role_name = RUNTIME_CAPABILITY_ROLES[capability]
        safe_role = connection.execute(
            text(
                "".join(
                    (
                        "SELECT COUNT(*) = 1 FROM pg_roles AS role WHERE role.rolname = :role_name "
                        "AND NOT role.rolcanlogin AND NOT role.rolsuper AND NOT role.rolcreatedb "
                        "AND NOT role.rolcreaterole AND NOT role.rolbypassrls AND NOT role.rolreplication "
                        "AND NOT has_database_privilege(role.oid, current_database(), 'CREATE') "
                        "AND NOT EXISTS (SELECT 1 FROM pg_namespace AS namespace "
                        "WHERE has_schema_privilege(role.oid, namespace.oid, 'CREATE')) "
                        "AND NOT EXISTS (SELECT 1 FROM pg_class AS auth_rel "
                        "JOIN pg_namespace AS auth_namespace ON auth_namespace.oid = auth_rel.relnamespace "
                        "WHERE auth_namespace.nspname = current_schema() "
                        "AND auth_rel.relkind IN ('r', 'p', 'v', 'm', 'f') "
                        "AND auth_rel.relname = ANY(:auth_tables) AND (auth_rel.relowner = role.oid "
                        "OR has_table_privilege(role.oid, auth_rel.oid, 'SELECT') "
                        "OR has_table_privilege(role.oid, auth_rel.oid, 'INSERT') "
                        "OR has_table_privilege(role.oid, auth_rel.oid, 'UPDATE') "
                        "OR has_table_privilege(role.oid, auth_rel.oid, 'DELETE') "
                        "OR has_table_privilege(role.oid, auth_rel.oid, 'TRUNCATE') "
                        "OR has_table_privilege(role.oid, auth_rel.oid, 'REFERENCES') "
                        "OR has_table_privilege(role.oid, auth_rel.oid, 'TRIGGER') "
                        "OR has_any_column_privilege(role.oid, auth_rel.oid, 'SELECT') "
                        "OR has_any_column_privilege(role.oid, auth_rel.oid, 'INSERT') "
                        "OR has_any_column_privilege(role.oid, auth_rel.oid, 'UPDATE') "
                        "OR has_any_column_privilege(role.oid, auth_rel.oid, 'REFERENCES'))) "
                        "AND NOT EXISTS (SELECT 1 FROM pg_class AS auth_sequence "
                        "JOIN pg_namespace AS auth_sequence_namespace "
                        "ON auth_sequence_namespace.oid = auth_sequence.relnamespace "
                        "JOIN pg_depend AS auth_dependency ON auth_dependency.objid = auth_sequence.oid "
                        "AND auth_dependency.classid = 'pg_class'::regclass "
                        "AND auth_dependency.refclassid = 'pg_class'::regclass "
                        "AND auth_dependency.deptype IN ('a', 'i') "
                        "JOIN pg_class AS auth_table ON auth_table.oid = auth_dependency.refobjid "
                        "JOIN pg_namespace AS auth_table_namespace "
                        "ON auth_table_namespace.oid = auth_table.relnamespace "
                        "WHERE auth_sequence.relkind = 'S' "
                        "AND auth_sequence_namespace.nspname = current_schema() "
                        "AND auth_table_namespace.nspname = current_schema() "
                        "AND auth_table.relname = ANY(:auth_tables) AND (auth_sequence.relowner = role.oid "
                        "OR has_sequence_privilege(role.oid, auth_sequence.oid, 'USAGE') "
                        "OR has_sequence_privilege(role.oid, auth_sequence.oid, 'SELECT') "
                        "OR has_sequence_privilege(role.oid, auth_sequence.oid, 'UPDATE'))) "
                        "AND NOT EXISTS (SELECT 1 FROM pg_class AS rel "
                        "JOIN pg_namespace AS namespace ON namespace.oid = rel.relnamespace "
                        "WHERE namespace.nspname = current_schema() "
                        "AND rel.relowner = role.oid "
                        "AND (rel.relname IN :tables OR (rel.relkind = 'S' "
                        "AND EXISTS (SELECT 1 FROM pg_depend AS dependency "
                        "JOIN pg_class AS owning_table ON owning_table.oid = dependency.refobjid "
                        "JOIN pg_namespace AS owning_namespace ON owning_namespace.oid = owning_table.relnamespace "
                        "WHERE dependency.classid = 'pg_class'::regclass "
                        "AND dependency.refclassid = 'pg_class'::regclass "
                        "AND dependency.objid = rel.oid "
                        "AND dependency.deptype IN ('a', 'i') "
                        "AND owning_namespace.nspname = current_schema() "
                        "AND owning_table.relname IN :sequence_tables)))) "
                        "AND NOT EXISTS (SELECT 1 FROM pg_proc AS proc "
                        "JOIN pg_namespace AS namespace ON namespace.oid = proc.pronamespace "
                        "WHERE namespace.nspname = current_schema() "
                        "AND proc.proname = ANY(:guard_functions) AND proc.pronargs = 0 "
                        "AND (proc.proowner = role.oid "
                        "OR has_function_privilege(role.oid, proc.oid, 'EXECUTE'))) "
                        "AND NOT EXISTS (SELECT 1 FROM pg_auth_members AS membership "
                        "WHERE membership.member = role.oid) "
                        "AND NOT EXISTS (SELECT 1 FROM pg_auth_members AS membership "
                        "WHERE membership.roleid = role.oid AND membership.admin_option "
                        "AND membership.member <> "
                        "(SELECT datdba FROM pg_database WHERE datname = current_database())) AND (",
                        login_membership_sql(require_login_principals=require_login_principals, dbapi=False),
                        ")",
                    )
                )
            ).bindparams(
                bindparam("tables", expanding=True),
                bindparam("sequence_tables", expanding=True),
                bindparam("approved_logins", expanding=True),
            ),
            {
                "role_name": role_name,
                "auth_table": AUTH_RUNTIME_TABLE,
                "auth_tables": [AUTH_RUNTIME_TABLE, *TENANT_IDENTITY_TABLES],
                "tables": managed_tables,
                "sequence_tables": managed_tables,
                "guard_functions": list(_GUARD_FUNCTION_NAMES),
                "approved_logins": list(get_approved_login_principals(role_name, combined_topology=is_combined)),
            },
        ).scalar_one()
        if not safe_role:
            raise SchemaCompatibilityError(f"unsafe or missing runtime capability role: {role_name}")
        schema_access = connection.execute(
            text(
                "SELECT has_schema_privilege(:role_name, current_schema(), 'USAGE') "
                "AND NOT EXISTS (SELECT 1 FROM pg_namespace AS namespace "
                "WHERE has_schema_privilege(:role_name, namespace.oid, 'CREATE'))"
            ),
            {"role_name": role_name},
        ).scalar_one()
        if not schema_access:
            raise SchemaCompatibilityError(f"runtime schema grants do not match {capability} capability")


def _count_rls_enabled_tables(connection: Connection, managed_tables: list[str]) -> int:
    """Count managed tables satisfying ENABLE RLS (and FORCE RLS on authority registries)."""
    from .resource_authority_db_models import RESOURCE_AUTHORITY_TABLE_NAMES

    forced_rls_tables = [
        table
        for table in managed_tables
        if table in (*RESOURCE_AUTHORITY_TABLE_NAMES, membership.NAME, *_AIRLOCK_TABLES)
    ]
    if forced_rls_tables:
        return int(
            connection.execute(
                text(
                    "SELECT COUNT(*) FROM pg_class AS rel "
                    "JOIN pg_namespace AS namespace ON namespace.oid = rel.relnamespace "
                    "WHERE namespace.nspname = current_schema() AND rel.relname IN :tables "
                    "AND rel.relrowsecurity "
                    "AND (rel.relname NOT IN :forced_rls_tables OR rel.relforcerowsecurity)"
                ).bindparams(
                    bindparam("tables", expanding=True),
                    bindparam("forced_rls_tables", expanding=True),
                ),
                {"tables": managed_tables, "forced_rls_tables": forced_rls_tables},
            ).scalar_one()
        )
    return int(
        connection.execute(
            text(
                "SELECT COUNT(*) FROM pg_class AS rel "
                "JOIN pg_namespace AS namespace ON namespace.oid = rel.relnamespace "
                "WHERE namespace.nspname = current_schema() AND rel.relname IN :tables "
                "AND rel.relrowsecurity"
            ).bindparams(bindparam("tables", expanding=True)),
            {"tables": managed_tables},
        ).scalar_one()
    )


def _verify_runtime_rls_catalog(connection: Connection, managed_tables: list[str], policy_specs: dict) -> None:
    """Verify RLS enablement, registry FORCE RLS, and the exact policy catalog."""
    if _count_rls_enabled_tables(connection, managed_tables) != len(managed_tables):
        raise SchemaCompatibilityError("managed tables do not all have row-level security enabled")

    rows = connection.execute(
        text(
            "SELECT table_rel.relname, policy.polname, policy.polcmd, policy.polpermissive, "
            "CASE WHEN cardinality(policy.polroles) = 1 "
            "THEN pg_get_userbyid(policy.polroles[1]) ELSE '<invalid>' END, "
            "pg_get_expr(policy.polqual, policy.polrelid), "
            "pg_get_expr(policy.polwithcheck, policy.polrelid) "
            "FROM pg_policy AS policy "
            "JOIN pg_class AS table_rel ON table_rel.oid = policy.polrelid "
            "JOIN pg_namespace AS namespace ON namespace.oid = table_rel.relnamespace "
            "WHERE namespace.nspname = current_schema() AND table_rel.relname IN :tables"
        ).bindparams(bindparam("tables", expanding=True)),
        {"tables": managed_tables},
    ).all()
    actual_policies = {
        (table_name, policy_name): (command, permissive, role_name, using_expression, check_expression)
        for table_name, policy_name, command, permissive, role_name, using_expression, check_expression in rows
    }
    expected_policies = {
        (table_name, policy_name): (
            command,
            True,
            RUNTIME_CAPABILITY_ROLES[policy_name.split("_", 2)[1]],
            using_expression,
            check_expression,
        )
        for (table_name, policy_name), (command, using_expression, check_expression) in policy_specs.items()
    }
    if actual_policies != expected_policies:
        raise SchemaCompatibilityError("runtime RLS policy catalog does not match the capability contract")


def _table_privilege_rows(connection, role_names: Sequence[str | None], table_names: Sequence[str]) -> list[tuple]:
    """Return the complete requested table-privilege matrix in one round trip."""
    return connection.execute(
        text(
            "WITH requested_roles(role_name) AS (SELECT unnest(CAST(:role_names AS text[]))), "
            "requested_tables(table_name) AS (SELECT unnest(CAST(:table_names AS text[]))), "
            "requested_privileges(privilege) AS (SELECT unnest(CAST(:privileges AS text[]))) "
            "SELECT role_name, table_name, privilege, "
            "has_table_privilege(COALESCE(role_name, session_user), table_name, privilege) "
            "FROM requested_roles CROSS JOIN requested_tables CROSS JOIN requested_privileges"
        ),
        {"role_names": role_names, "table_names": table_names, "privileges": list(_TABLE_PRIVILEGES)},
    ).all()


def _column_privilege_rows(connection, role_names: Sequence[str | None], table_names: Sequence[str]) -> list[tuple]:
    """Return the complete requested column-privilege matrix in one round trip."""
    column_tables: list[str] = []
    column_names: list[str] = []
    for table_name in table_names:
        for column_name in _expected_orm_table(table_name).columns.keys():
            column_tables.append(table_name)
            column_names.append(column_name)
    return connection.execute(
        text(
            "WITH requested_roles(role_name) AS (SELECT unnest(CAST(:role_names AS text[]))), "
            "requested_columns(table_name, column_name) AS ("
            "SELECT * FROM unnest(CAST(:column_tables AS text[]), CAST(:column_names AS text[]))), "
            "requested_privileges(privilege) AS (SELECT unnest(CAST(:privileges AS text[]))) "
            "SELECT role_name, table_name, column_name, privilege, "
            "has_column_privilege(COALESCE(role_name, session_user), table_name, column_name, privilege) "
            "FROM requested_roles CROSS JOIN requested_columns CROSS JOIN requested_privileges"
        ),
        {
            "role_names": role_names,
            "column_tables": column_tables,
            "column_names": column_names,
            "privileges": list(_COLUMN_PRIVILEGES),
        },
    ).all()


def _sequence_privilege_rows(connection, role_names: Sequence[str | None]) -> list[tuple]:
    """Return the complete requested application-sequence matrix in one round trip."""
    table_names, column_names = zip(*_GRAPH_SEQUENCE_TABLE_COLUMNS, strict=True)
    return connection.execute(
        text(
            "WITH requested_roles(role_name) AS (SELECT unnest(CAST(:role_names AS text[]))), "
            "requested_sequences(table_name, column_name) AS ("
            "SELECT * FROM unnest(CAST(:table_names AS text[]), CAST(:column_names AS text[]))), "
            "requested_privileges(privilege) AS (SELECT unnest(CAST(:privileges AS text[]))) "
            "SELECT role_name, table_name, column_name, sequence_name, privilege, "
            "has_sequence_privilege(COALESCE(role_name, session_user), sequence_name, privilege) "
            "FROM requested_roles CROSS JOIN requested_sequences "
            "CROSS JOIN LATERAL (SELECT pg_get_serial_sequence(table_name, column_name) AS sequence_name) resolved "
            "CROSS JOIN requested_privileges"
        ),
        {
            "role_names": role_names,
            "table_names": list(table_names),
            "column_names": list(column_names),
            "privileges": list(_SEQUENCE_PRIVILEGES),
        },
    ).all()


def _first_matrix_mismatch(actual_rows: list[tuple], expected: dict[tuple, bool]) -> tuple | None:
    """Return the first missing, extra, or incompatible privilege-matrix key."""
    actual = {tuple(row[:-1]): bool(row[-1]) if row[-1] is not None else None for row in actual_rows}
    if actual.keys() != expected.keys():
        return next(iter(actual.keys() ^ expected.keys()))
    return next((key for key, expected_value in expected.items() if actual[key] != expected_value), None)


def _expected_capability_table_grants(
    capability: str,
    role_name: str,
    managed_tables: list[str],
    table_privileges: dict,
) -> dict[tuple, bool]:
    """Build one capability's expected table-privilege matrix."""
    return {
        (role_name, table_name, privilege): privilege in table_privileges.get((capability, table_name), frozenset())
        for table_name in managed_tables
        for privilege in _TABLE_PRIVILEGES
    }


def _expected_capability_column_grants(
    capability: str,
    role_name: str,
    managed_tables: list[str],
    table_privileges: dict,
    grac_tables: frozenset[str],
) -> dict[tuple, bool]:
    """Build one capability's expected column-privilege matrix."""
    return {
        (role_name, table_name, column_name, privilege): (
            privilege in table_privileges.get((capability, table_name), frozenset())
            or (
                privilege == "UPDATE"
                and capability == GRAPH_RUNTIME_CAPABILITY
                and table_name in grac_tables
                and column_name == "id"
            )
            or (
                privilege == "UPDATE"
                and capability == COORDINATION_RUNTIME_CAPABILITY
                and table_name == _AIRLOCK_STAGING_TABLE
                and column_name in _AIRLOCK_LIFECYCLE_UPDATE_COLUMNS
            )
        )
        for table_name in managed_tables
        for column_name in _expected_orm_table(table_name).columns.keys()
        for privilege in _COLUMN_PRIVILEGES
    }


def _expected_capability_sequence_grants(capability: str, role_name: str) -> dict[tuple, bool]:
    """Build one capability's expected sequence-privilege matrix."""
    return {
        (role_name, table_name, column_name, privilege): (
            capability == GRAPH_RUNTIME_CAPABILITY and privilege in _GRAPH_SEQUENCE_PRIVILEGES
        )
        for table_name, column_name in _GRAPH_SEQUENCE_TABLE_COLUMNS
        for privilege in _SEQUENCE_PRIVILEGES
    }


def _verify_runtime_capability_grants(
    connection,
    capabilities: tuple[str, ...],
    managed_tables: list[str],
    table_privileges: dict,
    grac_tables: frozenset[str],
) -> None:
    """Verify the complete table, column, and sequence grant matrices."""
    role_names = [RUNTIME_CAPABILITY_ROLES[capability] for capability in capabilities]
    capability_by_role = {RUNTIME_CAPABILITY_ROLES[capability]: capability for capability in capabilities}
    expected_tables: dict[tuple, bool] = {}
    expected_columns: dict[tuple, bool] = {}
    expected_sequences: dict[tuple, bool] = {}
    for capability in capabilities:
        role_name = RUNTIME_CAPABILITY_ROLES[capability]
        expected_tables.update(
            _expected_capability_table_grants(capability, role_name, managed_tables, table_privileges)
        )
        expected_columns.update(
            _expected_capability_column_grants(
                capability,
                role_name,
                managed_tables,
                table_privileges,
                grac_tables,
            )
        )
        expected_sequences.update(_expected_capability_sequence_grants(capability, role_name))

    mismatch = _first_matrix_mismatch(_table_privilege_rows(connection, role_names, managed_tables), expected_tables)
    if mismatch is not None:
        role_name, table_name, _privilege = mismatch
        raise SchemaCompatibilityError(
            f"runtime grants do not match {capability_by_role[role_name]} capability on {table_name}"
        )
    mismatch = _first_matrix_mismatch(_column_privilege_rows(connection, role_names, managed_tables), expected_columns)
    if mismatch is not None:
        role_name, table_name, _column_name, _privilege = mismatch
        raise SchemaCompatibilityError(
            f"runtime column grants do not match {capability_by_role[role_name]} capability on {table_name}"
        )
    if GRAPH_RUNTIME_CAPABILITY in capabilities:
        sequence_rows = _sequence_privilege_rows(connection, role_names)
        missing_sequence = next((row[1] for row in sequence_rows if row[3] is None), None)
        if missing_sequence is not None:
            raise SchemaCompatibilityError(f"required runtime sequence is missing for {missing_sequence}")
        comparable_sequence_rows = [(row[0], row[1], row[2], row[4], row[5]) for row in sequence_rows]
        mismatch = _first_matrix_mismatch(comparable_sequence_rows, expected_sequences)
        if mismatch is not None:
            role_name, table_name, _column_name, _privilege = mismatch
            raise SchemaCompatibilityError(
                f"runtime sequence grants do not match {capability_by_role[role_name]} capability on {table_name}"
            )


def _verify_coordination_airlock_stage_function(connection: Connection) -> None:
    """Verify the atomic SECURITY DEFINER staging helper's posture and narrow EXECUTE grants."""
    rows = connection.execute(
        text(
            "SELECT proc.oid, proc.prosecdef, proc.proconfig, pg_get_userbyid(proc.proowner), "
            "has_function_privilege('public', proc.oid, 'EXECUTE'), "
            "has_function_privilege('fardb_runtime_auth', proc.oid, 'EXECUTE'), "
            "has_function_privilege('fardb_runtime_graph', proc.oid, 'EXECUTE'), "
            "has_function_privilege('fardb_runtime_coordination', proc.oid, 'EXECUTE') "
            "FROM pg_proc AS proc "
            "JOIN pg_namespace AS ns ON ns.oid = proc.pronamespace "
            "WHERE ns.nspname = current_schema() "
            "AND proc.proname = 'fardb_airlock_stage_item_v1' AND proc.pronargs = 15"
        )
    ).all()
    if len(rows) != 1:
        raise SchemaCompatibilityError("coordination airlock atomic staging function is missing or ambiguous")
    _oid, secdef, proconfig, owner_name, pub_exec, auth_exec, graph_exec, coord_exec = rows[0]
    if (
        not bool(secdef)
        or list(proconfig or ()) != ["search_path=pg_catalog"]
        or owner_name in {"fardb_runtime_auth", "fardb_runtime_graph", "fardb_runtime_coordination"}
        or bool(pub_exec)
        or bool(auth_exec)
        or bool(graph_exec)
        or not bool(coord_exec)
    ):
        raise SchemaCompatibilityError(
            "coordination airlock atomic staging function posture or grants are incompatible"
        )


def _verify_coordination_airlock_triggers(connection: Connection) -> None:
    """Verify exact immutability triggers, event bitmasks, and guard functions on airlock tables."""
    # pg_trigger.tgtype bitmasks: ROW=1, BEFORE=2, INSERT=4, DELETE=8, UPDATE=16, TRUNCATE=32
    expected_triggers = {
        (_AIRLOCK_STAGING_TABLE, "airlock_staging_guard_row", "fardb_airlock_staging_guard", 27),
        (_AIRLOCK_STAGING_TABLE, "airlock_staging_guard_truncate", "fardb_airlock_staging_guard", 34),
        (_AIRLOCK_AUTHORITY_TABLE, "airlock_authority_guard_row", "fardb_airlock_authority_guard", 31),
        (_AIRLOCK_AUTHORITY_TABLE, "airlock_authority_guard_truncate", "fardb_airlock_authority_guard", 34),
    }
    rows = connection.execute(
        text(
            "SELECT rel.relname, trg.tgname, proc.proname, trg.tgenabled, trg.tgtype, "
            "trg.tgqual IS NOT NULL AS has_when_clause, "
            "COALESCE(array_length(trg.tgattr::int2[], 1), 0) AS col_filter_count, "
            "proc.prosecdef, proc.proconfig "
            "FROM pg_trigger AS trg "
            "JOIN pg_class AS rel ON rel.oid = trg.tgrelid "
            "JOIN pg_namespace AS ns ON ns.oid = rel.relnamespace "
            "JOIN pg_proc AS proc ON proc.oid = trg.tgfoid "
            "JOIN pg_namespace AS pns ON pns.oid = proc.pronamespace "
            "WHERE ns.nspname = current_schema() AND pns.nspname = current_schema() "
            "AND NOT trg.tgisinternal AND rel.relname = ANY(:airlock_tables)"
        ),
        {"airlock_tables": list(_AIRLOCK_TABLES)},
    ).all()
    actual_triggers: set[tuple[str, str, str, int]] = set()
    for (
        table_name,
        trigger_name,
        func_name,
        enabled,
        tgtype,
        has_when_clause,
        col_filter_count,
        secdef,
        proconfig,
    ) in rows:
        if (
            enabled != "O"
            or bool(has_when_clause)
            or int(col_filter_count or 0) != 0
            or bool(secdef)
            or list(proconfig or ()) != ["search_path=pg_catalog"]
        ):
            raise SchemaCompatibilityError(
                f"coordination airlock trigger posture is incompatible on {table_name}.{trigger_name}"
            )
        actual_triggers.add((str(table_name), str(trigger_name), str(func_name), int(tgtype)))
    if actual_triggers != expected_triggers:
        raise SchemaCompatibilityError("coordination airlock immutability triggers do not match the contract")


# The catalog verifier intentionally exposes each privilege edge in one auditable matrix.
def _verify_runtime_capability_catalog(
    connection,
    capabilities: tuple[str, ...],
    *,
    combined_topology: bool | None = None,
    require_login_principals: bool = True,
) -> None:
    """Verify exact role attributes, table grants, and named RLS policies."""
    from . import resource_authority_db_models as _resource_authority_db_models  # noqa: F401
    from .relationship_assertion_db_models import GRAC_TABLE_NAMES

    managed_tables = _managed_table_names(capabilities)
    table_privileges = _runtime_table_privileges(capabilities)
    policy_specs = _runtime_policy_specs(capabilities)
    _verify_runtime_capability_roles(
        connection,
        capabilities,
        managed_tables,
        combined_topology=combined_topology,
        require_login_principals=require_login_principals,
    )
    _verify_runtime_rls_catalog(connection, managed_tables, policy_specs)
    _verify_runtime_capability_grants(
        connection,
        capabilities,
        managed_tables,
        table_privileges,
        frozenset(GRAC_TABLE_NAMES),
    )
    if COORDINATION_RUNTIME_CAPABILITY in capabilities:
        _verify_coordination_airlock_triggers(connection)
        _verify_coordination_airlock_stage_function(connection)


def _zero_capability_privileged_relation(connection) -> str | None:
    """Return one managed relation reachable by a login with no capabilities."""
    managed_tables = list(POSTGRESQL_MANAGED_TABLES)
    return connection.execute(
        text(
            "SELECT relation_name FROM ("
            "SELECT rel.relname AS relation_name FROM pg_class AS rel "
            "JOIN pg_namespace AS namespace ON namespace.oid = rel.relnamespace "
            "WHERE namespace.nspname = current_schema() "
            "AND rel.relkind IN ('r', 'p', 'v', 'm', 'f') AND rel.relname IN :tables "
            "AND (has_table_privilege(session_user, rel.oid, 'SELECT') "
            "OR has_table_privilege(session_user, rel.oid, 'INSERT') "
            "OR has_table_privilege(session_user, rel.oid, 'UPDATE') "
            "OR has_table_privilege(session_user, rel.oid, 'DELETE') "
            "OR has_table_privilege(session_user, rel.oid, 'TRUNCATE') "
            "OR has_table_privilege(session_user, rel.oid, 'REFERENCES') "
            "OR has_table_privilege(session_user, rel.oid, 'TRIGGER') "
            "OR has_any_column_privilege(session_user, rel.oid, 'SELECT') "
            "OR has_any_column_privilege(session_user, rel.oid, 'INSERT') "
            "OR has_any_column_privilege(session_user, rel.oid, 'UPDATE') "
            "OR has_any_column_privilege(session_user, rel.oid, 'REFERENCES')) "
            "UNION ALL "
            "SELECT owning_table.relname AS relation_name FROM pg_class AS sequence "
            "JOIN pg_namespace AS sequence_namespace ON sequence_namespace.oid = sequence.relnamespace "
            "JOIN pg_depend AS dependency ON dependency.objid = sequence.oid "
            "AND dependency.classid = 'pg_class'::regclass "
            "AND dependency.refclassid = 'pg_class'::regclass "
            "AND dependency.deptype IN ('a', 'i') "
            "JOIN pg_class AS owning_table ON owning_table.oid = dependency.refobjid "
            "JOIN pg_namespace AS owning_namespace ON owning_namespace.oid = owning_table.relnamespace "
            "WHERE sequence.relkind = 'S' AND sequence_namespace.nspname = current_schema() "
            "AND owning_namespace.nspname = current_schema() AND owning_table.relname IN :tables "
            "AND (has_sequence_privilege(session_user, sequence.oid, 'USAGE') "
            "OR has_sequence_privilege(session_user, sequence.oid, 'SELECT') "
            "OR has_sequence_privilege(session_user, sequence.oid, 'UPDATE'))"
            ") AS reachable LIMIT 1"
        ).bindparams(bindparam("tables", expanding=True)),
        {"tables": managed_tables},
    ).scalar()


def _runtime_login_relation_expectations(
    capabilities: tuple[str, ...],
) -> tuple[list[str], dict[tuple, bool], dict[tuple, bool]]:
    """Build the expected effective login table and column privilege matrices."""
    from . import resource_authority_db_models as _resource_authority_db_models  # noqa: F401
    from .relationship_assertion_db_models import GRAC_TABLE_NAMES

    effective_privileges = _runtime_table_privileges(capabilities)
    grac_tables = frozenset(GRAC_TABLE_NAMES)
    graph_lock_columns = (
        frozenset((table_name, "id") for table_name in grac_tables)
        if GRAPH_RUNTIME_CAPABILITY in capabilities
        else frozenset()
    )
    airlock_update_columns = (
        frozenset((_AIRLOCK_STAGING_TABLE, column_name) for column_name in _AIRLOCK_LIFECYCLE_UPDATE_COLUMNS)
        if COORDINATION_RUNTIME_CAPABILITY in capabilities
        else frozenset()
    )
    managed_tables = _managed_table_names(capabilities)
    expected_tables: dict[tuple, bool] = {}
    expected_columns: dict[tuple, bool] = {}
    for table_name in managed_tables:
        expected = frozenset(
            privilege
            for capability in capabilities
            for privilege in effective_privileges.get((capability, table_name), frozenset())
        )
        expected_tables.update(
            {(None, table_name, privilege): privilege in expected for privilege in _TABLE_PRIVILEGES}
        )
        expected_columns.update(
            {
                (None, table_name, column_name, privilege): privilege in expected
                or (
                    privilege == "UPDATE"
                    and (
                        (table_name, column_name) in graph_lock_columns
                        or (table_name, column_name) in airlock_update_columns
                    )
                )
                for column_name in _expected_orm_table(table_name).columns.keys()
                for privilege in _COLUMN_PRIVILEGES
            }
        )
    return managed_tables, expected_tables, expected_columns


def _verify_runtime_login_relation_grants(connection, capabilities: tuple[str, ...]) -> None:
    """Verify effective login relation privileges in two set-based round trips."""
    if not capabilities:
        relation_name = _zero_capability_privileged_relation(connection)
        if relation_name is not None:
            raise SchemaCompatibilityError(f"runtime login grants are incompatible on {relation_name}")
        return

    managed_tables, expected_tables, expected_columns = _runtime_login_relation_expectations(capabilities)

    mismatch = _first_matrix_mismatch(_table_privilege_rows(connection, [None], managed_tables), expected_tables)
    if mismatch is not None:
        _role_name, table_name, _privilege = mismatch
        raise SchemaCompatibilityError(f"runtime login grants are incompatible on {table_name}")
    mismatch = _first_matrix_mismatch(_column_privilege_rows(connection, [None], managed_tables), expected_columns)
    if mismatch is not None:
        _role_name, table_name, _column_name, _privilege = mismatch
        raise SchemaCompatibilityError(f"runtime login column grants are incompatible on {table_name}")


def _verify_runtime_login_sequence_grants(
    connection,
    capabilities: tuple[str, ...],
) -> None:
    """Verify effective login sequence privileges in one set-based round trip."""
    expected_privileges = _GRAPH_SEQUENCE_PRIVILEGES if GRAPH_RUNTIME_CAPABILITY in capabilities else frozenset()
    expected_sequences: dict[tuple, bool] = {}
    for table_name, column_name in _GRAPH_SEQUENCE_TABLE_COLUMNS:
        for privilege in _SEQUENCE_PRIVILEGES:
            expected_sequences[(None, table_name, column_name, privilege)] = privilege in expected_privileges

    sequence_rows = _sequence_privilege_rows(connection, [None])
    missing_sequence = next((row[1] for row in sequence_rows if row[3] is None), None)
    if missing_sequence is not None:
        raise SchemaCompatibilityError(f"required runtime sequence is missing for {missing_sequence}")
    comparable_sequence_rows = [(row[0], row[1], row[2], row[4], row[5]) for row in sequence_rows]
    mismatch = _first_matrix_mismatch(comparable_sequence_rows, expected_sequences)
    if mismatch is not None:
        _role_name, table_name, _column_name, _privilege = mismatch
        raise SchemaCompatibilityError(f"runtime login sequence grants are incompatible on {table_name}")


def _verify_expected_table_catalog(inspector, capabilities: tuple[str, ...]) -> None:
    """Verify exactly the tables selected by one runtime capability profile."""
    actual_tables = set(inspector.get_table_names())
    expected_tables = set(_managed_table_names(capabilities)) if capabilities else set(Base.metadata.tables)
    missing_tables = sorted(expected_tables - actual_tables)
    if missing_tables:
        raise SchemaCompatibilityError(f"database schema missing required tables: {', '.join(missing_tables)}")
    for table_name in sorted(expected_tables):
        _verify_table_schema(inspector, table_name)


def _verify_profile_specific_schema(
    engine: Engine | _ConnectionBoundEngine,
    inspector,
    backend: str,
    capabilities: tuple[str, ...],
    *,
    combined_topology: bool | None = None,
    require_login_principals: bool = True,
) -> None:
    """Verify graph-only invariants and the PostgreSQL authority catalog."""
    from .migrations import postgresql_heartbeat_schema_gaps
    from .relationship_assertion_schema import verify_relationship_assertion_schema
    from .resource_authority_schema import verify_resource_authority_schema

    graph_selected = GRAPH_RUNTIME_CAPABILITY in capabilities
    if backend == "postgresql" and graph_selected:
        heartbeat_gaps = postgresql_heartbeat_schema_gaps(inspector)
        if heartbeat_gaps:
            raise SchemaCompatibilityError(
                "database rebuild compatibility requirements are missing: " + ", ".join(heartbeat_gaps)
            )
    if graph_selected or (backend == "sqlite" and not capabilities):
        verify_relationship_assertion_schema(engine)
        verify_resource_authority_schema(engine)
        membership.verify_membership(engine)
    if backend == "postgresql":
        with engine.connect() as connection:
            _verify_runtime_capability_catalog(
                connection,
                capabilities,
                combined_topology=combined_topology,
                require_login_principals=require_login_principals,
            )


class _ConnectionBoundEngine:
    """Expose verification-only engine operations on one caller-owned connection."""

    def __init__(self, engine: Engine, connection: Connection) -> None:
        """Reject a connection belonging to any other engine."""
        if connection.engine is not engine:
            raise SchemaCompatibilityError("verification connection does not belong to its engine")
        self.url = engine.url
        self._connection = connection

    def connect(self) -> AbstractContextManager[Connection]:
        """Reuse the caller-owned connection without closing or replacing it."""
        return nullcontext(self._connection)


def _schema_verification_profile(
    engine: Engine, required_capabilities: tuple[str, ...] | set[str] | frozenset[str]
) -> tuple[str, tuple[str, ...]]:
    """Select backend and validate the explicit PostgreSQL capability profile."""
    backend = make_url(engine.url).get_backend_name()
    normalized_capabilities = _normalized_runtime_capabilities(required_capabilities)
    if backend == "postgresql" and not normalized_capabilities:
        raise SchemaCompatibilityError(
            "PostgreSQL schema verification requires an explicit non-empty capability profile"
        )
    if backend == "sqlite":
        # Connection-local UDF/pragma setup is not persistent schema mutation.
        configure_sqlite_engine(engine)
    return backend, normalized_capabilities


def verify_database_schema(
    engine: Engine,
    *,
    required_capabilities: tuple[str, ...] | set[str] | frozenset[str] = (),
    combined_topology: bool | None = None,
    verification_connection=None,
    require_login_principals: bool = False,
) -> None:
    """Verify the asset-store schema without creating, altering, or repairing it.

    The explicit operator migration path remains responsible for every schema
    mutation. Runtime callers use this function to fail closed when required
    tables, columns, constraints, indexes, or GRAC authority guards are absent.

    Parameters:
        engine: SQLAlchemy engine connected with runtime application authority.
        required_capabilities: Runtime capability profile to verify.
        combined_topology: Optional override for combined topology evaluation.
        require_login_principals: Whether to require provisioned runtime logins (defaults to False for migration time).

    Raises:
        SchemaCompatibilityError: If the schema or authority posture is not compatible.
    """
    # Register every ORM table on Base.metadata before selecting the profile scope.
    from . import relationship_assertion_db_models as _relationship_assertion_db_models  # noqa: F401
    from . import resource_authority_db_models as _resource_authority_db_models  # noqa: F401

    backend, normalized_capabilities = _schema_verification_profile(engine, required_capabilities)

    try:
        bound_engine = (
            _ConnectionBoundEngine(engine, verification_connection) if verification_connection is not None else engine
        )
        inspector = inspect(verification_connection if verification_connection is not None else engine)
        _verify_expected_table_catalog(inspector, normalized_capabilities)
        _verify_profile_specific_schema(
            bound_engine,
            inspector,
            backend,
            normalized_capabilities,
            combined_topology=combined_topology,
            require_login_principals=require_login_principals,
        )
    except SchemaCompatibilityError:
        raise
    except (PermissionError, RuntimeError) as exc:
        # GRAC verification emits bounded repository-owned invariant messages.
        raise SchemaCompatibilityError(str(exc)) from None
    except Exception as exc:  # noqa: BLE001 - sanitize driver/catalog errors at the runtime boundary
        raise SchemaCompatibilityError(
            f"database schema compatibility verification failed ({type(exc).__name__})"
        ) from None


def verify_runtime_database_authority(  # skipcq: PY-R1000
    engine: Engine,
    *,
    required_capabilities: tuple[str, ...] | set[str] | frozenset[str] = (),
    combined_topology: bool | None = None,
    verification_connection=None,
) -> None:
    """Require a PostgreSQL runtime role without schema-migration authority."""
    backend = make_url(engine.url).get_backend_name()
    if backend != "postgresql":
        return

    normalized_capabilities = _normalized_runtime_capabilities(required_capabilities)
    try:
        managed_tables = (
            _managed_table_names(normalized_capabilities)
            if normalized_capabilities
            else list(POSTGRESQL_MANAGED_TABLES)
        )
        bound_engine = (
            _ConnectionBoundEngine(engine, verification_connection) if verification_connection is not None else engine
        )
        with bound_engine.connect() as connection:
            restricted = connection.execute(
                text(
                    "SELECT current_schema() IS NOT NULL AND NOT EXISTS ("
                    "SELECT 1 FROM pg_roles AS assumable "
                    "WHERE (assumable.oid = login.oid "
                    "OR CASE WHEN current_setting('server_version_num')::integer >= 160000 THEN "
                    "(pg_has_role(login.oid, assumable.oid, 'USAGE') "
                    "OR pg_has_role(login.oid, assumable.oid, 'SET')) "
                    "ELSE pg_has_role(login.oid, assumable.oid, 'MEMBER') END) "
                    "AND (assumable.rolsuper OR assumable.rolcreaterole "
                    "OR assumable.rolcreatedb OR assumable.rolbypassrls OR assumable.rolreplication "
                    "OR has_database_privilege(assumable.oid, current_database(), 'CREATE') "
                    "OR EXISTS (SELECT 1 FROM pg_namespace AS namespace "
                    "WHERE has_schema_privilege(assumable.oid, namespace.oid, 'CREATE')) "
                    "OR EXISTS (SELECT 1 FROM pg_class AS auth_rel "
                    "JOIN pg_namespace AS auth_namespace ON auth_namespace.oid = auth_rel.relnamespace "
                    "WHERE auth_namespace.nspname = current_schema() "
                    "AND auth_rel.relkind IN ('r', 'p', 'v', 'm', 'f') "
                    "AND auth_rel.relname = ANY(:auth_tables) AND (auth_rel.relowner = assumable.oid "
                    "OR has_table_privilege(assumable.oid, auth_rel.oid, 'SELECT') "
                    "OR has_table_privilege(assumable.oid, auth_rel.oid, 'INSERT') "
                    "OR has_table_privilege(assumable.oid, auth_rel.oid, 'UPDATE') "
                    "OR has_table_privilege(assumable.oid, auth_rel.oid, 'DELETE') "
                    "OR has_table_privilege(assumable.oid, auth_rel.oid, 'TRUNCATE') "
                    "OR has_table_privilege(assumable.oid, auth_rel.oid, 'REFERENCES') "
                    "OR has_table_privilege(assumable.oid, auth_rel.oid, 'TRIGGER') "
                    "OR has_any_column_privilege(assumable.oid, auth_rel.oid, 'SELECT') "
                    "OR has_any_column_privilege(assumable.oid, auth_rel.oid, 'INSERT') "
                    "OR has_any_column_privilege(assumable.oid, auth_rel.oid, 'UPDATE') "
                    "OR has_any_column_privilege(assumable.oid, auth_rel.oid, 'REFERENCES'))) "
                    "OR EXISTS (SELECT 1 FROM pg_class AS auth_sequence "
                    "JOIN pg_namespace AS auth_sequence_namespace "
                    "ON auth_sequence_namespace.oid = auth_sequence.relnamespace "
                    "JOIN pg_depend AS auth_dependency ON auth_dependency.objid = auth_sequence.oid "
                    "AND auth_dependency.classid = 'pg_class'::regclass "
                    "AND auth_dependency.refclassid = 'pg_class'::regclass "
                    "AND auth_dependency.deptype IN ('a', 'i') "
                    "JOIN pg_class AS auth_table ON auth_table.oid = auth_dependency.refobjid "
                    "JOIN pg_namespace AS auth_table_namespace "
                    "ON auth_table_namespace.oid = auth_table.relnamespace "
                    "WHERE auth_sequence.relkind = 'S' "
                    "AND auth_sequence_namespace.nspname = current_schema() "
                    "AND auth_table_namespace.nspname = current_schema() "
                    "AND auth_table.relname = ANY(:auth_tables) "
                    "AND (auth_sequence.relowner = assumable.oid "
                    "OR has_sequence_privilege(assumable.oid, auth_sequence.oid, 'USAGE') "
                    "OR has_sequence_privilege(assumable.oid, auth_sequence.oid, 'SELECT') "
                    "OR has_sequence_privilege(assumable.oid, auth_sequence.oid, 'UPDATE'))) "
                    "OR EXISTS (SELECT 1 FROM pg_namespace AS namespace "
                    "WHERE namespace.nspname = current_schema() "
                    "AND namespace.nspowner = assumable.oid) "
                    "OR EXISTS (SELECT 1 FROM pg_database AS database "
                    "WHERE database.datname = current_database() "
                    "AND database.datdba = assumable.oid) "
                    "OR EXISTS (SELECT 1 FROM pg_class AS rel "
                    "JOIN pg_namespace AS namespace ON namespace.oid = rel.relnamespace "
                    "WHERE namespace.nspname = current_schema() "
                    "AND rel.relowner = assumable.oid "
                    "AND (rel.relname IN :tables OR (rel.relkind = 'S' "
                    "AND EXISTS (SELECT 1 FROM pg_depend AS dependency "
                    "JOIN pg_class AS owning_table ON owning_table.oid = dependency.refobjid "
                    "JOIN pg_namespace AS owning_namespace ON owning_namespace.oid = owning_table.relnamespace "
                    "WHERE dependency.classid = 'pg_class'::regclass "
                    "AND dependency.refclassid = 'pg_class'::regclass "
                    "AND dependency.objid = rel.oid "
                    "AND dependency.deptype IN ('a', 'i') "
                    "AND owning_namespace.nspname = current_schema() "
                    "AND owning_table.relname IN :sequence_tables)))) "
                    "OR EXISTS (SELECT 1 FROM pg_proc AS proc "
                    "JOIN pg_namespace AS namespace ON namespace.oid = proc.pronamespace "
                    "WHERE namespace.nspname = current_schema() "
                    "AND proc.proname = ANY(:guard_functions) "
                    "AND proc.pronargs = 0 AND (proc.proowner = assumable.oid "
                    "OR has_function_privilege(assumable.oid, proc.oid, 'EXECUTE'))))) "
                    "FROM pg_roles AS login WHERE login.rolname = session_user"
                ).bindparams(
                    bindparam("tables", expanding=True),
                    bindparam("sequence_tables", expanding=True),
                ),
                {
                    "auth_table": AUTH_RUNTIME_TABLE,
                    "auth_tables": [AUTH_RUNTIME_TABLE, *TENANT_IDENTITY_TABLES],
                    "tables": managed_tables,
                    "sequence_tables": managed_tables,
                    "guard_functions": list(_GUARD_FUNCTION_NAMES),
                },
            ).scalar_one()
            if not restricted:
                raise SchemaCompatibilityError(
                    "runtime database role retains schema-migration authority or cross-profile authority"
                )
            expected_roles = {RUNTIME_CAPABILITY_ROLES[name] for name in normalized_capabilities}
            actual_roles = set(
                connection.execute(
                    text(
                        "SELECT assumable.rolname FROM pg_roles AS login "
                        "JOIN pg_roles AS assumable ON assumable.oid <> login.oid "
                        "AND CASE WHEN current_setting('server_version_num')::integer >= 160000 THEN "
                        "(pg_has_role(login.oid, assumable.oid, 'USAGE') "
                        "OR pg_has_role(login.oid, assumable.oid, 'SET')) "
                        "ELSE pg_has_role(login.oid, assumable.oid, 'MEMBER') END "
                        "WHERE login.rolname = session_user"
                    )
                )
                .scalars()
                .all()
            )
            if actual_roles != expected_roles:
                raise SchemaCompatibilityError("runtime login capability memberships are incompatible")
            if normalized_capabilities:
                _verify_runtime_capability_catalog(
                    connection,
                    normalized_capabilities,
                    combined_topology=combined_topology,
                    require_login_principals=True,
                )
            _verify_runtime_login_relation_grants(connection, normalized_capabilities)
            if GRAPH_RUNTIME_CAPABILITY in normalized_capabilities:
                _verify_runtime_login_sequence_grants(connection, normalized_capabilities)
    except SchemaCompatibilityError:
        raise
    except Exception as exc:  # noqa: BLE001 - sanitize driver/catalog errors at the runtime boundary
        raise SchemaCompatibilityError(
            f"runtime database authority verification failed ({type(exc).__name__})"
        ) from None
