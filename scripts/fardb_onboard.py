#!/usr/bin/env python3
"""Deterministic CLI entrypoint for FarDb-GRAC-AGC onboarding workflows.

Subcommands:
- ``bootstrap``: Inspect runtime env, SQLite/PostgreSQL URL safety, and optionally seed
  distinct GRAC proposer/reviewer principals (reads passwords from env vars, never CLI args).
- ``domain-check``: Run DomainConformanceSuite, GRAC v1 predicate alignment, and AGC JCS
  canonicalization prechecks against registered domain adapters.
- ``agent-check``: Verify git branch/ref divergence, GNC contract schema integrity, and an
  optional 11-field agent task brief + GEMINI.md triage block.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.onboarding import (  # noqa: E402
    create_full_onboarding_registry,
    evaluate_agent_onboarding,
    inspect_runtime_environment,
    seed_separation_of_duties_principals,
    verify_domain_onboarding,
)


def _emit(payload: Any, *, as_json: bool, lines: list[str]) -> None:
    """Print structured JSON or human-readable lines to stdout."""
    if as_json:
        rendered = (
            dataclasses.asdict(payload)
            if dataclasses.is_dataclass(payload) and not isinstance(payload, type)
            else payload
        )
        print(json.dumps(rendered, indent=2, sort_keys=True))
        return
    for line in lines:
        print(line)


def _cmd_bootstrap(args: argparse.Namespace) -> int:
    """Handle the ``bootstrap`` subcommand."""
    report = inspect_runtime_environment()
    output_payload: dict[str, Any] = {"inspection": dataclasses.asdict(report)}
    lines = [
        f"[FarDb-GRAC-AGC Bootstrap] ready={report.ready} env={report.environment_mode} "
        f"separation_of_duties={report.separation_of_duties_configured}"
    ]
    for item in report.checks:
        lines.append(f"  - [{item.severity.upper()}] {item.check_id}: {item.summary}")
        if item.remediation:
            lines.append(f"      remediation: {item.remediation}")

    exit_code = 0 if report.ready else 1
    if args.seed_principals:
        if not report.ready:
            print(
                "Error: Refusing to run --seed-principals because runtime environment readiness failed.",
                file=sys.stderr,
            )
            _emit(output_payload, as_json=args.json, lines=lines)
            return 1
        proposer_pw = os.environ.get("ONBOARD_PROPOSER_PASSWORD", "")
        reviewer_pw = os.environ.get("ONBOARD_REVIEWER_PASSWORD", "")
        if not proposer_pw or not reviewer_pw:
            print(
                "Error: ONBOARD_PROPOSER_PASSWORD and ONBOARD_REVIEWER_PASSWORD environment variables are required "
                "when --seed-principals is specified.",
                file=sys.stderr,
            )
            return 2
        tenant_slug = args.tenant_id.strip().lower()
        proposer_username = args.proposer_username or f"{tenant_slug}_proposer"
        reviewer_username = args.reviewer_username or f"{tenant_slug}_reviewer"
        if len(proposer_username) > 64 or len(reviewer_username) > 64:
            print(
                "Error: Derived principal usernames exceed the 64-character limit; "
                "specify --proposer-username and --reviewer-username explicitly.",
                file=sys.stderr,
            )
            return 2
        try:
            seed_res = seed_separation_of_duties_principals(
                tenant_id=args.tenant_id,
                proposer_username=proposer_username,
                proposer_password=proposer_pw,
                reviewer_username=reviewer_username,
                reviewer_password=reviewer_pw,
                environment_mode=report.environment_mode,
                allow_production_bootstrap=args.allow_production_bootstrap,
            )
        except (PermissionError, ValueError) as exc:
            print(f"Bootstrap seeding failed: {exc}", file=sys.stderr)
            return 1
        output_payload["seeded_principals"] = dataclasses.asdict(seed_res)
        lines.append(
            f"  + Seeded distinct GRAC principals for tenant '{seed_res.tenant_id}': "
            f"proposer='{seed_res.proposer_username}', reviewer='{seed_res.reviewer_username}'"
        )
        lines.append("  + Recommended environment exports:")
        for env_key, env_val in seed_res.recommended_env_exports.items():
            lines.append(f"      export {env_key}='{env_val}'")

    _emit(output_payload, as_json=args.json, lines=lines)
    return exit_code


def _cmd_domain_check(args: argparse.Namespace) -> int:
    """Handle the ``domain-check`` subcommand."""
    registry = create_full_onboarding_registry()
    requested = [args.domain.strip().lower()] if args.domain else list(registry.list_domains())

    receipts = []
    lines: list[str] = []
    all_passed = True
    for domain_id in requested:
        if not registry.contains(domain_id):
            print(f"Unknown domain_id {domain_id!r}; available: {list(registry.list_domains())}", file=sys.stderr)
            return 2
        receipt = verify_domain_onboarding(registry.get(domain_id))
        receipts.append(dataclasses.asdict(receipt))
        all_passed = all_passed and receipt.passed
        lines.append(
            f"[Domain Onboarding] domain={receipt.domain_id} passed={receipt.passed} "
            f"checks={receipt.conformance_checks_run} agc={receipt.agc_precheck_status} claim={receipt.claim_class}"
        )
        for failure in receipt.failures:
            lines.append(f"  ! {failure}")

    _emit({"domains": receipts, "passed": all_passed}, as_json=args.json, lines=lines)
    return 0 if all_passed else 1


def _cmd_agent_check(args: argparse.Namespace) -> int:
    """Handle the ``agent-check`` subcommand."""
    brief_path = Path(args.brief).resolve() if args.brief else None
    report = evaluate_agent_onboarding(
        Path(args.repo_root).resolve(),
        brief_path=brief_path,
        require_triage=not args.skip_triage,
    )
    lines = [
        f"[Agent Governance Preflight] passed={report.passed} gnc_contract_valid={report.gnc_contract_valid} "
        f"contract_id={report.gnc_contract_id}"
    ]
    if report.git_status is not None:
        gs = report.git_status
        lines.append(
            f"  git: branch={gs.branch} head={gs.head_sha[:12]} clean={gs.is_clean} "
            f"behind_{gs.comparison_ref}={gs.behind_main} ahead={gs.ahead_of_main}"
        )
    for warning in report.warnings:
        lines.append(f"  [WARN] {warning}")
    for err in report.errors:
        lines.append(f"  [FAIL] {err}")

    _emit(report, as_json=args.json, lines=lines)
    return 0 if report.passed else 1


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="fardb_onboard",
        description="Unified FarDb-GRAC-AGC onboarding and readiness preflight CLI.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    boot = subparsers.add_parser("bootstrap", help="Inspect runtime env and optionally seed distinct GRAC principals.")
    boot.add_argument("--json", action="store_true", help="Emit JSON output.")
    boot.add_argument("--seed-principals", action="store_true", help="Idempotently seed proposer & reviewer users.")
    boot.add_argument("--tenant-id", default="default", help="Target tenant slug for seeded principals.")
    boot.add_argument(
        "--proposer-username",
        default=None,
        help="Proposer principal username (defaults to '<tenant_id>_proposer').",
    )
    boot.add_argument(
        "--reviewer-username",
        default=None,
        help="Reviewer/operator principal username (defaults to '<tenant_id>_reviewer').",
    )
    boot.add_argument(
        "--allow-production-bootstrap",
        action="store_true",
        help="Explicit operator override permitting seeding when ENV=production.",
    )
    boot.set_defaults(func=_cmd_bootstrap)

    dom = subparsers.add_parser("domain-check", help="Verify DomainAdapter conformance, GRAC predicates, and AGC gate.")
    dom.add_argument("--domain", default=None, help="Specific domain_id to verify (defaults to all registered).")
    dom.add_argument("--json", action="store_true", help="Emit JSON output.")
    dom.set_defaults(func=_cmd_domain_check)

    agent = subparsers.add_parser("agent-check", help="Run branch/ref, GNC contract, and task-brief preflight.")
    agent.add_argument("--repo-root", default=str(REPO_ROOT), help="Repository root directory.")
    agent.add_argument("--brief", default=None, help="Optional path to a JSON or Markdown task brief.")
    agent.add_argument("--skip-triage", action="store_true", help="Skip GEMINI.md PR triage field checks.")
    agent.add_argument("--json", action="store_true", help="Emit JSON output.")
    agent.set_defaults(func=_cmd_agent_check)

    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments and dispatch to the selected onboarding subcommand."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
