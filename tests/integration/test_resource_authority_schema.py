"""SQLite and schema-verifier qualification tests for Stage C2 resource authority registries."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError, OperationalError

from src.data.database import (
    SchemaCompatibilityError,
    configure_sqlite_engine,
    create_engine_from_url,
    create_session_factory,
    init_db,
    verify_database_schema,
)
from src.data.relationship_assertion_db_models import (
    GRAC_TABLE_NAMES,
    RelationshipAssertionORM,
    RelationshipEvidenceORM,
)
from src.data.resource_authority_db_models import (
    RESOURCE_AUTHORITY_TABLE_NAMES,
    AssertionResourceAuthorityORM,
    EvidenceResourceAuthorityORM,
)
from src.data.resource_authority_schema import (
    ensure_resource_authority_schema,
    list_resource_authority_trigger_names,
    verify_resource_authority_schema,
)

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 12, 15, 23, 0, 0, tzinfo=timezone.utc)
_SHA = "a" * 64


@dataclass(frozen=True)
class _RegistryTarget:
    """Identifies one registry table, its PK column, and seeded parent ID."""

    table_name: str
    pk_col: str
    parent_id: str


@dataclass(frozen=True)
class _BindingCase:
    """Represents one candidate registry row payload."""

    resource_class: str
    owner_tenant_id: str | None
    classified_by: str = "platform-operator"
    classification_source: str = "ratification:C1-D01"


_REGISTRY_TARGETS: tuple[_RegistryTarget, ...] = (
    _RegistryTarget("assertion_resource_authority", "assertion_id", "assertion-1"),
    _RegistryTarget("evidence_resource_authority", "evidence_id", "evidence-1"),
)

_VALID_BINDING_CASES: tuple[_BindingCase, ...] = (
    _BindingCase("shared", None),
    _BindingCase("tenant_private", "a"),
    _BindingCase("tenant_private", "0-tenant_1"),
    _BindingCase("tenant_private", "t" * 64),
)

_INVALID_BINDING_CASES: tuple[_BindingCase, ...] = (
    _BindingCase("shared", "tenant-alpha", "operator", "src"),
    _BindingCase("shared", "", "operator", "src"),
    _BindingCase("tenant_private", None, "operator", "src"),
    _BindingCase("tenant_private", "", "operator", "src"),
    _BindingCase("tenant_private", "-tenant", "operator", "src"),
    _BindingCase("tenant_private", "_tenant", "operator", "src"),
    _BindingCase("tenant_private", "Tenant-Alpha", "operator", "src"),
    _BindingCase("tenant_private", "tenant alpha", "operator", "src"),
    _BindingCase("tenant_private", " tenant-alpha", "operator", "src"),
    _BindingCase("tenant_private", "café", "operator", "src"),
    _BindingCase("tenant_private", "a" * 65, "operator", "src"),
    _BindingCase("public", None, "operator", "src"),
    _BindingCase("unresolved", None, "operator", "src"),
    _BindingCase("shared", None, "", "src"),
    _BindingCase("shared", None, "   ", "src"),
    _BindingCase("shared", None, " operator", "src"),
    _BindingCase("shared", None, "operator ", "src"),
    _BindingCase("shared", None, "x" * 129, "src"),
    _BindingCase("shared", None, "operator", ""),
    _BindingCase("shared", None, "operator", "   "),
    _BindingCase("shared", None, "operator", " src"),
    _BindingCase("shared", None, "operator", "src "),
    _BindingCase("shared", None, "operator", "s" * 513),
)

_NUL_BINDING_CASES: tuple[_BindingCase, ...] = (
    _BindingCase("shared", None, "op\x00erator", "src"),
    _BindingCase("shared", None, "a\x00" + "x" * 600, "src"),
    _BindingCase("shared", None, "operator", "src\x00tail"),
    _BindingCase("shared", None, "operator", "s\x00" + "y" * 600),
    _BindingCase("tenant_private", "a\x00b", "operator", "src"),
    _BindingCase("tenant_private", "a\x00!", "operator", "src"),
    _BindingCase("tenant_private", "a\x00" + "z" * 100, "operator", "src"),
)


def _sqlite_url(path: Path) -> str:
    """Build a local file SQLite URL."""
    return f"sqlite:///{path}"


def _execute_tx(engine, sql_stmt: str, params: dict | None = None, *, recursive_triggers: str | None = None) -> None:
    """Execute one SQL statement inside an isolated transaction."""
    with engine.begin() as conn:
        if recursive_triggers is not None:
            conn.execute(text(f"PRAGMA recursive_triggers = {recursive_triggers}"))
        conn.execute(text(sql_stmt), params or {})


def _seed_parents(engine, *, assertion_id: str = "assertion-1", evidence_id: str = "evidence-1") -> None:
    """Insert one parent GRAC assertion and evidence row for registry FK tests."""
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        session.add(
            RelationshipAssertionORM(
                id=assertion_id,
                predicate_id="financial.bond.issuer_reference@1",
                subject_id="AAPL_BOND_2030",
                object_id="AAPL",
                method_id="bond.issuer_id.resolution@1",
                proposition="Bond issuer_id references AAPL",
                confidence_status="not_assessed",
                effective_from=_NOW,
                recorded_at=_NOW,
            )
        )
        session.add(
            RelationshipEvidenceORM(
                id=evidence_id,
                source_ref="https://example.invalid/filing.pdf",
                content_sha256=_SHA,
                media_type="application/pdf",
                visibility="internal",
                custody_id="custody-1",
                recorded_at=_NOW,
            )
        )
        session.commit()


@dataclass(frozen=True)
class _CustomRegistryDDL:
    """Customizable assertion-registry column and FK DDL for SQLite negative drift tests."""

    assertion_fk_clause: str = "REFERENCES relationship_assertions(id) ON DELETE RESTRICT"
    resource_class_col: str = "resource_class VARCHAR(32) NOT NULL"
    owner_col: str = "owner_tenant_id VARCHAR(64)"
    created_at_col: str = "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP"


def _create_custom_sqlite_registry_db(db_path: Path, ddl: _CustomRegistryDDL | None = None) -> None:
    """Create a minimal SQLite database with customizable assertion registry column/FK DDL."""
    spec = ddl or _CustomRegistryDDL()
    with sqlite3.connect(db_path) as raw_conn:
        raw_conn.execute("CREATE TABLE relationship_assertions (id VARCHAR(36) PRIMARY KEY)")
        raw_conn.execute("CREATE TABLE relationship_evidence (id VARCHAR(36) PRIMARY KEY)")
        raw_conn.execute(
            f"CREATE TABLE assertion_resource_authority ("
            f"assertion_id VARCHAR(36) PRIMARY KEY NOT NULL {spec.assertion_fk_clause}, "
            f"{spec.resource_class_col}, "
            f"{spec.owner_col}, "
            f"{spec.created_at_col}, "
            f"classified_by VARCHAR(128) NOT NULL, "
            f"classification_source VARCHAR(512) NOT NULL)"
        )
        raw_conn.execute(
            "CREATE TABLE evidence_resource_authority ("
            "evidence_id VARCHAR(36) PRIMARY KEY NOT NULL REFERENCES relationship_evidence(id) ON DELETE RESTRICT, "
            "resource_class VARCHAR(32) NOT NULL, "
            "owner_tenant_id VARCHAR(64), "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "classified_by VARCHAR(128) NOT NULL, "
            "classification_source VARCHAR(512) NOT NULL)"
        )


def test_fresh_sqlite_init_and_query_only_restart_verification(tmp_path: Path) -> None:
    """Fresh SQLite initialization installs both registries, guards, and passes read-only verification."""
    db_path = tmp_path / "fresh_c2.db"
    engine = create_engine_from_url(_sqlite_url(db_path))
    try:
        init_db(engine)
        verify_database_schema(engine)
        verify_resource_authority_schema(engine)
        assert len(GRAC_TABLE_NAMES) == 7
        assert RESOURCE_AUTHORITY_TABLE_NAMES == (
            "assertion_resource_authority",
            "evidence_resource_authority",
        )
        assert list(AssertionResourceAuthorityORM.__table__.columns.keys()) == [
            "assertion_id",
            "resource_class",
            "owner_tenant_id",
            "created_at",
            "classified_by",
            "classification_source",
        ]
        assert list(EvidenceResourceAuthorityORM.__table__.columns.keys()) == [
            "evidence_id",
            "resource_class",
            "owner_tenant_id",
            "created_at",
            "classified_by",
            "classification_source",
        ]
    finally:
        engine.dispose()

    restarted = create_engine_from_url(_sqlite_url(db_path))
    try:
        with restarted.connect() as conn:
            conn.execute(text("PRAGMA query_only = ON"))
            verify_database_schema(restarted, verification_connection=conn)
        with restarted.connect() as conn:
            conn.execute(text("PRAGMA query_only = ON"))
            for table_name in RESOURCE_AUTHORITY_TABLE_NAMES:
                fk_rows = conn.execute(text(f"PRAGMA foreign_key_list({table_name})")).all()
                assert any(str(row[6]).upper() == "RESTRICT" for row in fk_rows)
    finally:
        restarted.dispose()


def _snapshot_legacy_grac_rows(conn: Connection) -> tuple[list[tuple], list[tuple]]:
    """Return complete legacy assertion and evidence rows ordered by id."""
    assertions = [
        tuple(row)
        for row in conn.execute(
            text(
                "SELECT id, predicate_id, subject_id, object_id, method_id, proposition, "
                "confidence_bp, confidence_type, confidence_method, confidence_status, "
                "effective_from, effective_to, recorded_at "
                "FROM relationship_assertions ORDER BY id"
            )
        ).all()
    ]
    evidence = [
        tuple(row)
        for row in conn.execute(
            text(
                "SELECT id, source_ref, content_sha256, media_type, visibility, custody_id, recorded_at "
                "FROM relationship_evidence ORDER BY id"
            )
        ).all()
    ]
    return assertions, evidence


def test_pre_c2_nonempty_sqlite_upgrade_preserves_legacy_data_without_backfill(tmp_path: Path) -> None:
    """Upgrading a nonempty pre-C2 SQLite file adds empty registries and never auto-classifies legacy rows."""
    db_path = tmp_path / "legacy_pre_c2.db"
    engine = create_engine_from_url(_sqlite_url(db_path))
    try:
        init_db(engine)
        _seed_parents(engine, assertion_id="legacy-assertion-1", evidence_id="legacy-evidence-1")
        with engine.begin() as conn:
            for table_name in RESOURCE_AUTHORITY_TABLE_NAMES:
                conn.execute(text(f"DROP TABLE {table_name}"))
        with engine.connect() as conn:
            assertions_before, evidence_before = _snapshot_legacy_grac_rows(conn)
        assert len(assertions_before) == 1
        assert assertions_before[0][0] == "legacy-assertion-1"
        assert assertions_before[0][5] == "Bond issuer_id references AAPL"
        assert len(evidence_before) == 1
        assert evidence_before[0][0] == "legacy-evidence-1"
        assert evidence_before[0][2] == _SHA
        with pytest.raises(SchemaCompatibilityError, match="missing required tables"):
            verify_database_schema(engine)
    finally:
        engine.dispose()

    upgraded = create_engine_from_url(_sqlite_url(db_path))
    try:
        init_db(upgraded)
        verify_database_schema(upgraded)
        with upgraded.connect() as conn:
            assertions_after, evidence_after = _snapshot_legacy_grac_rows(conn)
            assert assertions_after == assertions_before
            assert evidence_after == evidence_before
            assert conn.execute(text("SELECT COUNT(*) FROM assertion_resource_authority")).scalar_one() == 0
            assert conn.execute(text("SELECT COUNT(*) FROM evidence_resource_authority")).scalar_one() == 0
    finally:
        upgraded.dispose()


@pytest.mark.parametrize("target", _REGISTRY_TARGETS, ids=lambda t: t.table_name)
@pytest.mark.parametrize("case", _VALID_BINDING_CASES, ids=lambda c: f"{c.resource_class}-{c.owner_tenant_id}")
def test_valid_shared_and_private_bindings_commit_with_server_timestamp(
    tmp_path: Path,
    target: _RegistryTarget,
    case: _BindingCase,
) -> None:
    """Valid shared and canonical tenant_private rows insert cleanly and receive server timestamps."""
    engine = create_engine_from_url(_sqlite_url(tmp_path / "valid.db"))
    try:
        init_db(engine)
        _seed_parents(engine)
        _execute_tx(
            engine,
            f"INSERT INTO {target.table_name} "
            f"({target.pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
            "VALUES (:rid, :rclass, :owner, :actor, :source)",
            {
                "rid": target.parent_id,
                "rclass": case.resource_class,
                "owner": case.owner_tenant_id,
                "actor": case.classified_by,
                "source": case.classification_source,
            },
        )
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    f"SELECT {target.pk_col}, resource_class, owner_tenant_id, created_at, classified_by, "
                    f"classification_source FROM {target.table_name} WHERE {target.pk_col} = :rid"
                ),
                {"rid": target.parent_id},
            ).one()
            assert row[0] == target.parent_id
            assert row[1] == case.resource_class
            assert row[2] == case.owner_tenant_id
            assert row[3] is not None
            assert row[4] == case.classified_by
            assert row[5] == case.classification_source
    finally:
        engine.dispose()


@pytest.mark.parametrize("target", _REGISTRY_TARGETS, ids=lambda t: t.table_name)
@pytest.mark.parametrize("case", _INVALID_BINDING_CASES)
def test_invalid_registry_rows_rejected_by_check_constraints(
    tmp_path: Path,
    target: _RegistryTarget,
    case: _BindingCase,
) -> None:
    """CHECK constraints reject invalid class/owner combinations, untrimmed metadata, and overlength strings."""
    engine = create_engine_from_url(_sqlite_url(tmp_path / "invalid.db"))
    try:
        init_db(engine)
        _seed_parents(engine)
        insert_sql = (
            f"INSERT INTO {target.table_name} "
            f"({target.pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
            "VALUES (:rid, :rclass, :owner, :actor, :source)"
        )
        params = {
            "rid": target.parent_id,
            "rclass": case.resource_class,
            "owner": case.owner_tenant_id,
            "actor": case.classified_by,
            "source": case.classification_source,
        }
        with pytest.raises(IntegrityError):
            _execute_tx(engine, insert_sql, params)
    finally:
        engine.dispose()


@pytest.mark.parametrize("target", _REGISTRY_TARGETS, ids=lambda t: t.table_name)
@pytest.mark.parametrize("case", _NUL_BINDING_CASES)
def test_sqlite_embedded_nul_bytes_rejected(
    tmp_path: Path,
    target: _RegistryTarget,
    case: _BindingCase,
) -> None:
    """SQLite insert guards reject embedded NUL bytes that would otherwise truncate SQLite length()/GLOB."""
    engine = create_engine_from_url(_sqlite_url(tmp_path / "nul_guard.db"))
    try:
        init_db(engine)
        _seed_parents(engine)
        insert_sql = (
            f"INSERT INTO {target.table_name} "
            f"({target.pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
            "VALUES (:rid, :rclass, :owner, :actor, :source)"
        )
        params = {
            "rid": target.parent_id,
            "rclass": case.resource_class,
            "owner": case.owner_tenant_id,
            "actor": case.classified_by,
            "source": case.classification_source,
        }
        with pytest.raises(IntegrityError, match="embedded NUL byte forbidden"):
            _execute_tx(engine, insert_sql, params)
        with engine.connect() as conn:
            assert conn.execute(text(f"SELECT COUNT(*) FROM {target.table_name}")).scalar_one() == 0
    finally:
        engine.dispose()


def _initialize_encoded_sqlite_file(db_path: Path, encoding: str) -> None:
    """Persist the requested SQLite database encoding on disk before schema initialization."""
    with sqlite3.connect(db_path) as raw_conn:
        raw_conn.execute(f"PRAGMA encoding = '{encoding}'")
        raw_conn.execute("CREATE TABLE _encoding_seed (id INTEGER)")
        raw_conn.execute("DROP TABLE _encoding_seed")


@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
def test_sqlite_encodings_utf8_utf16le_utf16be_qualification(tmp_path: Path, encoding: str) -> None:
    """Qualify UTF-8, UTF-16LE, and UTF-16BE files for valid Unicode, NULL owner, NUL rejection, REPLACE, and restart."""
    db_path = tmp_path / f"encoded_{encoding.lower().replace('-', '_')}.db"
    _initialize_encoded_sqlite_file(db_path, encoding)

    engine = create_engine_from_url(_sqlite_url(db_path))
    try:
        init_db(engine)
        verify_database_schema(engine)
        verify_resource_authority_schema(engine)
        with engine.connect() as conn:
            assert conn.execute(text("PRAGMA encoding")).scalar_one() == encoding

        _seed_parents(engine, assertion_id="enc-shared-a", evidence_id="enc-shared-e")
        _seed_parents(engine, assertion_id="enc-unicode-a", evidence_id="enc-unicode-e")
        _seed_parents(engine, assertion_id="enc-nul-a", evidence_id="enc-nul-e")

        target_ids = (
            ("assertion_resource_authority", "assertion_id", "enc-shared-a", "enc-unicode-a", "enc-nul-a"),
            ("evidence_resource_authority", "evidence_id", "enc-shared-e", "enc-unicode-e", "enc-nul-e"),
        )
        for table_name, pk_col, shared_id, unicode_id, nul_id in target_ids:
            insert_sql = (
                f"INSERT INTO {table_name} "
                f"({pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                "VALUES (:rid, :rclass, :owner, :actor, :source)"
            )
            # Valid shared NULL-owner ASCII row (would falsely fail under raw-byte X'00' checks on UTF-16).
            _execute_tx(
                engine,
                insert_sql,
                {
                    "rid": shared_id,
                    "rclass": "shared",
                    "owner": None,
                    "actor": "platform-operator",
                    "source": "ratification:C1-D01",
                },
            )
            # Valid tenant-private row with multibyte Unicode provenance.
            _execute_tx(
                engine,
                insert_sql,
                {
                    "rid": unicode_id,
                    "rclass": "tenant_private",
                    "owner": "tenant-alpha",
                    "actor": "opérator-日本語",
                    "source": "ratification:émoji-🔐-Δ",
                },
            )
            # Reject embedded NULs across classified_by, classification_source, and owner_tenant_id.
            for nul_params in (
                {
                    "rid": nul_id,
                    "rclass": "shared",
                    "owner": None,
                    "actor": "a\x00" + "x" * 600,
                    "source": "src",
                },
                {
                    "rid": nul_id,
                    "rclass": "shared",
                    "owner": None,
                    "actor": "operator",
                    "source": "s\x00" + "y" * 600,
                },
                {
                    "rid": nul_id,
                    "rclass": "tenant_private",
                    "owner": "a\x00!",
                    "actor": "operator",
                    "source": "src",
                },
            ):
                with pytest.raises(IntegrityError, match="embedded NUL byte forbidden"):
                    _execute_tx(engine, insert_sql, nul_params)

            # Reject duplicate INSERT / INSERT OR REPLACE / REPLACE under both recursive_triggers modes.
            for recursive_mode in ("OFF", "ON"):
                for dup_prefix in ("INSERT INTO", "INSERT OR REPLACE INTO", "REPLACE INTO"):
                    dup_sql = (
                        f"{dup_prefix} {table_name} "
                        f"({pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                        "VALUES (:rid, 'shared', NULL, 'attacker', 'forged')"
                    )
                    with pytest.raises((IntegrityError, OperationalError)):
                        _execute_tx(engine, dup_sql, {"rid": unicode_id}, recursive_triggers=recursive_mode)
    finally:
        engine.dispose()

    # Restart verification on a fresh read-only engine confirms encoding, guards, and persisted rows survive restart.
    restarted = create_engine_from_url(_sqlite_url(db_path))
    try:
        with restarted.connect() as conn:
            assert conn.execute(text("PRAGMA encoding")).scalar_one() == encoding
            conn.execute(text("PRAGMA query_only = ON"))
            verify_database_schema(restarted, verification_connection=conn)
            verify_resource_authority_schema(restarted)
            for table_name, pk_col, shared_id, unicode_id in (
                ("assertion_resource_authority", "assertion_id", "enc-shared-a", "enc-unicode-a"),
                ("evidence_resource_authority", "evidence_id", "enc-shared-e", "enc-unicode-e"),
            ):
                rows = [
                    tuple(row)
                    for row in conn.execute(
                        text(
                            f"SELECT {pk_col}, resource_class, owner_tenant_id, classified_by, classification_source "
                            f"FROM {table_name} ORDER BY {pk_col}"
                        )
                    ).all()
                ]
                assert rows == [
                    (shared_id, "shared", None, "platform-operator", "ratification:C1-D01"),
                    (unicode_id, "tenant_private", "tenant-alpha", "opérator-日本語", "ratification:émoji-🔐-Δ"),
                ]
    finally:
        restarted.dispose()


@pytest.mark.parametrize("target", _REGISTRY_TARGETS, ids=lambda t: t.table_name)
def test_missing_parent_fk_rejected(tmp_path: Path, target: _RegistryTarget) -> None:
    """Inserting a registry row for a nonexistent GRAC parent fails FK integrity."""
    engine = create_engine_from_url(_sqlite_url(tmp_path / "missing_fk.db"))
    try:
        init_db(engine)
        insert_sql = (
            f"INSERT INTO {target.table_name} "
            f"({target.pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
            "VALUES ('missing-id', 'shared', NULL, 'operator', 'src')"
        )
        with pytest.raises(IntegrityError):
            _execute_tx(engine, insert_sql)
    finally:
        engine.dispose()


@pytest.mark.parametrize("target", _REGISTRY_TARGETS, ids=lambda t: t.table_name)
@pytest.mark.parametrize("recursive_triggers", ["OFF", "ON"])
def test_sqlite_immutability_and_duplicate_insert_replace_guards(
    tmp_path: Path,
    target: _RegistryTarget,
    recursive_triggers: str,
) -> None:
    """UPDATE, DELETE, duplicate INSERT, REPLACE, INSERT OR REPLACE, and ON CONFLICT DO UPDATE are all denied."""
    engine = create_engine_from_url(_sqlite_url(tmp_path / f"imm_{recursive_triggers}.db"))
    try:
        init_db(engine)
        _seed_parents(engine)
        _execute_tx(
            engine,
            f"INSERT INTO {target.table_name} "
            f"({target.pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
            "VALUES (:rid, 'tenant_private', 'tenant-alpha', 'operator-a', 'origin-a')",
            {"rid": target.parent_id},
            recursive_triggers=recursive_triggers,
        )

        mutation_statements = (
            f"UPDATE {target.table_name} SET owner_tenant_id = 'tenant-beta' WHERE {target.pk_col} = :rid",
            f"DELETE FROM {target.table_name} WHERE {target.pk_col} = :rid",
            (
                f"INSERT INTO {target.table_name} "
                f"({target.pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                "VALUES (:rid, 'shared', NULL, 'attacker', 'forged')"
            ),
            (
                f"INSERT OR REPLACE INTO {target.table_name} "
                f"({target.pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                "VALUES (:rid, 'shared', NULL, 'attacker', 'forged')"
            ),
            (
                f"REPLACE INTO {target.table_name} "
                f"({target.pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                "VALUES (:rid, 'shared', NULL, 'attacker', 'forged')"
            ),
            (
                f"INSERT INTO {target.table_name} "
                f"({target.pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                "VALUES (:rid, 'shared', NULL, 'attacker', 'forged') "
                f"ON CONFLICT({target.pk_col}) DO UPDATE SET resource_class = 'shared', owner_tenant_id = NULL"
            ),
        )
        for stmt in mutation_statements:
            with pytest.raises((IntegrityError, OperationalError)):
                _execute_tx(engine, stmt, {"rid": target.parent_id}, recursive_triggers=recursive_triggers)

        with engine.connect() as conn:
            row = conn.execute(
                text(
                    f"SELECT resource_class, owner_tenant_id, classified_by, classification_source "
                    f"FROM {target.table_name} WHERE {target.pk_col} = :rid"
                ),
                {"rid": target.parent_id},
            ).one()
            assert row == ("tenant_private", "tenant-alpha", "operator-a", "origin-a")
    finally:
        engine.dispose()


def test_parent_and_binding_rollback_leaves_no_partial_row(tmp_path: Path) -> None:
    """Rolling back a parent + authority binding transaction persists neither row for assertions or evidence."""
    engine = create_engine_from_url(_sqlite_url(tmp_path / "rollback.db"))
    try:
        init_db(engine)
        session_factory = create_session_factory(engine)
        with session_factory() as session:
            session.add(
                RelationshipAssertionORM(
                    id="rollback-assertion",
                    predicate_id="financial.bond.issuer_reference@1",
                    subject_id="AAPL_BOND_2030",
                    object_id="AAPL",
                    method_id="bond.issuer_id.resolution@1",
                    proposition="Rollback test",
                    confidence_status="not_assessed",
                    effective_from=_NOW,
                    recorded_at=_NOW,
                )
            )
            session.flush()
            session.add(
                AssertionResourceAuthorityORM(
                    assertion_id="rollback-assertion",
                    resource_class="tenant_private",
                    owner_tenant_id="tenant-alpha",
                    classified_by="operator",
                    classification_source="rollback-test",
                )
            )
            session.flush()
            session.rollback()

        with session_factory() as session:
            session.add(
                RelationshipEvidenceORM(
                    id="rollback-evidence",
                    source_ref="https://example.invalid/rollback.pdf",
                    content_sha256=_SHA,
                    media_type="application/pdf",
                    visibility="internal",
                    custody_id="custody-rollback",
                    recorded_at=_NOW,
                )
            )
            session.flush()
            session.add(
                EvidenceResourceAuthorityORM(
                    evidence_id="rollback-evidence",
                    resource_class="tenant_private",
                    owner_tenant_id="tenant-alpha",
                    classified_by="operator",
                    classification_source="rollback-test",
                )
            )
            session.flush()
            session.rollback()

        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM relationship_assertions")).scalar_one() == 0
            assert conn.execute(text("SELECT COUNT(*) FROM assertion_resource_authority")).scalar_one() == 0
            assert conn.execute(text("SELECT COUNT(*) FROM relationship_evidence")).scalar_one() == 0
            assert conn.execute(text("SELECT COUNT(*) FROM evidence_resource_authority")).scalar_one() == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("trigger_index", [0, 1, 3])
def test_missing_sqlite_guard_fails_closed_without_repair(tmp_path: Path, trigger_index: int) -> None:
    """Dropping any SQLite registry guard (UPDATE, DELETE, or duplicate-INSERT) fails closed without repair."""
    db_path = tmp_path / f"missing_guard_{trigger_index}.db"
    engine = create_engine_from_url(_sqlite_url(db_path))
    try:
        init_db(engine)
        trigger_name = list_resource_authority_trigger_names("assertion_resource_authority")[trigger_index]
        _execute_tx(engine, f"DROP TRIGGER {trigger_name}")

        with pytest.raises(SchemaCompatibilityError, match="immutability guards are incomplete"):
            verify_database_schema(engine)

        with engine.connect() as conn:
            remaining = conn.execute(
                text("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name = :name"),
                {"name": trigger_name},
            ).scalar_one()
            assert remaining == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("target", _REGISTRY_TARGETS, ids=lambda t: t.table_name)
@pytest.mark.parametrize(
    ("trigger_index", "weakened_template"),
    [
        (
            0,
            "CREATE TRIGGER {name} BEFORE UPDATE ON {table} WHEN 0 " "BEGIN SELECT RAISE(ABORT, 'noop'); END",
        ),
        (
            0,
            "CREATE TRIGGER {name} BEFORE UPDATE OF classified_by ON {table} "
            "BEGIN SELECT RAISE(ABORT, 'partial'); END",
        ),
        (
            1,
            "CREATE TRIGGER {name} BEFORE DELETE ON {table} WHEN 0 " "BEGIN SELECT RAISE(ABORT, 'noop'); END",
        ),
        (
            3,
            "CREATE TRIGGER {name} BEFORE INSERT ON {table} "
            "WHEN EXISTS (SELECT 1 FROM {table} WHERE {pk} = NEW.{pk}) AND 0 "
            "BEGIN SELECT RAISE(ABORT, 'noop'); END",
        ),
        (
            3,
            "CREATE TRIGGER {name} BEFORE INSERT ON {table} "
            "WHEN EXISTS (SELECT 1 FROM {table} WHERE {pk} = NEW.{pk}) "
            "BEGIN SELECT RAISE(ABORT, 'resource authority immutability: duplicate insert forbidden on {table}'); END",
        ),
    ],
    ids=[
        "conditional-update",
        "column-limited-update",
        "conditional-delete",
        "neutralized-insert",
        "nul-check-stripped-insert",
    ],
)
def test_weakened_sqlite_guards_rejected_readonly_and_restored_by_init(
    tmp_path: Path,
    target: _RegistryTarget,
    trigger_index: int,
    weakened_template: str,
) -> None:
    """Read-only verification rejects weakened SQLite guards without repair; init restores canonical guards."""
    engine = create_engine_from_url(_sqlite_url(tmp_path / "weakened.db"))
    try:
        init_db(engine)
        _seed_parents(engine)
        trigger_name = list_resource_authority_trigger_names(target.table_name)[trigger_index]
        weakened_sql = weakened_template.format(
            name=trigger_name,
            table=target.table_name,
            pk=target.pk_col,
        )
        _execute_tx(engine, f"DROP TRIGGER {trigger_name}")
        _execute_tx(engine, weakened_sql)

        with pytest.raises(SchemaCompatibilityError, match="immutability guards are incomplete"):
            verify_resource_authority_schema(engine)
        with pytest.raises(SchemaCompatibilityError, match="immutability guards are incomplete"):
            verify_database_schema(engine)

        # Read-only verification MUST NOT silently repair the weakened trigger.
        with engine.connect() as conn:
            stored_sql = conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = :name"),
                {"name": trigger_name},
            ).scalar_one()
            assert stored_sql == weakened_sql

        # Authorized SQLite initialization restores canonical guards before writes.
        ensure_resource_authority_schema(engine)
        verify_resource_authority_schema(engine)
        verify_database_schema(engine)

        # Prove restored guards actually block UPDATE, DELETE, and INSERT OR REPLACE.
        _execute_tx(
            engine,
            f"INSERT INTO {target.table_name} "
            f"({target.pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
            "VALUES (:rid, 'tenant_private', 'tenant-alpha', 'operator', 'src')",
            {"rid": target.parent_id},
        )
        for blocked_sql in (
            f"UPDATE {target.table_name} SET owner_tenant_id = 'tenant-beta' WHERE {target.pk_col} = :rid",
            f"DELETE FROM {target.table_name} WHERE {target.pk_col} = :rid",
            (
                f"INSERT OR REPLACE INTO {target.table_name} "
                f"({target.pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                "VALUES (:rid, 'shared', NULL, 'attacker', 'forged')"
            ),
        ):
            with pytest.raises((IntegrityError, OperationalError)):
                _execute_tx(engine, blocked_sql, {"rid": target.parent_id}, recursive_triggers="OFF")
        _seed_parents(engine, assertion_id="nul-check-a", evidence_id="nul-check-e")
        nul_parent_id = "nul-check-a" if target.table_name == "assertion_resource_authority" else "nul-check-e"
        with pytest.raises(IntegrityError, match="embedded NUL byte forbidden"):
            _execute_tx(
                engine,
                f"INSERT INTO {target.table_name} "
                f"({target.pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                "VALUES (:rid, 'shared', NULL, :actor, 'src')",
                {"rid": nul_parent_id, "actor": "a\x00" + "x" * 600},
            )
    finally:
        engine.dispose()


def test_missing_index_or_fk_restrict_fails_closed(tmp_path: Path) -> None:
    """Missing index, ON DELETE CASCADE, or ON UPDATE CASCADE fails closed in read-only verification."""
    engine = create_engine_from_url(_sqlite_url(tmp_path / "missing_index.db"))
    try:
        init_db(engine)
        _execute_tx(engine, "DROP INDEX ix_assertion_resource_authority_class_owner")
        with pytest.raises(SchemaCompatibilityError, match="ix_assertion_resource_authority_class_owner"):
            verify_resource_authority_schema(engine)
    finally:
        engine.dispose()

    for fk_clause in (
        "REFERENCES relationship_assertions(id) ON DELETE CASCADE",
        "REFERENCES relationship_assertions(id) ON DELETE RESTRICT ON UPDATE CASCADE",
    ):
        bad_fk_path = tmp_path / f"bad_fk_{abs(hash(fk_clause))}.db"
        _create_custom_sqlite_registry_db(bad_fk_path, _CustomRegistryDDL(assertion_fk_clause=fk_clause))
        bad_engine = configure_sqlite_engine(create_engine(_sqlite_url(bad_fk_path)))
        try:
            with pytest.raises(SchemaCompatibilityError, match="ON DELETE RESTRICT"):
                verify_resource_authority_schema(bad_engine)
        finally:
            bad_engine.dispose()


@pytest.mark.parametrize(
    ("ddl", "expected_error"),
    [
        (_CustomRegistryDDL(owner_col="owner_tenant_id VARCHAR(128)"), "type or length mismatch"),
        (_CustomRegistryDDL(owner_col="owner_tenant_id TEXT"), "type or length mismatch"),
        (
            _CustomRegistryDDL(resource_class_col="resource_class VARCHAR(32) NOT NULL DEFAULT 'shared'"),
            "must not define a default",
        ),
        (
            _CustomRegistryDDL(owner_col="owner_tenant_id VARCHAR(64) DEFAULT 'tenant-a'"),
            "must not define a default",
        ),
        (
            _CustomRegistryDDL(created_at_col="created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP"),
            "invalid type",
        ),
        (
            _CustomRegistryDDL(created_at_col="created_at DATETIME NOT NULL DEFAULT 'xCURRENT_TIMESTAMP'"),
            "missing server default",
        ),
    ],
    ids=[
        "wrong-length",
        "unbounded-text",
        "resource-class-default",
        "owner-default",
        "created-at-type",
        "created-at-substring-default",
    ],
)
def test_sqlite_column_type_length_and_default_drift_fails_closed(
    tmp_path: Path,
    ddl: _CustomRegistryDDL,
    expected_error: str,
) -> None:
    """SQLite verifier rejects declared type/length drift, unexpected defaults, and bogus created_at defaults."""
    bad_path = tmp_path / "col_drift.db"
    _create_custom_sqlite_registry_db(bad_path, ddl)
    bad_engine = configure_sqlite_engine(create_engine(_sqlite_url(bad_path)))
    try:
        with pytest.raises(SchemaCompatibilityError, match=expected_error):
            verify_resource_authority_schema(bad_engine)
    finally:
        bad_engine.dispose()


def test_ensure_resource_authority_schema_rejects_postgresql() -> None:
    """Imperative PostgreSQL registry schema mutation fails closed without connecting."""
    engine = create_engine("postgresql+psycopg2://operator@database.invalid/fardb")
    try:
        with pytest.raises(SchemaCompatibilityError, match="profile-scoped Supabase ledger"):
            ensure_resource_authority_schema(engine)
    finally:
        engine.dispose()
