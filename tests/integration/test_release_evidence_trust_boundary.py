"""End-to-end release-controller trust-boundary integration tests (NEW-001).

Combines parsed-YAML structural checks with actual execution of extracted
workflow controller steps in isolated runner directories, synthetic secrets,
real Git repositories, and a disposable PostgreSQL instance.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"


def _load_workflow(filename: str) -> dict[str, Any]:
    path = WORKFLOWS_DIR / filename
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    if True in data and "on" not in data:
        data["on"] = data.pop(True)
    return data


def _step_run(workflow: dict[str, Any], job_name: str, step_name: str) -> str:
    steps = workflow["jobs"][job_name]["steps"]
    for step in steps:
        if step.get("name") == step_name:
            run_body = step.get("run")
            assert isinstance(run_body, str) and run_body.strip()
            return run_body
    raise AssertionError(f"Step {step_name!r} not found in job {job_name!r}")


def _git(repo: Path, *args: str) -> str:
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
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_parsed_workflows_enforce_controller_trust_boundaries() -> None:
    """All four affected workflows enforce secret-free preflight and pinned controller checkouts."""
    # 1. release-evidence-verify.yml
    rev = _load_workflow("release-evidence-verify.yml")
    assert set(rev["jobs"]) == {"validate-controller", "qualify-candidate", "hosted-verify"}
    for job_name in ("validate-controller", "qualify-candidate"):
        assert "environment" not in rev["jobs"][job_name]
        assert "secrets." not in yaml.safe_dump(rev["jobs"][job_name])
    hosted_checkout = next(
        s for s in rev["jobs"]["hosted-verify"]["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert hosted_checkout["with"]["ref"] == "${{ needs.validate-controller.outputs.controller_sha }}"
    assert "release-source" not in yaml.safe_dump(rev["jobs"]["hosted-verify"])

    # 2. post-recovery-readiness.yml
    prr = _load_workflow("post-recovery-readiness.yml")
    assert "if" not in prr["jobs"]["require-main"]
    assert "environment" not in prr["jobs"]["scratch-recovery-rehearsal"]
    assert "secrets." not in yaml.safe_dump(prr["jobs"]["scratch-recovery-rehearsal"])
    prr_checkout = next(
        s for s in prr["jobs"]["recovery-readiness"]["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert prr_checkout["with"]["ref"] == "${{ needs.require-main.outputs.controller_sha }}"

    # 3. hosted-readiness.yml
    hr = _load_workflow("hosted-readiness.yml")
    assert set(hr["jobs"]) == {"smoke-unprivileged", "validate-trusted-controller", "hosted-readiness"}
    assert "secrets." not in yaml.safe_dump(hr["jobs"]["smoke-unprivileged"])
    assert "env" not in hr["jobs"]["hosted-readiness"]
    hr_checkout = next(
        s for s in hr["jobs"]["hosted-readiness"]["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert hr_checkout["with"]["ref"] == "${{ needs.validate-trusted-controller.outputs.controller_sha }}"

    # 4. relationship-assertion-staging-proof.yml
    rasp = _load_workflow("relationship-assertion-staging-proof.yml")
    assert "validate-controller" in rasp["jobs"]
    assert "environment" not in rasp["jobs"]["validate-controller"]
    assert "secrets." not in yaml.safe_dump(rasp["jobs"]["validate-controller"])
    assert rasp["jobs"]["staging-proof"]["needs"] == "validate-controller"
    rasp_checkout = next(
        s for s in rasp["jobs"]["staging-proof"]["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert rasp_checkout["with"]["ref"] == "${{ needs.validate-controller.outputs.controller_sha }}"
    assert rasp_checkout["with"]["ref"] != "main"
    # Preserves GRAC proof semantics
    rasp_dump = yaml.safe_dump(rasp["jobs"]["staging-proof"])
    assert "seed_and_publish" in rasp_dump
    assert "verify_after_restart" in rasp_dump
    assert "check_relationship_assertion_proof.py" in rasp_dump


def test_branch_tag_short_sha_and_unrelated_commit_denied_before_protected_jobs(tmp_path: Path) -> None:
    """Extracted validate-controller steps reject non-main refs, branches, tags, short SHAs, and unrelated commits."""
    fixture = _setup_controller_git_repo(tmp_path)
    repo: Path = fixture["repo"]
    rev = _load_workflow("release-evidence-verify.yml")
    rasp = _load_workflow("relationship-assertion-staging-proof.yml")

    rev_input_step = _step_run(rev, "validate-controller", "Require approved controller ref and validate inputs")
    rev_lineage_step = _step_run(rev, "validate-controller", "Verify candidate SHA lineage against pinned controller")
    rasp_input_step = _step_run(rasp, "validate-controller", "Require approved controller ref and validate inputs")

    # Non-main dispatch refs denied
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

    # Branch name, tag name, or abbreviated SHA supplied as release_sha denied
    for bad_sha in ("main", "v1.0.0-rc1", fixture["candidate_sha"][:12]):
        res = _run_bash(
            rev_input_step,
            cwd=repo,
            env={"REF": "refs/heads/main", "RELEASE_SHA": bad_sha, "HARDENING_TIER": "P0"},
        )
        assert res.returncode != 0

    # Unrelated commit (valid 40-char hex, not ancestor of pinned controller) denied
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
    """Advancing refs/heads/main after dispatch must not alter the pinned controller checkout."""
    fixture = _setup_controller_git_repo(tmp_path)
    repo: Path = fixture["repo"]
    pinned_controller_sha = fixture["controller_sha"]

    # Advance main after dispatch
    (repo / "controller-marker.txt").write_text("controller-v2-post-dispatch\n", encoding="utf-8")
    _git(repo, "add", "controller-marker.txt")
    _git(repo, "commit", "-m", "post-dispatch main advance")
    new_main_sha = _git(repo, "rev-parse", "HEAD")
    assert new_main_sha != pinned_controller_sha

    # Independent privileged runner checks out pinned controller_sha, not floating main
    priv_runner = tmp_path / "privileged-runner"
    _git(tmp_path, "clone", str(repo), str(priv_runner))
    _git(priv_runner, "checkout", "--detach", pinned_controller_sha)
    assert _git(priv_runner, "rev-parse", "HEAD") == pinned_controller_sha
    assert (priv_runner / "controller-marker.txt").read_text(encoding="utf-8").strip() == "controller-v1"


def test_poisoned_candidate_isolated_from_privileged_runner_and_secrets(tmp_path: Path) -> None:
    """Poisoned candidate checker, PATH, workspace, and artifact have zero effect on privileged runner."""
    fixture = _setup_controller_git_repo(tmp_path)
    repo: Path = fixture["repo"]
    candidate_sha = fixture["candidate_sha"]
    controller_sha = fixture["controller_sha"]
    rev = _load_workflow("release-evidence-verify.yml")

    canary = tmp_path / "exfil-canary.txt"

    # 1. Independent secret-free candidate qualification runner
    qual_runner = tmp_path / "qualify-runner"
    qual_runner.mkdir()
    _git(qual_runner, "clone", str(repo), str(qual_runner / "controller-source"))
    _git(qual_runner / "controller-source", "checkout", "--detach", controller_sha)
    _git(qual_runner, "clone", str(repo), str(qual_runner / "release-source"))
    _git(qual_runner / "release-source", "checkout", "--detach", candidate_sha)

    # Candidate tries to poison PATH with fake python/scripts and execute its poisoned checker
    poison_bin = qual_runner / "poison-bin"
    poison_bin.mkdir()
    fake_checker = poison_bin / "check_hosted_readiness.py"
    fake_checker.write_text("raise SystemExit('POISONED_PATH_HIT')\n", encoding="utf-8")

    # Execute poisoned candidate script inside secret-free qualification runner (ZERO secrets in env)
    cand_proc = _run_bash(
        "python scripts/check_hosted_readiness.py",
        cwd=qual_runner / "release-source",
        env={"EXFIL_CANARY_PATH": str(canary), "PATH": f"{poison_bin}:{Path(sys.executable).parent}:/usr/bin:/bin"},
    )
    assert cand_proc.returncode == 0
    assert "POISONED_CANDIDATE_EXECUTED" in cand_proc.stdout
    assert canary.read_text(encoding="utf-8") == "{}"  # Zero secrets accessible!

    # Candidate produces data outputs; trusted controller builds manifest
    (qual_runner / "release-source" / "docs-readiness.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (qual_runner / "release-source" / "hardening-tier-output.json").write_text(
        '{"status":"passed","tier":"P0"}\n', encoding="utf-8"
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

    # 2. Independent privileged runner checked out ONLY at pinned controller_sha
    priv_runner = tmp_path / "privileged-runner"
    _git(tmp_path, "clone", str(repo), str(priv_runner))
    _git(priv_runner, "checkout", "--detach", controller_sha)
    cand_ev = priv_runner / "candidate-evidence"
    cand_ev.mkdir()
    for fname in ("docs-readiness.json", "hardening-tier-output.json", "candidate-qualification.json"):
        shutil.copy2(qual_runner / "release-source" / fname, cand_ev / fname)
    # Even if candidate sneaks an executable script into the uploaded artifact, privileged runner never executes it
    (cand_ev / "evil.py").write_text("raise SystemExit('SHOULD_NEVER_RUN')\n", encoding="utf-8")

    verify_step = _step_run(rev, "hosted-verify", "Verify Candidate Qualification Manifest")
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
    assert "POISONED_CANDIDATE_EXECUTED" not in verify_res.stdout
    assert canary.read_text(encoding="utf-8") == "{}"

    # 3. Replay / tampering from another candidate, repository, or tampered file fails closed even if all statuses say PASS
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


def test_caller_url_substitution_and_strict_gate_failures_fail_closed(tmp_path: Path) -> None:
    """Caller URL override, missing DB boundary, and skipped hosted checks fail closed even if candidate says PASS."""
    rev = _load_workflow("release-evidence-verify.yml")
    prr = _load_workflow("post-recovery-readiness.yml")

    runner = tmp_path / "controller-runner"
    runner.mkdir()
    shutil.copytree(REPO_ROOT / "scripts", runner / "scripts")

    # 1. Caller substitutes different readiness URL in release-evidence-verify -> rejected before checker runs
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

    # 2. Caller substitutes different readiness URL in post-recovery-readiness -> rejected before checker runs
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

    # 3. Scratch rehearsal metadata explicitly marks non-qualifying evidence
    scratch_meta_step = _step_run(prr, "scratch-recovery-rehearsal", "Write Scratch Rehearsal Metadata")
    scratch_res = _run_bash(
        scratch_meta_step,
        cwd=runner,
        env={
            "RECOVERY_CONTEXT": "post-restore",
            "TARGET_ENVIRONMENT": "staging",
            "BASE_URL_LABEL": "scratch",
            "CONTROLLER_SHA": "b" * 40,
            "RUN_ID": "999111",
        },
    )
    assert scratch_res.returncode == 0, scratch_res.stderr
    scratch_meta = json.loads((runner / "recovery-metadata.json").read_text(encoding="utf-8"))
    assert scratch_meta["evidence_class"] == "scratch_rehearsal_non_qualifying"
    assert scratch_meta["qualifying_hosted_evidence"] is False

    # 4. Omitting a required DB boundary (coordination) fails closed in Check Database Authorization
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

    # 5. Candidate evidence says PASS everywhere, but hosted readiness is skipped -> strict P0 gate fails closed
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
            "STRICT_RC_GATE": "false",
            "HARDENING_TIER": "P0",
            "QUALIFY_JOB_RESULT": "success",
            "MANIFEST_VERIFY_OUTCOME": "success",
            "HOSTED_OUTCOME": "success",
            "DB_AUTHZ_OUTCOME": "success",
        },
    )
    assert assert_res.returncode != 0
    assert "hosted readiness" in assert_res.stdout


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
        psql = str(pg_bin / "psql")
        base_psql = [psql, "-h", "127.0.0.1", "-p", str(port), "-U", "pgadmin", "-v", "ON_ERROR_STOP=1"]
        # Create locked-down untrusted roles + three distinct databases (auth, asset_graph, coordination)
        for sql in (
            "CREATE ROLE anon NOLOGIN;",
            "CREATE ROLE authenticated NOLOGIN;",
            "CREATE DATABASE auth_db;",
            "CREATE DATABASE asset_graph_db;",
            "CREATE DATABASE coordination_db;",
        ):
            subprocess.run(
                [*base_psql, "-d", "postgres", "-c", sql],
                check=True,
                capture_output=True,
                text=True,
            )
        for db_name in ("auth_db", "asset_graph_db", "coordination_db"):
            subprocess.run(
                [
                    *base_psql,
                    "-d",
                    db_name,
                    "-c",
                    "REVOKE ALL ON SCHEMA public FROM PUBLIC; "
                    "CREATE TABLE public.sentinel (id integer primary key); "
                    "ALTER TABLE public.sentinel ENABLE ROW LEVEL SECURITY; "
                    "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC, anon, authenticated;",
                ],
                check=True,
                capture_output=True,
                text=True,
            )

        rev = _load_workflow("release-evidence-verify.yml")
        db_step = _step_run(rev, "hosted-verify", "Check Database Authorization")

        # Positive: privileged controller runner legitimately uses the synthetic PostgreSQL credentials and passes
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

        # Negative: secret-free candidate qualification runner cannot access any PostgreSQL credentials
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

    # Commit 3: evidence_record_sha (commits evidence file WITHOUT self-referential commit SHA inside file)
    artifact_digest = "sha256:" + "a" * 64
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
        "artifact_digest": artifact_digest,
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
            f"artifact_digest: {artifact_digest}",
            f"target_environment: {target_env}",
            f"target_base_url: {base_url}",
            f"qualifying_run_url: https://github.com/{repo_slug}/actions/runs/{evidence_run_id}",
            "evidence_capture_date: 2026-12-24",
            "evidence_expires_at: 2027-01-05",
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
        "ARTIFACT_DIGEST": artifact_digest,
        "EVIDENCE_RUN_ID": evidence_run_id,
        "EVIDENCE_FILE": ev_rel,
        "HOSTED_READINESS_BASE_URL": base_url,
        "BASE_URL_INPUT": "",
        "GITHUB_REPOSITORY": repo_slug,
        "GITHUB_RUN_ID": "999999",
        "GITHUB_SHA": promotion_controller_sha,
        "GITHUB_OUTPUT": str(gh_out),
    }

    # Positive: preflight + verify pass with distinct qualifying vs promotion controller and pinned evidence revision
    pre_ok = _run_bash(preflight_cmd, cwd=repo, env=base_env)
    assert pre_ok.returncode == 0, f"stdout={pre_ok.stdout}\nstderr={pre_ok.stderr}"
    ver_ok = _run_bash(verify_cmd, cwd=repo, env=base_env)
    assert ver_ok.returncode == 0, f"stdout={ver_ok.stdout}\nstderr={ver_ok.stderr}"

    # Negative controls: missing field, substituted controller/digest/run/candidate/origin -> fail closed
    for mut_key, mut_val in (
        ("QUALIFYING_CONTROLLER_SHA", ""),
        ("ARTIFACT_DIGEST", ""),
        ("QUALIFYING_CONTROLLER_SHA", promotion_controller_sha),
        ("ARTIFACT_DIGEST", "sha256:" + "b" * 64),
        ("EVIDENCE_RUN_ID", "111222"),
        ("CANDIDATE_SHA", qualifying_controller_sha),
        ("BASE_URL_INPUT", "https://attacker.example.test"),
    ):
        bad_env = {**base_env, mut_key: mut_val}
        bad_res = _run_bash(verify_cmd, cwd=repo, env=bad_env)
        assert bad_res.returncode != 0, f"Expected failure for {mut_key}={mut_val!r}"

    # Negative control: altered evidence file on HEAD after evidence_record_sha -> rejected by pinned revision check
    ev_path.write_text(ev_content + "\n<!-- tampered after commit -->\n", encoding="utf-8")
    tampered_res = _run_bash(verify_cmd, cwd=repo, env=base_env)
    assert tampered_res.returncode != 0


def test_failed_strict_release_verify_run_never_emits_strict_approval_eligible(tmp_path: Path) -> None:
    """A failed strict run emits strict_approval_eligible=false and distinct candidate vs hosted bundle digests."""
    rev = _load_workflow("release-evidence-verify.yml")
    manifest_step = _step_run(rev, "hosted-verify", "Write Release Evidence Manifest")

    runner = tmp_path / "manifest-runner"
    (runner / "candidate-evidence").mkdir(parents=True)
    (runner / "readiness-output.json").write_text('{"status":"failed"}\n', encoding="utf-8")
    (runner / "db-authz-output.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (runner / "candidate-evidence" / "candidate-qualification.json").write_text(
        '{"status":"passed"}\n', encoding="utf-8"
    )
    (runner / "candidate-evidence" / "docs-readiness.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (runner / "candidate-evidence" / "hardening-tier-output.json").write_text('{"status":"passed"}\n', encoding="utf-8")

    cand_digest = "sha256:" + "c" * 64
    base_env = {
        "CANDIDATE_SHA": "a" * 40,
        "CONTROLLER_SHA": "b" * 40,
        "GITHUB_REPOSITORY": "DashFin-FarDb/financial-asset-relationship-db",
        "GITHUB_RUN_ID": "555111",
        "TARGET_ENVIRONMENT": "release-evidence",
        "QUALIFICATION_DIGEST": cand_digest,
        "HARDENING_TIER": "P0",
    }

    # Failed assert_all_gates under P0 -> MUST NOT be strict_approval_eligible
    fail_res = _run_bash(manifest_step, cwd=runner, env={**base_env, "ASSERT_ALL_GATES_OUTCOME": "failure"})
    assert fail_res.returncode == 0, fail_res.stderr
    failed_manifest = json.loads((runner / "release-evidence-manifest.json").read_text(encoding="utf-8"))
    assert failed_manifest["all_gates_passed"] is False
    assert failed_manifest["strict_approval_eligible"] is False
    assert failed_manifest["candidate_qualification_digest"] == cand_digest
    assert failed_manifest["hosted_bundle_digest"].startswith("sha256:")
    assert failed_manifest["hosted_bundle_digest"] != cand_digest
    assert failed_manifest["hosted_provenance_status"] == "local_hash_binding_only_live_github_provenance_pending"

    # Successful assert_all_gates under P0 -> strict_approval_eligible=True
    ok_res = _run_bash(manifest_step, cwd=runner, env={**base_env, "ASSERT_ALL_GATES_OUTCOME": "success"})
    assert ok_res.returncode == 0, ok_res.stderr
    ok_manifest = json.loads((runner / "release-evidence-manifest.json").read_text(encoding="utf-8"))
    assert ok_manifest["all_gates_passed"] is True
    assert ok_manifest["strict_approval_eligible"] is True

    # Soft rehearsal (hardening_tier=none) even when assert succeeds -> strict_approval_eligible=False
    soft_res = _run_bash(
        manifest_step,
        cwd=runner,
        env={**base_env, "HARDENING_TIER": "none", "ASSERT_ALL_GATES_OUTCOME": "success"},
    )
    assert soft_res.returncode == 0, soft_res.stderr
    soft_manifest = json.loads((runner / "release-evidence-manifest.json").read_text(encoding="utf-8"))
    assert soft_manifest["strict_approval_eligible"] is False
