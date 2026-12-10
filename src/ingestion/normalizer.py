"""Deterministic structural and lexical normalizer for real-world messy GRAC data.

Transforms inconsistent field names, header typos, smart quotes, corporate suffixes,
null sentinels, and bitemporal timestamps into validated canonical pre-resolution records,
failing closed whenever an input is ambiguous or contradicts the GRAC v1 contract registry.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from src.governance.relationship_assertion import (
    MAX_METHOD_ID_LEN,
    MAX_PREDICATE_ID_LEN,
    MAX_PROPOSITION_LEN,
    MAX_SOURCE_REF_LEN,
    EvidencePolarity,
    Visibility,
)
from src.governance.relationship_assertion_contract import (
    PredicatesDocument,
    PredicateSpec,
    load_contract_bundle,
)
from src.ingestion.security import sanitize_field_path

UTC = timezone.utc
MAX_RAW_ENTITY_TOKEN_LEN = 256

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u2060]")
_WHITESPACE_RE = re.compile(r"\s+")
_PUNCT_FOLD_RE = re.compile(r"[^\w\s&-]", flags=re.UNICODE)
_CORP_SUFFIX_TOKENS: frozenset[str] = frozenset(
    {
        "inc",
        "incorporated",
        "corp",
        "corporation",
        "co",
        "company",
        "ltd",
        "limited",
        "plc",
        "llc",
        "lp",
        "llp",
        "ag",
        "sa",
        "nv",
        "bv",
        "gmbh",
        "holdings",
        "holding",
        "group",
    }
)
_NULL_SENTINELS: frozenset[str] = frozenset(
    {"", "null", "none", "n/a", "na", "nil", "nan", "-", "--", "—", "undefined", "tbd", "?"}
)

# Ambiguous regional numeric date pattern like 03/04/2026 or 03-04-26 (MM/DD vs DD/MM).
_AMBIGUOUS_REGIONAL_DATE_RE = re.compile(r"^\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}(?:\s+.*)?$")
_ISO_DATE_ONLY_RE = re.compile(r"^(\d{4})[-/](\d{2})[-/](\d{2})$")
_COMPACT_YYYYMMDD_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")

CANONICAL_FIELDS: tuple[str, ...] = (
    "subject",
    "object",
    "predicate",
    "method",
    "proposition",
    "effective_from",
    "effective_to",
    "polarity",
    "source_ref",
    "visibility",
    "observed_at",
    "issued_at",
)

# Curated real-world field-name alias map (all keys normalized via _normalize_header_key).
FIELD_HEADER_ALIASES: dict[str, str] = {
    "subject": "subject",
    "subjectid": "subject",
    "subj": "subject",
    "sub": "subject",
    "source": "subject",
    "sourceid": "subject",
    "sourceasset": "subject",
    "sourceassetid": "subject",
    "from": "subject",
    "fromid": "subject",
    "bond": "subject",
    "bondid": "subject",
    "instrument": "subject",
    "instrumentid": "subject",
    "object": "object",
    "objectid": "object",
    "obj": "object",
    "target": "object",
    "targetid": "object",
    "targetasset": "object",
    "targetassetid": "object",
    "to": "object",
    "toid": "object",
    "issuer": "object",
    "issr": "object",
    "isur": "object",
    "issuerid": "object",
    "issrid": "object",
    "counterparty": "object",
    "counterpartyid": "object",
    "parent": "object",
    "predicate": "predicate",
    "predicateid": "predicate",
    "pred": "predicate",
    "relation": "predicate",
    "relationship": "predicate",
    "relationshiptype": "predicate",
    "reltype": "predicate",
    "rel": "predicate",
    "edgetype": "predicate",
    "method": "method",
    "methodid": "method",
    "resolutionmethod": "method",
    "extractionmethod": "method",
    "proposition": "proposition",
    "claim": "proposition",
    "statement": "proposition",
    "summary": "proposition",
    "description": "proposition",
    "effectivefrom": "effective_from",
    "validfrom": "effective_from",
    "asof": "effective_from",
    "asofdate": "effective_from",
    "startdate": "effective_from",
    "effectiveat": "effective_from",
    "timestamp": "effective_from",
    "effectiveto": "effective_to",
    "validto": "effective_to",
    "enddate": "effective_to",
    "expiresat": "effective_to",
    "polarity": "polarity",
    "evidencepolarity": "polarity",
    "stance": "polarity",
    "sourceref": "source_ref",
    "sourceuri": "source_ref",
    "evidenceuri": "source_ref",
    "evidenceref": "source_ref",
    "ref": "source_ref",
    "visibility": "visibility",
    "classification": "visibility",
    "observedat": "observed_at",
    "fetchedat": "observed_at",
    "issuedat": "issued_at",
    "publishedat": "issued_at",
}

DEFAULT_PREDICATE_ALIASES: dict[str, str] = {
    "bond_issuer": "financial.bond.issuer_reference@1",
    "bond.issuer": "financial.bond.issuer_reference@1",
    "issuer_reference": "financial.bond.issuer_reference@1",
    "financial.bond.issuer_reference": "financial.bond.issuer_reference@1",
}

_POLARITY_ALIASES: dict[str, EvidencePolarity] = {
    "supporting": "supporting",
    "support": "supporting",
    "supports": "supporting",
    "positive": "supporting",
    "confirming": "supporting",
    "opposing": "opposing",
    "oppose": "opposing",
    "opposes": "opposing",
    "negative": "opposing",
    "contradicting": "opposing",
    "contextual": "contextual",
    "context": "contextual",
    "neutral": "contextual",
}

_VISIBILITY_ALIASES: dict[str, Visibility] = {
    "public": "public",
    "pub": "public",
    "internal": "internal",
    "int": "internal",
    "restricted": "restricted",
    "confidential": "confidential",
    "private": "confidential",
}


class NormalizationFailure(Exception):
    """Fail-closed normalization failure with stable reason code and sanitized diagnostics."""

    def __init__(self, reason_code: str, diagnostics: tuple[str, ...] = ()) -> None:
        """Initialize the normalization error with a sanitized reason code and diagnostics."""
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.diagnostics = diagnostics


@dataclass(frozen=True, slots=True)
class NormalizedCandidateRecord:
    """Structurally validated pre-entity-resolution record ready for 4-tier entity matching."""

    raw_subject: str
    raw_object: str
    predicate_spec: PredicateSpec
    method_id: str
    proposition: str | None
    effective_from: datetime
    effective_to: datetime | None
    polarity: EvidencePolarity
    source_ref: str
    visibility: Visibility
    observed_at: datetime | None
    issued_at: datetime | None
    header_repairs: tuple[str, ...] = ()


def bounded_damerau_levenshtein(left: str, right: str, *, max_distance: int | None = None) -> int:
    """Compute optimal string alignment (restricted Damerau-Levenshtein) edit distance in O(N*M)."""
    if left == right:
        return 0
    len_l, len_r = len(left), len(right)
    if max_distance is not None and abs(len_l - len_r) > max_distance:
        return max_distance + 1
    if len_l == 0:
        return len_r
    if len_r == 0:
        return len_l

    prev_prev: list[int] = []
    prev = list(range(len_r + 1))
    for i in range(1, len_l + 1):
        curr = [i] + [0] * len_r
        row_min = i
        for j in range(1, len_r + 1):
            cost = 0 if left[i - 1] == right[j - 1] else 1
            val = min(
                prev[j] + 1,  # deletion
                curr[j - 1] + 1,  # insertion
                prev[j - 1] + cost,  # substitution
            )
            if i > 1 and j > 1 and left[i - 1] == right[j - 2] and left[i - 2] == right[j - 1]:
                val = min(val, prev_prev[j - 2] + 1)  # adjacent transposition
            curr[j] = val
            if val < row_min:
                row_min = val
        if max_distance is not None and row_min > max_distance:
            return max_distance + 1
        prev_prev = prev
        prev = curr
    return prev[len_r]


def clean_lexical_text(raw: Any) -> str | None:
    """Apply Unicode NFKC, strip zero-width chars, fold smart quotes, and detect null sentinels."""
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw)
    text = _ZERO_WIDTH_RE.sub("", text)
    text = unicodedata.normalize("NFKC", text)
    text = (
        text.replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2013", "-")
        .replace("\u2014", "-")
    )
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if text.lower() in _NULL_SENTINELS:
        return None
    return text


def normalize_company_compare_key(raw: str) -> str:
    """Normalize an entity name for Tier-3/Tier-4 comparison by folding punctuation and legal suffixes."""
    cleaned = clean_lexical_text(raw)
    if not cleaned:
        return ""
    lowered = cleaned.lower().replace("&", " and ")
    folded = _PUNCT_FOLD_RE.sub(" ", lowered)
    tokens = [tok for tok in folded.split() if tok]
    # Strip trailing corporate legal suffixes while keeping at least one substantive token.
    while len(tokens) > 1 and tokens[-1].rstrip(".") in _CORP_SUFFIX_TOKENS:
        tokens.pop()
    return " ".join(tokens)


def _normalize_header_key(raw_key: str) -> str:
    cleaned = unicodedata.normalize("NFKC", raw_key or "").strip().lower()
    return re.sub(r"[^a-z0-9]", "", cleaned)


def _resolve_field_header(raw_key: str) -> tuple[str | None, bool]:
    """Map an incoming key to a canonical field name via alias table or distance <= 1 typo repair."""
    norm = _normalize_header_key(raw_key)
    if not norm:
        return None, False
    direct = FIELD_HEADER_ALIASES.get(norm)
    if direct is not None:
        return direct, norm != direct.replace("_", "")

    if len(norm) < 4 or len(norm) > 32:
        return None, False

    matched_targets: set[str] = set()
    for alias_key, canonical_target in FIELD_HEADER_ALIASES.items():
        if len(alias_key) < 4:
            continue
        if bounded_damerau_levenshtein(norm, alias_key, max_distance=1) <= 1:
            matched_targets.add(canonical_target)

    if len(matched_targets) == 1:
        return next(iter(matched_targets)), True
    if len(matched_targets) > 1:
        raise NormalizationFailure(
            "ambiguous_field_header",
            (f"header:{sanitize_field_path(raw_key)}",),
        )
    return None, False


def canonicalize_record_headers(raw_record: Mapping[str, Any]) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Map messy incoming keys to canonical GRAC ingestion fields, rejecting conflicting collisions."""
    # Keep duplicate keys as separate pairs so envelope and wrapper conflicts are detected below.
    working = list(raw_record.items())
    for wrapper_key in ("assertion", "record", "payload"):
        nested = raw_record.get(wrapper_key)
        if isinstance(nested, Mapping):
            working.extend(nested.items())

    mapped: dict[str, Any] = {}
    cleaned_seen: dict[str, Any] = {}
    repairs: list[str] = []
    for raw_key, raw_val in working:
        key_str = str(raw_key)
        canonical, repaired = _resolve_field_header(key_str)
        if canonical is None:
            continue
        cleaned_val = raw_val if isinstance(raw_val, (datetime, bool)) else clean_lexical_text(raw_val)
        prev_cleaned = cleaned_seen.get(canonical)
        if prev_cleaned is not None and cleaned_val is not None:
            if str(prev_cleaned) != str(cleaned_val):
                raise NormalizationFailure(
                    "conflicting_duplicate_field_aliases",
                    (f"field:{canonical}",),
                )
            continue
        if cleaned_val is not None:
            mapped[canonical] = raw_val
            cleaned_seen[canonical] = cleaned_val
        elif canonical not in mapped:
            mapped[canonical] = None
        if repaired:
            repairs.append(f"{sanitize_field_path(key_str)}->{canonical}")

    return mapped, tuple(sorted(repairs))


_MAX_EPOCH_SECONDS = 4_102_444_800.0  # 2100-01-01T00:00:00Z
_MIN_UNAMBIGUOUS_EPOCH_MS = 631_152_000_000.0  # 1990-01-01T00:00:00Z (12 digits)
_MAX_EPOCH_MS = 4_102_444_800_000.0  # 2100-01-01T00:00:00Z (13 digits)
_MAX_EPOCH_MS_INT = 4_102_444_800_000


def _parse_epoch_timestamp_utc(raw_value: int | float, safe_field: str) -> datetime:
    """Convert unambiguous epoch seconds [1970..2100] or 12/13-digit milliseconds [1990..2100] to UTC."""
    if isinstance(raw_value, int) and (raw_value < 0 or raw_value > _MAX_EPOCH_MS_INT):
        raise NormalizationFailure("epoch_timestamp_out_of_bounds", (f"field:{safe_field}",))
    epoch = float(raw_value)
    if 0.0 <= epoch <= _MAX_EPOCH_SECONDS:
        return datetime.fromtimestamp(epoch, tz=UTC)
    if _MIN_UNAMBIGUOUS_EPOCH_MS <= epoch <= _MAX_EPOCH_MS:
        return datetime.fromtimestamp(epoch / 1000.0, tz=UTC)
    raise NormalizationFailure("epoch_timestamp_out_of_bounds", (f"field:{safe_field}",))


def _normalize_iso_datetime_string(cleaned: str) -> str:
    """Normalize Z suffixes, space separators, and YYYY/MM/DD prefixes for ``fromisoformat``."""
    iso_candidate = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    if " " in iso_candidate and "T" not in iso_candidate:
        iso_candidate = iso_candidate.replace(" ", "T", 1)
    if len(iso_candidate) >= 10 and iso_candidate[4] == "/" and iso_candidate[7] == "/":
        iso_candidate = f"{iso_candidate[:4]}-{iso_candidate[5:7]}-{iso_candidate[8:]}"
    return iso_candidate


def _parse_string_bitemporal_utc(cleaned: str, safe_field: str) -> datetime:
    """Parse an unambiguous date or ISO-8601 string into timezone-aware UTC."""
    if _AMBIGUOUS_REGIONAL_DATE_RE.fullmatch(cleaned):
        raise NormalizationFailure("ambiguous_datetime_format", (f"field:{safe_field}",))

    date_only = _ISO_DATE_ONLY_RE.fullmatch(cleaned) or _COMPACT_YYYYMMDD_RE.fullmatch(cleaned)
    if date_only:
        year, month, day = int(date_only.group(1)), int(date_only.group(2)), int(date_only.group(3))
        try:
            return datetime(year, month, day, 0, 0, 0, tzinfo=UTC)
        except ValueError as exc:
            raise NormalizationFailure("invalid_calendar_date", (f"field:{safe_field}",)) from exc

    try:
        dt = datetime.fromisoformat(_normalize_iso_datetime_string(cleaned))
    except ValueError as exc:
        raise NormalizationFailure("unparseable_datetime", (f"field:{safe_field}",)) from exc

    if dt.tzinfo is None or dt.utcoffset() is None:
        raise NormalizationFailure("naive_datetime_forbidden", (f"field:{safe_field}",))
    return dt.astimezone(UTC)


def parse_strict_bitemporal_utc(raw_value: Any, *, field_name: str) -> datetime:
    """Parse an explicit timestamp into timezone-aware UTC, failing closed on regional ambiguity."""
    safe_field = sanitize_field_path(field_name)
    if isinstance(raw_value, bool) or raw_value is None:
        raise NormalizationFailure("missing_or_invalid_datetime", (f"field:{safe_field}",))

    if isinstance(raw_value, datetime):
        if raw_value.tzinfo is None or raw_value.utcoffset() is None:
            raise NormalizationFailure("naive_datetime_forbidden", (f"field:{safe_field}",))
        return raw_value.astimezone(UTC)

    if isinstance(raw_value, (int, float)):
        return _parse_epoch_timestamp_utc(raw_value, safe_field)

    cleaned = clean_lexical_text(raw_value)
    if not cleaned:
        raise NormalizationFailure("missing_or_invalid_datetime", (f"field:{safe_field}",))

    return _parse_string_bitemporal_utc(cleaned, safe_field)


class DirtyRecordNormalizer:
    """Validates and normalizes dirty incoming dicts against the pinned GRAC v1 contract bundle."""

    def __init__(
        self,
        *,
        predicates_doc: PredicatesDocument | None = None,
        predicate_aliases: Mapping[str, str] | None = None,
        default_visibility: Visibility = "internal",
    ) -> None:
        """Initialize the dirty-record normalizer with the pinned GRAC v1 predicate bundle."""
        if predicates_doc is None:
            _contract, loaded_predicates, _transitions = load_contract_bundle()
            predicates_doc = loaded_predicates
        self._predicates_by_id: dict[str, PredicateSpec] = {p.id: p for p in predicates_doc.predicates}
        aliases = dict(DEFAULT_PREDICATE_ALIASES)
        if predicate_aliases:
            for k, v in predicate_aliases.items():
                aliases[k.strip().lower()] = v.strip()
        self._predicate_aliases = aliases
        self._default_visibility: Visibility = default_visibility

    def _resolve_predicate(self, raw_predicate: Any) -> PredicateSpec:
        cleaned = clean_lexical_text(raw_predicate)
        if not cleaned:
            raise NormalizationFailure("missing_predicate")
        if len(cleaned) > MAX_PREDICATE_ID_LEN:
            raise NormalizationFailure("predicate_exceeds_max_length")

        direct = self._predicates_by_id.get(cleaned)
        if direct is not None:
            return direct

        aliased_id = self._predicate_aliases.get(cleaned.lower())
        if aliased_id is not None and aliased_id in self._predicates_by_id:
            return self._predicates_by_id[aliased_id]

        raise NormalizationFailure("unregistered_predicate")

    def _resolve_method(self, raw_method: Any, spec: PredicateSpec) -> str:
        cleaned = clean_lexical_text(raw_method)
        if cleaned is None:
            if len(spec.method_ids) == 1:
                return spec.method_ids[0]
            raise NormalizationFailure("ambiguous_or_missing_method")
        if len(cleaned) > MAX_METHOD_ID_LEN:
            raise NormalizationFailure("method_exceeds_max_length")
        if cleaned not in spec.method_ids:
            raise NormalizationFailure("unregistered_method")
        return cleaned

    def _resolve_polarity(self, raw_polarity: Any) -> EvidencePolarity:
        cleaned = clean_lexical_text(raw_polarity)
        if cleaned is None:
            return "supporting"
        resolved = _POLARITY_ALIASES.get(cleaned.lower())
        if resolved is None:
            raise NormalizationFailure("invalid_evidence_polarity")
        return resolved

    def _resolve_visibility(self, raw_visibility: Any) -> Visibility:
        cleaned = clean_lexical_text(raw_visibility)
        if cleaned is None:
            return self._default_visibility
        resolved = _VISIBILITY_ALIASES.get(cleaned.lower())
        if resolved is None:
            raise NormalizationFailure("invalid_evidence_visibility")
        return resolved

    def normalize(
        self,
        raw_record: Mapping[str, Any],
        *,
        fallback_source_ref: str,
        default_effective_from: datetime | None = None,
    ) -> NormalizedCandidateRecord:
        """Normalize a raw dict into a ``NormalizedCandidateRecord`` or raise ``NormalizationFailure``."""
        mapped, header_repairs = canonicalize_record_headers(raw_record)

        raw_subject = clean_lexical_text(mapped.get("subject"))
        if not raw_subject:
            raise NormalizationFailure("missing_subject")
        if len(raw_subject) > MAX_RAW_ENTITY_TOKEN_LEN:
            raise NormalizationFailure("subject_token_exceeds_max_length")

        raw_object = clean_lexical_text(mapped.get("object"))
        if not raw_object:
            raise NormalizationFailure("missing_object")
        if len(raw_object) > MAX_RAW_ENTITY_TOKEN_LEN:
            raise NormalizationFailure("object_token_exceeds_max_length")

        predicate_spec = self._resolve_predicate(mapped.get("predicate"))
        method_id = self._resolve_method(mapped.get("method"), predicate_spec)

        if "effective_from" in mapped and mapped["effective_from"] is not None:
            effective_from = parse_strict_bitemporal_utc(mapped["effective_from"], field_name="effective_from")
        elif default_effective_from is not None:
            effective_from = parse_strict_bitemporal_utc(default_effective_from, field_name="default_effective_from")
        else:
            raise NormalizationFailure("missing_effective_from")

        effective_to: datetime | None = None
        if "effective_to" in mapped and clean_lexical_text(mapped.get("effective_to")) is not None:
            effective_to = parse_strict_bitemporal_utc(mapped["effective_to"], field_name="effective_to")
            if effective_to < effective_from:
                raise NormalizationFailure("effective_to_precedes_effective_from")

        observed_at: datetime | None = None
        if "observed_at" in mapped and clean_lexical_text(mapped.get("observed_at")) is not None:
            observed_at = parse_strict_bitemporal_utc(mapped["observed_at"], field_name="observed_at")

        issued_at: datetime | None = None
        if "issued_at" in mapped and clean_lexical_text(mapped.get("issued_at")) is not None:
            issued_at = parse_strict_bitemporal_utc(mapped["issued_at"], field_name="issued_at")

        proposition = clean_lexical_text(mapped.get("proposition"))
        if proposition is not None and len(proposition) > MAX_PROPOSITION_LEN:
            raise NormalizationFailure("proposition_exceeds_max_length")

        source_ref = clean_lexical_text(mapped.get("source_ref")) or clean_lexical_text(fallback_source_ref)
        if not source_ref or len(source_ref) > MAX_SOURCE_REF_LEN:
            raise NormalizationFailure("invalid_or_oversized_source_ref")

        polarity = self._resolve_polarity(mapped.get("polarity"))
        visibility = self._resolve_visibility(mapped.get("visibility"))

        return NormalizedCandidateRecord(
            raw_subject=raw_subject,
            raw_object=raw_object,
            predicate_spec=predicate_spec,
            method_id=method_id,
            proposition=proposition,
            effective_from=effective_from,
            effective_to=effective_to,
            polarity=polarity,
            source_ref=source_ref,
            visibility=visibility,
            observed_at=observed_at,
            issued_at=issued_at,
            header_repairs=header_repairs,
        )
