"""Explicit SQLite installation for the inactive tenant identity foundation."""

import sqlite3

from sqlalchemy.dialects import sqlite
from sqlalchemy.schema import CreateTable

from .tenant_identity_db_models import TENANT_IDENTITY_TABLES, metadata


def install_sqlite_tenant_identity(connection: sqlite3.Connection) -> None:
    """Install on an explicitly opened transaction with foreign keys enabled."""
    if not connection.in_transaction or connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("an active transaction with foreign keys enabled is required")
    for name in TENANT_IDENTITY_TABLES:
        statement = str(CreateTable(metadata.tables[name]).compile(dialect=sqlite.dialect()))
        connection.execute(statement)
    unique_columns = {
        "tenant_identity_registry": ("tenant_id", "registration_ref"),
        "tenant_identity_retirements": ("tenant_id",),
        "tenant_identity_principals": ("principal_id", "account_id", "credential_fingerprint"),
        "tenant_membership_grants": ("grant_id",),
        "tenant_membership_revocations": ("grant_id",),
    }
    for name, columns in unique_columns.items():
        # REPLACE can bypass DELETE triggers when recursive_triggers is disabled.
        conflicts = " OR ".join(f"{column} = NEW.{column}" for column in columns)
        connection.execute(
            f"CREATE TRIGGER {name}_no_replace BEFORE INSERT ON {name} "
            f"WHEN EXISTS (SELECT 1 FROM {name} WHERE {conflicts}) "
            "BEGIN SELECT RAISE(ABORT, 'tenant identity ledger is immutable'); END"
        )
    for name in TENANT_IDENTITY_TABLES:
        for operation in ("UPDATE", "DELETE"):
            connection.execute(
                f"CREATE TRIGGER {name}_{operation.lower()} BEFORE {operation} ON {name} "
                "BEGIN SELECT RAISE(ABORT, 'tenant identity ledger is immutable'); END"
            )
    connection.execute("""CREATE TRIGGER tenant_grant_admission BEFORE INSERT ON tenant_membership_grants
        BEGIN
          SELECT RAISE(ABORT, 'tenant is retired') WHERE EXISTS
            (SELECT 1 FROM tenant_identity_retirements WHERE tenant_id = NEW.tenant_id);
          SELECT RAISE(ABORT, 'active membership already exists') WHERE EXISTS
            (SELECT 1 FROM tenant_membership_grants g
             LEFT JOIN tenant_membership_revocations r ON r.grant_id = g.grant_id
             WHERE g.tenant_id = NEW.tenant_id AND g.principal_id = NEW.principal_id AND r.grant_id IS NULL);
        END""")
    connection.execute("""CREATE TRIGGER tenant_bound_account_update BEFORE UPDATE ON user_credentials
        WHEN (NEW.id IS NOT OLD.id OR NEW.username IS NOT OLD.username)
          AND EXISTS (SELECT 1 FROM tenant_identity_principals WHERE account_id = OLD.id)
        BEGIN SELECT RAISE(ABORT, 'registered account identity is immutable'); END""")
    connection.execute("""CREATE TRIGGER tenant_bound_account_replace BEFORE INSERT ON user_credentials
        WHEN EXISTS (SELECT 1 FROM tenant_identity_principals p JOIN user_credentials u ON u.id = p.account_id
                     WHERE u.id = NEW.id OR u.username = NEW.username)
        BEGIN SELECT RAISE(ABORT, 'registered account identity is immutable'); END""")
    connection.execute("""CREATE TRIGGER tenant_bound_account_delete BEFORE DELETE ON user_credentials
        WHEN EXISTS (SELECT 1 FROM tenant_identity_principals WHERE account_id = OLD.id)
        BEGIN SELECT RAISE(ABORT, 'registered account identity is immutable'); END""")
