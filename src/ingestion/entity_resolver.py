"""Deterministic 4-tier entity resolver mapping messy real-world strings into canonical GRAC IDs.

Resolution cascade (integer basis points only; zero floating-point drift; zero LLM calls):
  Tier 1 (10000 bp) — Exact canonical ``entity_id`` or exact ticker ``symbol``
  Tier 2 ( 9800 bp) — Curated identifier/alias crosswalk (ISIN, CUSIP, LEI, ratified ticker/typo alias)
  Tier 3 ( 9500 bp) — Normalized legal-name exact match (NFKC + punctuation fold + legal-suffix strip)
  Tier 4 (0..9400)  — Trigram/phonetic-blocked composite fuzzy match (Jaro-Winkler 45% +
                      Normalized Damerau-Levenshtein 35% + Trigram Jaccard 10% + Phonetic Skeleton 10%)

Fails closed when ``best.score_bp < min_confidence_bp`` (default 8500) or when the runner-up
entity is within ``min_tie_margin_bp`` (default 300).
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from src.ingestion.normalizer import (
    MAX_RAW_ENTITY_TOKEN_LEN,
    bounded_damerau_levenshtein,
    clean_lexical_text,
    normalize_company_compare_key,
)

TIER1_EXACT_CONFIDENCE_BP = 10_000
TIER2_ALIAS_CONFIDENCE_BP = 9_800
TIER3_NORMALIZED_NAME_BP = 9_500
TIER4_MAX_FUZZY_BP = 9_400

METHOD_EXACT = "grac.ingest.exact_canonical@1"
METHOD_CURATED_ALIAS = "grac.ingest.curated_alias@1"
METHOD_NORMALIZED_NAME = "grac.ingest.normalized_name@1"
METHOD_FUZZY_COMPOSITE = "grac.ingest.fuzzy_composite@1"
CONFIDENCE_TYPE_RESOLUTION = "deterministic_entity_resolution"

_CONSONANT_GROUPS: tuple[tuple[str, str], ...] = (
    ("ph", "f"),
    ("ck", "k"),
    ("qu", "kw"),
    ("dg", "j"),
    ("gh", "g"),
    ("kn", "n"),
    ("wr", "r"),
    ("wh", "w"),
    ("sh", "x"),
    ("ch", "x"),
    ("th", "0"),
)

_ENTITY_TYPE_PARENTS: dict[str, frozenset[str]] = {
    "equity": frozenset({"equity", "asset"}),
    "bond": frozenset({"bond", "fixed income", "fixed_income", "asset"}),
    "fixed income": frozenset({"bond", "fixed income", "fixed_income", "asset"}),
    "fixed_income": frozenset({"bond", "fixed income", "fixed_income", "asset"}),
    "commodity": frozenset({"commodity", "asset"}),
    "currency": frozenset({"currency", "asset"}),
    "derivative": frozenset({"derivative", "asset"}),
    "asset": frozenset({"asset"}),
}


@dataclass(frozen=True, slots=True)
class CanonicalEntity:
    """One entity in the governed universe available for GRAC subject/object resolution."""

    entity_id: str
    symbol: str
    name: str
    entity_type: str = "Asset"
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EntityCandidateScore:
    """Scored candidate returned in successful matches or fail-closed quarantine diagnostics."""

    entity_id: str
    score_bp: int
    tier: int
    method_id: str


@dataclass(frozen=True, slots=True)
class ResolvedEntityMatch:
    """Authoritative resolution outcome for one subject or object slot."""

    entity: CanonicalEntity
    confidence_bp: int
    tier: int
    confidence_method: str
    runner_up_bp: int | None = None


class EntityResolutionFailure(Exception):
    """Fail-closed entity resolution error carrying candidate IDs and basis-point scores."""

    def __init__(
        self,
        reason_code: str,
        *,
        slot: str,
        candidates: tuple[EntityCandidateScore, ...] = (),
    ) -> None:
        """Initialize the fail-closed entity resolution error with candidate scores."""
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.slot = slot
        self.candidates = candidates


def is_entity_type_compatible(entity_type: str, required_predicate_type: str | None) -> bool:
    """Return True if ``entity_type`` satisfies ``PredicateSpec.subject_type`` or ``object_type``."""
    if not required_predicate_type:
        return True
    req = required_predicate_type.strip().lower()
    if req in {"any", "*"}:
        return True
    ent = (entity_type or "asset").strip().lower()
    if ent == req:
        return True
    allowed_supertypes = _ENTITY_TYPE_PARENTS.get(ent, frozenset({ent, "asset"}))
    return req in allowed_supertypes


def phonetic_skeleton(text: str) -> str:
    """Compute a fast, deterministic consonant/phonetic skeleton for typo blocking & scoring."""
    cleaned = re.sub(r"[^a-z0-9]", "", text.lower())
    if not cleaned:
        return ""
    work = cleaned
    for src, dst in _CONSONANT_GROUPS:
        work = work.replace(src, dst)
    work = work.replace("c", "k").replace("z", "s").replace("v", "f")
    first = work[0]
    tail_chars: list[str] = []
    prev = first
    for ch in work[1:]:
        if ch in "aeiouy":
            continue
        if ch != prev:
            tail_chars.append(ch)
            prev = ch
    return (first + "".join(tail_chars))[:16]


def char_trigrams(text: str) -> frozenset[str]:
    """Return padded 3-character shingles for blocking and Jaccard similarity."""
    compact = re.sub(r"\s+", " ", text.lower().strip())
    if not compact:
        return frozenset()
    padded = f"  {compact} "
    return frozenset(padded[i : i + 3] for i in range(len(padded) - 2))


def jaro_winkler_bp(left: str, right: str) -> int:
    """Compute Jaro-Winkler similarity scaled deterministically to integer basis points [0, 10000]."""
    if left == right:
        return 10_000
    len_l, len_r = len(left), len(right)
    if len_l == 0 or len_r == 0:
        return 0

    match_distance = max(0, (max(len_l, len_r) // 2) - 1)
    l_matches = [False] * len_l
    r_matches = [False] * len_r

    matches = 0
    for i in range(len_l):
        start = max(0, i - match_distance)
        end = min(i + match_distance + 1, len_r)
        for j in range(start, end):
            if r_matches[j] or left[i] != right[j]:
                continue
            l_matches[i] = True
            r_matches[j] = True
            matches += 1
            break

    if matches == 0:
        return 0

    transpositions_x2 = 0
    k = 0
    for i in range(len_l):
        if not l_matches[i]:
            continue
        while not r_matches[k]:
            k += 1
        if left[i] != right[k]:
            transpositions_x2 += 1
        k += 1

    # Exact integer scaled Jaro in [0, 10_000_000] to eliminate float nondeterminism:
    SCALE = 10_000_000
    term1 = (matches * SCALE) // len_l
    term2 = (matches * SCALE) // len_r
    term3 = ((2 * matches - transpositions_x2) * SCALE) // (2 * matches)
    jaro_scaled = (term1 + term2 + term3) // 3

    prefix_len = 0
    for cl, cr in zip(left[:4], right[:4], strict=False):
        if cl == cr:
            prefix_len += 1
        else:
            break

    # Winkler boost p = 0.10 (prefix_len * 1 / 10 of remaining gap)
    winkler_scaled = jaro_scaled + (prefix_len * (SCALE - jaro_scaled)) // 10
    return min(10_000, max(0, (winkler_scaled + 500) // 1_000))


def composite_fuzzy_similarity_bp(query_key: str, target_key: str) -> int:
    """Compute bounded Tier-4 composite similarity in integer basis points [0, 9400]."""
    if not query_key or not target_key:
        return 0
    max_len = max(len(query_key), len(target_key))
    edit_dist = bounded_damerau_levenshtein(query_key, target_key)
    dl_bp = max(0, ((max_len - edit_dist) * 10_000) // max_len)
    jw_bp = jaro_winkler_bp(query_key, target_key)

    q_tri = char_trigrams(query_key)
    t_tri = char_trigrams(target_key)
    union_len = len(q_tri | t_tri)
    tri_bp = (len(q_tri & t_tri) * 10_000) // union_len if union_len > 0 else 0

    q_phon = phonetic_skeleton(query_key)
    t_phon = phonetic_skeleton(target_key)
    if q_phon and t_phon:
        if q_phon == t_phon:
            phon_bp = 10_000
        else:
            p_max = max(len(q_phon), len(t_phon))
            p_dist = bounded_damerau_levenshtein(q_phon, t_phon)
            phon_bp = max(0, ((p_max - p_dist) * 10_000) // p_max)
    else:
        phon_bp = 0

    # Weighted integer sum: 45% Jaro-Winkler + 35% Damerau-Levenshtein + 10% Trigram + 10% Phonetic
    raw_bp = (45 * jw_bp + 35 * dl_bp + 10 * tri_bp + 10 * phon_bp) // 100
    # Cap Tier-4 fuzzy matches strictly at TIER4_MAX_FUZZY_BP (9400) below Tier-3 exact normalized name (9500).
    return min(TIER4_MAX_FUZZY_BP, max(0, raw_bp))


def _compact_id_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


class DeterministicEntityResolver:
    """Immutable 4-tier deterministic entity resolver over the governed FarDB entity universe."""

    def __init__(
        self,
        entities: Iterable[CanonicalEntity],
        *,
        curated_aliases: Mapping[str, str] | None = None,
        min_confidence_bp: int = 8_500,
        min_tie_margin_bp: int = 300,
    ) -> None:
        """Initialize the 4-tier deterministic entity resolver and build inverted blocking indices."""
        if not (0 <= min_confidence_bp <= 10_000):
            raise ValueError("min_confidence_bp must be in [0, 10000]")
        if not (0 <= min_tie_margin_bp <= 10_000):
            raise ValueError("min_tie_margin_bp must be in [0, 10000]")

        self.min_confidence_bp = min_confidence_bp
        self.min_tie_margin_bp = min_tie_margin_bp

        self._by_id: dict[str, CanonicalEntity] = {}
        for ent in sorted(entities, key=lambda item: item.entity_id):
            if ent.entity_id in self._by_id:
                raise ValueError(f"Duplicate canonical entity_id in resolver universe: {ent.entity_id}")
            self._by_id[ent.entity_id] = ent

        self._exact_case: dict[str, list[CanonicalEntity]] = defaultdict(list)
        self._exact_upper: dict[str, list[CanonicalEntity]] = defaultdict(list)
        self._alias_map: dict[str, list[CanonicalEntity]] = defaultdict(list)
        self._norm_name_map: dict[str, list[CanonicalEntity]] = defaultdict(list)
        self._surfaces_by_id: dict[str, tuple[str, ...]] = {}
        self._trigram_index: dict[str, set[str]] = defaultdict(set)
        self._phonetic_index: dict[str, set[str]] = defaultdict(set)

        for ent in self._by_id.values():
            self._index_single_entity(ent)

        if curated_aliases:
            self._index_curated_aliases(curated_aliases)

    def _index_single_entity(self, ent: CanonicalEntity) -> None:
        """Populate Tier 1..4 lookup and blocking structures for one canonical entity."""
        self._exact_case[ent.entity_id].append(ent)
        if ent.symbol and ent.symbol != ent.entity_id:
            self._exact_case[ent.symbol].append(ent)

        self._exact_upper[ent.entity_id.upper()].append(ent)
        if ent.symbol and ent.symbol.upper() != ent.entity_id.upper():
            self._exact_upper[ent.symbol.upper()].append(ent)

        norm_name = normalize_company_compare_key(ent.name)
        if norm_name:
            self._norm_name_map[norm_name].append(ent)

        surface_set = self._collect_entity_surfaces(ent, norm_name)
        surfaces = tuple(sorted(s for s in surface_set if s))
        self._surfaces_by_id[ent.entity_id] = surfaces
        for surf in surfaces:
            for tri in char_trigrams(surf):
                self._trigram_index[tri].add(ent.entity_id)
            phon = phonetic_skeleton(surf)
            if phon:
                self._phonetic_index[phon].add(ent.entity_id)

    def _collect_entity_surfaces(self, ent: CanonicalEntity, norm_name: str) -> set[str]:
        """Collect normalized surface forms and populate Tier-2 entity aliases."""
        surface_set: set[str] = {ent.entity_id.lower(), _compact_id_key(ent.entity_id)}
        if ent.symbol:
            surface_set.add(ent.symbol.lower())
            surface_set.add(_compact_id_key(ent.symbol))
        if norm_name:
            surface_set.add(norm_name)

        for alias in ent.aliases:
            cleaned_alias = clean_lexical_text(alias)
            if not cleaned_alias:
                continue
            alias_key = cleaned_alias.lower()
            self._alias_map[alias_key].append(ent)
            compact_alias = _compact_id_key(cleaned_alias)
            if compact_alias and compact_alias != alias_key:
                self._alias_map[compact_alias].append(ent)
            surface_set.add(alias_key)
        return surface_set

    def _index_curated_aliases(self, curated_aliases: Mapping[str, str]) -> None:
        """Register external crosswalk aliases against known canonical entity IDs."""
        for raw_alias, target_entity_id in curated_aliases.items():
            target_ent = self._by_id.get(target_entity_id)
            cleaned_alias = clean_lexical_text(raw_alias)
            if target_ent is None or not cleaned_alias:
                continue
            alias_key = cleaned_alias.lower()
            if target_ent not in self._alias_map[alias_key]:
                self._alias_map[alias_key].append(target_ent)
            compact_alias = _compact_id_key(cleaned_alias)
            if compact_alias and compact_alias != alias_key and target_ent not in self._alias_map[compact_alias]:
                self._alias_map[compact_alias].append(target_ent)

    @classmethod
    def from_fardb_assets(
        cls,
        assets: Iterable[Any],
        *,
        curated_aliases: Mapping[str, str] | None = None,
        min_confidence_bp: int = 8_500,
        min_tie_margin_bp: int = 300,
    ) -> DeterministicEntityResolver:
        """Build a resolver directly from FarDB ``Asset`` / ``Bond`` / ``AssetORM`` objects."""
        canonical: list[CanonicalEntity] = []
        for asset in assets:
            raw_cls = getattr(asset, "asset_class", None)
            if raw_cls is not None and hasattr(raw_cls, "value"):
                ent_type = str(raw_cls.value)
            elif isinstance(raw_cls, str) and raw_cls.strip():
                ent_type = raw_cls.strip()
            else:
                ent_type = type(asset).__name__
            if (
                type(asset).__name__ == "Bond" or getattr(asset, "issuer_id", None) is not None
            ) and ent_type.lower() in {"fixed income", "fixed_income"}:
                ent_type = "Bond"
            canonical.append(
                CanonicalEntity(
                    entity_id=str(asset.id),
                    symbol=str(getattr(asset, "symbol", asset.id)),
                    name=str(getattr(asset, "name", asset.id)),
                    entity_type=ent_type,
                )
            )
        return cls(
            canonical,
            curated_aliases=curated_aliases,
            min_confidence_bp=min_confidence_bp,
            min_tie_margin_bp=min_tie_margin_bp,
        )

    @property
    def entity_count(self) -> int:
        """Return total number of canonical governed entities indexed."""
        return len(self._by_id)

    def _filter_compatible(
        self,
        candidates: Sequence[CanonicalEntity],
        required_type: str | None,
    ) -> list[CanonicalEntity]:
        return [ent for ent in candidates if is_entity_type_compatible(ent.entity_type, required_type)]

    def _select_unique_tier_hit(
        self,
        hits: Sequence[CanonicalEntity],
        *,
        tier: int,
        confidence_bp: int,
        method_id: str,
        slot: str,
    ) -> ResolvedEntityMatch | None:
        """Return a ``ResolvedEntityMatch`` for a unique hit or fail closed on ties / threshold."""
        unique = list({e.entity_id: e for e in hits}.values())
        if not unique:
            return None
        if len(unique) > 1:
            raise EntityResolutionFailure(
                "entity_ambiguous_tie",
                slot=slot,
                candidates=tuple(EntityCandidateScore(e.entity_id, confidence_bp, tier, method_id) for e in unique[:5]),
            )
        if self.min_confidence_bp > confidence_bp:
            raise EntityResolutionFailure(
                "entity_below_threshold",
                slot=slot,
                candidates=(EntityCandidateScore(unique[0].entity_id, confidence_bp, tier, method_id),),
            )
        return ResolvedEntityMatch(
            entity=unique[0],
            confidence_bp=confidence_bp,
            tier=tier,
            confidence_method=method_id,
        )

    def _try_tier1_exact(
        self,
        cleaned: str,
        *,
        slot: str,
        required_type: str | None,
    ) -> ResolvedEntityMatch | None:
        """Evaluate Tier-1 exact case-sensitive and uppercase canonical ID/symbol indices."""
        case_match = self._select_unique_tier_hit(
            self._filter_compatible(self._exact_case.get(cleaned, ()), required_type),
            tier=1,
            confidence_bp=TIER1_EXACT_CONFIDENCE_BP,
            method_id=METHOD_EXACT,
            slot=slot,
        )
        if case_match is not None:
            return case_match

        upper_compatible = self._filter_compatible(self._exact_upper.get(cleaned.upper(), ()), required_type)
        if self._exact_upper.get(cleaned.upper()) and not upper_compatible:
            raise EntityResolutionFailure("entity_type_incompatible", slot=slot)

        return self._select_unique_tier_hit(
            upper_compatible,
            tier=1,
            confidence_bp=TIER1_EXACT_CONFIDENCE_BP,
            method_id=METHOD_EXACT,
            slot=slot,
        )

    def resolve(
        self,
        raw_token: Any,
        *,
        slot: str,
        required_type: str | None = None,
        allow_fuzzy: bool = True,
    ) -> ResolvedEntityMatch:
        """Resolve ``raw_token`` through Tiers 1..4 or raise ``EntityResolutionFailure`` fail-closed."""
        cleaned = clean_lexical_text(raw_token)
        if not cleaned:
            raise EntityResolutionFailure("missing_entity_token", slot=slot)
        if len(cleaned) > MAX_RAW_ENTITY_TOKEN_LEN:
            raise EntityResolutionFailure("entity_token_exceeds_max_length", slot=slot)

        t1_match = self._try_tier1_exact(cleaned, slot=slot, required_type=required_type)
        if t1_match is not None:
            return t1_match

        alias_candidates = self._alias_map.get(cleaned.lower(), ()) or self._alias_map.get(_compact_id_key(cleaned), ())
        t2_match = self._select_unique_tier_hit(
            self._filter_compatible(alias_candidates, required_type),
            tier=2,
            confidence_bp=TIER2_ALIAS_CONFIDENCE_BP,
            method_id=METHOD_CURATED_ALIAS,
            slot=slot,
        )
        if t2_match is not None:
            return t2_match

        norm_query = normalize_company_compare_key(cleaned)
        if norm_query:
            t3_match = self._select_unique_tier_hit(
                self._filter_compatible(self._norm_name_map.get(norm_query, ()), required_type),
                tier=3,
                confidence_bp=TIER3_NORMALIZED_NAME_BP,
                method_id=METHOD_NORMALIZED_NAME,
                slot=slot,
            )
            if t3_match is not None:
                return t3_match

        if not allow_fuzzy:
            raise EntityResolutionFailure("fuzzy_matching_disabled_no_exact_match", slot=slot)

        return self._resolve_tier4_fuzzy(cleaned, norm_query=norm_query, slot=slot, required_type=required_type)

    def _candidate_pool_for_fuzzy(self, cleaned: str, norm_query: str) -> set[str]:
        query_surfaces = {cleaned.lower(), _compact_id_key(cleaned)}
        if norm_query:
            query_surfaces.add(norm_query)

        blocked_ids: set[str] = set()
        for q_surf in query_surfaces:
            if not q_surf:
                continue
            for tri in char_trigrams(q_surf):
                blocked_ids.update(self._trigram_index.get(tri, ()))
            phon = phonetic_skeleton(q_surf)
            if phon:
                blocked_ids.update(self._phonetic_index.get(phon, ()))

        # For very short ticker-like queries (<= 5 chars) or small universes (<= 250 entities),
        # include all IDs so single-character transpositions on 3-letter tickers never miss blocking.
        if len(cleaned) <= 5 or len(self._by_id) <= 250:
            blocked_ids.update(self._by_id.keys())
        return blocked_ids

    def _resolve_tier4_fuzzy(
        self,
        cleaned: str,
        *,
        norm_query: str,
        slot: str,
        required_type: str | None,
    ) -> ResolvedEntityMatch:
        pool_ids = self._candidate_pool_for_fuzzy(cleaned, norm_query)
        query_variants = tuple(dict.fromkeys(v for v in (cleaned.lower(), _compact_id_key(cleaned), norm_query) if v))

        scored: list[EntityCandidateScore] = []
        for ent_id in sorted(pool_ids):
            ent = self._by_id[ent_id]
            if not is_entity_type_compatible(ent.entity_type, required_type):
                continue
            best_surface_bp = 0
            for q_var in query_variants:
                for t_surf in self._surfaces_by_id.get(ent_id, ()):
                    # Fast length-ratio bound: if min/max length ratio cannot possibly reach 5000 bp, skip DP
                    max_l = max(len(q_var), len(t_surf))
                    min_l = min(len(q_var), len(t_surf))
                    if max_l > 0 and (min_l * 10_000) // max_l < 3_500:
                        continue
                    score = composite_fuzzy_similarity_bp(q_var, t_surf)
                    if score > best_surface_bp:
                        best_surface_bp = score
            if best_surface_bp > 0:
                scored.append(EntityCandidateScore(ent_id, best_surface_bp, 4, METHOD_FUZZY_COMPOSITE))

        if not scored:
            raise EntityResolutionFailure("entity_no_compatible_candidates", slot=slot)

        # Deterministic sort: highest score_bp first, then canonical entity_id ascending
        scored.sort(key=lambda item: (-item.score_bp, item.entity_id))
        top = scored[0]
        runner_up = scored[1] if len(scored) > 1 else None

        if top.score_bp < self.min_confidence_bp:
            raise EntityResolutionFailure(
                "entity_below_threshold",
                slot=slot,
                candidates=tuple(scored[:5]),
            )

        if runner_up is not None and (top.score_bp - runner_up.score_bp) < self.min_tie_margin_bp:
            raise EntityResolutionFailure(
                "entity_ambiguous_tie",
                slot=slot,
                candidates=tuple(scored[:5]),
            )

        return ResolvedEntityMatch(
            entity=self._by_id[top.entity_id],
            confidence_bp=top.score_bp,
            tier=4,
            confidence_method=METHOD_FUZZY_COMPOSITE,
            runner_up_bp=runner_up.score_bp if runner_up is not None else None,
        )
