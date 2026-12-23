"""Unit tests for Audit Objective 9 (PR 9/14: Release-Evidence Target Identity)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.verify_staging_promotion import check_target_identity, verify_staging_promotion

pytestmark = pytest.mark.unit

_VALID_SHA = "a" * 40
_OTHER_SHA = "b" * 40


def _build_evidence(
    *,
    commit_line: str = f"target_commit_sha: {_VALID_SHA}",
    env_line: str = "target_environment: staging",
    url_line: str = "target_base_url: https://staging.example.test",
    run_url: str = "https://github.com/DashFin-FarDb/financial-asset-relationship-db/actions/runs/12345678",
    proof_extra: dict[str, str] | None = None,
) -> str:
    proof: dict[str, object] = {
        "graph_persistence_configured": True,
        "graph": {
            "persistence_enabled": True,
            "persistence_loaded": True,
            "startup_source": "persisted",
        },
    }
    if proof_extra:
        proof.update(proof_extra)
    return "\n".join(
        [
            "# RC Evidence",
            commit_line,
            env_line,
            url_line,
            "Supabase provider label",
            "Vercel mapping verified",
            "DATABASE_URL boundary confirmed",
            "ASSET_GRAPH_DATABASE_URL distinct boundary confirmed",
            "COORDINATION_DATABASE_URL boundary confirmed",
            "Durable preview label confirmed",
            f"Workflow run: {run_url}",
            "Asset smoke evidence: /api/assets?per_page=1",
            "Hosted readiness check passed",
            "health.json captured",
            "Named owners: Deploy operator | alice | Promotion approver | bob",
            "Scanner summary attached",
            "hardening_ids: H-P0-01, H-P0-02, H-P0-03, H-P0-04, H-P0-06",
            "topology: jobs=asset_graph; locks=coordination",
            "db_authz: PASS|run-987654",
            "```json",
            json.dumps(proof),
            "```",
        ]
    )


def test_target_identity_matches_exact_commit_env_url_and_repo(tmp_path: Path) -> None:
    """Matching full commit SHA, environment, base URL, and repository passes verification."""
    evidence = tmp_path / "rc.md"
    evidence.write_text(
        _build_evidence(
            proof_extra={
                "commit_sha": _VALID_SHA,
                "environment": "staging",
                "base_url": "https://staging.example.test/",
            }
        ),
        encoding="utf-8",
    )
    with patch("scripts.verify_staging_promotion.REPO_ROOT", tmp_path):
        with pytest.raises(SystemExit) as exc:
            verify_staging_promotion(
                "rc.md",
                expected_commit=_VALID_SHA,
                expected_environment="staging",
                expected_base_url="https://staging.example.test:443",
                expected_repository="DashFin-FarDb/financial-asset-relationship-db",
                expected_run_id="12345678",
                require_target_identity=True,
            )
    assert exc.value.code == 0


def test_require_target_identity_rejects_self_consistent_report_without_controller_expectations() -> None:
    """Self-consistent claims inside a report must fail when controller expectations are omitted."""
    missing: list[str] = []
    check_target_identity(_build_evidence(), missing, require_explicit=True)
    assert any("all five controller expectations" in item for item in missing)

    missing_run: list[str] = []
    check_target_identity(
        _build_evidence(),
        missing_run,
        expected_commit=_VALID_SHA,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="99999999",
        require_explicit=True,
    )
    assert any("controller-expected run id 99999999" in item for item in missing_run)

    # All five controller expectations are mandatory in required mode (omitting repo or run_id fails closed).
    missing_repo_or_run: list[str] = []
    check_target_identity(
        _build_evidence(),
        missing_repo_or_run,
        expected_commit=_VALID_SHA,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        require_explicit=True,
    )
    assert any("all five controller expectations" in item for item in missing_repo_or_run)


def test_run_provenance_rejects_mixed_malformed_and_foreign_run_ids_and_supports_qualifying_run() -> None:
    """Mixed/malformed/foreign run IDs fail closed; explicit qualifying_run_url distinguishes historical refs."""
    # Mixed run IDs (expected + stale run) without qualifying_run_url -> fail closed.
    mixed = (
        _build_evidence()
        + "\nHistorical run: https://github.com/DashFin-FarDb/financial-asset-relationship-db/actions/runs/99999999\n"
    )
    missing_mixed: list[str] = []
    check_target_identity(
        mixed,
        missing_mixed,
        expected_commit=_VALID_SHA,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
    )
    assert any("match only controller-expected run id 12345678" in item for item in missing_mixed)

    # Malformed non-numeric run ID -> fail closed.
    malformed_run = _build_evidence(
        run_url="https://github.com/DashFin-FarDb/financial-asset-relationship-db/actions/runs/1234abc"
    )
    missing_malformed: list[str] = []
    check_target_identity(
        malformed_run,
        missing_malformed,
        expected_commit=_VALID_SHA,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="1234",
    )
    assert any("malformed non-numeric workflow run id" in item for item in missing_malformed)

    # Foreign repo URL with matching run_id must NOT satisfy expected_run_id.
    foreign_same_id = _build_evidence(run_url="https://github.com/evil-org/fork-repo/actions/runs/12345678")
    missing_foreign: list[str] = []
    check_target_identity(
        foreign_same_id,
        missing_foreign,
        expected_commit=_VALID_SHA,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
    )
    assert any("reference only repository" in item for item in missing_foreign)
    assert any("match only controller-expected run id 12345678" in item for item in missing_foreign)

    # Explicit qualifying_run_url allows supporting historical references while binding the qualifying run.
    with_qualifying = (
        _build_evidence(
            proof_extra={
                "commit_sha": _VALID_SHA,
                "environment": "staging",
                "base_url": "https://staging.example.test",
            }
        )
        + "\nqualifying_run_url: https://github.com/DashFin-FarDb/financial-asset-relationship-db/actions/runs/12345678"
        + "\nHistorical baseline: https://github.com/DashFin-FarDb/financial-asset-relationship-db/actions/runs/11111111\n"
    )
    missing_ok: list[str] = []
    check_target_identity(
        with_qualifying,
        missing_ok,
        expected_commit=_VALID_SHA,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert missing_ok == []


def test_origin_parsing_rejects_malformed_delimiters_multi_slash_and_ipv6_ambiguity() -> None:
    """Canonical origin parsing rejects empty credentials/query/fragment, multi-slash paths, and IPv6 ambiguity."""
    from scripts.verify_staging_promotion import _normalize_target_base_url

    for bad_origin in (
        "https://@staging.example.test",
        "https://user:pass@staging.example.test",
        "https://staging.example.test?",
        "https://staging.example.test#",
        "https://staging.example.test;",
        "https://staging.example.test//",
        "https://staging.example.test///",
        "https://staging.example.test/api",
        "https://[::1",
        "https://[::1]:99999",
    ):
        assert _normalize_target_base_url(bad_origin) is None, bad_origin

    # IPv6 host/port distinction: [::1]:80 vs [::1:80] must NEVER normalize to the same string.
    assert _normalize_target_base_url("https://[::1]:80") == "https://[::1]:80"
    assert _normalize_target_base_url("https://[::1:80]") == "https://[::1:80]"
    assert _normalize_target_base_url("https://[::1]:443") == "https://[::1]"


def test_persistence_json_observed_fields_format_and_strict_binding() -> None:
    """Both JSON proof formats (including observed_fields) require valid non-duplicate identity fields."""
    # observed_fields format with valid identity passes.
    observed_ok = _build_evidence().split("```json")[0] + (
        "```json\n"
        + json.dumps(
            {
                "observed_fields": {
                    "graph_persistence_configured": True,
                    "graph.persistence_enabled": True,
                    "graph.persistence_loaded": True,
                    "graph.startup_source": "persisted",
                    "commit_sha": _VALID_SHA,
                    "environment": "staging",
                    "base_url": "https://staging.example.test",
                }
            }
        )
        + "\n```"
    )
    missing_obs_ok: list[str] = []
    check_target_identity(
        observed_ok,
        missing_obs_ok,
        expected_commit=_VALID_SHA,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert missing_obs_ok == []

    # Missing identity inside proof JSON fails closed in required mode.
    missing_in_proof: list[str] = []
    check_target_identity(
        _build_evidence(),
        missing_in_proof,
        expected_commit=_VALID_SHA,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert any("missing required commit_sha" in item for item in missing_in_proof)
    assert any("missing required environment" in item for item in missing_in_proof)
    assert any("missing required base_url" in item for item in missing_in_proof)

    # Incorrectly typed identity field (int/bool) fails closed.
    bad_type = _build_evidence(proof_extra={"commit_sha": 12345, "environment": True, "base_url": ""})  # type: ignore[dict-item]
    missing_type: list[str] = []
    check_target_identity(
        bad_type,
        missing_type,
        expected_commit=_VALID_SHA,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert any("commit_sha must be a non-empty string" in item for item in missing_type)
    assert any("environment must be a non-empty string" in item for item in missing_type)
    assert any("base_url must be a non-empty string" in item for item in missing_type)

    # Duplicate JSON keys inside proof block fail closed.
    dup_json = _build_evidence().split("```json")[0] + (
        "```json\n"
        '{"graph_persistence_configured": true, "graph": {"persistence_enabled": true, '
        '"persistence_loaded": true, "startup_source": "persisted"}, '
        f'"commit_sha": "{_OTHER_SHA}", "commit_sha": "{_VALID_SHA}", '
        '"environment": "staging", "base_url": "https://staging.example.test"}\n'
        "```"
    )
    missing_dup: list[str] = []
    check_target_identity(
        dup_json,
        missing_dup,
        expected_commit=_VALID_SHA,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert any("duplicate keys" in item for item in missing_dup)


def test_promotion_workflows_activate_required_target_identity_distinctly() -> None:
    """Local contract validation: both promotion workflows enforce required target identity distinctly."""
    import yaml  # type: ignore[import-untyped]

    repo_root = Path(__file__).resolve().parents[2]
    for name, expected_env in (
        (".github/workflows/staging-promotion.yml", "staging"),
        (".github/workflows/production-promotion.yml", "production"),
    ):
        raw = (repo_root / name).read_text(encoding="utf-8")
        parsed = yaml.safe_load(raw)
        assert isinstance(parsed, dict)
        assert "--require-target-identity" in raw
        assert '--expected-commit "$CANDIDATE_SHA"' in raw
        assert f'--expected-environment "{expected_env}"' in raw
        assert '--expected-repository "$GITHUB_REPOSITORY"' in raw
        assert '--expected-run-id "$EVIDENCE_RUN_ID"' in raw
        assert 'if [ "$EVIDENCE_RUN_ID" = "$GITHUB_RUN_ID" ]' in raw


def test_staging_promotion_enforces_secret_free_trust_boundary() -> None:
    """Staging promotion verifies candidate SHA/lineage secret-free before any privileged step."""
    import yaml  # type: ignore[import-untyped]

    repo_root = Path(__file__).resolve().parents[2]
    raw = (repo_root / ".github/workflows/staging-promotion.yml").read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    assert isinstance(parsed, dict)
    jobs = parsed["jobs"]
    assert "validate-candidate" in jobs
    validate_job = jobs["validate-candidate"]
    assert "environment" not in validate_job
    assert "secrets." not in yaml.safe_dump(validate_job)

    promo_job = jobs["promotion-gate"]
    assert promo_job["needs"] == "validate-candidate"
    # Privileged job must never check out candidate-controlled ref or install candidate requirements.txt.
    assert "ref: ${{ inputs.candidate_sha }}" not in raw
    assert "pip install -r requirements.txt" not in raw
    # Candidate commit identity is separated from the subsequent evidence record on the trusted controller.
    assert 'git show "${CANDIDATE_SHA}:${EVIDENCE_FILE}"' not in raw
    assert 'git cat-file -e "${CANDIDATE_SHA}:${EVIDENCE_FILE}"' not in raw
    assert 'if [ ! -f "$EVIDENCE_FILE" ]; then' in raw
    assert "^[1-9][0-9]*$" in raw
    assert '--expected-base-url "$HOSTED_READINESS_BASE_URL"' in raw
    assert 'if [ -n "$BASE_URL_INPUT" ] && [ "$BASE_URL_INPUT" != "$HOSTED_READINESS_BASE_URL" ]' in raw
    # Evidence verification step must not receive DB secrets (credential segregation).
    evidence_step = next(s for s in promo_job["steps"] if s.get("id") == "evidence_verify")
    assert "DATABASE_URL" not in evidence_step.get("env", {})
    assert "ASSET_GRAPH_DATABASE_URL" not in evidence_step.get("env", {})
    assert "COORDINATION_DATABASE_URL" not in evidence_step.get("env", {})


def test_target_identity_rejects_short_sha_mismatches_and_foreign_repo() -> None:
    """Short SHAs, mismatched commit/env/URL, and foreign-repo run URLs fail closed."""
    missing_short: list[str] = []
    check_target_identity(
        _build_evidence(commit_line="target_commit_sha: abc1234"),
        missing_short,
        expected_commit=_VALID_SHA,
    )
    assert any("full 40-character" in item for item in missing_short)

    missing_mismatch: list[str] = []
    check_target_identity(
        _build_evidence(
            commit_line=f"target_commit_sha: {_OTHER_SHA}",
            env_line="target_environment: preview",
            url_line="target_base_url: https://other.example.test",
            run_url="https://github.com/evil-org/other-repo/actions/runs/999999",
        ),
        missing_mismatch,
        expected_commit=_VALID_SHA,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
    )
    assert any("does not match expected commit" in item for item in missing_mismatch)
    assert any("target_environment" in item for item in missing_mismatch)
    assert any("target_base_url" in item for item in missing_mismatch)
    assert any("reference only repository" in item for item in missing_mismatch)


def test_target_identity_rejects_conflicting_markers_and_mismatched_json_proof() -> None:
    """Conflicting duplicate markers and mismatched embedded JSON proof fields fail closed."""
    conflicting = _build_evidence() + f"\ntarget_commit_sha: {_OTHER_SHA}\n"
    missing_conflict: list[str] = []
    check_target_identity(conflicting, missing_conflict, expected_commit=_VALID_SHA)
    assert any("conflicting target_commit_sha" in item for item in missing_conflict)

    mismatched_json = _build_evidence(
        proof_extra={
            "commit_sha": _OTHER_SHA,
            "environment": "dev",
            "base_url": "https://dev.example.test",
        }
    )
    missing_json: list[str] = []
    check_target_identity(
        mismatched_json,
        missing_json,
        expected_commit=_VALID_SHA,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
    )
    assert any("persistence JSON commit_sha" in item for item in missing_json)
    assert any("persistence JSON environment" in item for item in missing_json)
    assert any("persistence JSON base_url" in item for item in missing_json)
