"""Unit tests for bounded max_sector_peers relationship construction on AssetRelationshipGraph."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from src.config.settings import Settings, get_settings, load_settings
from src.data.sample_data import create_sample_database
from src.logic.asset_graph import AssetRelationshipGraph
from src.models.financial_models import AssetClass, Bond, Equity, RegulatoryActivity, RegulatoryEvent
from src.reports.schema_report import generate_schema_report

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolate_max_sector_peers_env(monkeypatch: pytest.MonkeyPatch):
    """Ensure MAX_SECTOR_PEERS and the settings cache are isolated per test."""
    monkeypatch.delenv("MAX_SECTOR_PEERS", raising=False)
    get_settings.cache_clear()
    yield
    monkeypatch.delenv("MAX_SECTOR_PEERS", raising=False)
    get_settings.cache_clear()


def _make_equity(ticker: str, sector: str, market_cap: float) -> Equity:
    """Construct a minimal Equity fixture with configurable ticker, sector, and market cap."""
    return Equity(
        id=ticker,
        symbol=ticker,
        name=f"{ticker} Corp",
        asset_class=AssetClass.EQUITY,
        sector=sector,
        price=100.0,
        market_cap=market_cap,
    )


def test_default_unbounded_preserves_all_pairs_same_sector_behavior() -> None:
    """When max_sector_peers is None, build_relationships keeps exact all-pairs bidirectional edges."""
    graph = AssetRelationshipGraph()
    for idx in range(5):
        graph.add_asset(_make_equity(f"T{idx}", "Technology", float(100 * (idx + 1))))

    graph.build_relationships()
    total_edges = sum(len(rels) for rels in graph.relationships.values())
    assert total_edges == 5 * 4


def test_bounded_max_sector_peers_caps_edges_and_preserves_corporate_and_event_links() -> None:
    """Bounded max_sector_peers links each asset to up to K top non-self sector peers and preserves bonds/events."""
    graph = AssetRelationshipGraph(max_sector_peers=2)
    for idx in range(10):
        graph.add_asset(_make_equity(f"TECH{idx:02d}", "Technology", float((idx + 1) * 1e9)))
    graph.add_asset(_make_equity("UNK01", "Unknown", 5e9))
    graph.add_asset(
        Bond(
            id="BOND_TECH09",
            symbol="B9",
            name="Tech09 Senior Note",
            asset_class=AssetClass.FIXED_INCOME,
            sector="Unknown",
            price=100.0,
            issuer_id="TECH09",
        )
    )
    graph.add_regulatory_event(
        RegulatoryEvent(
            id="EVT1",
            asset_id="TECH09",
            event_type=RegulatoryActivity.EARNINGS_REPORT,
            date="2026-11-28",
            description="Quarterly report",
            impact_score=0.6,
            related_assets=["TECH08"],
        )
    )

    graph.build_relationships()

    same_sector_edges = [
        (src, dst)
        for src, rels in graph.relationships.items()
        for dst, rel_type, _ in rels
        if rel_type == "same_sector"
    ]
    # Top 3 candidates are TECH09, TECH08, TECH07:
    # 8 non-leaders link to (TECH09, TECH08); TECH09 links to (TECH08, TECH07);
    # TECH08 links to (TECH09, TECH07) => 10 * 2 = 20 directed edges.
    assert len(same_sector_edges) == 20
    assert all(dst in {"TECH09", "TECH08", "TECH07"} for _, dst in same_sector_edges)
    assert all(src != dst for src, dst in same_sector_edges)
    assert "UNK01" not in graph.relationships

    tech00_peers = [dst for dst, rel_type, _ in graph.relationships["TECH00"] if rel_type == "same_sector"]
    tech09_peers = [dst for dst, rel_type, _ in graph.relationships["TECH09"] if rel_type == "same_sector"]
    assert tech00_peers == ["TECH09", "TECH08"]
    assert tech09_peers == ["TECH08", "TECH07"]

    bond_edges = [
        (dst, rel_type)
        for dst, rel_type, _ in graph.relationships.get("BOND_TECH09", [])
        if rel_type == "corporate_link"
    ]
    assert bond_edges == [("TECH09", "corporate_link")]

    event_edges = [
        (dst, rel_type) for dst, rel_type, _ in graph.relationships.get("TECH09", []) if rel_type == "event_impact"
    ]
    assert event_edges == [("TECH08", "event_impact")]


def test_max_sector_peers_one_preserves_leader_edges_and_sample_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MAX_SECTOR_PEERS=1 gives top leaders a peer edge so create_sample_database never raises KeyError."""
    monkeypatch.setenv("MAX_SECTOR_PEERS", "1")
    get_settings.cache_clear()

    graph = create_sample_database()
    assert graph.max_sector_peers == 1
    assert all(len(rels) > 0 for rels in graph.relationships.values())

    for leader_id, expected_peer in (("XOM", "CVX"), ("GC_F", "SI_F"), ("EURUSD", "GBPUSD"), ("AAPL", "MSFT")):
        same_sector_targets = [dst for dst, rel_type, _ in graph.relationships[leader_id] if rel_type == "same_sector"]
        assert same_sector_targets == [expected_peer]


def test_empty_sector_matches_unbounded_predicate_while_unknown_excluded() -> None:
    """Bounded mode links non-'Unknown' sectors (including empty string) identically to unbounded mode."""
    graph = AssetRelationshipGraph(max_sector_peers=1)
    graph.add_asset(_make_equity("EMP1", "", 200.0))
    graph.add_asset(_make_equity("EMP2", "", 100.0))
    graph.add_asset(_make_equity("UNK1", "Unknown", 300.0))
    graph.add_asset(_make_equity("UNK2", "Unknown", 400.0))

    graph.build_relationships()

    assert graph.relationships["EMP1"] == [("EMP2", "same_sector", graph.same_sector_strength)]
    assert graph.relationships["EMP2"] == [("EMP1", "same_sector", graph.same_sector_strength)]
    assert "UNK1" not in graph.relationships
    assert "UNK2" not in graph.relationships


@pytest.mark.parametrize("bad_value", [0, -3, True, False, 2.5, "2"])
def test_invalid_max_sector_peers_rejected_on_graph(bad_value: Any) -> None:
    """Zero, negative, boolean, float, and string max_sector_peers raise ValueError on AssetRelationshipGraph."""
    with pytest.raises(ValueError, match="max_sector_peers"):
        AssetRelationshipGraph(max_sector_peers=bad_value)


@pytest.mark.parametrize("bad_value", [0, -1, True, False, 2.5])
def test_invalid_max_sector_peers_rejected_on_settings(bad_value: Any) -> None:
    """Settings rejects zero, negative, boolean, and float max_sector_peers values without lax coercion."""
    with pytest.raises(ValidationError, match="max_sector_peers"):
        Settings(max_sector_peers=bad_value)


@pytest.mark.parametrize(("raw_env", "expected"), [("7", 7), ("  12  ", 12), ("", None), ("   ", None)])
def test_max_sector_peers_reads_valid_and_empty_env_settings(
    monkeypatch: pytest.MonkeyPatch,
    raw_env: str,
    expected: int | None,
) -> None:
    """MAX_SECTOR_PEERS parses positive integer strings and treats blank values as None."""
    monkeypatch.setenv("MAX_SECTOR_PEERS", raw_env)
    get_settings.cache_clear()

    settings = load_settings()
    assert settings.max_sector_peers == expected
    graph = AssetRelationshipGraph()
    assert graph.max_sector_peers == expected


@pytest.mark.parametrize("bad_env", ["0", "-2", "true", "abc", "2.5"])
def test_max_sector_peers_rejects_invalid_env_values(
    monkeypatch: pytest.MonkeyPatch,
    bad_env: str,
) -> None:
    """Invalid MAX_SECTOR_PEERS environment values fail closed via _INTEGER_ENV_FIELDS validation."""
    monkeypatch.setenv("MAX_SECTOR_PEERS", bad_env)
    get_settings.cache_clear()

    with pytest.raises(ValidationError) as exc_info:
        load_settings()

    if bad_env in {"true", "abc", "2.5"}:
        assert "Invalid integer for environment variable MAX_SECTOR_PEERS" in str(exc_info.value)


def test_schema_report_describes_bounded_and_unbounded_same_sector_modes() -> None:
    """Schema report distinguishes default bidirectional Sector Affinity from bounded top-K directional mode."""
    unbounded_report = generate_schema_report(AssetRelationshipGraph())
    assert "(bidirectional)" in unbounded_report

    bounded_report = generate_schema_report(AssetRelationshipGraph(max_sector_peers=3))
    assert "link directionally to up to 3 top sector peers" in bounded_report
    assert "same_sector is directional in bounded top-3 mode" in bounded_report


def test_bounded_sector_peers_edge_count_scales_linearly_with_asset_count() -> None:
    """Bounded sector-hub mode produces exact linear O(N * K) edge growth across graph sizes."""
    sectors = ("Technology", "Financial", "Healthcare", "Energy")

    def _build_count(asset_count: int) -> AssetRelationshipGraph:
        """Build a bounded 4-sector graph with asset_count equities."""
        graph = AssetRelationshipGraph(max_sector_peers=10)
        for idx in range(asset_count):
            graph.add_asset(_make_equity(f"EQ{idx:04d}", sectors[idx % len(sectors)], float(idx + 1)))
        graph.build_relationships()
        return graph

    graph_200 = _build_count(200)
    graph_1000 = _build_count(1000)

    edges_200 = sum(len(rels) for rels in graph_200.relationships.values())
    edges_1000 = sum(len(rels) for rels in graph_1000.relationships.values())

    assert edges_200 == 200 * 10
    assert edges_1000 == 1000 * 10
    assert edges_1000 == 5 * edges_200
    assert max(len(rels) for rels in graph_1000.relationships.values()) == 10


def test_schema_report_preserves_graph_mode_after_settings_change(monkeypatch) -> None:
    """An existing unbounded graph remains accurately described after reconfiguration."""
    from src.config.settings import get_settings

    monkeypatch.delenv("MAX_SECTOR_PEERS", raising=False)
    get_settings.cache_clear()
    graph = AssetRelationshipGraph()
    try:
        monkeypatch.setenv("MAX_SECTOR_PEERS", "3")
        get_settings.cache_clear()
        report = generate_schema_report(graph)
        assert "(bidirectional)" in report
        assert "link directionally to up to 3 top sector peers" not in report
    finally:
        get_settings.cache_clear()
