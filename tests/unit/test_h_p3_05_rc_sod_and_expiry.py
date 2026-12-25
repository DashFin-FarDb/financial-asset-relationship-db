"""Unit tests for H-P3-05: separation of duties (SoD) and evidence expiry on RC packets."""

from __future__ import annotations

from datetime import datetime, timezone

from scripts.verify_staging_promotion import (
    check_evidence_expiry,
    check_separation_of_duties,
)

UTC = timezone.utc


def test_separation_of_duties_allows_distinct_operators_and_rejects_self_approval() -> None:
    """Distinct Deploy operator and Promotion approver pass; identical owners fail SoD."""
    distinct_doc = """
    | Role | Named owner | Sign-off status | Notes |
    | --- | --- | --- | --- |
    | Deploy operator | @alice | Approved | |
    | Promotion approver | @bob | Approved | |
    """
    missing: list[str] = []
    check_separation_of_duties(distinct_doc, missing, require_explicit=True)
    assert missing == []

    same_doc = """
    | Role | Named owner | Sign-off status | Notes |
    | --- | --- | --- | --- |
    | Deploy operator | @alice | Approved | |
    | Promotion approver | @alice | Approved | |
    """
    missing_same: list[str] = []
    check_separation_of_duties(same_doc, missing_same, require_explicit=True)
    assert any("distinct individuals" in item for item in missing_same)

    missing_implicit: list[str] = []
    check_separation_of_duties(same_doc, missing_implicit, require_explicit=False)
    assert any("distinct individuals" in item for item in missing_implicit)


def test_separation_of_duties_requires_named_non_placeholder_owners_when_enforced() -> None:
    """Placeholder or blank operator entries fail when require_explicit=True."""
    placeholder_doc = """
    | Role | Named owner | Sign-off status | Notes |
    | --- | --- | --- | --- |
    | Deploy operator | TBD | Pending | |
    | Promotion approver | | Pending | |
    """
    missing: list[str] = []
    check_separation_of_duties(placeholder_doc, missing, require_explicit=True)
    assert len(missing) == 2


def test_evidence_expiry_enforces_explicit_expiry_and_max_age() -> None:
    """Fresh evidence passes; expired or overly stale evidence is rejected."""
    now = datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC)

    fresh_doc = """
    **Evidence capture date:** 2026-11-25
    **Evidence expiry date (UTC):** 2026-12-09
    """
    missing_fresh: list[str] = []
    check_evidence_expiry(fresh_doc, missing_fresh, require_explicit=True, max_age_days=14, now=now)
    assert missing_fresh == []

    expired_doc = """
    **Evidence capture date:** 2026-11-20
    **Evidence expiry date (UTC):** 2026-11-26
    """
    missing_expired: list[str] = []
    check_evidence_expiry(expired_doc, missing_expired, require_explicit=True, max_age_days=14, now=now)
    assert any("expired" in item for item in missing_expired)

    stale_doc = """
    **Evidence capture date:** 2026-11-01
    """
    missing_stale: list[str] = []
    check_evidence_expiry(stale_doc, missing_stale, require_explicit=True, max_age_days=14, now=now)
    assert any("exceeds maximum age" in item for item in missing_stale)

    undated_doc = "No dates here."
    missing_undated: list[str] = []
    check_evidence_expiry(undated_doc, missing_undated, require_explicit=True, max_age_days=14, now=now)
    assert any("is required" in item for item in missing_undated)


def test_sod_rejects_at_prefix_bypass_and_expiry_rejects_future_or_unbounded_dates() -> None:
    """SoD normalizes @-prefix/case; expiry rejects future capture dates and oversized expiry windows."""
    from pathlib import Path

    at_bypass_doc = """
    | Role | Named owner | Sign-off status | Notes |
    | --- | --- | --- | --- |
    | Deploy operator | @Alice | Approved | |
    | Promotion approver | alice | Approved | |
    """
    missing_sod: list[str] = []
    check_separation_of_duties(at_bypass_doc, missing_sod, require_explicit=True)
    assert any("distinct individuals" in item for item in missing_sod)

    now = datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC)
    # Expiry-only packet MUST fail strict mode (cannot omit capture date for an arbitrarily distant expiry).
    expiry_only_doc = "**Evidence expiry date (UTC):** 2099-01-10\n"
    missing_expiry_only: list[str] = []
    check_evidence_expiry(expiry_only_doc, missing_expiry_only, require_explicit=True, max_age_days=14, now=now)
    assert any("Evidence capture date is required" in item for item in missing_expiry_only)

    # Capture-only packet MUST also fail strict mode.
    capture_only_doc = "**Evidence capture date:** 2026-11-25\n"
    missing_capture_only: list[str] = []
    check_evidence_expiry(capture_only_doc, missing_capture_only, require_explicit=True, max_age_days=14, now=now)
    assert any("Evidence expiry date is required" in item for item in missing_capture_only)

    # Accurately rejects future timestamps (even 1 hour ahead of now) and future dates (tomorrow).
    future_ts_doc = "**Evidence capture date:** 2026-11-27T13:00:00Z\n**Evidence expiry date (UTC):** 2026-12-01\n"
    missing_future_ts: list[str] = []
    check_evidence_expiry(future_ts_doc, missing_future_ts, require_explicit=True, max_age_days=14, now=now)
    assert any("in the future" in item for item in missing_future_ts)

    future_date_doc = "**Evidence capture date:** 2026-11-28\n**Evidence expiry date (UTC):** 2026-12-01\n"
    missing_future_date: list[str] = []
    check_evidence_expiry(future_date_doc, missing_future_date, require_explicit=True, max_age_days=14, now=now)
    assert any("in the future" in item for item in missing_future_date)

    oversized_doc = "**Evidence capture date:** 2026-11-25\n**Evidence expiry date (UTC):** 2027-11-25\n"
    missing_over: list[str] = []
    check_evidence_expiry(oversized_doc, missing_over, require_explicit=True, max_age_days=14, now=now)
    assert any("exceeds maximum allowed" in item for item in missing_over)

    import yaml  # type: ignore[import-untyped]

    repo_root = Path(__file__).resolve().parents[2]
    for wf in (".github/workflows/staging-promotion.yml", ".github/workflows/production-promotion.yml"):
        raw = (repo_root / wf).read_text(encoding="utf-8")
        assert "--enforce-sod" in raw
        assert "--enforce-expiry" in raw

    # Production promotion enforces secret-free require-main trust boundary & credential segregation.
    import re

    prod_raw = (repo_root / ".github/workflows/production-promotion.yml").read_text(encoding="utf-8")
    prod_yaml = yaml.safe_load(prod_raw)
    req_job = prod_yaml["jobs"]["require-main"]
    assert "environment" not in req_job
    assert re.search(r"secrets\s*(?:\.|\[)", yaml.safe_dump(req_job)) is None
    pin_steps = [s for s in req_job["steps"] if s.get("id") == "pin"]
    assert len(pin_steps) == 1
    pin_run = str(pin_steps[0].get("run", ""))
    assert 'git merge-base --is-ancestor "$sha_val" HEAD' in pin_run
    assert 'git merge-base --is-ancestor "$CANDIDATE_SHA" "$EVIDENCE_RECORD_SHA"' in pin_run
    assert 'git show "${EVIDENCE_RECORD_SHA}:${EVIDENCE_FILE}"' in pin_run
    assert 'if [ ! -f "$EVIDENCE_FILE" ]; then' in pin_run
    ev_steps = [s for s in prod_yaml["jobs"]["promotion-gate"]["steps"] if s.get("id") == "evidence_verify"]
    assert len(ev_steps) == 1
    prod_ev = ev_steps[0]
    assert "DATABASE_URL" not in prod_ev.get("env", {})
    assert "ASSET_GRAPH_DATABASE_URL" not in prod_ev.get("env", {})
