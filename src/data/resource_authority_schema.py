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
from typing import Any

from sqlalchemy import bindparam, inspect, text
from sqlalchemy.engine import Connection, Engine, Row, make_url
from sqlalchemy.engine.reflection import Inspector
from sqlalchemy.sql.elements import TextClause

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
_SQL_STRING_OR_CODE = re.compile(r"('(?:''|[^'])*'|[^']+)")
_WHITESPACE_RUN = re.compile(r"\s+")
_RUNTIME_CAPABILITY_ROLES = (
    "fardb_runtime_auth",
    "fardb_runtime_graph",
    "fardb_runtime_coordination",
)
_GRAPH_RUNTIME_ROLE = "fardb_runtime_graph"
_CANONICAL_REJECTION_BODY = (
    "BEGIN "
    "RAISE EXCEPTION 'GRAC v1 immutability: % forbidden on %', TG_OP, TG_TABLE_NAME "
    "USING ERRCODE = 'integrity_constraint_violation'; "
    "END;"
)
_SQLITE_TIMESTAMP_TYPES = frozenset(("DATETIME", "TIMESTAMP", "TIMESTAMP WITH TIME ZONE"))
_PG_CREATED_AT_DEFAULTS = frozenset(("CURRENT_TIMESTAMP", "NOW()"))
_SQLITE_ALLOWED_FK_ON_UPDATE = frozenset(("NO ACTION", "RESTRICT"))
_PG_ALLOWED_FK_ON_UPDATE = frozenset(("a", "r"))


@dataclass(frozen=True)
class _RegistryTableSpec:
    """Expected structural contract for one resource authority registry table."""

    table_name: str
    pk_column: str
    fk_table: str
    fk_column: str
    index_name: str
    checks: Mapping[str, str]


@dataclass(frozen=True)
class _SqliteColumnInfo:
    """Normalized PRAGMA table_info row for one SQLite column."""

    declared_type: str
    notnull: bool
    default: str | None
    pk: int


@dataclass(frozen=True)
class _PostgresColumnInfo:
    """Normalized information_schema.columns row for one PostgreSQL column."""

    is_nullable: bool
    data_type: str
    char_max_len: int | None
    column_default: str | None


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

# Static SQLite PRAGMA and trigger DDL keyed strictly by the two allowlisted
# registry table names. Avoids dynamic SQL interpolation entirely and serves as
# the single canonical source shared between SQLite installation and verification.
_SQLITE_TABLE_INFO_SQL: Mapping[str, TextClause] = {
    "assertion_resource_authority": text("PRAGMA table_info(assertion_resource_authority)"),
    "evidence_resource_authority": text("PRAGMA table_info(evidence_resource_authority)"),
}

_SQLITE_FK_LIST_SQL: Mapping[str, TextClause] = {
    "assertion_resource_authority": text("PRAGMA foreign_key_list(assertion_resource_authority)"),
    "evidence_resource_authority": text("PRAGMA foreign_key_list(evidence_resource_authority)"),
}

_SQLITE_DROP_TRIGGER_SQL: Mapping[str, tuple[TextClause, ...]] = {
    "assertion_resource_authority": (
        text("DROP TRIGGER IF EXISTS fardb_imm_assertion_resource_authority_u"),
        text("DROP TRIGGER IF EXISTS fardb_imm_assertion_resource_authority_d"),
        text("DROP TRIGGER IF EXISTS fardb_imm_assertion_resource_authority_i"),
    ),
    "evidence_resource_authority": (
        text("DROP TRIGGER IF EXISTS fardb_imm_evidence_resource_authority_u"),
        text("DROP TRIGGER IF EXISTS fardb_imm_evidence_resource_authority_d"),
        text("DROP TRIGGER IF EXISTS fardb_imm_evidence_resource_authority_i"),
    ),
}

_SQLITE_CANONICAL_TRIGGERS: Mapping[tuple[str, str], TextClause] = {
    (
        "fardb_imm_assertion_resource_authority_u",
        "assertion_resource_authority",
    ): text(
        "CREATE TRIGGER fardb_imm_assertion_resource_authority_u "
        "BEFORE UPDATE ON assertion_resource_authority "
        "BEGIN "
        "SELECT RAISE(ABORT, 'resource authority immutability: UPDATE forbidden on assertion_resource_authority'); "
        "END"
    ),
    (
        "fardb_imm_assertion_resource_authority_d",
        "assertion_resource_authority",
    ): text(
        "CREATE TRIGGER fardb_imm_assertion_resource_authority_d "
        "BEFORE DELETE ON assertion_resource_authority "
        "BEGIN "
        "SELECT RAISE(ABORT, 'resource authority immutability: DELETE forbidden on assertion_resource_authority'); "
        "END"
    ),
    (
        "fardb_imm_assertion_resource_authority_i",
        "assertion_resource_authority",
    ): text(
        "CREATE TRIGGER fardb_imm_assertion_resource_authority_i "
        "BEFORE INSERT ON assertion_resource_authority "
        "BEGIN "
        "SELECT CASE "
        "WHEN EXISTS (SELECT 1 FROM assertion_resource_authority WHERE assertion_id = NEW.assertion_id) "
        "THEN RAISE(ABORT, "
        "'resource authority immutability: duplicate insert forbidden on assertion_resource_authority') "
        "END; "
        "SELECT CASE "
        "WHEN instr(CAST(NEW.classified_by AS BLOB), X'00') > 0 "
        "OR instr(CAST(NEW.classification_source AS BLOB), X'00') > 0 "
        "OR instr(CAST(coalesce(NEW.owner_tenant_id, '') AS BLOB), X'00') > 0 "
        "THEN RAISE(ABORT, "
        "'resource authority integrity: embedded NUL byte forbidden on assertion_resource_authority') "
        "END; "
        "END"
    ),
    (
        "fardb_imm_evidence_resource_authority_u",
        "evidence_resource_authority",
    ): text(
        "CREATE TRIGGER fardb_imm_evidence_resource_authority_u "
        "BEFORE UPDATE ON evidence_resource_authority "
        "BEGIN "
        "SELECT RAISE(ABORT, 'resource authority immutability: UPDATE forbidden on evidence_resource_authority'); "
        "END"
    ),
    (
        "fardb_imm_evidence_resource_authority_d",
        "evidence_resource_authority",
    ): text(
        "CREATE TRIGGER fardb_imm_evidence_resource_authority_d "
        "BEFORE DELETE ON evidence_resource_authority "
        "BEGIN "
        "SELECT RAISE(ABORT, 'resource authority immutability: DELETE forbidden on evidence_resource_authority'); "
        "END"
    ),
    (
        "fardb_imm_evidence_resource_authority_i",
        "evidence_resource_authority",
    ): text(
        "CREATE TRIGGER fardb_imm_evidence_resource_authority_i "
        "BEFORE INSERT ON evidence_resource_authority "
        "BEGIN "
        "SELECT CASE "
        "WHEN EXISTS (SELECT 1 FROM evidence_resource_authority WHERE evidence_id = NEW.evidence_id) "
        "THEN RAISE(ABORT, "
        "'resource authority immutability: duplicate insert forbidden on evidence_resource_authority') "
        "END; "
        "SELECT CASE "
        "WHEN instr(CAST(NEW.classified_by AS BLOB), X'00') > 0 "
        "OR instr(CAST(NEW.classification_source AS BLOB), X'00') > 0 "
        "OR instr(CAST(coalesce(NEW.owner_tenant_id, '') AS BLOB), X'00') > 0 "
        "THEN RAISE(ABORT, "
        "'resource authority integrity: embedded NUL byte forbidden on evidence_resource_authority') "
        "END; "
        "END"
    ),
}


_SQLITE_TRIGGER_NAMES: tuple[str, ...] = (
    "fardb_imm_assertion_resource_authority_u",
    "fardb_imm_assertion_resource_authority_d",
    "fardb_imm_assertion_resource_authority_i",
    "fardb_imm_evidence_resource_authority_u",
    "fardb_imm_evidence_resource_authority_d",
    "fardb_imm_evidence_resource_authority_i",
)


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
    """Reject unknown table names before looking up allowlisted DDL."""
    if table_name not in _REGISTRY_TABLE_NAME_SET:
        raise ValueError(f"unknown resource authority table: {table_name}")


def _normalize_sql_preserving_literals(sql_text: str) -> str:
    """Collapse whitespace and uppercase SQL outside single-quoted string literals.

    Preserves every clause, column list, WHEN predicate, identifier, and literal
    so semantic trigger weakenings (WHEN 0, UPDATE OF col, EXISTS(...) AND 0)
    cannot match canonical guard definitions.
    """
    parts: list[str] = []
    for segment in _SQL_STRING_OR_CODE.findall(sql_text.strip()):
        if segment.startswith("'"):
            parts.append(segment)
        else:
            collapsed = _WHITESPACE_RUN.sub(" ", segment).upper()
            collapsed = collapsed.replace("( ", "(").replace(" )", ")").replace(" ,", ",").replace(" ;", ";")
            parts.append(collapsed)
    return "".join(parts).strip().rstrip(";").strip()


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
    _require_registry_tables_present(set(inspector.get_table_names()), prefix="resource authority schema")
    for spec in _REGISTRY_SPECS:
        _verify_sqlite_columns(connection, spec)
        _verify_sqlite_foreign_key_restrict(connection, spec)
        _verify_sqlite_checks(inspector, spec)
        _verify_index(inspector, spec)


def _require_registry_tables_present(actual_tables: set[str], *, prefix: str) -> None:
    """Raise when either required resource authority registry table is absent."""
    missing_tables = sorted(_REGISTRY_TABLE_NAME_SET - actual_tables)
    if missing_tables:
        raise SchemaCompatibilityError(f"{prefix} missing required tables: {', '.join(missing_tables)}")


def _load_sqlite_columns(connection: Connection, spec: _RegistryTableSpec) -> dict[str, _SqliteColumnInfo]:
    """Load PRAGMA table_info metadata for one allowlisted SQLite registry table."""
    rows = connection.execute(_SQLITE_TABLE_INFO_SQL[spec.table_name]).all()
    return {
        str(row[1]): _SqliteColumnInfo(
            declared_type=_WHITESPACE_RUN.sub(" ", str(row[2] or "").strip()).upper(),
            notnull=bool(row[3]),
            default=None if row[4] is None else str(row[4]).strip(),
            pk=int(row[5]),
        )
        for row in rows
    }


def _require_expected_columns(
    actual_names: set[str],
    expected_names: set[str],
    *,
    prefix: str,
    table_name: str,
) -> None:
    """Raise when any expected column is missing from one registry table."""
    missing = sorted(expected_names - actual_names)
    if missing:
        raise SchemaCompatibilityError(f"{prefix} table {table_name} missing columns: {', '.join(missing)}")


def _verify_sqlite_created_at(table_name: str, info: _SqliteColumnInfo) -> None:
    """Verify declared type and exact server default for SQLite created_at."""
    if info.declared_type not in _SQLITE_TIMESTAMP_TYPES:
        raise SchemaCompatibilityError(f"resource authority table {table_name}.created_at has invalid type")
    if (info.default or "").upper() != "CURRENT_TIMESTAMP":
        raise SchemaCompatibilityError(f"resource authority table {table_name}.created_at missing server default")


def _verify_sqlite_varchar_column(
    table_name: str,
    col_name: str,
    expected_len: int | None,
    info: _SqliteColumnInfo,
) -> None:
    """Verify declared VARCHAR(N) type and absence of default for one SQLite column."""
    if info.declared_type.replace(" ", "") != f"VARCHAR({expected_len})":
        raise SchemaCompatibilityError(f"resource authority table {table_name}.{col_name} type or length mismatch")
    if info.default is not None:
        raise SchemaCompatibilityError(f"resource authority table {table_name}.{col_name} must not define a default")


def _verify_sqlite_column(
    table_name: str,
    col_name: str,
    expected_nullable: bool,
    expected_len: int | None,
    info: _SqliteColumnInfo,
) -> None:
    """Verify nullability, declared type/length, and exact default for one SQLite column."""
    if info.notnull == expected_nullable:
        requirement = "nullable" if expected_nullable else "NOT NULL"
        raise SchemaCompatibilityError(f"resource authority table {table_name}.{col_name} must be {requirement}")
    if col_name == "created_at":
        _verify_sqlite_created_at(table_name, info)
    else:
        _verify_sqlite_varchar_column(table_name, col_name, expected_len, info)


def _verify_sqlite_columns(connection: Connection, spec: _RegistryTableSpec) -> None:
    """Verify SQLite PK, declared column types/lengths, nullability, and exact defaults."""
    columns_by_name = _load_sqlite_columns(connection, spec)
    expected_columns = {spec.pk_column: (False, 36), **_COMMON_COLUMN_SPECS}
    _require_expected_columns(
        set(columns_by_name),
        set(expected_columns),
        prefix="resource authority",
        table_name=spec.table_name,
    )
    pk_columns = tuple(name for name, info in columns_by_name.items() if info.pk > 0)
    if pk_columns != (spec.pk_column,):
        raise SchemaCompatibilityError(f"resource authority table {spec.table_name} missing primary-key invariant")
    for col_name, (nullable, length) in expected_columns.items():
        _verify_sqlite_column(spec.table_name, col_name, nullable, length, columns_by_name[col_name])


def _sqlite_fk_row_matches(row: Row[Any], spec: _RegistryTableSpec) -> bool:
    """Return True when one PRAGMA foreign_key_list row matches the ON DELETE RESTRICT contract."""
    target_key = (str(row[2]), str(row[3]), str(row[4]), str(row[6] or "").upper())
    expected_key = (spec.fk_table, spec.pk_column, spec.fk_column, "RESTRICT")
    return target_key == expected_key and str(row[5] or "").upper() in _SQLITE_ALLOWED_FK_ON_UPDATE


def _verify_sqlite_foreign_key_restrict(connection: Connection, spec: _RegistryTableSpec) -> None:
    """Verify SQLite FK references the parent GRAC table with ON DELETE RESTRICT and safe ON UPDATE."""
    rows = connection.execute(_SQLITE_FK_LIST_SQL[spec.table_name]).all()
    if not any(_sqlite_fk_row_matches(row, spec) for row in rows):
        raise SchemaCompatibilityError(
            f"resource authority table {spec.table_name} missing ON DELETE RESTRICT foreign key"
        )


def _verify_sqlite_checks(inspector: Inspector, spec: _RegistryTableSpec) -> None:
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


def _verify_index(inspector: Inspector, spec: _RegistryTableSpec) -> None:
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


def _expected_sqlite_trigger_sql() -> dict[tuple[str, str], str]:
    """Return normalized canonical SQLite trigger definitions keyed by (name, table)."""
    return {key: _normalize_sql_preserving_literals(str(stmt)) for key, stmt in _SQLITE_CANONICAL_TRIGGERS.items()}


def _sqlite_guards_present(connection: Connection) -> bool:
    """Return True only when every SQLite registry guard matches its exact canonical DDL."""
    expected = _expected_sqlite_trigger_sql()
    rows = connection.execute(
        text(
            "SELECT name, tbl_name, sql FROM sqlite_master "
            "WHERE type = 'trigger' AND name IN :names AND tbl_name IN :tables"
        ).bindparams(
            bindparam("names", expanding=True),
            bindparam("tables", expanding=True),
        ),
        {
            "names": list(_SQLITE_TRIGGER_NAMES),
            "tables": list(RESOURCE_AUTHORITY_TABLE_NAMES),
        },
    ).fetchall()
    actual = {
        (str(name), str(tbl_name)): _normalize_sql_preserving_literals(str(sql_text or ""))
        for name, tbl_name, sql_text in rows
    }
    return all(actual.get(key) == canonical_sql for key, canonical_sql in expected.items())


def _install_sqlite_immutability_guards(connection: Connection) -> None:
    """Install canonical SQLite BEFORE UPDATE, BEFORE DELETE, and duplicate-PK BEFORE INSERT guards."""
    for table_name in RESOURCE_AUTHORITY_TABLE_NAMES:
        _require_registry_table(table_name)
        for drop_stmt in _SQLITE_DROP_TRIGGER_SQL[table_name]:
            connection.execute(drop_stmt)
    for create_stmt in _SQLITE_CANONICAL_TRIGGERS.values():
        connection.execute(create_stmt)


def _verify_postgresql_resource_authority_schema(connection: Connection) -> None:
    """Verify PostgreSQL registry structure, FK RESTRICT, CHECKs, triggers, FORCE RLS, and grants."""
    inspector = inspect(connection)
    _require_registry_tables_present(
        set(inspector.get_table_names()),
        prefix="PostgreSQL resource authority schema",
    )
    for spec in _REGISTRY_SPECS:
        _verify_postgresql_columns(connection, spec)
        _verify_postgresql_primary_and_foreign_key(connection, spec)
        _verify_postgresql_checks(connection, spec)
        _verify_index(inspector, spec)
    _verify_postgresql_security_posture(connection)


def _verify_postgresql_security_posture(connection: Connection) -> None:
    """Verify PostgreSQL immutability guards, FORCE RLS, and least-privilege grants."""
    if not _postgresql_guards_present(connection):
        raise SchemaCompatibilityError("PostgreSQL resource authority immutability guards are incomplete")
    if not _postgresql_forced_rls_present(connection):
        raise SchemaCompatibilityError("PostgreSQL resource authority tables do not have forced RLS enabled")
    if _postgresql_access_gaps(connection, _untrusted_database_roles()):
        raise SchemaCompatibilityError("PostgreSQL resource authority RLS/grant posture is incompatible")
    if _postgresql_grant_option_or_extra_privileges(connection):
        raise SchemaCompatibilityError("PostgreSQL resource authority runtime privileges exceed SELECT/INSERT")


def _load_postgresql_columns(connection: Connection, spec: _RegistryTableSpec) -> dict[str, _PostgresColumnInfo]:
    """Load information_schema.columns metadata for one PostgreSQL registry table."""
    rows = connection.execute(
        text(
            "SELECT column_name, is_nullable, data_type, character_maximum_length, column_default "
            "FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :table_name"
        ),
        {"table_name": spec.table_name},
    ).all()
    return {
        str(col_name): _PostgresColumnInfo(
            is_nullable=str(is_nullable).upper() == "YES",
            data_type=str(data_type).lower(),
            char_max_len=None if char_max_len is None else int(char_max_len),
            column_default=None if column_default is None else str(column_default).strip(),
        )
        for col_name, is_nullable, data_type, char_max_len, column_default in rows
    }


def _verify_postgresql_created_at(table_name: str, info: _PostgresColumnInfo) -> None:
    """Verify timestamptz type and exact server default for PostgreSQL created_at."""
    if info.data_type != "timestamp with time zone":
        raise SchemaCompatibilityError(
            f"PostgreSQL resource authority column {table_name}.created_at must be timestamptz"
        )
    if (info.column_default or "").upper() not in _PG_CREATED_AT_DEFAULTS:
        raise SchemaCompatibilityError(
            f"PostgreSQL resource authority column {table_name}.created_at missing server default"
        )


def _verify_postgresql_varchar_column(
    table_name: str,
    col_name: str,
    expected_len: int | None,
    info: _PostgresColumnInfo,
) -> None:
    """Verify character varying(N) type and absence of default for one PostgreSQL column."""
    if info.data_type != "character varying" or info.char_max_len != expected_len:
        raise SchemaCompatibilityError(
            f"PostgreSQL resource authority column {table_name}.{col_name} type or length mismatch"
        )
    if info.column_default is not None:
        raise SchemaCompatibilityError(
            f"PostgreSQL resource authority column {table_name}.{col_name} must not define a default"
        )


def _verify_postgresql_column(
    table_name: str,
    col_name: str,
    expected_nullable: bool,
    expected_len: int | None,
    info: _PostgresColumnInfo,
) -> None:
    """Verify nullability, type, max length, and exact default for one PostgreSQL column."""
    if info.is_nullable != expected_nullable:
        raise SchemaCompatibilityError(
            f"PostgreSQL resource authority column {table_name}.{col_name} nullability mismatch"
        )
    if col_name == "created_at":
        _verify_postgresql_created_at(table_name, info)
    else:
        _verify_postgresql_varchar_column(table_name, col_name, expected_len, info)


def _verify_postgresql_columns(connection: Connection, spec: _RegistryTableSpec) -> None:
    """Verify PostgreSQL column types, max lengths, nullability, and exact defaults."""
    actual = _load_postgresql_columns(connection, spec)
    expected_columns = {spec.pk_column: (False, 36), **_COMMON_COLUMN_SPECS}
    _require_expected_columns(
        set(actual),
        set(expected_columns),
        prefix="PostgreSQL resource authority",
        table_name=spec.table_name,
    )
    for col_name, (expected_nullable, expected_len) in expected_columns.items():
        _verify_postgresql_column(spec.table_name, col_name, expected_nullable, expected_len, actual[col_name])


def _pg_fk_row_matches(row: Row[Any], spec: _RegistryTableSpec) -> bool:
    """Return True when one pg_constraint FK row satisfies the validated ON DELETE RESTRICT contract."""
    ref_table, local_col, ref_col, confdeltype, confupdtype, convalidated = row
    target_key = (str(ref_table), str(local_col), str(ref_col), str(confdeltype))
    expected_key = (spec.fk_table, spec.pk_column, spec.fk_column, "r")
    return target_key == expected_key and str(confupdtype) in _PG_ALLOWED_FK_ON_UPDATE and bool(convalidated)


def _verify_postgresql_primary_and_foreign_key(connection: Connection, spec: _RegistryTableSpec) -> None:
    """Verify PostgreSQL PK and validated ON DELETE RESTRICT / safe ON UPDATE FK."""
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
            "SELECT ref_rel.relname, local_att.attname, ref_att.attname, "
            "con.confdeltype, con.confupdtype, con.convalidated "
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
    if not any(_pg_fk_row_matches(row, spec) for row in fk_rows):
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
        bindings.update(
            (
                (update_name, table_name, "UPDATE"),
                (delete_name, table_name, "DELETE"),
                (truncate_name, table_name, "TRUNCATE"),
            )
        )
    return frozenset(bindings)


def _postgresql_rejection_function_canonical(connection: Connection) -> bool:
    """Return True only when public.grac_v1_reject_mutation matches its canonical rejection body."""
    row = connection.execute(
        text(
            "SELECT p.prosrc "
            "FROM pg_proc AS p "
            "JOIN pg_namespace AS n ON n.oid = p.pronamespace "
            "JOIN pg_language AS l ON l.oid = p.prolang "
            "WHERE p.proname = :name "
            "AND p.pronargs = 0 "
            "AND n.nspname = pg_catalog.current_schema() "
            "AND l.lanname = 'plpgsql' "
            "AND pg_catalog.format_type(p.prorettype, NULL) = 'trigger' "
            "AND NOT p.prosecdef "
            "AND COALESCE(p.proconfig, ARRAY[]::text[]) @> ARRAY['search_path=pg_catalog']"
        ),
        {"name": _IMMUTABILITY_FUNCTION},
    ).first()
    if row is None:
        return False
    return _normalize_sql_preserving_literals(str(row[0] or "")) == _normalize_sql_preserving_literals(
        _CANONICAL_REJECTION_BODY
    )


def _postgresql_guards_present(connection: Connection) -> bool:
    """Return True only when canonical rejection function and unconditional all-column triggers are active."""
    if not _postgresql_rejection_function_canonical(connection):
        return False

    expected = _expected_postgresql_trigger_bindings()
    # Exact tgtype bitmasks: BEFORE (2) + ROW (1) + UPDATE (16) = 19,
    # BEFORE (2) + ROW (1) + DELETE (8) = 11, BEFORE (2) + TRUNCATE (32) = 34.
    # Require tgqual IS NULL (no WHEN clause) and cardinality(tgattr) = 0 (all columns).
    rows = connection.execute(
        text(
            "SELECT t.tgname, c.relname, "
            "CASE (t.tgtype & 127) "
            "WHEN 19 THEN 'UPDATE' "
            "WHEN 11 THEN 'DELETE' "
            "WHEN 34 THEN 'TRUNCATE' "
            "END AS event "
            "FROM pg_trigger AS t "
            "JOIN pg_class AS c ON c.oid = t.tgrelid "
            "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
            "JOIN pg_proc AS p ON p.oid = t.tgfoid "
            "JOIN pg_namespace AS fn_ns ON fn_ns.oid = p.pronamespace "
            "WHERE t.tgname IN :names "
            "AND n.nspname = pg_catalog.current_schema() "
            "AND c.relname IN :tables "
            "AND NOT t.tgisinternal "
            "AND t.tgenabled IN ('O', 'A') "
            "AND t.tgqual IS NULL "
            "AND cardinality(t.tgattr::int2[]) = 0 "
            "AND t.tgnargs = 0 "
            "AND fn_ns.nspname = pg_catalog.current_schema() "
            "AND p.proname = :fn "
            "AND p.pronargs = 0"
        ).bindparams(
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
                "OR (CASE WHEN current_setting('server_version_num')::integer >= 170000 "
                "THEN has_table_privilege(rol.oid, c.oid, 'MAINTAIN') ELSE FALSE END) "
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
    """Return True if any runtime role holds excess privileges or any column ACL exists on a registry.

    Column ACLs (pg_attribute.attacl) are rejected conservatively for ANY grantee
    on resource authority registries because the ratified C2 privilege contract
    forbids column-level grants (including GRAC UPDATE(id) lock exceptions) on
    both registries entirely.
    """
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
                "OR (CASE WHEN current_setting('server_version_num')::integer >= 170000 "
                "THEN has_table_privilege(rol.oid, c.oid, 'MAINTAIN') ELSE FALSE END) "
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
