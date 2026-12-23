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
    assert any("controller-supplied expected_commit" in item for item in missing)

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
