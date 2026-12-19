"""MCP server entrypoint for asset graph operations."""

import argparse
import copy
import json
import threading

from mcp.server.fastmcp import FastMCP

from src.ingestion.entity_resolver import DeterministicEntityResolver
from src.ingestion.pipeline import (
    IngestionAirlockPipeline,
    build_proposer_authority_context,
)
from src.ingestion.quarantine import QuarantineLedger
from src.logic.asset_graph import AssetRelationshipGraph
from src.models.financial_models import AssetClass, Equity

# Shared lock for graph access and MCP quarantine ledger
_graph_lock = threading.Lock()
_mcp_quarantine_ledger = QuarantineLedger()


class _ThreadSafeGraph:  # pylint: disable=too-few-public-methods
    """Proxy that serializes all access to the underlying graph via a lock."""

    def __init__(self, graph_obj: AssetRelationshipGraph, lock: threading.Lock):
        """
        Initialize the thread-safe proxy that guards access to an AssetRelationshipGraph.

        Parameters:
            graph_obj (AssetRelationshipGraph): Underlying shared graph instance to proxy.
            lock (threading.Lock): Lock used to synchronize all access to the underlying graph.
        """
        self._graph = graph_obj
        self._lock = lock

    def __getattr__(self, name: str):
        """
        Resolve attribute access under a lock to avoid race conditions.

        If the attribute is callable, returns a wrapper that locks around calls;
        otherwise, returns a defensive deep copy of the attribute.
        """
        # Resolve the attribute under lock to avoid races.
        with self._lock:
            attr = getattr(self._graph, name)

            if callable(attr):

                def _wrapped(*args, **kwargs):
                    """Wrap callable attribute calls in a lock for thread-safe access."""
                    with self._lock:
                        return attr(*args, **kwargs)

                return _wrapped

            # For non-callable attributes, return a defensive copy so callers cannot
            # mutate shared state without holding the lock.
            # Deepcopy must occur INSIDE the lock context.
            return copy.deepcopy(attr)


# Global, thread-safe graph instance shared across MCP calls.
graph = _ThreadSafeGraph(AssetRelationshipGraph(), _graph_lock)


def _get_3d_layout_resource() -> str:
    """
    Return the current 3D visualization payload for UI and spatial reasoning.

    The payload encodes:

    - asset_ids: sequence of asset identifiers corresponding to positions
    - positions: list of [x, y, z] coordinates for each asset
    - colors: color values for each asset
    - hover: hover/label metadata for each asset

    Returns:
        A JSON-formatted string containing the visualization data.
    """
    positions, asset_ids, colors, hover = graph.get_3d_visualization_data_enhanced()
    return json.dumps(
        {
            "asset_ids": asset_ids,
            "positions": positions.tolist(),
            "colors": colors,
            "hover": hover,
        }
    )


def _verify_mcp_operator_authority(auth_token: str) -> tuple[str | None, str | None]:
    """Verify an operator JWT and current singleton tenant binding for MCP quarantine inspection."""
    token_clean = (auth_token or "").strip()
    if not token_clean:
        return (
            None,
            json.dumps(
                {"error": "authentication_required", "detail": "Operator auth_token is required"},
                sort_keys=True,
            ),
        )
    try:
        from api.auth import get_current_rebuild_operator_user
        from api.resource_authority import authenticate_bearer_token_string, resolve_tenant_private_authority
        from src.config.settings import get_settings

        settings = get_settings()
        principal = authenticate_bearer_token_string(token_clean, request=None)
        get_current_rebuild_operator_user(current_user=principal.user, settings=settings, request=None)
        scope = resolve_tenant_private_authority(
            principal,
            classification_source="mcp:quarantine:read",
        )
        return scope.tenant_id, None
    except Exception as exc:  # pylint: disable=broad-exception-caught
        return None, json.dumps({"error": "forbidden", "detail": type(exc).__name__}, sort_keys=True)


def _resolve_active_mcp_quarantine_ledger() -> QuarantineLedger:
    """Resolve the API process-shared durable quarantine ledger, falling back only when API runtime is absent."""
    try:
        from api.routers.ingestion import get_shared_quarantine_ledger
    except ImportError:  # pragma: no cover - fallback when API package is unavailable
        return _mcp_quarantine_ledger
    return get_shared_quarantine_ledger()


def _run_mcp_dry_run_ingestion(
    raw_bytes: bytes,
    *,
    is_batch: bool,
    source_id: str,
    allow_fuzzy: bool,
) -> str:
    """Execute dry-run GRAC ingestion over in-memory assets with zero shared or durable mutations."""
    assets_snapshot = list(graph.assets.values())
    ephemeral_ledger = QuarantineLedger(spool_path=None)
    try:
        from src.config.settings import get_settings

        cfg = get_settings()
        resolver = DeterministicEntityResolver.from_fardb_assets(
            assets_snapshot,
            min_confidence_bp=cfg.grac_ingestion_min_confidence_bp,
            min_tie_margin_bp=cfg.grac_ingestion_min_tie_margin_bp,
        )
        pipeline = IngestionAirlockPipeline(
            entity_resolver=resolver,
            quarantine_ledger=ephemeral_ledger,
            max_packet_bytes=cfg.grac_ingestion_max_packet_bytes,
            max_batch_bytes=cfg.grac_ingestion_max_batch_bytes,
            max_batch_records=cfg.grac_ingestion_max_batch_records,
            allow_fuzzy=allow_fuzzy,
        )
    except Exception:  # pragma: no cover - standalone MCP fallback without API env vars
        resolver = DeterministicEntityResolver.from_fardb_assets(assets_snapshot)
        pipeline = IngestionAirlockPipeline(
            entity_resolver=resolver,
            quarantine_ledger=ephemeral_ledger,
            allow_fuzzy=allow_fuzzy,
        )
    ctx = build_proposer_authority_context("mcp:dry_run")
    if is_batch:
        report = pipeline.ingest_raw_json_batch(
            raw_bytes,
            source_id=source_id,
            transport="mcp_tool",
            proposer_ctx=ctx,
            session=None,
            dry_run=True,
        )
        return json.dumps(report.to_dict(), sort_keys=True)
    item = pipeline.ingest_raw_packet(
        raw_bytes,
        source_id=source_id,
        transport="mcp_tool",
        proposer_ctx=ctx,
        session=None,
        dry_run=True,
    )
    return json.dumps(item.to_dict(), sort_keys=True)


def _run_mcp_durable_ingestion(
    raw_bytes: bytes,
    *,
    is_batch: bool,
    source_id: str,
    token_clean: str,
    allow_fuzzy: bool,
) -> str:
    """Authenticate ``token_clean`` against current server bindings and persist tenant-private proposals."""
    from api.auth import enforce_assertion_proposer_rbac
    from api.resource_authority import authenticate_bearer_token_string, resolve_tenant_private_authority
    from api.routers.assertions import _assertion_repository_session
    from api.routers.ingestion import build_runtime_pipeline
    from src.config.settings import get_settings
    from src.ingestion.security import validate_source_identifier

    settings = get_settings()
    principal = authenticate_bearer_token_string(token_clean, request=None)
    enforce_assertion_proposer_rbac(principal.user, settings, request=None)
    safe_source = validate_source_identifier(source_id)
    authority_scope = resolve_tenant_private_authority(
        principal,
        classification_source=f"mcp:ingest:{safe_source}",
    )
    if authority_scope.tenant_id is None:
        from src.data.resource_authority import ResourceAccessDeniedError

        raise ResourceAccessDeniedError("Explicit tenant-private scope required for MCP ingestion")

    ctx = build_proposer_authority_context(authority_scope.principal_id)
    with _assertion_repository_session() as session:
        pipeline = build_runtime_pipeline(
            session,
            settings,
            tenant_id=authority_scope.tenant_id,
            allow_fuzzy=allow_fuzzy,
        )
        if is_batch:
            report = pipeline.ingest_raw_json_batch(
                raw_bytes,
                source_id=safe_source,
                transport="mcp_tool",
                proposer_ctx=ctx,
                session=session,
                authority_scope=authority_scope,
            )
            return json.dumps(report.to_dict(), sort_keys=True)
        item = pipeline.ingest_raw_packet(
            raw_bytes,
            source_id=safe_source,
            transport="mcp_tool",
            proposer_ctx=ctx,
            session=session,
            authority_scope=authority_scope,
        )
        return json.dumps(item.to_dict(), sort_keys=True)


def _register_mcp_handlers(mcp: FastMCP) -> None:
    """
    Register MCP handlers on the given FastMCP application.

    Registers a tool that validates Equity data and, if the graph supports mutation, inserts the new Equity into the
    shared asset graph; and registers a resource at "graph://data/3d-layout" that serves the current 3D visualization
    payload as JSON.

    Parameters:
        mcp (FastMCP): FastMCP application instance to attach the tool and resource to.
    """

    def add_equity_node(
        asset_id: str,
        symbol: str,
        name: str,
        sector: str,
        price: float,
    ) -> str:
        """
        Validate an equity's data and, if supported, add it to the shared asset graph.

        Parameters:
            asset_id (str): Unique identifier for the equity.
            symbol (str): Ticker symbol for the equity.
            name (str): Human-readable name of the equity.
            sector (str): Market sector the equity belongs to.
            price (float): Current price of the equity.

        Returns:
            str: On success, returns either
                - "Successfully added: {name} ({symbol})" if the equity was inserted into the shared graph, or
                - "Successfully validated (Graph mutation not supported): {name} ({symbol})" if validation succeeded but
                  the graph does not support mutation.
                If validation fails, returns "Validation Error: {error_message}" with the validation error details.
        """
        try:
            new_equity = Equity(
                id=asset_id,
                symbol=symbol,
                name=name,
                asset_class=AssetClass.EQUITY,
                sector=sector,
                price=price,
            )
            add_asset = getattr(graph, "add_asset", None)
            if callable(add_asset):
                add_asset(new_equity)
                return f"Successfully added: {new_equity.name} ({new_equity.symbol})"
            return f"Successfully validated (Graph mutation not supported): {new_equity.name} ({new_equity.symbol})"
        except ValueError as e:
            return f"Validation Error: {str(e)}"

    def ingest_grac_assertions(
        records_json: str,
        source_id: str = "mcp_client",
        auth_token: str = "",
        dry_run: bool = False,
        allow_fuzzy: bool = True,
    ) -> str:
        """
        Validate, fuzzy-resolve, and ingest messy JSON assertion records through the GRAC Ingestion Airlock.

        When ``dry_run=False``, ``auth_token`` must be a valid FarDB proposer JWT and proposals are
        persisted to durable GRAC storage as ``Proposed`` assertions with SHA-256 evidence digests.
        When ``dry_run=True``, evaluates records against the in-memory governed graph without DB writes.
        """
        from src.ingestion.security import is_json_batch_document

        raw_bytes = (records_json or "").encode("utf-8", errors="surrogatepass")
        is_batch = raw_bytes.lstrip().startswith(b"[") or is_json_batch_document(raw_bytes)
        if dry_run:
            return _run_mcp_dry_run_ingestion(
                raw_bytes,
                is_batch=is_batch,
                source_id=source_id,
                allow_fuzzy=allow_fuzzy,
            )

        token_clean = (auth_token or "").strip()
        if not token_clean:
            return json.dumps(
                {"error": "authentication_required", "detail": "auth_token is required unless dry_run=True"}
            )
        try:
            return _run_mcp_durable_ingestion(
                raw_bytes,
                is_batch=is_batch,
                source_id=source_id,
                token_clean=token_clean,
                allow_fuzzy=allow_fuzzy,
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            return json.dumps({"error": "ingestion_rejected", "detail": type(exc).__name__})

    def get_grac_quarantine_summary(auth_token: str = "", limit: int = 20) -> str:
        """Return recent tenant-scoped digest-only quarantine receipts for an authenticated rebuild operator."""
        verified_tenant_id, auth_error = _verify_mcp_operator_authority(auth_token)
        if auth_error is not None or verified_tenant_id is None:
            return auth_error or json.dumps(
                {"error": "forbidden", "detail": "Tenant authority required"}, sort_keys=True
            )

        active_ledger = _resolve_active_mcp_quarantine_ledger()
        valid, count, err = active_ledger.verify_integrity()
        receipts = [
            r.to_dict()
            for r in active_ledger.recent_receipts(limit=max(1, min(limit, 100)), tenant_id=verified_tenant_id)
        ]
        return json.dumps(
            {
                "chain_valid": valid,
                "head_sha256": active_ledger.head_sha256,
                "receipts": receipts,
                "total_sequence": active_ledger.total_sequence,
                "verification_error": err,
                "verified_receipt_count": count,
            },
            sort_keys=True,
        )

    mcp.tool()(add_equity_node)
    mcp.tool()(ingest_grac_assertions)
    mcp.tool()(get_grac_quarantine_summary)
    mcp.resource("graph://data/3d-layout")(_get_3d_layout_resource)


def _build_mcp_app():
    """
    Create and configure the FastMCP application used by the relationship manager.

    Registers an `add_equity_node` tool that validates (and, if supported by
    the module-level graph, adds) an Equity asset, and a
    `graph://data/3d-layout` resource that returns the current 3D
    visualization data as a JSON string.

    Returns:
        mcp (FastMCP): Configured FastMCP application instance.
    """
    mcp = FastMCP("DashFin-Relationship-Manager")
    _register_mcp_handlers(mcp)
    return mcp


def main(argv: list[str] | None = None) -> int:
    """
    Start the MCP server from the command line.

    Parameters:
        argv (list[str] | None): Command-line arguments to parse; if None, uses sys.argv[1:].

    Returns:
        int: Exit code; 0 on success or after printing version information.

    Raises:
        SystemExit: If a required optional dependency is missing (message advises installing the MCP package).
    """
    parser = argparse.ArgumentParser(
        prog="mcp_server.py",
        description="DashFin MCP server",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print version info and exit",
    )
    args = parser.parse_args(argv)

    if args.version:
        print("DashFin-Relationship-Manager MCP server")
        return 0

    try:
        mcp = _build_mcp_app()
    except ModuleNotFoundError as e:
        # Provide a clear message for missing optional dependency
        # when invoked via the CLI.
        missing = getattr(e, "name", None) or str(e)
        raise SystemExit(f"Missing dependency '{missing}'. Install the MCP package to run the server.") from e

    mcp.run()
    return 0
