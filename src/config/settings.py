"""Centralized typed settings layer for selected runtime configuration.

This module provides a typed settings interface for runtime configuration
centralized by Phase 4 work, including environment mode, CORS allowlist input,
auth bootstrap settings, graph cache settings, real-data fetcher settings, and
database URL resolution.
"""

from __future__ import annotations

import json
import os
import re
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationInfo, field_validator, model_validator

_POSTGRES_REQUEST_STATEMENT_TIMEOUT_FIELD = "postgres_request_statement_timeout_milliseconds"
_POSTGRES_REQUEST_STATEMENT_TIMEOUT_MAXIMUM = 2_147_483_647
_INTEGER_ENV_FIELDS = frozenset(
    {
        "rebuild_lock_ttl_seconds",
        "slo_rebuild_duration_max_seconds",
        "slo_api_latency_min_requests",
        "gradio_port",
        "max_sector_peers",
        "grac_ingestion_max_packet_bytes",
        "grac_ingestion_max_batch_bytes",
        "grac_ingestion_max_batch_records",
        "grac_ingestion_min_confidence_bp",
        "grac_ingestion_min_tie_margin_bp",
        "grac_ingestion_replay_window_seconds",
        _POSTGRES_REQUEST_STATEMENT_TIMEOUT_FIELD,
    }
)


def _validate_postgres_request_statement_timeout(value: Any) -> None:
    """Reject numeric PostgreSQL request timeouts outside the positive 32-bit range."""
    try:
        outside_postgres_range = value <= 0 or value > _POSTGRES_REQUEST_STATEMENT_TIMEOUT_MAXIMUM
    except TypeError:
        return
    if outside_postgres_range:
        raise ValueError("PostgreSQL request statement timeout must be between 1 and 2147483647 milliseconds")


def _normalize_postgres_request_statement_timeout(value: Any) -> Any:
    """Normalize byte-encoded integer input that Pydantic would otherwise coerce later."""
    if not isinstance(value, (bytes, bytearray)):
        return value
    try:
        return int(value)
    except (ValueError, OverflowError):
        return value


def _empty_env_value(field_name: str, default: Any) -> Any:
    """Apply the field-specific policy for an explicitly empty environment value."""
    if field_name == _POSTGRES_REQUEST_STATEMENT_TIMEOUT_FIELD:
        raise ValueError(
            "Invalid integer for environment variable POSTGRES_REQUEST_STATEMENT_TIMEOUT_MILLISECONDS: empty value"
        )
    return default


def _parse_integer_env_value(value: str, field_name: str) -> int:
    """Parse one integer environment value and apply field-specific bounds."""
    try:
        parsed_value = int(value)
    except ValueError:
        raise ValueError(f"Invalid integer for environment variable {field_name.upper()}: {value!r}") from None
    if field_name == _POSTGRES_REQUEST_STATEMENT_TIMEOUT_FIELD:
        _validate_postgres_request_statement_timeout(parsed_value)
    return parsed_value


def _parse_bool_env(value: str | None) -> bool:
    """Parse a boolean environment variable value.

    Interprets the value case-insensitively; "1", "true", "yes", or "on" are True.
    """
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and not value.strip():
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _parse_csv_env(value: str) -> list[str]:
    """Parse a comma-separated environment variable value into a list of strings."""
    return [s for s in (item.strip() for item in value.split(",")) if s]


class DeploymentEnvironment(str, Enum):
    """Fixed deployment environments supported by the application."""

    DEVELOPMENT = "development"
    TEST = "test"
    STAGING = "staging"
    PREVIEW = "preview"
    PRODUCTION = "production"


def _unique_quota_fields(pairs: list[tuple]) -> dict:
    """Reject contradictory quota policy keys without echoing tenant identifiers."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate quota policy field")
        result[key] = value
    return result


class Settings(BaseModel):
    """Runtime configuration settings."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    env: DeploymentEnvironment = Field(default=DeploymentEnvironment.DEVELOPMENT)
    vercel_env: DeploymentEnvironment | None = Field(default=None)

    # Logging configuration
    log_level: str = Field(default="INFO")

    # Error monitoring configuration
    sentry_dsn: str | None = Field(default=None, repr=False, exclude=True)
    sentry_environment: str | None = Field(default=None)
    sentry_release: str | None = Field(default=None)

    # CORS configuration
    allowed_origins_raw: str = Field(default="")

    # Auth configuration
    gnc_audit_reviewer_token: str = Field(default="", repr=False, exclude=True)
    gnc_audit_bucket: str = ""
    gnc_audit_owner: str = ""
    sla_inventory_path: str = ""
    sla_reports_directory: str = ""
    sla_metrics_token: str = Field(default="", repr=False, exclude=True)
    secret_key: str | None = Field(default=None)
    jwt_key_id: str = Field(default="primary")
    jwt_previous_secret_keys_raw: str = Field(default="", repr=False, exclude=True)
    admin_username: str | None = Field(default=None)
    admin_password: str | None = Field(default=None)
    admin_email: str | None = Field(default=None)
    admin_full_name: str | None = Field(default=None)
    admin_disabled: bool = Field(default=False)

    # Multi-tenant isolation configuration
    tenant_isolation_enforced: bool = Field(default=False)
    default_tenant_id: str = Field(default="default")
    platform_governance_usernames_raw: str = Field(default="")

    # Optional shared institutional admission; public/IP defaults remain separate.
    tenant_quota_enabled: bool = False
    tenant_quota_redis_url: str = Field(default="", max_length=4096, repr=False, exclude=True)
    tenant_quota_namespace: str = Field(default="fardb", pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    tenant_quota_limits: dict[
        Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")],
        Annotated[StrictInt, Field(ge=1, le=1_000_000)],
    ] = Field(default_factory=dict, max_length=256, repr=False, exclude=True)

    @field_validator("tenant_quota_limits", mode="before")
    @classmethod
    def parse_tenant_quota_limits(cls, value: Any) -> Any:
        """Accept a bounded explicit policy object and reject duplicate JSON keys."""
        if not isinstance(value, str):
            return value
        if len(value) > 65_536:
            raise ValueError("Tenant quota policy exceeds size limit")
        try:
            return json.loads(value, object_pairs_hook=_unique_quota_fields)
        except (ValueError, RecursionError):
            raise ValueError("Invalid tenant quota policy JSON") from None

    @model_validator(mode="after")
    def validate_tenant_quota_authority(self) -> "Settings":
        """Require an explicit shared authority for enabled institutional quotas."""
        if not self.tenant_quota_enabled:
            return self
        from urllib.parse import urlsplit

        try:
            uri = urlsplit(self.tenant_quota_redis_url)
            valid_port = uri.port is None or 1 <= uri.port <= 65535
            valid_path = not uri.path or re.fullmatch(r"/\d*", uri.path, flags=re.ASCII)
            valid = uri.scheme in {"redis", "rediss"} and uri.hostname and valid_port and valid_path
            if uri.scheme == "redis" and uri.hostname not in {"localhost", "127.0.0.1", "::1"}:
                valid = False
            if not valid or uri.query or uri.fragment or not self.tenant_quota_limits:
                raise ValueError
        except ValueError:
            raise ValueError(
                "Enabled tenant quota needs enrolled limits and a Redis URI; TLS is required outside loopback"
            ) from None
        return self

    # Graph data source configuration
    graph_cache_path: str | None = Field(default=None)
    real_data_cache_path: str | None = Field(default=None)
    use_real_data_fetcher: bool = Field(default=False)

    # Visualization and Formatting
    random_seed: int = Field(default=42)
    line_length: int = Field(default=120)

    # Relationship strengths
    same_sector_strength: float = Field(default=0.7)
    corporate_bond_strength: float = Field(default=0.9)
    max_sector_peers: StrictInt | None = Field(default=None, ge=1)

    # Database configuration
    asset_graph_database_url: str | None = Field(default=None)
    database_url: str | None = Field(default=None)
    coordination_database_url: str | None = Field(default=None)
    postgres_url: str | None = Field(default=None)
    postgres_request_statement_timeout_milliseconds: int = Field(
        default=120_000,
        description="Server-side statement timeout for ordinary PostgreSQL request connections",
    )

    # UI Configuration
    gradio_host: str = Field(default="127.0.0.1")
    gradio_port: int = Field(default=7860)
    frontend_port: int = Field(default=3000)

    # Distributed lock configuration
    # Allow int | str | None to capture empty strings from os.getenv
    rebuild_lock_ttl_seconds: int = Field(
        default=300,
        gt=0,
        description="TTL for rebuild distributed lock in seconds",
    )

    # SLO Configuration
    slo_api_latency_avg_seconds: float = Field(default=0.1, ge=0.0)
    slo_api_latency_min_requests: int = Field(default=20, ge=0)
    slo_rebuild_duration_max_seconds: int = Field(default=300, ge=0)
    slo_error_rate_threshold: float = Field(default=0.01, ge=0.0, le=1.0)
    slo_evaluation_interval_seconds: float = Field(default=60.0, ge=1.0)

    # GRAC Ingestion Airlock Configuration
    grac_ingestion_max_packet_bytes: int = Field(default=65_536, ge=256, le=1_048_576)
    grac_ingestion_max_batch_bytes: int = Field(default=2_097_152, ge=1024, le=16_777_216)
    grac_ingestion_max_batch_records: int = Field(default=500, ge=1, le=10_000)
    grac_ingestion_min_confidence_bp: int = Field(default=8500, ge=0, le=10_000)
    grac_ingestion_min_tie_margin_bp: int = Field(default=300, ge=0, le=10_000)
    grac_ingestion_replay_window_seconds: int = Field(default=300, ge=1, le=3600)
    grac_ingestion_hmac_secrets_json: str = Field(default="", max_length=65_536, repr=False, exclude=True)
    grac_ingestion_allowed_outbound_hosts_raw: str = Field(default="")
    grac_ingestion_quarantine_spool_path: str | None = Field(default=None)

    @field_validator(
        "random_seed",
        "line_length",
        "same_sector_strength",
        "corporate_bond_strength",
        "max_sector_peers",
        "rebuild_lock_ttl_seconds",
        "slo_api_latency_avg_seconds",
        "slo_api_latency_min_requests",
        "slo_rebuild_duration_max_seconds",
        "slo_error_rate_threshold",
        "slo_evaluation_interval_seconds",
        "gradio_port",
        "grac_ingestion_max_packet_bytes",
        "grac_ingestion_max_batch_bytes",
        "grac_ingestion_max_batch_records",
        "grac_ingestion_min_confidence_bp",
        "grac_ingestion_min_tie_margin_bp",
        "grac_ingestion_replay_window_seconds",
        "postgres_request_statement_timeout_milliseconds",
        mode="before",
    )
    @classmethod
    def parse_env_vars(cls, value: Any, info: ValidationInfo) -> Any:
        """Parse typed environment values and apply each field's empty-value policy."""
        field_name = info.field_name or "rebuild_lock_ttl_seconds"
        field_info = cls.model_fields.get(field_name)
        default = getattr(field_info, "default", 300)
        if value is None:
            return default
        if not isinstance(value, str):
            if field_name == _POSTGRES_REQUEST_STATEMENT_TIMEOUT_FIELD:
                value = _normalize_postgres_request_statement_timeout(value)
                _validate_postgres_request_statement_timeout(value)
            return value
        if not value.strip():
            return _empty_env_value(field_name, default)
        if field_name not in _INTEGER_ENV_FIELDS:
            return value
        return _parse_integer_env_value(value, field_name)

    @field_validator("secret_key")
    @classmethod
    def validate_secret_key(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Warn or raise if the secret key is less than 32 characters."""
        stripped_value = value.strip() if value else ""
        if stripped_value and len(stripped_value) < 32:
            env = info.data.get("env", DeploymentEnvironment.DEVELOPMENT)
            if isinstance(env, DeploymentEnvironment):
                env = env.value
            if env not in ("development", "test"):
                raise ValueError("SECRET_KEY must be at least 32 characters in production.")
            import warnings

            warnings.warn("SECRET_KEY is less than 32 characters. This is insecure for production.")
        return value

    def model_post_init(self, __context: Any, /) -> None:
        """Fail fast when production receives missing required runtime configuration."""
        if self.env != DeploymentEnvironment.PRODUCTION:
            return

        required_values = (self.secret_key, self.admin_username)
        if any(value is None or not value.strip() for value in required_values):
            raise ValueError("Production requires non-empty deployment credentials.")

    @field_validator("slo_rebuild_duration_max_seconds")
    @classmethod
    def validate_rebuild_threshold(cls, value: int) -> int:
        """Validate that the rebuild threshold matches a histogram bucket boundary."""
        # Canonical buckets defined in api/metrics.py
        allowed_buckets = {1, 5, 10, 30, 60, 120, 300}
        if value not in allowed_buckets:
            raise ValueError(
                f"SLO_REBUILD_DURATION_MAX_SECONDS ({value}) must match a histogram bucket boundary. "
                f"Allowed values: {sorted(allowed_buckets)}"
            )
        return value

    @property
    def allowed_origins(self) -> list[str]:
        """Return CORS allowed origins as a list."""
        return _parse_csv_env(self.allowed_origins_raw) if self.allowed_origins_raw else []

    @property
    def platform_governance_usernames(self) -> frozenset[str]:
        """Return usernames explicitly authorized for shared platform-governance commands."""
        if not self.platform_governance_usernames_raw:
            return frozenset()
        return frozenset(_parse_csv_env(self.platform_governance_usernames_raw))

    @property
    def grac_ingestion_allowed_outbound_hosts(self) -> frozenset[str]:
        """Return lowercase allowlisted outbound hostnames for API/MCP pull connectors."""
        if not self.grac_ingestion_allowed_outbound_hosts_raw:
            return frozenset()
        return frozenset(h.lower() for h in _parse_csv_env(self.grac_ingestion_allowed_outbound_hosts_raw))

    @property
    def grac_ingestion_hmac_secrets(self) -> dict[str, str]:
        """Parse and validate source/key-id -> HMAC secret mapping without leaking values."""
        raw = self.grac_ingestion_hmac_secrets_json.strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw, object_pairs_hook=_unique_quota_fields)
        except (ValueError, RecursionError):
            raise ValueError("Invalid GRAC_INGESTION_HMAC_SECRETS_JSON") from None
        if not isinstance(parsed, dict):
            raise ValueError("GRAC_INGESTION_HMAC_SECRETS_JSON must be a JSON object")
        validated: dict[str, str] = {}
        for key_id, secret in parsed.items():
            if not isinstance(key_id, str) or not re.fullmatch(r"^[A-Za-z0-9._:-]{1,64}$", key_id):
                raise ValueError("Invalid HMAC source/key identifier in GRAC_INGESTION_HMAC_SECRETS_JSON")
            if not isinstance(secret, str) or len(secret.strip()) < 32:
                raise ValueError("Each GRAC ingestion HMAC secret must be at least 32 characters")
            validated[key_id] = secret.strip()
        return validated

    @property
    def required_secret_key(self) -> str:
        """Return the JWT secret key or raise if missing."""
        if not self.secret_key:
            raise ValueError("SECRET_KEY environment variable must be set")
        return self.secret_key

    @property
    def jwt_previous_keys(self) -> list[tuple[str | None, str]]:
        """Parse JWT_PREVIOUS_SECRET_KEYS into (kid, secret) pairs for zero-downtime rotation.

        Accepts comma-separated entries formatted as either ``kid:secret`` or plain ``secret``.
        """
        if not self.jwt_previous_secret_keys_raw:
            return []
        parsed: list[tuple[str | None, str]] = []
        for raw_entry in self.jwt_previous_secret_keys_raw.split(","):
            entry = raw_entry.strip()
            if not entry:
                continue
            if ":" in entry:
                kid, secret = entry.split(":", 1)
                kid_clean = kid.strip() or None
                secret_clean = secret.strip()
                if secret_clean:
                    parsed.append((kid_clean, secret_clean))
            else:
                parsed.append((None, entry))
        return parsed


def _sla_metrics_token() -> str:
    """Read a mounted SLA secret with explicit file precedence and bounded size."""
    path = os.getenv("SLA_METRICS_TOKEN_FILE", "").strip()
    if not path:
        return os.getenv("SLA_METRICS_TOKEN", "").strip()
    try:
        with Path(path).open("r", encoding="utf-8") as stream:
            token = stream.read(4097)
    except (OSError, UnicodeError):
        raise ValueError("SLA monitoring secret file unavailable") from None
    if len(token) > 4096 or len(token.strip()) < 32:
        raise ValueError("Invalid SLA monitoring secret file")
    return token.strip()


def load_settings() -> Settings:
    """
    Load runtime settings from environment variables and return a configured Settings instance.

    Reads environment variables (for example: ENV, VERCEL_ENV, LOG_LEVEL, SENTRY_DSN, SENTRY_ENVIRONMENT,
    SENTRY_RELEASE, SECRET_KEY, DATABASE_URL,
    POSTGRES_URL, COORDINATION_DATABASE_URL, POSTGRES_REQUEST_STATEMENT_TIMEOUT_MILLISECONDS, ALLOWED_ORIGINS,
    REBUILD_LOCK_TTL_SECONDS)
    and maps them to Settings fields, delegating type coercion and validation to Pydantic.
    REBUILD_LOCK_TTL_SECONDS is passed unchanged for field-level parsing. DATABASE_URL
    falls back to POSTGRES_URL when unset; COORDINATION_DATABASE_URL falls back to
    DATABASE_URL then POSTGRES_URL.

    Returns:
        Settings: A Settings instance populated from the current environment.
    """
    postgres_url = os.getenv("POSTGRES_URL")
    postgres_request_statement_timeout_milliseconds: Any = os.getenv("POSTGRES_REQUEST_STATEMENT_TIMEOUT_MILLISECONDS")

    tenant_quota_enabled: Any = os.getenv("TENANT_QUOTA_ENABLED", "").strip() or "false"
    tenant_quota_limits: Any = os.getenv("TENANT_QUOTA_LIMITS", "").strip() or "{}"

    return Settings(
        env=os.getenv("ENV", "development").strip().lower(),  # type: ignore[arg-type]
        vercel_env=os.getenv("VERCEL_ENV"),  # type: ignore[arg-type]
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
        sentry_dsn=os.getenv("SENTRY_DSN"),
        sentry_environment=os.getenv("SENTRY_ENVIRONMENT"),
        sentry_release=os.getenv("SENTRY_RELEASE"),
        allowed_origins_raw=os.getenv("ALLOWED_ORIGINS", ""),
        gnc_audit_reviewer_token=os.getenv("GNC_AUDIT_REVIEWER_TOKEN", "").strip(),
        gnc_audit_bucket=os.getenv("GNC_AUDIT_BUCKET", "").strip(),
        gnc_audit_owner=os.getenv("GNC_AUDIT_OWNER", "").strip(),
        tenant_quota_enabled=tenant_quota_enabled,
        tenant_quota_redis_url=os.getenv("TENANT_QUOTA_REDIS_URL", "").strip(),
        tenant_quota_namespace=os.getenv("TENANT_QUOTA_NAMESPACE", "").strip() or "fardb",
        tenant_quota_limits=tenant_quota_limits,
        sla_inventory_path=os.getenv("SLA_INVENTORY_PATH", "").strip(),
        sla_reports_directory=os.getenv("SLA_REPORTS_DIRECTORY", "").strip(),
        sla_metrics_token=_sla_metrics_token(),
        secret_key=os.getenv("SECRET_KEY"),
        jwt_key_id=(os.getenv("JWT_KEY_ID") or "primary").strip() or "primary",
        jwt_previous_secret_keys_raw=os.getenv("JWT_PREVIOUS_SECRET_KEYS", ""),
        admin_username=os.getenv("ADMIN_USERNAME"),
        admin_password=os.getenv("ADMIN_PASSWORD"),
        admin_email=os.getenv("ADMIN_EMAIL"),
        admin_full_name=os.getenv("ADMIN_FULL_NAME"),
        admin_disabled=_parse_bool_env(os.getenv("ADMIN_DISABLED")),
        tenant_isolation_enforced=_parse_bool_env(os.getenv("TENANT_ISOLATION_ENFORCED")),
        default_tenant_id=(os.getenv("DEFAULT_TENANT_ID") or "default").strip().lower() or "default",
        platform_governance_usernames_raw=os.getenv("PLATFORM_GOVERNANCE_USERNAMES", ""),
        graph_cache_path=os.getenv("GRAPH_CACHE_PATH"),
        real_data_cache_path=os.getenv("REAL_DATA_CACHE_PATH"),
        use_real_data_fetcher=_parse_bool_env(os.getenv("USE_REAL_DATA_FETCHER")),
        random_seed=os.getenv("RANDOM_SEED"),  # type: ignore[arg-type]
        line_length=os.getenv("LINE_LENGTH"),  # type: ignore[arg-type]
        same_sector_strength=os.getenv("SAME_SECTOR_STRENGTH"),  # type: ignore[arg-type]
        corporate_bond_strength=os.getenv("CORPORATE_BOND_STRENGTH"),  # type: ignore[arg-type]
        max_sector_peers=os.getenv("MAX_SECTOR_PEERS"),  # type: ignore[arg-type]
        asset_graph_database_url=os.getenv("ASSET_GRAPH_DATABASE_URL"),
        database_url=os.getenv("DATABASE_URL") or postgres_url,
        coordination_database_url=os.getenv("COORDINATION_DATABASE_URL") or os.getenv("DATABASE_URL") or postgres_url,
        postgres_url=postgres_url,
        postgres_request_statement_timeout_milliseconds=postgres_request_statement_timeout_milliseconds,
        gradio_host=os.getenv("GRADIO_HOST", "127.0.0.1"),
        gradio_port=os.getenv("GRADIO_SERVER_PORT", os.getenv("GRADIO_PORT", "7860")),  # type: ignore[arg-type]
        frontend_port=os.getenv("FRONTEND_PORT", "3000"),  # type: ignore[arg-type]
        # Passed as raw string to Pydantic for validation and coercion
        rebuild_lock_ttl_seconds=os.getenv("REBUILD_LOCK_TTL_SECONDS"),  # type: ignore[arg-type]
        slo_api_latency_avg_seconds=os.getenv("SLO_API_LATENCY_AVG_SECONDS"),  # type: ignore[arg-type]
        slo_api_latency_min_requests=os.getenv("SLO_API_LATENCY_MIN_REQUESTS"),  # type: ignore[arg-type]
        slo_rebuild_duration_max_seconds=os.getenv("SLO_REBUILD_DURATION_MAX_SECONDS"),  # type: ignore[arg-type]
        slo_error_rate_threshold=os.getenv("SLO_ERROR_RATE_THRESHOLD"),  # type: ignore[arg-type]
        slo_evaluation_interval_seconds=os.getenv("SLO_EVALUATION_INTERVAL_SECONDS"),  # type: ignore[arg-type]
        grac_ingestion_max_packet_bytes=os.getenv("GRAC_INGESTION_MAX_PACKET_BYTES"),  # type: ignore[arg-type]
        grac_ingestion_max_batch_bytes=os.getenv("GRAC_INGESTION_MAX_BATCH_BYTES"),  # type: ignore[arg-type]
        grac_ingestion_max_batch_records=os.getenv("GRAC_INGESTION_MAX_BATCH_RECORDS"),  # type: ignore[arg-type]
        grac_ingestion_min_confidence_bp=os.getenv("GRAC_INGESTION_MIN_CONFIDENCE_BP"),  # type: ignore[arg-type]
        grac_ingestion_min_tie_margin_bp=os.getenv("GRAC_INGESTION_MIN_TIE_MARGIN_BP"),  # type: ignore[arg-type]
        grac_ingestion_replay_window_seconds=os.getenv("GRAC_INGESTION_REPLAY_WINDOW_SECONDS"),  # type: ignore[arg-type]
        grac_ingestion_hmac_secrets_json=os.getenv("GRAC_INGESTION_HMAC_SECRETS_JSON", "").strip(),
        grac_ingestion_allowed_outbound_hosts_raw=os.getenv("GRAC_INGESTION_ALLOWED_OUTBOUND_HOSTS", ""),
        grac_ingestion_quarantine_spool_path=(os.getenv("GRAC_INGESTION_QUARANTINE_SPOOL_PATH", "").strip() or None),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Get the cached runtime settings instance."""
    return load_settings()
