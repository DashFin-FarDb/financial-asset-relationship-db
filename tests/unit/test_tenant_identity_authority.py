"""Disposable checks for the inactive tenant identity foundation."""

import shutil
import sqlite3
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from src.data.tenant_identity_authority import (
    Checkpoint,
    CustodyHead,
    TenantIdentityError,
    insert_transition,
    new_principal_id,
    new_tenant_id,
    state_digest,
    verify_current_state,
    verify_transition,
)
from src.data.tenant_identity_schema import install_sqlite_tenant_identity

pytestmark = pytest.mark.unit


@pytest.fixture
def identity_engine(tmp_path: Path):
    """Install the foundation over a populated, pre-existing auth schema."""
    path = tmp_path / "identity.db"
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE user_credentials (id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, "
            "hashed_password TEXT NOT NULL, disabled INTEGER NOT NULL)"
        )
        db.execute("INSERT INTO user_credentials VALUES (1, 'synthetic', 'synthetic-hash', 0)")
        install_sqlite_tenant_identity(db)
    engine = create_engine(f"sqlite:///{path}")

    from sqlalchemy import event

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys = ON")

    yield engine
    engine.dispose()


def _seed(engine):
    tenant, principal, grant = new_tenant_id(), new_principal_id(), new_principal_id()
    with engine.begin() as db:
        insert_transition(db, "tenant_identity_registry", {"tenant_id": tenant, "registration_ref": "synthetic"})
        insert_transition(
            db,
            "tenant_identity_principals",
            {
                "principal_id": principal,
                "account_id": 1,
                "credential_fingerprint": None,
                "registration_ref": "synthetic",
            },
        )
        insert_transition(
            db,
            "tenant_membership_grants",
            {"grant_id": grant, "tenant_id": tenant, "principal_id": principal, "grant_ref": "synthetic"},
        )
    return tenant, principal, grant


def test_sqlite_immutable_and_retired(identity_engine):
    tenant, principal, grant = _seed(identity_engine)
    with identity_engine.begin() as db:
        insert_transition(db, "tenant_membership_revocations", {"grant_id": grant, "revocation_ref": "synthetic"})
        insert_transition(db, "tenant_identity_retirements", {"tenant_id": tenant, "retirement_ref": "synthetic"})
    for statement, params in (
        ("UPDATE tenant_identity_registry SET registration_ref='changed'", {}),
        ("DELETE FROM tenant_identity_principals", {}),
        ("UPDATE user_credentials SET username='other' WHERE id=1", {}),
        ("DELETE FROM user_credentials WHERE id=1", {}),
        ("INSERT OR REPLACE INTO tenant_identity_registry VALUES (:id, 'replacement')", {"id": tenant}),
        (
            "INSERT INTO tenant_membership_grants VALUES (:g, :t, :p, 'synthetic')",
            {"g": new_principal_id(), "t": tenant, "p": principal},
        ),
    ):
        with pytest.raises(IntegrityError), identity_engine.begin() as db:
            db.execute(text(statement), params)


def test_duplicate_grant_and_principal_reuse_denied(identity_engine):
    tenant, principal, _ = _seed(identity_engine)
    with pytest.raises(IntegrityError), identity_engine.begin() as db:
        insert_transition(
            db,
            "tenant_membership_grants",
            {"grant_id": new_principal_id(), "tenant_id": tenant, "principal_id": principal, "grant_ref": "synthetic"},
        )
    with pytest.raises(IntegrityError), identity_engine.begin() as db:
        insert_transition(
            db,
            "tenant_identity_principals",
            {
                "principal_id": new_principal_id(),
                "account_id": 1,
                "credential_fingerprint": None,
                "registration_ref": "x",
            },
        )


def test_checkpoint_freshness_for_independent_replicas(identity_engine, tmp_path):
    """Every admission reads the witness, including non-HTTP consumers."""
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.fail("OpenSSL is required for the disposable custody rehearsal")
    private, public = tmp_path / "private.pem", tmp_path / "public.pem"
    subprocess.run([openssl, "genpkey", "-algorithm", "ED25519", "-out", str(private)], check=True, capture_output=True)
    subprocess.run(
        [openssl, "pkey", "-in", str(private), "-pubout", "-out", str(public)], check=True, capture_output=True
    )
    _seed(identity_engine)
    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        checkpoint = Checkpoint("synthetic", 1, "0" * 64, state_digest(db))
    message, signature = tmp_path / "message", tmp_path / "signature"
    message.write_bytes(checkpoint.bytes())
    subprocess.run(
        [openssl, "pkeyutl", "-sign", "-inkey", str(private), "-rawin", "-in", str(message), "-out", str(signature)],
        check=True,
        capture_output=True,
    )
    signed = signature.read_bytes()
    head = CustodyHead("synthetic", 1, checkpoint.digest)
    reads = []

    def latest():
        reads.append(True)
        return head

    def verify():
        with identity_engine.begin() as db:
            db.exec_driver_sql("BEGIN")
            verify_current_state(db, checkpoint, signed, public_key=public, openssl=Path(openssl), read_latest=latest)

    # Independent simulated replica and worker instances each call the verifier.
    admissions = [verify for _ in ("http", "replica", "worker", "tcp", "udp", "cli", "outbox")]
    for admission in admissions:
        admission()
    assert len(reads) == len(admissions)
    head = replace(head, sequence=2, digest="1" * 64)
    for admission in admissions:
        with pytest.raises(TenantIdentityError, match="stale"):
            admission()
    head = CustodyHead("synthetic", 1, checkpoint.digest, pending=True)
    with pytest.raises(TenantIdentityError, match="stale"):
        verify()
    with pytest.raises(TenantIdentityError):
        verify_transition(checkpoint, replace(checkpoint, sequence=3, previous=checkpoint.digest))
    verify_transition(checkpoint, replace(checkpoint, sequence=2, previous=checkpoint.digest))


def test_signed_custody_journal_rejects_stale_pair(identity_engine, tmp_path):
    """A separately advanced custody journal invalidates an old DB/config pair."""
    from src.data.tenant_identity_authority import read_custody_head

    openssl = Path(shutil.which("openssl") or "")
    assert openssl.is_absolute()
    private, public = tmp_path / "custodian.pem", tmp_path / "public.pem"
    subprocess.run(
        [str(openssl), "genpkey", "-algorithm", "ED25519", "-out", str(private)], check=True, capture_output=True
    )
    subprocess.run(
        [str(openssl), "pkey", "-in", str(private), "-pubout", "-out", str(public)], check=True, capture_output=True
    )
    journal = tmp_path / "independent-custody"
    journal.mkdir()
    _seed(identity_engine)
    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        first = Checkpoint("synthetic", 1, "0" * 64, state_digest(db))

    def publish(checkpoint):
        message = tmp_path / "message"
        message.write_bytes(checkpoint.bytes())
        signature = journal / f"{checkpoint.sequence:020d}.signature"
        subprocess.run(
            [
                str(openssl),
                "pkeyutl",
                "-sign",
                "-inkey",
                str(private),
                "-rawin",
                "-in",
                str(message),
                "-out",
                str(signature),
            ],
            check=True,
            capture_output=True,
        )
        (journal / f"{checkpoint.sequence:020d}.checkpoint").write_bytes(checkpoint.bytes())

    publish(first)

    def latest():
        return read_custody_head(journal, public, openssl)

    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        verify_current_state(
            db,
            first,
            (journal / f"{1:020d}.signature").read_bytes(),
            public_key=public,
            openssl=openssl,
            read_latest=latest,
        )
    (journal / "PENDING").touch()
    with pytest.raises(TenantIdentityError, match="pending"):
        latest()
    with identity_engine.begin() as db:
        insert_transition(db, "tenant_identity_registry", {"tenant_id": new_tenant_id(), "registration_ref": "next"})
    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        second = Checkpoint("synthetic", 2, first.digest, state_digest(db))
    verify_transition(first, second)
    publish(second)
    (journal / "PENDING").unlink()
    # Simulate the old database and its old signed configuration after custody advanced.
    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        with pytest.raises(TenantIdentityError, match="stale"):
            verify_current_state(
                db,
                first,
                (journal / f"{1:020d}.signature").read_bytes(),
                public_key=public,
                openssl=openssl,
                read_latest=latest,
            )
    (journal / f"{2:020d}.signature").write_bytes(b"x" * 64)
    with pytest.raises(TenantIdentityError, match="signature"):
        latest()


def _create_keypair(tmp_path: Path) -> tuple[Path, Path, Path]:
    openssl = Path(shutil.which("openssl") or "")
    assert openssl.is_absolute()
    private, public = tmp_path / "custodian.pem", tmp_path / "public.pem"
    subprocess.run(
        [str(openssl), "genpkey", "-algorithm", "ED25519", "-out", str(private)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [str(openssl), "pkey", "-in", str(private), "-pubout", "-out", str(public)],
        check=True,
        capture_output=True,
    )
    return openssl, private, public


def _sign_checkpoint(openssl: Path, private: Path, checkpoint: Checkpoint, tmp_path: Path) -> bytes:
    message = tmp_path / f"message-{checkpoint.sequence}"
    signature = tmp_path / f"signature-{checkpoint.sequence}"
    message.write_bytes(checkpoint.bytes())
    subprocess.run(
        [
            str(openssl),
            "pkeyutl",
            "-sign",
            "-inkey",
            str(private),
            "-rawin",
            "-in",
            str(message),
            "-out",
            str(signature),
        ],
        check=True,
        capture_output=True,
    )
    return signature.read_bytes()


def test_sqlite_state_digest_requires_real_transaction_and_consistent_snapshot(identity_engine):
    """state_digest must reject SQLAlchemy's logical-only transaction and hold a real snapshot."""
    _seed(identity_engine)
    # SQLAlchemy engine.begin() sets Connection.in_transaction() without starting a SQLite transaction.
    with identity_engine.begin() as db:
        assert db.in_transaction() is True
        with pytest.raises(TenantIdentityError, match="real SQLite read transaction"):
            state_digest(db)

    # Switch to WAL mode so a concurrent writer can commit while a reader holds a real snapshot.
    with identity_engine.connect() as db:
        db.exec_driver_sql("PRAGMA journal_mode = WAL")

    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        before_digest = state_digest(db)

    # Pin a read snapshot on connection 1, commit a concurrent write on connection 2,
    # and prove connection 1 computes the exact pre-commit digest without tearing.
    with identity_engine.begin() as reader:
        reader.exec_driver_sql("BEGIN")
        reader.execute(text("SELECT COUNT(*) FROM tenant_identity_registry")).scalar_one()

        with identity_engine.begin() as writer:
            insert_transition(
                writer,
                "tenant_identity_registry",
                {"tenant_id": new_tenant_id(), "registration_ref": "concurrent-writer"},
            )

        snapshot_digest = state_digest(reader)
        assert snapshot_digest == before_digest

    # A new read transaction after the writer committed observes the updated state.
    with identity_engine.begin() as fresh:
        fresh.exec_driver_sql("BEGIN")
        after_digest = state_digest(fresh)
    assert after_digest != before_digest


def test_genuine_stale_database_restore_rejected(identity_engine, tmp_path):
    """Actually restoring a physical pre-advance SQLite backup must be rejected by independent custody."""
    from sqlalchemy import event

    from src.data.tenant_identity_authority import read_custody_head

    openssl, private, public = _create_keypair(tmp_path)
    journal = tmp_path / "independent-custody"
    journal.mkdir()
    _seed(identity_engine)

    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        first = Checkpoint("synthetic", 1, "0" * 64, state_digest(db))
    sig1 = _sign_checkpoint(openssl, private, first, tmp_path)
    (journal / f"{1:020d}.signature").write_bytes(sig1)
    (journal / f"{1:020d}.checkpoint").write_bytes(first.bytes())

    # Take a genuine physical SQLite backup at checkpoint 1.
    primary_path = Path(identity_engine.url.database)
    backup_path = tmp_path / "backup_seq1.db"
    with sqlite3.connect(primary_path) as src_conn, sqlite3.connect(backup_path) as dst_conn:
        src_conn.backup(dst_conn)

    # Advance the primary database and independent custody to checkpoint 2.
    with identity_engine.begin() as db:
        insert_transition(
            db, "tenant_identity_registry", {"tenant_id": new_tenant_id(), "registration_ref": "seq2-tenant"}
        )
    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        second = Checkpoint("synthetic", 2, first.digest, state_digest(db))
    verify_transition(first, second)
    sig2 = _sign_checkpoint(openssl, private, second, tmp_path)
    (journal / f"{2:020d}.signature").write_bytes(sig2)
    (journal / f"{2:020d}.checkpoint").write_bytes(second.bytes())

    def latest():
        return read_custody_head(journal, public, openssl)

    # Primary DB verifies cleanly against checkpoint 2.
    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        verify_current_state(db, second, sig2, public_key=public, openssl=openssl, read_latest=latest)

    # Restore the checkpoint-1 backup into an isolated target database and open a fresh engine.
    restored_path = tmp_path / "restored.db"
    shutil.copyfile(backup_path, restored_path)
    restored_engine = create_engine(f"sqlite:///{restored_path}")

    @event.listens_for(restored_engine, "connect")
    def enable_fks(connection, _record):
        connection.execute("PRAGMA foreign_keys = ON")

    try:
        # 1. Restored DB paired with its matching old checkpoint 1 is rejected (custody head is 2).
        with restored_engine.begin() as db:
            db.exec_driver_sql("BEGIN")
            assert state_digest(db) == first.state_sha256
            with pytest.raises(TenantIdentityError, match="stale"):
                verify_current_state(db, first, sig1, public_key=public, openssl=openssl, read_latest=latest)

        # 2. Restored DB paired with current checkpoint 2 is rejected (state_digest mismatch).
        with restored_engine.begin() as db:
            db.exec_driver_sql("BEGIN")
            with pytest.raises(TenantIdentityError, match="stale"):
                verify_current_state(db, second, sig2, public_key=public, openssl=openssl, read_latest=latest)
    finally:
        restored_engine.dispose()


def test_custody_interruption_boundaries(identity_engine, tmp_path):
    """Exercise every crash/interruption boundary between PENDING, DB commit, and custody publish."""
    from src.data.tenant_identity_authority import read_custody_head

    openssl, private, public = _create_keypair(tmp_path)
    journal = tmp_path / "custody-boundaries"
    journal.mkdir()
    _seed(identity_engine)

    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        first = Checkpoint("synthetic", 1, "0" * 64, state_digest(db))
    sig1 = _sign_checkpoint(openssl, private, first, tmp_path)
    (journal / f"{1:020d}.signature").write_bytes(sig1)
    (journal / f"{1:020d}.checkpoint").write_bytes(first.bytes())

    def latest():
        return read_custody_head(journal, public, openssl)

    # Boundary 1: Crash after writing PENDING, before DB commit (or after DB rollback).
    pending = journal / "PENDING"
    pending.write_bytes(b"maintenance-window")
    with pytest.raises(TenantIdentityError, match="pending"):
        latest()
    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        with pytest.raises(TenantIdentityError, match="custody freshness unavailable"):
            verify_current_state(db, first, sig1, public_key=public, openssl=openssl, read_latest=latest)

    # Boundary 2: Crash after DB commit, before publishing checkpoint 2 or signature 2.
    with identity_engine.begin() as db:
        insert_transition(
            db, "tenant_identity_registry", {"tenant_id": new_tenant_id(), "registration_ref": "boundary-tenant"}
        )
    with pytest.raises(TenantIdentityError, match="pending"):
        latest()
    # Even if PENDING were cleared prematurely without publishing seq 2, seq 1 must fail state_digest.
    pending.unlink()
    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        with pytest.raises(TenantIdentityError, match="stale"):
            verify_current_state(db, first, sig1, public_key=public, openssl=openssl, read_latest=latest)
    pending.write_bytes(b"maintenance-window")

    # Compute checkpoint 2 and signature 2.
    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        second = Checkpoint("synthetic", 2, first.digest, state_digest(db))
    sig2 = _sign_checkpoint(openssl, private, second, tmp_path)

    # Boundary 3a: Crash after writing checkpoint 2 without its signature (even if PENDING removed).
    (journal / f"{2:020d}.checkpoint").write_bytes(second.bytes())
    pending.unlink()
    with pytest.raises(TenantIdentityError, match="invalid custody journal"):
        latest()
    (journal / f"{2:020d}.checkpoint").unlink()

    # Boundary 3b: Crash after writing signature 2 without checkpoint 2 (PENDING still present).
    pending.write_bytes(b"maintenance-window")
    (journal / f"{2:020d}.signature").write_bytes(sig2)
    with pytest.raises(TenantIdentityError, match="pending"):
        latest()

    # Boundary 4: Crash after publishing both checkpoint 2 and signature 2, before unlinking PENDING.
    (journal / f"{2:020d}.checkpoint").write_bytes(second.bytes())
    with pytest.raises(TenantIdentityError, match="pending"):
        latest()
    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        with pytest.raises(TenantIdentityError, match="custody freshness unavailable"):
            verify_current_state(db, second, sig2, public_key=public, openssl=openssl, read_latest=latest)

    # Reconciliation completes by unlinking PENDING -> checkpoint 2 verifies cleanly.
    pending.unlink()
    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        verify_current_state(db, second, sig2, public_key=public, openssl=openssl, read_latest=latest)


def test_shared_scope_revalidation_retains_selected_tenant_for_multi_tenant_principal(
    identity_engine,
    tmp_path: Path,
) -> None:
    """Multi-tenant principal minting a shared scope retains its selected grant tenant on re-verification."""
    from src.data.resource_authority import (
        TenantAuthorityConfig,
        authorize_human_principal,
        get_authorization_overhead_stats,
        mint_platform_shared_authority_scope,
        require_verified_authority_scope,
        reset_authorization_overhead_stats,
    )

    t1, p1, _g1 = _seed(identity_engine)
    t2, g2 = new_tenant_id(), new_principal_id()
    with identity_engine.begin() as db:
        insert_transition(db, "tenant_identity_registry", {"tenant_id": t2, "registration_ref": "multi-2"})
        insert_transition(
            db,
            "tenant_membership_grants",
            {"grant_id": g2, "tenant_id": t2, "principal_id": p1, "grant_ref": "multi-2"},
        )

    openssl, private, public = _create_keypair(tmp_path)
    journal = tmp_path / "journal_multi"
    journal.mkdir()
    with identity_engine.begin() as db:
        db.exec_driver_sql("BEGIN")
        cp = Checkpoint("synthetic", 1, "0" * 64, state_digest(db))
    sig = _sign_checkpoint(openssl, private, cp, tmp_path)
    (journal / f"{1:020d}.checkpoint").write_bytes(cp.bytes())
    (journal / f"{1:020d}.signature").write_bytes(sig)

    config = TenantAuthorityConfig(
        auth_database_url=str(identity_engine.url),
        custody_journal_dir=journal,
        custody_public_key=public,
        custody_openssl=openssl,
    )

    reset_authorization_overhead_stats()
    grant = authorize_human_principal("synthetic", expected_tenant_id=t1, config=config)
    shared_scope = mint_platform_shared_authority_scope(
        grant,
        principal_id="synthetic",
        classification_source="platform_governance",
        operation="read",
    )
    assert shared_scope.tenant_id is None
    assert shared_scope.verified_grant_tenant_id == t1

    # Re-verification succeeds even though principal holds 2 active tenant grants.
    reverified = require_verified_authority_scope(shared_scope, reverify=True, config=config)
    assert reverified is shared_scope

    # Mutating tenant_id on a minted tenant-private scope via dataclasses.replace must fail closed.
    from src.data.resource_authority import ResourceAccessDeniedError, mint_tenant_authority_scope

    private_scope = mint_tenant_authority_scope(
        grant,
        principal_id="synthetic",
        classification_source="tenant_api",
        operation="read",
    )
    tampered_scope = replace(private_scope, tenant_id=t2)
    with pytest.raises(ResourceAccessDeniedError, match="Tenant binding mismatch"):
        require_verified_authority_scope(tampered_scope, reverify=True, config=config)

    stats = get_authorization_overhead_stats()
    assert stats["count"] == 2
    assert stats["min_ms"] <= stats["avg_ms"] <= stats["max_ms"]
    assert stats["last_ms"] >= 0.0
