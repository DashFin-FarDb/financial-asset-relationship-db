"""Dialect-aware FarDb resource authority registry schema helpers (Stage C2).

SQLite retains local additive immutability and duplicate-insert guard installation.
PostgreSQL mutation belongs exclusively to the profile-scoped Supabase ledger;
this module verifies registry schema, FK RESTRICT actions, validated CHECKs,
indexes, triggers, forced RLS, and least-privilege grants read-only.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import bindparam, inspect, text
from sqlalchemy.engine import Connection, Engine, make_url

from src.data.check_constraint_normalization import normalize_check_definition
from src.data.relationship_assertion_schema import SchemaCompatibilityError, SchemaVerificationTarget
from src.data.resource_authority_db_models import (
    CLASSIFICATION_SOURCE_CHECK,
    CLASSIFIED_BY_CHECK,
    RESOURCE_AUTHORITY_TABLE_NAMES,
    RESOURCE_CLASS_OWNER_CHECK,
)

_IMMUTABILITY_FUNCTION = "grac_v1_reject_mutation"
_TRIGGER_PREFIX = "fardb_imm"
_REGISTRY_TABLE_NAME_SET = frozenset(RESOURCE_AUTHORITY_TABLE_NAMES)
_UNTRUSTED_DATABASE_ROLES_ENV = "FARDB_UNTRUSTED_DATABASE_ROLES"
_DEFAULT_UNTRUSTED_DATABASE_ROLES = ("anon", "authenticated")
_SAFE_ROLE_PATTERN = re.compile(r"^[a-z_][a-z0-9_]*$")
_RUNTIME_CAPABILITY_ROLES = (
    "fardb_runtime_auth",
    "fardb_runtime_graph",
    "fardb_runtime_coordination",
)
_GRAPH_RUNTIME_ROLE = "fardb_runtime_graph"


@dataclass(frozen=True)
class _RegistryTableSpec:
    """Expected structural contract for one resource authority registry table."""

    table_name: str
    pk_column: str
    fk_table: str
    fk_column: str
    index_name: str
    checks: Mapping[str, str]


_REGISTRY_SPECS: tuple[_RegistryTableSpec, ...] = (
    _RegistryTableSpec(
        table_name="assertion_resource_authority",
        pk_column="assertion_id",
        fk_table="relationship_assertions",
        fk_column="id",
        index_name="ix_assertion_resource_authority_class_owner",
        checks={
            "ck_assertion_resource_authority_class_owner": RESOURCE_CLASS_OWNER_CHECK,
            "ck_assertion_resource_authority_classified_by": CLASSIFIED_BY_CHECK,
            "ck_assertion_resource_authority_classification_source": CLASSIFICATION_SOURCE_CHECK,
        },
    ),
    _RegistryTableSpec(
        table_name="evidence_resource_authority",
        pk_column="evidence_id",
        fk_table="relationship_evidence",
        fk_column="id",
        index_name="ix_evidence_resource_authority_class_owner",
        checks={
            "ck_evidence_resource_authority_class_owner": RESOURCE_CLASS_OWNER_CHECK,
            "ck_evidence_resource_authority_classified_by": CLASSIFIED_BY_CHECK,
            "ck_evidence_resource_authority_classification_source": CLASSIFICATION_SOURCE_CHECK,
        },
    ),
)

_COMMON_COLUMN_SPECS: dict[str, tuple[bool, int | None]] = {
    "resource_class": (False, 32),
    "owner_tenant_id": (True, 64),
    "created_at": (False, None),
    "classified_by": (False, 128),
    "classification_source": (False, 512),
}


def list_resource_authority_trigger_names(table_name: str) -> tuple[str, str, str, str]:
    """Return stable UPDATE/DELETE/TRUNCATE/INSERT trigger names for one registry table."""
    _require_registry_table(table_name)
    return (
        f"{_TRIGGER_PREFIX}_{table_name}_u",
        f"{_TRIGGER_PREFIX}_{table_name}_d",
        f"{_TRIGGER_PREFIX}_{table_name}_t",
        f"{_TRIGGER_PREFIX}_{table_name}_i",
    )


def _require_registry_table(table_name: str) -> None:
    """Reject unknown table names before interpolating DDL identifiers."""
    if table_name not in _REGISTRY_TABLE_NAME_SET:
        raise ValueError(f"unknown resource authority table: {table_name}")


def ensure_resource_authority_schema(engine: Engine) -> None:
    """Install local SQLite registry immutability guards; forbid PostgreSQL mutation."""
    backend = make_url(str(engine.url)).get_backend_name()
    if backend == "postgresql":
        raise SchemaCompatibilityError(
            "PostgreSQL resource authority schema mutation is owned by the profile-scoped Supabase ledger"
        )
    if backend != "sqlite":
        raise SchemaCompatibilityError(f"unsupported database backend for resource authority schema: {backend}")
    with engine.begin() as connection:
        _verify_sqlite_table_structure(connection)
        if not _sqlite_guards_present(connection):
            _install_sqlite_immutability_guards(connection)


def verify_resource_authority_schema(engine: SchemaVerificationTarget) -> None:
    """Verify resource authority registries read-only without creating or repairing."""
    backend = make_url(str(engine.url)).get_backend_name()
    with engine.connect() as connection:
        if backend == "sqlite":
            _verify_sqlite_resource_authority_schema(connection)
        elif backend == "postgresql":
            _verify_postgresql_resource_authority_schema(connection)
        else:
            raise SchemaCompatibilityError(
                f"unsupported database backend for resource authority verification: {backend}"
            )


def _verify_sqlite_resource_authority_schema(connection: Connection) -> None:
    """Verify SQLite registry tables, columns, FKs, CHECKs, indexes, and guards."""
    _verify_sqlite_table_structure(connection)
    if not _sqlite_guards_present(connection):
        raise SchemaCompatibilityError("SQLite resource authority immutability guards are incomplete")


def _verify_sqlite_table_structure(connection: Connection) -> None:
    """Verify SQLite registry columns, PK/FK RESTRICT, CHECKs, and indexes."""
    inspector = inspect(connection)
    actual_tables = set(inspector.get_table_names())
    missing_tables = sorted(_REGISTRY_TABLE_NAME_SET - actual_tables)
    if missing_tables:
        raise SchemaCompatibilityError(
            "resource authority schema missing required tables: " + ", ".join(missing_tables)
        )

    for spec in _REGISTRY_SPECS:
        _verify_sqlite_columns(connection, spec)
        _verify_sqlite_foreign_key_restrict(connection, spec)
        _verify_sqlite_checks(inspector, spec)
        _verify_index(inspector, spec)


def _verify_sqlite_columns(connection: Connection, spec: _RegistryTableSpec) -> None:
    """Verify SQLite PK, column nullability, and server default for one registry."""
    rows = connection.execute(text(f"PRAGMA table_info({spec.table_name})")).all()
    columns_by_name = {
        str(row[1]): {
            "type": str(row[2] or "").upper(),
            "notnull": bool(row[3]),
            "default": row[4],
            "pk": int(row[5]),
        }
        for row in rows
    }
    expected_columns = {spec.pk_column: (False, 36), **_COMMON_COLUMN_SPECS}
    missing = sorted(set(expected_columns) - set(columns_by_name))
    if missing:
        raise SchemaCompatibilityError(
            f"resource authority table {spec.table_name} missing required columns: {', '.join(missing)}"
        )

    pk_columns = tuple(name for name, info in columns_by_name.items() if info["pk"] > 0)
    if pk_columns != (spec.pk_column,):
        raise SchemaCompatibilityError(f"resource authority table {spec.table_name} missing primary-key invariant")

    for col_name, (nullable, _length) in expected_columns.items():
        info = columns_by_name[col_name]
        # SQLite primary-key columns may report notnull=1 when declared NOT NULL.
        if not nullable and not info["notnull"]:
            raise SchemaCompatibilityError(f"resource authority table {spec.table_name}.{col_name} must be NOT NULL")
        if nullable and info["notnull"]:
            raise SchemaCompatibilityError(f"resource authority table {spec.table_name}.{col_name} must be nullable")

    created_default = str(columns_by_name["created_at"]["default"] or "").upper()
    if "CURRENT_TIMESTAMP" not in created_default:
        raise SchemaCompatibilityError(f"resource authority table {spec.table_name}.created_at missing server default")


def _verify_sqlite_foreign_key_restrict(connection: Connection, spec: _RegistryTableSpec) -> None:
    """Verify SQLite FK references the parent GRAC table with ON DELETE RESTRICT."""
    rows = connection.execute(text(f"PRAGMA foreign_key_list({spec.table_name})")).all()
    matched = any(
        str(row[2]) == spec.fk_table
        and str(row[3]) == spec.pk_column
        and str(row[4]) == spec.fk_column
        and str(row[6] or "").upper() == "RESTRICT"
        for row in rows
    )
    if not matched:
        raise SchemaCompatibilityError(
            f"resource authority table {spec.table_name} missing ON DELETE RESTRICT foreign key"
        )


def _verify_sqlite_checks(inspector, spec: _RegistryTableSpec) -> None:
    """Verify SQLite named CHECK definitions match the canonical predicates."""
    actual = {
        str(item["name"]): normalize_check_definition(item.get("sqltext"))
        for item in inspector.get_check_constraints(spec.table_name)
        if item.get("name")
    }
    for name, canonical in spec.checks.items():
        if name not in actual:
            raise SchemaCompatibilityError(
                f"resource authority table {spec.table_name} missing required check constraint {name}"
            )
        if actual[name] != normalize_check_definition(canonical):
            raise SchemaCompatibilityError(
                f"resource authority table {spec.table_name} has incompatible check constraint {name}"
            )


def _verify_index(inspector, spec: _RegistryTableSpec) -> None:
    """Verify the required (resource_class, owner_tenant_id) index."""
    actual = {
        str(index["name"]): (tuple(index.get("column_names") or ()), bool(index.get("unique")))
        for index in inspector.get_indexes(spec.table_name)
        if index.get("name")
    }
    expected_entry = (("resource_class", "owner_tenant_id"), False)
    if actual.get(spec.index_name) != expected_entry:
        raise SchemaCompatibilityError(
            f"resource authority table {spec.table_name} missing required index {spec.index_name}"
        )


def _expected_sqlite_trigger_bindings() -> frozenset[tuple[str, str, str]]:
    """Return (trigger_name, table_name, event) pairs for SQLite registry guards."""
    bindings: set[tuple[str, str, str]] = set()
    for table_name in RESOURCE_AUTHORITY_TABLE_NAMES:
        update_name, delete_name, _truncate_name, insert_name = list_resource_authority_trigger_names(table_name)
        bindings.add((update_name, table_name, "UPDATE"))
        bindings.add((delete_name, table_name, "DELETE"))
        bindings.add((insert_name, table_name, "INSERT"))
    return frozenset(bindings)


def _sqlite_guards_present(connection: Connection) -> bool:
    """Return True when every registry table has UPDATE, DELETE, and duplicate-INSERT guards."""
    expected = _expected_sqlite_trigger_bindings()
    rows = connection.execute(
        text("""
            SELECT name, tbl_name, sql
            FROM sqlite_master
            WHERE type = 'trigger'
                AND name IN :names
                AND tbl_name IN :tables
            """).bindparams(
            bindparam("names", expanding=True),
            bindparam("tables", expanding=True),
        ),
        {
            "names": [name for name, _table, _event in expected],
            "tables": list(RESOURCE_AUTHORITY_TABLE_NAMES),
        },
    ).fetchall()

    pk_by_table = {spec.table_name: spec.pk_column for spec in _REGISTRY_SPECS}
    actual: set[tuple[str, str, str]] = set()
    for name, tbl_name, sql_text in rows:
        sql_upper = str(sql_text or "").upper()
        if "RAISE(ABORT" not in sql_upper:
            continue
        if "BEFORE UPDATE" in sql_upper:
            actual.add((str(name), str(tbl_name), "UPDATE"))
        elif "BEFORE DELETE" in sql_upper:
            actual.add((str(name), str(tbl_name), "DELETE"))
        elif "BEFORE INSERT" in sql_upper:
            pk_col = pk_by_table.get(str(tbl_name), "").upper()
            if pk_col and "EXISTS" in sql_upper and f"NEW.{pk_col}" in sql_upper:
                actual.add((str(name), str(tbl_name), "INSERT"))
    return actual >= set(expected)


def _install_sqlite_immutability_guards(connection: Connection) -> None:
    """Install SQLite BEFORE UPDATE, BEFORE DELETE, and duplicate-PK BEFORE INSERT guards."""
    for spec in _REGISTRY_SPECS:
        table_name = spec.table_name
        pk_col = spec.pk_column
        _require_registry_table(table_name)
        update_name, delete_name, _truncate_name, insert_name = list_resource_authority_trigger_names(table_name)
        # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
        connection.execute(text(f"DROP TRIGGER IF EXISTS {update_name}"))
        connection.execute(text(f"DROP TRIGGER IF EXISTS {delete_name}"))
        connection.execute(text(f"DROP TRIGGER IF EXISTS {insert_name}"))
        connection.execute(text(f"""
                CREATE TRIGGER {update_name}
                BEFORE UPDATE ON {table_name}
                BEGIN
                    SELECT RAISE(ABORT, 'resource authority immutability: UPDATE forbidden on {table_name}');
                END
                """))
        connection.execute(text(f"""
                CREATE TRIGGER {delete_name}
                BEFORE DELETE ON {table_name}
                BEGIN
                    SELECT RAISE(ABORT, 'resource authority immutability: DELETE forbidden on {table_name}');
                END
                """))
        connection.execute(text(f"""
                CREATE TRIGGER {insert_name}
                BEFORE INSERT ON {table_name}
                WHEN EXISTS (
                    SELECT 1 FROM {table_name} WHERE {pk_col} = NEW.{pk_col}
                )
                BEGIN
                    SELECT RAISE(ABORT, 'resource authority immutability: duplicate insert forbidden on {table_name}');
                END
                """))


def _verify_postgresql_resource_authority_schema(connection: Connection) -> None:
    """Verify PostgreSQL registry structure, FK RESTRICT, CHECKs, triggers, FORCE RLS, and grants."""
    inspector = inspect(connection)
    actual_tables = set(inspector.get_table_names())
    missing_tables = sorted(_REGISTRY_TABLE_NAME_SET - actual_tables)
    if missing_tables:
        raise SchemaCompatibilityError(
            "PostgreSQL resource authority schema missing required tables: " + ", ".join(missing_tables)
        )

    for spec in _REGISTRY_SPECS:
        _verify_postgresql_columns(connection, spec)
        _verify_postgresql_primary_and_foreign_key(connection, spec)
        _verify_postgresql_checks(connection, spec)
        _verify_index(inspector, spec)

    if not _postgresql_guards_present(connection):
        raise SchemaCompatibilityError("PostgreSQL resource authority immutability guards are incomplete")
    if not _postgresql_forced_rls_present(connection):
        raise SchemaCompatibilityError("PostgreSQL resource authority tables do not have forced RLS enabled")
    roles = _untrusted_database_roles()
    if _postgresql_access_gaps(connection, roles):
        raise SchemaCompatibilityError("PostgreSQL resource authority RLS/grant posture is incompatible")
    if _postgresql_grant_option_or_extra_privileges(connection):
        raise SchemaCompatibilityError("PostgreSQL resource authority runtime privileges exceed SELECT/INSERT")


def _verify_postgresql_columns(connection: Connection, spec: _RegistryTableSpec) -> None:
    """Verify PostgreSQL column types, max lengths, nullability, and created_at default."""
    rows = connection.execute(
        text(
            "SELECT column_name, is_nullable, data_type, character_maximum_length, column_default "
            "FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :table_name"
        ),
        {"table_name": spec.table_name},
    ).all()
    actual = {
        str(col_name): (
            str(is_nullable).upper() == "YES",
            str(data_type).lower(),
            char_max_len,
            column_default,
        )
        for col_name, is_nullable, data_type, char_max_len, column_default in rows
    }
    expected_columns = {spec.pk_column: (False, 36), **_COMMON_COLUMN_SPECS}
    missing = sorted(set(expected_columns) - set(actual))
    if missing:
        raise SchemaCompatibilityError(
            f"PostgreSQL resource authority table {spec.table_name} missing columns: {', '.join(missing)}"
        )

    for col_name, (expected_nullable, expected_len) in expected_columns.items():
        is_nullable, data_type, char_max_len, column_default = actual[col_name]
        if is_nullable != expected_nullable:
            raise SchemaCompatibilityError(
                f"PostgreSQL resource authority column {spec.table_name}.{col_name} nullability mismatch"
            )
        if col_name == "created_at":
            if data_type != "timestamp with time zone":
                raise SchemaCompatibilityError(
                    f"PostgreSQL resource authority column {spec.table_name}.created_at must be timestamptz"
                )
            default_upper = str(column_default or "").upper()
            if "CURRENT_TIMESTAMP" not in default_upper and "NOW()" not in default_upper:
                raise SchemaCompatibilityError(
                    f"PostgreSQL resource authority column {spec.table_name}.created_at missing server default"
                )
        else:
            if data_type != "character varying" or char_max_len != expected_len:
                raise SchemaCompatibilityError(
                    f"PostgreSQL resource authority column {spec.table_name}.{col_name} type or length mismatch"
                )


def _verify_postgresql_primary_and_foreign_key(connection: Connection, spec: _RegistryTableSpec) -> None:
    """Verify PostgreSQL PK and ON DELETE RESTRICT FK via pg_constraint."""
    pk_rows = (
        connection.execute(
            text(
                "SELECT att.attname "
                "FROM pg_constraint AS con "
                "JOIN pg_class AS rel ON rel.oid = con.conrelid "
                "JOIN pg_namespace AS ns ON ns.oid = rel.relnamespace "
                "JOIN unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord) ON true "
                "JOIN pg_attribute AS att ON att.attrelid = rel.oid AND att.attnum = k.attnum "
                "WHERE ns.nspname = current_schema() AND rel.relname = :table_name AND con.contype = 'p' "
                "ORDER BY k.ord"
            ),
            {"table_name": spec.table_name},
        )
        .scalars()
        .all()
    )
    if tuple(pk_rows) != (spec.pk_column,):
        raise SchemaCompatibilityError(
            f"PostgreSQL resource authority table {spec.table_name} missing primary-key invariant"
        )

    fk_rows = connection.execute(
        text(
            "SELECT ref_rel.relname, local_att.attname, ref_att.attname, con.confdeltype, con.convalidated "
            "FROM pg_constraint AS con "
            "JOIN pg_class AS rel ON rel.oid = con.conrelid "
            "JOIN pg_namespace AS ns ON ns.oid = rel.relnamespace "
            "JOIN pg_class AS ref_rel ON ref_rel.oid = con.confrelid "
            "JOIN pg_namespace AS ref_ns ON ref_ns.oid = ref_rel.relnamespace "
            "JOIN pg_attribute AS local_att ON local_att.attrelid = rel.oid AND local_att.attnum = con.conkey[1] "
            "JOIN pg_attribute AS ref_att ON ref_att.attrelid = ref_rel.oid AND ref_att.attnum = con.confkey[1] "
            "WHERE ns.nspname = current_schema() AND ref_ns.nspname = current_schema() "
            "AND rel.relname = :table_name AND con.contype = 'f' "
            "AND cardinality(con.conkey) = 1 AND cardinality(con.confkey) = 1"
        ),
        {"table_name": spec.table_name},
    ).all()
    matched = any(
        str(ref_table) == spec.fk_table
        and str(local_col) == spec.pk_column
        and str(ref_col) == spec.fk_column
        and str(confdeltype) == "r"
        and bool(convalidated)
        for ref_table, local_col, ref_col, confdeltype, convalidated in fk_rows
    )
    if not matched:
        raise SchemaCompatibilityError(
            f"PostgreSQL resource authority table {spec.table_name} missing validated ON DELETE RESTRICT FK"
        )


def _verify_postgresql_checks(connection: Connection, spec: _RegistryTableSpec) -> None:
    """Verify PostgreSQL validated CHECK constraints match canonical predicates."""
    names = list(spec.checks)
    rows = connection.execute(
        text(
            "SELECT con.conname, pg_get_constraintdef(con.oid), con.convalidated "
            "FROM pg_constraint AS con "
            "JOIN pg_class AS rel ON rel.oid = con.conrelid "
            "JOIN pg_namespace AS ns ON ns.oid = rel.relnamespace "
            "WHERE ns.nspname = current_schema() AND rel.relname = :table_name "
            "AND con.contype = 'c' AND con.conname IN :names"
        ).bindparams(bindparam("names", expanding=True)),
        {"table_name": spec.table_name, "names": names},
    ).all()
    actual = {str(name): (str(definition), bool(validated)) for name, definition, validated in rows}
    for name, canonical in spec.checks.items():
        definition, validated = actual.get(name, (None, False))
        if not validated or definition is None:
            raise SchemaCompatibilityError(
                f"PostgreSQL resource authority constraint {spec.table_name}.{name} missing or unvalidated"
            )
        if normalize_check_definition(definition) != normalize_check_definition(canonical):
            raise SchemaCompatibilityError(
                f"PostgreSQL resource authority constraint {spec.table_name}.{name} definition mismatch"
            )


def _expected_postgresql_trigger_bindings() -> frozenset[tuple[str, str, str]]:
    """Return (trigger_name, table_name, event) pairs for PostgreSQL registry guards."""
    bindings: set[tuple[str, str, str]] = set()
    for table_name in RESOURCE_AUTHORITY_TABLE_NAMES:
        update_name, delete_name, truncate_name, _insert_name = list_resource_authority_trigger_names(table_name)
        bindings.add((update_name, table_name, "UPDATE"))
        bindings.add((delete_name, table_name, "DELETE"))
        bindings.add((truncate_name, table_name, "TRUNCATE"))
    return frozenset(bindings)


def _postgresql_guards_present(connection: Connection) -> bool:
    """Return True when the immutability function and all registry trigger bindings are active."""
    row = connection.execute(
        text("""
            SELECT 1
            FROM pg_proc AS p
            JOIN pg_namespace AS n ON n.oid = p.pronamespace
            WHERE p.proname = :name
                AND p.pronargs = 0
                AND n.nspname = pg_catalog.current_schema()
                AND COALESCE(p.proconfig, ARRAY[]::text[]) @> ARRAY['search_path=pg_catalog']
            """),
        {"name": _IMMUTABILITY_FUNCTION},
    ).first()
    if row is None:
        return False

    expected = _expected_postgresql_trigger_bindings()
    rows = connection.execute(
        text("""
            SELECT
                t.tgname,
                c.relname,
                CASE
                    WHEN (t.tgtype & 16) <> 0
                        AND (t.tgtype & 2) <> 0
                        AND (t.tgtype & 1) <> 0
                    THEN 'UPDATE'
                    WHEN (t.tgtype & 8) <> 0
                        AND (t.tgtype & 2) <> 0
                        AND (t.tgtype & 1) <> 0
                    THEN 'DELETE'
                    WHEN (t.tgtype & 32) <> 0
                        AND (t.tgtype & 2) <> 0
                        AND (t.tgtype & 1) = 0
                    THEN 'TRUNCATE'
                END AS event
            FROM pg_trigger AS t
            JOIN pg_class AS c ON c.oid = t.tgrelid
            JOIN pg_namespace AS n ON n.oid = c.relnamespace
            JOIN pg_proc AS p ON p.oid = t.tgfoid
            JOIN pg_namespace AS fn_ns ON fn_ns.oid = p.pronamespace
            WHERE t.tgname IN :names
                AND n.nspname = pg_catalog.current_schema()
                AND c.relname IN :tables
                AND NOT t.tgisinternal
                AND t.tgenabled IN ('O', 'A')
                AND fn_ns.nspname = pg_catalog.current_schema()
                AND p.proname = :fn
                AND p.pronargs = 0
            """).bindparams(
            bindparam("names", expanding=True),
            bindparam("tables", expanding=True),
        ),
        {
            "names": [name for name, _table, _event in expected],
            "tables": list(RESOURCE_AUTHORITY_TABLE_NAMES),
            "fn": _IMMUTABILITY_FUNCTION,
        },
    ).fetchall()
    actual = {(str(r[0]), str(r[1]), str(r[2])) for r in rows if r[2] is not None}
    return actual >= set(expected)


def _postgresql_forced_rls_present(connection: Connection) -> bool:
    """Return True only when both registry tables have relrowsecurity AND relforcerowsecurity."""
    count = connection.execute(
        text(
            "SELECT COUNT(*) FROM pg_class AS c "
            "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
            "WHERE n.nspname = pg_catalog.current_schema() "
            "AND c.relname IN :tables "
            "AND c.relrowsecurity AND c.relforcerowsecurity"
        ).bindparams(bindparam("tables", expanding=True)),
        {"tables": list(RESOURCE_AUTHORITY_TABLE_NAMES)},
    ).scalar_one()
    return int(count) == len(RESOURCE_AUTHORITY_TABLE_NAMES)


def _untrusted_database_roles(environment: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Resolve untrusted DB roles; same contract as check_database_authorization."""
    env = os.environ if environment is None else environment
    raw_roles = env.get(_UNTRUSTED_DATABASE_ROLES_ENV)
    if raw_roles is None:
        return _DEFAULT_UNTRUSTED_DATABASE_ROLES
    roles = tuple(dict.fromkeys(role.strip() for role in raw_roles.split(",")))
    if not roles or any(not _SAFE_ROLE_PATTERN.fullmatch(role) for role in roles):
        raise ValueError(
            f"invalid {_UNTRUSTED_DATABASE_ROLES_ENV}; expected comma-separated "
            "role identifiers matching ^[a-z_][a-z0-9_]*$"
        )
    return roles


def _postgresql_access_gaps(connection: Connection, roles: tuple[str, ...]) -> list[str]:
    """Return registry tables lacking forced RLS or reachable by PUBLIC/untrusted roles."""
    return list(
        connection.execute(
            text(
                "SELECT c.relname FROM pg_class AS c "
                "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
                "WHERE n.nspname = pg_catalog.current_schema() "
                "AND c.relname IN :tables "
                "AND (NOT c.relrowsecurity OR NOT c.relforcerowsecurity OR EXISTS ("
                "SELECT 1 FROM aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) "
                "AS acl(grantor, grantee, privilege_type, is_grantable) "
                "WHERE acl.grantee = 0) OR EXISTS (SELECT 1 FROM pg_roles AS rol "
                "WHERE rol.rolname IN :roles AND ("
                "has_table_privilege(rol.oid, c.oid, 'SELECT') "
                "OR has_table_privilege(rol.oid, c.oid, 'INSERT') "
                "OR has_table_privilege(rol.oid, c.oid, 'UPDATE') "
                "OR has_table_privilege(rol.oid, c.oid, 'DELETE') "
                "OR has_table_privilege(rol.oid, c.oid, 'TRUNCATE') "
                "OR has_table_privilege(rol.oid, c.oid, 'REFERENCES') "
                "OR has_table_privilege(rol.oid, c.oid, 'TRIGGER') "
                "OR (current_setting('server_version_num')::integer >= 170000 "
                "AND has_table_privilege(rol.oid, c.oid, 'MAINTAIN')) "
                "OR has_any_column_privilege(rol.oid, c.oid, 'SELECT') "
                "OR has_any_column_privilege(rol.oid, c.oid, 'INSERT') "
                "OR has_any_column_privilege(rol.oid, c.oid, 'UPDATE') "
                "OR has_any_column_privilege(rol.oid, c.oid, 'REFERENCES'))))"
            ).bindparams(
                bindparam("tables", expanding=True),
                bindparam("roles", expanding=True),
            ),
            {"tables": list(RESOURCE_AUTHORITY_TABLE_NAMES), "roles": list(roles)},
        )
        .scalars()
        .all()
    )


def _postgresql_grant_option_or_extra_privileges(connection: Connection) -> bool:
    """Return True if any runtime capability role holds grant option, column ACL, or excess privilege."""
    return bool(
        connection.execute(
            text(
                "SELECT EXISTS ("
                "SELECT 1 FROM pg_class AS c "
                "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
                "JOIN pg_roles AS rol ON rol.rolname IN :cap_roles "
                "WHERE n.nspname = pg_catalog.current_schema() "
                "AND c.relname IN :tables "
                "AND ("
                "EXISTS ("
                "SELECT 1 FROM aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) "
                "AS acl(grantor, grantee, privilege_type, is_grantable) "
                "WHERE acl.grantee = rol.oid AND ("
                "acl.is_grantable "
                "OR rol.rolname <> :graph_role "
                "OR acl.privilege_type NOT IN ('SELECT', 'INSERT'))) "
                "OR EXISTS ("
                "SELECT 1 FROM pg_attribute AS a "
                "WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
                "AND cardinality(a.attacl) > 0) "
                "OR has_table_privilege(rol.oid, c.oid, 'UPDATE') "
                "OR has_table_privilege(rol.oid, c.oid, 'DELETE') "
                "OR has_table_privilege(rol.oid, c.oid, 'TRUNCATE') "
                "OR has_table_privilege(rol.oid, c.oid, 'REFERENCES') "
                "OR has_table_privilege(rol.oid, c.oid, 'TRIGGER') "
                "OR (current_setting('server_version_num')::integer >= 170000 "
                "AND has_table_privilege(rol.oid, c.oid, 'MAINTAIN')) "
                "OR has_any_column_privilege(rol.oid, c.oid, 'UPDATE') "
                "OR has_any_column_privilege(rol.oid, c.oid, 'REFERENCES') "
                "OR (rol.rolname <> :graph_role AND ("
                "has_table_privilege(rol.oid, c.oid, 'SELECT') "
                "OR has_table_privilege(rol.oid, c.oid, 'INSERT') "
                "OR has_any_column_privilege(rol.oid, c.oid, 'SELECT') "
                "OR has_any_column_privilege(rol.oid, c.oid, 'INSERT')))))"
            ).bindparams(
                bindparam("cap_roles", expanding=True),
                bindparam("tables", expanding=True),
            ),
            {
                "cap_roles": list(_RUNTIME_CAPABILITY_ROLES),
                "tables": list(RESOURCE_AUTHORITY_TABLE_NAMES),
                "graph_role": _GRAPH_RUNTIME_ROLE,
            },
        ).scalar()
    )


__all__ = [
    "ensure_resource_authority_schema",
    "list_resource_authority_trigger_names",
    "verify_resource_authority_schema",
]
