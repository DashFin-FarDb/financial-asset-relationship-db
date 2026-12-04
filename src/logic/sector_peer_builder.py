"""Helpers for bounded same-sector peer and corporate-bond relationship construction."""

from __future__ import annotations

import heapq
from collections.abc import Mapping
from typing import Any

from src.models.financial_models import Asset, Bond

Relationship = tuple[str, str, float]


def validate_max_sector_peers(value: Any) -> int | None:
    """
    Validate that `max_sector_peers` is either `None` or a positive integer.

    Parameters:
        value (Any): Candidate peer cap; booleans, floats, strings, and values `< 1` are rejected.

    Returns:
        int | None: `None` when unbounded, otherwise the validated positive integer cap.

    Raises:
        ValueError: If `value` is not `None` and is a boolean, non-integer, or `< 1`.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"max_sector_peers must be a positive integer or None, got {value}")
    return value


def resolve_max_sector_peers(
    max_sector_peers: Any,
    settings_default: Any,
) -> int | None:
    """
    Resolve an explicit or settings-supplied `max_sector_peers` cap and validate it.

    Parameters:
        max_sector_peers (Any): Constructor argument (`None` falls back to `settings_default`).
        settings_default (Any): Default peer cap from runtime settings.

    Returns:
        int | None: Validated peer cap or `None` for unbounded all-pairs mode.
    """
    candidate = settings_default if max_sector_peers is None else max_sector_peers
    return validate_max_sector_peers(candidate)


def build_bounded_relationships(
    assets: Mapping[str, Asset],
    max_sector_peers: int,
    same_sector_strength: float,
    corporate_bond_strength: float,
) -> dict[str, list[Relationship]]:
    """
    Build `O(N * K)` directional same-sector peer edges and `O(N)` corporate-bond edges.

    Each asset in a non-`"Unknown"` sector links to up to `max_sector_peers` non-self peers
    drawn from the top `max_sector_peers + 1` sector leaders ranked by descending market cap
    (ties broken by ascending asset ID).

    Parameters:
        assets (Mapping[str, Asset]): Stored graph assets keyed by asset ID.
        max_sector_peers (int): Positive integer cap `K` on outgoing same-sector edges per asset.
        same_sector_strength (float): Connection strength for `same_sector` edges.
        corporate_bond_strength (float): Connection strength for `corporate_link` edges.

    Returns:
        dict[str, list[Relationship]]: Outgoing relationship adjacency lists keyed by source ID.
    """
    relationships: dict[str, list[Relationship]] = {}
    for sector_assets in _group_assets_by_sector(assets).values():
        _append_sector_peer_edges(relationships, sector_assets, max_sector_peers, same_sector_strength)
    _append_corporate_bond_edges(relationships, assets, corporate_bond_strength)
    return relationships


def _group_assets_by_sector(assets: Mapping[str, Asset]) -> dict[str, list[Asset]]:
    """Group assets by sector while excluding the placeholder `'Unknown'` sector."""
    by_sector: dict[str, list[Asset]] = {}
    for asset in assets.values():
        if asset.sector != "Unknown":
            by_sector.setdefault(asset.sector, []).append(asset)
    return by_sector


def _append_sector_peer_edges(
    relationships: dict[str, list[Relationship]],
    sector_assets: list[Asset],
    max_sector_peers: int,
    strength: float,
) -> None:
    """Assign up to `max_sector_peers` directional leader-peer edges for each asset in one sector."""
    candidates = heapq.nsmallest(
        max_sector_peers + 1,
        sector_assets,
        key=lambda item: (-(item.market_cap or 0.0), item.id),
    )
    for asset in sector_assets:
        peers = [peer for peer in candidates if peer.id != asset.id][:max_sector_peers]
        if peers:
            relationships[asset.id] = [(peer.id, "same_sector", strength) for peer in peers]


def _append_corporate_bond_edges(
    relationships: dict[str, list[Relationship]],
    assets: Mapping[str, Asset],
    strength: float,
) -> None:
    """Append unidirectional `corporate_link` edges from each bond to its stored issuer."""
    for asset_id, asset in assets.items():
        if isinstance(asset, Bond) and asset.issuer_id and asset.issuer_id != asset_id and asset.issuer_id in assets:
            relationships.setdefault(asset_id, []).append((asset.issuer_id, "corporate_link", strength))
