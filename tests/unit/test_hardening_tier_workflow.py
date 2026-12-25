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


def _require_step(steps: list[dict], predicate, *, description: str) -> dict:
    """Return the sole matching step or raise a clear diagnostic AssertionError."""
    matches = [s for s in steps if predicate(s)]
    assert len(matches) == 1, f"Expected exactly 1 step matching {description}, found {len(matches)}"
    return matches[0]


def test_hardening_tier_cumulative_gates_and_soft_rehearsal_cannot_approve_strict() -> None:
    """Cumulative P0-P3 gates run P1 unconditionally for P1-P3, P2 for P2-P3, P3 for P3; soft rehearsal cannot approve."""
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    jobs = parsed["jobs"]
    assert "qualify-candidate" in jobs
    assert "hosted-verify" in jobs

    # Cumulative P1 -> P2 -> P3 enforcement in qualify-candidate
    qualify_steps = jobs["qualify-candidate"]["steps"]
    tier_step = _require_step(
        qualify_steps, lambda s: s.get("id") == "gate_hardening_tier", description="gate_hardening_tier"
    )
    tier_run = tier_step["run"]
    # P1 tests execute unconditionally after the none/P0 skip guard, before the P2/P3 blocks.
    skip_idx = tier_run.index('if [ "$HARDENING_TIER" = "none" ] || [ "$HARDENING_TIER" = "P0" ]; then')
    p1_idx = tier_run.index("tests/integration/test_hp004_db_authz_workflows.py")
    p1_container_idx = tier_run.index("tests/integration/test_production_container_workflow.py")
    p2_idx = tier_run.index('if [ "$HARDENING_TIER" = "P2" ] || [ "$HARDENING_TIER" = "P3" ]; then')
    p3_idx = tier_run.index('if [ "$HARDENING_TIER" = "P3" ]; then')
    assert skip_idx < p1_idx < p1_container_idx < p2_idx < p3_idx
    assert "--junitxml=results-hardening-p1.xml" in tier_run[p1_idx:p2_idx]
    assert "--junitxml=results-hardening-p2.xml" in tier_run[p2_idx:p3_idx]
    assert "--junitxml=results-hardening-p3.xml" in tier_run[p3_idx:]

    # Strict assert step in hosted-verify fails closed on skipped/failed/missing evidence
    hosted_steps = jobs["hosted-verify"]["steps"]
    assert_step = _require_step(
        hosted_steps, lambda s: s.get("name") == "Assert All Gates Passed", description="Assert All Gates Passed"
    )
    assert_run = assert_step["run"]
    assert assert_step["env"]["EFFECTIVE_STRICT"] == "${{ needs.validate-controller.outputs.effective_strict }}"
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

    # Manifest + upload MUST occur AFTER Assert All Gates Passed and BEFORE Enforce Gate Outcome.
    step_names = [s.get("name") for s in hosted_steps]
    assert step_names.index("Assert All Gates Passed") < step_names.index("Write Release Evidence Manifest")
    assert step_names.index("Write Release Evidence Manifest") < step_names.index("Upload Artifacts")
    assert step_names.index("Upload Artifacts") < step_names.index("Enforce Gate Outcome")

    manifest_step = _require_step(
        hosted_steps,
        lambda s: s.get("name") == "Write Release Evidence Manifest",
        description="Write Release Evidence Manifest",
    )
    manifest_run = manifest_step["run"]
    assert "scripts/release_controller_guard.py build-hosted-bundle" in manifest_run
    assert '--hardening-tier "$HARDENING_TIER"' in manifest_run
    assert '--all-gates-passed "$ALL_GATES_PASSED"' in manifest_run
    assert '--candidate-qualification-digest "$QUALIFICATION_DIGEST"' in manifest_run
