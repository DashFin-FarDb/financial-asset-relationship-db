"""Contract tests for post-recovery-readiness.yml (H-P1-03)."""

import re
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github/workflows/post-recovery-readiness.yml"
FORBIDDEN_ARTIFACT_NAME_RE = re.compile(
    r"(?m)^\s*name:\s*(?:staging-readiness|production-readiness|release-evidence)\s*$"
)


@pytest.fixture(name="post_recovery_workflow")
def post_recovery_workflow_fixture() -> dict:
    """Load post-recovery-readiness.yml with the ``on`` key normalised for PyYAML 1.1."""
    with open(WORKFLOW_PATH, encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    assert isinstance(data, dict), "post-recovery-readiness.yml must parse to a mapping"
    if True in data and "on" not in data:
        data["on"] = data.pop(True)
    return data


@pytest.fixture(name="post_recovery_raw")
def post_recovery_raw_fixture() -> str:
    """Return the raw post-recovery-readiness.yml text."""
    return WORKFLOW_PATH.read_text(encoding="utf-8")


def test_post_recovery_workflow_exists() -> None:
    """H-P1-03 requires a dedicated post-recovery re-smoke workflow."""
    assert WORKFLOW_PATH.is_file()


def test_post_recovery_is_manual_dispatch_only(post_recovery_workflow: dict) -> None:
    """Recovery re-smoke must be an explicit operator dispatch, not automatic."""
    assert set(post_recovery_workflow["on"]) == {"workflow_dispatch"}
    inputs = post_recovery_workflow["on"]["workflow_dispatch"]["inputs"]
    assert "recovery_context" in inputs
    assert "target_environment" in inputs
    assert "base_url" in inputs
    assert "timeout" in inputs
    assert inputs["timeout"]["default"] == "30"
    assert "base_url_label" in inputs


def test_post_recovery_context_options(post_recovery_workflow: dict) -> None:
    """Recovery context must be limited to post-rollback and post-restore."""
    options = post_recovery_workflow["on"]["workflow_dispatch"]["inputs"]["recovery_context"]["options"]
    assert options == ["post-rollback", "post-restore"]


def test_post_recovery_target_environment_options(post_recovery_workflow: dict) -> None:
    """Target environment must resolve to staging or production Environments."""
    options = post_recovery_workflow["on"]["workflow_dispatch"]["inputs"]["target_environment"]["options"]
    assert options == ["staging", "production"]
    env_name = post_recovery_workflow["jobs"]["recovery-readiness"]["environment"]
    if isinstance(env_name, dict):
        env_name = env_name.get("name", "")
    assert "target_environment" in str(env_name)


def test_post_recovery_requires_main_for_staging_and_production(post_recovery_workflow: dict) -> None:
    """Both staging and production recovery must gate Environment access behind a main-ref check and exact controller SHA."""
    jobs = post_recovery_workflow["jobs"]
    assert "require-main" in jobs
    # Preflight must NOT be conditional on production only — it must guard both staging and production.
    assert "if" not in jobs["require-main"]
    assert jobs["require-main"]["permissions"] == {}
    assert "environment" not in jobs["require-main"]
    assert "secrets." not in yaml.safe_dump(jobs["require-main"])

    needs = jobs["recovery-readiness"]["needs"]
    if isinstance(needs, list):
        assert "require-main" in needs
    else:
        assert needs == "require-main"
    assert "refs/heads/main" in WORKFLOW_PATH.read_text(encoding="utf-8")

    checkout = next(
        step
        for step in jobs["recovery-readiness"]["steps"]
        if str(step.get("uses", "")).startswith("actions/checkout@")
    )
    checkout_ref = str(checkout.get("with", {}).get("ref", ""))
    assert "needs.require-main.outputs.controller_sha" in checkout_ref
    assert checkout_ref.strip() != "main"
    assert "github.ref" not in checkout_ref


def test_post_recovery_prevents_caller_url_override_and_isolates_scratch_rehearsal(
    post_recovery_workflow: dict,
    post_recovery_raw: str,
) -> None:
    """Protected recovery uses Environment secret only; scratch rehearsals run secret-free with non-qualifying artifacts."""
    jobs = post_recovery_workflow["jobs"]
    assert "scratch-recovery-rehearsal" in jobs
    scratch_job = jobs["scratch-recovery-rehearsal"]
    assert "environment" not in scratch_job
    assert "secrets." not in yaml.safe_dump(scratch_job)

    # Protected job must never fall back to base_input or secret_url
    assert "base_input or secret_url" not in post_recovery_raw
    assert "verify_protected_target_url" in post_recovery_raw

    # Scratch upload uses distinct non-qualifying artifact name and metadata
    scratch_upload = next(
        step
        for step in scratch_job["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    )
    assert scratch_upload["with"]["name"] == "${{ inputs.recovery_context }}-scratch-rehearsal"
    scratch_meta_step = next(
        step for step in scratch_job["steps"] if step.get("name") == "Write Scratch Rehearsal Metadata"
    )
    assert '"qualifying_hosted_evidence": False' in str(scratch_meta_step.get("run", ""))


def test_post_recovery_uses_job_level_permissions(post_recovery_workflow: dict) -> None:
    """Permissions must stay minimal and job-scoped."""
    assert "permissions" not in post_recovery_workflow
    assert post_recovery_workflow["jobs"]["recovery-readiness"]["permissions"] == {"contents": "read"}


def test_post_recovery_enforces_persistence_and_assets_smoke(post_recovery_raw: str) -> None:
    """Mandatory re-smoke must use --require-persistence (assets-smoke auto-enabled)."""
    assert "check_hosted_readiness.py" in post_recovery_raw
    assert "--json" in post_recovery_raw
    assert "--require-persistence" in post_recovery_raw
    assert '--timeout "$TIMEOUT"' in post_recovery_raw
    assert "checks.assets_smoke.passed" in post_recovery_raw
    assert "assets.total" in post_recovery_raw
    assert '[ "$total" -gt 0 ]' in post_recovery_raw or '"$total" -gt 0' in post_recovery_raw


def test_post_recovery_fails_closed_without_base_url(post_recovery_raw: str) -> None:
    """Missing URL must fail; thin hosted-readiness skip path is not allowed."""
    assert "hosted readiness base URL is required" in post_recovery_raw
    assert "Hosted readiness check skipped" not in post_recovery_raw


def test_post_recovery_validates_dispatch_inputs(post_recovery_raw: str) -> None:
    """Dispatch strings must be validated before they reach the readiness command."""
    assert "timeout must be a positive number" in post_recovery_raw
    assert "timeout_value <= 0" in post_recovery_raw
    assert "base_url_label is invalid" in post_recovery_raw
    assert 'startswith("https://")' in post_recovery_raw
    assert "validated-url.txt" in post_recovery_raw
    assert "eval " not in post_recovery_raw.lower()


def test_post_recovery_asserts_only_after_readiness_success(
    post_recovery_workflow: dict,
) -> None:
    """jq assertions must not run when readiness failed to produce output."""
    assert_step = next(
        step
        for step in post_recovery_workflow["jobs"]["recovery-readiness"]["steps"]
        if step.get("name") == "Assert Persistence Loaded"
    )
    assert assert_step.get("if") == "steps.readiness.outcome == 'success'"


def test_post_recovery_writes_metadata_and_placeholders(post_recovery_raw: str) -> None:
    """Artifact bundle must include recovery metadata and empty-file placeholders."""
    assert "recovery-metadata.json" in post_recovery_raw
    assert "H-P1-03" in post_recovery_raw
    assert "[ ! -s readiness-output.json ]" in post_recovery_raw
    assert "[ ! -s recovery-metadata.json ]" in post_recovery_raw
    assert "recovery_metadata_write_failed" in post_recovery_raw
    assert "recovery_metadata_not_run" not in post_recovery_raw


def test_post_recovery_uploads_context_named_artifact(
    post_recovery_workflow: dict,
    post_recovery_raw: str,
) -> None:
    """Artifact name must encode recovery context, not promotion names."""
    upload_steps = [
        step
        for step in post_recovery_workflow["jobs"]["recovery-readiness"]["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert len(upload_steps) == 1
    assert upload_steps[0].get("if") == "always()"
    assert upload_steps[0]["with"]["name"] == "${{ inputs.recovery_context }}-readiness"
    # Whole-file scan: catch regressions anywhere in the workflow text, not only
    # the already-correct upload-step expression (which would be tautological).
    assert "staging-readiness" not in post_recovery_raw
    assert "production-readiness" not in post_recovery_raw
    assert "release-evidence" not in post_recovery_raw
    assert FORBIDDEN_ARTIFACT_NAME_RE.search(post_recovery_raw) is None
    assert re.search(
        r"(?m)^\s*name:\s*\$\{\{\s*inputs\.recovery_context\s*\}\}-readiness\s*$",
        post_recovery_raw,
    )


def test_post_recovery_upload_paths_exclude_secrets(post_recovery_workflow: dict) -> None:
    """Upload-artifact steps must not reference repository secrets."""
    for step in post_recovery_workflow["jobs"]["recovery-readiness"]["steps"]:
        if "actions/upload-artifact" in str(step.get("uses", "")):
            assert "secrets." not in str(step)
