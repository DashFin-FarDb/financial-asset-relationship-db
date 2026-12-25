"""Shared stdlib-only release-controller trust-boundary and evidence provenance CLI facade.

Re-exports the cohesive path/origin validation helpers from
``scripts.release_controller_paths`` and manifest/inventory/provenance helpers
from ``scripts.release_controller_inventory`` while preserving the full CLI
contract and explicit authority parameters.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

try:
    from scripts.release_controller_inventory import (
        ALLOWED_CANDIDATE_GATES,
        APPROVED_STAGING_PROOF_WORKFLOW_PATH,
        CURRENT_MANIFEST_VERSION,
        MANDATORY_CANDIDATE_FILES,
        MANDATORY_CANDIDATE_GATES,
        MANDATORY_HOSTED_BUNDLE_FILES,
        SUPPORTED_MANIFEST_VERSIONS,
        TIERED_HARDENING_GATES,
        VALID_GATE_OUTCOMES,
        VALID_HARDENING_TIERS,
        build_hosted_release_manifest,
        build_qualification_manifest,
        compute_manifest_digest,
        validate_candidate_evidence_filename,
        verify_qualification_manifest,
        verify_seed_artifact_payload,
        verify_seed_run_metadata,
    )
    from scripts.release_controller_paths import (
        TrustBoundaryError,
        compute_file_sha256,
        load_json_no_duplicates,
        normalize_canonical_origin,
        parse_strict_bool,
        validate_approved_ref,
        validate_base_url_label,
        validate_full_sha,
        validate_path_within_root,
        validate_repository_slug,
        validate_run_id,
        validate_sha256_digest,
        validate_timeout_seconds,
        verify_protected_target_url,
    )
except ModuleNotFoundError:
    from release_controller_inventory import (  # type: ignore[no-redef]
        ALLOWED_CANDIDATE_GATES,
        APPROVED_STAGING_PROOF_WORKFLOW_PATH,
        CURRENT_MANIFEST_VERSION,
        MANDATORY_CANDIDATE_FILES,
        MANDATORY_CANDIDATE_GATES,
        MANDATORY_HOSTED_BUNDLE_FILES,
        SUPPORTED_MANIFEST_VERSIONS,
        TIERED_HARDENING_GATES,
        VALID_GATE_OUTCOMES,
        VALID_HARDENING_TIERS,
        build_hosted_release_manifest,
        build_qualification_manifest,
        compute_manifest_digest,
        validate_candidate_evidence_filename,
        verify_qualification_manifest,
        verify_seed_artifact_payload,
        verify_seed_run_metadata,
    )
    from release_controller_paths import (  # type: ignore[no-redef]
        TrustBoundaryError,
        compute_file_sha256,
        load_json_no_duplicates,
        normalize_canonical_origin,
        parse_strict_bool,
        validate_approved_ref,
        validate_base_url_label,
        validate_full_sha,
        validate_path_within_root,
        validate_repository_slug,
        validate_run_id,
        validate_sha256_digest,
        validate_timeout_seconds,
        verify_protected_target_url,
    )

__all__ = [
    "ALLOWED_CANDIDATE_GATES",
    "APPROVED_STAGING_PROOF_WORKFLOW_PATH",
    "CURRENT_MANIFEST_VERSION",
    "MANDATORY_CANDIDATE_FILES",
    "MANDATORY_CANDIDATE_GATES",
    "MANDATORY_HOSTED_BUNDLE_FILES",
    "SUPPORTED_MANIFEST_VERSIONS",
    "TIERED_HARDENING_GATES",
    "TrustBoundaryError",
    "VALID_GATE_OUTCOMES",
    "VALID_HARDENING_TIERS",
    "build_hosted_release_manifest",
    "build_qualification_manifest",
    "compute_file_sha256",
    "compute_manifest_digest",
    "load_json_no_duplicates",
    "normalize_canonical_origin",
    "parse_strict_bool",
    "validate_approved_ref",
    "validate_base_url_label",
    "validate_candidate_evidence_filename",
    "validate_full_sha",
    "validate_path_within_root",
    "validate_repository_slug",
    "validate_run_id",
    "validate_sha256_digest",
    "validate_timeout_seconds",
    "verify_protected_target_url",
    "verify_qualification_manifest",
    "verify_seed_artifact_payload",
    "verify_seed_run_metadata",
]


def _parse_gate_outcome_args(items: Sequence[str]) -> dict[str, str]:
    """Parse ``gate=outcome`` CLI arguments, rejecting malformed or duplicate gate entries."""
    outcomes: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise TrustBoundaryError(f"Invalid --gate-outcome value: {item!r}")
        raw_key, raw_val = item.split("=", 1)
        key = raw_key.strip()
        val = raw_val.strip()
        if not key or not val:
            raise TrustBoundaryError(f"Empty gate name or outcome in --gate-outcome: {item!r}")
        if key in outcomes:
            raise TrustBoundaryError(f"Duplicate --gate-outcome key: {key!r}")
        outcomes[key] = val
    return outcomes


def _resolve_root(raw_root: str | None) -> Path:
    """Resolve the CLI root directory, defaulting to the current working directory."""
    return Path(raw_root).resolve(strict=True) if raw_root else Path.cwd().resolve(strict=True)


def _cmd_validate_ref(args: argparse.Namespace) -> None:
    """Handle the ``validate-ref`` CLI subcommand."""
    allowed = tuple(dict.fromkeys(args.allowed)) if args.allowed is not None else ("refs/heads/main",)
    validate_approved_ref(args.ref, allowed_refs=allowed)


def _cmd_validate_sha(args: argparse.Namespace) -> None:
    """Handle the ``validate-sha`` CLI subcommand."""
    print(validate_full_sha(args.sha, label=args.label))


def _cmd_match_target(args: argparse.Namespace) -> None:
    """Handle the ``match-target`` CLI subcommand."""
    print(verify_protected_target_url(args.secret_url, args.caller_url or None, require_https=args.require_https))


def _cmd_validate_recovery_inputs(args: argparse.Namespace) -> None:
    """Handle the ``validate-recovery-inputs`` CLI subcommand."""
    timeout = validate_timeout_seconds(args.timeout)
    label = validate_base_url_label(args.base_url_label)
    scratch = parse_strict_bool(args.scratch_rehearsal, label="--scratch-rehearsal")
    base_url = args.base_url.strip()
    if scratch and not base_url:
        raise TrustBoundaryError("base_url is required when scratch_rehearsal=true")
    canonical_url = ""
    if base_url:
        normalized = normalize_canonical_origin(base_url, require_https=True)
        if normalized is None:
            raise TrustBoundaryError("hosted readiness base URL must be a valid https:// origin")
        canonical_url = normalized
    print(json.dumps({"timeout": timeout, "base_url_label": label, "base_url": canonical_url}))


def _cmd_build_manifest(args: argparse.Namespace) -> None:
    """Handle the ``build-manifest`` CLI subcommand."""
    root = _resolve_root(args.root)
    evidence_dir = validate_path_within_root(args.evidence_dir, root=root, expect_dir=True, label="evidence_dir")
    out_path = validate_path_within_root(args.output, root=root, allow_missing=True, label="output")
    outcomes = _parse_gate_outcome_args(args.gate_outcome)
    strict_rc_gate = parse_strict_bool(args.strict_rc_gate, label="--strict-rc-gate")
    manifest = build_qualification_manifest(
        candidate_sha=args.candidate_sha,
        controller_sha=args.controller_sha,
        repository=args.repository,
        qualifying_run_id=args.run_id,
        hardening_tier=args.hardening_tier,
        strict_rc_gate=strict_rc_gate,
        gate_outcomes=outcomes,
        evidence_dir=evidence_dir,
        evidence_files=args.files,
    )
    try:
        out_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as exc:
        raise TrustBoundaryError("Failed to write qualification manifest") from exc
    print(manifest["manifest_digest"])


def _cmd_verify_manifest(args: argparse.Namespace) -> None:
    """Handle the ``verify-manifest`` CLI subcommand."""
    root = _resolve_root(args.root)
    evidence_dir = validate_path_within_root(args.evidence_dir, root=root, expect_dir=True, label="evidence_dir")
    manifest_path = validate_path_within_root(args.manifest, root=root, label="manifest")
    verify_qualification_manifest(
        manifest_path,
        evidence_dir=evidence_dir,
        expected_candidate_sha=args.expected_candidate_sha,
        expected_controller_sha=args.expected_controller_sha,
        expected_repository=args.expected_repository,
        expected_run_id=args.expected_run_id,
        expected_digest=args.expected_digest,
        expected_hardening_tier=args.expected_hardening_tier,
        require_passing_gates=not args.allow_failed_gates,
    )


def _cmd_build_hosted_bundle(args: argparse.Namespace) -> None:
    """Handle the ``build-hosted-bundle`` CLI subcommand."""
    root = _resolve_root(args.root)
    out_path = validate_path_within_root(args.output, root=root, allow_missing=True, label="output")
    all_gates_passed = parse_strict_bool(args.all_gates_passed, label="--all-gates-passed")
    payload = build_hosted_release_manifest(
        workspace_dir=root,
        candidate_sha=args.candidate_sha,
        controller_sha=args.controller_sha,
        repository=args.repository,
        qualifying_run_id=args.run_id,
        target_environment=args.target_environment,
        candidate_qualification_digest=args.candidate_qualification_digest,
        hardening_tier=args.hardening_tier,
        all_gates_passed=all_gates_passed,
    )
    try:
        out_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as exc:
        raise TrustBoundaryError("Failed to write hosted release manifest") from exc
    print(payload["hosted_bundle_digest"])


def _cmd_verify_seed_run(args: argparse.Namespace) -> None:
    """Handle the ``verify-seed-run`` CLI subcommand for staging-proof provenance."""
    root = _resolve_root(args.root)
    run_meta_path = validate_path_within_root(args.run_meta_json, root=root, label="run_meta_json")
    run_meta = load_json_no_duplicates(run_meta_path)
    seed_controller_sha = verify_seed_run_metadata(run_meta, expected_run_id=args.expected_run_id)
    if args.artifact_json:
        artifact_path = validate_path_within_root(args.artifact_json, root=root, label="artifact_json")
        artifact = load_json_no_duplicates(artifact_path)
        verify_seed_artifact_payload(
            artifact,
            expected_deployed_sha=args.expected_deployed_sha,
            expected_run_id=args.expected_run_id,
            expected_controller_sha=seed_controller_sha,
        )
    print(seed_controller_sha)


_CLI_HANDLERS: dict[str, Callable[[argparse.Namespace], None]] = {
    "validate-ref": _cmd_validate_ref,
    "validate-sha": _cmd_validate_sha,
    "match-target": _cmd_match_target,
    "validate-recovery-inputs": _cmd_validate_recovery_inputs,
    "build-manifest": _cmd_build_manifest,
    "verify-manifest": _cmd_verify_manifest,
    "build-hosted-bundle": _cmd_build_hosted_bundle,
    "verify-seed-run": _cmd_verify_seed_run,
}


def _add_manifest_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register manifest and hosted-bundle subcommands on the CLI parser."""
    p_build = sub.add_parser("build-manifest")
    p_build.add_argument("--root", default=None)
    p_build.add_argument("--output", required=True)
    p_build.add_argument("--evidence-dir", required=True)
    p_build.add_argument("--candidate-sha", required=True)
    p_build.add_argument("--controller-sha", required=True)
    p_build.add_argument("--repository", required=True)
    p_build.add_argument("--run-id", required=True)
    p_build.add_argument("--hardening-tier", required=True)
    p_build.add_argument("--strict-rc-gate", required=True)
    p_build.add_argument("--gate-outcome", action="append", default=[])
    p_build.add_argument("--file", dest="files", action="append", default=[])

    p_verify = sub.add_parser("verify-manifest")
    p_verify.add_argument("--root", default=None)
    p_verify.add_argument("--manifest", required=True)
    p_verify.add_argument("--evidence-dir", required=True)
    p_verify.add_argument("--expected-candidate-sha", required=True)
    p_verify.add_argument("--expected-controller-sha", required=True)
    p_verify.add_argument("--expected-repository", required=True)
    p_verify.add_argument("--expected-run-id", required=True)
    p_verify.add_argument("--expected-digest", required=True)
    p_verify.add_argument("--expected-hardening-tier", required=True)
    p_verify.add_argument("--allow-failed-gates", action="store_true")

    p_bundle = sub.add_parser("build-hosted-bundle")
    p_bundle.add_argument("--root", default=None)
    p_bundle.add_argument("--output", required=True)
    p_bundle.add_argument("--candidate-sha", required=True)
    p_bundle.add_argument("--controller-sha", required=True)
    p_bundle.add_argument("--repository", required=True)
    p_bundle.add_argument("--run-id", required=True)
    p_bundle.add_argument("--target-environment", required=True)
    p_bundle.add_argument("--candidate-qualification-digest", default="")
    p_bundle.add_argument("--hardening-tier", required=True)
    p_bundle.add_argument("--all-gates-passed", required=True)


def _build_cli_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for release-controller guard subcommands."""
    parser = argparse.ArgumentParser(description="Release-controller trust-boundary validation helper.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ref = sub.add_parser("validate-ref")
    p_ref.add_argument("--ref", required=True)
    p_ref.add_argument("--allowed", action="append", default=None)

    p_sha = sub.add_parser("validate-sha")
    p_sha.add_argument("--sha", required=True)
    p_sha.add_argument("--label", default="sha")

    p_target = sub.add_parser("match-target")
    p_target.add_argument("--secret-url", required=True)
    p_target.add_argument("--caller-url", default="")
    p_target.add_argument("--require-https", action="store_true")

    p_rec = sub.add_parser("validate-recovery-inputs")
    p_rec.add_argument("--timeout", required=True)
    p_rec.add_argument("--base-url-label", required=True)
    p_rec.add_argument("--base-url", default="")
    p_rec.add_argument("--scratch-rehearsal", default="false")

    p_seed = sub.add_parser("verify-seed-run")
    p_seed.add_argument("--root", default=None)
    p_seed.add_argument("--run-meta-json", required=True)
    p_seed.add_argument("--artifact-json", default=None)
    p_seed.add_argument("--expected-deployed-sha", default="")
    p_seed.add_argument("--expected-run-id", required=True)

    _add_manifest_subparsers(sub)
    return parser


def _cli() -> int:
    """CLI entrypoint for workflow controller steps."""
    parser = _build_cli_parser()
    args = parser.parse_args()
    try:
        _CLI_HANDLERS[args.command](args)
    except TrustBoundaryError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
