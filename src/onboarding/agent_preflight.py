"""Agent and contributor governance onboarding preflight validator.

Implements an executable, zero-mutation readiness check enforcing:
1. Mandatory git branch/ref and divergence verification (``AGENTS.md``).
2. The 11-field Task Brief contract (``docs/agent-task-entry.md``).
3. The 3-field PR Triage mandate (``GEMINI.md``).
4. Local GNC Phase 2 deterministic contract integrity (``scripts/gnc/schema.py``).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_ALLOWED_GIT_SUBCOMMANDS = frozenset({"rev-parse", "status", "rev-list"})

REQUIRED_TASK_BRIEF_FIELDS: tuple[str, ...] = (
    "Exact base ref and requested branch/PR",
    "Primary objective and work-programme ID",
    "Decision and authority sources",
    "Allowed files",
    "Forbidden files",
    "Named code seams",
    "Focused tests and validation commands",
    "Linked issue, PR, and evidence",
    "Fixed decisions and non-targets",
    "Stop conditions",
    "Completion evidence",
)

REQUIRED_PR_TRIAGE_FIELDS: tuple[str, ...] = (
    "Upstream Source",
    "Downstream Impact",
    "Failure Mode",
)

_VAGUE_VALUES = frozenset(
    {
        "tbd",
        "todo",
        "n/a",
        "none",
        "updated imports",
        "refactored code",
        "minor fixes",
        "bug fix",
    }
)
_GNC_PHASE2_CONTRACT_RELPATH = Path("docs/governance/gnc-phase-2-contract.json")


@dataclass(frozen=True)
class GitWorkspaceStatus:
    """Read-only snapshot of current branch, commit, working tree, and main divergence."""

    branch: str
    head_sha: str
    is_clean: bool
    modified_or_untracked_count: int
    behind_main: int | None
    ahead_of_main: int | None
    comparison_ref: str | None


@dataclass(frozen=True)
class BriefValidationResult:
    """Validation outcome for a structured agent task brief and GEMINI.md triage block."""

    valid: bool
    missing_task_fields: tuple[str, ...]
    missing_triage_fields: tuple[str, ...]
    vague_fields: tuple[str, ...]


@dataclass(frozen=True)
class AgentPreflightReport:
    """Combined read-only preflight verdict for an agent or contributor session."""

    passed: bool
    git_status: GitWorkspaceStatus | None
    gnc_contract_valid: bool
    gnc_contract_id: str | None
    brief_validation: BriefValidationResult | None
    warnings: tuple[str, ...]
    errors: tuple[str, ...]


def _run_git_readonly(repo_root: Path, args: list[str]) -> str | None:
    """Execute an allowlisted, bounded read-only git subcommand without shell expansion."""
    if not args or args[0] not in _ALLOWED_GIT_SUBCOMMANDS:
        raise ValueError(f"Disallowed git subcommand in preflight: {args[:1]}")
    git_binary = shutil.which("git")
    if git_binary is None:
        return None
    try:
        completed = subprocess.run(  # noqa: S603
            [git_binary, *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip()


def inspect_git_workspace(repo_root: Path) -> GitWorkspaceStatus | None:
    """Inspect current git branch, HEAD SHA, dirty status, and divergence against main."""
    branch = _run_git_readonly(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    head_sha = _run_git_readonly(repo_root, ["rev-parse", "HEAD"])
    if branch is None or head_sha is None:
        return None

    porcelain = _run_git_readonly(repo_root, ["status", "--porcelain"])
    if porcelain is None:
        return None
    dirty_lines = [line for line in porcelain.splitlines() if line.strip()]

    comparison_ref: str | None = None
    behind_main: int | None = None
    ahead_of_main: int | None = None
    for candidate_ref in ("origin/main", "main"):
        counts = _run_git_readonly(repo_root, ["rev-list", "--left-right", "--count", f"{candidate_ref}...HEAD"])
        if counts is not None:
            parts = counts.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                comparison_ref = candidate_ref
                behind_main = int(parts[0])
                ahead_of_main = int(parts[1])
                break

    return GitWorkspaceStatus(
        branch=branch,
        head_sha=head_sha,
        is_clean=len(dirty_lines) == 0,
        modified_or_untracked_count=len(dirty_lines),
        behind_main=behind_main,
        ahead_of_main=ahead_of_main,
        comparison_ref=comparison_ref,
    )


def _normalize_key(raw_key: str) -> str:
    """Normalize a task-brief heading or key for case-insensitive matching."""
    cleaned = re.sub(r"^[\s#*>-]+", "", raw_key).strip()
    cleaned = cleaned.strip("*_` ")
    return re.sub(r"\s+", " ", cleaned).lower()


def _parse_brief_mapping(raw_text: str) -> dict[str, str]:
    """Parse either JSON object text or Markdown ``Key: Value`` lines into a normalized mapping."""
    stripped = raw_text.strip()
    if not stripped:
        return {}

    if stripped.startswith("{"):
        parsed: Any = json.loads(stripped)
        if not isinstance(parsed, dict):
            raise ValueError("JSON task brief root must be an object")
        extracted_json: dict[str, str] = {}
        for k, v in parsed.items():
            if v is None:
                continue
            if not isinstance(v, str):
                raise ValueError(f"JSON task brief field '{k}' must be a string")
            extracted_json[_normalize_key(str(k))] = v.strip()
        return extracted_json

    extracted: dict[str, str] = {}
    current_key: str | None = None
    for raw_line in stripped.splitlines():
        if ":" in raw_line and not raw_line.lstrip().startswith(("http://", "https://")):
            prefix, remainder = raw_line.split(":", 1)
            norm = _normalize_key(prefix)
            if norm:
                current_key = norm
                extracted[norm] = remainder.strip()
                continue
        if current_key is not None and raw_line.strip():
            existing = extracted.get(current_key, "")
            extracted[current_key] = f"{existing} {raw_line.strip()}".strip()
    return extracted


def validate_task_brief_text(raw_text: str, *, require_triage: bool = True) -> BriefValidationResult:
    """Validate task brief text against ``docs/agent-task-entry.md`` and ``GEMINI.md``."""
    parsed = _parse_brief_mapping(raw_text)
    missing_task: list[str] = []
    missing_triage: list[str] = []
    vague: list[str] = []

    for field_name in REQUIRED_TASK_BRIEF_FIELDS:
        norm = _normalize_key(field_name)
        val = parsed.get(norm, "").strip()
        if not val:
            missing_task.append(field_name)
        elif val.lower() in _VAGUE_VALUES:
            vague.append(field_name)

    if require_triage:
        for field_name in REQUIRED_PR_TRIAGE_FIELDS:
            norm = _normalize_key(field_name)
            val = parsed.get(norm, "").strip()
            if not val:
                missing_triage.append(field_name)
            elif val.lower() in _VAGUE_VALUES:
                vague.append(field_name)

    return BriefValidationResult(
        valid=not missing_task and not missing_triage and not vague,
        missing_task_fields=tuple(missing_task),
        missing_triage_fields=tuple(missing_triage),
        vague_fields=tuple(vague),
    )


def verify_gnc_contract_file(repo_root: Path) -> tuple[bool, str | None, str | None]:
    """Validate ``docs/governance/gnc-phase-2-contract.json`` using the deterministic GNC schema."""
    contract_path = repo_root / _GNC_PHASE2_CONTRACT_RELPATH
    if not contract_path.is_file():
        return False, None, f"Missing GNC contract at {_GNC_PHASE2_CONTRACT_RELPATH}"

    try:
        raw_payload = json.loads(contract_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return False, None, f"Failed to parse GNC contract JSON: {exc}"

    try:
        from scripts.gnc.schema import GncSchemaError, validate_contract
    except ImportError as exc:
        return False, None, f"GNC contract validator unavailable: {exc}"

    try:
        normalized = validate_contract(raw_payload)
        contract_id = str(normalized.get("contract_id", ""))
        if contract_id != "gnc.phase2-deterministic-advisory":
            return False, contract_id or None, f"Unexpected GNC contract_id: {contract_id!r}"
        return True, contract_id, None
    except (GncSchemaError, ValueError, TypeError, KeyError) as exc:
        return False, None, f"GNC contract schema validation failed: {exc}"


def evaluate_agent_onboarding(
    repo_root: Path,
    *,
    brief_path: Path | None = None,
    require_triage: bool = True,
) -> AgentPreflightReport:
    """Evaluate repository branch hygiene, GNC contract validity, and optional task brief."""
    errors: list[str] = []
    warnings: list[str] = []

    git_status = inspect_git_workspace(repo_root)
    if git_status is None:
        errors.append(f"Unable to verify git branch/HEAD state in {repo_root}")
    else:
        if not git_status.is_clean:
            count = git_status.modified_or_untracked_count
            warnings.append(f"Working tree has {count} modified or untracked path(s) on '{git_status.branch}'.")
        if git_status.behind_main and git_status.behind_main > 0:
            warnings.append(
                f"Branch '{git_status.branch}' is {git_status.behind_main} commit(s) "
                f"behind {git_status.comparison_ref}."
            )

    gnc_ok, gnc_contract_id, gnc_err = verify_gnc_contract_file(repo_root)
    if not gnc_ok and gnc_err:
        errors.append(gnc_err)

    brief_result: BriefValidationResult | None = None
    if brief_path is not None:
        if not brief_path.is_file():
            errors.append(f"Task brief file does not exist: {brief_path}")
        else:
            try:
                brief_result = validate_task_brief_text(
                    brief_path.read_text(encoding="utf-8"),
                    require_triage=require_triage,
                )
            except ValueError as exc:
                errors.append(f"Malformed task brief: {exc}")
            else:
                if not brief_result.valid:
                    if brief_result.missing_task_fields:
                        errors.append("Missing task-entry fields: " + ", ".join(brief_result.missing_task_fields))
                    if brief_result.missing_triage_fields:
                        errors.append(
                            "Missing GEMINI.md triage fields: " + ", ".join(brief_result.missing_triage_fields)
                        )
                    if brief_result.vague_fields:
                        errors.append(
                            "Vague placeholder text rejected in fields: " + ", ".join(brief_result.vague_fields)
                        )

    return AgentPreflightReport(
        passed=not errors,
        git_status=git_status,
        gnc_contract_valid=gnc_ok,
        gnc_contract_id=gnc_contract_id,
        brief_validation=brief_result,
        warnings=tuple(warnings),
        errors=tuple(errors),
    )
