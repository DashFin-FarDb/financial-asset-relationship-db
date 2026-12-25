"""Manifest identity, flat evidence inventory, hosted bundle, and seed-run provenance helpers.

Split out from ``scripts/release_controller_guard.py`` so manifest verification,
flat publication-set enforcement, hosted bundle hashing, and staging-proof
seed-run provenance checks remain cohesive and low-complexity.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

try:
    from scripts.release_controller_paths import (
        TrustBoundaryError,
        _assert_safe_relative_path,
        compute_file_sha256,
        load_json_no_duplicates,
        validate_full_sha,
        validate_repository_slug,
        validate_run_id,
        validate_sha256_digest,
    )
except ModuleNotFoundError:
    from release_controller_paths import (  # type: ignore[no-redef]
        TrustBoundaryError,
        _assert_safe_relative_path,
        compute_file_sha256,
        load_json_no_duplicates,
        validate_full_sha,
        validate_repository_slug,
        validate_run_id,
        validate_sha256_digest,
    )

SUPPORTED_MANIFEST_VERSIONS = frozenset({"1", "2"})
CURRENT_MANIFEST_VERSION = "2"

MANDATORY_CANDIDATE_GATES = (
    "persistence",
    "restart",
    "recovery",
    "api",
    "security",
    "docs",
)
ALLOWED_CANDIDATE_GATES = frozenset((*MANDATORY_CANDIDATE_GATES, "hardening_tier"))
VALID_GATE_OUTCOMES = frozenset({"success", "failure", "cancelled", "skipped"})
VALID_HARDENING_TIERS = frozenset({"none", "P0", "P1", "P2", "P3"})
TIERED_HARDENING_GATES = frozenset({"P1", "P2", "P3"})

MANDATORY_CANDIDATE_FILES = frozenset(
    {
        "docs-readiness.json",
        "hardening-tier-output.json",
    }
)
_CANDIDATE_JUNIT_XML_RE = re.compile(r"^results-[A-Za-z0-9._-]+\.xml$")

MANDATORY_HOSTED_BUNDLE_FILES = (
    "readiness-output.json",
    "db-authz-output.json",
    "candidate-evidence/candidate-qualification.json",
    "candidate-evidence/docs-readiness.json",
    "candidate-evidence/hardening-tier-output.json",
)

APPROVED_STAGING_PROOF_WORKFLOW_PATH = ".github/workflows/relationship-assertion-staging-proof.yml"


def validate_candidate_evidence_filename(raw_name: str) -> str:
    """Enforce a flat, explicit allowed candidate evidence filename matching workflow upload paths."""
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise TrustBoundaryError("Candidate evidence filename must be a non-empty string")
    name = raw_name.strip()
    if "/" in name or "\\" in name or ".." in name or name in {".", ".."}:
        raise TrustBoundaryError(f"Candidate evidence filename must be flat without path separators: {name!r}")
    if name in MANDATORY_CANDIDATE_FILES or _CANDIDATE_JUNIT_XML_RE.fullmatch(name) is not None:
        return name
    raise TrustBoundaryError(f"Disallowed candidate evidence filename: {name!r}")


def compute_manifest_digest(manifest: Mapping[str, Any]) -> str:
    """Compute deterministic ``sha256:<hex>`` digest over canonicalized manifest JSON."""
    payload = {key: value for key, value in manifest.items() if key != "manifest_digest"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


def _validate_single_gate_entry(raw_key: Any, raw_val: Any) -> tuple[str, str]:
    """Validate one candidate gate name and outcome pair."""
    if not isinstance(raw_key, str) or not isinstance(raw_val, str):
        raise TrustBoundaryError("Manifest gate_outcomes keys and values must be strings")
    key = raw_key.strip()
    val = raw_val.strip().lower()
    if key not in ALLOWED_CANDIDATE_GATES:
        raise TrustBoundaryError(f"Unsupported candidate gate name: {key!r}")
    if val not in VALID_GATE_OUTCOMES:
        raise TrustBoundaryError(f"Unsupported gate outcome for {key!r}: {val!r}")
    return key, val


def _validate_gate_outcomes(gate_outcomes: Mapping[str, Any]) -> dict[str, str]:
    """Validate candidate gate outcomes against the allowed gate set, rejecting duplicate normalized keys."""
    if not isinstance(gate_outcomes, Mapping):
        raise TrustBoundaryError("Manifest gate_outcomes must be a mapping")
    normalized: dict[str, str] = {}
    for raw_key, raw_val in gate_outcomes.items():
        key, val = _validate_single_gate_entry(raw_key, raw_val)
        if key in normalized:
            raise TrustBoundaryError(f"Duplicate normalized gate outcome key: {key!r}")
        normalized[key] = val
    missing_gates = [g for g in MANDATORY_CANDIDATE_GATES if g not in normalized]
    if missing_gates:
        raise TrustBoundaryError(f"Missing mandatory candidate gate outcomes: {', '.join(missing_gates)}")
    return dict(sorted(normalized.items()))


def _candidate_gates_passed(gate_outcomes: Mapping[str, str], hardening_tier: str) -> bool:
    """Return True iff all mandatory candidate gates (and required tier gates) succeeded."""
    if any(gate_outcomes.get(gate) != "success" for gate in MANDATORY_CANDIDATE_GATES):
        return False
    if hardening_tier in TIERED_HARDENING_GATES and gate_outcomes.get("hardening_tier") != "success":
        return False
    return True


def _hash_candidate_evidence_files(evidence_dir: Path, evidence_files: Sequence[str]) -> dict[str, str]:
    """Validate flat allowed filenames, require mandatory candidate files, and compute file digests."""
    validated_names = sorted({validate_candidate_evidence_filename(raw_rel) for raw_rel in evidence_files})
    missing_mandatory = sorted(MANDATORY_CANDIDATE_FILES - set(validated_names))
    if missing_mandatory:
        raise TrustBoundaryError(f"Missing mandatory candidate evidence files: {', '.join(missing_mandatory)}")
    return {name: compute_file_sha256(_assert_safe_relative_path(evidence_dir, Path(name))) for name in validated_names}


def build_qualification_manifest(
    *,
    candidate_sha: str,
    controller_sha: str,
    repository: str,
    qualifying_run_id: str,
    hardening_tier: str,
    strict_rc_gate: bool,
    gate_outcomes: Mapping[str, str],
    evidence_dir: Path,
    evidence_files: Sequence[str],
) -> dict[str, Any]:
    """Build a preliminary candidate qualification manifest with per-file and overall SHA-256 digests.

    Candidate manifests execute on the candidate-controlled runner and therefore NEVER claim
    ``strict_approval_eligible=True``; failed candidate runs are preserved as diagnostic records.
    """
    if not isinstance(strict_rc_gate, bool):
        raise TrustBoundaryError("strict_rc_gate must be a boolean")
    norm_candidate = validate_full_sha(candidate_sha, label="candidate_sha")
    norm_controller = validate_full_sha(controller_sha, label="controller_sha")
    norm_repo = validate_repository_slug(repository, label="repository")
    norm_run_id = validate_run_id(qualifying_run_id, label="qualifying_run_id")
    if hardening_tier not in VALID_HARDENING_TIERS:
        raise TrustBoundaryError(f"Unsupported hardening_tier: {hardening_tier!r}")

    normalized_outcomes = _validate_gate_outcomes(gate_outcomes)
    gates_passed = _candidate_gates_passed(normalized_outcomes, hardening_tier)
    file_digests = _hash_candidate_evidence_files(evidence_dir, evidence_files)

    effective_strict = strict_rc_gate or hardening_tier != "none"
    evidence_class = "preliminary_candidate_qualification" if gates_passed else "failed_candidate_diagnostic"
    manifest: dict[str, Any] = {
        "manifest_version": CURRENT_MANIFEST_VERSION,
        "evidence_class": evidence_class,
        "candidate_provenance": "candidate_runner_preliminary_untrusted",
        "candidate_sha": norm_candidate,
        "controller_sha": norm_controller,
        "repository": norm_repo,
        "qualifying_run_id": norm_run_id,
        "hardening_tier": hardening_tier,
        "strict_rc_gate": strict_rc_gate,
        "effective_strict": effective_strict,
        "candidate_gates_passed": gates_passed,
        "strict_approval_eligible": False,
        "gate_outcomes": normalized_outcomes,
        "file_digests": file_digests,
    }
    manifest["manifest_digest"] = compute_manifest_digest(manifest)
    return manifest


def _assert_identity_match(actual: str, expected: str, field: str) -> None:
    """Raise ``TrustBoundaryError`` when an identity field does not equal its expected value."""
    if actual != expected:
        raise TrustBoundaryError(f"Manifest {field} mismatch")


def _verify_manifest_identity(
    manifest: Mapping[str, Any],
    *,
    expected_candidate_sha: str,
    expected_controller_sha: str,
    expected_repository: str,
    expected_run_id: str,
    expected_hardening_tier: str,
) -> str:
    """Verify manifest version and core identity bindings; return normalized hardening tier."""
    version = str(manifest.get("manifest_version", ""))
    if version not in SUPPORTED_MANIFEST_VERSIONS:
        raise TrustBoundaryError(f"Unsupported manifest_version: {version!r}")
    if expected_hardening_tier not in VALID_HARDENING_TIERS:
        raise TrustBoundaryError(f"Unsupported expected_hardening_tier: {expected_hardening_tier!r}")

    checks = (
        (
            validate_full_sha(str(manifest.get("candidate_sha", "")), label="manifest.candidate_sha"),
            validate_full_sha(expected_candidate_sha, label="expected_candidate_sha"),
            "candidate_sha",
        ),
        (
            validate_full_sha(str(manifest.get("controller_sha", "")), label="manifest.controller_sha"),
            validate_full_sha(expected_controller_sha, label="expected_controller_sha"),
            "controller_sha",
        ),
        (
            validate_repository_slug(str(manifest.get("repository", "")), label="manifest.repository").lower(),
            validate_repository_slug(expected_repository, label="expected_repository").lower(),
            "repository",
        ),
        (
            validate_run_id(str(manifest.get("qualifying_run_id", "")), label="manifest.qualifying_run_id"),
            validate_run_id(expected_run_id, label="expected_run_id"),
            "qualifying_run_id",
        ),
        (str(manifest.get("hardening_tier", "")), expected_hardening_tier, "hardening_tier"),
    )
    for actual, expected, field in checks:
        _assert_identity_match(actual, expected, field)
    return expected_hardening_tier


def _verify_manifest_bool_flags(manifest: Mapping[str, Any], hardening_tier: str) -> None:
    """Verify strict boolean types, non-eligibility of candidate manifests, and effective_strict consistency."""
    for bool_field in ("strict_rc_gate", "effective_strict", "strict_approval_eligible"):
        if not isinstance(manifest.get(bool_field), bool):
            raise TrustBoundaryError(f"Manifest {bool_field} must be a boolean")
    if manifest["strict_approval_eligible"] is not False:
        raise TrustBoundaryError("Candidate qualification manifest must never claim strict_approval_eligible=true")
    expected_effective_strict = manifest["strict_rc_gate"] or hardening_tier != "none"
    if manifest["effective_strict"] is not expected_effective_strict:
        raise TrustBoundaryError("Manifest effective_strict is inconsistent with strict_rc_gate and hardening_tier")


def _verify_manifest_gates_and_flags(
    manifest: Mapping[str, Any],
    *,
    hardening_tier: str,
    require_passing_gates: bool,
) -> None:
    """Validate boolean flags, non-eligibility of candidate manifests, and mandatory gate outcomes."""
    _verify_manifest_bool_flags(manifest, hardening_tier)
    normalized_outcomes = _validate_gate_outcomes(manifest.get("gate_outcomes", {}))
    passed = _candidate_gates_passed(normalized_outcomes, hardening_tier)
    if "candidate_gates_passed" in manifest:
        if not isinstance(manifest["candidate_gates_passed"], bool):
            raise TrustBoundaryError("Manifest candidate_gates_passed must be a boolean")
        if manifest["candidate_gates_passed"] is not passed:
            raise TrustBoundaryError("Manifest candidate_gates_passed is inconsistent with gate_outcomes")
    if require_passing_gates and not passed:
        raise TrustBoundaryError("Manifest mandatory candidate gates did not all pass")


def _verify_single_manifest_file(evidence_dir: Path, raw_rel: Any, raw_digest: Any) -> str:
    """Validate one file_digests entry against flat filename rules and actual file bytes."""
    if not isinstance(raw_rel, str) or not isinstance(raw_digest, str):
        raise TrustBoundaryError("Manifest file_digests entries must be strings")
    flat_name = validate_candidate_evidence_filename(raw_rel)
    expected_file_digest = validate_sha256_digest(raw_digest, label=f"file_digests[{flat_name}]")
    resolved = _assert_safe_relative_path(evidence_dir, Path(flat_name))
    if compute_file_sha256(resolved) != expected_file_digest:
        raise TrustBoundaryError(f"Evidence file digest mismatch for {flat_name}")
    return flat_name


def _verify_manifest_digest_and_files(
    manifest: Mapping[str, Any],
    *,
    evidence_dir: Path,
    expected_digest: str,
) -> None:
    """Verify manifest canonical SHA-256 digest and every listed flat evidence file digest."""
    norm_exp_digest = validate_sha256_digest(expected_digest, label="expected_digest")
    declared_digest = validate_sha256_digest(str(manifest.get("manifest_digest", "")), label="manifest.manifest_digest")
    computed_digest = compute_manifest_digest(manifest)
    if declared_digest != computed_digest or declared_digest != norm_exp_digest:
        raise TrustBoundaryError("Manifest artifact digest mismatch or tampering detected")

    file_digests = manifest.get("file_digests")
    if not isinstance(file_digests, dict) or not file_digests:
        raise TrustBoundaryError("Manifest file_digests must be a non-empty mapping")

    verified_names = {_verify_single_manifest_file(evidence_dir, rel, dig) for rel, dig in file_digests.items()}
    missing_mandatory = sorted(MANDATORY_CANDIDATE_FILES - verified_names)
    if missing_mandatory:
        raise TrustBoundaryError(f"Manifest missing mandatory candidate files: {', '.join(missing_mandatory)}")


def verify_qualification_manifest(
    manifest_path: Path,
    *,
    evidence_dir: Path,
    expected_candidate_sha: str,
    expected_controller_sha: str,
    expected_repository: str,
    expected_run_id: str,
    expected_digest: str,
    expected_hardening_tier: str,
    require_passing_gates: bool = True,
) -> dict[str, Any]:
    """Verify candidate qualification manifest provenance, gates, digest, and file integrity (fail closed)."""
    if manifest_path.is_symlink():
        raise TrustBoundaryError("Manifest path must not be a symlink")
    manifest = load_json_no_duplicates(manifest_path)
    actual_tier = _verify_manifest_identity(
        manifest,
        expected_candidate_sha=expected_candidate_sha,
        expected_controller_sha=expected_controller_sha,
        expected_repository=expected_repository,
        expected_run_id=expected_run_id,
        expected_hardening_tier=expected_hardening_tier,
    )
    _verify_manifest_gates_and_flags(
        manifest,
        hardening_tier=actual_tier,
        require_passing_gates=require_passing_gates,
    )
    _verify_manifest_digest_and_files(
        manifest,
        evidence_dir=evidence_dir,
        expected_digest=expected_digest,
    )
    return manifest


def _verify_and_record_candidate_entry(
    resolved_ws: Path,
    name: Any,
    digest: Any,
    bundle_files: dict[str, str],
    errors: list[str],
) -> str | None:
    """Validate and cross-check one candidate manifest file_digests entry against disk bytes."""
    if not isinstance(name, str) or not isinstance(digest, str):
        errors.append("invalid_candidate_file_digest_entry")
        return None
    try:
        flat_name = validate_candidate_evidence_filename(name)
        expected_digest = validate_sha256_digest(digest, label=f"file_digests[{flat_name}]")
    except TrustBoundaryError:
        errors.append(f"invalid_candidate_entry:candidate-evidence/{name}")
        return None

    rel_from_ws = f"candidate-evidence/{flat_name}"
    if rel_from_ws in bundle_files:
        if bundle_files[rel_from_ws] != expected_digest:
            errors.append(f"digest_mismatch:{rel_from_ws}")
        return flat_name

    try:
        actual = compute_file_sha256(_assert_safe_relative_path(resolved_ws, Path(rel_from_ws)))
    except TrustBoundaryError as exc:
        errors.append(f"missing_or_invalid:{rel_from_ws}:{exc}")
        return flat_name

    if actual != expected_digest:
        errors.append(f"digest_mismatch:{rel_from_ws}")
    bundle_files[rel_from_ws] = actual
    return flat_name


def _collect_candidate_manifest_files(
    resolved_ws: Path,
    manifest_path: Path,
    bundle_files: dict[str, str],
    errors: list[str],
) -> tuple[set[str], dict[str, Any] | None]:
    """Hash and cross-check every file declared in candidate-qualification.json against actual bytes."""
    expected_candidate_files: set[str] = {"candidate-qualification.json"}
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return expected_candidate_files, None
    try:
        cand_manifest = load_json_no_duplicates(manifest_path)
    except TrustBoundaryError as exc:
        errors.append(f"invalid_candidate_manifest:{exc}")
        return expected_candidate_files, None
    raw_digests = cand_manifest.get("file_digests")
    if not isinstance(raw_digests, dict):
        errors.append("missing_candidate_file_digests")
        return expected_candidate_files, cand_manifest

    for name, digest in sorted(raw_digests.items()):
        recorded = _verify_and_record_candidate_entry(resolved_ws, name, digest, bundle_files, errors)
        if recorded is not None:
            expected_candidate_files.add(recorded)

    missing_mandatory = sorted(MANDATORY_CANDIDATE_FILES - expected_candidate_files)
    for missing_name in missing_mandatory:
        errors.append(f"undeclared_mandatory_candidate_file:{missing_name}")
    return expected_candidate_files, cand_manifest


def _check_unexpected_candidate_entries(
    cand_dir: Path,
    expected_candidate_files: set[str],
    errors: list[str],
) -> None:
    """Reject symlinks and unlisted extra files inside candidate-evidence/."""
    if cand_dir.is_symlink():
        errors.append("symlink_candidate_evidence_dir")
        return
    if not cand_dir.is_dir():
        return
    for child in sorted(cand_dir.iterdir()):
        if child.is_symlink():
            errors.append(f"symlink_in_candidate_evidence:{child.name}")
        elif child.name not in expected_candidate_files:
            errors.append(f"unexpected_extra_file:candidate-evidence/{child.name}")


def _validate_candidate_digest_binding(
    candidate_qualification_digest: str,
    cand_manifest: dict[str, Any] | None,
    errors: list[str],
) -> str:
    """Validate candidate_qualification_digest syntax and equality to the actual candidate manifest digest."""
    try:
        norm_digest = validate_sha256_digest(candidate_qualification_digest, label="candidate_qualification_digest")
    except TrustBoundaryError:
        errors.append("invalid_or_missing_candidate_qualification_digest")
        return ""
    if cand_manifest is None:
        errors.append("missing_candidate_manifest_for_digest_binding")
        return norm_digest
    computed = compute_manifest_digest(cand_manifest)
    declared = str(cand_manifest.get("manifest_digest", "")).strip().lower()
    if norm_digest != computed or norm_digest != declared:
        errors.append("candidate_qualification_digest_mismatch")
    return norm_digest


def _collect_verified_bundle_inventory(
    workspace_dir: Path,
) -> tuple[dict[str, str], dict[str, Any] | None, list[str]]:
    """Hash all mandatory hosted/candidate files plus verified JUnit XMLs; report inventory errors."""
    errors: list[str] = []
    bundle_files: dict[str, str] = {}
    resolved_ws = workspace_dir.resolve(strict=True)

    for rel in MANDATORY_HOSTED_BUNDLE_FILES:
        try:
            resolved = _assert_safe_relative_path(resolved_ws, Path(rel))
            bundle_files[rel] = compute_file_sha256(resolved)
        except TrustBoundaryError as exc:
            errors.append(f"missing_or_invalid:{rel}:{exc}")

    cand_dir = resolved_ws / "candidate-evidence"
    expected_candidate_files, cand_manifest = _collect_candidate_manifest_files(
        resolved_ws,
        cand_dir / "candidate-qualification.json",
        bundle_files,
        errors,
    )
    _check_unexpected_candidate_entries(cand_dir, expected_candidate_files, errors)
    return dict(sorted(bundle_files.items())), cand_manifest, errors


def build_hosted_release_manifest(
    *,
    workspace_dir: Path,
    candidate_sha: str,
    controller_sha: str,
    repository: str,
    qualifying_run_id: str,
    target_environment: str,
    candidate_qualification_digest: str,
    hardening_tier: str,
    all_gates_passed: bool,
) -> dict[str, Any]:
    """Build the hosted release-evidence manifest and digest over the exact verified inventory.

    Because candidate gate outcomes currently originate from the candidate-controlled runner
    and live GitHub Actions OIDC/artifact provenance is not yet established locally,
    ``strict_approval_eligible`` remains ``False`` (non-qualifying) until an independent
    external qualification gate is verified.
    """
    norm_candidate = validate_full_sha(candidate_sha, label="candidate_sha")
    norm_controller = validate_full_sha(controller_sha, label="controller_sha")
    norm_repo = validate_repository_slug(repository, label="repository")
    norm_run_id = validate_run_id(qualifying_run_id, label="qualifying_run_id")
    if hardening_tier not in VALID_HARDENING_TIERS:
        raise TrustBoundaryError(f"Unsupported hardening_tier: {hardening_tier!r}")
    if not isinstance(all_gates_passed, bool):
        raise TrustBoundaryError("all_gates_passed must be a boolean")

    bundle_files, cand_manifest, inventory_errors = _collect_verified_bundle_inventory(workspace_dir)
    norm_cand_digest = _validate_candidate_digest_binding(
        candidate_qualification_digest, cand_manifest, inventory_errors
    )
    bundle_complete = len(inventory_errors) == 0
    effective_passed = all_gates_passed and bundle_complete

    hosted_bundle_digest = (
        "sha256:"
        + hashlib.sha256(json.dumps(bundle_files, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    )

    if not effective_passed:
        evidence_class = "failed_diagnostic_evidence"
    elif hardening_tier == "none":
        evidence_class = "soft_rehearsal_non_qualifying"
    else:
        evidence_class = "hosted_verification_pending_external_gate"

    return {
        "evidence_version": CURRENT_MANIFEST_VERSION,
        "evidence_class": evidence_class,
        "candidate_sha": norm_candidate,
        "controller_sha": norm_controller,
        "repository": norm_repo,
        "qualifying_run_id": norm_run_id,
        "target_environment": target_environment.strip(),
        "candidate_qualification_digest": norm_cand_digest,
        "hosted_bundle_digest": hosted_bundle_digest,
        "hosted_bundle_files": bundle_files,
        "bundle_complete": bundle_complete,
        "inventory_errors": inventory_errors,
        "hardening_tier": hardening_tier,
        "all_gates_passed": effective_passed,
        "strict_approval_eligible": False,
        "candidate_gate_provenance": "candidate_runner_untrusted_pending_independent_gate",
        "hosted_provenance_status": "non_qualifying_pending_independent_qualification_and_live_github_provenance",
    }


def verify_seed_run_metadata(
    run_meta: Mapping[str, Any],
    *,
    expected_run_id: str,
    expected_workflow_path: str = APPROVED_STAGING_PROOF_WORKFLOW_PATH,
) -> str:
    """Validate read-only GitHub Actions seed-run metadata and return its normalized controller SHA."""
    norm_expected_run_id = validate_run_id(expected_run_id, label="expected_run_id")
    actual_run_id = str(run_meta.get("id", "")).strip()
    if actual_run_id != norm_expected_run_id:
        raise TrustBoundaryError("Seed run metadata id mismatch or missing")
    if str(run_meta.get("path", "")).strip() != expected_workflow_path:
        raise TrustBoundaryError("Seed run did not execute the approved staging proof workflow")
    if str(run_meta.get("conclusion", "")).strip() != "success":
        raise TrustBoundaryError("Seed run did not conclude with success")
    if str(run_meta.get("head_branch", "")).strip() != "main":
        raise TrustBoundaryError("Seed run did not execute from refs/heads/main")
    return validate_full_sha(str(run_meta.get("head_sha", "")), label="seed_run.head_sha")


def _extract_seed_revision_and_scopes(payload: Mapping[str, Any]) -> tuple[Any, Any]:
    """Extract observed or raw revision hash and governed scopes from a seed-proof payload."""
    evidence = payload.get("evidence")
    observed = evidence.get("observed") if isinstance(evidence, Mapping) else None
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else {}
    revision = (observed.get("revision_hash") if isinstance(observed, Mapping) else None) or metadata.get(
        "raw_revision_hash"
    )
    scopes = (observed.get("governed_scopes") if isinstance(observed, Mapping) else None) or metadata.get(
        "raw_governed_scopes"
    )
    return revision, scopes


def verify_seed_artifact_payload(
    payload: Mapping[str, Any],
    *,
    expected_deployed_sha: str,
    expected_run_id: str,
    expected_controller_sha: str,
) -> None:
    """Validate downloaded seed staging-proof artifact bindings, revision evidence, and scopes."""
    metadata = payload.get("metadata")
    if not isinstance(metadata, Mapping):
        raise TrustBoundaryError("Seed artifact missing metadata object")

    norm_deployed = validate_full_sha(expected_deployed_sha, label="expected_deployed_sha")
    norm_controller = validate_full_sha(expected_controller_sha, label="expected_controller_sha")
    norm_run_id = validate_run_id(expected_run_id, label="expected_run_id")

    exact_checks = (
        (str(metadata.get("workflow", "")).strip(), "relationship-assertion-staging-proof", "workflow"),
        (str(metadata.get("mode", "")).strip(), "seed_and_publish", "mode"),
        (str(payload.get("status", "")).strip(), "passed", "status"),
        (
            validate_full_sha(str(metadata.get("controller_sha", "")), label="artifact.controller_sha"),
            norm_controller,
            "controller_sha",
        ),
        (
            validate_full_sha(str(metadata.get("deployed_sha", "")), label="artifact.deployed_sha"),
            norm_deployed,
            "deployed_sha",
        ),
        (str(metadata.get("github_run_id", "")).strip(), norm_run_id, "github_run_id"),
    )
    for actual, expected, field in exact_checks:
        if actual != expected:
            raise TrustBoundaryError(f"Seed artifact {field} mismatch")

    revision, scopes = _extract_seed_revision_and_scopes(payload)
    if not isinstance(revision, str) or not revision:
        raise TrustBoundaryError("Seed artifact missing non-empty string revision evidence")
    if not isinstance(scopes, list) or len(scopes) == 0:
        raise TrustBoundaryError("Seed artifact missing non-empty governed-scope baseline")
