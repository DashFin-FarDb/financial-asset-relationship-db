"""Inactive tenant ledger primitives. No request resolver imports this module."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from sqlalchemy import text
from sqlalchemy.engine import Connection

from .tenant_identity_db_models import TENANT_IDENTITY_TABLES


class TenantIdentityError(RuntimeError):
    """A bounded tenant identity or custody failure."""


@dataclass(frozen=True)
class Checkpoint:
    """Signed checkpoint payload. The latest head must come from independent custody."""

    deployment: str
    sequence: int
    previous: str
    state_sha256: str

    def bytes(self) -> bytes:
        """Return the versioned, canonical signing representation."""
        return json.dumps(
            ["fardb-tenant-checkpoint-v1", self.deployment, self.sequence, self.previous, self.state_sha256],
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode("ascii")

    @property
    def digest(self) -> str:
        """Return the checkpoint identity."""
        return hashlib.sha256(self.bytes()).hexdigest()


@dataclass(frozen=True)
class CustodyHead:
    """An independently authenticated latest head, obtained without a database fallback."""

    deployment: str
    sequence: int
    digest: str
    pending: bool = False


def new_tenant_id() -> str:
    """Generate a canonical identifier without accepting a caller-supplied key."""
    return "tid_" + uuid4().hex


def new_principal_id() -> str:
    """Generate an immutable principal or grant identifier."""
    return uuid4().hex


def state_digest(connection: Connection) -> str:
    """Hash the full ledger and bound credential security state in a stable snapshot.

    PostgreSQL callers must use REPEATABLE READ or SERIALIZABLE. SQLite callers
    must hold an active database-level transaction (not merely SQLAlchemy's
    logical transaction flag). Hash inputs are never returned or logged.
    """
    if not connection.in_transaction():
        raise TenantIdentityError("an explicit snapshot is required")
    if connection.dialect.name == "sqlite":
        raw = getattr(connection.connection, "driver_connection", None)
        if not getattr(raw, "in_transaction", False):
            raise TenantIdentityError("a real SQLite read transaction is required")
    if connection.dialect.name == "postgresql" and connection.get_isolation_level() not in (
        "REPEATABLE READ",
        "SERIALIZABLE",
    ):
        raise TenantIdentityError("a fixed snapshot is required")
    prefix = "public." if connection.dialect.name == "postgresql" else ""
    rows: list[object] = ["fardb-tenant-state-v1"]
    for name in TENANT_IDENTITY_TABLES:
        result = connection.execute(text(f"SELECT * FROM {prefix}{name}"))
        values = [list(row) for row in result]
        values.sort(key=lambda row: json.dumps(row, ensure_ascii=True, separators=(",", ":")))
        rows.append([name, list(result.keys()), values])
    accounts = connection.execute(
        text(
            f"SELECT u.id, u.username, u.disabled, u.hashed_password FROM {prefix}user_credentials u "
            f"JOIN {prefix}tenant_identity_principals p ON p.account_id = u.id ORDER BY u.id"
        )
    )
    rows.append(["bound_account_security", [list(row) for row in accounts]])
    encoded = json.dumps(rows, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def _load_ed25519_public_key(public_key: Path) -> Ed25519PublicKey:
    """Load an Ed25519 PEM public key from a trusted absolute path without caching across changes."""
    if not public_key.is_absolute() or public_key.is_symlink() or not public_key.is_file():
        raise TenantIdentityError("checkpoint verification unavailable")
    try:
        key_bytes = public_key.read_bytes()
        loaded = load_pem_public_key(key_bytes)
    except (OSError, ValueError, TypeError) as exc:
        raise TenantIdentityError("checkpoint verification unavailable") from exc
    if not isinstance(loaded, Ed25519PublicKey):
        raise TenantIdentityError("checkpoint verification unavailable")
    return loaded


def verify_signature(
    checkpoint: Checkpoint,
    signature: bytes,
    public_key: Path,
    openssl: Path,
    *,
    _loaded_key: Ed25519PublicKey | None = None,
) -> None:
    """Verify an Ed25519 signature in-process with an independently pinned public key.

    The key path must be supplied by the trusted operator boundary and is never
    discovered from a database or request. ``openssl`` is retained for call-site
    compatibility and validated as an absolute path.
    """
    if not public_key.is_absolute() or not openssl.is_absolute() or len(signature) != 64:
        raise TenantIdentityError("invalid checkpoint verifier configuration")
    key = _loaded_key if _loaded_key is not None else _load_ed25519_public_key(public_key)
    try:
        key.verify(signature, checkpoint.bytes())
    except InvalidSignature as exc:
        raise TenantIdentityError("invalid checkpoint signature") from exc


def verify_transition(previous: Checkpoint, following: Checkpoint) -> None:
    """Reject forks, skipped sequences and cross-deployment transitions."""
    if (
        following.deployment != previous.deployment
        or following.sequence != previous.sequence + 1
        or not hmac.compare_digest(following.previous, previous.digest)
    ):
        raise TenantIdentityError("invalid checkpoint transition")


def verify_current_state(
    connection: Connection,
    checkpoint: Checkpoint,
    signature: bytes,
    *,
    public_key: Path,
    openssl: Path,
    read_latest: Callable[[], CustodyHead],
) -> None:
    """Require a fresh independent custody read on every verification.

    read_latest must authenticate the custodian and its latest head through a
    separate trust domain. A local cached configuration is not a valid reader.
    No production reader or activation is provided by this foundation.
    """
    verify_signature(checkpoint, signature, public_key, openssl)
    try:
        head = read_latest()
    except Exception as exc:
        raise TenantIdentityError("custody freshness unavailable") from exc
    if (
        head.pending
        or head.deployment != checkpoint.deployment
        or head.sequence != checkpoint.sequence
        or not hmac.compare_digest(head.digest, checkpoint.digest)
        or not hmac.compare_digest(state_digest(connection), checkpoint.state_sha256)
    ):
        raise TenantIdentityError("checkpoint is stale or incompatible")


def insert_transition(connection: Connection, table: str, values: Mapping[str, object]) -> None:
    """Insert one reviewed transition using a caller-owned provisioning transaction.

    This low-level primitive requires an independently authorized operator.
    It is not an application runtime API or a complete custody protocol.
    """
    columns = {
        "tenant_identity_registry": ("tenant_id", "registration_ref"),
        "tenant_identity_retirements": ("tenant_id", "retirement_ref"),
        "tenant_identity_principals": ("principal_id", "account_id", "credential_fingerprint", "registration_ref"),
        "tenant_membership_grants": ("grant_id", "tenant_id", "principal_id", "grant_ref"),
        "tenant_membership_revocations": ("grant_id", "revocation_ref"),
    }
    if not connection.in_transaction() or table not in columns or set(values) != set(columns[table]):
        raise TenantIdentityError("invalid provisioning transition")
    names = columns[table]
    prefix = "public." if connection.dialect.name == "postgresql" else ""
    statement = f"INSERT INTO {prefix}{table} ({', '.join(names)}) VALUES ({', '.join(':' + n for n in names)})"
    connection.execute(text(statement), dict(values))


def read_custody_head(directory: Path, public_key: Path, openssl: Path) -> CustodyHead:
    """Verify the independently mounted custody journal from its genesis.

    The directory must be independently controlled, append-only storage, never
    restored with the application database or deployment configuration. Its
    custody and latest-head retention are operational prerequisites.
    """
    if not directory.is_absolute() or directory.is_symlink() or not directory.is_dir():
        raise TenantIdentityError("custody journal unavailable")
    if (directory / "PENDING").exists():
        raise TenantIdentityError("custody transition pending")
    records = sorted(directory.glob("*.checkpoint"))
    if not records:
        raise TenantIdentityError("custody journal empty")
    if not openssl.is_absolute():
        raise TenantIdentityError("invalid checkpoint verifier configuration")
    loaded_key = _load_ed25519_public_key(public_key)
    previous = None
    for sequence, path in enumerate(records, 1):
        signature_path = directory / f"{sequence:020d}.signature"
        if path.name != f"{sequence:020d}.checkpoint" or path.is_symlink() or signature_path.is_symlink():
            raise TenantIdentityError("invalid custody journal")
        try:
            payload = path.read_bytes()
            version, deployment, number, parent, state = json.loads(payload)
            checkpoint = Checkpoint(deployment, number, parent, state)
            signature = signature_path.read_bytes()
            if (
                version != "fardb-tenant-checkpoint-v1"
                or type(number) is not int
                or number != sequence
                or not isinstance(deployment, str)
                or not deployment
                or not isinstance(state, str)
                or len(state) != 64
                or any(c not in "0123456789abcdef" for c in state)
                or payload != checkpoint.bytes()
                or (previous is None and parent != "0" * 64)
            ):
                raise TenantIdentityError("invalid custody journal")
            if previous is not None:
                verify_transition(previous, checkpoint)
            verify_signature(checkpoint, signature, public_key, openssl, _loaded_key=loaded_key)
            previous = checkpoint
        except (OSError, ValueError, TypeError) as exc:
            raise TenantIdentityError("invalid custody journal") from exc
    if previous is None or (directory / "PENDING").exists():
        raise TenantIdentityError("custody transition pending")
    return CustodyHead(previous.deployment, previous.sequence, previous.digest)
