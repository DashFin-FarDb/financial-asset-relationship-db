"""Run the target-bound, read-only CQ-03D PostgreSQL preflight."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import shutil
import stat
import subprocess  # nosec B404 - fixed shell-free Git and pinned Supabase commands only
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import BinaryIO
from urllib.parse import SplitResult, parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from scripts.postgresql_drift import (
    CHECK_DRIFT,
    CHECK_PASSED,
    DRIFT_DETECTED,
    EVALUATION_INCOMPLETE,
    NOT_EVALUATED,
    PASS,
    REQUIRED_CHECK_NOT_EVALUATED,
    DriftReport,
    RuntimeCheckUnavailable,
    RuntimeCompatibilityMismatch,
    collect_legacy_catalog_evidence,
    evaluate_profile_drift,
    expected_adoption_history,
)
from scripts.postgresql_ledger import (
    COMPONENT_ORDER,
    EXPECTED_PROFILES,
    REPOSITORY_ROOT,
    TARGET_BINDINGS_ENV,
    TARGET_FINGERPRINT_ALGORITHM,
    TARGET_IDENTITY_INDETERMINATE,
    LedgerManifest,
    MigrationEntry,
    PlannedTarget,
    SupabaseCliError,
    TargetIdentityError,
    _assert_projection_has_no_link_state,
    _resolve_supabase_cli,
    _run_cli,
    _sanitized_cli_environment,
    disposable_migration_projection,
    load_and_validate_manifest,
    load_target_bindings,
    require_pinned_supabase_cli,
    resolve_target_plan,
    target_fingerprint,
)

PREFLIGHT_PERMIT_VERSION = "fardb-cq03d-preflight-permit-v1"
COLLECTION_AUTHORIZATION_VERSION = "fardb-cq03d-collection-authorization-v1"
COLLECTION_AUTHORIZATION_FILE_ENV = "FARDB_CQ03D_COLLECTION_AUTHORIZATION_FILE"
COLLECTION_SCOPE = "read-only-evidence-collection"
CATALOG_DIAGNOSTIC_SCOPE = "read-only-legacy-catalog-diagnostic"
COLLECTION_PROFILE = "combined"
COLLECTION_LINEAGE = "hosted-legacy-v1"
COLLECTION_MARKER = "20260817153547"
TARGET_ADAPTER_ID = "supabase-postgresql-routing-v1"
INSPECTION_DATABASE_URL_ENV = "FARDB_CQ03D_INSPECTION_DATABASE_URL"
PERMIT_FILE_ENV = "FARDB_CQ03D_PERMIT_FILE"
RUNTIME_DATABASE_URL_ENVS: Mapping[str, str] = dict(
    zip(
        COMPONENT_ORDER,
        (
            "FARDB_AUTH_RUNTIME_DATABASE_URL",
            "FARDB_GRAPH_RUNTIME_DATABASE_URL",
            "FARDB_COORDINATION_RUNTIME_DATABASE_URL",
        ),
        strict=True,
    )
)

PERMIT_INVALID = "PREFLIGHT_PERMIT_INVALID"
REPOSITORY_HEAD_MISMATCH = "REPOSITORY_HEAD_MISMATCH"
RUNTIME_AUTHORITY_MISMATCH = "RUNTIME_AUTHORITY_MISMATCH"
MIGRATION_PARITY_MISMATCH = "MIGRATION_PARITY_MISMATCH"
MIGRATION_PARITY_UNAVAILABLE = "MIGRATION_PARITY_UNAVAILABLE"

CONNECTION_OPEN_FAILED = "CONNECTION_OPEN_FAILED"
READ_ONLY_SESSION_SETUP_FAILED = "READ_ONLY_SESSION_SETUP_FAILED"
LIVE_IDENTITY_VERIFICATION_FAILED = "LIVE_IDENTITY_VERIFICATION_FAILED"
_CONNECTION_DIAGNOSTIC_CATEGORIES = frozenset(
    {CONNECTION_OPEN_FAILED, READ_ONLY_SESSION_SETUP_FAILED, LIVE_IDENTITY_VERIFICATION_FAILED}
)
_CONNECTION_ROUTE_LABELS = frozenset(("inspection", *COMPONENT_ORDER))


class _ConnectionVerificationError(TargetIdentityError):
    """Carry only allowlisted connection stage and route labels to the CLI."""

    def __init__(self, category: str, route_label: str | None = None) -> None:
        if not isinstance(category, str) or category not in _CONNECTION_DIAGNOSTIC_CATEGORIES:
            raise ValueError("invalid connection diagnostic category")
        super().__init__()
        self.category = category
        self.route_label = (
            route_label if isinstance(route_label, str) and route_label in _CONNECTION_ROUTE_LABELS else None
        )


_PROJECT_REF = re.compile(r"^[a-z0-9]{20}$", re.ASCII)
_DIRECT_HOST = re.compile(r"^db[.](?P<ref>[a-z0-9]{20})[.]supabase[.]co$", re.ASCII)
_POOLER_HOST = re.compile(r"^[a-z0-9-]+[.]pooler[.]supabase[.]com$", re.ASCII)
_LOWER_HEX_40 = re.compile(r"^[0-9a-f]{40}$", re.ASCII)
_LOWER_HEX_64 = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_TIMESTAMP = re.compile(r"^\d{14}$", re.ASCII)
_PERMIT_KEYS = {
    "version",
    "state",
    "repository_sha",
    "manifest_sha256",
    "profile",
    "lineage",
    "target_fingerprint_algorithm",
    "target_fingerprint",
    "migration_timestamp",
    "expected_catalog_digest",
    "history_only",
    "ddl_authorized",
    "ratifier",
    "approved_at",
    "expires_at",
    "evidence",
}
_EVIDENCE_KEYS = {
    "cq03b",
    "cq03c",
    "history",
    "runtime_compatibility",
    "runtime_authority",
}
_COLLECTION_AUTHORIZATION_KEYS = {
    "version",
    "state",
    "repository_sha",
    "manifest_sha256",
    "profile",
    "lineage",
    "target_fingerprint_algorithm",
    "target_fingerprint",
    "migration_timestamp",
    "expected_catalog_digest",
    "operator",
    "ratifier",
    "approved_at",
    "expires_at",
    "scope",
}


class PreflightContractError(RuntimeError):
    """One bounded CQ-03D preflight control failure."""

    def __init__(self, reason_code: str) -> None:
        """Retain only a fixed public reason code."""
        self.reason_code = reason_code
        super().__init__(reason_code)


@dataclass(frozen=True, slots=True)
class PreflightPermit:
    """One protected, one-marker CQ-03D preflight authorization."""

    repository_sha: str
    manifest_sha256: str
    profile: str
    lineage: str
    target_fingerprint: str
    migration_timestamp: str
    expected_catalog_digest: str


@dataclass(frozen=True, slots=True)
class CollectionAuthorization:
    """One protected authorization for bounded read-only evidence collection."""

    repository_sha: str
    manifest_sha256: str
    profile: str
    lineage: str
    target_fingerprint: str
    migration_timestamp: str
    expected_catalog_digest: str
    operator: str
    ratifier: str
    approved_at: str
    expires_at: str


@dataclass(frozen=True, slots=True)
class RouteIdentity:
    """Protected route metadata retained only inside the adapter."""

    database_url: str
    project_ref: str


@dataclass(frozen=True, slots=True)
class _BoundedReport:
    """Shared target-bound fields for sanitized CQ-03D evidence."""

    status: str
    reason_codes: tuple[str, ...]
    repository_sha: str
    manifest_sha256: str
    profile: str
    lineage: str
    target_fingerprint_algorithm: str
    target_fingerprint: str
    migration_timestamp: str
    identity: str
    history: str
    catalog: str
    runtime_compatibility: str
    runtime_authority: str
    required_check_count: int
    evaluated_check_count: int
    application_owned_count: int
    provider_owned_count: int
    protected_legacy_count: int
    restricted_helper_count: int
    unknown_count: int
    expected_catalog_digest: str | None
    actual_catalog_digest: str | None

    def as_public_dict(self) -> dict[str, object]:
        """Return deterministic JSON-safe diagnostics."""
        return _public_report_dict(self)


@dataclass(frozen=True, slots=True)
class PreflightReport(_BoundedReport):
    """Bounded public CQ-03D preflight evidence without target secrets."""

    migration_parity: str
    parity_row_count: int


@dataclass(frozen=True, slots=True)
class CollectionReport(_BoundedReport):
    """Bounded CQ-03D collection evidence for the five ratified checks."""

    history_timestamp_count: int | None


def _public_report_dict(report: _BoundedReport) -> dict[str, object]:
    """Convert either bounded report to deterministic JSON-safe diagnostics."""
    result = asdict(report)
    result["reason_codes"] = list(report.reason_codes)
    return result


def _object_without_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject duplicate protected JSON keys."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PreflightContractError(PERMIT_INVALID)
        result[key] = value
    return result


def _resolved_permit_path(path: Path) -> Path:
    """Resolve one absolute path without accepting indirection or traversal."""
    try:
        if not path.is_absolute() or ".." in path.parts:
            raise PreflightContractError(PERMIT_INVALID)
        resolved_path = path.resolve(strict=True)
        if resolved_path != path:
            raise PreflightContractError(PERMIT_INVALID)
        return resolved_path
    except PreflightContractError:
        raise
    except (OSError, RuntimeError) as exc:
        raise PreflightContractError(PERMIT_INVALID) from exc


def _open_permit_handle(path: Path) -> BinaryIO:
    """Open and attest one owner-only regular permit without following links."""
    descriptor = -1

    def close_descriptor() -> None:
        """Close the descriptor if ownership has not passed to the file handle."""
        if descriptor >= 0:
            with suppress(OSError):
                os.close(descriptor)

    try:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)  # NOSONAR - normalized owner-only control file, never exposed
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise PreflightContractError(PERMIT_INVALID)
        if os.name != "nt" and (
            stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_uid != getattr(os, "geteuid", lambda: 0)()
        ):
            raise PreflightContractError(PERMIT_INVALID)
        handle = os.fdopen(descriptor, "rb")
        return handle
    except PreflightContractError:
        close_descriptor()
        raise
    except OSError as exc:
        close_descriptor()
        raise PreflightContractError(PERMIT_INVALID) from exc


def _decode_permit_document(handle: BinaryIO) -> Mapping[str, object]:
    """Decode one bounded strict-UTF-8 permit object from an owned handle."""
    try:
        raw_bytes = handle.read(65_537)
        if len(raw_bytes) > 65_536:
            raise PreflightContractError(PERMIT_INVALID)
        text = raw_bytes.decode("utf-8", errors="strict")
        if text.startswith("\ufeff"):
            raise PreflightContractError(PERMIT_INVALID)
        document = json.loads(text, object_pairs_hook=_object_without_duplicate_keys)
    except PreflightContractError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError) as exc:
        raise PreflightContractError(PERMIT_INVALID) from exc
    if not isinstance(document, dict):
        raise PreflightContractError(PERMIT_INVALID)
    return document


def _protected_permit_document(path: Path) -> Mapping[str, object]:
    """Read one absolute, owner-only, non-symlink permit file."""
    resolved_path = _resolved_permit_path(path)
    with _open_permit_handle(resolved_path) as handle:
        return _decode_permit_document(handle)


def _utc_timestamp(value: object) -> datetime:
    """Parse one exact UTC permit timestamp."""
    if not isinstance(value, str):
        raise PreflightContractError(PERMIT_INVALID)
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise PreflightContractError(PERMIT_INVALID) from exc


def _validate_permit_envelope(document: Mapping[str, object]) -> None:
    """Require the exact bounded approval envelope and evidence references."""
    if set(document) != _PERMIT_KEYS:
        raise PreflightContractError(PERMIT_INVALID)
    evidence = document["evidence"]
    evidence_is_complete = (
        isinstance(evidence, dict)
        and set(evidence) == _EVIDENCE_KEYS
        and all(isinstance(value, str) and bool(value.strip()) for value in evidence.values())
    )
    ratifier = document["ratifier"]
    checks = (
        document["version"] == PREFLIGHT_PERMIT_VERSION,
        document["state"] == "approved",
        document["history_only"] is True,
        document["ddl_authorized"] is False,
        evidence_is_complete,
        isinstance(ratifier, str) and bool(ratifier.strip()) and ratifier == ratifier.strip(),
    )
    if not all(checks):
        raise PreflightContractError(PERMIT_INVALID)


def _validate_permit_window(document: Mapping[str, object], now: datetime | None) -> None:
    """Require a timezone-aware instant inside the permit's UTC validity window."""
    approved_at = _utc_timestamp(document["approved_at"])
    expires_at = _utc_timestamp(document["expires_at"])
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        raise PreflightContractError(PERMIT_INVALID)
    if not approved_at <= current_time.astimezone(timezone.utc) < expires_at:
        raise PreflightContractError(PERMIT_INVALID)


def _validated_permit_binding(document: Mapping[str, object], manifest: LedgerManifest) -> PreflightPermit:
    """Bind exact permit strings to the current manifest and one canonical marker."""
    field_names = (
        "repository_sha",
        "manifest_sha256",
        "profile",
        "lineage",
        "target_fingerprint_algorithm",
        "target_fingerprint",
        "migration_timestamp",
        "expected_catalog_digest",
    )
    values = tuple(document[name] for name in field_names)
    if not all(isinstance(value, str) for value in values):
        raise PreflightContractError(PERMIT_INVALID)
    (
        repository_sha,
        manifest_sha256,
        profile,
        lineage,
        fingerprint_algorithm,
        fingerprint,
        migration_timestamp,
        expected_catalog_digest,
    ) = tuple(str(value) for value in values)
    format_checks = (
        _LOWER_HEX_40.fullmatch(repository_sha) is not None,
        _LOWER_HEX_64.fullmatch(manifest_sha256) is not None,
        profile in EXPECTED_PROFILES,
        lineage == "hosted-legacy-v1",
        fingerprint_algorithm == TARGET_FINGERPRINT_ALGORITHM,
        _LOWER_HEX_64.fullmatch(fingerprint) is not None,
        _TIMESTAMP.fullmatch(migration_timestamp) is not None,
        _LOWER_HEX_64.fullmatch(expected_catalog_digest) is not None,
    )
    if not all(format_checks):
        raise PreflightContractError(PERMIT_INVALID)
    binding_checks = (
        manifest_sha256 == manifest.sha256,
        expected_catalog_digest == manifest.catalog_digest_for_profile(profile),
        migration_timestamp in {entry.timestamp for entry in manifest.migrations_for_profile(profile)},
    )
    if not all(binding_checks):
        raise PreflightContractError(PERMIT_INVALID)
    return PreflightPermit(
        repository_sha,
        manifest_sha256,
        profile,
        lineage,
        fingerprint,
        migration_timestamp,
        expected_catalog_digest,
    )


def load_preflight_permit(
    path: Path | str,
    manifest: LedgerManifest,
    *,
    now: datetime | None = None,
) -> PreflightPermit:
    """Load and validate one protected, current, one-marker permit."""
    document = _protected_permit_document(Path(path))
    _validate_permit_envelope(document)
    _validate_permit_window(document, now)
    return _validated_permit_binding(document, manifest)


@contextmanager
def _exclusive_control_file_lock(handle: BinaryIO):
    """Hold one non-blocking exclusive lock on a protected control file."""
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]

            def unlock() -> None:
                """Release the non-blocking Windows control-file lock."""
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]

        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]

            def unlock() -> None:
                """Release the non-blocking POSIX control-file lock."""
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]

    except (ImportError, OSError) as exc:
        raise PreflightContractError(PERMIT_INVALID) from exc
    try:
        yield
    finally:
        with suppress(OSError):
            unlock()


def _validated_collection_authorization(
    document: Mapping[str, object], manifest: LedgerManifest, now: datetime | None, scope: str = COLLECTION_SCOPE
) -> CollectionAuthorization:
    """Validate the exact approved collection scope and its bounded target binding."""
    if set(document) != _COLLECTION_AUTHORIZATION_KEYS:
        raise PreflightContractError(PERMIT_INVALID)
    operator = document["operator"]
    ratifier = document["ratifier"]
    checks = (
        document["version"] == COLLECTION_AUTHORIZATION_VERSION,
        document["state"] == "unused",
        document["profile"] == COLLECTION_PROFILE,
        document["lineage"] == COLLECTION_LINEAGE,
        document["migration_timestamp"] == COLLECTION_MARKER,
        document["target_fingerprint_algorithm"] == TARGET_FINGERPRINT_ALGORITHM,
        isinstance(operator, str) and bool(operator.strip()) and operator == operator.strip(),
        isinstance(ratifier, str) and bool(ratifier.strip()) and ratifier == ratifier.strip(),
        document["scope"] == scope,
    )
    if not all(checks):
        raise PreflightContractError(PERMIT_INVALID)
    _validate_permit_window(document, now)
    names = (
        "repository_sha",
        "manifest_sha256",
        "profile",
        "lineage",
        "target_fingerprint",
        "migration_timestamp",
        "expected_catalog_digest",
    )
    values = tuple(document[name] for name in names)
    if not all(isinstance(value, str) for value in values):
        raise PreflightContractError(PERMIT_INVALID)
    repository_sha, manifest_sha256, profile, lineage, fingerprint, timestamp, expected_digest = map(str, values)
    format_checks = (
        _LOWER_HEX_40.fullmatch(repository_sha) is not None,
        manifest_sha256 == manifest.sha256,
        profile == COLLECTION_PROFILE,
        lineage == COLLECTION_LINEAGE,
        _LOWER_HEX_64.fullmatch(fingerprint) is not None,
        timestamp == COLLECTION_MARKER,
        _LOWER_HEX_64.fullmatch(expected_digest) is not None,
        expected_digest == manifest.catalog_digest_for_profile(COLLECTION_PROFILE),
        timestamp in {entry.timestamp for entry in manifest.migrations_for_profile(COLLECTION_PROFILE)},
    )
    if not all(format_checks):
        raise PreflightContractError(PERMIT_INVALID)
    return CollectionAuthorization(
        repository_sha,
        manifest_sha256,
        profile,
        lineage,
        fingerprint,
        timestamp,
        expected_digest,
        str(operator),
        str(ratifier),
        str(document["approved_at"]),
        str(document["expires_at"]),
    )


def _read_collection_control(path: Path) -> tuple[Mapping[str, object], os.stat_result]:
    """Read one protected, unaliased control file while holding its sidecar lock."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        metadata = os.fstat(descriptor)
        _validate_collection_file(metadata)
        if metadata.st_nlink != 1:
            raise PreflightContractError(PERMIT_INVALID)
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            return _decode_permit_document(handle), metadata
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _validate_collection_file(metadata: os.stat_result) -> None:
    """Require a regular file with owner-only permissions on POSIX."""
    if not stat.S_ISREG(metadata.st_mode):
        raise PreflightContractError(PERMIT_INVALID)
    if os.name != "nt" and (
        stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_uid != getattr(os, "geteuid", lambda: 0)()
    ):
        raise PreflightContractError(PERMIT_INVALID)


def _sync_collection_directory(directory: Path) -> None:
    """Persist the authorization rename on POSIX."""
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _replace_collection_control(path: Path, metadata: os.stat_result, payload: bytes) -> None:
    """Durably replace the control file with its consumed record under the lock."""
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        if os.name != "nt":
            os.chmod(temporary_path, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            if handle.write(payload) != len(payload):
                raise OSError("authorization state update was incomplete")
            handle.flush()
            os.fsync(handle.fileno())
        current = os.stat(path, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (metadata.st_dev, metadata.st_ino):
            raise PreflightContractError(PERMIT_INVALID)
        os.replace(temporary_path, path)
        _sync_collection_directory(path.parent)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        with suppress(OSError):
            temporary_path.unlink()


def _consume_authorization_file(
    path: Path | str,
    manifest: LedgerManifest,
    expected: CollectionAuthorization | None,
    options: tuple[datetime | None, str],
) -> CollectionAuthorization:
    """Atomically spend one protected authorization file under an exclusive lock."""
    now, scope = options
    control_path = _resolved_permit_path(Path(path))
    lock_path = control_path.with_name(f".{control_path.name}.lock")
    lock_descriptor = -1
    try:
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        lock_descriptor = os.open(lock_path, flags, 0o600)
        _validate_collection_file(os.fstat(lock_descriptor))
        with os.fdopen(lock_descriptor, "r+b") as lock_handle:
            lock_descriptor = -1
            with _exclusive_control_file_lock(lock_handle):
                document, metadata = _read_collection_control(control_path)
                authorization = _validated_collection_authorization(document, manifest, now, scope)
                if expected is not None and authorization != expected:
                    raise PreflightContractError(PERMIT_INVALID)
                consumed = dict(document, state="consumed")
                payload = json.dumps(consumed, sort_keys=True, separators=(",", ":")).encode("utf-8")
                _replace_collection_control(control_path, metadata, payload)
                return authorization
    except (OSError, ValueError) as exc:
        raise PreflightContractError(PERMIT_INVALID) from exc
    finally:
        if lock_descriptor >= 0:
            with suppress(OSError):
                os.close(lock_descriptor)


def consume_collection_authorization(
    path: Path | str,
    manifest: LedgerManifest,
    expected: CollectionAuthorization | None = None,
    *,
    now: datetime | None = None,
) -> CollectionAuthorization:
    """Atomically spend one protected Stage 1 collection authorization before connecting."""
    return _consume_authorization_file(path, manifest, expected, (now, COLLECTION_SCOPE))


def consume_diagnostic_authorization(
    path: Path | str,
    manifest: LedgerManifest,
    expected: CollectionAuthorization | None = None,
    *,
    now: datetime | None = None,
) -> CollectionAuthorization:
    """Atomically spend one protected catalog diagnostic authorization before connecting."""
    return _consume_authorization_file(path, manifest, expected, (now, CATALOG_DIAGNOSTIC_SCOPE))


def load_collection_authorization(
    path: Path | str, manifest: LedgerManifest, *, now: datetime | None = None, scope: str = COLLECTION_SCOPE
) -> CollectionAuthorization:
    """Validate one unused collection authorization without consuming it."""
    document = _protected_permit_document(Path(path))
    return _validated_collection_authorization(document, manifest, now, scope)


def _repository_sha() -> str:
    """Return the exact checked-out repository head only from a clean worktree."""
    git_environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    try:
        head_result = subprocess.run(  # nosec B603 - fixed Git argument array
            ("git", "rev-parse", "--verify", "HEAD"),
            cwd=REPOSITORY_ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
            env=git_environment,
        )
        status_result = subprocess.run(  # nosec B603 - fixed Git argument array
            ("git", "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"),
            cwd=REPOSITORY_ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
            env=git_environment,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PreflightContractError(REPOSITORY_HEAD_MISMATCH) from exc
    value = head_result.stdout.strip()
    checks = (
        head_result.returncode == 0,
        _LOWER_HEX_40.fullmatch(value) is not None,
        status_result.returncode == 0,
        not status_result.stdout,
    )
    if not all(checks):
        raise PreflightContractError(REPOSITORY_HEAD_MISMATCH)
    return value


def _query_parameters(query: str) -> dict[str, str]:
    """Parse a duplicate-free URL query."""
    pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True)
    parameters: dict[str, str] = {}
    for key, value in pairs:
        if key in parameters:
            raise TargetIdentityError()
        parameters[key] = value
    return parameters


def _parsed_supabase_route(database_url: str) -> tuple[SplitResult, str, str, dict[str, str]]:
    """Parse and validate the fixed PostgreSQL route surface."""
    try:
        if not database_url or database_url != database_url.strip():
            raise TargetIdentityError()
        parsed = urlsplit(database_url)
        if parsed.scheme not in ("postgres", "postgresql", "postgresql+psycopg2"):
            raise TargetIdentityError()
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
        username = unquote(parsed.username or "")
        password = parsed.password
        database = unquote(parsed.path.removeprefix("/"))
        parameters = _query_parameters(parsed.query)
    except TargetIdentityError:
        raise
    except ValueError as exc:
        raise TargetIdentityError() from exc
    checks = (
        not parsed.fragment,
        port == 5432,
        bool(username),
        password not in (None, ""),
        database == "postgres",
        set(parameters) == {"sslmode", "sslrootcert"},
        parameters.get("sslmode") == "verify-full",
    )
    if not all(checks):
        raise TargetIdentityError()
    return parsed, host, username, parameters


def _project_ref_for_route(host: str, username: str) -> str:
    """Extract one protected project reference from an approved route shape."""
    direct = _DIRECT_HOST.fullmatch(host)
    if direct is not None:
        project_ref = direct.group("ref")
    else:
        pooler = _POOLER_HOST.fullmatch(host)
        if pooler is None or "." not in username:
            raise TargetIdentityError()
        project_ref = username.rsplit(".", 1)[1]
    if not _PROJECT_REF.fullmatch(project_ref):
        raise TargetIdentityError()
    return project_ref


def _supabase_route_identity(database_url: str) -> RouteIdentity:
    """Require documented direct/session-pooler routing with verified TLS."""
    parsed, host, username, parameters = _parsed_supabase_route(database_url)
    _validate_trust_root(parameters["sslrootcert"])
    project_ref = _project_ref_for_route(host, username)
    normalized_url = urlunsplit(("postgresql", parsed.netloc, parsed.path, parsed.query, ""))
    return RouteIdentity(normalized_url, project_ref)


def _validate_trust_root(value: str) -> None:
    """Require one normalized regular CA file that unprivileged users cannot replace in place."""
    try:
        root_certificate = Path(value)
        if not root_certificate.is_absolute() or ".." in root_certificate.parts:
            raise TargetIdentityError()
        resolved_certificate = root_certificate.resolve(strict=True)
        if resolved_certificate != root_certificate:
            raise TargetIdentityError()
        metadata = root_certificate.lstat()
        parent_metadata = root_certificate.parent.stat()
    except TargetIdentityError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise TargetIdentityError() from exc
    permitted_owners = {getattr(os, "geteuid", lambda: 0)(), 0} if os.name != "nt" else set()
    checks = (
        stat.S_ISREG(metadata.st_mode),
        not metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH),
        os.name == "nt" or metadata.st_uid in permitted_owners,
        os.name == "nt" or parent_metadata.st_uid in permitted_owners,
        not parent_metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH),
    )
    if not all(checks):
        raise TargetIdentityError()


def _read_only_url(route: RouteIdentity) -> str:
    """Force server-side default read-only transactions for helper connections."""
    parsed = urlsplit(route.database_url)
    parameters = _query_parameters(parsed.query)
    parameters["options"] = "-c default_transaction_read_only=on"
    query = urlencode(parameters, quote_via=quote)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, ""))


def _prove_live_database_identity(connection, route: RouteIdentity, target: PlannedTarget) -> None:
    """Read and bind the connected database-instance OID inside one read-only transaction."""
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '10s'")
        cursor.execute(
            "SELECT database.oid::text FROM pg_catalog.pg_database AS database "
            "WHERE database.datname = pg_catalog.current_database()"
        )
        rows = cursor.fetchall()
    connection.rollback()
    if len(rows) != 1 or len(rows[0]) != 1:
        raise TargetIdentityError()
    database_id = str(rows[0][0])
    if not database_id.isascii() or not database_id.isdecimal() or int(database_id) <= 0:
        raise TargetIdentityError()
    identity = (TARGET_ADAPTER_ID, route.project_ref, database_id)
    if identity != target.canonical_identity or target_fingerprint(*identity) != target.fingerprint:
        raise TargetIdentityError()


def _discard_identity_connection(connection) -> None:
    """Best-effort rollback and close after identity proof fails."""
    if connection is None:
        return
    with suppress(Exception):
        connection.rollback()
    with suppress(Exception):
        connection.close()


def _connect_verified(
    route: RouteIdentity, target: PlannedTarget, before_connection=None, *, route_label: str | None = None
):
    """Open a read-only connection and report sanitized failures by verification stage."""
    try:
        import psycopg2  # type: ignore[import-untyped]
    except ImportError:
        raise _ConnectionVerificationError(CONNECTION_OPEN_FAILED, route_label) from None

    if before_connection is not None:
        try:
            before_connection()
        except (PreflightContractError, TargetIdentityError):
            raise
        except Exception:  # noqa: BLE001 - guard failures map to a fixed target-identity diagnostic
            raise TargetIdentityError() from None

    try:
        connection = psycopg2.connect(route.database_url, connect_timeout=10)
    except Exception:
        raise _ConnectionVerificationError(CONNECTION_OPEN_FAILED, route_label) from None

    try:
        connection.set_session(readonly=True, autocommit=False)
    except Exception:  # noqa: BLE001 - provider identity errors remain sanitized
        _discard_identity_connection(connection)
        raise _ConnectionVerificationError(READ_ONLY_SESSION_SETUP_FAILED, route_label) from None

    try:
        _prove_live_database_identity(connection, route, target)
    except (PreflightContractError, TargetIdentityError):
        _discard_identity_connection(connection)
        raise
    except Exception:
        _discard_identity_connection(connection)
        raise _ConnectionVerificationError(LIVE_IDENTITY_VERIFICATION_FAILED, route_label) from None
    return connection


def _verified_target(
    manifest: LedgerManifest,
    permit: PreflightPermit | CollectionAuthorization,
    binding_path: Path,
    inspection_route: RouteIdentity,
) -> PlannedTarget:
    """Resolve exactly one protected hosted target selected by the permit."""
    bindings = tuple(
        binding
        for binding in load_target_bindings(binding_path, manifest)
        if binding.fingerprint == permit.target_fingerprint
    )
    if not bindings:
        raise TargetIdentityError()
    database_urls = {binding.logical_target: inspection_route.database_url for binding in bindings}
    plan = resolve_target_plan(binding_path, manifest, database_urls)
    if len(plan) != 1:
        raise TargetIdentityError()
    target = plan[0]
    adapter_id = target.canonical_identity[0] if target.canonical_identity else None
    checks = (
        target.profile == permit.profile,
        target.lineage == permit.lineage,
        target.execution_class == "hosted",
        target.fingerprint == permit.target_fingerprint,
        adapter_id == TARGET_ADAPTER_ID,
    )
    if not all(checks):
        raise TargetIdentityError()
    return target


def _runtime_routes(target: PlannedTarget) -> dict[str, RouteIdentity]:
    """Load every profile-required runtime route from the protected environment."""
    routes: dict[str, RouteIdentity] = {}
    for component in EXPECTED_PROFILES[target.profile]:
        value = os.environ.get(RUNTIME_DATABASE_URL_ENVS[component])
        if value is None:
            raise TargetIdentityError()
        routes[component] = _supabase_route_identity(value)
    return routes


def _prove_route(
    route: RouteIdentity, target: PlannedTarget, before_connection=None, *, route_label: str | None = None
) -> None:
    """Prove one route and close its read-only identity transaction."""
    connection = _connect_verified(route, target, before_connection, route_label=route_label)
    try:
        connection.close()
    except Exception as exc:  # noqa: BLE001 - cleanup is a required preflight invariant
        raise PreflightContractError(EVALUATION_INCOMPLETE) from exc


def _import_api_database(read_only_url: str) -> ModuleType:
    """Load auth helpers when standalone preflight has no application URL."""
    imported = sys.modules.get("api.database")
    if isinstance(imported, ModuleType):
        return imported

    from src.config.settings import get_settings

    previous_database_url = os.environ.get("DATABASE_URL")
    previous_environment = os.environ.get("ENV")
    os.environ["DATABASE_URL"] = read_only_url
    os.environ["ENV"] = "test"
    get_settings.cache_clear()
    try:
        return importlib.import_module("api.database")
    finally:
        if previous_database_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous_database_url
        if previous_environment is None:
            os.environ.pop("ENV", None)
        else:
            os.environ["ENV"] = previous_environment
        get_settings.cache_clear()


def _is_shared_physical_target(route_a: RouteIdentity | None, route_b: RouteIdentity | None) -> bool:
    """Determine whether two route identities demonstrate an explicitly shared physical target.

    In the Supabase route adapter model, RouteIdentity instances are constrained by
    _parsed_supabase_route to port 5432 and database 'postgres'. Two routes that share
    a non-empty project_ref and the same physical database path target the same physical database.
    """
    if route_a is None or route_b is None:
        return False
    if not route_a.project_ref or not route_b.project_ref:
        return False
    if route_a.project_ref != route_b.project_ref:
        return False
    path_a = unquote(urlsplit(route_a.database_url).path).strip("/")
    path_b = unquote(urlsplit(route_b.database_url).path).strip("/")
    return bool(path_a and path_b and path_a == path_b)


def _retained_target_identity(identity, route, target, expected_identity=None):
    """Bind each retained session to the permit's project/OID and inspection cluster."""
    if target is not None:
        canonical = (TARGET_ADAPTER_ID, route.project_ref, str(identity.database_oid))
        if canonical != target.canonical_identity or target_fingerprint(*canonical) != target.fingerprint:
            raise TargetIdentityError()
        if identity.database_name != unquote(urlsplit(route.database_url).path).lstrip("/"):
            raise TargetIdentityError()
    if expected_identity is not None and identity != expected_identity:
        raise TargetIdentityError()


def _psycopg_database_identity(connection, *, route_label: str | None = "inspection"):
    """Read cluster and database identity from a retained DBAPI session."""
    from src.data.postgresql_topology import validated_database_identity

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT control.system_identifier::text, database.oid::bigint, database.datname "
                "FROM pg_catalog.pg_control_system() AS control JOIN pg_catalog.pg_database AS database "
                "ON database.datname = pg_catalog.current_database()"
            )
            rows = cursor.fetchall()
        return validated_database_identity(rows)
    except Exception:
        raise _ConnectionVerificationError(LIVE_IDENTITY_VERIFICATION_FAILED, route_label) from None


@contextmanager
def _verified_auth_connection(routes, target=None, expected_identity=None, before_connection=None):
    """Keep auth catalog checks on the exact permit-proved session."""
    route = routes.get("auth")
    if route is None or target is None:
        yield None
        return
    connection = _connect_verified(route, target, before_connection, route_label="auth")
    try:
        identity = _psycopg_database_identity(connection, route_label="auth")
        _retained_target_identity(identity, route, target, expected_identity)
        yield connection
        if _psycopg_database_identity(connection, route_label="auth") != identity:
            raise TargetIdentityError()
    finally:
        connection.close()


def _runtime_database_identity(connection, route_label: str):
    """Read a retained runtime identity and preserve its sanitized route diagnostic."""
    from src.data.postgresql_topology import read_database_identity

    try:
        return read_database_identity(connection)
    except Exception:  # noqa: BLE001 - provider identity errors use fixed diagnostics
        raise _ConnectionVerificationError(LIVE_IDENTITY_VERIFICATION_FAILED, route_label) from None


@contextmanager
def _verified_non_auth_connections(routes, target=None, expected_identity=None, before_connection=None):
    """Hold identity-proved runtime sessions through their catalog verification."""
    from sqlalchemy.exc import DBAPIError

    from src.data.database import create_engine_from_url
    from src.data.postgresql_topology import same_database

    with ExitStack() as stack:
        sessions = {}
        identities = {}
        for component in ("graph", "coordination"):
            route = routes.get(component)
            if route is None:
                continue
            engine = create_engine_from_url(_read_only_url(route))
            stack.callback(engine.dispose)
            if before_connection is not None:
                before_connection()
            try:
                connection = stack.enter_context(engine.connect())
            except DBAPIError:
                raise _ConnectionVerificationError(CONNECTION_OPEN_FAILED, component) from None
            sessions[component] = (engine, connection)
            identities[component] = _runtime_database_identity(connection, component)
            _retained_target_identity(identities[component], route, target, expected_identity)
        combined = (
            "graph" in identities
            and "coordination" in identities
            and same_database(identities["graph"], identities["coordination"])
        )
        if combined and not _is_shared_physical_target(routes.get("graph"), routes.get("coordination")):
            raise TargetIdentityError()
        yield sessions, combined
        for component, (_, connection) in sessions.items():
            if _runtime_database_identity(connection, component) != identities[component]:
                raise TargetIdentityError()


def _runtime_compatibility(
    route: RouteIdentity,
    component: str,
    *,
    combined_topology: bool | None = None,
    verified_session=None,
    auth_connection=None,
) -> None:
    """Run one component runtime's schema/catalog checks through its own credential."""
    from src.data.database import SchemaCompatibilityError, create_engine_from_url, verify_database_schema

    engine = None
    try:
        read_only_url = _read_only_url(route)
        if component in {"graph", "coordination"}:
            engine = verified_session[0] if verified_session else create_engine_from_url(read_only_url)
            verify_database_schema(
                engine,
                required_capabilities={component},
                combined_topology=combined_topology,
                **({"verification_connection": verified_session[1]} if verified_session else {}),
            )
        elif component == "auth":
            api_database = _import_api_database(read_only_url)
            with api_database.bind_database_url(read_only_url):
                api_database.verify_schema_compatibility(
                    **({"verification_connection": auth_connection} if auth_connection else {})
                )
                api_database.verify_runtime_access_catalog(
                    **({"verification_connection": auth_connection} if auth_connection else {})
                )
        else:
            raise RuntimeCheckUnavailable()
    except SchemaCompatibilityError as exc:
        raise RuntimeCompatibilityMismatch() from exc
    except Exception as exc:  # noqa: BLE001 - unavailable dependency/catalog is a bounded result
        raise RuntimeCheckUnavailable() from exc
    finally:
        if engine is not None and verified_session is None:
            engine.dispose()


def _runtime_routes_compatible(
    routes: Mapping[str, RouteIdentity], target=None, expected_identity=None, before_connection=None
) -> None:
    """Require compatibility through identity-proved runtime credentials."""
    with (
        _verified_auth_connection(routes, target, expected_identity, before_connection) as auth_connection,
        _verified_non_auth_connections(routes, target, expected_identity, before_connection) as (sessions, combined),
    ):
        for component in COMPONENT_ORDER:
            route = routes.get(component)
            if route is not None:
                _runtime_compatibility(
                    route,
                    component,
                    combined_topology=combined,
                    **({"auth_connection": auth_connection} if auth_connection is not None else {}),
                    **({"verified_session": sessions[component]} if component in sessions else {}),
                )


def _group_non_auth_routes(
    routes: Mapping[str, RouteIdentity],
) -> tuple[tuple[RouteIdentity, set[str]], ...]:
    """Group identical graph/coordination credentials for one authority check."""
    grouped: dict[str, tuple[RouteIdentity, set[str]]] = {}
    for component in ("graph", "coordination"):
        route = routes.get(component)
        if route is None:
            continue
        previous = grouped.get(route.database_url)
        if previous is None:
            grouped[route.database_url] = (route, {component})
        else:
            previous[1].add(component)
    return tuple(grouped.values())


def _runtime_authority(
    routes: Mapping[str, RouteIdentity], target=None, expected_identity=None, before_connection=None
) -> str:
    """Verify each configured runtime login has only its required capability."""
    from src.data.database import (
        SchemaCompatibilityError,
        verify_runtime_database_authority,
    )
    from src.data.postgresql_topology import RuntimeIdentityUnavailable

    try:
        auth_route = routes.get("auth")
        if auth_route is not None:
            read_only_url = _read_only_url(auth_route)
            api_database = _import_api_database(read_only_url)
            with (
                _verified_auth_connection(routes, target, expected_identity, before_connection) as connection,
                api_database.bind_database_url(read_only_url),
            ):
                api_database.verify_runtime_authority(**({"verification_connection": connection} if connection else {}))
        with _verified_non_auth_connections(routes, target, expected_identity, before_connection) as (
            sessions,
            combined,
        ):
            for _route, capabilities in _group_non_auth_routes(routes):
                if len(capabilities) > 1 and not combined:
                    raise TargetIdentityError()
                component = "graph" if "graph" in capabilities else "coordination"
                engine, connection = sessions[component]
                verify_runtime_database_authority(
                    engine,
                    required_capabilities=capabilities,
                    combined_topology=combined,
                    verification_connection=connection,
                )
    except RuntimeIdentityUnavailable:
        return NOT_EVALUATED
    except TargetIdentityError:
        raise
    except PreflightContractError:
        raise
    except SchemaCompatibilityError:
        return CHECK_DRIFT
    except Exception:  # noqa: BLE001 - dependency/provider failures are not proof of drift
        return NOT_EVALUATED
    return CHECK_PASSED


def assert_allowed_preflight_command(command: Sequence[str], target: PlannedTarget) -> None:
    """Allow only exact, explicit, read-only Supabase migration-list execution."""
    tokens = tuple(command)
    lowered = tuple(token.lower() for token in tokens)
    forbidden = {"--linked", "--project-ref", "--local", "--password", "--dry-run"}
    if any(token in forbidden for token in lowered):
        raise SupabaseCliError("Supabase preflight command is forbidden")
    fixed_shape = all(
        (
            len(tokens) == 9,
            lowered[:1] == ("--workdir",),
            bool(tokens[1:2] and tokens[1]),
            lowered[2:8] == ("--yes", "--output-format", "json", "migration", "list", "--db-url"),
            tokens[8:] == (target.database_url,),
        )
    )
    if not fixed_shape:
        raise SupabaseCliError("Supabase preflight command is outside the read-only allowlist")


def _migration_list_rows(stdout: str) -> tuple[tuple[str, str], ...] | None:
    """Parse only the bounded local/remote fields from pinned CLI JSON."""
    try:
        payload = json.loads(stdout)
        if not isinstance(payload, dict):
            raise ValueError("non-object payload")
        data = payload.get("data")
        rows = data["migrations"] if isinstance(data, dict) else payload["migrations"]
        if not isinstance(rows, list):
            raise ValueError("non-list migrations")
        actual: list[tuple[str, str]] = []
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"local", "remote", "time"}:
                raise ValueError("malformed migration row")
            values = (row["local"], row["remote"], row["time"])
            if not all(isinstance(value, str) for value in values):
                raise ValueError("non-string migration values")
            actual.append((str(values[0]), str(values[1])))
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None
    return tuple(actual)


def _migration_parity(
    target: PlannedTarget,
    migration: MigrationEntry,
    expected_history: tuple[tuple[str, str], ...],
) -> tuple[str, int]:
    """Compare pinned CLI local/remote history for exactly one permitted marker."""
    cli_path = _resolve_supabase_cli()
    with disposable_migration_projection((migration,)) as workdir:
        state_directory = Path(tempfile.mkdtemp(prefix="fardb-cq03d-supabase-home-"))
        try:
            environment = _sanitized_cli_environment(state_directory)
            require_pinned_supabase_cli(cli_path, environment)
            command = (
                cli_path,
                "--workdir",
                str(workdir),
                "--yes",
                "--output-format",
                "json",
                "migration",
                "list",
                "--db-url",
                target.database_url,
            )
            assert_allowed_preflight_command(command[1:], target)
            result = _run_cli(command, environment, timeout_seconds=60)
            if result.returncode != 0:
                return NOT_EVALUATED, 0
            actual = _migration_list_rows(result.stdout)
            if actual is None:
                return NOT_EVALUATED, 0
            expected = [("", timestamp) for timestamp, _name in expected_history]
            expected.append((migration.timestamp, ""))
            state = CHECK_PASSED if sorted(actual) == sorted(expected) else CHECK_DRIFT
            _assert_projection_has_no_link_state(workdir)
            return state, len(actual)
        finally:
            try:
                shutil.rmtree(state_directory)
            except OSError as exc:
                raise PreflightContractError(EVALUATION_INCOMPLETE) from exc


def _report_status(drift_status: str, authority: str, parity: str) -> tuple[str, tuple[str, ...]]:
    """Select overall status without masking an unavailable required check."""
    if drift_status != PASS:
        return drift_status, ()
    if authority == NOT_EVALUATED:
        return EVALUATION_INCOMPLETE, (REQUIRED_CHECK_NOT_EVALUATED,)
    if authority == CHECK_DRIFT:
        return DRIFT_DETECTED, (RUNTIME_AUTHORITY_MISMATCH,)
    reasons: list[str] = []
    if parity == NOT_EVALUATED:
        return EVALUATION_INCOMPLETE, (MIGRATION_PARITY_UNAVAILABLE,)
    if parity == CHECK_DRIFT:
        reasons.append(MIGRATION_PARITY_MISMATCH)
    return (DRIFT_DETECTED, tuple(reasons)) if reasons else (PASS, ())


def _evaluate_verified_drift(
    inspection_route: RouteIdentity,
    runtime_routes: Mapping[str, RouteIdentity],
    target: PlannedTarget,
    manifest: LedgerManifest,
    permit: PreflightPermit | CollectionAuthorization,
    expected_identity=None,
    before_connection=None,
) -> DriftReport:
    """Prove every route and evaluate drift while always closing inspection access."""
    inspection_connection = _connect_verified(inspection_route, target, before_connection, route_label="inspection")
    try:
        inspection_identity = _psycopg_database_identity(inspection_connection, route_label="inspection")
        _retained_target_identity(inspection_identity, inspection_route, target, expected_identity)
        for component, route in runtime_routes.items():
            _prove_route(route, target, before_connection, route_label=component)
        try:
            inspection_connection.rollback()
        except Exception as exc:  # noqa: BLE001 - release the identity transaction before the evidence snapshot
            raise PreflightContractError(EVALUATION_INCOMPLETE) from exc
        identity_failure: TargetIdentityError | None = None
        authorization_failure: PreflightContractError | None = None

        def runtime_check() -> None:
            """Preserve identity and authorization failures the evaluator would downgrade."""
            nonlocal identity_failure, authorization_failure
            try:
                _runtime_routes_compatible(runtime_routes, target, inspection_identity, before_connection)
            except PreflightContractError as exc:
                if exc.reason_code != PERMIT_INVALID:
                    raise
                authorization_failure = exc
                raise RuntimeCheckUnavailable("runtime authorization expired") from exc
            except TargetIdentityError as exc:
                identity_failure = exc
                raise RuntimeCheckUnavailable("runtime identity verification failed") from exc

        drift = evaluate_profile_drift(
            inspection_connection,
            manifest,
            target.profile,
            target.lineage,
            target.execution_class,
            runtime_check=runtime_check,
            adoption_timestamp=permit.migration_timestamp,
        )
        if identity_failure is not None:
            raise identity_failure
        if authorization_failure is not None:
            raise authorization_failure
        return drift
    finally:
        try:
            inspection_connection.close()
        except Exception as exc:  # noqa: BLE001 - cleanup is a required preflight invariant
            raise PreflightContractError(EVALUATION_INCOMPLETE) from exc


def _evaluate_migration_parity(
    manifest: LedgerManifest,
    target: PlannedTarget,
    permit: PreflightPermit | CollectionAuthorization,
    drift_status: str,
    authority: str,
) -> tuple[str, int]:
    """Evaluate one permit-bound marker only after every earlier gate passes."""
    expected_history = expected_adoption_history(
        manifest,
        target.profile,
        target.lineage,
        permit.migration_timestamp,
    )
    if expected_history is None:
        raise PreflightContractError(PERMIT_INVALID)
    if drift_status != PASS or authority != CHECK_PASSED:
        return NOT_EVALUATED, 0
    if _repository_sha() != permit.repository_sha:
        raise PreflightContractError(REPOSITORY_HEAD_MISMATCH)
    migration = next(
        (
            entry
            for entry in manifest.migrations_for_profile(target.profile)
            if entry.timestamp == permit.migration_timestamp
        ),
        None,
    )
    if migration is None:
        raise PreflightContractError(PERMIT_INVALID)
    return _migration_parity(target, migration, expected_history)


def run_preflight(permit_path: Path | str) -> PreflightReport:
    """Execute CQ-03D-01 with no caller-overridable connector or subprocess runner."""
    manifest = load_and_validate_manifest()
    permit = load_preflight_permit(permit_path, manifest)
    repository_sha = _repository_sha()
    if permit.repository_sha != repository_sha:
        raise PreflightContractError(REPOSITORY_HEAD_MISMATCH)
    binding_value = os.environ.get(TARGET_BINDINGS_ENV)
    inspection_value = os.environ.get(INSPECTION_DATABASE_URL_ENV)
    if not binding_value or not inspection_value:
        raise TargetIdentityError()
    binding_path = Path(binding_value)
    inspection_route = _supabase_route_identity(inspection_value)
    target = _verified_target(manifest, permit, binding_path, inspection_route)
    runtime_routes = _runtime_routes(target)
    identity_connection = _connect_verified(inspection_route, target, route_label="inspection")
    try:
        planned_identity = _psycopg_database_identity(identity_connection, route_label="inspection")
        _retained_target_identity(planned_identity, inspection_route, target)
    finally:
        identity_connection.close()
    drift = _evaluate_verified_drift(inspection_route, runtime_routes, target, manifest, permit, planned_identity)
    authority = _runtime_authority(runtime_routes, target, planned_identity)
    parity, parity_row_count = _evaluate_migration_parity(manifest, target, permit, drift.status, authority)

    if _repository_sha() != permit.repository_sha:
        raise PreflightContractError(REPOSITORY_HEAD_MISMATCH)

    status, preflight_reasons = _report_status(drift.status, authority, parity)
    reasons = tuple(sorted(set(drift.reason_codes + preflight_reasons)))
    evaluated = 1 + drift.evaluated_check_count + int(authority != NOT_EVALUATED) + int(parity != NOT_EVALUATED)
    return PreflightReport(
        status=status,
        reason_codes=reasons,
        repository_sha=repository_sha,
        manifest_sha256=manifest.sha256,
        profile=target.profile,
        lineage=target.lineage,
        target_fingerprint_algorithm=TARGET_FINGERPRINT_ALGORITHM,
        target_fingerprint=target.fingerprint,
        migration_timestamp=permit.migration_timestamp,
        identity=CHECK_PASSED,
        history=drift.history,
        catalog=drift.catalog,
        runtime_compatibility=drift.runtime_compatibility,
        runtime_authority=authority,
        required_check_count=drift.required_check_count + 3,
        evaluated_check_count=evaluated,
        application_owned_count=drift.application_owned_count,
        provider_owned_count=drift.provider_owned_count,
        protected_legacy_count=drift.protected_legacy_count,
        restricted_helper_count=drift.restricted_helper_count,
        unknown_count=drift.unknown_count,
        expected_catalog_digest=drift.expected_catalog_digest,
        actual_catalog_digest=drift.actual_catalog_digest,
        migration_parity=parity,
        parity_row_count=parity_row_count,
    )


def _assemble_collection_report(
    manifest: LedgerManifest,
    authorization: CollectionAuthorization,
    target: PlannedTarget,
    drift: DriftReport,
    authority: str,
) -> CollectionReport:
    """Classify collected evidence and assemble the bounded public report."""
    collection_reasons: tuple[str, ...]
    if drift.status != PASS:
        status, collection_reasons = drift.status, ()
    elif authority == NOT_EVALUATED:
        status, collection_reasons = EVALUATION_INCOMPLETE, (REQUIRED_CHECK_NOT_EVALUATED,)
    elif authority == CHECK_DRIFT:
        status, collection_reasons = DRIFT_DETECTED, (RUNTIME_AUTHORITY_MISMATCH,)
    else:
        status, collection_reasons = PASS, ()
    reasons = tuple(sorted(set(drift.reason_codes + collection_reasons)))
    expected_history = expected_adoption_history(
        manifest, target.profile, target.lineage, authorization.migration_timestamp
    )
    history_timestamp_count = len(expected_history) if drift.history == CHECK_PASSED and expected_history else None
    evaluated = 1 + drift.evaluated_check_count + int(authority != NOT_EVALUATED)
    return CollectionReport(
        status=status,
        reason_codes=reasons,
        repository_sha=authorization.repository_sha,
        manifest_sha256=manifest.sha256,
        profile=target.profile,
        lineage=target.lineage,
        target_fingerprint_algorithm=TARGET_FINGERPRINT_ALGORITHM,
        target_fingerprint=target.fingerprint,
        migration_timestamp=authorization.migration_timestamp,
        identity=CHECK_PASSED,
        history=drift.history,
        catalog=drift.catalog,
        runtime_compatibility=drift.runtime_compatibility,
        runtime_authority=authority,
        required_check_count=drift.required_check_count + 2,
        evaluated_check_count=evaluated,
        history_timestamp_count=history_timestamp_count,
        application_owned_count=drift.application_owned_count,
        provider_owned_count=drift.provider_owned_count,
        protected_legacy_count=drift.protected_legacy_count,
        restricted_helper_count=drift.restricted_helper_count,
        unknown_count=drift.unknown_count,
        expected_catalog_digest=drift.expected_catalog_digest,
        actual_catalog_digest=drift.actual_catalog_digest,
    )


def run_collection(authorization_path: Path | str) -> CollectionReport:
    """Collect bounded CQ-03D evidence after atomically consuming its separate authorization."""
    manifest = load_and_validate_manifest()
    authorization = load_collection_authorization(authorization_path, manifest)
    repository_sha = _repository_sha()
    if authorization.repository_sha != repository_sha:
        raise PreflightContractError(REPOSITORY_HEAD_MISMATCH)
    binding_value = os.environ.get(TARGET_BINDINGS_ENV)
    inspection_value = os.environ.get(INSPECTION_DATABASE_URL_ENV)
    if not binding_value or not inspection_value:
        raise TargetIdentityError()
    binding_path = Path(binding_value)
    inspection_route = _supabase_route_identity(inspection_value)
    target = _verified_target(manifest, authorization, binding_path, inspection_route)
    runtime_routes = _runtime_routes(target)

    # Spend the one-use record only after all local checks and route parsing pass,
    # immediately before the first connection attempt. A race or changed record
    # fails closed without connecting.
    consumed = consume_collection_authorization(authorization_path, manifest, authorization)
    if consumed != authorization:
        raise PreflightContractError(PERMIT_INVALID)
    if _repository_sha() != authorization.repository_sha:
        raise PreflightContractError(REPOSITORY_HEAD_MISMATCH)

    def window_check() -> None:
        """Require approval to remain current immediately before each new connection."""
        _validate_permit_window(
            {"approved_at": authorization.approved_at, "expires_at": authorization.expires_at},
            now=None,
        )

    identity_connection = _connect_verified(inspection_route, target, window_check, route_label="inspection")
    try:
        planned_identity = _psycopg_database_identity(identity_connection, route_label="inspection")
        _retained_target_identity(planned_identity, inspection_route, target)
    finally:
        identity_connection.close()
    drift = _evaluate_verified_drift(
        inspection_route, runtime_routes, target, manifest, authorization, planned_identity, window_check
    )
    authority = (
        _runtime_authority(runtime_routes, target, planned_identity, window_check)
        if drift.status == PASS
        else NOT_EVALUATED
    )
    if _repository_sha() != authorization.repository_sha:
        raise PreflightContractError(REPOSITORY_HEAD_MISMATCH)

    return _assemble_collection_report(manifest, authorization, target, drift, authority)


def _diagnostic_output_path(path: Path) -> Path:
    """Require a fresh receipt name in private storage outside the repository."""
    if not path.is_absolute() or ".." in path.parts:
        raise PreflightContractError(PERMIT_INVALID)
    parent = path.parent.resolve(strict=True)
    mode = parent.stat()
    candidate = parent / path.name
    valid_parent = (
        os.name == "posix",
        parent == path.parent,
        not parent.is_relative_to(REPOSITORY_ROOT),
        mode.st_uid == os.geteuid(),
        stat.S_IMODE(mode.st_mode) == 0o700,
    )
    if not all(valid_parent) or candidate.exists() or candidate.is_symlink():
        raise PreflightContractError(PERMIT_INVALID)
    return candidate


def _write_diagnostic_receipt(path: Path, report: Mapping[str, object]) -> None:
    """Publish a complete owner-only receipt atomically without replacing existing evidence."""
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent) as handle:
        _validate_collection_file(os.fstat(handle.fileno()))
        json.dump(report, handle, sort_keys=True, separators=(",", ":"))
        handle.flush()
        os.fsync(handle.fileno())
        os.link(handle.name, path)
    _sync_collection_directory(path.parent)


def run_catalog_diagnostic(authorization_path: Path, output_path: Path) -> None:
    """Collect protected catalog metadata without using the Stage 1 or preflight entry points."""
    output = _diagnostic_output_path(output_path)
    manifest = load_and_validate_manifest()
    authorization = load_collection_authorization(authorization_path, manifest, scope=CATALOG_DIAGNOSTIC_SCOPE)
    repository_sha = _repository_sha()
    if repository_sha != authorization.repository_sha:
        raise PreflightContractError(REPOSITORY_HEAD_MISMATCH)
    binding_value = os.environ.get(TARGET_BINDINGS_ENV)
    inspection_value = os.environ.get(INSPECTION_DATABASE_URL_ENV)
    if not binding_value or not inspection_value:
        raise TargetIdentityError()
    route = _supabase_route_identity(inspection_value)
    target = _verified_target(manifest, authorization, Path(binding_value), route)

    def verify_window_and_spend() -> None:
        """Spend the diagnostic approval immediately before the single connection attempt."""
        if _repository_sha() != repository_sha:
            raise PreflightContractError(REPOSITORY_HEAD_MISMATCH)
        consume_diagnostic_authorization(authorization_path, manifest, authorization)
        _validate_permit_window(
            {"approved_at": authorization.approved_at, "expires_at": authorization.expires_at}, now=None
        )

    connection = _connect_verified(route, target, verify_window_and_spend, route_label="inspection")
    try:
        _validate_permit_window(
            {"approved_at": authorization.approved_at, "expires_at": authorization.expires_at}, now=None
        )
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute("SET LOCAL statement_timeout = '10s'")
            evidence = collect_legacy_catalog_evidence(cursor)
    finally:
        _discard_identity_connection(connection)
    if _repository_sha() != repository_sha:
        raise PreflightContractError(REPOSITORY_HEAD_MISMATCH)
    _write_diagnostic_receipt(
        output,
        {
            "repository_sha": repository_sha,
            "manifest_sha256": manifest.sha256,
            "target_fingerprint": target.fingerprint,
            "profile": target.profile,
            "lineage": target.lineage,
            "expected_catalog_digest": authorization.expected_catalog_digest,
            "collected_at": datetime.now(timezone.utc).isoformat(),
            "evidence": evidence,
        },
    )


def _build_parser() -> argparse.ArgumentParser:
    """Build the no-DSN command-line surface."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--permit-file", type=Path)
    parser.add_argument("--catalog-diagnostic-authorization-file", type=Path)
    parser.add_argument("--catalog-diagnostic-output", type=Path)
    parser.add_argument(
        "--collection-authorization-file",
        type=Path,
    )
    return parser


def _run_selected_stage(arguments: argparse.Namespace) -> CollectionReport | PreflightReport:
    """Select one stage, preferring an explicit option over environment defaults."""
    permit = arguments.permit_file
    collection = arguments.collection_authorization_file
    if permit is None and collection is None:
        permit = os.environ.get(PERMIT_FILE_ENV)
        collection = os.environ.get(COLLECTION_AUTHORIZATION_FILE_ENV)
    if collection is not None and permit is None:
        return run_collection(Path(collection))
    if permit is not None and collection is None:
        return run_preflight(Path(permit))
    raise PreflightContractError(PERMIT_INVALID)


def _dispatch_cli(arguments: argparse.Namespace) -> tuple[str, int]:
    """Execute the requested CLI mode and return (stdout_line, exit_code)."""
    diagnostic = arguments.catalog_diagnostic_authorization_file
    output = arguments.catalog_diagnostic_output
    if diagnostic is not None or output is not None:
        has_other_stage = arguments.permit_file is not None or arguments.collection_authorization_file is not None
        if diagnostic is None or output is None or has_other_stage:
            raise PreflightContractError(PERMIT_INVALID)
        run_catalog_diagnostic(diagnostic, output)
        return "CATALOG_DIAGNOSTIC_RECORDED", 0
    report = _run_selected_stage(arguments)
    return json.dumps(report.as_public_dict(), sort_keys=True, separators=(",", ":")), (
        0 if report.status == PASS else 1
    )


def _format_cli_error(exc: Exception) -> str:
    """Map an execution exception to a bounded public failure code."""
    if isinstance(exc, TargetIdentityError):
        message = TARGET_IDENTITY_INDETERMINATE
        if isinstance(exc, _ConnectionVerificationError):
            message += f" diagnostic={exc.category}"
            if exc.route_label is not None:
                message += f" route={exc.route_label}"
        return message
    if isinstance(exc, PreflightContractError):
        return exc.reason_code
    return EVALUATION_INCOMPLETE


def main(argv: Sequence[str] | None = None) -> int:
    """Emit only a bounded public report or a fixed failure code."""
    arguments = _build_parser().parse_args(argv)
    try:
        output_line, exit_code = _dispatch_cli(arguments)
    except Exception as exc:  # noqa: BLE001 - never expose provider exceptions or protected inputs
        print(_format_cli_error(exc), file=sys.stderr)
        return 1
    print(output_line)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
