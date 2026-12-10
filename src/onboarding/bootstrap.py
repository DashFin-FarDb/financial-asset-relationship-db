"""Operator and developer environment bootstrap and separation-of-duties seeding.

Validates runtime configuration (including the custom SQLite path pitfall documented
in ``AGENTS.md``) and idempotently seeds distinct proposer and acceptor/operator
principals so a newly bootstrapped environment can satisfy GRAC Invariant #12
(``proposer != acceptor``) without manual SQL edits.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

MIN_BOOTSTRAP_PASSWORD_LENGTH = 12
_PRINCIPAL_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{1,63}$")
_BAD_SQLITE_PREFIX = "sqlite:///./"

CheckSeverity = Literal["pass", "warn", "fail"]


@dataclass(frozen=True)
class EnvironmentCheckItem:
    """Single non-sensitive readiness check item produced during bootstrap inspection."""

    check_id: str
    severity: CheckSeverity
    summary: str
    remediation: str | None = None


@dataclass(frozen=True)
class BootstrapInspectionReport:
    """Aggregated non-sensitive runtime bootstrap readiness report."""

    ready: bool
    environment_mode: str
    separation_of_duties_configured: bool
    tenant_isolation_enforced: bool
    checks: tuple[EnvironmentCheckItem, ...]


@dataclass(frozen=True)
class DualPrincipalSeedResult:
    """Outcome of seeding distinct GRAC proposer and reviewer/operator principals."""

    tenant_id: str
    proposer_username: str
    reviewer_username: str
    separation_of_duties_verified: bool
    recommended_env_exports: dict[str, str]


def _parse_csv(raw_value: str | None) -> set[str]:
    """Parse a comma-separated list of usernames into a trimmed set."""
    if not raw_value:
        return set()
    return {part.strip() for part in raw_value.split(",") if part.strip()}


def _check_database_url(label: str, raw_url: str | None, checks: list[EnvironmentCheckItem]) -> None:
    """Inspect a database URL for presence and the known SQLite ``sqlite:///./`` pitfall."""
    value = (raw_url or "").strip()
    if not value:
        checks.append(
            EnvironmentCheckItem(
                check_id=f"{label.lower()}_configured",
                severity="fail" if label == "DATABASE_URL" else "warn",
                summary=f"{label} is not set.",
                remediation=(
                    f"Set {label} to 'sqlite:dev.db' (local relative), 'sqlite:///:memory:', "
                    "or a profile-scoped PostgreSQL URL."
                ),
            )
        )
        return

    if value.lower().startswith(_BAD_SQLITE_PREFIX):
        suggested = "sqlite:" + value[len(_BAD_SQLITE_PREFIX) :]
        checks.append(
            EnvironmentCheckItem(
                check_id=f"{label.lower()}_sqlite_resolver",
                severity="fail",
                summary=f"{label} uses '{_BAD_SQLITE_PREFIX}...', which resolves to a root filesystem path.",
                remediation=f"Use '{suggested}' for a repository-relative SQLite file or 'sqlite:////abs/path.db'.",
            )
        )
        return

    lower_value = value.lower()
    scheme = lower_value.split(":", 1)[0]
    if not (
        lower_value.startswith("sqlite:")
        or lower_value.startswith("postgresql://")
        or lower_value.startswith("postgres://")
    ):
        checks.append(
            EnvironmentCheckItem(
                check_id=f"{label.lower()}_unsupported_scheme",
                severity="fail",
                summary=f"{label} uses unsupported or malformed database URL scheme '{scheme}'.",
                remediation="Use a 'sqlite:', 'postgresql://', or 'postgres://' database URL.",
            )
        )
        return

    checks.append(
        EnvironmentCheckItem(
            check_id=f"{label.lower()}_configured",
            severity="pass",
            summary=f"{label} is configured (scheme={scheme}).",
        )
    )


def inspect_runtime_environment(env: Mapping[str, str] | None = None) -> BootstrapInspectionReport:
    """Inspect environment variables for FarDb-GRAC-AGC readiness without reading secret values."""
    source = env if env is not None else os.environ
    checks: list[EnvironmentCheckItem] = []

    env_mode = (source.get("ENV") or "development").strip().lower()
    effective_db_url = source.get("DATABASE_URL") or source.get("POSTGRES_URL")
    _check_database_url("DATABASE_URL", effective_db_url, checks)
    _check_database_url("ASSET_GRAPH_DATABASE_URL", source.get("ASSET_GRAPH_DATABASE_URL"), checks)

    secret_key = (source.get("SECRET_KEY") or "").strip()
    if not secret_key:
        checks.append(
            EnvironmentCheckItem(
                check_id="secret_key_present",
                severity="fail",
                summary="SECRET_KEY is missing.",
                remediation="Generate a 32-byte hex SECRET_KEY and store it in an uncommitted local .env.",
            )
        )
    elif len(secret_key) < 32:
        checks.append(
            EnvironmentCheckItem(
                check_id="secret_key_length",
                severity="fail" if env_mode == "production" else "warn",
                summary="SECRET_KEY is shorter than the recommended 32-character minimum.",
                remediation="Rotate SECRET_KEY to at least 32 high-entropy bytes.",
            )
        )
    else:
        checks.append(
            EnvironmentCheckItem(
                check_id="secret_key_present",
                severity="pass",
                summary="SECRET_KEY is present with sufficient length.",
            )
        )

    admin_user = (source.get("ADMIN_USERNAME") or "").strip()
    analysts = _parse_csv(source.get("ANALYST_USERNAMES"))
    operators = _parse_csv(source.get("REBUILD_OPERATOR_USERNAMES"))
    if admin_user:
        operators.add(admin_user)

    proposer_candidates = set(analysts) | set(operators)
    acceptor_candidates = set(operators)
    has_distinct_pair = any(
        proposer != acceptor for proposer in proposer_candidates for acceptor in acceptor_candidates
    )

    if has_distinct_pair:
        checks.append(
            EnvironmentCheckItem(
                check_id="grac_separation_of_duties",
                severity="pass",
                summary=(
                    f"GRAC separation of duties satisfied ({len(proposer_candidates)} proposer-capable, "
                    f"{len(acceptor_candidates)} operator/acceptor-capable principals)."
                ),
            )
        )
    else:
        checks.append(
            EnvironmentCheckItem(
                check_id="grac_separation_of_duties",
                severity="warn",
                summary="Only one principal or zero distinct proposer/acceptor principals are configured.",
                remediation=(
                    "Configure ANALYST_USERNAMES and REBUILD_OPERATOR_USERNAMES with at least two distinct "
                    "principals (or run 'python3 scripts/fardb_onboard.py bootstrap --seed-principals')."
                ),
            )
        )

    raw_tenant_enforced = source.get("TENANT_ISOLATION_ENFORCED")
    if raw_tenant_enforced is None:
        raw_tenant_enforced = source.get("ENFORCE_TENANT_ISOLATION")
    tenant_enforced = (raw_tenant_enforced or "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    checks.append(
        EnvironmentCheckItem(
            check_id="tenant_isolation_posture",
            severity="pass" if tenant_enforced or env_mode != "production" else "warn",
            summary=f"TENANT_ISOLATION_ENFORCED is {'enabled' if tenant_enforced else 'disabled'} (ENV={env_mode}).",
            remediation=(
                None if tenant_enforced else "Set TENANT_ISOLATION_ENFORCED=true for multi-tenant deployments."
            ),
        )
    )

    has_failures = any(item.severity == "fail" for item in checks)
    return BootstrapInspectionReport(
        ready=not has_failures,
        environment_mode=env_mode,
        separation_of_duties_configured=has_distinct_pair,
        tenant_isolation_enforced=tenant_enforced,
        checks=tuple(checks),
    )


def _validate_principal_username(label: str, username: str) -> str:
    """Validate and normalize a bootstrap principal username."""
    cleaned = username.strip()
    if not _PRINCIPAL_RE.fullmatch(cleaned):
        raise ValueError(
            f"{label} must be 2-64 characters matching [a-zA-Z0-9._-] and start with an alphanumeric character"
        )
    return cleaned


def _validate_bootstrap_password(label: str, password: str) -> None:
    """Reject empty or weak bootstrap passwords without including the secret in error text."""
    if not isinstance(password, str) or len(password) < MIN_BOOTSTRAP_PASSWORD_LENGTH:
        raise ValueError(f"{label} must be at least {MIN_BOOTSTRAP_PASSWORD_LENGTH} characters long")


def seed_separation_of_duties_principals(
    *,
    tenant_id: str,
    proposer_username: str,
    proposer_password: str,
    reviewer_username: str,
    reviewer_password: str,
    environment_mode: str = "development",
    allow_production_bootstrap: bool = False,
    hash_password_fn: Callable[[str], str] | None = None,
    upsert_user_fn: Callable[..., None] | None = None,
) -> DualPrincipalSeedResult:
    """Idempotently seed distinct proposer and reviewer/operator principals for GRAC workflows."""
    normalized_env = environment_mode.strip().lower()
    if normalized_env in {"production", "staging"} and not allow_production_bootstrap:
        raise PermissionError(
            f"Refusing to run principal bootstrap when ENV={normalized_env} without explicit "
            "allow_production_bootstrap=True"
        )

    cleaned_tenant = tenant_id.strip().lower()
    if not cleaned_tenant or not _PRINCIPAL_RE.fullmatch(cleaned_tenant):
        raise ValueError("tenant_id must be a valid 2-64 character lowercase slug")

    proposer = _validate_principal_username("proposer_username", proposer_username)
    reviewer = _validate_principal_username("reviewer_username", reviewer_username)
    if proposer == reviewer:
        raise ValueError("GRAC Invariant #12 requires proposer_username and reviewer_username to be distinct")

    _validate_bootstrap_password("proposer_password", proposer_password)
    _validate_bootstrap_password("reviewer_password", reviewer_password)

    if hash_password_fn is None:
        from api.auth import get_password_hash

        hasher = get_password_hash
    else:
        hasher = hash_password_fn

    if upsert_user_fn is None:
        from api.auth import user_repository
        from api.database import initialize_schema
        from src.data.database import SchemaCompatibilityError

        try:
            initialize_schema()
        except SchemaCompatibilityError:
            # PostgreSQL auth schemas are managed via Alembic migrations rather than SQLite DDL.
            pass
        upserter = user_repository.create_or_update_user
    else:
        upserter = upsert_user_fn

    proposer_hash = hasher(proposer_password)
    reviewer_hash = hasher(reviewer_password)

    upserter(
        username=proposer,
        hashed_password=proposer_hash,
        user_profile={
            "user_email": f"{proposer}@{cleaned_tenant}.fardb.local",
            "user_full_name": f"GRAC Proposer ({cleaned_tenant})",
            "is_disabled": False,
        },
    )
    upserter(
        username=reviewer,
        hashed_password=reviewer_hash,
        user_profile={
            "user_email": f"{reviewer}@{cleaned_tenant}.fardb.local",
            "user_full_name": f"GRAC Reviewer & Rebuild Operator ({cleaned_tenant})",
            "is_disabled": False,
        },
    )

    return DualPrincipalSeedResult(
        tenant_id=cleaned_tenant,
        proposer_username=proposer,
        reviewer_username=reviewer,
        separation_of_duties_verified=proposer != reviewer,
        recommended_env_exports={
            "ANALYST_USERNAMES": proposer,
            "REBUILD_OPERATOR_USERNAMES": reviewer,
            "TENANT_USER_BINDINGS": f"{proposer}:{cleaned_tenant},{reviewer}:{cleaned_tenant}",
        },
    )
