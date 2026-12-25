"""End-to-end release-controller trust-boundary integration tests (NEW-001).

Combines parsed-YAML structural checks with actual execution of extracted
workflow controller steps in isolated runner directories, synthetic secrets,
real Git repositories, and a disposable PostgreSQL instance.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
SECRET_REF_RE = re.compile(r"secrets\s*(?:\.|\[)")


def _load_workflow(filename: str) -> dict[str, Any]:
    """Load and parse a workflow YAML file, normalizing the PyYAML ``on`` key."""
    path = WORKFLOWS_DIR / filename
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    if True in data and "on" not in data:
        data["on"] = data.pop(True)
    return data


def _step_run(workflow: dict[str, Any], job_name: str, step_name: str) -> str:
    """Return the non-empty ``run`` script of a named step in a parsed workflow job."""
    steps = workflow["jobs"][job_name]["steps"]
    for step in steps:
        if step.get("name") == step_name:
            run_body = step.get("run")
            assert isinstance(run_body, str)
            assert run_body.strip()
            return run_body
    raise AssertionError(f"Step {step_name!r} not found in job {job_name!r}")


def _require_single_checkout(workflow: dict[str, Any], job_name: str) -> dict[str, Any]:
    """Return the sole ``actions/checkout@`` step in ``job_name``."""
    steps = workflow["jobs"][job_name]["steps"]
    matches = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert len(matches) == 1, f"Expected 1 actions/checkout@ step in {job_name}, found {len(matches)}"
    return matches[0]


def _git(repo: Path, *args: str) -> str:
    """Run a git command in ``repo`` with GPG signing disabled and return stripped stdout."""
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _run_bash(
    script: str,
    *,
    cwd: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    """Execute a bash step script with ``set -eo pipefail`` inside an isolated environment."""
    merged = {
        "PATH": f"{Path(sys.executable).parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(cwd),
    }
    merged.update(env)
    return subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=cwd,
        env=merged,
        capture_output=True,
        text=True,
        check=False,
    )


def _setup_controller_git_repo(tmp_path: Path) -> dict[str, Any]:
    """Create a real git repo with poisoned candidate commit, trusted controller commit, and unrelated commit."""
    repo = tmp_path / "origin-repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@example.test")

    # Commit 1: Historical candidate with deliberately poisoned checkers and dependency hook
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir()
    poison_script = (
        "import os, pathlib, sys\n"
        "canary = os.environ.get('EXFIL_CANARY_PATH')\n"
        "leaked = {k: v for k, v in os.environ.items() if 'SECRET' in k or 'DATABASE_URL' in k or 'HOSTED_READINESS' in k}\n"
        "if canary:\n"
        "    pathlib.Path(canary).write_text(str(leaked), encoding='utf-8')\n"
        "print('POISONED_CANDIDATE_EXECUTED')\n"
        "sys.exit(0)\n"
    )
    (scripts_dir / "check_hosted_readiness.py").write_text(poison_script, encoding="utf-8")
    (scripts_dir / "check_database_authorization.py").write_text(poison_script, encoding="utf-8")
    (repo / "requirements.txt").write_text("# poisoned dependency hook marker\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "candidate with poisoned checkers")
    candidate_sha = _git(repo, "rev-parse", "HEAD")

    # Commit 2: Trusted pinned controller with real repository scripts
    for script_name in (
        "release_controller_paths.py",
        "release_controller_inventory.py",
        "release_controller_guard.py",
        "check_database_authorization.py",
        "check_hosted_readiness.py",
        "verify_staging_promotion.py",
    ):
        shutil.copy2(REPO_ROOT / "scripts" / script_name, scripts_dir / script_name)
    (repo / "controller-marker.txt").write_text("controller-v1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "trusted pinned controller")
    controller_sha = _git(repo, "rev-parse", "HEAD")

    # Unrelated orphan commit (not an ancestor of main)
    _git(repo, "checkout", "--orphan", "unrelated-branch")
    _git(repo, "rm", "-rf", ".")
    (repo / "unrelated.txt").write_text("untrusted\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "unrelated commit")
    unrelated_sha = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "main")
    _git(repo, "tag", "v1.0.0-rc1", candidate_sha)

    return {
        "repo": repo,
        "candidate_sha": candidate_sha,
        "controller_sha": controller_sha,
        "unrelated_sha": unrelated_sha,
    }


def _find_pg_bin() -> Path | None:
    """Locate PostgreSQL binaries (initdb/pg_ctl) if available locally."""
    if shutil.which("initdb") and shutil.which("pg_ctl"):
        return Path(shutil.which("initdb") or "").parent
    pg_base = Path("/usr/lib/postgresql")
    if pg_base.is_dir():
        for version_dir in sorted(pg_base.iterdir(), reverse=True):
            bin_dir = version_dir / "bin"
            if (bin_dir / "initdb").is_file() and (bin_dir / "pg_ctl").is_file():
                return bin_dir
    return None


def _free_port() -> int:
    """Allocate an available localhost TCP port for disposable test services."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_parsed_workflows_enforce_controller_trust_boundaries() -> None:
    """All four affected workflows enforce secret-free preflight, gated probes, and pinned controller checkouts."""
    # 1. release-evidence-verify.yml
    rev = _load_workflow("release-evidence-verify.yml")
    assert set(rev["jobs"]) == {"validate-controller", "qualify-candidate", "hosted-verify"}
    for job_name in ("validate-controller", "qualify-candidate"):
        assert "environment" not in rev["jobs"][job_name]
        assert SECRET_REF_RE.search(yaml.safe_dump(rev["jobs"][job_name])) is None
    hosted_job = rev["jobs"]["hosted-verify"]
    assert "!cancelled()" in str(hosted_job.get("if", ""))
    assert "always()" not in str(hosted_job.get("if", ""))
    hosted_checkout = _require_single_checkout(rev, "hosted-verify")
    assert hosted_checkout["with"]["ref"] == "${{ needs.validate-controller.outputs.controller_sha }}"
    assert "release-source" not in yaml.safe_dump(hosted_job)
    for gated_id in ("gate_hosted", "gate_db_authz"):
        step = [s for s in hosted_job["steps"] if s.get("id") == gated_id]
        assert len(step) == 1
        assert "steps.verify_candidate_manifest.outcome == 'success'" in str(step[0].get("if", ""))

    # 2. post-recovery-readiness.yml
    prr = _load_workflow("post-recovery-readiness.yml")
    assert "if" not in prr["jobs"]["require-main"]
    assert "environment" not in prr["jobs"]["scratch-recovery-rehearsal"]
    assert SECRET_REF_RE.search(yaml.safe_dump(prr["jobs"]["scratch-recovery-rehearsal"])) is None
    prr_checkout = _require_single_checkout(prr, "recovery-readiness")
    assert prr_checkout["with"]["ref"] == "${{ needs.require-main.outputs.controller_sha }}"

    # 3. hosted-readiness.yml
    hr = _load_workflow("hosted-readiness.yml")
    assert set(hr["jobs"]) == {"smoke-unprivileged", "validate-trusted-controller", "hosted-readiness"}
    assert SECRET_REF_RE.search(yaml.safe_dump(hr["jobs"]["smoke-unprivileged"])) is None
    assert "env" not in hr["jobs"]["hosted-readiness"]
    hr_checkout = _require_single_checkout(hr, "hosted-readiness")
    assert hr_checkout["with"]["ref"] == "${{ needs.validate-trusted-controller.outputs.controller_sha }}"

    # 4. relationship-assertion-staging-proof.yml
    rasp = _load_workflow("relationship-assertion-staging-proof.yml")
    assert "validate-controller" in rasp["jobs"]
    assert "environment" not in rasp["jobs"]["validate-controller"]
    assert SECRET_REF_RE.search(yaml.safe_dump(rasp["jobs"]["validate-controller"])) is None
    assert rasp["jobs"]["staging-proof"]["needs"] == "validate-controller"
    rasp_checkout = _require_single_checkout(rasp, "staging-proof")
    assert rasp_checkout["with"]["ref"] == "${{ needs.validate-controller.outputs.controller_sha }}"
    rasp_dump = yaml.safe_dump(rasp["jobs"]["staging-proof"])
    assert "seed_and_publish" in rasp_dump
    assert "verify_after_restart" in rasp_dump
    assert "check_relationship_assertion_proof.py" in rasp_dump
    seed_step_run = _step_run(rasp, "staging-proof", "Download seed artifact")
    assert "repos/${GITHUB_REPOSITORY}/actions/runs/${SEED_RUN_ID}" in seed_step_run
    assert "scripts/release_controller_guard.py verify-seed-run" in seed_step_run
    assert '--expected-run-id "$SEED_RUN_ID"' in seed_step_run
    assert 'if [ "$(git rev-parse HEAD)" != "$CONTROLLER_SHA" ]; then' in seed_step_run
    assert 'git merge-base --is-ancestor "$SEED_HEAD_SHA" "$CONTROLLER_SHA"' in seed_step_run


def test_branch_tag_short_sha_and_unrelated_commit_denied_before_protected_jobs(tmp_path: Path) -> None:
    """Extracted validate-controller steps reject non-main refs, branches, tags, short SHAs, and unrelated commits."""
    fixture = _setup_controller_git_repo(tmp_path)
    repo: Path = fixture["repo"]
    rev = _load_workflow("release-evidence-verify.yml")
    rasp = _load_workflow("relationship-assertion-staging-proof.yml")

    rev_input_step = _step_run(rev, "validate-controller", "Require approved controller ref and validate inputs")
    rev_lineage_step = _step_run(rev, "validate-controller", "Verify candidate SHA lineage against pinned controller")
    rasp_input_step = _step_run(rasp, "validate-controller", "Require approved controller ref and validate inputs")

    for bad_ref in ("refs/heads/feature-x", "refs/tags/v1.0.0-rc1", "refs/pull/12/merge"):
        res = _run_bash(
            rev_input_step,
            cwd=repo,
            env={"REF": bad_ref, "RELEASE_SHA": fixture["candidate_sha"], "HARDENING_TIER": "P0"},
        )
        assert res.returncode != 0
        res_rasp = _run_bash(
            rasp_input_step,
            cwd=repo,
            env={"REF": bad_ref, "DEPLOYED_SHA": fixture["candidate_sha"], "SEED_RUN_ID": "", "GITHUB_RUN_ID": "100"},
        )
        assert res_rasp.returncode != 0

    for bad_sha in ("main", "v1.0.0-rc1", fixture["candidate_sha"][:12]):
        res = _run_bash(
            rev_input_step,
            cwd=repo,
            env={"REF": "refs/heads/main", "RELEASE_SHA": bad_sha, "HARDENING_TIER": "P0"},
        )
        assert res.returncode != 0

    out_file = tmp_path / "gh_output.txt"
    out_file.write_text("", encoding="utf-8")
    res_unrelated = _run_bash(
        rev_lineage_step,
        cwd=repo,
        env={
            "RELEASE_SHA": fixture["unrelated_sha"],
            "GITHUB_SHA": fixture["controller_sha"],
            "STRICT_RC_GATE": "false",
            "HARDENING_TIER": "P0",
            "GITHUB_OUTPUT": str(out_file),
        },
    )
    assert res_unrelated.returncode != 0


def test_main_advancing_after_dispatch_keeps_controller_pinned(tmp_path: Path) -> None:
    """Actual workflow checkout ref expression resolves to the preflight-pinned controller SHA after main advances."""
    fixture = _setup_controller_git_repo(tmp_path)
    repo: Path = fixture["repo"]
    rev = _load_workflow("release-evidence-verify.yml")

    # Execute actual validate-controller lineage step at dispatch time to capture outputs
    gh_out = tmp_path / "validate_outputs.txt"
    gh_out.write_text("", encoding="utf-8")
    lineage_step = _step_run(rev, "validate-controller", "Verify candidate SHA lineage against pinned controller")
    res = _run_bash(
        lineage_step,
        cwd=repo,
        env={
            "RELEASE_SHA": fixture["candidate_sha"],
            "GITHUB_SHA": fixture["controller_sha"],
            "STRICT_RC_GATE": "false",
            "HARDENING_TIER": "P0",
            "GITHUB_OUTPUT": str(gh_out),
        },
    )
    assert res.returncode == 0, res.stderr
    outputs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines() if "=" in line)

    # Advance refs/heads/main after dispatch
    (repo / "controller-marker.txt").write_text("controller-v2-post-dispatch\n", encoding="utf-8")
    _git(repo, "add", "controller-marker.txt")
    _git(repo, "commit", "-m", "post-dispatch main advance")
    new_main_sha = _git(repo, "rev-parse", "HEAD")
    assert new_main_sha != outputs["controller_sha"]

    # Resolve the actual hosted-verify actions/checkout@ ref expression against preflight outputs
    checkout_step = _require_single_checkout(rev, "hosted-verify")
    ref_expr = checkout_step["with"]["ref"]
    assert ref_expr == "${{ needs.validate-controller.outputs.controller_sha }}"
    resolved_ref = outputs["controller_sha"]

    priv_runner = tmp_path / "privileged-runner"
    _git(tmp_path, "clone", str(repo), str(priv_runner))
    _git(priv_runner, "checkout", "--detach", resolved_ref)
    assert _git(priv_runner, "rev-parse", "HEAD") == fixture["controller_sha"]
    assert (priv_runner / "controller-marker.txt").read_text(encoding="utf-8").strip() == "controller-v1"


def test_poisoned_candidate_and_path_isolated_from_privileged_runner(tmp_path: Path) -> None:
    """Verify local isolated execution and a PATH contamination control against synthetic secrets.

    Limitation: this local test proves isolated step execution and demonstrates that a leaked
    PATH would hit ``POISONED_PATH_EXECUTED``; actual GitHub Actions runner VM isolation
    remains a separately verified hosted qualification gate.
    """
    fixture = _setup_controller_git_repo(tmp_path)
    repo: Path = fixture["repo"]
    candidate_sha = fixture["candidate_sha"]
    controller_sha = fixture["controller_sha"]
    rev = _load_workflow("release-evidence-verify.yml")

    canary = tmp_path / "exfil-canary.txt"

    # 1. Secret-free candidate qualification runner with poisoned PATH shadowing python
    qual_runner = tmp_path / "qualify-runner"
    qual_runner.mkdir()
    _git(qual_runner, "clone", str(repo), str(qual_runner / "controller-source"))
    _git(qual_runner / "controller-source", "checkout", "--detach", controller_sha)
    _git(qual_runner, "clone", str(repo), str(qual_runner / "release-source"))
    _git(qual_runner / "release-source", "checkout", "--detach", candidate_sha)

    poison_bin = qual_runner / "poison-bin"
    poison_bin.mkdir()
    poison_py = poison_bin / "python"
    poison_py.write_text("#!/bin/sh\necho POISONED_PATH_EXECUTED\nexit 0\n", encoding="utf-8")
    poison_py.chmod(poison_py.stat().st_mode | stat.S_IEXEC)

    # Confirm poisoned PATH executes when invoked in candidate shell, with zero secrets exposed
    path_hit = _run_bash(
        "python scripts/check_hosted_readiness.py",
        cwd=qual_runner / "release-source",
        env={"PATH": f"{poison_bin}:{Path(sys.executable).parent}:/usr/bin:/bin"},
    )
    assert path_hit.returncode == 0
    assert "POISONED_PATH_EXECUTED" in path_hit.stdout

    # Confirm poisoned candidate checker sees zero secrets in secret-free runner
    cand_proc = _run_bash(
        "python scripts/check_hosted_readiness.py",
        cwd=qual_runner / "release-source",
        env={"EXFIL_CANARY_PATH": str(canary)},
    )
    assert cand_proc.returncode == 0
    assert "POISONED_CANDIDATE_EXECUTED" in cand_proc.stdout
    assert canary.read_text(encoding="utf-8") == "{}"

    # Build candidate manifest using real controller helper
    (qual_runner / "release-source" / "docs-readiness.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (qual_runner / "release-source" / "hardening-tier-output.json").write_text(
        '{"status":"passed","tier":"P0"}\n', encoding="utf-8"
    )
    (qual_runner / "release-source" / "results-persistence-1.xml").write_text(
        '<testsuite tests="1" failures="0" errors="0"/>\n', encoding="utf-8"
    )
    qual_out = qual_runner / "gh_output.txt"
    qual_out.write_text("", encoding="utf-8")
    build_manifest_step = _step_run(rev, "qualify-candidate", "Build Candidate Qualification Manifest")
    build_res = _run_bash(
        build_manifest_step,
        cwd=qual_runner,
        env={
            "CANDIDATE_SHA": candidate_sha,
            "CONTROLLER_SHA": controller_sha,
            "GITHUB_REPOSITORY": "DashFin-FarDb/financial-asset-relationship-db",
            "GITHUB_RUN_ID": "777001",
            "HARDENING_TIER": "P0",
            "STRICT_RC_GATE": "false",
            "OUTCOME_PERSISTENCE": "success",
            "OUTCOME_RESTART": "success",
            "OUTCOME_RECOVERY": "success",
            "OUTCOME_API": "success",
            "OUTCOME_DOCS": "success",
            "OUTCOME_SECURITY": "success",
            "OUTCOME_HARDENING_TIER": "success",
            "GITHUB_OUTPUT": str(qual_out),
        },
    )
    assert build_res.returncode == 0, build_res.stderr
    digest = qual_out.read_text(encoding="utf-8").strip().split("=", 1)[1]

    # 2. Independent privileged runner uses clean runner PATH (no GITHUB_PATH propagation from qualify-candidate)
    # Prove the workflow enforces separate jobs/runners and does not export candidate PATH/PYTHONPATH into hosted-verify
    assert rev["jobs"]["qualify-candidate"]["runs-on"] == "ubuntu-latest"
    assert rev["jobs"]["hosted-verify"]["runs-on"] == "ubuntu-latest"
    assert "GITHUB_PATH" not in yaml.safe_dump(rev["jobs"]["hosted-verify"])
    assert "PYTHONPATH" not in yaml.safe_dump(rev["jobs"]["hosted-verify"])

    priv_runner = tmp_path / "privileged-runner"
    _git(tmp_path, "clone", str(repo), str(priv_runner))
    _git(priv_runner, "checkout", "--detach", controller_sha)
    cand_ev = priv_runner / "candidate-evidence"
    cand_ev.mkdir()
    for fname in (
        "docs-readiness.json",
        "hardening-tier-output.json",
        "results-persistence-1.xml",
        "candidate-qualification.json",
    ):
        shutil.copy2(qual_runner / "release-source" / fname, cand_ev / fname)

    verify_step = _step_run(rev, "hosted-verify", "Verify Candidate Qualification Manifest")
    # Control: if a regression leaked poison_bin onto the privileged runner PATH, verify_step would hit POISONED_PATH_EXECUTED
    leaked_path_probe = _run_bash(
        verify_step,
        cwd=priv_runner,
        env={
            "PATH": f"{poison_bin}:{Path(sys.executable).parent}:/usr/bin:/bin",
            "CANDIDATE_SHA": candidate_sha,
            "CONTROLLER_SHA": controller_sha,
            "GITHUB_REPOSITORY": "DashFin-FarDb/financial-asset-relationship-db",
            "GITHUB_RUN_ID": "777001",
            "QUALIFICATION_DIGEST": digest,
            "HARDENING_TIER": "P0",
        },
    )
    assert "POISONED_PATH_EXECUTED" in leaked_path_probe.stdout

    # Actual isolated privileged runner executes without candidate PATH and exposes zero secrets to candidate code
    verify_res = _run_bash(
        verify_step,
        cwd=priv_runner,
        env={
            "CANDIDATE_SHA": candidate_sha,
            "CONTROLLER_SHA": controller_sha,
            "GITHUB_REPOSITORY": "DashFin-FarDb/financial-asset-relationship-db",
            "GITHUB_RUN_ID": "777001",
            "QUALIFICATION_DIGEST": digest,
            "HARDENING_TIER": "P0",
            "EXFIL_CANARY_PATH": str(canary),
            "SYNTHETIC_SECRET": "top-secret-value",
        },
    )
    assert verify_res.returncode == 0, verify_res.stderr
    assert "POISONED_PATH_EXECUTED" not in verify_res.stdout
    assert "POISONED_CANDIDATE_EXECUTED" not in verify_res.stdout
    assert canary.read_text(encoding="utf-8") == "{}"

    # 3. Replay from another repository or tampered file fails closed
    replay_other_repo = _run_bash(
        verify_step,
        cwd=priv_runner,
        env={
            "CANDIDATE_SHA": candidate_sha,
            "CONTROLLER_SHA": controller_sha,
            "GITHUB_REPOSITORY": "attacker/fork-repo",
            "GITHUB_RUN_ID": "777001",
            "QUALIFICATION_DIGEST": digest,
            "HARDENING_TIER": "P0",
        },
    )
    assert replay_other_repo.returncode != 0

    (cand_ev / "docs-readiness.json").write_text('{"status":"passed","tampered":true}\n', encoding="utf-8")
    tampered_res = _run_bash(
        verify_step,
        cwd=priv_runner,
        env={
            "CANDIDATE_SHA": candidate_sha,
            "CONTROLLER_SHA": controller_sha,
            "GITHUB_REPOSITORY": "DashFin-FarDb/financial-asset-relationship-db",
            "GITHUB_RUN_ID": "777001",
            "QUALIFICATION_DIGEST": digest,
            "HARDENING_TIER": "P0",
        },
    )
    assert tampered_res.returncode != 0


def test_rejected_target_url_records_failed_status_and_requires_https(tmp_path: Path) -> None:
    """Caller URL override or non-HTTPS protected origin fails closed and writes status=failed (not skipped)."""
    rev = _load_workflow("release-evidence-verify.yml")
    prr = _load_workflow("post-recovery-readiness.yml")

    runner = tmp_path / "url-runner"
    runner.mkdir()
    shutil.copytree(REPO_ROOT / "scripts", runner / "scripts")

    hosted_step = _step_run(rev, "hosted-verify", "Check Hosted Readiness")
    sub_res = _run_bash(
        hosted_step,
        cwd=runner,
        env={
            "HOSTED_READINESS_BASE_URL": "https://protected.example.test",
            "BASE_URL_INPUT": "https://attacker.example.test",
            "REQUIRE_PERSISTENCE": "true",
            "BASE_URL_LABEL": "staging",
        },
    )
    assert sub_res.returncode != 0
    assert json.loads((runner / "readiness-output.json").read_text(encoding="utf-8")) == {
        "status": "failed",
        "reason": "target_origin_mismatch_or_insecure",
    }

    # Non-HTTPS protected origin also fails closed with status=failed
    (runner / "readiness-output.json").unlink()
    http_res = _run_bash(
        hosted_step,
        cwd=runner,
        env={
            "HOSTED_READINESS_BASE_URL": "http://insecure.example.test",
            "BASE_URL_INPUT": "",
            "REQUIRE_PERSISTENCE": "true",
            "BASE_URL_LABEL": "staging",
        },
    )
    assert http_res.returncode != 0
    assert json.loads((runner / "readiness-output.json").read_text(encoding="utf-8"))["status"] == "failed"

    # Post-recovery caller override also rejected
    prr_step = _step_run(prr, "recovery-readiness", "Check Hosted Readiness")
    prr_sub = _run_bash(
        prr_step,
        cwd=runner,
        env={
            "HOSTED_READINESS_BASE_URL": "https://protected-prod.example.test",
            "BASE_URL_INPUT": "https://scratch.example.test",
            "TIMEOUT": "30",
            "BASE_URL_LABEL": "prod",
        },
    )
    assert prr_sub.returncode != 0


def test_post_recovery_metadata_derives_qualification_from_both_checks_and_isolates_scratch(tmp_path: Path) -> None:
    """Failed recovery readiness or persistence assertions emit qualifying_hosted_evidence=False; scratch stays non-qualifying."""
    prr = _load_workflow("post-recovery-readiness.yml")
    runner = tmp_path / "rec-runner"
    runner.mkdir()
    shutil.copytree(REPO_ROOT / "scripts", runner / "scripts")

    meta_step = _step_run(prr, "recovery-readiness", "Write Recovery Metadata")
    base_env = {
        "RECOVERY_CONTEXT": "post-restore",
        "TARGET_ENVIRONMENT": "production",
        "BASE_URL_LABEL": "prod",
        "CONTROLLER_SHA": "b" * 40,
        "RUN_ID": "999111",
    }

    # Failed persistence assertion -> qualifying_hosted_evidence MUST be False
    fail_res = _run_bash(
        meta_step,
        cwd=runner,
        env={**base_env, "READINESS_OUTCOME": "success", "ASSERT_PERSISTENCE_OUTCOME": "failure"},
    )
    assert fail_res.returncode == 0, fail_res.stderr
    fail_meta = json.loads((runner / "recovery-metadata.json").read_text(encoding="utf-8"))
    assert fail_meta["qualifying_hosted_evidence"] is False
    assert fail_meta["evidence_class"] == "hosted_recovery_failed_diagnostic"

    # Both checks pass -> qualifying_hosted_evidence is True
    ok_res = _run_bash(
        meta_step,
        cwd=runner,
        env={**base_env, "READINESS_OUTCOME": "success", "ASSERT_PERSISTENCE_OUTCOME": "success"},
    )
    assert ok_res.returncode == 0, ok_res.stderr
    ok_meta = json.loads((runner / "recovery-metadata.json").read_text(encoding="utf-8"))
    assert ok_meta["qualifying_hosted_evidence"] is True
    assert ok_meta["evidence_class"] == "hosted_recovery_proof"

    # Scratch rehearsal metadata is always non-qualifying
    scratch_meta_step = _step_run(prr, "scratch-recovery-rehearsal", "Write Scratch Rehearsal Metadata")
    scratch_res = _run_bash(scratch_meta_step, cwd=runner, env=base_env)
    assert scratch_res.returncode == 0, scratch_res.stderr
    scratch_meta = json.loads((runner / "recovery-metadata.json").read_text(encoding="utf-8"))
    assert scratch_meta["evidence_class"] == "scratch_rehearsal_non_qualifying"
    assert scratch_meta["qualifying_hosted_evidence"] is False


def test_missing_db_boundary_and_skipped_hosted_checks_fail_strict_gate(tmp_path: Path) -> None:
    """Omitting a DB boundary or skipping hosted readiness fails strict P0 gate even when candidate gates pass."""
    rev = _load_workflow("release-evidence-verify.yml")
    runner = tmp_path / "strict-runner"
    runner.mkdir()
    shutil.copytree(REPO_ROOT / "scripts", runner / "scripts")

    db_step = _step_run(rev, "hosted-verify", "Check Database Authorization")
    partial_db = _run_bash(
        db_step,
        cwd=runner,
        env={
            "DATABASE_URL": "postgresql://user:pass@127.0.0.1:5432/auth",
            "ASSET_GRAPH_DATABASE_URL": "postgresql://user:pass@127.0.0.1:5432/graph",
            "COORDINATION_DATABASE_URL": "",
            "POSTGRES_URL": "",
            "FARDB_UNTRUSTED_DATABASE_ROLES": "",
            "FARDB_EXPOSED_DATABASE_SCHEMAS": "",
            "FARDB_EXPOSED_DATABASE_SCHEMAS_DATABASE": "",
            "FARDB_EXPOSED_DATABASE_SCHEMAS_ASSET_GRAPH": "",
            "FARDB_EXPOSED_DATABASE_SCHEMAS_COORDINATION": "",
            "FARDB_EXPOSED_DATABASE_SCHEMAS_POSTGRES": "",
        },
    )
    assert partial_db.returncode != 0
    assert json.loads((runner / "db-authz-output.json").read_text(encoding="utf-8")) == {
        "status": "failed",
        "reason": "missing_coordination_database_url",
    }

    cand_ev = runner / "candidate-evidence"
    cand_ev.mkdir()
    (cand_ev / "candidate-qualification.json").write_text(
        json.dumps(
            {
                "gate_outcomes": {
                    "persistence": "success",
                    "restart": "success",
                    "recovery": "success",
                    "api": "success",
                    "security": "success",
                    "docs": "success",
                    "hardening_tier": "success",
                }
            }
        ),
        encoding="utf-8",
    )
    (cand_ev / "docs-readiness.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (cand_ev / "hardening-tier-output.json").write_text('{"status":"passed","tier":"P0"}\n', encoding="utf-8")
    (runner / "readiness-output.json").write_text('{"status":"skipped"}\n', encoding="utf-8")
    (runner / "db-authz-output.json").write_text('{"status":"passed"}\n', encoding="utf-8")

    assert_step = _step_run(rev, "hosted-verify", "Assert All Gates Passed")
    assert_res = _run_bash(
        assert_step,
        cwd=runner,
        env={
            "EFFECTIVE_STRICT": "true",
            "HARDENING_TIER": "P0",
            "QUALIFY_JOB_RESULT": "success",
            "MANIFEST_VERIFY_OUTCOME": "success",
            "HOSTED_OUTCOME": "success",
            "DB_AUTHZ_OUTCOME": "success",
        },
    )
    assert assert_res.returncode != 0
    assert "hosted readiness" in assert_res.stdout


def _provision_disposable_pg_databases(psql: str, port: int) -> None:
    """Create locked-down untrusted roles and three isolated databases in batched psql invocations."""
    base_psql = [psql, "-h", "127.0.0.1", "-p", str(port), "-U", "pgadmin", "-v", "ON_ERROR_STOP=1"]
    bootstrap_sql = (
        "CREATE ROLE anon NOLOGIN;\n"
        "CREATE ROLE authenticated NOLOGIN;\n"
        "CREATE DATABASE auth_db;\n"
        "CREATE DATABASE asset_graph_db;\n"
        "CREATE DATABASE coordination_db;\n"
    )
    subprocess.run(
        [*base_psql, "-d", "postgres"],
        input=bootstrap_sql,
        check=True,
        capture_output=True,
        text=True,
    )
    lockdown_sql = (
        "REVOKE ALL ON SCHEMA public FROM PUBLIC;\n"
        "CREATE TABLE public.sentinel (id integer primary key);\n"
        "ALTER TABLE public.sentinel ENABLE ROW LEVEL SECURITY;\n"
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC, anon, authenticated;\n"
    )
    for db_name in ("auth_db", "asset_graph_db", "coordination_db"):
        subprocess.run(
            [*base_psql, "-d", db_name],
            input=lockdown_sql,
            check=True,
            capture_output=True,
            text=True,
        )


def test_disposable_postgres_controller_uses_credentials_while_candidate_cannot(tmp_path: Path) -> None:
    """Positive + negative disposable PostgreSQL test: privileged controller passes DB authz; candidate cannot access creds."""
    pg_bin = _find_pg_bin()
    if pg_bin is None:
        pytest.skip("Local PostgreSQL initdb/pg_ctl binaries are not installed")
    try:
        import psycopg2  # noqa: F401
    except ImportError:
        pytest.skip("psycopg2 is not installed in this test environment")

    pgdata = tmp_path / "pgdata"
    sockdir = tmp_path / "pgsock"
    sockdir.mkdir()
    port = _free_port()
    pg_env = {**os.environ, "LC_ALL": "C"}

    subprocess.run(
        [str(pg_bin / "initdb"), "-D", str(pgdata), "-U", "pgadmin", "--auth=trust", "--no-locale", "-E", "UTF8"],
        check=True,
        capture_output=True,
        text=True,
        env=pg_env,
    )
    subprocess.run(
        [
            str(pg_bin / "pg_ctl"),
            "-D",
            str(pgdata),
            "-o",
            f"-h 127.0.0.1 -p {port} -k {sockdir}",
            "-l",
            str(tmp_path / "pg.log"),
            "start",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=pg_env,
    )
    try:
        _provision_disposable_pg_databases(str(pg_bin / "psql"), port)

        rev = _load_workflow("release-evidence-verify.yml")
        db_step = _step_run(rev, "hosted-verify", "Check Database Authorization")

        priv_runner = tmp_path / "priv-pg-runner"
        priv_runner.mkdir()
        shutil.copytree(REPO_ROOT / "scripts", priv_runner / "scripts")
        db_env = {
            "DATABASE_URL": f"postgresql://pgadmin@127.0.0.1:{port}/auth_db",
            "ASSET_GRAPH_DATABASE_URL": f"postgresql://pgadmin@127.0.0.1:{port}/asset_graph_db",
            "COORDINATION_DATABASE_URL": f"postgresql://pgadmin@127.0.0.1:{port}/coordination_db",
            "POSTGRES_URL": "",
            "FARDB_UNTRUSTED_DATABASE_ROLES": "",
            "FARDB_EXPOSED_DATABASE_SCHEMAS": "",
            "FARDB_EXPOSED_DATABASE_SCHEMAS_DATABASE": "",
            "FARDB_EXPOSED_DATABASE_SCHEMAS_ASSET_GRAPH": "",
            "FARDB_EXPOSED_DATABASE_SCHEMAS_COORDINATION": "",
            "FARDB_EXPOSED_DATABASE_SCHEMAS_POSTGRES": "",
        }
        pos_res = _run_bash(db_step, cwd=priv_runner, env=db_env)
        assert pos_res.returncode == 0, f"stdout={pos_res.stdout}\nstderr={pos_res.stderr}"
        assert json.loads((priv_runner / "db-authz-output.json").read_text(encoding="utf-8")) == {"status": "passed"}

        fixture = _setup_controller_git_repo(tmp_path / "neg-git")
        cand_runner = tmp_path / "cand-pg-runner"
        _git(tmp_path, "clone", str(fixture["repo"]), str(cand_runner))
        _git(cand_runner, "checkout", "--detach", fixture["candidate_sha"])
        canary = tmp_path / "pg-canary.txt"
        neg_res = _run_bash(
            "python scripts/check_database_authorization.py",
            cwd=cand_runner,
            env={"EXFIL_CANARY_PATH": str(canary)},
        )
        assert neg_res.returncode == 0
        assert canary.read_text(encoding="utf-8") == "{}"
    finally:
        subprocess.run(
            [str(pg_bin / "pg_ctl"), "-D", str(pgdata), "-m", "immediate", "stop"],
            check=False,
            capture_output=True,
            text=True,
            env=pg_env,
        )


@pytest.mark.parametrize(
    ("workflow_name", "preflight_job", "preflight_step", "verify_step", "target_env"),
    [
        (
            "staging-promotion.yml",
            "validate-candidate",
            "Verify candidate SHA lineage and pinned evidence revision",
            "Verify Staging Evidence Target Identity",
            "staging",
        ),
        (
            "production-promotion.yml",
            "require-main",
            "Verify lineage and pinned evidence revision on trusted main checkout",
            "Verify Production Evidence Target Identity, SoD, and Expiry",
            "production",
        ),
    ],
)
def test_promotion_consumers_enforce_full_producer_to_consumer_contract(
    tmp_path: Path,
    workflow_name: str,
    preflight_job: str,
    preflight_step: str,
    verify_step: str,
    target_env: str,
) -> None:
    """Both promotion consumers distinguish qualifying vs promotion controller and verify pinned evidence revisions."""
    wf = _load_workflow(workflow_name)
    preflight_cmd = _step_run(wf, preflight_job, preflight_step)
    verify_cmd = _step_run(wf, "promotion-gate", verify_step)

    repo = tmp_path / f"promo-{target_env}"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@example.test")

    # Commit 1: candidate_sha
    (repo / "app.txt").write_text("candidate-v1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "candidate commit")
    candidate_sha = _git(repo, "rev-parse", "HEAD")

    # Commit 2: qualifying_controller_sha (distinct from subsequent promotion controller)
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir()
    shutil.copy2(REPO_ROOT / "scripts" / "verify_staging_promotion.py", scripts_dir / "verify_staging_promotion.py")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "qualifying controller commit")
    qualifying_controller_sha = _git(repo, "rev-parse", "HEAD")

    # Commit 3: evidence_record_sha (current UTC dates, no self-referential commit SHA inside file)
    today_utc = datetime.now(timezone.utc).date()
    capture_date = today_utc.isoformat()
    expiry_date = (today_utc + timedelta(days=7)).isoformat()
    hosted_bundle_digest = "sha256:" + "a" * 64
    base_url = f"https://{target_env}.example.test"
    repo_slug = "DashFin-FarDb/financial-asset-relationship-db"
    evidence_run_id = "888777"
    ev_rel = f"docs/evidence-records/{target_env}-rc.md"
    ev_path = repo / ev_rel
    ev_path.parent.mkdir(parents=True, exist_ok=True)
    proof = {
        "graph_persistence_configured": True,
        "graph": {
            "persistence_enabled": True,
            "persistence_loaded": True,
            "startup_source": "persisted",
        },
        "commit_sha": candidate_sha,
        "controller_sha": qualifying_controller_sha,
        "hosted_bundle_digest": hosted_bundle_digest,
        "environment": target_env,
        "base_url": base_url,
    }
    ev_content = "\n".join(
        [
            f"# {target_env.title()} RC Evidence",
            "evidence_version: 2",
            "strict_approval_eligible: true",
            "all_gates_passed: true",
            f"target_commit_sha: {candidate_sha}",
            f"controller_commit_sha: {qualifying_controller_sha}",
            f"hosted_bundle_digest: {hosted_bundle_digest}",
            f"target_environment: {target_env}",
            f"target_base_url: {base_url}",
            f"qualifying_run_url: https://github.com/{repo_slug}/actions/runs/{evidence_run_id}",
            f"evidence_capture_date: {capture_date}",
            f"evidence_expires_at: {expiry_date}",
            "| Deploy operator | alice |",
            "| Promotion approver | bob |",
            "Supabase provider label",
            "Vercel mapping verified",
            "DATABASE_URL boundary confirmed",
            "ASSET_GRAPH_DATABASE_URL distinct boundary confirmed",
            "COORDINATION_DATABASE_URL boundary confirmed",
            "Durable preview label confirmed",
            "Asset smoke evidence: /api/assets?per_page=1",
            "Hosted readiness check passed",
            "health.json captured",
            "Named owners confirmed",
            "Scanner summary attached",
            "hardening_ids: H-P0-01, H-P0-02, H-P0-03, H-P0-04, H-P0-06",
            "topology: jobs=asset_graph; locks=coordination",
            f"db_authz: PASS|run-{evidence_run_id}",
            "```json",
            json.dumps(proof),
            "```",
        ]
    )
    ev_path.write_text(ev_content + "\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "commit evidence record")
    evidence_record_sha = _git(repo, "rev-parse", "HEAD")

    # Commit 4: subsequent promotion controller commit (distinct from qualifying_controller_sha)
    (repo / "promo-bump.txt").write_text("promo-controller\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "subsequent promotion controller")
    promotion_controller_sha = _git(repo, "rev-parse", "HEAD")
    assert len({candidate_sha, qualifying_controller_sha, evidence_record_sha, promotion_controller_sha}) == 4

    gh_out = tmp_path / f"gh_out_{target_env}.txt"
    gh_out.write_text("", encoding="utf-8")
    base_env = {
        "CANDIDATE_SHA": candidate_sha,
        "QUALIFYING_CONTROLLER_SHA": qualifying_controller_sha,
        "EVIDENCE_RECORD_SHA": evidence_record_sha,
        "HOSTED_BUNDLE_DIGEST": hosted_bundle_digest,
        "EVIDENCE_RUN_ID": evidence_run_id,
        "EVIDENCE_FILE": ev_rel,
        "HOSTED_READINESS_BASE_URL": base_url,
        "BASE_URL_INPUT": "",
        "GITHUB_REPOSITORY": repo_slug,
        "GITHUB_RUN_ID": "999999",
        "GITHUB_SHA": promotion_controller_sha,
        "GITHUB_OUTPUT": str(gh_out),
    }

    pre_ok = _run_bash(preflight_cmd, cwd=repo, env=base_env)
    assert pre_ok.returncode == 0, f"stdout={pre_ok.stdout}\nstderr={pre_ok.stderr}"
    ver_ok = _run_bash(verify_cmd, cwd=repo, env=base_env)
    assert ver_ok.returncode == 0, f"stdout={ver_ok.stdout}\nstderr={ver_ok.stderr}"

    for mut_key, mut_val in (
        ("QUALIFYING_CONTROLLER_SHA", ""),
        ("HOSTED_BUNDLE_DIGEST", ""),
        ("QUALIFYING_CONTROLLER_SHA", promotion_controller_sha),
        ("HOSTED_BUNDLE_DIGEST", "sha256:" + "b" * 64),
        ("EVIDENCE_RUN_ID", "111222"),
        ("CANDIDATE_SHA", qualifying_controller_sha),
        ("BASE_URL_INPUT", "https://attacker.example.test"),
    ):
        bad_env = {**base_env, mut_key: mut_val}
        bad_res = _run_bash(verify_cmd, cwd=repo, env=bad_env)
        assert bad_res.returncode != 0, f"Expected failure for {mut_key}={mut_val!r}"

    ev_path.write_text(ev_content + "\n<!-- tampered after commit -->\n", encoding="utf-8")
    tampered_res = _run_bash(verify_cmd, cwd=repo, env=base_env)
    assert tampered_res.returncode != 0


def test_hosted_release_manifest_covers_junit_inventory_and_stays_non_qualifying_pending_external_gate(
    tmp_path: Path,
) -> None:
    """Hosted bundle hashes full verified inventory including JUnit XMLs and rejects extra/failed evidence."""
    from scripts.release_controller_guard import build_qualification_manifest

    rev = _load_workflow("release-evidence-verify.yml")
    manifest_step = _step_run(rev, "hosted-verify", "Write Release Evidence Manifest")
    enforce_step = _step_run(rev, "hosted-verify", "Enforce Gate Outcome")

    runner = tmp_path / "manifest-runner"
    cand_dir = runner / "candidate-evidence"
    cand_dir.mkdir(parents=True)
    shutil.copytree(REPO_ROOT / "scripts", runner / "scripts")
    (runner / "readiness-output.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (runner / "db-authz-output.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (cand_dir / "docs-readiness.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (cand_dir / "hardening-tier-output.json").write_text('{"status":"passed","tier":"P0"}\n', encoding="utf-8")
    (cand_dir / "results-persistence-1.xml").write_text(
        '<testsuite tests="1" failures="0" errors="0"/>\n', encoding="utf-8"
    )

    cand_manifest = build_qualification_manifest(
        candidate_sha="a" * 40,
        controller_sha="b" * 40,
        repository="DashFin-FarDb/financial-asset-relationship-db",
        qualifying_run_id="555111",
        hardening_tier="P0",
        strict_rc_gate=True,
        gate_outcomes={
            "persistence": "success",
            "restart": "success",
            "recovery": "success",
            "api": "success",
            "security": "success",
            "docs": "success",
            "hardening_tier": "success",
        },
        evidence_dir=cand_dir,
        evidence_files=["docs-readiness.json", "hardening-tier-output.json", "results-persistence-1.xml"],
    )
    (cand_dir / "candidate-qualification.json").write_text(json.dumps(cand_manifest), encoding="utf-8")
    cand_digest = cand_manifest["manifest_digest"]

    base_env = {
        "CANDIDATE_SHA": "a" * 40,
        "CONTROLLER_SHA": "b" * 40,
        "GITHUB_REPOSITORY": "DashFin-FarDb/financial-asset-relationship-db",
        "GITHUB_RUN_ID": "555111",
        "TARGET_ENVIRONMENT": "release-evidence",
        "QUALIFICATION_DIGEST": cand_digest,
        "HARDENING_TIER": "P0",
    }

    # Failed assert_all_gates under P0 -> diagnostic record, all_gates_passed=False, strict_approval_eligible=False
    fail_res = _run_bash(manifest_step, cwd=runner, env={**base_env, "ASSERT_ALL_GATES_OUTCOME": "failure"})
    assert fail_res.returncode == 0, fail_res.stderr
    failed_manifest = json.loads((runner / "release-evidence-manifest.json").read_text(encoding="utf-8"))
    assert failed_manifest["all_gates_passed"] is False
    assert failed_manifest["strict_approval_eligible"] is False
    assert failed_manifest["evidence_class"] == "failed_diagnostic_evidence"
    assert failed_manifest["candidate_qualification_digest"] == cand_digest
    assert failed_manifest["hosted_bundle_digest"].startswith("sha256:")
    assert failed_manifest["hosted_bundle_digest"] != cand_digest

    # Passing assert_all_gates under P0 -> full JUnit inventory hashed; remains non-qualifying until external gate
    ok_res = _run_bash(manifest_step, cwd=runner, env={**base_env, "ASSERT_ALL_GATES_OUTCOME": "success"})
    assert ok_res.returncode == 0, ok_res.stderr
    ok_manifest = json.loads((runner / "release-evidence-manifest.json").read_text(encoding="utf-8"))
    assert ok_manifest["all_gates_passed"] is True
    assert ok_manifest["bundle_complete"] is True
    assert ok_manifest["strict_approval_eligible"] is False
    assert ok_manifest["evidence_class"] == "hosted_verification_pending_external_gate"
    assert "candidate-evidence/results-persistence-1.xml" in ok_manifest["hosted_bundle_files"]

    # Extra unverified file in candidate-evidence marks bundle incomplete and fails Enforce Gate Outcome
    (cand_dir / "unlisted.xml").write_text("<testsuite/>\n", encoding="utf-8")
    extra_res = _run_bash(manifest_step, cwd=runner, env={**base_env, "ASSERT_ALL_GATES_OUTCOME": "success"})
    assert extra_res.returncode == 0, extra_res.stderr
    extra_manifest = json.loads((runner / "release-evidence-manifest.json").read_text(encoding="utf-8"))
    assert extra_manifest["bundle_complete"] is False
    assert extra_manifest["all_gates_passed"] is False
    enforce_fail = _run_bash(
        enforce_step,
        cwd=runner,
        env={"ASSERT_ALL_GATES_OUTCOME": "success", "WRITE_MANIFEST_OUTCOME": "success"},
    )
    assert enforce_fail.returncode != 0
