"""Rehearse the inactive tenant identity foundation in disposable SQLite storage.

No production database connection or authority activation is provided.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from sqlalchemy import create_engine, event

from src.data.tenant_identity_authority import (
    Checkpoint,
    insert_transition,
    new_principal_id,
    new_tenant_id,
    read_custody_head,
    state_digest,
    verify_current_state,
    verify_transition,
)
from src.data.tenant_identity_schema import install_sqlite_tenant_identity


def _run_openssl(executable: Path, arguments: list[str]) -> None:
    """Run the trusted local executable with fixed, shell-free rehearsal arguments."""
    subprocess.run(  # nosec B603 - absolute executable and locally generated paths
        [str(executable), *arguments], check=True, capture_output=True, timeout=15
    )


def _sync_directory(directory: Path) -> None:
    """Persist journal directory entries before proceeding."""
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _record(path: Path, content: bytes) -> None:
    """Create an exclusive, durable custody record in the disposable journal."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as record:
        record.write(content)
        record.flush()
        os.fsync(record.fileno())
    _sync_directory(path.parent)


def rehearse_sqlite() -> None:
    """Exercise explicit upgrade, signed checkpoints and lifecycle transitions."""
    executable = shutil.which("openssl")
    if executable is None:
        raise RuntimeError("OpenSSL is required for the disposable custody rehearsal")
    openssl = Path(executable).resolve()
    with tempfile.TemporaryDirectory(prefix="fardb-tenant-rehearsal-") as directory:
        root = Path(directory)
        path, journal = root / "scratch.db", root / "custody"
        journal.mkdir(mode=0o700)
        private, public = root / "private.pem", root / "public.pem"
        _run_openssl(openssl, ["genpkey", "-algorithm", "ED25519", "-out", str(private)])
        private.chmod(0o600)
        _run_openssl(openssl, ["pkey", "-in", str(private), "-pubout", "-out", str(public)])
        with sqlite3.connect(path) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "CREATE TABLE user_credentials "
                "(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, "
                "hashed_password TEXT NOT NULL, disabled INTEGER NOT NULL DEFAULT 0)"
            )
            connection.execute("INSERT INTO user_credentials VALUES (1, 'synthetic', 'synthetic-hash', 0)")
            install_sqlite_tenant_identity(connection)
        engine = create_engine(f"sqlite:///{path}")

        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys = ON")

        def checkpoint_state() -> str:
            with engine.begin() as connection:
                connection.exec_driver_sql("BEGIN")
                return state_digest(connection)

        def publish(checkpoint: Checkpoint, previous: Checkpoint | None) -> bytes:
            if previous is not None:
                verify_transition(previous, checkpoint)
            message, signature = root / "message", root / "signature"
            message.write_bytes(checkpoint.bytes())
            _run_openssl(
                openssl,
                ["pkeyutl", "-sign", "-inkey", str(private), "-rawin", "-in", str(message), "-out", str(signature)],
            )
            signed = signature.read_bytes()
            _record(journal / f"{checkpoint.sequence:020d}.signature", signed)
            _record(journal / f"{checkpoint.sequence:020d}.checkpoint", checkpoint.bytes())
            return signed

        def latest():
            return read_custody_head(journal, public, openssl)

        try:
            current = Checkpoint("synthetic-rehearsal", 1, "0" * 64, checkpoint_state())
            signed = publish(current, None)
            tenant, principal, grant = new_tenant_id(), new_principal_id(), new_principal_id()
            transitions = [
                ("tenant_identity_registry", {"tenant_id": tenant, "registration_ref": "synthetic"}),
                (
                    "tenant_identity_principals",
                    {
                        "principal_id": principal,
                        "account_id": 1,
                        "credential_fingerprint": None,
                        "registration_ref": "synthetic",
                    },
                ),
                (
                    "tenant_membership_grants",
                    {"grant_id": grant, "tenant_id": tenant, "principal_id": principal, "grant_ref": "synthetic"},
                ),
                ("tenant_membership_revocations", {"grant_id": grant, "revocation_ref": "synthetic"}),
                ("tenant_identity_retirements", {"tenant_id": tenant, "retirement_ref": "synthetic"}),
            ]
            for table, values in transitions:
                with engine.begin() as connection:
                    connection.exec_driver_sql("BEGIN")
                    verify_current_state(
                        connection, current, signed, public_key=public, openssl=openssl, read_latest=latest
                    )
                # A failed transition leaves PENDING in place for independent reconciliation.
                _record(journal / "PENDING", b"synthetic maintenance window")
                with engine.begin() as connection:
                    insert_transition(connection, str(table), dict(values))  # type: ignore[arg-type]
                following = Checkpoint(current.deployment, current.sequence + 1, current.digest, checkpoint_state())
                signed = publish(following, current)
                current = following
                (journal / "PENDING").unlink()
                _sync_directory(journal)
            with engine.begin() as connection:
                connection.exec_driver_sql("BEGIN")
                verify_current_state(
                    connection, current, signed, public_key=public, openssl=openssl, read_latest=latest
                )
        finally:
            engine.dispose()


def main() -> int:
    """Run only the explicitly requested disposable rehearsal."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable-rehearsal", action="store_true", required=True)
    parser.parse_args()
    rehearse_sqlite()
    print("Disposable tenant identity rehearsal completed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
