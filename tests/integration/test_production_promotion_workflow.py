"""Contract tests for the production-promotion.yml GitHub Actions workflow (H-P1-02)."""

import re
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github/workflows/production-promotion.yml"
EXTERNAL_REFERENCE_MARKERS = ("scripts/", ".github/")


@pytest.fixture(name="production_promotion_workflow")
def production_promotion_workflow_fixture() -> dict:
    """Load production-promotion.yml with the ``on`` key normalised for PyYAML 1.1."""
    with open(WORKFLOW_PATH, encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    assert isinstance(data, dict), "production-promotion.yml must parse to a mapping"
    if True in data and "on" not in data:
        data["on"] = data.pop(True)
    return data


@pytest.fixture(name="production_promotion_raw")
def production_promotion_raw_fixture() -> str:
    """Return the raw production-promotion.yml text."""
    return WORKFLOW_PATH.read_text(encoding="utf-8")


def _environment_name(environment: object) -> str:
    """Return the environment name whether configured as a string or mapping."""
    if isinstance(environment, dict):
        return str(environment.get("name", ""))
    return str(environment)


def _step_references_external_path(step: dict) -> bool:
    """Return whether a workflow step references repository scripts or local actions."""
    step_refs = (str(step.get("run") or ""), str(step.get("uses") or ""))
    return any(marker in step_ref for step_ref in step_refs for marker in EXTERNAL_REFERENCE_MARKERS)


def test_production_promotion_workflow_exists() -> None:
    """H-P1-02 requires a production twin workflow file."""
    assert WORKFLOW_PATH.is_file()


def test_production_promotion_is_manual_dispatch_only(production_promotion_workflow: dict) -> None:
    """Production promotion must be an explicit operator dispatch, not automatic."""
    assert set(production_promotion_workflow["on"]) == {"workflow_dispatch"}
    inputs = production_promotion_workflow["on"]["workflow_dispatch"]["inputs"]
    assert "evidence_file" in inputs
    assert "base_url" in inputs
    assert "tags" in inputs


SECRET_REF_RE = re.compile(r"secrets\s*(?:\.|\[)")


def _require_single_checkout(steps: list[dict], *, job_name: str) -> dict:
    """Return the sole actions/checkout@ step in a job, failing with a clear diagnostic otherwise."""
    matches = [step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert len(matches) == 1, f"Expected exactly 1 actions/checkout@ step in {job_name}, found {len(matches)}"
    return matches[0]


def test_production_promotion_requires_main_before_environment(
    production_promotion_workflow: dict,
) -> None:
    """Environment-gated job must wait for a secret-free main-ref guard with read-only permissions."""
    jobs = production_promotion_workflow["jobs"]
    assert "require-main" in jobs
    require_main = jobs["require-main"]
    assert "environment" not in require_main
    assert SECRET_REF_RE.search(yaml.safe_dump(require_main)) is None
    # Minimal read-only permission is used solely to verify evidence_file on the pinned main checkout.
    assert require_main["permissions"] == {"contents": "read"}
    checkout_step = _require_single_checkout(require_main["steps"], job_name="require-main")
    assert checkout_step.get("with", {}).get("ref") == "${{ github.sha }}"
    needs = jobs["promotion-gate"]["needs"]
    if isinstance(needs, list):
        assert "require-main" in needs
    else:
        assert needs == "require-main"
    assert "refs/heads/main" in WORKFLOW_PATH.read_text(encoding="utf-8")


def test_production_promotion_uses_job_level_permissions(production_promotion_workflow: dict) -> None:
    """Production permissions must be scoped to the job that needs repository contents."""
    assert "permissions" not in production_promotion_workflow
    assert production_promotion_workflow["jobs"]["promotion-gate"]["permissions"] == {"contents": "read"}


def test_production_promotion_targets_production_environments(
    production_promotion_workflow: dict,
) -> None:
    """Job environment must resolve to production or production-manual-gate."""
    env_name = _environment_name(production_promotion_workflow["jobs"]["promotion-gate"]["environment"])
    assert "production-manual-gate" in env_name
    assert "production" in env_name
    assert "staging" not in env_name


def test_production_promotion_binds_readiness_to_environment_secret(
    production_promotion_raw: str,
) -> None:
    """Production readiness must use HOSTED_READINESS_BASE_URL, not an unchecked override."""
    assert 'if [ -z "$HOSTED_READINESS_BASE_URL" ]' in production_promotion_raw
    assert 'BASE_URL_INPUT" != "$HOSTED_READINESS_BASE_URL"' in production_promotion_raw
    assert 'URL="$HOSTED_READINESS_BASE_URL"' in production_promotion_raw
    assert "BASE_URL_INPUT:-$HOSTED_READINESS_BASE_URL" not in production_promotion_raw


def test_production_promotion_enforces_persistence_and_assets_smoke(
    production_promotion_raw: str,
) -> None:
    """Live readiness must use --require-persistence (assets-smoke auto-enabled)."""
    assert "check_hosted_readiness.py" in production_promotion_raw
    assert "--require-persistence" in production_promotion_raw
    assert "--timeout 30" in production_promotion_raw
    assert "checks.assets_smoke.passed" in production_promotion_raw
    assert "assets.total" in production_promotion_raw
    assert '[ "$total" -gt 0 ]' in production_promotion_raw or '"$total" -gt 0' in production_promotion_raw


def test_production_promotion_reuses_evidence_verifier(production_promotion_raw: str) -> None:
    """Reuse the shared evidence verifier; do not invent a production-only copy."""
    assert "verify_staging_promotion.py" in production_promotion_raw
    assert "check_database_authorization.py" in production_promotion_raw


def test_production_promotion_requires_graph_and_coordination_db_secrets(
    production_promotion_raw: str,
) -> None:
    """Authz must not pass when only app/postgres URLs are configured."""
    assert "missing_asset_graph_database_url" in production_promotion_raw
    assert "missing_auth_database_url" in production_promotion_raw
    assert "missing_coordination_database_url" in production_promotion_raw
    assert 'if [ -z "$ASSET_GRAPH_DATABASE_URL" ]' in production_promotion_raw
    assert 'if [ -z "$COORDINATION_DATABASE_URL" ]' in production_promotion_raw
    assert 'if [ -z "${DATABASE_URL}${POSTGRES_URL}" ]' in production_promotion_raw
    assert "no_database_url_configured" not in production_promotion_raw


def test_production_promotion_unsets_empty_untrusted_roles_env(
    production_promotion_raw: str,
) -> None:
    """Empty FARDB_UNTRUSTED_DATABASE_ROLES must not block default role resolution."""
    assert "unset FARDB_UNTRUSTED_DATABASE_ROLES" in production_promotion_raw
    assert 'if [ -z "$FARDB_UNTRUSTED_DATABASE_ROLES" ]' in production_promotion_raw


def test_production_promotion_limits_external_script_steps(
    production_promotion_workflow: dict,
) -> None:
    """Branch coherence: every script reference in promotion-gate must be in the exact 3-script allowlist."""
    promo_steps = production_promotion_workflow["jobs"]["promotion-gate"]["steps"]
    checkout_step = _require_single_checkout(promo_steps, job_name="promotion-gate")
    assert checkout_step.get("with", {}).get("ref") == "${{ needs.require-main.outputs.promotion_controller_sha }}"
    external_steps = [step for step in promo_steps if _step_references_external_path(step)]
    assert len(external_steps) == 3

    expected_scripts = {
        "scripts/verify_staging_promotion.py",
        "scripts/check_database_authorization.py",
        "scripts/check_hosted_readiness.py",
    }
    found_scripts: set[str] = set()
    for step in external_steps:
        run_cmd = str(step.get("run") or "")
        uses_ref = str(step.get("uses") or "")
        assert ".github/" not in run_cmd
        assert ".github/" not in uses_ref
        step_scripts = re.findall(r"scripts/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+", run_cmd)
        assert step_scripts, f"External step {step.get('name')!r} has no recognizable scripts/* path"
        for script_path in step_scripts:
            assert script_path in expected_scripts, f"Unapproved script invoked in promotion-gate: {script_path}"
            found_scripts.add(script_path)
    assert found_scripts == expected_scripts


def test_production_promotion_uploads_production_artifacts(
    production_promotion_workflow: dict,
) -> None:
    """Artifact bundle must be named for production, not staging."""
    upload_steps = [
        step
        for step in production_promotion_workflow["jobs"]["promotion-gate"]["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert len(upload_steps) == 1
    assert upload_steps[0]["with"]["name"] == "production-readiness"


def test_production_promotion_placeholder_rejects_empty_artifacts(
    production_promotion_raw: str,
) -> None:
    """Empty readiness/authz files must be replaced with skipped placeholders."""
    assert "[ ! -s readiness-output.json ]" in production_promotion_raw
    assert "[ ! -s db-authz-output.json ]" in production_promotion_raw
