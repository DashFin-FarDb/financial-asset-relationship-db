# ruff: noqa: S101
"""Unit tests for DirtyRecordNormalizer: messy headers, Unicode NFKC, date ambiguity, and GRAC registry rules."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.ingestion.normalizer import (
    DirtyRecordNormalizer,
    NormalizationFailure,
    normalize_company_compare_key,
)

UTC = timezone.utc


@pytest.mark.unit
class TestDirtyRecordNormalizer:
    """Verify structural and lexical dirty-data normalization and fail-closed refusals."""

    @staticmethod
    def test_pre_2001_epoch_milliseconds_are_supported() -> None:
        result = DirtyRecordNormalizer().normalize(
            {"subject": "AAPL_BOND_2030", "object": "AAPL", "predicate": "bond_issuer", "effective_from": 946684800000},
            fallback_source_ref="test://source",
        )
        assert result.effective_from == datetime(2000, 1, 1, tzinfo=UTC)

    @staticmethod
    def test_out_of_range_epoch_seconds_rejected_not_reinterpreted_as_1970_ms() -> None:
        with pytest.raises(NormalizationFailure) as exc_info:
            DirtyRecordNormalizer().normalize(
                {
                    "subject": "AAPL_BOND_2030",
                    "object": "AAPL",
                    "predicate": "bond_issuer",
                    "effective_from": 4_102_444_801,
                },
                fallback_source_ref="test://source",
            )
        assert exc_info.value.reason_code == "epoch_timestamp_out_of_bounds"

    @staticmethod
    def test_whitespace_equivalent_envelope_and_wrapper_fields_do_not_conflict() -> None:
        res = DirtyRecordNormalizer().normalize(
            {
                "subject": "  AAPL_BOND_2030  ",
                "record": {
                    "subject": "AAPL_BOND_2030",
                    "object": "AAPL",
                    "predicate": "bond_issuer",
                    "effective_from": "2026-12-09T00:00:00Z",
                },
            },
            fallback_source_ref="test://source",
        )
        assert res.raw_subject == "AAPL_BOND_2030"

    @staticmethod
    def test_conflicting_envelope_and_nested_field_is_rejected() -> None:
        normalizer = DirtyRecordNormalizer()
        with pytest.raises(NormalizationFailure, match="conflicting"):
            normalizer.normalize(
                {
                    "subject": "AAPL_BOND_2030",
                    "record": {
                        "subject": "OTHER",
                        "object": "AAPL",
                        "predicate": "bond_issuer",
                        "effective_from": "2026-12-09T00:00:00Z",
                    },
                },
                fallback_source_ref="test://source",
            )

    @staticmethod
    def test_repairs_misspelt_headers_and_resolves_predicate_alias() -> None:
        normalizer = DirtyRecordNormalizer()
        messy = {
            "subjekt": "  APPL_BOND_2030\u200b ",
            "issr": "Aple Incorporated",
            "pred": "bond_issuer",
            "efective_from": "2026-12-09T12:00:00Z",
            "effective_to": "N/A",
            "stance": "Support",
        }
        result = normalizer.normalize(messy, fallback_source_ref="feed://test/1")
        assert result.raw_subject == "APPL_BOND_2030"
        assert result.raw_object == "Aple Incorporated"
        assert result.predicate_spec.id == "financial.bond.issuer_reference@1"
        assert result.method_id == "bond.issuer_id.resolution@1"
        assert result.effective_from == datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
        assert result.effective_to is None
        assert result.polarity == "supporting"
        assert any("->subject" in r for r in result.header_repairs)
        assert any("->effective_from" in r for r in result.header_repairs)

    @staticmethod
    def test_refuses_ambiguous_regional_slash_dates_fail_closed() -> None:
        normalizer = DirtyRecordNormalizer()
        for ambiguous_date in ("03/04/2026", "11-12-2026", "1/2/26"):
            with pytest.raises(NormalizationFailure) as exc_info:
                normalizer.normalize(
                    {
                        "subject": "AAPL_BOND_2030",
                        "object": "AAPL",
                        "predicate": "financial.bond.issuer_reference@1",
                        "effective_from": ambiguous_date,
                    },
                    fallback_source_ref="feed://dates",
                )
            assert exc_info.value.reason_code == "ambiguous_datetime_format"

    @staticmethod
    def test_accepts_unambiguous_iso_and_compact_dates() -> None:
        normalizer = DirtyRecordNormalizer()
        res = normalizer.normalize(
            {
                "subject": "AAPL_BOND_2030",
                "object": "AAPL",
                "predicate": "financial.bond.issuer_reference@1",
                "effective_from": "2026/12/09",
                "effective_to": "20301231",
            },
            fallback_source_ref="feed://iso",
        )
        assert res.effective_from == datetime(2026, 12, 9, 0, 0, 0, tzinfo=UTC)
        assert res.effective_to == datetime(2030, 12, 31, 0, 0, 0, tzinfo=UTC)

    @staticmethod
    def test_refuses_unregistered_predicate_and_unregistered_method() -> None:
        normalizer = DirtyRecordNormalizer()
        with pytest.raises(NormalizationFailure) as pred_exc:
            normalizer.normalize(
                {
                    "subject": "AAPL_BOND_2030",
                    "object": "AAPL",
                    "predicate": "financial.unknown.predicate@99",
                    "effective_from": "2026-12-09T00:00:00Z",
                },
                fallback_source_ref="feed://bad-pred",
            )
        assert pred_exc.value.reason_code == "unregistered_predicate"

        with pytest.raises(NormalizationFailure) as meth_exc:
            normalizer.normalize(
                {
                    "subject": "AAPL_BOND_2030",
                    "object": "AAPL",
                    "predicate": "financial.bond.issuer_reference@1",
                    "method": "unapproved.llm.guess@1",
                    "effective_from": "2026-12-09T00:00:00Z",
                },
                fallback_source_ref="feed://bad-method",
            )
        assert meth_exc.value.reason_code == "unregistered_method"

    @staticmethod
    def test_company_legal_suffix_folding() -> None:
        assert normalize_company_compare_key("Apple, Incorporated.") == "apple"
        assert normalize_company_compare_key("Microsoft Corp.") == "microsoft"
        assert normalize_company_compare_key("JPMorgan Chase & Co. Holdings Ltd") == "jpmorgan chase and"
