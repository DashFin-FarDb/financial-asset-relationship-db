"""FarDb resource authority scope value object and bounded error hierarchy (Stage C3).

``ResourceAuthorityScope`` is a validated internal value object representing an
already-verified principal and resource boundary. It is NOT cryptographic proof
on its own and MUST be minted exclusively by trusted server/adapter resolvers
from verified credentials and current server-controlled configuration.
"""

from __future__ import annotations

import atexit
import hashlib
import os
import re
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Connection, Engine

from src.data.resource_authority_db_models import (
    RESOURCE_CLASS_SHARED,
    RESOURCE_CLASS_TENANT_PRIVATE,
    AssertionResourceAuthorityORM,
    EvidenceResourceAuthorityORM,
)
from src.data.tenant_identity_authority import (
    Checkpoint,
    CustodyHead,
    TenantIdentityError,
    read_custody_head,
    verify_current_state,
)

ResourceClass = Literal["shared", "tenant_private"]

# Literal "default" is reserved pending an explicit separate policy decision (C3-2).
RESERVED_TENANT_IDS: frozenset[str] = frozenset({"default"})
_CANONICAL_TENANT_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$", flags=re.ASCII)
_HEX64_PATTERN = re.compile(r"^[0-9a-f]{64}$", flags=re.ASCII)
_MAX_PRINCIPAL_LENGTH = 128
_MAX_CLASSIFICATION_SOURCE_LENGTH = 512

# Process-private capability sentinel: only scopes minted by T2's live verifier carry it.
_AUTHORITY_MINT_TOKEN = object()


class ResourceAuthorityError(Exception):
    """Base exception for FarDb resource-level authorization and integrity failures."""


class ResourceAccessDeniedError(ResourceAuthorityError):
    """Raised when a principal lacks verified authority over a target resource or boundary."""


class TenantAuthorityUnavailableError(ResourceAuthorityError):
    """Raised when the authentication primary or independent custody verifier is unavailable or stale."""


class ResourceAuthorityConflictError(ResourceAuthorityError):
    """Raised on cross-scope or unresolved collisions without disclosing foreign metadata."""


class ResourceAuthorityIntegrityError(ResourceAuthorityError):
    """Raised when an internal authority persistence invariant cannot be satisfied safely."""


@dataclass(frozen=True, slots=True)
class TenantAuthorityConfig:
    """Runtime binding to the authentication primary and independent T1 custody journal."""

    auth_database_url: str
    custody_journal_dir: Path
    custody_public_key: Path
    custody_openssl: Path
    read_latest: Callable[[], CustodyHead] | None = None
    checkpoint_override: tuple[Checkpoint, bytes] | None = None


@dataclass(frozen=True, slots=True)
class VerifiedTenantGrant:
    """Result of one live T1 registry + independent custody authorization check."""

    tenant_id: str
    registry_principal_id: str
    grant_id: str
    custody_sequence: int
    custody_digest: str
    account_id: int | None = None
    username: str | None = None
    credential_fingerprint: str | None = None
    verified_at_monotonic: float = 0.0


_BOUND_AUTHORITY_CONFIG: ContextVar[TenantAuthorityConfig | None] = ContextVar(
    "fardb_tenant_authority_config",
    default=None,
)

_ENGINE_CACHE_LOCK = threading.Lock()
_AUTH_ENGINES: dict[str, Engine] = {}

_TIMING_LOCK = threading.Lock()
_TIMING_COUNT: int = 0
_TIMING_SUM_MS: float = 0.0
_TIMING_MIN_MS: float = 0.0
_TIMING_MAX_MS: float = 0.0
_TIMING_LAST_MS: float = 0.0


def _record_authorization_duration_ms(duration_ms: float) -> None:
    """Record live authorization verification latency in O(1) memory without caching decisions."""
    global _TIMING_COUNT, _TIMING_SUM_MS, _TIMING_MIN_MS, _TIMING_MAX_MS, _TIMING_LAST_MS
    with _TIMING_LOCK:
        if _TIMING_COUNT == 0:
            _TIMING_MIN_MS = duration_ms
            _TIMING_MAX_MS = duration_ms
        else:
            if duration_ms < _TIMING_MIN_MS:
                _TIMING_MIN_MS = duration_ms
            if duration_ms > _TIMING_MAX_MS:
                _TIMING_MAX_MS = duration_ms
        _TIMING_COUNT += 1
        _TIMING_SUM_MS += duration_ms
        _TIMING_LAST_MS = duration_ms


def get_authorization_overhead_stats() -> dict[str, float | int]:
    """Return observed live authorization overhead statistics (in milliseconds)."""
    with _TIMING_LOCK:
        if _TIMING_COUNT == 0:
            return {"count": 0, "min_ms": 0.0, "max_ms": 0.0, "avg_ms": 0.0, "last_ms": 0.0}
        count = _TIMING_COUNT
        min_ms = _TIMING_MIN_MS
        max_ms = _TIMING_MAX_MS
        avg_ms = _TIMING_SUM_MS / count
        last_ms = _TIMING_LAST_MS
    return {
        "count": count,
        "min_ms": round(min_ms, 3),
        "max_ms": round(max_ms, 3),
        "avg_ms": round(avg_ms, 3),
        "last_ms": round(last_ms, 3),
    }


def reset_authorization_overhead_stats() -> None:
    """Reset recorded authorization timing aggregates (for qualification measurement)."""
    global _TIMING_COUNT, _TIMING_SUM_MS, _TIMING_MIN_MS, _TIMING_MAX_MS, _TIMING_LAST_MS
    with _TIMING_LOCK:
        _TIMING_COUNT = 0
        _TIMING_SUM_MS = 0.0
        _TIMING_MIN_MS = 0.0
        _TIMING_MAX_MS = 0.0
        _TIMING_LAST_MS = 0.0


def dispose_tenant_authority_engines() -> None:
    """Dispose cached authentication-primary SQLAlchemy engines."""
    with _ENGINE_CACHE_LOCK:
        engines = list(_AUTH_ENGINES.values())
        _AUTH_ENGINES.clear()
    for engine in engines:
        engine.dispose()


atexit.register(dispose_tenant_authority_engines)


@contextmanager
def bind_tenant_identity_authority(config: TenantAuthorityConfig | None) -> Iterator[None]:
    """Bind a T1 authentication primary + custody journal config for the current execution context."""
    token = _BOUND_AUTHORITY_CONFIG.set(config)
    try:
        yield
    finally:
        _BOUND_AUTHORITY_CONFIG.reset(token)


def credential_fingerprint(secret: str) -> str:
    """Compute the canonical SHA-256 hex fingerprint binding a service credential to a T1 principal."""
    if not isinstance(secret, str) or not secret or "\x00" in secret:
        raise ResourceAccessDeniedError("Invalid service credential")
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _normalize_auth_sqlalchemy_url(raw_url: str) -> str:
    """Normalize repository-custom sqlite URLs to valid SQLAlchemy URLs."""
    cleaned = raw_url.strip()
    if cleaned.startswith("postgres://"):
        return "postgresql://" + cleaned[len("postgres://") :]
    if cleaned.startswith("sqlite:") and not cleaned.startswith("sqlite:///"):
        # Handle repository-relative sqlite:path.db form.
        path_part = cleaned[len("sqlite:") :]
        if path_part == ":memory:":
            return "sqlite:///:memory:"
        return f"sqlite:///{Path(path_part).resolve()}"
    return cleaned


_AUTH_DB_CONNECT_TIMEOUT_SECONDS = 10
_AUTH_DB_STATEMENT_TIMEOUT_MS = 15000


def _get_auth_engine(auth_database_url: str) -> Engine:
    """Return a cached SQLAlchemy engine for the authentication primary with bounded timeouts."""
    from sqlalchemy.engine import make_url

    normalized = _normalize_auth_sqlalchemy_url(auth_database_url)
    with _ENGINE_CACHE_LOCK:
        existing = _AUTH_ENGINES.get(normalized)
        if existing is not None:
            return existing
        connect_args: dict[str, object] = {}
        parsed_url = make_url(normalized)
        query_params = parsed_url.query
        lower_url = normalized.lower()
        if lower_url.startswith("postgresql"):
            if "connect_timeout" not in query_params:
                connect_args["connect_timeout"] = _AUTH_DB_CONNECT_TIMEOUT_SECONDS
            raw_options = query_params.get("options")
            if isinstance(raw_options, tuple):
                existing_options = " ".join(str(item) for item in raw_options if item)
            elif raw_options:
                existing_options = str(raw_options)
            else:
                existing_options = ""
            if "statement_timeout" not in existing_options.lower():
                timeout_opt = f"-c statement_timeout={_AUTH_DB_STATEMENT_TIMEOUT_MS}"
                connect_args["options"] = (
                    f"{existing_options} {timeout_opt}".strip() if existing_options else timeout_opt
                )
        elif lower_url.startswith("sqlite"):
            connect_args["timeout"] = float(_AUTH_DB_CONNECT_TIMEOUT_SECONDS)
        engine = create_engine(normalized, future=True, pool_pre_ping=True, connect_args=connect_args)
        if engine.dialect.name == "sqlite":

            @event.listens_for(engine, "connect")
            def _enable_sqlite_fks(dbapi_conn, _record):
                dbapi_conn.execute("PRAGMA foreign_keys = ON")

        _AUTH_ENGINES[normalized] = engine
        return engine


def _resolve_active_authority_config(config: TenantAuthorityConfig | None = None) -> TenantAuthorityConfig:
    """Resolve the active T2 authority configuration or fail closed with TenantAuthorityUnavailableError."""
    if config is not None:
        return config
    bound = _BOUND_AUTHORITY_CONFIG.get()
    if bound is not None:
        return bound
    auth_url = (
        os.getenv("FARDB_TENANT_AUTH_DATABASE_URL", "").strip()
        or os.getenv("DATABASE_URL", "").strip()
        or os.getenv("POSTGRES_URL", "").strip()
    )
    journal_raw = os.getenv("FARDB_TENANT_CUSTODY_JOURNAL_DIR", "").strip()
    pubkey_raw = os.getenv("FARDB_TENANT_CUSTODY_PUBLIC_KEY", "").strip()
    openssl_raw = os.getenv("FARDB_TENANT_CUSTODY_OPENSSL", "").strip()
    if not auth_url or not journal_raw or not pubkey_raw:
        raise TenantAuthorityUnavailableError("Tenant identity authority and custody configuration required")
    openssl_path = Path(openssl_raw) if openssl_raw else Path(shutil.which("openssl") or "")
    if not openssl_path.is_absolute():
        raise TenantAuthorityUnavailableError("OpenSSL executable unavailable for custody verification")
    return TenantAuthorityConfig(
        auth_database_url=auth_url,
        custody_journal_dir=Path(journal_raw),
        custody_public_key=Path(pubkey_raw),
        custody_openssl=openssl_path,
    )


def _load_checkpoint_pair(directory: Path, sequence: int) -> tuple[Checkpoint, bytes]:
    """Load the signed checkpoint payload and Ed25519 signature for ``sequence``."""
    import json

    cp_path = directory / f"{sequence:020d}.checkpoint"
    sig_path = directory / f"{sequence:020d}.signature"
    if cp_path.is_symlink() or sig_path.is_symlink() or not cp_path.is_file() or not sig_path.is_file():
        raise TenantIdentityError("custody checkpoint record unavailable")
    payload = cp_path.read_bytes()
    signature = sig_path.read_bytes()
    version, deployment, number, parent, state = json.loads(payload)
    if version != "fardb-tenant-checkpoint-v1" or number != sequence:
        raise TenantIdentityError("invalid custody checkpoint record")
    return Checkpoint(deployment, number, parent, state), signature


@contextmanager
def _open_verified_auth_snapshot(config: TenantAuthorityConfig) -> Iterator[tuple[Connection, CustodyHead]]:
    """Open a fixed-snapshot read transaction on the auth primary and verify fresh custody."""
    try:
        engine = _get_auth_engine(config.auth_database_url)
    except Exception as exc:
        raise TenantAuthorityUnavailableError("Authentication primary connection unavailable") from exc

    read_latest = config.read_latest or (
        lambda: read_custody_head(config.custody_journal_dir, config.custody_public_key, config.custody_openssl)
    )
    try:
        with engine.connect() as conn:
            with conn.begin():
                if conn.dialect.name == "postgresql":
                    conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
                elif conn.dialect.name == "sqlite":
                    conn.exec_driver_sql("BEGIN")
                head = read_latest()

                def _verified_head() -> CustodyHead:
                    return head

                if config.checkpoint_override is not None:
                    checkpoint, signature = config.checkpoint_override
                    head_reader = read_latest
                else:
                    checkpoint, signature = _load_checkpoint_pair(config.custody_journal_dir, head.sequence)
                    head_reader = _verified_head
                verify_current_state(
                    conn,
                    checkpoint,
                    signature,
                    public_key=config.custody_public_key,
                    openssl=config.custody_openssl,
                    read_latest=head_reader,
                )
                yield conn, head
    except (ResourceAccessDeniedError, TenantAuthorityUnavailableError):
        raise
    except TenantIdentityError as exc:
        raise TenantAuthorityUnavailableError(str(exc)) from exc
    except Exception as exc:
        raise TenantAuthorityUnavailableError("Tenant authority verification failed") from exc


def _select_active_grant(
    conn: Connection,
    *,
    registry_principal_id: str,
    expected_tenant_id: str | None,
) -> tuple[str, str]:
    """Select the unique active, non-revoked, non-retired grant for ``registry_principal_id``."""
    prefix = "public." if conn.dialect.name == "postgresql" else ""
    rows = conn.execute(
        text(
            f"SELECT g.grant_id, g.tenant_id "
            f"FROM {prefix}tenant_membership_grants g "
            f"JOIN {prefix}tenant_identity_registry reg ON reg.tenant_id = g.tenant_id "
            f"LEFT JOIN {prefix}tenant_membership_revocations rev ON rev.grant_id = g.grant_id "
            f"LEFT JOIN {prefix}tenant_identity_retirements ret ON ret.tenant_id = g.tenant_id "
            f"WHERE g.principal_id = :principal_id "
            f"AND rev.grant_id IS NULL "
            f"AND ret.tenant_id IS NULL "
            f"ORDER BY g.grant_id"
        ),
        {"principal_id": registry_principal_id},
    ).fetchall()
    if not rows:
        raise ResourceAccessDeniedError("No active tenant membership grant")
    if expected_tenant_id is not None:
        canonical_expected = normalize_canonical_tenant_id(expected_tenant_id)
        matching = [(str(r[0]), str(r[1])) for r in rows if str(r[1]) == canonical_expected]
        if len(matching) != 1:
            raise ResourceAccessDeniedError("Active tenant membership grant does not match requested tenant")
        return matching[0]
    if len(rows) != 1:
        raise ResourceAccessDeniedError("Ambiguous multi-tenant membership requires explicit tenant selection")
    return str(rows[0][0]), str(rows[0][1])


def authorize_human_principal(
    username: str,
    *,
    expected_tenant_id: str | None = None,
    config: TenantAuthorityConfig | None = None,
) -> VerifiedTenantGrant:
    """Authorize an active human account against the T1 registry and fresh independent custody."""
    started = time.perf_counter()
    try:
        clean_user = username.strip() if isinstance(username, str) else ""
        if not clean_user or clean_user != username or "\x00" in clean_user:
            raise ResourceAccessDeniedError("Invalid principal username")
        active_config = _resolve_active_authority_config(config)
        with _open_verified_auth_snapshot(active_config) as (conn, head):
            prefix = "public." if conn.dialect.name == "postgresql" else ""
            row = conn.execute(
                text(
                    f"SELECT u.id, u.username, u.disabled, p.principal_id "
                    f"FROM {prefix}user_credentials u "
                    f"JOIN {prefix}tenant_identity_principals p ON p.account_id = u.id "
                    f"WHERE u.username = :username"
                ),
                {"username": clean_user},
            ).fetchone()
            if row is None:
                raise ResourceAccessDeniedError("Account is not registered in tenant identity registry")
            account_id, db_username, disabled, registry_principal_id = row
            if bool(disabled):
                raise ResourceAccessDeniedError("Account is disabled")
            grant_id, tenant_id = _select_active_grant(
                conn,
                registry_principal_id=str(registry_principal_id),
                expected_tenant_id=expected_tenant_id,
            )
            return VerifiedTenantGrant(
                tenant_id=tenant_id,
                registry_principal_id=str(registry_principal_id),
                grant_id=grant_id,
                custody_sequence=head.sequence,
                custody_digest=head.digest,
                account_id=int(account_id),
                username=str(db_username),
                credential_fingerprint=None,
                verified_at_monotonic=time.monotonic(),
            )
    finally:
        _record_authorization_duration_ms((time.perf_counter() - started) * 1000.0)


def authorize_service_principal(
    secret_or_fingerprint: str,
    *,
    is_fingerprint: bool = False,
    expected_tenant_id: str | None = None,
    config: TenantAuthorityConfig | None = None,
) -> VerifiedTenantGrant:
    """Authorize a machine/service credential bound to an immutable T1 service principal."""
    started = time.perf_counter()
    try:
        fp = (
            secret_or_fingerprint.strip().lower()
            if is_fingerprint and isinstance(secret_or_fingerprint, str)
            else credential_fingerprint(secret_or_fingerprint)
        )
        if not _HEX64_PATTERN.fullmatch(fp):
            raise ResourceAccessDeniedError("Invalid service credential fingerprint")
        active_config = _resolve_active_authority_config(config)
        with _open_verified_auth_snapshot(active_config) as (conn, head):
            prefix = "public." if conn.dialect.name == "postgresql" else ""
            row = conn.execute(
                text(
                    f"SELECT p.principal_id "
                    f"FROM {prefix}tenant_identity_principals p "
                    f"WHERE p.credential_fingerprint = :fp AND p.account_id IS NULL"
                ),
                {"fp": fp},
            ).fetchone()
            if row is None:
                raise ResourceAccessDeniedError("Service credential is not registered in tenant identity registry")
            registry_principal_id = str(row[0])
            grant_id, tenant_id = _select_active_grant(
                conn,
                registry_principal_id=registry_principal_id,
                expected_tenant_id=expected_tenant_id,
            )
            return VerifiedTenantGrant(
                tenant_id=tenant_id,
                registry_principal_id=registry_principal_id,
                grant_id=grant_id,
                custody_sequence=head.sequence,
                custody_digest=head.digest,
                account_id=None,
                username=None,
                credential_fingerprint=fp,
                verified_at_monotonic=time.monotonic(),
            )
    finally:
        _record_authorization_duration_ms((time.perf_counter() - started) * 1000.0)


def normalize_canonical_tenant_id(raw: object) -> str:
    """Validate and return a canonical, non-reserved ASCII tenant identifier.

    Raises:
        ResourceAccessDeniedError: If ``raw`` is missing, non-string, non-ASCII,
            malformed, contains embedded NULs, or matches a reserved sentinel ID.
    """
    if not isinstance(raw, str) or not raw.isascii() or "\x00" in raw:
        raise ResourceAccessDeniedError("Invalid tenant authority binding")
    cleaned = raw.strip().lower()
    if not _CANONICAL_TENANT_PATTERN.fullmatch(cleaned):
        raise ResourceAccessDeniedError("Invalid tenant authority binding")
    if cleaned in RESERVED_TENANT_IDS:
        raise ResourceAccessDeniedError("Reserved tenant identifier is not permitted")
    return cleaned


def _validate_bounded_text(value: object, *, field_name: str, max_length: int) -> str:
    """Require a trimmed, non-empty, NUL-free string within the persisted registry length."""
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError(f"{field_name} must be a NUL-free string")
    if not value or value != value.strip():
        raise ValueError(f"{field_name} must be 1-{max_length} trimmed characters")
    if len(value) > max_length:
        raise ValueError(f"{field_name} must be 1-{max_length} trimmed characters")
    return value


def _validate_tenant_owner(tenant_id: str | None) -> None:
    """Validate canonical ASCII non-reserved tenant ownership for private scopes."""
    if not isinstance(tenant_id, str) or not tenant_id.isascii() or tenant_id != tenant_id.strip():
        raise ValueError("tenant_private resource authority scope requires canonical tenant_id")
    if "\x00" in tenant_id or not _CANONICAL_TENANT_PATTERN.fullmatch(tenant_id):
        raise ValueError("tenant_private resource authority scope requires canonical ASCII tenant_id")
    if tenant_id in RESERVED_TENANT_IDS:
        raise ValueError("reserved tenant_id is not permitted in resource authority scope")


@dataclass(frozen=True, slots=True)
class _AdmittedOperation:
    """Bounded in-flight admission state for one verified operation."""

    scope: ResourceAuthorityScope
    operation: str
    command_id: str | None


_ACTIVE_ADMITTED_OPERATION: ContextVar[_AdmittedOperation | None] = ContextVar(
    "fardb_active_admitted_operation",
    default=None,
)


@dataclass(frozen=True, slots=True)
class ResourceAuthorityScope:
    """Validated internal scope binding one verified principal to a single resource boundary."""

    resource_class: ResourceClass
    tenant_id: str | None
    principal_id: str
    classification_source: str
    registry_principal_id: str | None = field(default=None, repr=False, compare=False)
    grant_id: str | None = field(default=None, repr=False, compare=False)
    verified_grant_tenant_id: str | None = field(default=None, repr=False, compare=False)
    custody_sequence: int | None = field(default=None, repr=False, compare=False)
    custody_digest: str | None = field(default=None, repr=False, compare=False)
    verified_username: str | None = field(default=None, repr=False, compare=False)
    verified_credential_fingerprint: str | None = field(default=None, repr=False, compare=False)
    operation: str | None = field(default=None, repr=False, compare=False)
    command_id: str | None = field(default=None, repr=False, compare=False)
    _mint_token: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Enforce class/owner consistency and registry-compatible bounds."""
        if self.resource_class == RESOURCE_CLASS_SHARED:
            if self.tenant_id is not None:
                raise ValueError("shared resource authority scope must not carry tenant_id")
        elif self.resource_class == RESOURCE_CLASS_TENANT_PRIVATE:
            _validate_tenant_owner(self.tenant_id)
        else:
            raise ValueError(f"unsupported resource_class: {self.resource_class!r}")

        _validate_bounded_text(self.principal_id, field_name="principal_id", max_length=_MAX_PRINCIPAL_LENGTH)
        _validate_bounded_text(
            self.classification_source,
            field_name="classification_source",
            max_length=_MAX_CLASSIFICATION_SOURCE_LENGTH,
        )

    @property
    def is_registry_verified(self) -> bool:
        """Return True iff this scope was minted by T2's live T1-registry + custody verifier."""
        return self._mint_token is _AUTHORITY_MINT_TOKEN

    @classmethod
    def for_tenant(
        cls,
        *,
        tenant_id: str,
        principal_id: str,
        classification_source: str,
    ) -> ResourceAuthorityScope:
        """Build an unverified tenant-private scope value object (rejected by T2 admission gates)."""
        canonical_tenant = normalize_canonical_tenant_id(tenant_id)
        return cls(
            resource_class="tenant_private",
            tenant_id=canonical_tenant,
            principal_id=principal_id,
            classification_source=classification_source,
        )

    @classmethod
    def for_platform_shared(
        cls,
        *,
        principal_id: str,
        classification_source: str,
    ) -> ResourceAuthorityScope:
        """Build a platform-shared authority scope for an explicitly authorized platform principal."""
        return cls(
            resource_class="shared",
            tenant_id=None,
            principal_id=principal_id,
            classification_source=classification_source,
        )

    def matches_binding(
        self,
        binding: AssertionResourceAuthorityORM | EvidenceResourceAuthorityORM | None,
    ) -> bool:
        """Return True iff ``binding`` exists and matches this scope's exact class and tenant owner."""
        if binding is None:
            return False
        return binding.resource_class == self.resource_class and binding.owner_tenant_id == self.tenant_id

    def same_resource_boundary(self, other: ResourceAuthorityScope) -> bool:
        """Return True iff both scopes govern the exact same (resource_class, tenant_id) boundary."""
        return (self.resource_class, self.tenant_id) == (other.resource_class, other.tenant_id)

    def require_principal(self, actor_id: str) -> None:
        """Fail closed when an operation's GRAC actor_id disagrees with the verified scope principal."""
        if not isinstance(actor_id, str) or actor_id != self.principal_id:
            raise ResourceAccessDeniedError("Resource access denied")


def _validate_grant_principal_binding(grant: VerifiedTenantGrant, principal_id: str) -> None:
    """Enforce that minted scope principal_id matches the authenticated grant identity."""
    if not isinstance(grant, VerifiedTenantGrant) or not grant.registry_principal_id or not grant.grant_id:
        raise ResourceAccessDeniedError("Verified tenant grant is required")
    if grant.username is not None:
        if principal_id != grant.username:
            raise ResourceAccessDeniedError("Authenticated human principal does not match scope principal_id")
    elif grant.credential_fingerprint is not None:
        if not principal_id or principal_id != principal_id.strip():
            raise ResourceAccessDeniedError("Invalid service principal_id")
    else:
        raise ResourceAccessDeniedError("Grant lacks authenticated principal binding")


def mint_tenant_authority_scope(
    grant: VerifiedTenantGrant,
    *,
    principal_id: str,
    classification_source: str,
    operation: str | None = None,
    command_id: str | None = None,
) -> ResourceAuthorityScope:
    """Mint a T2-verified tenant-private ``ResourceAuthorityScope`` from a live ``VerifiedTenantGrant``."""
    _validate_grant_principal_binding(grant, principal_id)
    canonical_tenant = normalize_canonical_tenant_id(grant.tenant_id)
    return ResourceAuthorityScope(
        resource_class="tenant_private",
        tenant_id=canonical_tenant,
        principal_id=principal_id,
        classification_source=classification_source,
        registry_principal_id=grant.registry_principal_id,
        grant_id=grant.grant_id,
        verified_grant_tenant_id=canonical_tenant,
        custody_sequence=grant.custody_sequence,
        custody_digest=grant.custody_digest,
        verified_username=grant.username,
        verified_credential_fingerprint=grant.credential_fingerprint,
        operation=operation,
        command_id=command_id,
        _mint_token=_AUTHORITY_MINT_TOKEN,
    )


def mint_platform_shared_authority_scope(
    grant: VerifiedTenantGrant,
    *,
    principal_id: str,
    classification_source: str,
    operation: str | None = None,
    command_id: str | None = None,
) -> ResourceAuthorityScope:
    """Mint a T2-verified platform-shared ``ResourceAuthorityScope`` from a live ``VerifiedTenantGrant``."""
    _validate_grant_principal_binding(grant, principal_id)
    canonical_grant_tenant = normalize_canonical_tenant_id(grant.tenant_id)
    return ResourceAuthorityScope(
        resource_class="shared",
        tenant_id=None,
        principal_id=principal_id,
        classification_source=classification_source,
        registry_principal_id=grant.registry_principal_id,
        grant_id=grant.grant_id,
        verified_grant_tenant_id=canonical_grant_tenant,
        custody_sequence=grant.custody_sequence,
        custody_digest=grant.custody_digest,
        verified_username=grant.username,
        verified_credential_fingerprint=grant.credential_fingerprint,
        operation=operation,
        command_id=command_id,
        _mint_token=_AUTHORITY_MINT_TOKEN,
    )


def _same_verified_provenance(outer: ResourceAuthorityScope, inner: ResourceAuthorityScope) -> bool:
    """Return True iff ``inner`` carries the exact same verified grant/principal/boundary as ``outer``."""
    return (
        inner.is_registry_verified
        and inner.registry_principal_id == outer.registry_principal_id
        and inner.grant_id == outer.grant_id
        and inner.verified_grant_tenant_id == outer.verified_grant_tenant_id
        and inner.resource_class == outer.resource_class
        and inner.tenant_id == outer.tenant_id
        and inner.principal_id == outer.principal_id
        and inner.verified_username == outer.verified_username
        and inner.verified_credential_fingerprint == outer.verified_credential_fingerprint
    )


def require_verified_authority_scope(
    scope: ResourceAuthorityScope,
    *,
    reverify: bool = True,
    expected_operation: str | None = None,
    expected_principal: str | None = None,
    expected_tenant: str | None = None,
    config: TenantAuthorityConfig | None = None,
) -> ResourceAuthorityScope:
    """Reject fabricated/mismatched scopes and re-verify exact principal, grant_id, tenant, and operation."""
    if not isinstance(scope, ResourceAuthorityScope) or not scope.is_registry_verified:
        raise ResourceAccessDeniedError("Caller-constructed ResourceAuthorityScope is not permitted")
    if not scope.registry_principal_id or not scope.grant_id:
        raise ResourceAccessDeniedError("Scope lacks immutable registry principal or grant provenance")
    if expected_principal is not None and scope.principal_id != expected_principal:
        raise ResourceAccessDeniedError("Scope principal mismatch")
    if expected_tenant is not None and scope.tenant_id != expected_tenant:
        raise ResourceAccessDeniedError("Scope tenant mismatch")
    if expected_operation is not None and scope.operation is not None and scope.operation != expected_operation:
        raise ResourceAccessDeniedError("Scope operation mismatch")
    if not reverify:
        return scope

    active = _ACTIVE_ADMITTED_OPERATION.get()
    if active is not None:
        # Inside an already-admitted bounded operation: nested calls must never broaden authority.
        if not _same_verified_provenance(active.scope, scope):
            raise ResourceAccessDeniedError("Nested operation attempted to broaden admitted authority")
        return scope

    if (
        scope.resource_class == RESOURCE_CLASS_TENANT_PRIVATE
        and scope.verified_grant_tenant_id is not None
        and scope.verified_grant_tenant_id != scope.tenant_id
    ):
        raise ResourceAccessDeniedError("Tenant binding mismatch")
    expected_tenant_arg = (
        scope.verified_grant_tenant_id
        if scope.verified_grant_tenant_id is not None
        else (scope.tenant_id if scope.resource_class == RESOURCE_CLASS_TENANT_PRIVATE else None)
    )
    if scope.verified_username is not None:
        if scope.principal_id != scope.verified_username:
            raise ResourceAccessDeniedError("Human principal binding mismatch")
        fresh = authorize_human_principal(
            scope.verified_username,
            expected_tenant_id=expected_tenant_arg,
            config=config,
        )
    elif scope.verified_credential_fingerprint is not None:
        fresh = authorize_service_principal(
            scope.verified_credential_fingerprint,
            is_fingerprint=True,
            expected_tenant_id=expected_tenant_arg,
            config=config,
        )
    else:
        raise ResourceAccessDeniedError("Scope lacks verifiable registry principal binding")

    if fresh.registry_principal_id != scope.registry_principal_id:
        raise ResourceAccessDeniedError("Principal binding mismatch")
    # Exact grant_id check: revocation followed by re-grant mints a new grant_id and never resurrects old scopes.
    if fresh.grant_id != scope.grant_id:
        raise ResourceAccessDeniedError("Original membership grant is no longer active")
    if scope.resource_class == RESOURCE_CLASS_TENANT_PRIVATE and fresh.tenant_id != scope.tenant_id:
        raise ResourceAccessDeniedError("Tenant binding mismatch")
    if expected_tenant_arg is not None and fresh.tenant_id != expected_tenant_arg:
        raise ResourceAccessDeniedError("Tenant binding mismatch")
    return scope


@contextmanager
def admitted_operation_boundary(
    scope: ResourceAuthorityScope,
    *,
    operation: str,
    command_id: str | None = None,
    config: TenantAuthorityConfig | None = None,
) -> Iterator[ResourceAuthorityScope]:
    """Establish one explicit bounded operation-admission boundary.

    - Revocation committed before entering this boundary denies admission.
    - While inside this bounded operation, nested repository calls must use the
      exact same verified provenance (no silent broadening), and revocation
      committed mid-flight allows the already-admitted operation to finish.
    - Once this boundary exits, any subsequent operation or retry requires fresh
      live authorization against the T1 registry and independent custody.
    """
    active = _ACTIVE_ADMITTED_OPERATION.get()
    if active is not None:
        if not _same_verified_provenance(active.scope, scope):
            raise ResourceAccessDeniedError("Nested operation attempted to broaden admitted authority")
        yield scope
        return

    verified = require_verified_authority_scope(
        scope,
        reverify=True,
        expected_operation=operation,
        config=config,
    )
    token = _ACTIVE_ADMITTED_OPERATION.set(
        _AdmittedOperation(scope=verified, operation=operation, command_id=command_id)
    )
    try:
        yield verified
    finally:
        _ACTIVE_ADMITTED_OPERATION.reset(token)


__all__ = [
    "RESERVED_TENANT_IDS",
    "ResourceAccessDeniedError",
    "ResourceAuthorityConflictError",
    "ResourceAuthorityError",
    "ResourceAuthorityIntegrityError",
    "ResourceAuthorityScope",
    "ResourceClass",
    "TenantAuthorityConfig",
    "TenantAuthorityUnavailableError",
    "VerifiedTenantGrant",
    "admitted_operation_boundary",
    "authorize_human_principal",
    "authorize_service_principal",
    "bind_tenant_identity_authority",
    "credential_fingerprint",
    "dispose_tenant_authority_engines",
    "get_authorization_overhead_stats",
    "mint_platform_shared_authority_scope",
    "mint_tenant_authority_scope",
    "normalize_canonical_tenant_id",
    "require_verified_authority_scope",
    "reset_authorization_overhead_stats",
]
