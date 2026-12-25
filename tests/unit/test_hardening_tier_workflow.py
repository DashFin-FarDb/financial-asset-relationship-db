"""Contract tests for hardening_tier P1-P3 wiring in release-evidence-verify.yml."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "release-evidence-verify.yml"


def test_release_evidence_workflow_supports_cumulative_hardening_tiers() -> None:
    """release-evidence-verify.yml exposes none/P0/P1/P2/P3 with P0 default."""
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    inputs = parsed[True]["workflow_dispatch"]["inputs"]
    tier_input = inputs["hardening_tier"]

    assert tier_input["default"] == "P0"
    assert tier_input["options"] == ["none", "P0", "P1", "P2", "P3"]
    assert "gate_hardening_tier" in raw
    assert "hardening-tier-output.json" in raw


def test_hardening_tier_referenced_test_files_exist() -> None:
    """Every pytest file referenced by the P1-P3 hardening tier step exists on disk."""
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    step_start = raw.index("id: gate_hardening_tier")
    step_end = raw.index("name: Prepare Artifact Placeholders", step_start)
    step_block = raw[step_start:step_end]

    referenced = re.findall(r"tests/(?:unit|integration)/test_[a-zA-Z0-9_]+\.py", step_block)
    assert len(referenced) >= 10
    for rel_path in referenced:
        assert (REPO_ROOT / rel_path).is_file(), f"Missing workflow test target: {rel_path}"


def test_hardening_tier_cumulative_gates_and_soft_rehearsal_cannot_approve_strict() -> None:
    """Cumulative P0-P3 gates fail closed on skipped/failed/missing evidence; none cannot approve strictly."""
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    jobs = parsed["jobs"]
    assert "qualify-candidate" in jobs
    assert "hosted-verify" in jobs

    # Cumulative P1 -> P2 -> P3 enforcement in qualify-candidate
    qualify_steps = jobs["qualify-candidate"]["steps"]
    tier_step = next(s for s in qualify_steps if s.get("id") == "gate_hardening_tier")
    tier_run = tier_step["run"]
    assert 'if [ "$HARDENING_TIER" = "P2" ] || [ "$HARDENING_TIER" = "P3" ]; then' in tier_run
    assert 'if [ "$HARDENING_TIER" = "P3" ]; then' in tier_run

    # Strict assert step in hosted-verify fails closed on skipped/failed/missing evidence
    hosted_steps = jobs["hosted-verify"]["steps"]
    assert_step = next(s for s in hosted_steps if s.get("name") == "Assert All Gates Passed")
    assert_run = assert_step["run"]
    assert 'if [ "$QUALIFY_JOB_RESULT" != "success" ]; then' in assert_run
    assert 'if [ "$MANIFEST_VERIFY_OUTCOME" != "success" ]; then' in assert_run
    assert 'if [ "$readiness_status" != "passed" ]; then' in assert_run
    assert 'if [ "$docs_status" != "passed" ]; then' in assert_run
    assert 'if [ "$db_authz_status" != "passed" ]; then' in assert_run
    assert (
        'if [ "$HARDENING_TIER" = "P1" ] || [ "$HARDENING_TIER" = "P2" ] || [ "$HARDENING_TIER" = "P3" ]; then'
        in assert_run
    )
    assert (
        'if [ "$hardening_tier_status" != "passed" ] || [ "$gate_hardening_outcome" != "success" ]; then' in assert_run
    )

    # Soft rehearsal (hardening_tier=none) or failed gates cannot produce strict_approval_eligible=true,
    # and manifest + upload MUST occur AFTER Assert All Gates Passed.
    step_names = [s.get("name") for s in hosted_steps]
    assert step_names.index("Assert All Gates Passed") < step_names.index("Write Release Evidence Manifest")
    assert step_names.index("Write Release Evidence Manifest") < step_names.index("Upload Artifacts")
    assert step_names.index("Upload Artifacts") < step_names.index("Enforce Gate Outcome")

    manifest_step = next(s for s in hosted_steps if s.get("name") == "Write Release Evidence Manifest")
    manifest_run = manifest_step["run"]
    assert 'all_gates_passed = os.environ.get("ASSERT_ALL_GATES_OUTCOME") == "success"' in manifest_run
    assert 'strict_approval_eligible = (tier != "none") and all_gates_passed' in manifest_run
    assert '"candidate_qualification_digest"' in manifest_run
    assert '"hosted_bundle_digest"' in manifest_run
    assert '"hosted_provenance_status": "local_hash_binding_only_live_github_provenance_pending"' in manifest_run
