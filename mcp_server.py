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


def _verify_mcp_operator_token(auth_token: str) -> str | None:
    """Verify an operator JWT for MCP quarantine inspection; return a JSON error string on failure."""
    token_clean = (auth_token or "").strip()
    if not token_clean:
        return json.dumps(
            {"error": "authentication_required", "detail": "Operator auth_token is required"},
            sort_keys=True,
        )
    try:
        from api.auth import (
            _build_credentials_exception,
            _build_expired_exception,
            _decode_username_from_token,
            get_current_rebuild_operator_user,
            get_user,
        )
        from src.config.settings import get_settings

        settings = get_settings()
        username = _decode_username_from_token(
            token=token_clean,
            credentials_exception=_build_credentials_exception(),
            expired_exception=_build_expired_exception(),
            request=None,
        )
        user = get_user(username)
        if user is None or user.disabled:
            return json.dumps({"error": "unauthorized", "detail": "Invalid or disabled principal"}, sort_keys=True)
        get_current_rebuild_operator_user(current_user=user, settings=settings, request=None)
        return None
    except Exception as exc:  # pylint: disable=broad-exception-caught
        return json.dumps({"error": "forbidden", "detail": type(exc).__name__}, sort_keys=True)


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
        raw_bytes = (records_json or "").encode("utf-8", errors="surrogatepass")
        if dry_run:
            assets_snapshot = list(graph.assets.values())
            resolver = DeterministicEntityResolver.from_fardb_assets(assets_snapshot)
            pipeline = IngestionAirlockPipeline(
                entity_resolver=resolver,
                quarantine_ledger=_mcp_quarantine_ledger,
                allow_fuzzy=allow_fuzzy,
            )
            ctx = build_proposer_authority_context("mcp:dry_run")
            stripped = raw_bytes.lstrip()
            if stripped.startswith(b"[") or (stripped.startswith(b"{") and b'"records"' in stripped[:256]):
                report = pipeline.ingest_raw_json_batch(
                    raw_bytes,
                    source_id=source_id,
                    transport="mcp_tool",
                    proposer_ctx=ctx,
                    session=None,
                    dry_run=True,
                )
            else:
                item = pipeline.ingest_raw_packet(
                    raw_bytes,
                    source_id=source_id,
                    transport="mcp_tool",
                    proposer_ctx=ctx,
                    session=None,
                    dry_run=True,
                )
                return json.dumps(item.to_dict(), sort_keys=True)
            return json.dumps(report.to_dict(), sort_keys=True)

        token_clean = (auth_token or "").strip()
        if not token_clean:
            return json.dumps(
                {"error": "authentication_required", "detail": "auth_token is required unless dry_run=True"}
            )

        try:
            from api.auth import (
                _build_credentials_exception,
                _build_expired_exception,
                _decode_username_from_token,
                enforce_assertion_proposer_rbac,
                get_user,
            )
            from api.routers.assertions import _assertion_repository_session
            from api.routers.ingestion import build_runtime_pipeline
            from src.config.settings import get_settings

            settings = get_settings()
            username = _decode_username_from_token(
                token=token_clean,
                credentials_exception=_build_credentials_exception(),
                expired_exception=_build_expired_exception(),
                request=None,
            )
            user = get_user(username)
            if user is None or user.disabled:
                return json.dumps({"error": "unauthorized", "detail": "Invalid or disabled proposer principal"})
            enforce_assertion_proposer_rbac(user, settings, request=None)

            ctx = build_proposer_authority_context(user.username)
            with _assertion_repository_session() as session:
                pipeline = build_runtime_pipeline(session, settings, allow_fuzzy=allow_fuzzy)
                stripped = raw_bytes.lstrip()
                if stripped.startswith(b"[") or (stripped.startswith(b"{") and b'"records"' in stripped[:256]):
                    report = pipeline.ingest_raw_json_batch(
                        raw_bytes,
                        source_id=source_id,
                        transport="mcp_tool",
                        proposer_ctx=ctx,
                        session=session,
                    )
                    return json.dumps(report.to_dict(), sort_keys=True)
                item = pipeline.ingest_raw_packet(
                    raw_bytes,
                    source_id=source_id,
                    transport="mcp_tool",
                    proposer_ctx=ctx,
                    session=session,
                )
                return json.dumps(item.to_dict(), sort_keys=True)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            return json.dumps({"error": "ingestion_rejected", "detail": type(exc).__name__})

    def get_grac_quarantine_summary(auth_token: str = "", limit: int = 20) -> str:
        """Return recent digest-only quarantine receipts for an authenticated rebuild operator."""
        auth_error = _verify_mcp_operator_token(auth_token)
        if auth_error is not None:
            return auth_error

        valid, count, err = _mcp_quarantine_ledger.verify_integrity()
        receipts = [r.to_dict() for r in _mcp_quarantine_ledger.recent_receipts(limit=max(1, min(limit, 100)))]
        return json.dumps(
            {
                "chain_valid": valid,
                "head_sha256": _mcp_quarantine_ledger.head_sha256,
                "receipts": receipts,
                "total_sequence": _mcp_quarantine_ledger.total_sequence,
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
