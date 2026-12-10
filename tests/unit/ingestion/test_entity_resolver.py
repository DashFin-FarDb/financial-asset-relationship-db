# ruff: noqa: S101
"""Unit tests for DeterministicEntityResolver across Tiers 1..4 and ambiguity/threshold refusals."""

from __future__ import annotations

import pytest

from src.ingestion.entity_resolver import (
    METHOD_CURATED_ALIAS,
    METHOD_EXACT,
    METHOD_FUZZY_COMPOSITE,
    METHOD_NORMALIZED_NAME,
    CanonicalEntity,
    DeterministicEntityResolver,
    EntityResolutionFailure,
    jaro_winkler_bp,
)


def _sample_resolver(
    *,
    min_confidence_bp: int = 8500,
    min_tie_margin_bp: int = 300,
) -> DeterministicEntityResolver:
    entities = [
        CanonicalEntity(
            entity_id="AAPL",
            symbol="AAPL",
            name="Apple Inc.",
            entity_type="Equity",
            aliases=("US0378331005", "APPL"),
        ),
        CanonicalEntity(
            entity_id="AAPL_BOND_2030",
            symbol="AAPL30",
            name="Apple 2030 Senior Note",
            entity_type="Bond",
        ),
        CanonicalEntity(
            entity_id="MSFT",
            symbol="MSFT",
            name="Microsoft Corporation",
            entity_type="Equity",
        ),
        CanonicalEntity(
            entity_id="ALLY",
            symbol="ALLY",
            name="Ally Financial Inc.",
            entity_type="Equity",
        ),
        CanonicalEntity(
            entity_id="ALLE",
            symbol="ALLE",
            name="Allegion PLC",
            entity_type="Equity",
        ),
    ]
    return DeterministicEntityResolver(
        entities,
        min_confidence_bp=min_confidence_bp,
        min_tie_margin_bp=min_tie_margin_bp,
    )


@pytest.mark.unit
class TestDeterministicEntityResolver:
    """Verify all 4 resolution tiers, integer basis-point determinism, and fail-closed tie refusals."""

    @staticmethod
    def test_jaro_winkler_preserves_half_transpositions() -> None:
        assert jaro_winkler_bp("AAAABC", "AAABCA") == 9417

    @staticmethod
    def test_tier1_exact_id_and_case_folded_symbol() -> None:
        resolver = _sample_resolver()
        exact = resolver.resolve("AAPL", slot="object", required_type="Asset")
        assert exact.entity.entity_id == "AAPL"
        assert exact.confidence_bp == 10_000
        assert exact.tier == 1
        assert exact.confidence_method == METHOD_EXACT

        lower = resolver.resolve("aapl30", slot="subject", required_type="Bond")
        assert lower.entity.entity_id == "AAPL_BOND_2030"
        assert lower.confidence_bp == 10_000

    @staticmethod
    def test_tier2_curated_isin_and_known_typo_alias() -> None:
        resolver = _sample_resolver()
        by_isin = resolver.resolve("US0378331005", slot="object", required_type="Asset")
        assert by_isin.entity.entity_id == "AAPL"
        assert by_isin.confidence_bp == 9_800
        assert by_isin.tier == 2
        assert by_isin.confidence_method == METHOD_CURATED_ALIAS

        by_typo_alias = resolver.resolve("appl", slot="object", required_type="Asset")
        assert by_typo_alias.entity.entity_id == "AAPL"
        assert by_typo_alias.confidence_bp == 9_800

    @staticmethod
    def test_tier3_normalized_legal_name_match() -> None:
        resolver = _sample_resolver()
        by_legal_name = resolver.resolve("  Apple, Incorporated  ", slot="object", required_type="Asset")
        assert by_legal_name.entity.entity_id == "AAPL"
        assert by_legal_name.confidence_bp == 9_500
        assert by_legal_name.tier == 3
        assert by_legal_name.confidence_method == METHOD_NORMALIZED_NAME

    @staticmethod
    def test_tier4_fuzzy_misspelling_resolves_with_assessed_bp() -> None:
        resolver = _sample_resolver()
        fuzzy_bond = resolver.resolve("AAPL_BND_2030", slot="subject", required_type="Bond")
        assert fuzzy_bond.entity.entity_id == "AAPL_BOND_2030"
        assert 8_500 <= fuzzy_bond.confidence_bp <= 9_400
        assert fuzzy_bond.tier == 4
        assert fuzzy_bond.confidence_method == METHOD_FUZZY_COMPOSITE

        fuzzy_msft = resolver.resolve("Microsft Corp", slot="object", required_type="Asset")
        assert fuzzy_msft.entity.entity_id == "MSFT"
        assert 8_500 <= fuzzy_msft.confidence_bp <= 9_400

    @staticmethod
    def test_refuses_ambiguous_tie_between_equidistant_tickers() -> None:
        resolver = _sample_resolver()
        # "ALLI" is equidistant 1-substitution away from both "ALLY" and "ALLE" -> must quarantine!
        with pytest.raises(EntityResolutionFailure) as exc_info:
            resolver.resolve("ALLI", slot="object", required_type="Asset")
        assert exc_info.value.reason_code in {"entity_ambiguous_tie", "entity_below_threshold"}
        candidate_ids = {c.entity_id for c in exc_info.value.candidates}
        assert {"ALLY", "ALLE"} <= candidate_ids

    @staticmethod
    def test_refuses_incompatible_entity_type_for_predicate_slot() -> None:
        resolver = _sample_resolver()
        # AAPL is an Equity, not a Bond -> cannot occupy subject_type="Bond"
        with pytest.raises(EntityResolutionFailure) as exc_info:
            resolver.resolve("AAPL", slot="subject", required_type="Bond")
        assert exc_info.value.reason_code == "entity_type_incompatible"

    @staticmethod
    def test_refuses_low_similarity_garbage_below_threshold() -> None:
        resolver = _sample_resolver()
        with pytest.raises(EntityResolutionFailure) as exc_info:
            resolver.resolve("ZZZZ_COMPLETELY_UNKNOWN_ENTITY_999", slot="object", required_type="Asset")
        assert exc_info.value.reason_code in {"entity_below_threshold", "entity_no_compatible_candidates"}
