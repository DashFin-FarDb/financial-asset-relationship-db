"""Operator CLI for the GRAC Ingestion Airlock (JSON/NDJSON/CSV files, outbound API pull, and quarantine verification).

Examples:
  # Dry-run messy CSV/NDJSON file against sample or DB-loaded entity universe:
  python scripts/ingest_grac_data.py --file ./drops/messy_bonds.csv --allowed-root ./drops --dry-run

  # Verify tamper-evident hash chain of a quarantine spool file:
  python scripts/ingest_grac_data.py --verify-quarantine ./var/quarantine.ndjson
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from src.config.settings import get_settings
from src.data.database import create_engine_from_url, create_session_factory
from src.data.db_models import AssetORM
from src.data.repository import session_scope
from src.data.resource_authority import (
    ResourceAccessDeniedError,
    ResourceAuthorityScope,
    TenantAuthorityUnavailableError,
)
from src.data.sample_data import create_sample_database
from src.ingestion.connectors.api_connector import ResilientGRACAPIConnector
from src.ingestion.entity_resolver import CanonicalEntity, DeterministicEntityResolver
from src.ingestion.normalizer import DirtyRecordNormalizer, parse_strict_bitemporal_utc
from src.ingestion.pipeline import (
    IngestionAirlockPipeline,
    IngestionBatchReport,
    build_proposer_authority_context,
)
from src.ingestion.quarantine import QuarantineLedger, verify_quarantine_spool_file
from src.ingestion.security import PathConfinementError, validate_confined_file_path


@contextmanager
def _optional_db_session(database_url: str | None, *, read_only: bool = False) -> Iterator[Session | None]:
    if not database_url:
        yield None
        return
    parsed_url = make_url(database_url)
    is_sqlite = parsed_url.get_backend_name() == "sqlite"
    if read_only and is_sqlite and parsed_url.database and parsed_url.database != ":memory:":
        if not Path(parsed_url.database).is_file():
            raise RuntimeError("dry_run_database_not_found")
    engine = create_engine_from_url(database_url)
    factory = create_session_factory(engine)
    try:
        if read_only:
            with factory() as session:
                try:
                    if is_sqlite:
                        session.execute(text("PRAGMA query_only = ON"))
                    yield session
                finally:
                    session.rollback()
        else:
            with session_scope(factory) as session:
                yield session
    finally:
        engine.dispose()


def _load_entities(
    session: Session | None,
    entities_json_path: Path | None,
    *,
    dry_run: bool,
) -> list[CanonicalEntity]:
    by_id: dict[str, CanonicalEntity] = {}
    if entities_json_path:
        raw = json.loads(entities_json_path.read_text(encoding="utf-8"))
        for entry in raw:
            ent = CanonicalEntity(
                entity_id=str(entry["entity_id"]),
                symbol=str(entry.get("symbol") or entry["entity_id"]),
                name=str(entry.get("name") or entry["entity_id"]),
                entity_type=str(entry.get("entity_type") or "Asset"),
                aliases=tuple(str(a) for a in entry.get("aliases", ())),
            )
            by_id[ent.entity_id] = ent

    if session is not None:
        for row in session.execute(select(AssetORM).order_by(AssetORM.id)).scalars().all():
            if row.id in by_id:
                continue
            ent_type = row.asset_class or "Asset"
            if row.issuer_id is not None and ent_type.lower() in {"fixed income", "fixed_income"}:
                ent_type = "Bond"
            by_id[row.id] = CanonicalEntity(
                entity_id=row.id,
                symbol=row.symbol or row.id,
                name=row.name or row.id,
                entity_type=ent_type,
            )

    if not by_id:
        if not dry_run:
            raise RuntimeError("no_governed_entities_in_database")
        sample_graph = create_sample_database()
        return [
            CanonicalEntity(
                entity_id=str(asset.id),
                symbol=str(getattr(asset, "symbol", asset.id)),
                name=str(getattr(asset, "name", asset.id)),
                entity_type=(
                    "Bond"
                    if type(asset).__name__ == "Bond"
                    else str(getattr(getattr(asset, "asset_class", None), "value", type(asset).__name__))
                ),
            )
            for asset in sample_graph.assets.values()
        ]
    return list(by_id.values())


def _read_bounded_file(confined_path: Path, *, max_bytes: int) -> bytes:
    """Read up to ``max_bytes + 1`` bytes so oversized batch files cannot exhaust memory."""
    with confined_path.open("rb") as handle:
        return handle.read(max_bytes + 1)


def _ingest_local_file(
    confined_path: Path,
    *,
    pipeline: IngestionAirlockPipeline,
    source_id: str,
    proposer_actor: str,
    session: Session | None,
    authority_scope: ResourceAuthorityScope | None,
    default_effective_from_raw: str | None,
    dry_run: bool,
) -> IngestionBatchReport:
    raw_bytes = _read_bounded_file(confined_path, max_bytes=pipeline.max_batch_bytes)
    default_eff = (
        parse_strict_bitemporal_utc(default_effective_from_raw, field_name="default_effective_from")
        if default_effective_from_raw
        else None
    )
    ctx = build_proposer_authority_context(proposer_actor)
    suffix = confined_path.suffix.lower()
    source_ref = f"file://{confined_path.name}"

    if suffix == ".csv":
        return pipeline.ingest_csv_bytes(
            raw_bytes,
            source_id=source_id,
            transport="cli_file",
            proposer_ctx=ctx,
            session=None if dry_run else session,
            authority_scope=authority_scope,
            fallback_source_ref=source_ref,
            default_effective_from=default_eff,
            dry_run=dry_run,
        )
    if suffix in {".ndjson", ".jsonl"}:
        return pipeline.ingest_ndjson_lines(
            raw_bytes.splitlines(),
            source_id=source_id,
            transport="cli_file",
            proposer_ctx=ctx,
            session=None if dry_run else session,
            authority_scope=authority_scope,
            fallback_source_ref=source_ref,
            default_effective_from=default_eff,
            dry_run=dry_run,
        )
    return pipeline.ingest_raw_json_batch(
        raw_bytes,
        source_id=source_id,
        transport="cli_file",
        proposer_ctx=ctx,
        session=None if dry_run else session,
        authority_scope=authority_scope,
        fallback_source_ref=source_ref,
        default_effective_from=default_eff,
        dry_run=dry_run,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    """Build argument parser for the GRAC Ingestion Airlock CLI."""
    parser = argparse.ArgumentParser(
        prog="ingest_grac_data.py",
        description="GRAC Ingestion Airlock CLI — deterministic dirty-data ingestion and quarantine verification.",
    )
    parser.add_argument("--file", help="Path to local .json, .ndjson/.jsonl, or .csv batch file.")
    parser.add_argument(
        "--allowed-root",
        default=".",
        help="Confined directory root for --file (blocks symlink/path traversal outside root).",
    )
    parser.add_argument("--pull-api", help="HTTPS URL of an allowlisted external REST feed to pull.")
    parser.add_argument(
        "--allow-host",
        action="append",
        default=[],
        help="Explicitly allowlisted hostname for --pull-api (repeatable).",
    )
    parser.add_argument("--verify-quarantine", help="Verify hash-chain integrity of an NDJSON quarantine spool file.")
    parser.add_argument("--quarantine-spool", help="Optional path to append 0600 digest-only quarantine receipts.")
    parser.add_argument("--database-url", help="Durable SQLAlchemy database URL (required unless --dry-run).")
    parser.add_argument("--entities-json", help="Optional canonical entity JSON file within --allowed-root.")
    parser.add_argument("--source-id", default="cli_batch", help="Bounded source identifier (default: cli_batch).")
    parser.add_argument("--proposer", default="cli:operator", help="GRAC proposer principal actor_id.")
    parser.add_argument(
        "--tenant-id",
        default=None,
        help="Canonical non-reserved tenant ID matching an active T1 registry grant (required unless --dry-run).",
    )
    parser.add_argument(
        "--auth-token-env",
        default=None,
        help="Environment variable holding an authenticated bearer JWT matching --proposer (never pass raw tokens).",
    )
    parser.add_argument(
        "--service-credential-env",
        default=None,
        help="Environment variable holding a service credential bound to an immutable T1 service principal.",
    )
    parser.add_argument("--default-effective-from", help="Fallback UTC ISO-8601 effective_from timestamp.")
    parser.add_argument(
        "--min-confidence-bp",
        type=int,
        default=None,
        help="Minimum confidence basis points [0..10000] (defaults to centralized settings).",
    )
    parser.add_argument(
        "--min-tie-margin-bp",
        type=int,
        default=None,
        help="Minimum tie-break margin basis points (defaults to centralized settings).",
    )
    parser.add_argument("--no-fuzzy", action="store_true", help="Disable Tier-4 fuzzy string matching.")
    parser.add_argument(
        "--dry-run", action="store_true", help="Run full security, digest, and fuzzy resolution with no DB writes."
    )
    return parser


def _resolve_cli_authority(args: argparse.Namespace) -> ResourceAuthorityScope | None:
    """Resolve verified tenant-private operator authority for durable CLI runs."""
    if args.dry_run:
        return None
    import os

    from api.resource_authority import resolve_operator_cli_tenant_authority

    auth_token: str | None = None
    if getattr(args, "auth_token_env", None):
        env_name = str(args.auth_token_env).strip()
        auth_token = os.getenv(env_name, "")
        if not auth_token:
            raise ResourceAccessDeniedError("Configured CLI bearer token environment variable is empty or unset")

    service_credential: str | None = None
    if getattr(args, "service_credential_env", None):
        env_name = str(args.service_credential_env).strip()
        service_credential = os.getenv(env_name, "")
        if not service_credential:
            raise ResourceAccessDeniedError("Configured CLI service credential environment variable is empty or unset")

    return resolve_operator_cli_tenant_authority(
        principal_id=args.proposer,
        tenant_id=args.tenant_id,
        classification_source=f"cli:ingest_grac_data:{args.source_id}",
        auth_token=auth_token,
        service_credential=service_credential,
    )


def _execute_cli_source(
    args: argparse.Namespace,
    *,
    settings: object,
    pipeline: IngestionAirlockPipeline,
    session: Session | None,
    authority_scope: ResourceAuthorityScope | None,
) -> IngestionBatchReport | None:
    """Execute either local file or allowlisted API ingestion; return None on handled CLI error."""
    if args.file:
        try:
            confined = validate_confined_file_path(args.file, allowed_root=args.allowed_root)
        except PathConfinementError as exc:
            print(json.dumps({"error": exc.reason_code}, sort_keys=True), file=sys.stderr)
            return None
        return _ingest_local_file(
            confined,
            pipeline=pipeline,
            source_id=args.source_id,
            proposer_actor=args.proposer,
            session=session,
            authority_scope=authority_scope,
            default_effective_from_raw=args.default_effective_from,
            dry_run=args.dry_run,
        )

    allowed_hosts = (
        frozenset(args.allow_host) if args.allow_host else settings.grac_ingestion_allowed_outbound_hosts  # type: ignore[attr-defined]
    )
    connector = ResilientGRACAPIConnector(
        provider_name=args.source_id,
        allowed_hosts=allowed_hosts,
        pipeline=pipeline,
        max_batch_bytes=settings.grac_ingestion_max_batch_bytes,  # type: ignore[attr-defined]
    )
    try:
        default_eff = (
            parse_strict_bitemporal_utc(args.default_effective_from, field_name="default_effective_from")
            if args.default_effective_from
            else None
        )
        return connector.pull_and_ingest(
            args.pull_api,
            proposer_ctx=build_proposer_authority_context(args.proposer),
            session=session,
            authority_scope=authority_scope,
            default_effective_from=default_eff,
            dry_run=args.dry_run,
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        if session is not None:
            session.rollback()
        reason = getattr(exc, "reason_code", type(exc).__name__)
        print(json.dumps({"error": str(reason)}, sort_keys=True), file=sys.stderr)
        return None


def main(argv: list[str] | None = None) -> int:
    """Execute the GRAC Ingestion Airlock CLI."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.verify_quarantine:
        valid, count, err = verify_quarantine_spool_file(args.verify_quarantine, require_exists=True)
        print(
            json.dumps(
                {"chain_valid": valid, "verified_receipt_count": count, "verification_error": err},
                indent=2,
                sort_keys=True,
            )
        )
        return 0 if valid else 2

    if not args.file and not args.pull_api:
        parser.error("Provide --file, --pull-api, or --verify-quarantine.")
    if args.dry_run and args.quarantine_spool:
        parser.error("--quarantine-spool cannot be used with --dry-run (dry-run forbids persistent mutations).")
    if not args.dry_run and not args.database_url:
        parser.error("--database-url is required unless --dry-run is specified.")
    if not args.dry_run and not args.tenant_id:
        parser.error("--tenant-id is required unless --dry-run is specified.")

    settings = get_settings()
    try:
        authority_scope = _resolve_cli_authority(args)
    except (ResourceAccessDeniedError, TenantAuthorityUnavailableError, ValueError) as exc:
        print(json.dumps({"error": "authority_denied", "detail": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2

    min_confidence_bp = (
        args.min_confidence_bp if args.min_confidence_bp is not None else settings.grac_ingestion_min_confidence_bp
    )
    min_tie_margin_bp = (
        args.min_tie_margin_bp if args.min_tie_margin_bp is not None else settings.grac_ingestion_min_tie_margin_bp
    )
    try:
        spool_target = (
            None if args.dry_run else (args.quarantine_spool or settings.grac_ingestion_quarantine_spool_path)
        )
        ledger = QuarantineLedger(spool_path=spool_target)
        entities_path = (
            validate_confined_file_path(args.entities_json, allowed_root=args.allowed_root)
            if args.entities_json
            else None
        )
    except PathConfinementError as exc:
        print(json.dumps({"error": exc.reason_code}, sort_keys=True), file=sys.stderr)
        return 2

    try:
        with _optional_db_session(args.database_url, read_only=args.dry_run) as session:
            entities = _load_entities(session, entities_path, dry_run=args.dry_run)
            resolver = DeterministicEntityResolver(
                entities,
                min_confidence_bp=min_confidence_bp,
                min_tie_margin_bp=min_tie_margin_bp,
            )
            pipeline_kwargs: dict[str, object] = {
                "entity_resolver": resolver,
                "normalizer": DirtyRecordNormalizer(),
                "quarantine_ledger": ledger,
                "max_packet_bytes": settings.grac_ingestion_max_packet_bytes,
                "max_batch_bytes": settings.grac_ingestion_max_batch_bytes,
                "max_batch_records": settings.grac_ingestion_max_batch_records,
                "allow_fuzzy": not args.no_fuzzy,
            }
            if authority_scope is not None and authority_scope.tenant_id is not None:
                pipeline_kwargs["tenant_id"] = authority_scope.tenant_id
            pipeline = IngestionAirlockPipeline(**pipeline_kwargs)  # type: ignore[arg-type]

            report = _execute_cli_source(
                args,
                settings=settings,
                pipeline=pipeline,
                session=session,
                authority_scope=authority_scope,
            )
            if report is None:
                return 2
    except RuntimeError as exc:
        print(json.dumps({"error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2

    print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
