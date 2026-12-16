"""SQLite and schema-verifier qualification tests for Stage C2 resource authority registries."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, OperationalError

from src.data.database import (
    SchemaCompatibilityError,
    configure_sqlite_engine,
    create_engine_from_url,
    create_session_factory,
    init_db,
    verify_database_schema,
)
from src.data.db_models import Base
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


def _sqlite_url(path: Path) -> str:
    """Build a local file SQLite URL."""
    return f"sqlite:///{path}"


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
    finally:
        engine.dispose()

    # Restart with PRAGMA query_only=ON to prove verification performs zero repairs or writes.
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


def test_pre_c2_nonempty_sqlite_upgrade_preserves_legacy_data_without_backfill(tmp_path: Path) -> None:
    """Upgrading a nonempty pre-C2 SQLite file adds empty registries and never auto-classifies legacy rows."""
    db_path = tmp_path / "legacy_pre_c2.db"
    engine = create_engine_from_url(_sqlite_url(db_path))
    try:
        init_db(engine)
        _seed_parents(engine, assertion_id="legacy-assertion-1", evidence_id="legacy-evidence-1")
        # Simulate pre-C2 file by dropping only the two new registry tables (and their triggers).
        with engine.begin() as conn:
            for table_name in RESOURCE_AUTHORITY_TABLE_NAMES:
                conn.execute(text(f"DROP TABLE {table_name}"))
        with pytest.raises(SchemaCompatibilityError, match="missing required tables"):
            verify_database_schema(engine)
    finally:
        engine.dispose()

    upgraded = create_engine_from_url(_sqlite_url(db_path))
    try:
        init_db(upgraded)
        verify_database_schema(upgraded)
        with upgraded.connect() as conn:
            assertion_count = conn.execute(text("SELECT COUNT(*) FROM relationship_assertions")).scalar_one()
            evidence_count = conn.execute(text("SELECT COUNT(*) FROM relationship_evidence")).scalar_one()
            assertion_auth_count = conn.execute(text("SELECT COUNT(*) FROM assertion_resource_authority")).scalar_one()
            evidence_auth_count = conn.execute(text("SELECT COUNT(*) FROM evidence_resource_authority")).scalar_one()
            assert assertion_count == 1
            assert evidence_count == 1
            # Existing legacy parents MUST remain unbound (row absence = unresolved).
            assert assertion_auth_count == 0
            assert evidence_auth_count == 0
    finally:
        upgraded.dispose()


@pytest.mark.parametrize(
    ("table_name", "pk_col", "parent_id"),
    [
        ("assertion_resource_authority", "assertion_id", "assertion-1"),
        ("evidence_resource_authority", "evidence_id", "evidence-1"),
    ],
)
@pytest.mark.parametrize(
    ("resource_class", "owner_tenant_id"),
    [
        ("shared", None),
        ("tenant_private", "a"),
        ("tenant_private", "0-tenant_1"),
        ("tenant_private", "t" * 64),
    ],
)
def test_valid_shared_and_private_bindings_commit_with_server_timestamp(
    tmp_path: Path,
    table_name: str,
    pk_col: str,
    parent_id: str,
    resource_class: str,
    owner_tenant_id: str | None,
) -> None:
    """Valid shared and canonical tenant_private rows insert cleanly and receive server timestamps."""
    engine = create_engine_from_url(_sqlite_url(tmp_path / "valid.db"))
    try:
        init_db(engine)
        _seed_parents(engine)
        with engine.begin() as conn:
            conn.execute(
                text(
                    f"INSERT INTO {table_name} "
                    f"({pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                    "VALUES (:rid, :rclass, :owner, :actor, :source)"
                ),
                {
                    "rid": parent_id,
                    "rclass": resource_class,
                    "owner": owner_tenant_id,
                    "actor": "platform-operator",
                    "source": "ratification:C1-D01",
                },
            )
            row = conn.execute(
                text(
                    f"SELECT {pk_col}, resource_class, owner_tenant_id, created_at, classified_by, "
                    f"classification_source FROM {table_name} WHERE {pk_col} = :rid"
                ),
                {"rid": parent_id},
            ).one()
            assert row[0] == parent_id
            assert row[1] == resource_class
            assert row[2] == owner_tenant_id
            assert row[3] is not None
            assert row[4] == "platform-operator"
            assert row[5] == "ratification:C1-D01"
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("table_name", "pk_col", "parent_id"),
    [
        ("assertion_resource_authority", "assertion_id", "assertion-1"),
        ("evidence_resource_authority", "evidence_id", "evidence-1"),
    ],
)
@pytest.mark.parametrize(
    ("resource_class", "owner_tenant_id", "classified_by", "classification_source"),
    [
        ("shared", "tenant-alpha", "operator", "src"),
        ("shared", "", "operator", "src"),
        ("tenant_private", None, "operator", "src"),
        ("tenant_private", "", "operator", "src"),
        ("tenant_private", "-tenant", "operator", "src"),
        ("tenant_private", "_tenant", "operator", "src"),
        ("tenant_private", "Tenant-Alpha", "operator", "src"),
        ("tenant_private", "tenant alpha", "operator", "src"),
        ("tenant_private", " tenant-alpha", "operator", "src"),
        ("tenant_private", "café", "operator", "src"),
        ("tenant_private", "a" * 65, "operator", "src"),
        ("public", None, "operator", "src"),
        ("unresolved", None, "operator", "src"),
        ("shared", None, "", "src"),
        ("shared", None, "   ", "src"),
        ("shared", None, " operator", "src"),
        ("shared", None, "operator ", "src"),
        ("shared", None, "x" * 129, "src"),
        ("shared", None, "operator", ""),
        ("shared", None, "operator", "   "),
        ("shared", None, "operator", " src"),
        ("shared", None, "operator", "src "),
        ("shared", None, "operator", "s" * 513),
    ],
)
def test_invalid_registry_rows_rejected_by_check_constraints(
    tmp_path: Path,
    table_name: str,
    pk_col: str,
    parent_id: str,
    resource_class: str,
    owner_tenant_id: str | None,
    classified_by: str,
    classification_source: str,
) -> None:
    """CHECK constraints reject invalid class/owner combinations, untrimmed metadata, and overlength strings."""
    engine = create_engine_from_url(_sqlite_url(tmp_path / "invalid.db"))
    try:
        init_db(engine)
        _seed_parents(engine)
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        f"INSERT INTO {table_name} "
                        f"({pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                        "VALUES (:rid, :rclass, :owner, :actor, :source)"
                    ),
                    {
                        "rid": parent_id,
                        "rclass": resource_class,
                        "owner": owner_tenant_id,
                        "actor": classified_by,
                        "source": classification_source,
                    },
                )
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("table_name", "pk_col"),
    [
        ("assertion_resource_authority", "assertion_id"),
        ("evidence_resource_authority", "evidence_id"),
    ],
)
def test_missing_parent_fk_rejected(tmp_path: Path, table_name: str, pk_col: str) -> None:
    """Inserting a registry row for a nonexistent GRAC parent fails FK integrity."""
    engine = create_engine_from_url(_sqlite_url(tmp_path / "missing_fk.db"))
    try:
        init_db(engine)
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        f"INSERT INTO {table_name} "
                        f"({pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                        "VALUES ('missing-id', 'shared', NULL, 'operator', 'src')"
                    )
                )
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("table_name", "pk_col", "parent_id"),
    [
        ("assertion_resource_authority", "assertion_id", "assertion-1"),
        ("evidence_resource_authority", "evidence_id", "evidence-1"),
    ],
)
@pytest.mark.parametrize("recursive_triggers", ["OFF", "ON"])
def test_sqlite_immutability_and_duplicate_insert_replace_guards(
    tmp_path: Path,
    table_name: str,
    pk_col: str,
    parent_id: str,
    recursive_triggers: str,
) -> None:
    """UPDATE, DELETE, duplicate INSERT, REPLACE, INSERT OR REPLACE, and ON CONFLICT DO UPDATE are all denied."""
    engine = create_engine_from_url(_sqlite_url(tmp_path / f"imm_{recursive_triggers}.db"))
    try:
        init_db(engine)
        _seed_parents(engine)
        with engine.begin() as conn:
            conn.execute(text(f"PRAGMA recursive_triggers = {recursive_triggers}"))
            conn.execute(
                text(
                    f"INSERT INTO {table_name} "
                    f"({pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                    "VALUES (:rid, 'tenant_private', 'tenant-alpha', 'operator-a', 'origin-a')"
                ),
                {"rid": parent_id},
            )

        mutation_statements = [
            f"UPDATE {table_name} SET owner_tenant_id = 'tenant-beta' WHERE {pk_col} = :rid",
            f"DELETE FROM {table_name} WHERE {pk_col} = :rid",
            (
                f"INSERT INTO {table_name} "
                f"({pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                "VALUES (:rid, 'shared', NULL, 'attacker', 'forged')"
            ),
            (
                f"INSERT OR REPLACE INTO {table_name} "
                f"({pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                "VALUES (:rid, 'shared', NULL, 'attacker', 'forged')"
            ),
            (
                f"REPLACE INTO {table_name} "
                f"({pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                "VALUES (:rid, 'shared', NULL, 'attacker', 'forged')"
            ),
            (
                f"INSERT INTO {table_name} "
                f"({pk_col}, resource_class, owner_tenant_id, classified_by, classification_source) "
                "VALUES (:rid, 'shared', NULL, 'attacker', 'forged') "
                f"ON CONFLICT({pk_col}) DO UPDATE SET resource_class = 'shared', owner_tenant_id = NULL"
            ),
        ]
        for stmt in mutation_statements:
            with pytest.raises((IntegrityError, OperationalError)):
                with engine.begin() as conn:
                    conn.execute(text(f"PRAGMA recursive_triggers = {recursive_triggers}"))
                    conn.execute(text(stmt), {"rid": parent_id})

        with engine.connect() as conn:
            row = conn.execute(
                text(
                    f"SELECT resource_class, owner_tenant_id, classified_by, classification_source "
                    f"FROM {table_name} WHERE {pk_col} = :rid"
                ),
                {"rid": parent_id},
            ).one()
            assert row == ("tenant_private", "tenant-alpha", "operator-a", "origin-a")
    finally:
        engine.dispose()


def test_parent_and_binding_rollback_leaves_no_partial_row(tmp_path: Path) -> None:
    """Rolling back a transaction that creates parent + authority binding persists neither row."""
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

        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM relationship_assertions")).scalar_one() == 0
            assert conn.execute(text("SELECT COUNT(*) FROM assertion_resource_authority")).scalar_one() == 0
            assert (
                Base.metadata.tables["evidence_resource_authority"].name == EvidenceResourceAuthorityORM.__tablename__
            )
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
        with engine.begin() as conn:
            conn.execute(text(f"DROP TRIGGER {trigger_name}"))

        with pytest.raises(SchemaCompatibilityError, match="immutability guards are incomplete"):
            verify_database_schema(engine)

        # Confirm read-only verification did not repair or recreate the dropped trigger.
        with engine.connect() as conn:
            remaining = conn.execute(
                text("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name = :name"),
                {"name": trigger_name},
            ).scalar_one()
            assert remaining == 0
    finally:
        engine.dispose()


def test_misbound_insert_guard_fails_closed(tmp_path: Path) -> None:
    """A weakened BEFORE INSERT trigger that omits the duplicate-PK check fails verification."""
    db_path = tmp_path / "misbound_insert.db"
    engine = create_engine_from_url(_sqlite_url(db_path))
    try:
        init_db(engine)
        insert_trigger = list_resource_authority_trigger_names("evidence_resource_authority")[3]
        with engine.begin() as conn:
            conn.execute(text(f"DROP TRIGGER {insert_trigger}"))
            conn.execute(
                text(
                    f"CREATE TRIGGER {insert_trigger} BEFORE INSERT ON evidence_resource_authority "
                    "WHEN 0 BEGIN SELECT RAISE(ABORT, 'noop'); END"
                )
            )
        with pytest.raises(SchemaCompatibilityError, match="immutability guards are incomplete"):
            verify_resource_authority_schema(engine)
    finally:
        engine.dispose()


def test_missing_index_or_fk_restrict_fails_closed(tmp_path: Path) -> None:
    """Missing index or FK without ON DELETE RESTRICT fails closed in read-only verification."""
    db_path = tmp_path / "missing_index.db"
    engine = create_engine_from_url(_sqlite_url(db_path))
    try:
        init_db(engine)
        with engine.begin() as conn:
            conn.execute(text("DROP INDEX ix_assertion_resource_authority_class_owner"))
        with pytest.raises(SchemaCompatibilityError, match="ix_assertion_resource_authority_class_owner"):
            verify_resource_authority_schema(engine)
    finally:
        engine.dispose()

    bad_fk_path = tmp_path / "bad_fk.db"
    with sqlite3.connect(bad_fk_path) as raw_conn:
        raw_conn.execute("""
            CREATE TABLE relationship_assertions (
                id VARCHAR(36) PRIMARY KEY
            )
            """)
        raw_conn.execute("""
            CREATE TABLE relationship_evidence (
                id VARCHAR(36) PRIMARY KEY
            )
            """)
        raw_conn.execute("""
            CREATE TABLE assertion_resource_authority (
                assertion_id VARCHAR(36) PRIMARY KEY NOT NULL REFERENCES relationship_assertions(id) ON DELETE CASCADE,
                resource_class VARCHAR(32) NOT NULL,
                owner_tenant_id VARCHAR(64),
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                classified_by VARCHAR(128) NOT NULL,
                classification_source VARCHAR(512) NOT NULL
            )
            """)
        raw_conn.execute("""
            CREATE TABLE evidence_resource_authority (
                evidence_id VARCHAR(36) PRIMARY KEY NOT NULL REFERENCES relationship_evidence(id) ON DELETE RESTRICT,
                resource_class VARCHAR(32) NOT NULL,
                owner_tenant_id VARCHAR(64),
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                classified_by VARCHAR(128) NOT NULL,
                classification_source VARCHAR(512) NOT NULL
            )
            """)
    bad_engine = configure_sqlite_engine(create_engine(_sqlite_url(bad_fk_path)))
    try:
        with pytest.raises(SchemaCompatibilityError, match="ON DELETE RESTRICT"):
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
