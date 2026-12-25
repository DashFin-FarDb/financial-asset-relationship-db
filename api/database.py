"""
Lightweight database helpers for the API layer.

This module provides a dual-database abstraction supporting both SQLite (for local/dev)
and PostgreSQL (for production/hosted deployments). The module uses import-time
configuration to determine the database type based on the DATABASE_URL environment
variable.

Parameter Binding Security:
---------------------------
Database values must be supplied through DB-API parameter binding. Query strings
are repository-owned SQL statements; user-controlled values must be passed via the
parameters argument and must not be interpolated into SQL strings.

The module handles two parameter placeholder styles:

1. SQLite: Uses '?' placeholders (qmark style)
    Example: "SELECT * FROM users WHERE id = ?"

2. PostgreSQL: Uses '%s' placeholders (format style, per DB-API 2.0 standard via psycopg2)
    Example: "SELECT * FROM users WHERE id = %s"

For the limited set of internal queries used in this module and api/auth.py, the module
converts '?' placeholders to '%s' when using PostgreSQL. This conversion is intentionally
simple and only safe for the known internal SQL queries that do not contain literal ? or %
characters in string literals.

IMPORTANT: psycopg2 uses %s for ALL types (not just strings). The %s is a placeholder
that psycopg2 replaces with properly escaped values. It does NOT use $1, $2, etc.
(those are server-side prepared statement placeholders, not client-side parameter binding).

Connection Pooling:
------------------
PostgreSQL connections use a thread-safe ``psycopg2.pool.ThreadedConnectionPool``
keyed by target URL and statement timeout (configurable via ``API_DB_POOL_ENABLED``
and ``API_DB_POOL_MAX_CONN``), with automatic disposal on process exit (H-P3-04 /
ADR 0002 Phase 4). Bounded cancellable operations use dedicated connections so
cancellation cannot poison shared pool state.
"""

from __future__ import annotations

import atexit
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from src.config.settings import get_settings
from src.data.database import POSTGRESQL_MANAGED_TABLES, SchemaCompatibilityError
from src.data.runtime_role_membership import (
    get_approved_login_principals,
    login_membership_sql,
)
from src.data.tenant_identity_db_models import TENANT_IDENTITY_TABLES

AUTH_RUNTIME_ROLE = "fardb_runtime_auth"
_NON_AUTH_MANAGED_TABLES = tuple(
    table for table in POSTGRESQL_MANAGED_TABLES if table not in ("user_credentials", *TENANT_IDENTITY_TABLES)
)
_POSTGRES_CONNECT_TIMEOUT_SECONDS = 10
_POSTGRES_STATEMENT_TIMEOUT_MILLISECONDS = 15_000


class _PostgresOperationGuard:
    """Track and cancel PostgreSQL connections owned by one bounded operation."""

    def __init__(self) -> None:
        """Create an empty, active operation guard."""
        self._cancelled = threading.Event()
        self._connections: set[Any] = set()
        self._lock = threading.Lock()

    def register(self, connection: Any) -> None:
        """Track a connection or reject it when cancellation already won the race."""
        with self._lock:
            if self._cancelled.is_set():
                connection.close()
                raise RuntimeError("PostgreSQL operation was cancelled")
            self._connections.add(connection)

    def unregister(self, connection: Any) -> None:
        """Stop tracking a connection after its normal context-manager cleanup."""
        with self._lock:
            self._connections.discard(connection)

    def cancel(self) -> None:
        """Cancel and close every active connection without exposing driver details."""
        with self._lock:
            self._cancelled.set()
            connections = tuple(self._connections)
            self._connections.clear()
        for connection in connections:
            with suppress(Exception):
                connection.cancel()
            with suppress(Exception):
                connection.close()


_POSTGRES_OPERATION_GUARD = ContextVar[_PostgresOperationGuard | None](
    "postgres_operation_guard",
    default=None,
)


@contextmanager
def _bind_postgres_operation_guard(guard: _PostgresOperationGuard) -> Iterator[None]:
    """Bind a cancellation guard to database helpers in the current worker context."""
    token = _POSTGRES_OPERATION_GUARD.set(guard)
    try:
        yield
    finally:
        _POSTGRES_OPERATION_GUARD.reset(token)


def _cross_profile_authority_sql(role_alias: str) -> str:
    """Build the shared cross-profile authority checks for one fixed role alias."""
    role_oid = {"role": "role.oid", "assumable": "assumable.oid"}.get(role_alias)
    if role_oid is None:
        raise ValueError("unsupported PostgreSQL role alias")
    return "".join(
        (
            "(EXISTS (SELECT 1 FROM pg_class AS cross_rel "
            "JOIN pg_namespace AS cross_namespace ON cross_namespace.oid = cross_rel.relnamespace "
            "WHERE cross_namespace.nspname = current_schema() "
            "AND cross_rel.relkind IN ('r', 'p', 'v', 'm', 'f') "
            "AND cross_rel.relname = ANY(%s) AND (cross_rel.relowner = ",
            role_oid,
            " OR has_table_privilege(",
            role_oid,
            ", cross_rel.oid, 'SELECT') OR has_table_privilege(",
            role_oid,
            ", cross_rel.oid, 'INSERT') OR has_table_privilege(",
            role_oid,
            ", cross_rel.oid, 'UPDATE') OR has_table_privilege(",
            role_oid,
            ", cross_rel.oid, 'DELETE') OR has_table_privilege(",
            role_oid,
            ", cross_rel.oid, 'TRUNCATE') OR has_table_privilege(",
            role_oid,
            ", cross_rel.oid, 'REFERENCES') OR has_table_privilege(",
            role_oid,
            ", cross_rel.oid, 'TRIGGER') OR has_any_column_privilege(",
            role_oid,
            ", cross_rel.oid, 'SELECT') OR has_any_column_privilege(",
            role_oid,
            ", cross_rel.oid, 'INSERT') OR has_any_column_privilege(",
            role_oid,
            ", cross_rel.oid, 'UPDATE') OR has_any_column_privilege(",
            role_oid,
            ", cross_rel.oid, 'REFERENCES'))) OR EXISTS (SELECT 1 FROM pg_class AS cross_sequence "
            "JOIN pg_namespace AS cross_sequence_namespace "
            "ON cross_sequence_namespace.oid = cross_sequence.relnamespace "
            "JOIN pg_depend AS cross_dependency ON cross_dependency.objid = cross_sequence.oid "
            "AND cross_dependency.classid = 'pg_class'::regclass "
            "AND cross_dependency.refclassid = 'pg_class'::regclass "
            "AND cross_dependency.deptype IN ('a', 'i') "
            "JOIN pg_class AS cross_table ON cross_table.oid = cross_dependency.refobjid "
            "JOIN pg_namespace AS cross_table_namespace ON cross_table_namespace.oid = cross_table.relnamespace "
            "WHERE cross_sequence.relkind = 'S' AND cross_sequence_namespace.nspname = current_schema() "
            "AND cross_table_namespace.nspname = current_schema() AND cross_table.relname = ANY(%s) "
            "AND (cross_sequence.relowner = ",
            role_oid,
            " OR has_sequence_privilege(",
            role_oid,
            ", cross_sequence.oid, 'USAGE') OR has_sequence_privilege(",
            role_oid,
            ", cross_sequence.oid, 'SELECT') OR has_sequence_privilege(",
            role_oid,
            ", cross_sequence.oid, 'UPDATE'))) OR EXISTS (SELECT 1 FROM pg_proc AS cross_proc "
            "JOIN pg_namespace AS cross_proc_namespace ON cross_proc_namespace.oid = cross_proc.pronamespace "
            "WHERE cross_proc_namespace.nspname = current_schema() "
            "AND cross_proc.proname = 'grac_v1_reject_mutation' AND cross_proc.pronargs = 0 "
            "AND (cross_proc.proowner = ",
            role_oid,
            " OR has_function_privilege(",
            role_oid,
            ", cross_proc.oid, 'EXECUTE'))))",
        )
    )


def _auth_safe_role_sql(require_login_principals: bool = True) -> str:
    """Build the read-only auth capability role SQL verification query."""
    return "".join(
        (
            "SELECT COUNT(*) = 1 FROM pg_roles AS role WHERE role.rolname = %s "
            "AND NOT role.rolcanlogin AND NOT role.rolsuper AND NOT role.rolcreatedb "
            "AND NOT role.rolcreaterole AND NOT role.rolbypassrls AND NOT role.rolreplication "
            "AND NOT has_database_privilege(role.oid, current_database(), 'CREATE') "
            "AND NOT EXISTS (SELECT 1 FROM pg_namespace AS namespace "
            "WHERE has_schema_privilege(role.oid, namespace.oid, 'CREATE')) "
            "AND NOT ",
            _cross_profile_authority_sql("role"),
            " ",
            "AND NOT EXISTS (SELECT 1 FROM pg_auth_members AS membership WHERE membership.member = role.oid) "
            "AND NOT EXISTS (SELECT 1 FROM pg_auth_members AS membership "
            "WHERE membership.roleid = role.oid AND membership.admin_option "
            "AND membership.member <> (SELECT datdba FROM pg_database WHERE datname = current_database())) "
            "AND (",
            login_membership_sql(require_login_principals=require_login_principals, dbapi=True),
            ")",
        )
    )


_AUTH_SAFE_ROLE_SQL = _auth_safe_role_sql(require_login_principals=True)


def _is_postgres_url(url: str) -> bool:
    """
    Determine whether a database URL is a PostgreSQL connection string.

    Parameters:
        url (str): Database URL to check.

    Returns:
        bool: True if the URL starts with postgresql:// or postgres://, False otherwise.
    """
    url_lower = url.lower().strip()
    return url_lower.startswith("postgresql://") or url_lower.startswith("postgres://")


def _is_sqlite_url(url: str) -> bool:
    """
    Determine whether a database URL is a SQLite connection string.

    Parameters:
        url (str): Database URL to check.

    Returns:
        bool: True if the URL starts with sqlite:, False otherwise.
    """
    return url.lower().strip().startswith("sqlite:")


def _get_database_url() -> str:
    """
    Read the API database URL from centralized runtime settings.

    DATABASE_URL remains canonical. POSTGRES_URL may be exposed by hosted
    providers such as Vercel Postgres and is resolved as a fallback by the
    settings layer when DATABASE_URL is not set.

    Returns:
        The configured database URL.

    Raises:
        ValueError: If neither DATABASE_URL nor POSTGRES_URL is configured.
    """
    database_url = get_settings().database_url
    if not database_url:
        raise ValueError("No database URL configured. Set DATABASE_URL or POSTGRES_URL.")
    return database_url


def _normalize_sqlite_path(parsed_path: str) -> str:
    """
    Decode percent-encoding in a SQLite URL path.

    Parameters:
        parsed_path (str): The raw path component extracted from a parsed SQLite URL, possibly containing
            percent-encoded characters.

    Returns:
        str: The path with percent-encoded sequences decoded.
    """
    return unquote(parsed_path)


def _is_standard_memory_path(parsed: object, normalized_path: str) -> bool:
    """
    Determine whether a parsed SQLite URL refers to the standard SQLite in-memory database.

    Parameters:
        parsed (object): Result of urllib.parse.urlparse (or similar) whose `netloc` may be ":memory:".
        normalized_path (str): Percent-decoded path component of the URL.

    Returns:
        bool: `True` if `parsed.netloc == ":memory:"` or `normalized_path` is `":memory:"` or
            `"/:memory:"`, `False` otherwise.
    """
    parsed_netloc = getattr(parsed, "netloc", "")
    return parsed_netloc == ":memory:" or normalized_path in {":memory:", "/:memory:"}


def _resolve_uri_style_memory_path(
    path: str,
    query: str,
) -> str | None:
    """
    Return a URI-style SQLite in-memory path extracted from a URL path component.

    If `path` represents a URI-style in-memory database (after removing leading
    slashes and beginning with `file:` and containing `:memory:`), return the
    normalized URI string. If `query` is non-empty, append it prefixed with `?`.

    Parameters:
        path (str): URL path component that may include leading slashes and a
            `file:` URI indicating an in-memory database.
        query (str): Raw query string (without a leading '?') to append when
            present.

    Returns:
        str | None: The normalized URI-style memory path with `?{query}` appended
            if `query` is non-empty, or `None` if `path` is not a URI-style memory
            database.
    """
    if not path.lstrip("/").startswith("file:") or ":memory:" not in path:
        return None
    result = path.lstrip("/")
    if query:
        result += f"?{query}"
    return result


def _resolve_file_path(path: str) -> str:
    """
    Convert a normalized SQLite file path component into an absolute filesystem path.

    Handles four forms:
    - Windows drive paths prefixed by URL parsing with a slash (e.g., "/C:/foo") drop that slash.
    - Absolute paths starting with a single leading slash (e.g., "/foo") are resolved as-is.
    - UNC-like paths starting with two leading slashes (e.g., "//server/path") drop the first slash and are resolved.
    - Rootless or relative-looking paths have any leading slashes removed and are resolved
        relative to the current working directory.

    Parameters:
        path (str): Normalized SQLite path component; may be absolute ("/..."), UNC-like ("//..."), or rootless.

    Returns:
        str: The resolved absolute filesystem path.
    """
    windows_path = Path(path[1:]) if path.startswith("/") else None
    if windows_path is not None and windows_path.drive:
        return str(windows_path.resolve())
    if path.startswith("/") and not path.startswith("//"):
        return str(Path(path).resolve())
    if path.startswith("//"):
        return str(Path(path[1:]).resolve())
    return str(Path(path.lstrip("/")).resolve())


def _resolve_sqlite_path(url: str) -> str:
    """
    Resolve a SQLite URL to a filesystem path or in-memory indicator.

    Accept SQLite URLs with schemes like `sqlite:///relative.db`,
    `sqlite:////absolute/path.db`, and `sqlite:///:memory:`.
    Percent-encodings in the URL path are decoded before resolution.
    For in-memory URLs (`:memory:` or `/:memory:`), return the literal string
    `":memory:"`. URI-style memory databases like
    `sqlite:///file::memory:?cache=shared` are returned as-is.

    Parameters:
        url (str): SQLite URL to resolve.

    Returns:
        str: Filesystem path for file-based URLs, the literal string `":memory:"`
            for standard in-memory databases, or the original URI-style memory path.
    """
    parsed = urlparse(url)
    if parsed.scheme != "sqlite":
        raise ValueError(f"Not a valid sqlite URI: {url}")

    normalized_path = parsed.path.rstrip("/")
    if _is_standard_memory_path(parsed, normalized_path):
        return ":memory:"

    path = _normalize_sqlite_path(parsed.path)
    uri_memory_path = _resolve_uri_style_memory_path(path, parsed.query)
    if uri_memory_path is not None:
        return uri_memory_path

    return _resolve_file_path(path)


DATABASE_URL = _get_database_url()

# Determine database type and resolve path/connection info
if _is_postgres_url(DATABASE_URL):
    DATABASE_TYPE = "postgresql"
    DATABASE_PATH = DATABASE_URL  # For PostgreSQL, store the full connection string
elif _is_sqlite_url(DATABASE_URL):
    DATABASE_TYPE = "sqlite"
    DATABASE_PATH = _resolve_sqlite_path(DATABASE_URL)
else:
    raise ValueError(
        f"Unsupported database URL scheme: {urlparse(DATABASE_URL).scheme or '<empty>'}. "
        "Supported schemes are: sqlite:, postgresql://, postgres://"
    )

_MEMORY_CONNECTION_LOCK = threading.Lock()
# Separate reentrant lock used to serialize concurrent use of the shared in-memory connection.
_MEMORY_USE_LOCK = threading.RLock()
_DATABASE_BINDING_LOCK = threading.RLock()
_CREDENTIAL_COLUMNS = ("id", "username", "email", "full_name", "hashed_password", "disabled")
_CREDENTIAL_COLUMN_SET = frozenset(_CREDENTIAL_COLUMNS)
_POSTGRES_CREDENTIAL_COLUMN_NAMES_SQL = (
    "SELECT string_agg(column_name, ',' ORDER BY column_name) "
    "FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'user_credentials'"
)
_SQLITE_CREDENTIAL_COLUMN_NAMES_SQL = "SELECT group_concat(name, ',') FROM pragma_table_info('user_credentials')"


def _is_memory_db(path: str | None = None) -> bool:
    """
    Determine whether a SQLite database path denotes an in-memory database.

    If `path` is omitted, the configured ``DATABASE_PATH`` is evaluated. The function treats the
    literal ":memory:" and file-style URIs whose path component is exactly ":memory:" (for
    example, "file::memory:" or "file::memory:?cache=shared") as in-memory targets. It does not
    treat file URIs where ":memory:" appears as part of a filesystem path or URIs that use
    `mode=memory` as in-memory.

    Parameters:
        path (str | None): Database path or URI to evaluate. If omitted, `DATABASE_PATH` is used.

    Returns:
        bool: `True` if the evaluated target denotes an in-memory SQLite database, `False` otherwise.
    """
    target = _effective_database_target().path if path is None else path
    if target == ":memory:":
        return True

    # SQLite supports URI-style memory databases such as
    # ``file::memory:?cache=shared``.
    # The :memory: token must be the entire path component
    # (not part of a longer path).
    parsed = urlparse(target)
    return parsed.scheme == "file" and (parsed.path == ":memory:" or ":memory:" in parsed.query)


def _create_postgres_connection(*, statement_timeout_milliseconds: int | None = None):
    """
    Create a PostgreSQL database connection using psycopg2.

    Returns:
        A psycopg2 connection object.

    Raises:
        ImportError: If psycopg2 is not installed.
        Exception: If connection fails.
    """
    try:
        import psycopg2  # type: ignore[import-untyped]
        import psycopg2.extras  # type: ignore[import-untyped]
    except ImportError as exc:
        raise ImportError(
            "psycopg2-binary is required for PostgreSQL support. Install it with: pip install psycopg2-binary"
        ) from exc

    connection_options: dict[str, Any] = {"connect_timeout": _POSTGRES_CONNECT_TIMEOUT_SECONDS}
    if statement_timeout_milliseconds is not None:
        connection_options["options"] = f"-c statement_timeout={statement_timeout_milliseconds}"
    conn = psycopg2.connect(_effective_database_target().url, **connection_options)
    return conn


class DatabasePoolExhaustedError(RuntimeError):
    """Raised when the API database connection pool has no available capacity."""


_DEFAULT_CREATE_POSTGRES_CONNECTION = _create_postgres_connection
_POSTGRES_POOL_LOCK = threading.Lock()
_POSTGRES_POOLS: dict[tuple[str, int | None], Any] = {}
_POSTGRES_POOL_SEMAPHORES: dict[tuple[str, int | None], threading.BoundedSemaphore] = {}


def _is_postgres_pool_enabled() -> bool:
    """Return whether PostgreSQL connection pooling is enabled for ordinary API requests."""
    raw = os.getenv("API_DB_POOL_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _postgres_pool_max_connections() -> int:
    """Return the bounded maximum PostgreSQL pool size for this worker process."""
    raw = os.getenv("API_DB_POOL_MAX_CONN", "5").strip()
    try:
        return max(1, min(int(raw), 50))
    except ValueError:
        return 5


def get_auth_db_concurrency_limit() -> int:
    """Return the reconciled worker concurrency limit matching the API DB pool capacity."""
    return _postgres_pool_max_connections()


def _postgres_pool_acquire_timeout_seconds() -> float:
    """Return the bounded wait ceiling when acquiring a pooled PostgreSQL connection."""
    raw = os.getenv("API_DB_POOL_ACQUIRE_TIMEOUT_SECONDS", "0.25").strip()
    try:
        return max(0.0, min(float(raw), 30.0))
    except ValueError:
        return 0.25


def _get_or_create_postgres_pool(url: str, statement_timeout_milliseconds: int | None) -> Any:
    """Return a thread-safe psycopg2 ThreadedConnectionPool for the target and timeout."""
    key = (url, statement_timeout_milliseconds)
    with _POSTGRES_POOL_LOCK:
        pool = _POSTGRES_POOLS.get(key)
        if pool is not None and not getattr(pool, "closed", False):
            return pool

        import psycopg2.pool  # type: ignore[import-untyped]

        max_conn = _postgres_pool_max_connections()
        connection_options: dict[str, Any] = {"connect_timeout": _POSTGRES_CONNECT_TIMEOUT_SECONDS}
        if statement_timeout_milliseconds is not None:
            connection_options["options"] = f"-c statement_timeout={statement_timeout_milliseconds}"
        pool = psycopg2.pool.ThreadedConnectionPool(
            1,
            max_conn,
            url,
            **connection_options,
        )
        _POSTGRES_POOLS[key] = pool
        _POSTGRES_POOL_SEMAPHORES[key] = threading.BoundedSemaphore(max_conn)
        return pool


def _get_or_create_postgres_pool_with_gate(
    url: str, statement_timeout_milliseconds: int | None
) -> tuple[Any, threading.BoundedSemaphore]:
    """Return the PostgreSQL pool and its paired checkout semaphore."""
    key = (url, statement_timeout_milliseconds)
    pool = _get_or_create_postgres_pool(url, statement_timeout_milliseconds)
    with _POSTGRES_POOL_LOCK:
        semaphore = _POSTGRES_POOL_SEMAPHORES.get(key)
        if semaphore is None:
            semaphore = threading.BoundedSemaphore(_postgres_pool_max_connections())
            _POSTGRES_POOL_SEMAPHORES[key] = semaphore
        return pool, semaphore


def close_postgres_pool() -> None:
    """Close and clear all active PostgreSQL connection pools."""
    with _POSTGRES_POOL_LOCK:
        pools = list(_POSTGRES_POOLS.values())
        _POSTGRES_POOLS.clear()
        _POSTGRES_POOL_SEMAPHORES.clear()
    for pool in pools:
        with suppress(Exception):
            pool.closeall()


atexit.register(close_postgres_pool)


class _DatabaseConnectionManager:
    """Manages SQLite connections to a configured database path.

    Provides a persistent shared connection for in-memory databases and creates
    new connections for file-backed databases. Thread-safe for in-memory usage.
    """

    def __init__(self, database_path: str):
        """
        Create a connection manager for the given resolved SQLite database path.

        The manager owns connection creation and lifecycle for both in-memory
        and file-backed databases.

        Parameters:
            database_path (str): Resolved SQLite path — a filesystem path, the
                literal ":memory:", or a URI-style memory path (e.g.
                "file::memory:?cache=shared").
        """
        self._database_path = database_path
        self._memory_connection: sqlite3.Connection | None = None
        self._memory_connection_lock = threading.Lock()

    def connect(self) -> sqlite3.Connection:
        """
        Open a SQLite connection for the manager's configured database path.

        In-memory databases return a single shared connection (created on the
        first call and reused thereafter). File-backed databases return a new
        connection on every call. The returned connection has its row factory
        set to ``sqlite3.Row``.

        Returns:
            sqlite3.Connection: The shared in-memory connection, or a new
                connection for file-backed databases.
        """
        if _is_memory_db(self._database_path):
            with self._memory_connection_lock:
                if self._memory_connection is None:
                    self._memory_connection = sqlite3.connect(
                        self._database_path,
                        detect_types=sqlite3.PARSE_DECLTYPES,
                        check_same_thread=False,
                        uri=self._database_path.startswith("file:"),
                    )
                    self._memory_connection.row_factory = sqlite3.Row
                connection = self._memory_connection
                if connection is None:
                    raise RuntimeError("Expected an initialized in-memory connection but found None.")
                return connection

        # For file-backed databases, create a new connection each time
        connection = sqlite3.connect(
            self._database_path,
            detect_types=sqlite3.PARSE_DECLTYPES,
            check_same_thread=False,
            uri=self._database_path.startswith("file:"),
        )
        connection.row_factory = sqlite3.Row

        return connection

    def close_shared_connection(self) -> None:
        """
        Close the manager's shared persistent in-memory SQLite connection, if present.

        If a shared in-memory connection exists, it is closed and cleared. This method is safe
        to call repeatedly and acquires the manager's internal lock while performing the close.
        """
        with self._memory_connection_lock:
            if self._memory_connection is not None:
                self._memory_connection.close()
                self._memory_connection = None


@dataclass(frozen=True)
class _DatabaseTarget:
    """Represent the effective operator binding without changing import-time constants."""

    url: str
    database_type: str
    path: str


@dataclass
class _ConnectionState:
    """Own the active manager and the shared connection with its original manager."""

    manager: _DatabaseConnectionManager
    connection: sqlite3.Connection | None = None
    connection_manager: _DatabaseConnectionManager | None = None
    target: _DatabaseTarget | None = None


_CONNECTION_STATE = _ConnectionState(_DatabaseConnectionManager(DATABASE_PATH))


def _effective_database_target() -> _DatabaseTarget:
    """Use the owned binding or the import-time configuration when no binding is active."""
    if _CONNECTION_STATE.target is not None:
        return _CONNECTION_STATE.target
    return _DatabaseTarget(DATABASE_URL, DATABASE_TYPE, DATABASE_PATH)


def _resolve_database_target(url: str) -> tuple[str, str]:
    """Resolve an explicit API URL to its backend and connection target."""
    if _is_postgres_url(url):
        return "postgresql", url
    if _is_sqlite_url(url):
        return "sqlite", _resolve_sqlite_path(url)
    raise ValueError(
        f"Unsupported database URL scheme: {urlparse(url).scheme or '<empty>'}. "
        "Supported schemes are: sqlite:, postgresql://, postgres://"
    )


@contextmanager
def bind_database_url(url: str) -> Iterator[None]:
    """Bind API database helpers to an explicit operator-command target.

    This process-local binding exists for the single-threaded migration command;
    normal application runtime continues to use its import-time stable target.
    The state holder owns the effective target; import-time constants remain stable.
    The previous target and any pre-existing in-memory connection are restored.
    """
    database_type, database_path = _resolve_database_target(url)
    target = _DatabaseTarget(url, database_type, database_path)
    with _DATABASE_BINDING_LOCK:
        # Construct before publication so setup failure leaves the previous state intact.
        target_manager = _DatabaseConnectionManager(database_path)
        previous = (
            _CONNECTION_STATE.target,
            _CONNECTION_STATE.manager,
            _CONNECTION_STATE.connection,
            _CONNECTION_STATE.connection_manager,
        )
        _CONNECTION_STATE.target = target
        _CONNECTION_STATE.manager = target_manager
        _CONNECTION_STATE.connection = None
        _CONNECTION_STATE.connection_manager = None
        try:
            yield
        finally:
            try:
                target_manager = _CONNECTION_STATE.manager
                target_connection = _CONNECTION_STATE.connection
                target_manager_connection = getattr(target_manager, "_memory_connection", None)
                if target_connection is not None and target_connection is not target_manager_connection:
                    target_connection.close()
                target_manager.close_shared_connection()
            finally:
                (
                    _CONNECTION_STATE.target,
                    _CONNECTION_STATE.manager,
                    _CONNECTION_STATE.connection,
                    _CONNECTION_STATE.connection_manager,
                ) = previous


def _close_memory_connection_cache() -> None:
    """Close and clear the module-level cached shared in-memory connection, if present."""
    manager = _CONNECTION_STATE.connection_manager
    connection = _CONNECTION_STATE.connection

    _CONNECTION_STATE.connection = None
    _CONNECTION_STATE.connection_manager = None

    errors: list[sqlite3.Error] = []

    manager_connection = getattr(manager, "_memory_connection", None)
    if manager is not None:
        try:
            manager.close_shared_connection()
        except sqlite3.Error as exc:
            errors.append(exc)

    if connection is not None and connection is not manager_connection:
        try:
            connection.close()
        except sqlite3.Error as exc:
            errors.append(exc)

    if errors:
        raise errors[0]


def _connect() -> sqlite3.Connection:
    """
    Return a SQLite connection for the configured database path.

    For in-memory databases (as determined by the current ``DATABASE_PATH``) the
    module-level shared connection is returned, creating it on the first call
    under a lock by delegating to ``_CONNECTION_STATE.manager.connect()``.

    If ``_CONNECTION_STATE.manager`` has been replaced since the cached connection was created
    (e.g. patched by tests), the stale cache is discarded and the new manager is
    used on the next call.  If ``DATABASE_PATH`` has changed while ``_CONNECTION_STATE.manager``
    still points to the old path, a fresh manager is created for the current path.
    Both detections use only the live module objects — no separate tracking variable
    is required.

    For file-backed databases ``_CONNECTION_STATE.manager.connect()`` is called directly,
    which creates a new connection each time.

    Returns:
        sqlite3.Connection: A shared persistent connection for in-memory databases,
        or a new connection instance for file-backed databases.
    """
    if _is_memory_db():
        with _MEMORY_CONNECTION_LOCK:
            # Detect two distinct stale-cache conditions:
            #   1. The manager is still the same object but DATABASE_PATH changed
            #      (e.g. test patched DATABASE_PATH without patching _CONNECTION_STATE.manager).
            #      Rebuild _CONNECTION_STATE.manager for the new path.
            #   2. _CONNECTION_STATE.manager was replaced directly (e.g. patch.object).
            #      Just discard the stale cache; use whatever _CONNECTION_STATE.manager now is.
            if (
                _CONNECTION_STATE.connection_manager is _CONNECTION_STATE.manager
                and isinstance(_CONNECTION_STATE.manager, _DatabaseConnectionManager)
                and _CONNECTION_STATE.manager._database_path != _effective_database_target().path
            ):
                _close_memory_connection_cache()
                _CONNECTION_STATE.manager = _DatabaseConnectionManager(_effective_database_target().path)
            elif _CONNECTION_STATE.connection_manager is not _CONNECTION_STATE.manager:
                _close_memory_connection_cache()
            if _CONNECTION_STATE.connection is None:
                _CONNECTION_STATE.connection = _CONNECTION_STATE.manager.connect()
                _CONNECTION_STATE.connection_manager = _CONNECTION_STATE.manager
            return _CONNECTION_STATE.connection
    # File-backed path: rebuild the manager when DATABASE_PATH has changed.
    # Only rebuild when _CONNECTION_STATE.manager is a real manager (not a test mock) and its
    # path no longer matches DATABASE_PATH. Uses double-checked locking.
    if (
        isinstance(_CONNECTION_STATE.manager, _DatabaseConnectionManager)
        and _CONNECTION_STATE.manager._database_path != _effective_database_target().path
    ):
        with _MEMORY_CONNECTION_LOCK:
            if (
                isinstance(_CONNECTION_STATE.manager, _DatabaseConnectionManager)
                and _CONNECTION_STATE.manager._database_path != _effective_database_target().path
            ):
                _close_memory_connection_cache()
                _CONNECTION_STATE.manager = _DatabaseConnectionManager(_effective_database_target().path)
    return _CONNECTION_STATE.manager.connect()


@contextmanager
def get_connection() -> Iterator[Any]:
    """
    Yield a context-managed database connection for the configured database.

    For PostgreSQL databases, creates a new connection for each call and closes it on exit.
    For file-backed SQLite databases, creates a new connection and closes it on exit.
    For in-memory SQLite databases, yields a shared persistent connection that remains open.

    **Important for in-memory SQLite databases:**
    Access to in-memory databases is fully serialized via _MEMORY_USE_LOCK (a reentrant RLock).
    This means:
    - Only one operation can use the in-memory connection at a time
    - Concurrent operations (including reads) will block and wait for the lock
    - The lock is reentrant, allowing nested get_connection() calls from the same thread
    - This prevents SQLite transaction conflicts but may become a bottleneck for parallel reads
    - The lock is held for the entire duration of the `with get_connection()` block

    This serialization is necessary because SQLite in-memory databases cannot safely handle
    concurrent transactions, even for reads. If performance becomes an issue, consider:
    - Using a file-backed database with WAL mode for better concurrency
    - Restructuring code to minimize the time spent holding the connection
    - Using connection pooling for file-backed databases

    Returns:
        Connection object (sqlite3.Connection for SQLite, psycopg2 connection for PostgreSQL).
    """
    if _effective_database_target().database_type == "postgresql":
        operation_guard = _POSTGRES_OPERATION_GUARD.get()
        if operation_guard is None:
            statement_timeout_milliseconds = get_settings().postgres_request_statement_timeout_milliseconds
        else:
            statement_timeout_milliseconds = _POSTGRES_STATEMENT_TIMEOUT_MILLISECONDS

        use_pool = (
            operation_guard is None
            and _CONNECTION_STATE.target is None
            and _is_postgres_pool_enabled()
            and _create_postgres_connection is _DEFAULT_CREATE_POSTGRES_CONNECTION
        )
        if use_pool:
            import psycopg2.pool  # type: ignore[import-untyped]

            pool, pool_gate = _get_or_create_postgres_pool_with_gate(
                _effective_database_target().url, statement_timeout_milliseconds
            )
            acquire_timeout = _postgres_pool_acquire_timeout_seconds()
            acquired = (
                pool_gate.acquire(blocking=False)
                if acquire_timeout <= 0.0
                else pool_gate.acquire(timeout=acquire_timeout)
            )
            if not acquired:
                raise DatabasePoolExhaustedError("Database connection pool exhausted")
            try:
                connection = pool.getconn()
            except psycopg2.pool.PoolError:
                pool_gate.release()
                raise DatabasePoolExhaustedError("Database connection pool exhausted") from None
            except Exception:
                pool_gate.release()
                raise
            broken = False
            try:
                yield connection
            except Exception:
                broken = True
                with suppress(Exception):
                    connection.rollback()
                raise
            finally:
                try:
                    is_closed = bool(getattr(connection, "closed", 0))
                    pool.putconn(connection, close=broken or is_closed)
                finally:
                    pool_gate.release()
        else:
            connection = _create_postgres_connection(statement_timeout_milliseconds=statement_timeout_milliseconds)
            if operation_guard is not None:
                operation_guard.register(connection)
            try:
                yield connection
            finally:
                if operation_guard is not None:
                    operation_guard.unregister(connection)
                connection.close()
    else:
        # SQLite path (original logic)
        connection = _connect()
        is_memory = _is_memory_db()
        if is_memory:
            # Serialize access to the shared in-memory connection to prevent
            # concurrent-transaction errors from multiple threads.
            with _MEMORY_USE_LOCK:
                yield connection
        else:
            try:
                yield connection
            finally:
                connection.close()


def _cleanup_memory_connection() -> None:
    """
    Close any shared in-memory SQLite connections cached by this module.

    Clear the module-level shared in-memory connection reference, close that
    connection when it is distinct from the database manager's cached shared
    connection, and always invoke the manager's shared-connection cleanup.
    This avoids double-closing when both caches reference the same SQLite
    connection. Safe to call multiple times.
    """
    errors: list[sqlite3.Error] = []
    with _MEMORY_CONNECTION_LOCK:
        module_connection = _CONNECTION_STATE.connection
        manager = _CONNECTION_STATE.connection_manager or _CONNECTION_STATE.manager
        manager_connection = getattr(manager, "_memory_connection", None)

        _CONNECTION_STATE.connection = None
        _CONNECTION_STATE.connection_manager = None

        if module_connection is not None and module_connection is not manager_connection:
            try:
                module_connection.close()
            except sqlite3.Error as exc:
                errors.append(exc)

        try:
            manager.close_shared_connection()
        except sqlite3.Error as exc:
            errors.append(exc)

    if errors:
        raise errors[0]


atexit.register(_cleanup_memory_connection)


def _convert_internal_qmark_placeholders_for_postgres(query: str) -> str:
    """
    Convert qmark placeholders to psycopg2 placeholders for known internal auth SQL only.

    This is not a general SQL parser. It must only be used for repository-owned
    SQL statements that do not contain literal question marks in SQL string literals.
    Parameter values must still be passed separately to DB-API execute calls.

    Args:
        query: SQL query string with qmark (?) placeholders

    Returns:
        Query string with placeholders converted to PostgreSQL format (%s)
    """
    return query.replace("?", "%s")


def execute(query: str, parameters: tuple | list | None = None) -> None:
    """
    Execute a SQL write statement and commit the transaction.

    Use the module's managed database connection. Supports SQLite-style (?) and
    PostgreSQL-style (%s) placeholders. When using PostgreSQL, ? placeholders are
    automatically converted to %s.

    Parameters:
        query (str): SQL statement to execute.
        parameters (tuple | list | None): Sequence of values to bind to the
            statement; use `None` or an empty sequence if there are no parameters.
    """
    with get_connection() as connection:
        if _effective_database_target().database_type == "postgresql":
            # Convert SQLite ? placeholders to PostgreSQL %s
            pg_query = _convert_internal_qmark_placeholders_for_postgres(query)
            # Security: Query strings are internal/static from this module and api/auth.py.
            # User values are ALWAYS passed via the 'parameters' tuple, never embedded in query.
            # _convert_internal_qmark_placeholders_for_postgres only changes placeholder tokens
            # (? to %s), not parameter values.
            # This follows DB-API 2.0 parameterized query pattern to prevent SQL injection.
            with connection.cursor() as cursor:
                cursor.execute(pg_query, parameters or ())
        else:
            connection.execute(query, parameters or ())
        connection.commit()


def fetch_one(query: str, parameters: tuple | list | None = None) -> Any | None:
    """
    Retrieve the first row produced by an SQL query.

    Supports SQLite-style (?) and PostgreSQL-style (%s) placeholders.
    When using PostgreSQL, ? placeholders are automatically converted to %s.

    Parameters:
        query (str): SQL statement to execute.
        parameters (tuple | list | None): Optional sequence of parameters
            to bind into the query.

    Returns:
        Row object: The first row of the result set (sqlite3.Row for SQLite,
            dict-like for PostgreSQL), or `None` if the query returned no rows.
    """
    with get_connection() as connection:
        if _effective_database_target().database_type == "postgresql":
            import psycopg2.extras  # type: ignore[import-untyped]

            # Convert SQLite ? placeholders to PostgreSQL %s
            pg_query = _convert_internal_qmark_placeholders_for_postgres(query)
            # Security: Query strings are internal/static from this module and api/auth.py.
            # User values are ALWAYS passed via the 'parameters' tuple, never embedded in query.
            # _convert_internal_qmark_placeholders_for_postgres only changes placeholder tokens
            # (? to %s), not parameter values.
            # This follows DB-API 2.0 parameterized query pattern to prevent SQL injection.
            with connection.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cursor:
                cursor.execute(pg_query, parameters or ())
                return cursor.fetchone()
        else:
            cursor = connection.execute(query, parameters or ())
            return cursor.fetchone()


def fetch_value(query: str, parameters: tuple | list | None = None) -> object | None:
    """
    Return the first column value from the first row of a query result.

    If the query returns no rows, returns `None`. For any non-string indexable row
    (e.g. ``sqlite3.Row``, ``tuple``, ``list``, SQLAlchemy ``Row``, dict, or a mock with ``__getitem__``),
    attempts to return ``row[0]`` or the first value. Returns ``None`` when the row
    is empty (i.e. ``row[0]`` raises ``IndexError``), and returns the row object
    unchanged only when indexing is not supported (``TypeError``).

    Parameters:
        query (str): SQL query to execute; may include parameter placeholders.
        parameters (tuple | list | None): Sequence of parameters for the query placeholders.

    Returns:
        The first column value from the first row, or `None` if no row is returned.
    """
    row = fetch_one(query, parameters)
    if row is None:
        return None
    # Handle dict-like rows (PostgreSQL RealDictCursor)
    if isinstance(row, dict):
        return next(iter(row.values())) if row else None
    # Handle tuple/list/sqlite3.Row
    if isinstance(row, (sqlite3.Row, tuple, list)):
        return row[0] if row else None
    try:
        return row[0]
    except IndexError:
        return None
    except TypeError:
        return row


def _parse_catalog_column_names(value: Any) -> set[str]:
    """Parse comma-delimited catalog column names returned by backend aggregate queries."""
    if value is None:
        return set()
    return {name for name in str(value).split(",") if name}


def initialize_schema() -> None:
    """
    Create the SQLite `user_credentials` table if it does not already exist.

    PostgreSQL schema creation is owned by the profile-scoped Supabase ledger;
    a PostgreSQL target raises :class:`SchemaCompatibilityError`.

    The table has the following columns:
    - `id`: Auto-incrementing primary key
    - `username`: TEXT, unique and not null
    - `email`: TEXT
    - `full_name`: TEXT
    - `hashed_password`: TEXT, not null
    - `disabled`: INTEGER, not null, defaults to 0
    """
    if _effective_database_target().database_type == "postgresql":
        raise SchemaCompatibilityError("PostgreSQL auth schema mutation is owned by the profile-scoped Supabase ledger")
    execute("""
        CREATE TABLE IF NOT EXISTS user_credentials(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            email TEXT,
            full_name TEXT,
            hashed_password TEXT NOT NULL,
            disabled INTEGER NOT NULL DEFAULT 0
        )
        """)


def _verification_fetch_value(connection, query, parameters=None):
    """Read one catalog value without replacing a caller-owned proved session."""
    if connection is None:
        return fetch_value(query, parameters) if parameters is not None else fetch_value(query)
    with connection.cursor() as cursor:
        cursor.execute(query, parameters)
        row = cursor.fetchone()
    return row[0] if row is not None else None


def verify_schema_compatibility(*, verification_connection=None) -> None:
    """Verify the API credential schema using read-only catalog queries."""
    if _effective_database_target().database_type == "postgresql":
        column_names = _parse_catalog_column_names(
            _verification_fetch_value(verification_connection, _POSTGRES_CREDENTIAL_COLUMN_NAMES_SQL)
        )
        username_unique = _verification_fetch_value(
            verification_connection,
            "SELECT EXISTS ("
            "SELECT 1 FROM pg_constraint AS con "
            "JOIN pg_class AS rel ON rel.oid = con.conrelid "
            "JOIN pg_namespace AS namespace ON namespace.oid = rel.relnamespace "
            "WHERE namespace.nspname = current_schema() AND rel.relname = 'user_credentials' "
            "AND con.contype = 'u' AND con.conkey = ARRAY[("
            "SELECT attnum FROM pg_attribute WHERE attrelid = rel.oid AND attname = 'username'"
            ")]::smallint[])",
        )
    else:
        column_names = _parse_catalog_column_names(
            _verification_fetch_value(verification_connection, _SQLITE_CREDENTIAL_COLUMN_NAMES_SQL)
        )
        username_unique = _verification_fetch_value(
            verification_connection,
            "SELECT EXISTS ("
            "SELECT 1 FROM pragma_index_list('user_credentials') AS indexes "
            "WHERE indexes.[unique] = 1 "
            "AND (SELECT COUNT(*) FROM pragma_index_info(indexes.name)) = 1 "
            "AND (SELECT name FROM pragma_index_info(indexes.name) LIMIT 1) = 'username')",
        )

    if not _CREDENTIAL_COLUMN_SET.issubset(column_names):
        raise SchemaCompatibilityError("API credential schema is missing required columns")
    if not username_unique:
        raise SchemaCompatibilityError("API credential schema is missing the username uniqueness invariant")


def ensure_runtime_access() -> None:
    """Reject legacy imperative PostgreSQL auth capability provisioning."""
    if _effective_database_target().database_type != "postgresql":
        return
    raise SchemaCompatibilityError("PostgreSQL auth capability mutation is owned by the profile-scoped Supabase ledger")


def verify_runtime_access_catalog(require_login_principals: bool = True, *, verification_connection=None) -> None:
    """Verify the ledger-owned auth role, grants, RLS, and routine catalog."""
    if _effective_database_target().database_type != "postgresql":
        return

    safe_role = _verification_fetch_value(
        verification_connection,
        _auth_safe_role_sql(require_login_principals=require_login_principals),
        (
            AUTH_RUNTIME_ROLE,
            list(_NON_AUTH_MANAGED_TABLES),
            list(_NON_AUTH_MANAGED_TABLES),
            list(get_approved_login_principals(AUTH_RUNTIME_ROLE)),
        ),
    )
    exact_access = _verification_fetch_value(
        verification_connection,
        "SELECT has_schema_privilege(%s, current_schema(), 'USAGE') "
        "AND NOT EXISTS (SELECT 1 FROM pg_namespace AS namespace "
        "WHERE has_schema_privilege(%s, namespace.oid, 'CREATE')) "
        "AND has_table_privilege(%s, 'user_credentials', 'SELECT') "
        "AND NOT has_table_privilege(%s, 'user_credentials', 'INSERT') "
        "AND NOT has_table_privilege(%s, 'user_credentials', 'UPDATE') "
        "AND NOT has_table_privilege(%s, 'user_credentials', 'DELETE') "
        "AND NOT has_table_privilege(%s, 'user_credentials', 'TRUNCATE') "
        "AND NOT has_table_privilege(%s, 'user_credentials', 'REFERENCES') "
        "AND NOT has_table_privilege(%s, 'user_credentials', 'TRIGGER') "
        "AND NOT has_any_column_privilege(%s, 'user_credentials', 'INSERT') "
        "AND NOT has_any_column_privilege(%s, 'user_credentials', 'UPDATE') "
        "AND NOT has_any_column_privilege(%s, 'user_credentials', 'REFERENCES')",
        (AUTH_RUNTIME_ROLE,) * 12,
    )
    exact_policy = _verification_fetch_value(
        verification_connection,
        "SELECT COUNT(*) = 1 FROM pg_policy AS policy "
        "JOIN pg_class AS rel ON rel.oid = policy.polrelid "
        "JOIN pg_namespace AS namespace ON namespace.oid = rel.relnamespace "
        "WHERE namespace.nspname = current_schema() AND rel.relname = 'user_credentials' "
        "AND policy.polname = 'fardb_auth_select_v1' AND policy.polcmd = 'r' "
        "AND cardinality(policy.polroles) = 1 "
        "AND pg_get_userbyid(policy.polroles[1]) = %s "
        "AND pg_get_expr(policy.polqual, policy.polrelid) = 'true' "
        "AND policy.polwithcheck IS NULL "
        "AND (SELECT COUNT(*) FROM pg_policy AS all_policy WHERE all_policy.polrelid = rel.oid) = 1",
        (AUTH_RUNTIME_ROLE,),
    )
    exact_table_posture = _verification_fetch_value(
        verification_connection,
        "SELECT rel.relrowsecurity "
        "AND NOT EXISTS (SELECT 1 FROM aclexplode("
        "COALESCE(rel.relacl, acldefault('r', rel.relowner))) AS acl "
        "WHERE acl.grantee = 0) "
        "AND pg_get_serial_sequence('user_credentials', 'id') IS NOT NULL "
        "AND NOT has_sequence_privilege(%s, pg_get_serial_sequence('user_credentials', 'id'), 'USAGE') "
        "AND NOT has_sequence_privilege(%s, pg_get_serial_sequence('user_credentials', 'id'), 'SELECT') "
        "AND NOT has_sequence_privilege(%s, pg_get_serial_sequence('user_credentials', 'id'), 'UPDATE') "
        "FROM pg_class AS rel JOIN pg_namespace AS namespace ON namespace.oid = rel.relnamespace "
        "WHERE namespace.nspname = current_schema() AND rel.relname = 'user_credentials'",
        (AUTH_RUNTIME_ROLE,) * 3,
    )
    auth_routines_absent = _verification_fetch_value(
        verification_connection,
        "SELECT NOT EXISTS (SELECT 1 FROM pg_trigger AS trigger "
        "JOIN pg_class AS rel ON rel.oid = trigger.tgrelid "
        "JOIN pg_namespace AS namespace ON namespace.oid = rel.relnamespace "
        "WHERE namespace.nspname = current_schema() AND rel.relname = 'user_credentials' "
        "AND NOT trigger.tgisinternal AND NOT ("
        "trigger.tgname = 'tenant_bound_account_immutable' AND trigger.tgtype = 27 "
        "AND COALESCE(trigger.tgfoid = to_regprocedure('public.fardb_bound_account_guard()'), FALSE)))",
    )
    account_guard_present = _verification_fetch_value(
        verification_connection,
        "SELECT COUNT(*) = 1 FROM pg_trigger t JOIN pg_class r ON r.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = r.relnamespace "
        "WHERE n.nspname = 'public' AND r.relname = 'user_credentials' "
        "AND t.tgname = 'tenant_bound_account_immutable' AND t.tgtype = 27 AND t.tgenabled = 'O' "
        "AND t.tgfoid = to_regprocedure('public.fardb_bound_account_guard()')",
    )
    registry_posture = _verification_fetch_value(
        verification_connection,
        "SELECT COUNT(*) = %s AND bool_and("
        "r.relrowsecurity AND r.relowner <> (SELECT oid FROM pg_roles WHERE rolname = %s) "
        "AND has_table_privilege(%s, r.oid, 'SELECT') "
        "AND NOT has_table_privilege(%s, r.oid, 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') "
        "AND NOT has_any_column_privilege(%s, r.oid, 'INSERT,UPDATE,REFERENCES') "
        "AND NOT EXISTS (SELECT 1 FROM aclexplode(COALESCE(r.relacl, acldefault('r', r.relowner))) a "
        "WHERE a.grantee NOT IN (r.relowner, (SELECT oid FROM pg_roles WHERE rolname = 'fardb_runtime_auth')) "
        "OR (a.grantee <> r.relowner AND (a.privilege_type <> 'SELECT' OR a.is_grantable))) "
        "AND (SELECT count(*) FROM pg_policy p WHERE p.polrelid = r.oid) = 1 "
        "AND EXISTS (SELECT 1 FROM pg_policy p WHERE p.polrelid = r.oid "
        "AND p.polname = 'fardb_tenant_read_v1' AND p.polcmd = 'r' "
        "AND cardinality(p.polroles) = 1 AND pg_get_userbyid(p.polroles[1]) = %s "
        "AND pg_get_expr(p.polqual, p.polrelid) = 'true' AND p.polwithcheck IS NULL) "
        "AND (SELECT count(*) FROM pg_trigger t WHERE t.tgrelid = r.oid AND NOT t.tgisinternal) = 2 "
        "AND EXISTS (SELECT 1 FROM pg_trigger t WHERE t.tgrelid = r.oid "
        "AND t.tgname = 'tenant_identity_immutable' AND t.tgtype = 31 AND t.tgenabled = 'O' "
        "AND t.tgfoid = to_regprocedure('public.fardb_tenant_identity_guard()')) "
        "AND EXISTS (SELECT 1 FROM pg_trigger t WHERE t.tgrelid = r.oid "
        "AND t.tgname = 'tenant_identity_no_truncate' AND t.tgtype = 34 AND t.tgenabled = 'O' "
        "AND t.tgfoid = to_regprocedure('public.fardb_tenant_identity_guard()'))) "
        "FROM pg_class r JOIN pg_namespace n ON n.oid = r.relnamespace "
        "WHERE n.nspname = 'public' AND r.relkind = 'r' AND r.relname = ANY(%s)",
        (len(TENANT_IDENTITY_TABLES),) + (AUTH_RUNTIME_ROLE,) * 5 + (list(TENANT_IDENTITY_TABLES),),
    )
    if not all(
        (
            safe_role,
            exact_access,
            exact_policy,
            exact_table_posture,
            auth_routines_absent,
            account_guard_present,
            registry_posture,
        )
    ):
        raise SchemaCompatibilityError("API runtime capability contract is incompatible")


def verify_runtime_authority(*, verification_connection=None) -> None:
    """Require the exact read-only auth capability without migration authority."""
    if _effective_database_target().database_type != "postgresql":
        return

    restricted = _verification_fetch_value(
        verification_connection,
        "".join(
            (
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
                "OR has_table_privilege(assumable.oid, 'user_credentials', 'INSERT') "
                "OR has_table_privilege(assumable.oid, 'user_credentials', 'UPDATE') "
                "OR has_table_privilege(assumable.oid, 'user_credentials', 'DELETE') "
                "OR has_table_privilege(assumable.oid, 'user_credentials', 'TRUNCATE') "
                "OR has_table_privilege(assumable.oid, 'user_credentials', 'REFERENCES') "
                "OR has_table_privilege(assumable.oid, 'user_credentials', 'TRIGGER') "
                "OR has_any_column_privilege(assumable.oid, 'user_credentials', 'INSERT') "
                "OR has_any_column_privilege(assumable.oid, 'user_credentials', 'UPDATE') "
                "OR has_any_column_privilege(assumable.oid, 'user_credentials', 'REFERENCES') "
                "OR has_sequence_privilege(assumable.oid, pg_get_serial_sequence('user_credentials', 'id'), 'USAGE') "
                "OR has_sequence_privilege(assumable.oid, pg_get_serial_sequence('user_credentials', 'id'), 'SELECT') "
                "OR has_sequence_privilege(assumable.oid, pg_get_serial_sequence('user_credentials', 'id'), 'UPDATE') "
                "OR ",
                _cross_profile_authority_sql("assumable"),
                " ",
                "OR EXISTS (SELECT 1 FROM pg_namespace AS namespace "
                "WHERE namespace.nspname = current_schema() "
                "AND namespace.nspowner = assumable.oid) "
                "OR EXISTS (SELECT 1 FROM pg_database AS database "
                "WHERE database.datname = current_database() "
                "AND database.datdba = assumable.oid) "
                "OR EXISTS (SELECT 1 FROM pg_class AS rel "
                "JOIN pg_namespace AS namespace ON namespace.oid = rel.relnamespace "
                "WHERE namespace.nspname = current_schema() AND rel.relkind IN ('r', 'p', 'S') "
                "AND rel.relowner = assumable.oid))) "
                "FROM pg_roles AS login WHERE login.rolname = session_user",
            )
        ),
        (
            list(_NON_AUTH_MANAGED_TABLES),
            list(_NON_AUTH_MANAGED_TABLES),
        ),
    )
    if not restricted:
        raise SchemaCompatibilityError(
            "API runtime database role retains schema-migration authority or cross-profile authority"
        )

    session_user_name = _verification_fetch_value(verification_connection, "SELECT session_user")
    if session_user_name not in get_approved_login_principals(AUTH_RUNTIME_ROLE):
        raise SchemaCompatibilityError("API runtime login principal is not an approved login for the auth capability")

    membership_count = _verification_fetch_value(
        verification_connection,
        "SELECT COUNT(*) FROM pg_roles AS login JOIN pg_roles AS assumable "
        "ON assumable.oid <> login.oid AND "
        "CASE WHEN current_setting('server_version_num')::integer >= 160000 THEN "
        "(pg_has_role(login.oid, assumable.oid, 'USAGE') "
        "OR pg_has_role(login.oid, assumable.oid, 'SET')) "
        "ELSE pg_has_role(login.oid, assumable.oid, 'MEMBER') END "
        "WHERE login.rolname = session_user",
    )
    has_auth_membership = _verification_fetch_value(
        verification_connection,
        "SELECT EXISTS (SELECT 1 FROM pg_roles AS login JOIN pg_roles AS assumable "
        "ON assumable.rolname = %s AND "
        "CASE WHEN current_setting('server_version_num')::integer >= 160000 THEN "
        "(pg_has_role(login.oid, assumable.oid, 'USAGE') "
        "OR pg_has_role(login.oid, assumable.oid, 'SET')) "
        "ELSE pg_has_role(login.oid, assumable.oid, 'MEMBER') END "
        "WHERE login.rolname = session_user)",
        (AUTH_RUNTIME_ROLE,),
    )
    if membership_count != 1 or not has_auth_membership:
        raise SchemaCompatibilityError("API runtime login capability memberships are incompatible")

    exact_login_access = _verification_fetch_value(
        verification_connection,
        "SELECT has_table_privilege(session_user, 'user_credentials', 'SELECT') "
        "AND NOT has_table_privilege(session_user, 'user_credentials', 'INSERT') "
        "AND NOT has_table_privilege(session_user, 'user_credentials', 'UPDATE') "
        "AND NOT has_table_privilege(session_user, 'user_credentials', 'DELETE') "
        "AND NOT has_table_privilege(session_user, 'user_credentials', 'TRUNCATE') "
        "AND NOT has_table_privilege(session_user, 'user_credentials', 'REFERENCES') "
        "AND NOT has_table_privilege(session_user, 'user_credentials', 'TRIGGER') "
        "AND NOT has_any_column_privilege(session_user, 'user_credentials', 'INSERT') "
        "AND NOT has_any_column_privilege(session_user, 'user_credentials', 'UPDATE') "
        "AND NOT has_any_column_privilege(session_user, 'user_credentials', 'REFERENCES')",
    )
    if not exact_login_access:
        raise SchemaCompatibilityError("API runtime login grants are incompatible")
    verify_runtime_access_catalog(verification_connection=verification_connection)
