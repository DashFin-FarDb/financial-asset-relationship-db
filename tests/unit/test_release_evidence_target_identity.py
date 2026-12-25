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
_CONTROLLER_SHA = "c" * 40
_RECORD_SHA = "d" * 40
_OTHER_RECORD_SHA = "e" * 40
_VALID_DIGEST = "sha256:" + "1" * 64
_OTHER_DIGEST = "sha256:" + "2" * 64


def _build_evidence(
    *,
    commit_line: str = f"target_commit_sha: {_VALID_SHA}",
    env_line: str = "target_environment: staging",
    url_line: str = "target_base_url: https://staging.example.test",
    run_url: str = "https://github.com/DashFin-FarDb/financial-asset-relationship-db/actions/runs/12345678",
    proof_extra: dict[str, str] | None = None,
) -> str:
    """Build a baseline promotion evidence Markdown fixture with configurable target identity fields."""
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
                "controller_sha": _CONTROLLER_SHA,
                "hosted_bundle_digest": _VALID_DIGEST,
                "environment": "staging",
                "base_url": "https://staging.example.test/",
            }
        )
        + f"\nevidence_version: 2\ncontroller_commit_sha: {_CONTROLLER_SHA}\nhosted_bundle_digest: {_VALID_DIGEST}\n"
        + "strict_approval_eligible: true\nall_gates_passed: true\n",
        encoding="utf-8",
    )
    with patch("scripts.verify_staging_promotion.REPO_ROOT", tmp_path), pytest.raises(SystemExit) as exc:
        verify_staging_promotion(
            "rc.md",
            expected_commit=_VALID_SHA,
            expected_controller_sha=_CONTROLLER_SHA,
            expected_hosted_bundle_digest=_VALID_DIGEST,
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
    assert any("all seven controller expectations" in item for item in missing)

    missing_run: list[str] = []
    check_target_identity(
        _build_evidence(),
        missing_run,
        expected_commit=_VALID_SHA,
        expected_controller_sha=_CONTROLLER_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="99999999",
        require_explicit=True,
    )
    assert any("controller-expected run id 99999999" in item for item in missing_run)

    # All seven controller expectations are mandatory in required mode (omitting controller_sha/digest/repo/run_id fails closed).
    missing_repo_or_run: list[str] = []
    check_target_identity(
        _build_evidence(),
        missing_repo_or_run,
        expected_commit=_VALID_SHA,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        require_explicit=True,
    )
    assert any("all seven controller expectations" in item for item in missing_repo_or_run)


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
                "controller_sha": _CONTROLLER_SHA,
                "hosted_bundle_digest": _VALID_DIGEST,
                "environment": "staging",
                "base_url": "https://staging.example.test",
            }
        )
        + "\nevidence_version: 2"
        + f"\ncontroller_commit_sha: {_CONTROLLER_SHA}"
        + f"\nhosted_bundle_digest: {_VALID_DIGEST}"
        + "\nstrict_approval_eligible: true"
        + "\nall_gates_passed: true"
        + "\nqualifying_run_url: https://github.com/DashFin-FarDb/financial-asset-relationship-db/actions/runs/12345678"
        + "\nHistorical baseline: https://github.com/DashFin-FarDb/financial-asset-relationship-db/actions/runs/11111111\n"
    )
    missing_ok: list[str] = []
    check_target_identity(
        with_qualifying,
        missing_ok,
        expected_commit=_VALID_SHA,
        expected_controller_sha=_CONTROLLER_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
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
    observed_ok = (
        _build_evidence().split("```json")[0]
        + f"evidence_version: 2\ncontroller_commit_sha: {_CONTROLLER_SHA}\nhosted_bundle_digest: {_VALID_DIGEST}\n"
        + "strict_approval_eligible: true\nall_gates_passed: true\n"
        + "```json\n"
        + json.dumps(
            {
                "observed_fields": {
                    "graph_persistence_configured": True,
                    "graph.persistence_enabled": True,
                    "graph.persistence_loaded": True,
                    "graph.startup_source": "persisted",
                    "commit_sha": _VALID_SHA,
                    "controller_sha": _CONTROLLER_SHA,
                    "hosted_bundle_digest": _VALID_DIGEST,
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
        expected_controller_sha=_CONTROLLER_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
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
        expected_controller_sha=_CONTROLLER_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert any("missing required commit_sha" in item for item in missing_in_proof)
    assert any("missing required controller_sha" in item for item in missing_in_proof)
    assert any("missing required hosted_bundle_digest" in item for item in missing_in_proof)
    assert any("missing required environment" in item for item in missing_in_proof)
    assert any("missing required base_url" in item for item in missing_in_proof)

    # Incorrectly typed identity field (int/bool) fails closed.
    bad_type = _build_evidence(proof_extra={"commit_sha": 12345, "environment": True, "base_url": ""})  # type: ignore[dict-item]
    missing_type: list[str] = []
    check_target_identity(
        bad_type,
        missing_type,
        expected_commit=_VALID_SHA,
        expected_controller_sha=_CONTROLLER_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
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
        expected_controller_sha=_CONTROLLER_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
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
        assert '--expected-controller-sha "$QUALIFYING_CONTROLLER_SHA"' in raw
        assert '--expected-hosted-bundle-digest "$HOSTED_BUNDLE_DIGEST"' in raw
        assert '--expected-evidence-record-sha "$EVIDENCE_RECORD_SHA"' in raw
        assert f'--expected-environment "{expected_env}"' in raw
        assert '--expected-repository "$GITHUB_REPOSITORY"' in raw
        assert '--expected-run-id "$EVIDENCE_RUN_ID"' in raw
        assert 'if [ "$EVIDENCE_RUN_ID" = "$GITHUB_RUN_ID" ]' in raw
        assert 'git show "${EVIDENCE_RECORD_SHA}:${EVIDENCE_FILE}"' in raw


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


def _build_full_identity_evidence(
    *,
    candidate_sha: str = _VALID_SHA,
    controller_sha: str = _CONTROLLER_SHA,
    evidence_record_sha: str | None = _RECORD_SHA,
    hosted_bundle_digest: str = _VALID_DIGEST,
    environment: str = "staging",
    base_url: str = "https://staging.example.test",
    repo: str = "DashFin-FarDb/financial-asset-relationship-db",
    run_id: str = "12345678",
    extra_lines: list[str] | None = None,
    proof_extra: dict[str, str] | None = None,
) -> str:
    """Build a complete promotion evidence packet with explicit hosted-bundle and controller bindings."""
    merged_proof: dict[str, str] = {
        "commit_sha": candidate_sha,
        "controller_sha": controller_sha,
        "hosted_bundle_digest": hosted_bundle_digest,
        "environment": environment,
        "base_url": base_url,
    }
    if evidence_record_sha is not None:
        merged_proof["evidence_record_sha"] = evidence_record_sha
    if proof_extra:
        merged_proof.update(proof_extra)
    base = _build_evidence(
        commit_line=f"target_commit_sha: {candidate_sha}",
        env_line=f"target_environment: {environment}",
        url_line=f"target_base_url: {base_url}",
        run_url=f"https://github.com/{repo}/actions/runs/{run_id}",
        proof_extra=merged_proof,
    )
    additions = [
        "evidence_version: 2",
        "strict_approval_eligible: true",
        "all_gates_passed: true",
        f"controller_commit_sha: {controller_sha}",
        f"hosted_bundle_digest: {hosted_bundle_digest}",
        f"qualifying_run_url: https://github.com/{repo}/actions/runs/{run_id}",
    ]
    if evidence_record_sha is not None:
        additions.append(f"evidence_record_sha: {evidence_record_sha}")
    if extra_lines:
        additions.extend(extra_lines)
    return base + "\n" + "\n".join(additions) + "\n"


@pytest.mark.parametrize(
    ("override_kwargs", "expected_fragment"),
    [
        ({"candidate_sha": _OTHER_SHA}, "target_commit_sha"),
        ({"controller_sha": _OTHER_SHA}, "controller_commit_sha"),
        ({"evidence_record_sha": _OTHER_RECORD_SHA}, "evidence_record_sha"),
        ({"repo": "evil-org/other-repo"}, "qualifying_run_url repository"),
        ({"environment": "production"}, "target_environment"),
        ({"base_url": "https://other.example.test"}, "target_base_url"),
        ({"run_id": "99999999"}, "qualifying_run_url run id"),
        ({"hosted_bundle_digest": _OTHER_DIGEST}, "hosted_bundle_digest"),
    ],
)
def test_target_identity_independently_rejects_each_identity_mismatch(
    override_kwargs: dict[str, str],
    expected_fragment: str,
) -> None:
    """Every bound identity axis fails closed independently when mismatched."""
    content = _build_full_identity_evidence(**override_kwargs)
    missing: list[str] = []
    check_target_identity(
        content,
        missing,
        expected_commit=_VALID_SHA,
        expected_controller_sha=_CONTROLLER_SHA,
        expected_evidence_record_sha=_RECORD_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert any(expected_fragment in item for item in missing), missing


def test_target_identity_rejects_missing_and_contradictory_controller_and_digest_identities() -> None:
    """Missing controller/digest/version markers, legacy aliases, and contradictory JSON fields fail closed."""
    # Exact match passes (even when non-self-referential evidence_record_sha is omitted from packet)
    ok_missing: list[str] = []
    check_target_identity(
        _build_full_identity_evidence(evidence_record_sha=None),
        ok_missing,
        expected_commit=_VALID_SHA,
        expected_controller_sha=_CONTROLLER_SHA,
        expected_evidence_record_sha=_RECORD_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert ok_missing == []

    # Absent Markdown evidence_record_sha + matching JSON evidence_record_sha passes
    ok_json_match: list[str] = []
    check_target_identity(
        _build_full_identity_evidence(
            evidence_record_sha=None,
            proof_extra={"evidence_record_sha": _RECORD_SHA},
        ),
        ok_json_match,
        expected_commit=_VALID_SHA,
        expected_controller_sha=_CONTROLLER_SHA,
        expected_evidence_record_sha=_RECORD_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert ok_json_match == []

    # Absent Markdown evidence_record_sha + conflicting JSON evidence_record_sha fails closed
    bad_json_rec: list[str] = []
    check_target_identity(
        _build_full_identity_evidence(
            evidence_record_sha=None,
            proof_extra={"evidence_record_sha": _OTHER_RECORD_SHA},
        ),
        bad_json_rec,
        expected_commit=_VALID_SHA,
        expected_controller_sha=_CONTROLLER_SHA,
        expected_evidence_record_sha=_RECORD_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert any("persistence JSON evidence_record_sha" in item for item in bad_json_rec)

    # Missing controller_commit_sha / hosted_bundle_digest / evidence_version when expected
    missing_fields: list[str] = []
    check_target_identity(
        _build_evidence(
            proof_extra={
                "commit_sha": _VALID_SHA,
                "environment": "staging",
                "base_url": "https://staging.example.test",
            }
        ),
        missing_fields,
        expected_commit=_VALID_SHA,
        expected_controller_sha=_CONTROLLER_SHA,
        expected_evidence_record_sha=_RECORD_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert any("evidence_version is required" in item for item in missing_fields)
    assert any("controller_commit_sha" in item for item in missing_fields)
    assert any("hosted_bundle_digest" in item for item in missing_fields)

    # Legacy artifact_digest alias is rejected (cannot alias hosted_bundle_digest)
    legacy_missing: list[str] = []
    check_target_identity(
        _build_full_identity_evidence(extra_lines=[f"artifact_digest: {_OTHER_DIGEST}"]),
        legacy_missing,
        expected_commit=_VALID_SHA,
        expected_controller_sha=_CONTROLLER_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert any("legacy artifact_digest alias" in item for item in legacy_missing)

    # Contradictory JSON identity fields vs markdown markers
    contradictory = _build_full_identity_evidence(
        proof_extra={
            "controller_sha": _OTHER_SHA,
            "evidence_record_sha": _OTHER_RECORD_SHA,
            "hosted_bundle_digest": _OTHER_DIGEST,
        }
    )
    missing_contra: list[str] = []
    check_target_identity(
        contradictory,
        missing_contra,
        expected_commit=_VALID_SHA,
        expected_controller_sha=_CONTROLLER_SHA,
        expected_evidence_record_sha=_RECORD_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert any("persistence JSON controller_sha" in item for item in missing_contra)
    assert any("persistence JSON evidence_record_sha" in item for item in missing_contra)
    assert any("persistence JSON hosted_bundle_digest" in item for item in missing_contra)


def test_target_identity_rejects_failed_or_soft_rehearsal_evidence() -> None:
    """Failed strict runs, duplicate/contradictory eligibility JSON, and soft rehearsals fail closed."""
    base = _build_full_identity_evidence()
    for bad_replacement, expected_msg in (
        ("strict_approval_eligible: false", "strict_approval_eligible must be true"),
        ("all_gates_passed: false", "all_gates_passed must be true"),
    ):
        key = bad_replacement.split(":", 1)[0]
        mutated = base.replace(f"{key}: true", bad_replacement)
        missing: list[str] = []
        check_target_identity(
            mutated,
            missing,
            expected_commit=_VALID_SHA,
            expected_controller_sha=_CONTROLLER_SHA,
            expected_evidence_record_sha=_RECORD_SHA,
            expected_hosted_bundle_digest=_VALID_DIGEST,
            expected_environment="staging",
            expected_base_url="https://staging.example.test",
            expected_repository="DashFin-FarDb/financial-asset-relationship-db",
            expected_run_id="12345678",
            require_explicit=True,
        )
        assert any(expected_msg in item for item in missing), missing

    # Soft rehearsal (including trailing punctuation like "none,") and unknown tiers are rejected
    for bad_tier in ("none", "none,", "P99"):
        tier_missing: list[str] = []
        check_target_identity(
            base + f"\nhardening_tier: {bad_tier}\n",
            tier_missing,
            expected_commit=_VALID_SHA,
            expected_controller_sha=_CONTROLLER_SHA,
            expected_hosted_bundle_digest=_VALID_DIGEST,
            expected_environment="staging",
            expected_base_url="https://staging.example.test",
            expected_repository="DashFin-FarDb/financial-asset-relationship-db",
            expected_run_id="12345678",
            require_explicit=True,
        )
        assert tier_missing, f"Expected rejection for hardening_tier: {bad_tier!r}"

    # Duplicate-key embedded eligibility JSON must be rejected rather than skipped
    dup_elig = base + '\n```json\n{"strict_approval_eligible": false, "strict_approval_eligible": true}\n```\n'
    dup_missing: list[str] = []
    check_target_identity(
        dup_elig,
        dup_missing,
        expected_commit=_VALID_SHA,
        expected_controller_sha=_CONTROLLER_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert any("duplicate keys" in item for item in dup_missing), dup_missing

    # Omitting all_gates_passed even when strict_approval_eligible: true is present must fail closed in strict mode
    omitted_gates = "\n".join(line for line in base.splitlines() if not line.startswith("all_gates_passed:"))
    missing_omitted_gates: list[str] = []
    check_target_identity(
        omitted_gates,
        missing_omitted_gates,
        expected_commit=_VALID_SHA,
        expected_controller_sha=_CONTROLLER_SHA,
        expected_evidence_record_sha=_RECORD_SHA,
        expected_hosted_bundle_digest=_VALID_DIGEST,
        expected_environment="staging",
        expected_base_url="https://staging.example.test",
        expected_repository="DashFin-FarDb/financial-asset-relationship-db",
        expected_run_id="12345678",
        require_explicit=True,
    )
    assert any("all_gates_passed=true is required" in item for item in missing_omitted_gates), missing_omitted_gates
