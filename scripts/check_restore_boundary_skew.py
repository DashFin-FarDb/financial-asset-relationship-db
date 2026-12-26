"""Cross-boundary restore skew and synthetic GRAC/AGC recovery checker (H-P2-05 / P2-NEW-001).

Verifies Graph (``rebuild_jobs``) and Coordination (``distributed_locks``) boundary
consistency after disaster-recovery restore (or live with ``--allow-active``).

When ``--require-grac-recovery`` is enabled, enforces fail-closed checks:
- Independently retained pre-backup catalog digest (plus live PG cluster/DB OID
  identity check rejecting same-database aliases if ``--source-graph-url`` is given)
  by reusing ``scripts.postgresql_drift``.
- Boundary-scoped exposed-schema RLS & configured untrusted-role posture by reusing
  ``scripts.check_database_authorization``.
- Complete pre-backup data evidence manifest (snapshot hash, all profile table counts,
  exact assertion IDs and evidence digests verified in bounded batches) plus full
  referential integrity, publication attestation (succeeded job, execution_id,
  attestation version, snapshot digest), and (on ``combined``) airlock initial-proposal
  outbox links.
- Read-only Gate 3 replay of the original pre-backup AGC certificate with expected
  pre-backup lock, certificate, and pinned verifier hashes (zero reissuance; bounded
  timeout).

Explicitly distinguishes ``legacy_boundary_skew_only``,
``synthetic_grac_graph_only_outbox_unqualified``, and ``synthetic_grac_agc_recovery``.
``hosted_recovery_qualified`` is always ``false`` for this local/synthetic verifier.
Outputs redacted JSON only; never prints connection URLs, credentials, or hostnames.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url

from scripts.check_database_authorization import (
    _configured_exposed_schemas,
    _configured_untrusted_roles,
    _merge_exposed_schemas,
    _resolve_schemas_for_url_env,
    _validate_database_url,
    collect_snapshot,
    evaluate_snapshot,
)
from scripts.postgresql_drift import logical_restore_catalog_digest, verify_logical_restore_parity
from src.data.database import create_engine_from_url, create_session_factory
from src.data.db_models import AssetORM, DistributedLockORM, RebuildJobORM, RebuildJobStatus
from src.data.relationship_assertion_db_models import (
    RelationshipAssertionEventORM,
    RelationshipAssertionEvidenceORM,
    RelationshipAssertionORM,
    RelationshipEvidenceORM,
    RelationshipProjectionEdgeORM,
    RelationshipProjectionPublicationORM,
    RelationshipProjectionRevisionORM,
)
from src.data.relationship_assertion_repository import RelationshipAssertionRepository
from src.data.repository import AssetGraphRepository
from src.data.resource_authority_db_models import (
    RESOURCE_CLASS_TENANT_PRIVATE,
    AssertionResourceAuthorityORM,
    EvidenceResourceAuthorityORM,
)
from src.data.scoped_assertion_repository import ScopedSharedPublicationRepository
from src.governance.relationship_assertion import ValidationError
from src.governance.relationship_assertion_lifecycle import resolve_state
from src.ingestion.outbox_emitter import derive_deterministic_assertion_id
from src.ingestion.staging_models import AirlockStagingAuthorityORM, AirlockStagingItemORM
from src.logic.snapshot_attestation import (
    ATTESTATION_VERSION_V1,
    ATTESTATION_VERSION_V2,
)

UTC = timezone.utc

SUCCESS = 0
CHECK_FAILED = 1
USAGE_ERROR = 2

VALID_GRAC_PROFILES = ("graph", "combined")
SUPPORTED_ATTESTATION_VERSIONS = frozenset({ATTESTATION_VERSION_V1, ATTESTATION_VERSION_V2})
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$", flags=re.ASCII)
MANIFEST_BATCH_SIZE = 400
UNPINNED_NATIVE_SUFFIXES: tuple[str, ...] = (".so", ".pyd", ".dll", ".dylib", ".pth")
AGC_GATE_REL = Path("synthetic/gate3/baseline")
AGC_LOCK_REL = AGC_GATE_REL / "gate3.lock.json"
AGC_CERT_REL = AGC_GATE_REL / "certificate-manifest.json"
AGC_SNAPSHOT_REL = AGC_GATE_REL / "input.snapshot.json"
DEFAULT_AGC_TIMEOUT_SECONDS = 60.0
MAX_AGC_TIMEOUT_SECONDS = 300.0

REQUIRED_PRE_BACKUP_COUNTS_GRAPH: tuple[str, ...] = (
    "assets",
    "assertions",
    "assertion_events",
    "evidence",
    "assertion_evidence_links",
    "projection_revisions",
    "projection_edges",
    "projection_publications",
)
REQUIRED_PRE_BACKUP_COUNTS_COMBINED: tuple[str, ...] = REQUIRED_PRE_BACKUP_COUNTS_GRAPH + ("airlock_staging_items",)


@dataclass(frozen=True)
class GracRecoveryOptions:
    """Explicit inputs for fail-closed synthetic GRAC/AGC recovery verification."""

    profile: str | None = None
    source_graph_url: str | None = None
    expected_catalog_digest: str | None = None
    owner_role: str = "postgres"
    expected_data_evidence: Mapping[str, Any] | None = None
    agc_root: Path | None = None
    agc_evidence_file: Path | None = None
    agc_evidence_id: str | None = None
    agc_snapshot_evidence_ids: tuple[str, ...] = ()
    expected_agc_lock_sha256: str | None = None
    expected_agc_cert_sha256: str | None = None
    expected_agc_verifier_sha256: str | None = None
    agc_python: str | None = None
    agc_timeout_seconds: float = DEFAULT_AGC_TIMEOUT_SECONDS


@dataclass(frozen=True)
class BoundarySkewReport:
    """Redacted cross-boundary restore skew and optional synthetic GRAC/AGC recovery report."""

    status: str
    same_boundary: bool
    running_jobs_count: int
    cancel_requested_jobs_count: int
    active_locks_count: int
    total_locks_count: int
    persisted_assets_count: int
    succeeded_jobs_count: int
    boundary_skew_seconds: float | None
    max_skew_seconds: float
    reasons: tuple[str, ...]
    verification_scope: str = "legacy_boundary_skew_only"
    legacy_skew_passed: bool = False
    synthetic_recovery_qualified: bool = False
    hosted_recovery_qualified: bool = False
    grac_recovery: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the report to a redacted JSON-compatible dictionary."""
        payload: dict[str, Any] = {
            "status": self.status,
            "verification_scope": self.verification_scope,
            "legacy_skew_passed": self.legacy_skew_passed,
            "synthetic_recovery_qualified": self.synthetic_recovery_qualified,
            "hosted_recovery_qualified": self.hosted_recovery_qualified,
            "same_boundary": self.same_boundary,
            "running_jobs_count": self.running_jobs_count,
            "cancel_requested_jobs_count": self.cancel_requested_jobs_count,
            "active_locks_count": self.active_locks_count,
            "total_locks_count": self.total_locks_count,
            "persisted_assets_count": self.persisted_assets_count,
            "succeeded_jobs_count": self.succeeded_jobs_count,
            "boundary_skew_seconds": self.boundary_skew_seconds,
            "max_skew_seconds": self.max_skew_seconds,
            "reasons": list(self.reasons),
        }
        if self.grac_recovery is not None:
            payload["grac_recovery"] = self.grac_recovery
        return payload


def _to_aware_utc(value: datetime | None) -> datetime | None:
    """Normalize a datetime value to timezone-aware UTC."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _urls_point_to_same_boundary(graph_url: str, coordination_url: str) -> bool:
    """Return True if both URLs resolve to the same database target."""
    try:
        return make_url(graph_url) == make_url(coordination_url)
    except Exception:
        return graph_url == coordination_url


def _is_postgresql_url(database_url: str) -> bool:
    """Return True if database_url targets PostgreSQL (including postgres:// and +psycopg2 aliases)."""
    try:
        backend = make_url(database_url).get_backend_name()
        return backend in {"postgres", "postgresql"} or backend.startswith("postgresql+")
    except Exception:
        return database_url.startswith(("postgresql://", "postgres://", "postgresql+"))


def _normalize_psycopg2_url(database_url: str) -> str | None:
    """Validate and normalize a PostgreSQL URL for psycopg2 (stripping SQLAlchemy driver suffixes)."""
    try:
        normalized = make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)
    except Exception:
        return None
    trusted = _validate_database_url(normalized)
    return str(trusted) if trusted is not None else None


def _sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a resolved regular file on disk."""
    resolved = path.resolve(strict=True)
    if not resolved.is_file():
        raise ValueError("path is not a regular file")
    digest = hashlib.sha256()
    with resolved.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compute_agc_verifier_tree_sha256(agc_root: Path) -> str:
    """Compute a deterministic SHA-256 digest of all Python files in the pinned AGC verifier package."""
    verifier_dir = (agc_root.resolve(strict=True) / "verifier").resolve(strict=True)
    py_files = sorted(p for p in verifier_dir.rglob("*.py") if p.is_file())
    if not verifier_dir.is_dir() or not py_files:
        raise ValueError("AGC verifier directory or Python modules not found")
    digest = hashlib.sha256()
    for py_file in py_files:
        digest.update(py_file.relative_to(verifier_dir).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(py_file.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _pg_database_identity(connection: Any) -> tuple[str, int, str]:
    """Return live PostgreSQL (system_identifier, database_oid, database_name) identity."""
    with connection.cursor() as cur:
        cur.execute(
            "SELECT c.system_identifier::text, d.oid::int, d.datname::text "
            "FROM pg_database d, pg_control_system() c WHERE d.datname = current_database();"
        )
        row = cur.fetchone()
    if row is None:
        raise RuntimeError("failed to resolve PostgreSQL database identity")
    return (str(row[0]), int(row[1]), str(row[2]))


def _resolve_boundary_exposed_schemas(
    env: Mapping[str, str],
    profile: str,
) -> tuple[str, ...] | None:
    """Resolve boundary-specific exposed schemas reusing check_database_authorization helpers."""
    default_schemas = _configured_exposed_schemas(env, "public")
    if default_schemas is None:
        return None
    url_envs: tuple[str, ...] = (
        ("ASSET_GRAPH_DATABASE_URL",)
        if profile == "graph"
        else ("ASSET_GRAPH_DATABASE_URL", "DATABASE_URL", "COORDINATION_DATABASE_URL", "POSTGRES_URL")
    )
    merged: tuple[str, ...] = ()
    for url_env in url_envs:
        resolved = _resolve_schemas_for_url_env(env, url_env, default_schemas)
        if resolved is None:
            return None
        merged = _merge_exposed_schemas(merged, resolved)
    return merged or default_schemas


def _verify_pg_authorization_posture(
    dst_conn: Any,
    profile: str,
    reasons: list[str],
    summary: dict[str, Any],
) -> None:
    """Verify boundary-scoped exposed schemas and untrusted roles via check_database_authorization."""
    env = os.environ
    untrusted_roles = _configured_untrusted_roles(env)
    exposed_schemas = _resolve_boundary_exposed_schemas(env, profile)
    if untrusted_roles is None or exposed_schemas is None:
        summary["database_authorization_verified"] = False
        reasons.append("grac_database_authorization_config_invalid")
        return

    require_all_roles = "FARDB_UNTRUSTED_DATABASE_ROLES" in env
    findings = []
    try:
        for schema in exposed_schemas:
            snap = collect_snapshot(
                dst_conn,
                schema,
                untrusted_roles=untrusted_roles,
                require_all_untrusted_roles=require_all_roles,
            )
            findings.extend(evaluate_snapshot(snap))
    except RuntimeError:
        summary["database_authorization_verified"] = False
        reasons.append("grac_database_authorization_role_resolution_failed")
        return

    summary["database_authorization_verified"] = not findings
    summary["database_authorization_finding_count"] = len(findings)
    summary["database_authorization_schemas"] = list(exposed_schemas)
    if findings:
        reasons.append(f"grac_database_authorization_failed:{len(findings)}")


def _compare_live_source_catalog(
    dst_conn: Any,
    source_norm: str,
    profile: str,
    owner_role: str,
    expected_dig: str | None,
    reasons: list[str],
    summary: dict[str, Any],
) -> bool:
    """Compare restored DB against a distinct live source DB, rejecting same-DB aliases."""
    import psycopg2

    dst_identity = _pg_database_identity(dst_conn)
    with contextlib.closing(psycopg2.connect(source_norm)) as src_conn:
        src_identity = _pg_database_identity(src_conn)
        if (src_identity[0], src_identity[1]) == (dst_identity[0], dst_identity[1]):
            reasons.append("grac_catalog_source_matches_restored_target")
            return False
        with src_conn.cursor() as src_cur, dst_conn.cursor() as dst_cur:
            matched, src_dig, _, diffs = verify_logical_restore_parity(src_cur, dst_cur, profile, owner_role=owner_role)
    summary["source_catalog_digest"] = src_dig
    ok = matched
    if expected_dig and src_dig != expected_dig:
        ok = False
        reasons.append("grac_catalog_baseline_conflict")
    if not matched:
        reasons.append(f"grac_catalog_parity_mismatch:{','.join(diffs)}")
    return ok


def _resolve_catalog_baseline_inputs(
    opts: GracRecoveryOptions,
    reasons: list[str],
) -> tuple[str, str | None] | None:
    """Require an independently retained pre-backup catalog digest; optional source URL is cross-check only."""
    expected_dig = (opts.expected_catalog_digest or "").strip().lower()
    if not expected_dig:
        reasons.append("grac_catalog_baseline_missing")
        return None
    if not SHA256_HEX_RE.fullmatch(expected_dig):
        reasons.append("grac_catalog_baseline_malformed")
        return None
    source_norm = _normalize_psycopg2_url(opts.source_graph_url) if opts.source_graph_url else None
    if opts.source_graph_url and source_norm is None:
        reasons.append("grac_invalid_source_database_url")
        return None
    return expected_dig, source_norm


def _verify_pg_catalog_baseline(
    dst_conn: Any,
    opts: GracRecoveryOptions,
    reasons: list[str],
    summary: dict[str, Any],
) -> None:
    """Verify restored catalog against independently preserved digest and/or distinct source DB."""
    resolved = _resolve_catalog_baseline_inputs(opts, reasons)
    if resolved is None:
        summary["catalog_parity_verified"] = False
        return
    expected_dig, source_norm = resolved
    profile = opts.profile or ""
    with dst_conn.cursor() as dst_cur:
        dst_dig, _ = logical_restore_catalog_digest(dst_cur, profile, owner_role=opts.owner_role)
    summary["restored_catalog_digest"] = dst_dig
    parity_ok = True
    if expected_dig:
        summary["expected_catalog_digest"] = expected_dig
        if dst_dig != expected_dig:
            parity_ok = False
            reasons.append("grac_catalog_digest_mismatch")
    if source_norm:
        live_ok = _compare_live_source_catalog(
            dst_conn, source_norm, profile, opts.owner_role, expected_dig, reasons, summary
        )
        parity_ok = parity_ok and live_ok
    summary["catalog_parity_verified"] = parity_ok


def _verify_grac_pg_catalog_and_rls(
    graph_url: str,
    opts: GracRecoveryOptions,
    reasons: list[str],
    summary: dict[str, Any],
) -> None:
    """Verify PostgreSQL GRAC catalog parity and ADR 0007 RLS/grantee posture."""
    import psycopg2

    if not _is_postgresql_url(graph_url):
        summary["catalog_parity_verified"] = False
        summary["database_authorization_verified"] = False
        reasons.append("grac_catalog_requires_postgresql")
        return
    if opts.profile not in VALID_GRAC_PROFILES:
        summary["catalog_parity_verified"] = False
        summary["database_authorization_verified"] = False
        reasons.append(f"grac_invalid_or_missing_profile:{opts.profile}")
        return
    dst_norm = _normalize_psycopg2_url(graph_url)
    if dst_norm is None:
        summary["catalog_parity_verified"] = False
        summary["database_authorization_verified"] = False
        reasons.append("grac_invalid_restored_database_url")
        return

    with contextlib.closing(psycopg2.connect(dst_norm)) as dst_conn:
        _verify_pg_authorization_posture(dst_conn, opts.profile, reasons, summary)
        _verify_pg_catalog_baseline(dst_conn, opts, reasons, summary)


def _verify_grac_combined_staging(
    graph_session: Any,
    reasons: list[str],
    summary: dict[str, Any],
) -> None:
    """Verify combined-profile airlock outbox/staging authority and initial-proposal links in SQL."""
    staging_count = int(graph_session.execute(select(func.count(AirlockStagingItemORM.staging_id))).scalar() or 0)
    summary["counts"]["airlock_staging_items"] = staging_count
    if staging_count <= 0:
        summary["outbox_staging_verified"] = False
        summary["outbox_staging_status"] = "missing_items"
        reasons.append("grac_missing_airlock_staging_items")
        return

    staging_checks = (
        (
            "grac_airlock_staging_missing_authority",
            select(func.count(AirlockStagingItemORM.staging_id))
            .outerjoin(
                AirlockStagingAuthorityORM,
                (AirlockStagingItemORM.tenant_id == AirlockStagingAuthorityORM.tenant_id)
                & (AirlockStagingItemORM.staging_id == AirlockStagingAuthorityORM.staging_id),
            )
            .where(AirlockStagingAuthorityORM.staging_id.is_(None)),
        ),
        (
            "grac_airlock_staging_authority_mismatch",
            select(func.count(AirlockStagingItemORM.staging_id))
            .join(
                AirlockStagingAuthorityORM,
                (AirlockStagingItemORM.tenant_id == AirlockStagingAuthorityORM.tenant_id)
                & (AirlockStagingItemORM.staging_id == AirlockStagingAuthorityORM.staging_id),
            )
            .where(
                (AirlockStagingItemORM.delivery_key != AirlockStagingAuthorityORM.delivery_key)
                | (AirlockStagingItemORM.envelope_digest_sha256 != AirlockStagingAuthorityORM.envelope_digest_sha256)
            ),
        ),
        (
            "grac_airlock_emitted_invalid_proposal_link",
            select(func.count(AirlockStagingItemORM.staging_id))
            .outerjoin(
                RelationshipAssertionORM,
                AirlockStagingItemORM.emitted_assertion_id == RelationshipAssertionORM.id,
            )
            .outerjoin(
                RelationshipAssertionEventORM,
                AirlockStagingItemORM.emitted_event_id == RelationshipAssertionEventORM.id,
            )
            .outerjoin(
                AssertionResourceAuthorityORM,
                AirlockStagingItemORM.emitted_assertion_id == AssertionResourceAuthorityORM.assertion_id,
            )
            .where(
                (AirlockStagingItemORM.state == "EMITTED")
                & (
                    AirlockStagingItemORM.emitted_assertion_id.is_(None)
                    | AirlockStagingItemORM.emitted_event_id.is_(None)
                    | RelationshipAssertionORM.id.is_(None)
                    | RelationshipAssertionEventORM.id.is_(None)
                    | AssertionResourceAuthorityORM.assertion_id.is_(None)
                    | (AssertionResourceAuthorityORM.resource_class != RESOURCE_CLASS_TENANT_PRIVATE)
                    | (AssertionResourceAuthorityORM.owner_tenant_id != AirlockStagingItemORM.tenant_id)
                    | (RelationshipAssertionEventORM.assertion_id != AirlockStagingItemORM.emitted_assertion_id)
                    | (RelationshipAssertionEventORM.sequence != 1)
                    | RelationshipAssertionEventORM.from_state.is_not(None)
                    | (RelationshipAssertionEventORM.to_state != "Proposed")
                    | (RelationshipAssertionEventORM.authority != "proposer")
                    | (RelationshipAssertionEventORM.actor_id != AirlockStagingItemORM.actor_id)
                    | AirlockStagingItemORM.reviewer_id.is_(None)
                    | (func.length(func.trim(AirlockStagingItemORM.reviewer_id)) == 0)
                    | (func.trim(AirlockStagingItemORM.reviewer_id) == func.trim(AirlockStagingItemORM.actor_id))
                )
            ),
        ),
        (
            "grac_airlock_emitted_invalid_evidence_authority",
            select(func.count(RelationshipAssertionEvidenceORM.id))
            .join(
                AirlockStagingItemORM,
                AirlockStagingItemORM.emitted_assertion_id == RelationshipAssertionEvidenceORM.assertion_id,
            )
            .outerjoin(
                EvidenceResourceAuthorityORM,
                RelationshipAssertionEvidenceORM.evidence_id == EvidenceResourceAuthorityORM.evidence_id,
            )
            .where(
                (AirlockStagingItemORM.state == "EMITTED")
                & (
                    EvidenceResourceAuthorityORM.evidence_id.is_(None)
                    | (EvidenceResourceAuthorityORM.resource_class != RESOURCE_CLASS_TENANT_PRIVATE)
                    | (EvidenceResourceAuthorityORM.owner_tenant_id != AirlockStagingItemORM.tenant_id)
                )
            ),
        ),
    )
    failed = False
    for label, stmt in staging_checks:
        bad = int(graph_session.execute(stmt).scalar() or 0)
        if bad > 0:
            failed = True
            reasons.append(f"{label}:{bad}")

    emitted_rows = graph_session.execute(
        select(
            AirlockStagingItemORM.tenant_id,
            AirlockStagingItemORM.delivery_key,
            AirlockStagingItemORM.emitted_assertion_id,
        ).where(AirlockStagingItemORM.state == "EMITTED")
    ).all()
    bad_det = 0
    for tid, dkey, emitted_id in emitted_rows:
        tid_str = tid.strip() if isinstance(tid, str) else ""
        dkey_str = dkey.strip() if isinstance(dkey, str) else ""
        if not tid_str or not dkey_str or not emitted_id:
            bad_det += 1
        elif emitted_id != derive_deterministic_assertion_id(tid_str, dkey_str):
            bad_det += 1
    if bad_det > 0:
        failed = True
        reasons.append(f"grac_airlock_emitted_assertion_id_mismatch:{bad_det}")

    summary["outbox_staging_verified"] = not failed
    summary["outbox_staging_status"] = "verified" if not failed else "failed"


def _verify_grac_orphan_counts(graph_session: Any, reasons: list[str]) -> None:
    """Check referential integrity across GRAC events, successors, evidence links, edges, and publications."""
    successor_alias = RelationshipAssertionORM.__table__.alias("successor_assertion")
    orphan_checks = (
        (
            "grac_orphaned_assertion_events",
            select(func.count(RelationshipAssertionEventORM.id))
            .outerjoin(
                RelationshipAssertionORM,
                RelationshipAssertionEventORM.assertion_id == RelationshipAssertionORM.id,
            )
            .where(RelationshipAssertionORM.id.is_(None)),
        ),
        (
            "grac_orphaned_successor_assertions",
            select(func.count(RelationshipAssertionEventORM.id))
            .outerjoin(
                successor_alias,
                RelationshipAssertionEventORM.successor_assertion_id == successor_alias.c.id,
            )
            .where(RelationshipAssertionEventORM.successor_assertion_id.is_not(None) & successor_alias.c.id.is_(None)),
        ),
        (
            "grac_orphaned_evidence_links",
            select(func.count(RelationshipAssertionEvidenceORM.id))
            .outerjoin(
                RelationshipAssertionORM,
                RelationshipAssertionEvidenceORM.assertion_id == RelationshipAssertionORM.id,
            )
            .outerjoin(
                RelationshipEvidenceORM,
                RelationshipAssertionEvidenceORM.evidence_id == RelationshipEvidenceORM.id,
            )
            .where(RelationshipAssertionORM.id.is_(None) | RelationshipEvidenceORM.id.is_(None)),
        ),
        (
            "grac_orphaned_projection_edges",
            select(func.count(RelationshipProjectionEdgeORM.id))
            .outerjoin(
                RelationshipProjectionRevisionORM,
                RelationshipProjectionEdgeORM.revision_id == RelationshipProjectionRevisionORM.id,
            )
            .outerjoin(
                RelationshipAssertionORM,
                RelationshipProjectionEdgeORM.assertion_id == RelationshipAssertionORM.id,
            )
            .where(
                RelationshipProjectionRevisionORM.id.is_(None)
                | (RelationshipProjectionEdgeORM.assertion_id.is_not(None) & RelationshipAssertionORM.id.is_(None))
            ),
        ),
        (
            "grac_orphaned_publications",
            select(func.count(RelationshipProjectionPublicationORM.id))
            .outerjoin(
                RelationshipProjectionRevisionORM,
                RelationshipProjectionPublicationORM.revision_id == RelationshipProjectionRevisionORM.id,
            )
            .outerjoin(
                RebuildJobORM,
                RelationshipProjectionPublicationORM.rebuild_job_id == RebuildJobORM.job_id,
            )
            .where(RelationshipProjectionRevisionORM.id.is_(None) | RebuildJobORM.job_id.is_(None)),
        ),
    )
    for label, stmt in orphan_checks:
        count = int(graph_session.execute(stmt).scalar() or 0)
        if count > 0:
            reasons.append(f"{label}:{count}")


def _load_membership_records(graph_session: Any, pub_ids: list[str]) -> dict[str, Mapping[str, Any]]:
    """Load read-only publication_asset_membership rows keyed by publication_id."""
    if not pub_ids:
        return {}
    bind = graph_session.get_bind()
    table_ref = (
        "public.publication_asset_membership"
        if bind is not None and bind.dialect.name == "postgresql"
        else "main.publication_asset_membership"
    )
    records: dict[str, Mapping[str, Any]] = {}
    for batch in _chunked(pub_ids, MANIFEST_BATCH_SIZE):
        placeholders = ", ".join(f":p{i}" for i in range(len(batch)))
        params = {f"p{i}": pid for i, pid in enumerate(batch)}
        rows = graph_session.execute(
            text(f"SELECT * FROM {table_ref} WHERE publication_id IN ({placeholders})"),  # noqa: S608
            params,
        ).mappings()
        for row in rows:
            records[str(row["publication_id"])] = row
    return records


def _verify_superseded_legacy_marker(
    graph_session: Any,
    pub_id: str,
    membership_row: Mapping[str, Any],
) -> bool:
    """Verify structural integrity of a historical v1 legacy_marker superseded by a newer v2 sealed rebuild."""
    pub = graph_session.get(RelationshipProjectionPublicationORM, pub_id)
    if (
        pub is None
        or pub.snapshot_attestation_version != "v1"
        or not isinstance(pub.snapshot_sha256, str)
        or not SHA256_HEX_RE.fullmatch(pub.snapshot_sha256)
    ):
        return False
    job = graph_session.get(RebuildJobORM, pub.rebuild_job_id)
    rev = graph_session.get(RelationshipProjectionRevisionORM, pub.revision_id)
    if job is None or rev is None:
        return False
    job_matches = (
        job.status,
        job.execution_id,
        job.snapshot_sha256,
        job.snapshot_attestation_version,
        rev.purpose,
    ) == (
        RebuildJobStatus.SUCCEEDED.value,
        pub.execution_id,
        pub.snapshot_sha256,
        "v1",
        "financial_graph_current_view",
    )
    if not job_matches:
        return False
    identity_cols = (
        "publication_id",
        "revision_id",
        "rebuild_job_id",
        "execution_id",
        "snapshot_attestation_version",
        "snapshot_sha256",
        "purpose",
    )
    expected_identity = (
        pub.id,
        pub.revision_id,
        pub.rebuild_job_id,
        pub.execution_id,
        "v1",
        pub.snapshot_sha256,
        rev.purpose,
    )
    actual_identity = tuple(membership_row.get(col) for col in identity_cols)
    null_cols = ("manifest_version", "asset_count", "asset_ids_json", "manifest_sha256")
    return actual_identity == expected_identity and all(membership_row.get(col) is None for col in null_cols)


def _resolve_publication_membership_mode(latest_kind: str, superseded_legacy: int) -> str:
    """Return honest membership mode label (unknown for missing/unrecognized membership)."""
    if latest_kind == "legacy_marker":
        return "legacy_v1_marker"
    if latest_kind == "sealed_v1":
        return "sealed_v2_with_superseded_legacy_history" if superseded_legacy > 0 else "sealed_v2"
    return "unknown"


def _qualify_one_publication(
    graph_session: Any,
    pid: str,
    idx: int,
    latest_kind: str,
    membership_row: Mapping[str, Any] | None,
    restored_graph: Any,
) -> tuple[bool, bool]:
    """Qualify one publication; return (qualified_ok, was_superseded_legacy_marker)."""
    is_superseded_legacy = (
        idx > 0
        and latest_kind == "sealed_v1"
        and membership_row is not None
        and membership_row.get("record_kind") == "legacy_marker"
    )
    if is_superseded_legacy:
        assert membership_row is not None
        return _verify_superseded_legacy_marker(graph_session, pid, membership_row), True
    try:
        qualified = ScopedSharedPublicationRepository.qualify_shared_publication(
            graph_session,
            pid,
            persisted_graph=restored_graph if idx == 0 else None,
            fail_on_corrupt_metadata=True,
        )
    except Exception:
        qualified = None
    return qualified is not None, False


def _qualify_publications_in_session(
    graph_session: Any,
    pubs: list[Any],
    restored_graph: Any,
    reasons: list[str],
    summary: dict[str, Any],
) -> bool:
    """Qualify latest publication against restored_graph and historical publications preserving legacy markers."""
    pub_ids = [str(row[0]) for row in pubs]
    memberships = _load_membership_records(graph_session, pub_ids)
    latest_kind = str((memberships.get(pub_ids[0]) or {}).get("record_kind") or "")
    all_qualified = True
    superseded_legacy = 0

    for idx, (pid, _ver, snap) in enumerate(pubs):
        if not isinstance(snap, str) or not SHA256_HEX_RE.fullmatch(snap):
            all_qualified = False
            continue
        pid_str = str(pid)
        ok, is_legacy = _qualify_one_publication(
            graph_session, pid_str, idx, latest_kind, memberships.get(pid_str), restored_graph
        )
        all_qualified = all_qualified and ok
        superseded_legacy += int(ok and is_legacy)

    if not all_qualified:
        reasons.append("grac_publication_qualification_failed")
    summary["legacy_marker_present"] = latest_kind == "legacy_marker" or superseded_legacy > 0
    summary["superseded_legacy_markers_count"] = superseded_legacy
    summary["publication_membership_mode"] = _resolve_publication_membership_mode(latest_kind, superseded_legacy)
    return all_qualified


def _verify_runtime_publication_qualification(
    graph_session: Any,
    reasons: list[str],
    summary: dict[str, Any],
) -> tuple[str, str]:
    """Qualify restored publications on the caller's coherent session and verify latest digest match.

    Reuses ``ScopedSharedPublicationRepository.qualify_shared_publication`` (which enforces
    ``publication_asset_membership.verified_ids()``) and performs the separate startup-equivalent
    comparison between the latest publication's version-specific ``snapshot_sha256`` and the
    restored persisted graph digest. Historical sealed publications are qualified with
    ``persisted_graph=None``; historical ``legacy_marker`` rows superseded by a valid ``v2``
    sealed rebuild are structurally verified and labeled honestly.
    """
    pubs = list(
        graph_session.execute(
            select(
                RelationshipProjectionPublicationORM.id,
                RelationshipProjectionPublicationORM.snapshot_attestation_version,
                RelationshipProjectionPublicationORM.snapshot_sha256,
            ).order_by(RelationshipProjectionPublicationORM.published_at.desc())
        ).all()
    )
    if not pubs:
        summary["publication_qualification_verified"] = False
        return "", ATTESTATION_VERSION_V2

    latest_ver = str(pubs[0][1] or ATTESTATION_VERSION_V2)
    latest_pub_snap = str(pubs[0][2] or "").strip().lower()
    if latest_ver not in SUPPORTED_ATTESTATION_VERSIONS:
        summary["publication_qualification_verified"] = False
        reasons.append("grac_publication_attestation_version_unsupported")
        return "", latest_ver

    try:
        restored_graph, actual_snap = AssetGraphRepository(graph_session).load_graph_with_attestation_hash(
            attestation_version=latest_ver
        )
    except ValueError:
        summary["publication_qualification_verified"] = False
        reasons.append("grac_snapshot_hash_error")
        return "", latest_ver

    actual_snap_norm = actual_snap.lower()
    digest_matches = latest_pub_snap == actual_snap_norm
    if not digest_matches:
        reasons.append("grac_publication_snapshot_digest_mismatch")

    all_qualified = _qualify_publications_in_session(graph_session, pubs, restored_graph, reasons, summary)
    summary["publication_qualification_verified"] = all_qualified and digest_matches
    summary["latest_publication_attestation_version"] = latest_ver
    return actual_snap_norm, latest_ver


def _validate_manifest_counts(
    counts: Any,
    required_keys: tuple[str, ...],
    reasons: list[str],
) -> dict[str, int] | None:
    """Validate that all required profile count keys exist as non-negative ints."""
    if not isinstance(counts, Mapping):
        reasons.append("grac_pre_backup_manifest_malformed")
        return None
    parsed: dict[str, int] = {}
    for key in required_keys:
        val = counts.get(key)
        if key not in counts or isinstance(val, bool) or not isinstance(val, int) or val < 0:
            reasons.append("grac_pre_backup_manifest_incomplete")
            return None
        parsed[key] = val
    return parsed


def _validate_manifest_assertion_ids(
    raw_aids: Any,
    expected_count: int,
    reasons: list[str],
) -> tuple[str, ...] | None:
    """Validate unique non-empty assertion IDs matching expected count."""
    if not isinstance(raw_aids, list) or not all(isinstance(a, str) and a.strip() for a in raw_aids):
        reasons.append("grac_pre_backup_manifest_malformed")
        return None
    unique_aids = tuple(dict.fromkeys(a.strip() for a in raw_aids))
    if len(unique_aids) != len(raw_aids):
        reasons.append("grac_pre_backup_manifest_malformed")
        return None
    if len(unique_aids) != expected_count:
        reasons.append("grac_pre_backup_manifest_incomplete")
        return None
    return unique_aids


def _validate_manifest_evidence_digests(
    raw_digests: Any,
    expected_count: int,
    reasons: list[str],
) -> dict[str, str] | None:
    """Validate normalized evidence ID -> 64-hex SHA-256 mapping without duplicate keys."""
    if not isinstance(raw_digests, Mapping):
        reasons.append("grac_pre_backup_manifest_malformed")
        return None
    parsed: dict[str, str] = {}
    for eid, dig in raw_digests.items():
        if not isinstance(eid, str) or not isinstance(dig, str):
            reasons.append("grac_pre_backup_manifest_malformed")
            return None
        norm_eid = eid.strip()
        norm_dig = dig.strip().lower()
        if not norm_eid or norm_eid in parsed or not SHA256_HEX_RE.fullmatch(norm_dig):
            reasons.append("grac_pre_backup_manifest_malformed")
            return None
        parsed[norm_eid] = norm_dig
    if len(parsed) != expected_count:
        reasons.append("grac_pre_backup_manifest_incomplete")
        return None
    return parsed


def _parse_pre_backup_manifest(
    expected: Mapping[str, Any] | None,
    profile: str | None,
    reasons: list[str],
) -> tuple[str, dict[str, int], tuple[str, ...], dict[str, str]] | None:
    """Validate structure and completeness of the pre-backup data evidence manifest."""
    if not isinstance(expected, Mapping) or not expected:
        reasons.append("missing_pre_backup_data_evidence")
        return None
    snap = str(expected.get("snapshot_attestation_sha256") or "").strip().lower()
    if not SHA256_HEX_RE.fullmatch(snap):
        reasons.append("grac_pre_backup_manifest_malformed")
        return None
    required_keys = REQUIRED_PRE_BACKUP_COUNTS_COMBINED if profile == "combined" else REQUIRED_PRE_BACKUP_COUNTS_GRAPH
    counts = _validate_manifest_counts(expected.get("counts"), required_keys, reasons)
    if counts is None:
        return None
    assertion_ids = _validate_manifest_assertion_ids(expected.get("assertion_ids"), counts["assertions"], reasons)
    if assertion_ids is None:
        return None
    digests = _validate_manifest_evidence_digests(expected.get("evidence_digests"), counts["evidence"], reasons)
    if digests is None:
        return None
    return snap, counts, assertion_ids, digests


def _chunked(items: Sequence[str], size: int) -> list[Sequence[str]]:
    """Split a sequence into bounded chunks for SQL IN queries."""
    return [items[i : i + size] for i in range(0, len(items), size)]


def _verify_pre_backup_batches(
    graph_session: Any,
    assertion_ids: tuple[str, ...],
    evidence_digests: Mapping[str, str],
    reasons: list[str],
) -> bool:
    """Verify exact pre-backup assertion IDs and evidence digests in bounded SQL IN batches."""
    ok = True
    found_aids: set[str] = set()
    for batch in _chunked(assertion_ids, MANIFEST_BATCH_SIZE):
        rows = graph_session.execute(
            select(RelationshipAssertionORM.id).where(RelationshipAssertionORM.id.in_(batch))
        ).scalars()
        found_aids.update(rows)
    if len(found_aids) != len(assertion_ids):
        ok = False
        reasons.append("grac_pre_backup_assertion_missing")

    evidence_ids = tuple(evidence_digests.keys())
    found_digests: dict[str, str] = {}
    for batch in _chunked(evidence_ids, MANIFEST_BATCH_SIZE):
        rows = graph_session.execute(
            select(RelationshipEvidenceORM.id, RelationshipEvidenceORM.content_sha256).where(
                RelationshipEvidenceORM.id.in_(batch)
            )
        ).all()
        for eid, digest in rows:
            found_digests[str(eid)] = str(digest).lower()
    if found_digests != dict(evidence_digests):
        ok = False
        reasons.append("grac_pre_backup_evidence_digest_mismatch")
    return ok


def _verify_pre_backup_data_evidence(
    graph_session: Any,
    opts: GracRecoveryOptions,
    actual_counts: Mapping[str, int],
    actual_snap: str,
    reasons: list[str],
    summary: dict[str, Any],
) -> None:
    """Verify restored records against the complete pre-backup data evidence manifest."""
    summary["restored_snapshot_attestation_sha256"] = actual_snap
    parsed = _parse_pre_backup_manifest(opts.expected_data_evidence, opts.profile, reasons)
    if parsed is None:
        summary["pre_backup_data_evidence_verified"] = False
        return

    expected_snap, expected_counts, assertion_ids, evidence_digests = parsed
    ok = True
    if actual_snap != expected_snap:
        ok = False
        reasons.append("grac_snapshot_hash_mismatch")
    for key, exp_val in expected_counts.items():
        if actual_counts.get(key) != exp_val:
            ok = False
            reasons.append(f"grac_pre_backup_count_mismatch:{key}")
    if not _verify_pre_backup_batches(graph_session, assertion_ids, evidence_digests, reasons):
        ok = False
    summary["pre_backup_data_evidence_verified"] = ok


def _collect_grac_counts(graph_session: Any) -> dict[str, int]:
    """Collect restored GRAC table row counts."""
    count_queries = (
        ("assets", select(func.count(AssetORM.id))),
        ("assertions", select(func.count(RelationshipAssertionORM.id))),
        ("assertion_events", select(func.count(RelationshipAssertionEventORM.id))),
        ("evidence", select(func.count(RelationshipEvidenceORM.id))),
        ("assertion_evidence_links", select(func.count(RelationshipAssertionEvidenceORM.id))),
        ("projection_revisions", select(func.count(RelationshipProjectionRevisionORM.id))),
        ("projection_edges", select(func.count(RelationshipProjectionEdgeORM.id))),
        ("projection_publications", select(func.count(RelationshipProjectionPublicationORM.id))),
    )
    return {name: int(graph_session.execute(stmt).scalar() or 0) for name, stmt in count_queries}


def _verify_assertion_authority_dependencies(
    assertion_id: str,
    events: list[Any],
    linked_evidence_ids: list[str],
    assertion_bindings: Mapping[str, tuple[str, str | None]],
    evidence_bindings: Mapping[str, tuple[str, str | None]],
) -> bool:
    """Verify assertion, successor, and linked-evidence authority bindings match runtime invariants."""
    ab = assertion_bindings.get(assertion_id)
    if ab is None:
        return False
    for event in events:
        succ_id = getattr(event, "successor_assertion_id", None)
        if succ_id is not None and assertion_bindings.get(str(succ_id)) != ab:
            return False
    return all(evidence_bindings.get(eid) == ab for eid in linked_evidence_ids)


def _verify_full_assertion_lifecycle_history(
    graph_session: Any,
    reasons: list[str],
    summary: dict[str, Any],
) -> None:
    """Validate every assertion's full event stream (resolve_state) and authority dependencies."""
    try:
        snapshot = RelationshipAssertionRepository(graph_session).load_projection_source_snapshot()
    except (ValidationError, ValueError):
        summary["assertion_lifecycle_verified"] = False
        summary["assertion_authority_verified"] = False
        reasons.append("grac_assertion_lifecycle_invalid:snapshot")
        return

    events_by_assertion: dict[str, list[Any]] = {}
    for event in snapshot.events:
        events_by_assertion.setdefault(event.assertion_id, []).append(event)
    evid_by_assertion: dict[str, list[str]] = {}
    for link in snapshot.evidence_links:
        evid_by_assertion.setdefault(link.assertion_id, []).append(link.evidence_id)

    assertion_bindings = {
        str(row[0]): (str(row[1]), str(row[2]) if row[2] is not None else None)
        for row in graph_session.execute(
            select(
                AssertionResourceAuthorityORM.assertion_id,
                AssertionResourceAuthorityORM.resource_class,
                AssertionResourceAuthorityORM.owner_tenant_id,
            )
        ).all()
    }
    evidence_bindings = {
        str(row[0]): (str(row[1]), str(row[2]) if row[2] is not None else None)
        for row in graph_session.execute(
            select(
                EvidenceResourceAuthorityORM.evidence_id,
                EvidenceResourceAuthorityORM.resource_class,
                EvidenceResourceAuthorityORM.owner_tenant_id,
            )
        ).all()
    }

    lifecycle_invalid = 0
    authority_invalid = 0
    for assertion in snapshot.assertions:
        a_events = events_by_assertion.get(assertion.assertion_id, [])
        try:
            resolve_state(a_events)
        except ValidationError:
            lifecycle_invalid += 1
        if not _verify_assertion_authority_dependencies(
            assertion.assertion_id,
            a_events,
            evid_by_assertion.get(assertion.assertion_id, []),
            assertion_bindings,
            evidence_bindings,
        ):
            authority_invalid += 1

    summary["assertion_lifecycle_verified"] = lifecycle_invalid == 0
    summary["assertion_authority_verified"] = authority_invalid == 0
    if lifecycle_invalid > 0:
        reasons.append(f"grac_assertion_lifecycle_invalid:{lifecycle_invalid}")
    if authority_invalid > 0:
        reasons.append(f"grac_assertion_authority_invalid:{authority_invalid}")


def _verify_grac_data_integrity(
    graph_session: Any,
    opts: GracRecoveryOptions,
    reasons: list[str],
    summary: dict[str, Any],
) -> None:
    """Verify restored GRAC data, full lifecycle history, publication attestation, links, outbox, and manifest."""
    counts = _collect_grac_counts(graph_session)
    summary["counts"] = counts
    required_positive = (
        ("assertions", "grac_missing_assertions"),
        ("assertion_events", "grac_missing_assertion_events"),
        ("evidence", "grac_missing_evidence_records"),
        ("assertion_evidence_links", "grac_missing_assertion_evidence_links"),
        ("projection_revisions", "grac_missing_projection_publication"),
        ("projection_publications", "grac_missing_projection_publication"),
    )
    for key, reason in required_positive:
        if counts[key] <= 0 and reason not in reasons:
            reasons.append(reason)

    _verify_grac_orphan_counts(graph_session, reasons)
    _verify_full_assertion_lifecycle_history(graph_session, reasons, summary)
    actual_snap, _latest_ver = _verify_runtime_publication_qualification(graph_session, reasons, summary)
    if opts.profile == "combined":
        _verify_grac_combined_staging(graph_session, reasons, summary)
    else:
        summary["outbox_staging_verified"] = False
        summary["outbox_staging_status"] = "unqualified_split_profile"
    _verify_pre_backup_data_evidence(graph_session, opts, counts, actual_snap, reasons, summary)


def _bind_gate3_snapshot_slots(
    snap_path: Path,
    target_ids: tuple[str, ...],
    file_digest: str,
) -> str | None:
    """Bind restored file_digest strictly into the explicitly named Gate 3 evidence slots."""
    try:
        snapshot = json.loads(snap_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return "agc_snapshot_template_invalid"
    entries = snapshot.get("evidence") if isinstance(snapshot, dict) else None
    if not isinstance(entries, list) or not entries:
        return "agc_snapshot_template_invalid"

    wanted = set(target_ids)
    matched: set[str] = set()
    for entry in entries:
        if isinstance(entry, dict) and entry.get("evidence_id") in wanted:
            entry["content_sha256"] = file_digest
            matched.add(str(entry["evidence_id"]))
    if matched != wanted:
        return "agc_snapshot_target_slot_missing"
    snap_path.write_text(json.dumps(snapshot), encoding="utf-8")
    return None


def _verify_agc_expected_hashes(
    agc_root: Path,
    opts: GracRecoveryOptions,
    reasons: list[str],
    summary: dict[str, Any],
) -> tuple[bytes, bytes] | None:
    """Verify preserved lock, certificate, and pinned verifier hashes match expected pre-backup digests."""
    try:
        lock_bytes = (agc_root / AGC_LOCK_REL).resolve(strict=True).read_bytes()
        cert_bytes = (agc_root / AGC_CERT_REL).resolve(strict=True).read_bytes()
        _ = (agc_root / AGC_SNAPSHOT_REL).resolve(strict=True)
        verifier_sha = compute_agc_verifier_tree_sha256(agc_root)
    except (OSError, ValueError):
        reasons.append("agc_preserved_certificate_files_missing")
        return None

    lock_sha = hashlib.sha256(lock_bytes).hexdigest()
    cert_sha = hashlib.sha256(cert_bytes).hexdigest()
    summary["agc_lock_sha256"] = lock_sha
    summary["agc_cert_sha256"] = cert_sha
    summary["agc_verifier_sha256"] = verifier_sha

    checks = (
        (lock_sha, opts.expected_agc_lock_sha256, "agc_lock_hash_mismatch"),
        (cert_sha, opts.expected_agc_cert_sha256, "agc_cert_hash_mismatch"),
        (verifier_sha, opts.expected_agc_verifier_sha256, "agc_verifier_hash_mismatch"),
    )
    for actual, expected, reason in checks:
        if actual != (expected or "").strip().lower():
            reasons.append(reason)
            return None
    return lock_bytes, cert_bytes


def _require_agc_option_fields(
    opts: GracRecoveryOptions,
    reasons: list[str],
) -> tuple[Path, Path, str] | None:
    """Validate presence of required AGC paths, slot IDs, and expected pre-backup hashes."""
    evidence_id = (opts.agc_evidence_id or "").strip()
    if opts.agc_root is None or opts.agc_evidence_file is None or not evidence_id or not opts.agc_snapshot_evidence_ids:
        reasons.append("missing_agc_certificate_replay_evidence")
        return None
    expected_hashes = (opts.expected_agc_lock_sha256, opts.expected_agc_cert_sha256, opts.expected_agc_verifier_sha256)
    if any(not (h or "").strip() for h in expected_hashes):
        reasons.append("missing_expected_agc_certificate_hashes")
        return None
    return opts.agc_root, opts.agc_evidence_file, evidence_id


def _verify_agc_evidence_digest(
    graph_session: Any,
    evidence_file: Path,
    evidence_id: str,
    reasons: list[str],
    summary: dict[str, Any],
) -> str | None:
    """Compute restored evidence file SHA-256 and confirm exact match against restored DB record."""
    try:
        file_digest = _sha256_file(evidence_file)
    except (OSError, ValueError):
        reasons.append("agc_evidence_file_missing")
        return None
    summary["agc_restored_evidence_sha256"] = file_digest
    restored_row = graph_session.get(RelationshipEvidenceORM, evidence_id)
    if restored_row is None:
        reasons.append("agc_evidence_db_record_missing")
        return None
    if restored_row.content_sha256 != file_digest:
        reasons.append("agc_evidence_db_digest_mismatch")
        return None
    return file_digest


def _validate_agc_inputs(
    graph_session: Any,
    opts: GracRecoveryOptions,
    reasons: list[str],
    summary: dict[str, Any],
) -> tuple[Path, str] | None:
    """Validate preserved AGC paths, source hashes, and restored DB evidence digest."""
    required = _require_agc_option_fields(opts, reasons)
    if required is None:
        return None
    raw_root, evidence_file, evidence_id = required
    try:
        agc_root = raw_root.resolve(strict=True)
    except OSError:
        reasons.append("agc_preserved_certificate_files_missing")
        return None
    if _verify_agc_expected_hashes(agc_root, opts, reasons, summary) is None:
        return None
    file_digest = _verify_agc_evidence_digest(graph_session, evidence_file, evidence_id, reasons, summary)
    if file_digest is None:
        return None
    return agc_root, file_digest


def _resolve_agc_python_interpreter(raw_python: str | None) -> str | None:
    """Make relative interpreter paths absolute without resolving away virtualenv symlinks."""
    candidate = (raw_python or sys.executable).strip()
    if not candidate:
        return None
    abs_path = os.path.abspath(candidate)
    if not os.path.isfile(abs_path) or not os.access(abs_path, os.X_OK):
        return None
    return abs_path


def _run_agc_verifier_subprocess(
    python_bin: str,
    replay_root: Path,
    timeout_seconds: float,
    reasons: list[str],
) -> subprocess.CompletedProcess[str] | None:
    """Execute the pinned AGC verifier subprocess against the staged replay copy."""
    try:
        return subprocess.run(
            [python_bin, "-m", "verifier", "--lock", AGC_LOCK_REL.as_posix()],
            cwd=str(replay_root),
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        reasons.append("agc_certificate_replay_timeout")
        return None
    except OSError:
        reasons.append("agc_certificate_replay_exec_error")
        return None


def _has_unpinned_native_modules(root: Path) -> bool:
    """Return True if any unpinned compiled native extension or .pth file exists under root."""
    return any(p.is_file() and p.suffix.lower() in UNPINNED_NATIVE_SUFFIXES for p in root.rglob("*"))


def _verify_preserved_agc_certificate_replay(
    graph_session: Any,
    opts: GracRecoveryOptions,
    reasons: list[str],
    summary: dict[str, Any],
) -> None:
    """Replay preserved pre-backup Gate 3 AGC certificate read-only with pinned hashes and timeout."""
    summary["qualification_tier"] = "synthetic_gate3_rehearsal"
    summary["agc_certificate_reissued"] = False
    summary["agc_replay_verified"] = False

    validated = _validate_agc_inputs(graph_session, opts, reasons, summary)
    if validated is None:
        return
    agc_root, file_digest = validated

    python_bin = _resolve_agc_python_interpreter(opts.agc_python)
    if python_bin is None:
        reasons.append("agc_python_interpreter_invalid")
        return

    with tempfile.TemporaryDirectory(prefix="fardb-agc-replay-") as tmp_dir:
        replay_root = Path(tmp_dir) / "agc"
        shutil.copytree(agc_root, replay_root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
        if _has_unpinned_native_modules(replay_root):
            reasons.append("agc_verifier_unpinned_native_module")
            return
        copied_hashes = _verify_agc_expected_hashes(replay_root, opts, reasons, summary)
        if copied_hashes is None:
            return
        orig_lock_bytes, orig_cert_bytes = copied_hashes
        bind_err = _bind_gate3_snapshot_slots(
            replay_root / AGC_SNAPSHOT_REL, opts.agc_snapshot_evidence_ids, file_digest
        )
        if bind_err is not None:
            reasons.append(bind_err)
            return
        lock_unchanged = (replay_root / AGC_LOCK_REL).read_bytes() == orig_lock_bytes
        cert_unchanged = (replay_root / AGC_CERT_REL).read_bytes() == orig_cert_bytes
        if not (lock_unchanged and cert_unchanged):
            reasons.append("agc_preserved_certificate_mutated")
            return
        proc = _run_agc_verifier_subprocess(python_bin, replay_root, opts.agc_timeout_seconds, reasons)
        if proc is None:
            return

    passed = proc.returncode == 0 and proc.stdout.strip().startswith("PASS sha256:")
    summary["agc_replay_verified"] = passed
    summary["agc_verifier_exit_code"] = proc.returncode
    if not passed:
        reasons.append("agc_certificate_replay_failed")


def _evaluate_live_active_reasons(
    active_jobs: list[Any],
    active_locks: list[Any],
    reasons: list[str],
) -> None:
    """Validate single-worker job/lock correspondence when --allow-active is enabled."""
    if len(active_jobs) > 1:
        reasons.append(f"multiple_running_jobs:{len(active_jobs)}")
        return
    if not active_jobs:
        if active_locks:
            reasons.append(f"active_lock_without_running_job:{len(active_locks)}")
        return
    workers = {row[1] for row in active_jobs if row[1]}
    holders = {lock.holder_id for lock in active_locks if lock.holder_id}
    if not workers.intersection(holders):
        reasons.append("running_job_without_matching_active_lock")


def _evaluate_active_job_reasons(
    running_jobs: list[Any],
    cancel_requested_jobs: list[Any],
    active_locks: list[Any],
    *,
    allow_active: bool,
    reasons: list[str],
) -> None:
    """Append active job and lock mismatch reasons."""
    if allow_active:
        _evaluate_live_active_reasons(running_jobs + cancel_requested_jobs, active_locks, reasons)
        return
    if running_jobs:
        reasons.append(f"post_restore_running_jobs_present:{len(running_jobs)}")
    if cancel_requested_jobs:
        reasons.append(f"post_restore_cancel_requested_jobs_present:{len(cancel_requested_jobs)}")
    if active_locks:
        reasons.append(f"post_restore_active_locks_present:{len(active_locks)}")


def _evaluate_published_and_skew_reasons(
    *,
    persisted_assets_count: int,
    succeeded_jobs_count: int,
    skew_seconds: float | None,
    max_skew_seconds: float,
    require_published_graph: bool,
    reasons: list[str],
) -> None:
    """Append published-graph and cross-boundary timestamp skew reasons."""
    if require_published_graph:
        if persisted_assets_count <= 0:
            reasons.append("restored_graph_missing_assets")
        if succeeded_jobs_count <= 0:
            reasons.append("restored_graph_missing_succeeded_rebuild")
    if skew_seconds is not None and skew_seconds > max_skew_seconds:
        reasons.append(f"boundary_timestamp_skew_exceeded:{skew_seconds}s>{max_skew_seconds}s")


def _resolve_verification_scope(
    *,
    require_grac_recovery: bool,
    opts: GracRecoveryOptions,
    grac_summary: dict[str, Any] | None,
    overall_pass: bool,
) -> tuple[str, bool]:
    """Return (verification_scope, synthetic_recovery_qualified) without conflating scopes or legacy markers."""
    if not require_grac_recovery:
        return "legacy_boundary_skew_only", False
    if grac_summary and grac_summary.get("publication_membership_mode") == "legacy_v1_marker":
        return "synthetic_grac_legacy_v1_marker", False
    if opts.profile == "combined" or bool(grac_summary and grac_summary.get("outbox_staging_verified")):
        return "synthetic_grac_agc_recovery", overall_pass
    return "synthetic_grac_graph_only_outbox_unqualified", False


def _validate_numeric_bounds(max_skew_seconds: float, agc_timeout_seconds: float) -> None:
    """Validate bounded numeric parameters fail-closed."""
    if not math.isfinite(max_skew_seconds) or max_skew_seconds < 0:
        raise ValueError("max_skew_seconds must be a finite non-negative number")
    if (
        not math.isfinite(agc_timeout_seconds)
        or agc_timeout_seconds <= 0
        or agc_timeout_seconds > MAX_AGC_TIMEOUT_SECONDS
    ):
        raise ValueError(f"agc_timeout_seconds must be finite and within (0, {MAX_AGC_TIMEOUT_SECONDS}]")


def _collect_graph_boundary_state(
    graph_engine: Any,
    opts: GracRecoveryOptions,
    *,
    require_grac_recovery: bool,
    grac_reasons: list[str],
    grac_summary: dict[str, Any] | None,
) -> tuple[list[Any], list[Any], int, int, datetime | None]:
    """Collect graph boundary evidence in one coherent REPEATABLE READ snapshot on PostgreSQL."""
    graph_sf = create_session_factory(graph_engine)
    with graph_sf() as graph_session:
        if graph_engine.dialect.name == "postgresql":
            graph_session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        active_job_rows = list(
            graph_session.execute(
                select(RebuildJobORM.status, RebuildJobORM.active_worker_id).where(
                    RebuildJobORM.status.in_((RebuildJobStatus.RUNNING.value, RebuildJobStatus.CANCEL_REQUESTED.value))
                )
            ).all()
        )
        running_jobs = [r for r in active_job_rows if r[0] == RebuildJobStatus.RUNNING.value]
        cancel_requested_jobs = [r for r in active_job_rows if r[0] == RebuildJobStatus.CANCEL_REQUESTED.value]
        persisted_assets_count = int(graph_session.execute(select(func.count(AssetORM.id))).scalar() or 0)
        succeeded_jobs_count = int(
            graph_session.execute(
                select(func.count(RebuildJobORM.job_id)).where(RebuildJobORM.status == RebuildJobStatus.SUCCEEDED.value)
            ).scalar()
            or 0
        )
        graph_latest = _to_aware_utc(graph_session.execute(select(func.max(RebuildJobORM.updated_at))).scalar())
        if require_grac_recovery and grac_summary is not None:
            _verify_grac_data_integrity(graph_session, opts, grac_reasons, grac_summary)
            _verify_preserved_agc_certificate_replay(graph_session, opts, grac_reasons, grac_summary)
    return running_jobs, cancel_requested_jobs, persisted_assets_count, succeeded_jobs_count, graph_latest


def _collect_coordination_boundary_state(coord_engine: Any) -> tuple[list[Any], datetime | None]:
    """Collect distributed lock records and latest coordination timestamp."""
    with create_session_factory(coord_engine)() as coord_session:
        all_locks = list(coord_session.execute(select(DistributedLockORM)).scalars().all())
        coord_latest = _to_aware_utc(coord_session.execute(select(func.max(DistributedLockORM.updated_at))).scalar())
    return all_locks, coord_latest


def _compute_skew_seconds(graph_latest: datetime | None, coord_latest: datetime | None) -> float | None:
    """Return rounded absolute timestamp skew in seconds when both boundaries have timestamps."""
    if graph_latest is None or coord_latest is None:
        return None
    return round(abs((graph_latest - coord_latest).total_seconds()), 3)


def _filter_active_locks(all_locks: list[Any], current_time: datetime) -> list[Any]:
    """Return locks whose normalized UTC expires_at timestamp is strictly after current_time."""
    active: list[Any] = []
    for lock in all_locks:
        exp = _to_aware_utc(lock.expires_at)
        if exp is not None and exp > current_time:
            active.append(lock)
    return active


def _build_boundary_skew_report(
    *,
    same_boundary: bool,
    running_jobs: list[Any],
    cancel_requested_jobs: list[Any],
    all_locks: list[Any],
    active_locks: list[Any],
    persisted_assets_count: int,
    succeeded_jobs_count: int,
    skew_seconds: float | None,
    max_skew_seconds: float,
    legacy_reasons: list[str],
    grac_reasons: list[str],
    require_grac_recovery: bool,
    opts: GracRecoveryOptions,
    grac_summary: dict[str, Any] | None,
) -> BoundarySkewReport:
    """Assemble the final verdict report with explicit separation of legacy, synthetic, and hosted scopes."""
    all_reasons = tuple(legacy_reasons + grac_reasons)
    overall_pass = not all_reasons
    scope, synthetic_qualified = _resolve_verification_scope(
        require_grac_recovery=require_grac_recovery,
        opts=opts,
        grac_summary=grac_summary,
        overall_pass=overall_pass,
    )
    return BoundarySkewReport(
        status="PASS" if overall_pass else "FAIL",
        same_boundary=same_boundary,
        running_jobs_count=len(running_jobs),
        cancel_requested_jobs_count=len(cancel_requested_jobs),
        active_locks_count=len(active_locks),
        total_locks_count=len(all_locks),
        persisted_assets_count=persisted_assets_count,
        succeeded_jobs_count=succeeded_jobs_count,
        boundary_skew_seconds=skew_seconds,
        max_skew_seconds=max_skew_seconds,
        reasons=all_reasons,
        verification_scope=scope,
        legacy_skew_passed=not legacy_reasons,
        synthetic_recovery_qualified=synthetic_qualified,
        hosted_recovery_qualified=False,
        grac_recovery=grac_summary,
    )


def evaluate_restore_boundary_skew(
    graph_url: str,
    coordination_url: str,
    *,
    max_skew_seconds: float = 300.0,
    allow_active: bool = False,
    require_published_graph: bool = False,
    require_grac_recovery: bool = False,
    grac_options: GracRecoveryOptions | None = None,
    now: datetime | None = None,
) -> BoundarySkewReport:
    """Inspect Graph and Coordination boundaries and optional synthetic GRAC/AGC recovery."""
    if not (graph_url or "").strip() or not (coordination_url or "").strip():
        raise ValueError("graph_url and coordination_url must be non-empty")
    opts = grac_options or GracRecoveryOptions()
    _validate_numeric_bounds(max_skew_seconds, opts.agc_timeout_seconds)

    current_time: datetime = _to_aware_utc(now) or datetime.now(UTC)
    same_boundary = _urls_point_to_same_boundary(graph_url, coordination_url)
    graph_engine = create_engine_from_url(graph_url)
    coord_engine = graph_engine if same_boundary else create_engine_from_url(coordination_url)
    legacy_reasons: list[str] = []
    grac_reasons: list[str] = []
    grac_summary: dict[str, Any] | None = {} if require_grac_recovery else None

    try:
        running_jobs, cancel_requested_jobs, persisted_assets_count, succeeded_jobs_count, graph_latest = (
            _collect_graph_boundary_state(
                graph_engine,
                opts,
                require_grac_recovery=require_grac_recovery,
                grac_reasons=grac_reasons,
                grac_summary=grac_summary,
            )
        )
        all_locks, coord_latest = _collect_coordination_boundary_state(coord_engine)
        if require_grac_recovery and grac_summary is not None:
            _verify_grac_pg_catalog_and_rls(graph_url, opts, grac_reasons, grac_summary)
    finally:
        graph_engine.dispose()
        if not same_boundary:
            coord_engine.dispose()

    active_locks = _filter_active_locks(all_locks, current_time)
    skew_seconds = _compute_skew_seconds(graph_latest, coord_latest)
    _evaluate_active_job_reasons(
        running_jobs, cancel_requested_jobs, active_locks, allow_active=allow_active, reasons=legacy_reasons
    )
    _evaluate_published_and_skew_reasons(
        persisted_assets_count=persisted_assets_count,
        succeeded_jobs_count=succeeded_jobs_count,
        skew_seconds=skew_seconds,
        max_skew_seconds=max_skew_seconds,
        require_published_graph=require_published_graph,
        reasons=legacy_reasons,
    )
    return _build_boundary_skew_report(
        same_boundary=same_boundary,
        running_jobs=running_jobs,
        cancel_requested_jobs=cancel_requested_jobs,
        all_locks=all_locks,
        active_locks=active_locks,
        persisted_assets_count=persisted_assets_count,
        succeeded_jobs_count=succeeded_jobs_count,
        skew_seconds=skew_seconds,
        max_skew_seconds=max_skew_seconds,
        legacy_reasons=legacy_reasons,
        grac_reasons=grac_reasons,
        require_grac_recovery=require_grac_recovery,
        opts=opts,
        grac_summary=grac_summary,
    )


def _add_grac_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register GRAC/AGC recovery verification CLI flags."""
    parser.add_argument("--require-grac-recovery", action="store_true", help="Enable fail-closed GRAC/AGC checks.")
    parser.add_argument("--profile", choices=VALID_GRAC_PROFILES, default=None, help="PostgreSQL ledger profile.")
    parser.add_argument("--source-graph-url", default=None, help="Optional distinct source PG URL for live comparison.")
    parser.add_argument("--expected-catalog-digest", default=None, help="Pre-backup logical-restore catalog SHA-256.")
    parser.add_argument("--owner-role", default=None, help="Expected PostgreSQL owner role (default: postgres).")
    parser.add_argument("--expected-data-evidence-file", type=Path, default=None, help="Pre-backup data evidence JSON.")
    parser.add_argument("--agc-root", type=Path, default=None, help="Preserved pre-backup AGC certificate workspace.")
    parser.add_argument("--agc-evidence-file", type=Path, default=None, help="Restored GRAC evidence artifact file.")
    parser.add_argument("--agc-evidence-id", default=None, help="Restored relationship_evidence.id.")
    parser.add_argument(
        "--agc-snapshot-evidence-id",
        action="append",
        default=[],
        help="Explicit Gate 3 input.snapshot.json evidence_id slot to bind (repeatable).",
    )
    parser.add_argument("--expected-agc-lock-sha256", default=None, help="Expected pre-backup gate3.lock.json SHA-256.")
    parser.add_argument(
        "--expected-agc-cert-sha256", default=None, help="Expected pre-backup certificate-manifest.json SHA-256."
    )
    parser.add_argument(
        "--expected-agc-verifier-sha256", default=None, help="Expected pinned AGC verifier tree SHA-256."
    )
    parser.add_argument("--agc-python", default=None, help="Explicit Python interpreter for AGC replay.")
    parser.add_argument(
        "--agc-timeout-seconds", type=float, default=None, help="AGC replay timeout (0..300s, default: 60s)."
    )


def _build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Check Graph vs Coordination restore skew and optional synthetic GRAC/AGC recovery (H-P2-05)."
    )
    parser.add_argument(
        "--graph-url", default=None, help="Graph DB URL (required explicitly with --require-grac-recovery)."
    )
    parser.add_argument(
        "--coordination-url",
        default=None,
        help="Coordination DB URL (required explicitly with --require-grac-recovery unless --combined-target is set).",
    )
    parser.add_argument(
        "--combined-target",
        action="store_true",
        help="Explicitly bind the coordination boundary to the same target as --graph-url.",
    )
    parser.add_argument("--max-skew-seconds", type=float, default=300.0, help="Max boundary timestamp skew (seconds).")
    parser.add_argument("--allow-active", action="store_true", help="Allow matched active job + lock (live mode).")
    parser.add_argument("--require-published-graph", action="store_true", help="Require assets and SUCCEEDED rebuild.")
    _add_grac_cli_arguments(parser)
    return parser


def _load_expected_data_evidence(path: Path | None) -> Mapping[str, Any] | None:
    """Load an independently preserved pre-backup data evidence JSON file."""
    if path is None:
        return None
    raw = json.loads(path.resolve(strict=True).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("--expected-data-evidence-file must contain a JSON object")
    return raw


def _ambient_coordination_url(source: Mapping[str, str]) -> str:
    """Return the first non-blank ambient coordination URL in settings precedence order."""
    for key in ("COORDINATION_DATABASE_URL", "DATABASE_URL", "POSTGRES_URL"):
        val = (source.get(key) or "").strip()
        if val:
            return val
    return ""


def _resolve_explicit_coordination_url(
    cli_coord_url: str,
    graph_url: str,
    *,
    combined_target: bool,
) -> str:
    """Validate an explicitly provided --coordination-url."""
    coord = cli_coord_url.strip()
    if not coord:
        raise ValueError("--coordination-url must not be blank")
    if combined_target and not _urls_point_to_same_boundary(graph_url, coord):
        raise ValueError("--combined-target conflicts with a different --coordination-url")
    return coord


def _resolve_coordination_target(
    cli_coord_url: str | None,
    graph_url: str,
    *,
    explicit_graph: bool,
    combined_target: bool,
    require_grac_recovery: bool,
    source: Mapping[str, str],
) -> str:
    """Resolve coordination URL fail-closed without silently binding to an ambient live database."""
    if cli_coord_url is not None:
        return _resolve_explicit_coordination_url(cli_coord_url, graph_url, combined_target=combined_target)
    if combined_target:
        return graph_url
    if require_grac_recovery:
        raise ValueError("Strict recovery qualification requires explicit --coordination-url or --combined-target")
    ambient = _ambient_coordination_url(source)
    if not explicit_graph:
        return ambient or graph_url
    if ambient and not _urls_point_to_same_boundary(graph_url, ambient):
        raise ValueError(
            "Refusing to combine explicit --graph-url with ambient coordination environment URL; "
            "pass --coordination-url or --combined-target"
        )
    return graph_url


def _resolve_graph_target(
    cli_graph_url: str | None,
    *,
    require_grac_recovery: bool,
    source: Mapping[str, str],
) -> tuple[str, bool]:
    """Resolve graph URL and whether it was supplied explicitly on the CLI."""
    if cli_graph_url is not None:
        graph_url = cli_graph_url.strip()
        if not graph_url:
            raise ValueError("--graph-url must not be blank")
        return graph_url, True
    if require_grac_recovery:
        raise ValueError("Strict recovery qualification requires explicit --graph-url")
    graph_url = (source.get("ASSET_GRAPH_DATABASE_URL") or "").strip()
    if not graph_url:
        raise ValueError("ASSET_GRAPH_DATABASE_URL or --graph-url is required")
    return graph_url, False


def _resolve_boundary_urls(
    cli_graph_url: str | None,
    cli_coord_url: str | None,
    *,
    combined_target: bool = False,
    require_grac_recovery: bool = False,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Resolve and validate (graph_url, coordination_url) fail-closed before opening any DB connection."""
    source = os.environ if env is None else env
    graph_url, explicit_graph = _resolve_graph_target(
        cli_graph_url, require_grac_recovery=require_grac_recovery, source=source
    )
    coordination_url = _resolve_coordination_target(
        cli_coord_url,
        graph_url,
        explicit_graph=explicit_graph,
        combined_target=combined_target,
        require_grac_recovery=require_grac_recovery,
        source=source,
    )
    return graph_url, coordination_url


def _reject_recovery_args_without_strict_mode(args: argparse.Namespace) -> None:
    """Reject explicitly supplied recovery-only CLI inputs when --require-grac-recovery is not set."""
    if args.require_grac_recovery:
        return
    recovery_fields = (
        args.profile,
        args.source_graph_url,
        args.expected_catalog_digest,
        args.owner_role,
        args.expected_data_evidence_file,
        args.agc_root,
        args.agc_evidence_file,
        args.agc_evidence_id,
        args.agc_snapshot_evidence_id or None,
        args.expected_agc_lock_sha256,
        args.expected_agc_cert_sha256,
        args.expected_agc_verifier_sha256,
        args.agc_python,
        args.agc_timeout_seconds,
    )
    if any(val is not None for val in recovery_fields):
        raise ValueError("Recovery-only CLI options require --require-grac-recovery")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning 0 on PASS, 1 on FAIL, 2 on usage/configuration error."""
    args = _build_parser().parse_args(argv)
    try:
        _reject_recovery_args_without_strict_mode(args)
        graph_url, coordination_url = _resolve_boundary_urls(
            args.graph_url,
            args.coordination_url,
            combined_target=args.combined_target,
            require_grac_recovery=args.require_grac_recovery,
        )
    except ValueError as exc:
        print(json.dumps({"status": "ERROR", "reason": str(exc)}), file=sys.stderr)
        return USAGE_ERROR

    try:
        data_evidence = _load_expected_data_evidence(args.expected_data_evidence_file)
    except (ValueError, OSError):
        print(
            json.dumps({"status": "FAIL", "reason": "grac_pre_backup_manifest_unreadable_or_malformed"}),
            file=sys.stderr,
        )
        return CHECK_FAILED

    try:
        grac_opts = GracRecoveryOptions(
            profile=args.profile,
            source_graph_url=args.source_graph_url,
            expected_catalog_digest=args.expected_catalog_digest,
            owner_role=args.owner_role or "postgres",
            expected_data_evidence=data_evidence,
            agc_root=args.agc_root,
            agc_evidence_file=args.agc_evidence_file,
            agc_evidence_id=args.agc_evidence_id,
            agc_snapshot_evidence_ids=tuple(args.agc_snapshot_evidence_id),
            expected_agc_lock_sha256=args.expected_agc_lock_sha256,
            expected_agc_cert_sha256=args.expected_agc_cert_sha256,
            expected_agc_verifier_sha256=args.expected_agc_verifier_sha256,
            agc_python=args.agc_python or os.getenv("FARDB_R1_AGC_PYTHON"),
            agc_timeout_seconds=(
                DEFAULT_AGC_TIMEOUT_SECONDS if args.agc_timeout_seconds is None else args.agc_timeout_seconds
            ),
        )
        report = evaluate_restore_boundary_skew(
            graph_url,
            coordination_url,
            max_skew_seconds=args.max_skew_seconds,
            allow_active=args.allow_active,
            require_published_graph=args.require_published_graph,
            require_grac_recovery=args.require_grac_recovery,
            grac_options=grac_opts,
        )
    except ValueError as exc:
        print(json.dumps({"status": "ERROR", "reason": str(exc)}), file=sys.stderr)
        return USAGE_ERROR
    except Exception as exc:
        print(json.dumps({"status": "FAIL", "reason": f"database_check_error:{type(exc).__name__}"}), file=sys.stderr)
        return CHECK_FAILED

    print(json.dumps(report.to_dict(), indent=2))
    return SUCCESS if report.status == "PASS" else CHECK_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
