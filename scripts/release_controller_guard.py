"""Shared stdlib-only release-controller trust-boundary and evidence provenance helpers.

Used by release-verification workflows and promotion verifiers to enforce:
- Approved dispatch ref validation (default: refs/heads/main only)
- Full 40-character hexadecimal Git SHA validation (rejecting branches/tags/short SHAs)
- Canonical HTTP(S) target-origin normalization and protected-target exact matching
- Deterministic SHA-256 manifest generation and fail-closed verification for
  candidate qualification artifacts passed across runner boundaries as data only
- Fail-closed hosted release-evidence bundle digesting over exact verified inventories.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import stat
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SUPPORTED_MANIFEST_VERSIONS = frozenset({"1", "2"})
CURRENT_MANIFEST_VERSION = "2"

_FULL_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_POSITIVE_INT_RE = re.compile(r"^[1-9][0-9]*$")
_TIMEOUT_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
_BASE_URL_LABEL_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_FORBIDDEN_ORIGIN_CHARS = frozenset({"@", "?", "#", ";"})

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
MANDATORY_HOSTED_BUNDLE_FILES = (
    "readiness-output.json",
    "db-authz-output.json",
    "candidate-evidence/candidate-qualification.json",
    "candidate-evidence/docs-readiness.json",
    "candidate-evidence/hardening-tier-output.json",
)


class TrustBoundaryError(ValueError):
    """Raised when a release-controller trust-boundary invariant is violated."""


def validate_approved_ref(ref: str, *, allowed_refs: Sequence[str] = ("refs/heads/main",)) -> str:
    """Validate that a workflow dispatch ref is in the explicit allowed-ref set."""
    cleaned = ref.strip() if isinstance(ref, str) else ""
    if not cleaned or cleaned not in allowed_refs:
        allowed_desc = ", ".join(allowed_refs)
        raise TrustBoundaryError(f"Dispatch ref {cleaned!r} is not allowed; expected one of: {allowed_desc}")
    return cleaned


def validate_full_sha(value: str, *, label: str = "sha") -> str:
    """Validate and normalize a full 40-character hexadecimal Git commit SHA."""
    cleaned = value.strip() if isinstance(value, str) else ""
    if _FULL_GIT_SHA_RE.fullmatch(cleaned) is None:
        raise TrustBoundaryError(f"{label} must be a full 40-character hexadecimal Git commit SHA")
    return cleaned.lower()


def validate_sha256_digest(value: str, *, label: str = "hosted_bundle_digest") -> str:
    """Validate a canonical ``sha256:<64-lowercase-hex>`` digest."""
    cleaned = value.strip().lower() if isinstance(value, str) else ""
    if _SHA256_DIGEST_RE.fullmatch(cleaned) is None:
        raise TrustBoundaryError(f"{label} must match sha256:<64-hex>")
    return cleaned


def validate_repository_slug(value: str, *, label: str = "repository") -> str:
    """Validate a GitHub ``owner/repo`` repository slug."""
    cleaned = value.strip() if isinstance(value, str) else ""
    if _REPO_SLUG_RE.fullmatch(cleaned) is None:
        raise TrustBoundaryError(f"{label} must be a valid owner/repo slug")
    owner, repo = cleaned.split("/", 1)
    if _has_traversal_segment(owner, repo, cleaned):
        raise TrustBoundaryError(f"{label} must not contain path traversal segments")
    return cleaned


def _has_traversal_segment(owner: str, repo: str, full_slug: str) -> bool:
    """Return True if an owner/repo slug contains dot-segment traversal."""
    return owner in {".", ".."} or repo in {".", ".."} or ".." in full_slug


def validate_run_id(value: str, *, current_run_id: str | None = None, label: str = "run_id") -> str:
    """Validate a positive numeric GitHub Actions run ID and optionally reject self-reference."""
    cleaned = value.strip() if isinstance(value, str) else ""
    if _POSITIVE_INT_RE.fullmatch(cleaned) is None:
        raise TrustBoundaryError(f"{label} must be a positive numeric GitHub Actions run ID")
    if current_run_id is not None and cleaned == current_run_id.strip():
        raise TrustBoundaryError(f"{label} must not equal the current workflow run ID")
    return cleaned


def parse_strict_bool(raw: str, *, label: str = "boolean") -> bool:
    """Parse an explicit ``true`` or ``false`` CLI boolean value; fail closed otherwise."""
    cleaned = raw.strip().lower() if isinstance(raw, str) else ""
    if cleaned == "true":
        return True
    if cleaned == "false":
        return False
    raise TrustBoundaryError(f"{label} must be explicitly 'true' or 'false'")


def validate_timeout_seconds(raw: str) -> str:
    """Validate a strictly positive finite timeout string in seconds."""
    cleaned = raw.strip() if isinstance(raw, str) else ""
    if _TIMEOUT_RE.fullmatch(cleaned) is None:
        raise TrustBoundaryError("timeout must be a positive number")
    value = float(cleaned)
    if value <= 0 or value == float("inf"):
        raise TrustBoundaryError("timeout must be a positive finite number")
    return cleaned


def validate_base_url_label(raw: str) -> str:
    """Validate an operator-safe base_url_label token."""
    cleaned = raw.strip() if isinstance(raw, str) else ""
    if _BASE_URL_LABEL_RE.fullmatch(cleaned) is None:
        raise TrustBoundaryError("base_url_label is invalid")
    return cleaned


def _parse_origin_components(raw_url: str, *, require_https: bool) -> tuple[str, str, int | None] | None:
    """Parse and validate scheme, host, and optional port for a canonical HTTP(S) origin."""
    if not isinstance(raw_url, str):
        return None
    cleaned = raw_url.strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return None
    if any(ch in cleaned for ch in _FORBIDDEN_ORIGIN_CHARS):
        return None
    try:
        parsed = urlparse(cleaned)
        port = parsed.port
    except ValueError:
        return None

    scheme = parsed.scheme.lower()
    allowed_schemes = {"https"} if require_https else {"http", "https"}
    if scheme not in allowed_schemes or not parsed.netloc or parsed.hostname is None:
        return None
    if parsed.path not in {"", "/"}:
        return None
    if port is not None and not 1 <= port <= 65535:
        return None
    return scheme, parsed.hostname.lower(), port


def _format_origin_host(host: str) -> str | None:
    """Validate IPv6 bracket formatting for an origin host."""
    if ":" not in host:
        return host
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        return None
    return f"[{host}]"


def _is_default_port(scheme: str, port: int) -> bool:
    """Return True when ``port`` is the default port for ``scheme``."""
    return (scheme == "https" and port == 443) or (scheme == "http" and port == 80)


def normalize_canonical_origin(raw_url: str, *, require_https: bool = False) -> str | None:
    """Normalize ``scheme://host[:port]``, rejecting credentials, paths, queries, fragments, or bad IPv6."""
    components = _parse_origin_components(raw_url, require_https=require_https)
    if components is None:
        return None
    scheme, host, port = components
    formatted_host = _format_origin_host(host)
    if formatted_host is None:
        return None
    if port is not None and not _is_default_port(scheme, port):
        return f"{scheme}://{formatted_host}:{port}"
    return f"{scheme}://{formatted_host}"


def verify_protected_target_url(
    secret_url: str,
    caller_url: str | None = None,
    *,
    require_https: bool = False,
) -> str:
    """Return the canonical protected target URL; fail closed if missing or overridden by caller."""
    canonical_secret = normalize_canonical_origin(secret_url, require_https=require_https)
    if canonical_secret is None:
        raise TrustBoundaryError("Protected target secret URL is missing or malformed")

    if caller_url is not None and caller_url.strip():
        canonical_caller = normalize_canonical_origin(caller_url, require_https=require_https)
        if canonical_caller is None or canonical_caller != canonical_secret:
            raise TrustBoundaryError("Caller-supplied base_url does not match the protected Environment target origin")

    return canonical_secret


def _assert_no_symlink_walk(root: Path, rel_path: Path, *, label: str) -> Path:
    """Walk ``rel_path`` under ``root`` rejecting traversal and symlinks at every segment."""
    if rel_path.is_absolute() or any(part in ("", ".", "..") for part in rel_path.parts):
        raise TrustBoundaryError(f"Unsafe {label} path")
    current = root
    for part in rel_path.parts:
        candidate = current / part
        try:
            is_link = candidate.is_symlink()
        except OSError as exc:
            raise TrustBoundaryError(f"Unreadable {label} path") from exc
        if is_link:
            raise TrustBoundaryError(f"Symlink rejected in {label} path")
        current = candidate
    return current


def validate_path_within_root(
    raw_path: str | Path,
    *,
    root: Path,
    allow_missing: bool = False,
    expect_dir: bool = False,
    label: str = "path",
) -> Path:
    """Validate that a caller-supplied path stays strictly inside ``root`` without symlink traversal."""
    text = str(raw_path).strip()
    if not text or "\x00" in text:
        raise TrustBoundaryError(f"Invalid {label}")
    try:
        resolved_root = root.resolve(strict=True)
    except OSError as exc:
        raise TrustBoundaryError(f"Invalid root directory for {label}") from exc

    candidate = Path(text)
    if candidate.is_absolute():
        try:
            rel = candidate.relative_to(resolved_root)
        except ValueError as exc:
            raise TrustBoundaryError(f"{label} escapes allowed root directory") from exc
    else:
        rel = candidate

    if not rel.parts or rel == Path("."):
        target = resolved_root
    else:
        target = _assert_no_symlink_walk(resolved_root, rel, label=label)

    try:
        st = os.lstat(target)
    except FileNotFoundError as exc:
        if allow_missing:
            return target
        raise TrustBoundaryError(f"Required {label} is missing") from exc
    except OSError as exc:
        raise TrustBoundaryError(f"Unreadable {label}") from exc

    if stat.S_ISLNK(st.st_mode):
        raise TrustBoundaryError(f"Symlink rejected for {label}")
    if expect_dir and not stat.S_ISDIR(st.st_mode):
        raise TrustBoundaryError(f"{label} must be a directory")
    if not expect_dir and not stat.S_ISREG(st.st_mode):
        raise TrustBoundaryError(f"{label} must be a regular file")
    return target


def _assert_safe_relative_path(base_dir: Path, rel_path: Path) -> Path:
    """Resolve a path under ``base_dir`` while rejecting traversal, symlinks, and non-regular files."""
    if rel_path.is_absolute() or any(part in ("", ".", "..") for part in rel_path.parts):
        raise TrustBoundaryError(f"Unsafe artifact path: {rel_path}")
    try:
        resolved_base = base_dir.resolve(strict=True)
    except OSError as exc:
        raise TrustBoundaryError("Evidence directory is missing or unreadable") from exc
    current = _assert_no_symlink_walk(resolved_base, rel_path, label="artifact")
    try:
        st = os.lstat(current)
    except OSError as exc:
        raise TrustBoundaryError(f"Artifact path missing or unreadable: {rel_path}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise TrustBoundaryError(f"Artifact path is not a regular file: {rel_path}")
    return current


def compute_file_sha256(path: Path) -> str:
    """Compute canonical ``sha256:<hex>`` digest of a regular file."""
    hasher = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                hasher.update(chunk)
    except OSError as exc:
        raise TrustBoundaryError("Failed to read artifact file for hashing") from exc
    return f"sha256:{hasher.hexdigest()}"


def compute_manifest_digest(manifest: Mapping[str, Any]) -> str:
    """Compute deterministic ``sha256:<hex>`` digest over canonicalized manifest JSON."""
    payload = {key: value for key, value in manifest.items() if key != "manifest_digest"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


def _validate_gate_outcomes(gate_outcomes: Mapping[str, Any]) -> dict[str, str]:
    """Validate candidate gate outcomes against the allowed gate set and outcome vocabulary."""
    if not isinstance(gate_outcomes, Mapping):
        raise TrustBoundaryError("Manifest gate_outcomes must be a mapping")
    normalized: dict[str, str] = {}
    for raw_key, raw_val in gate_outcomes.items():
        if not isinstance(raw_key, str) or not isinstance(raw_val, str):
            raise TrustBoundaryError("Manifest gate_outcomes keys and values must be strings")
        key = raw_key.strip()
        val = raw_val.strip().lower()
        if key not in ALLOWED_CANDIDATE_GATES:
            raise TrustBoundaryError(f"Unsupported candidate gate name: {key!r}")
        if val not in VALID_GATE_OUTCOMES:
            raise TrustBoundaryError(f"Unsupported gate outcome for {key!r}: {val!r}")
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

    file_digests: dict[str, str] = {}
    for raw_rel in sorted(set(evidence_files)):
        rel = Path(raw_rel)
        resolved = _assert_safe_relative_path(evidence_dir, rel)
        file_digests[rel.as_posix()] = compute_file_sha256(resolved)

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


def _load_json_no_duplicates(path: Path) -> dict[str, Any]:
    """Load a JSON object from disk, rejecting duplicate keys with bounded sanitized errors."""
    duplicate_found = False

    def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        """Collect JSON object key-value pairs while flagging duplicate keys."""
        nonlocal duplicate_found
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                duplicate_found = True
            out[k] = v
        return out

    try:
        raw_text = path.read_text(encoding="utf-8")
        parsed = json.loads(raw_text, object_pairs_hook=_pairs)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TrustBoundaryError("Malformed or unreadable JSON manifest") from exc
    if duplicate_found:
        raise TrustBoundaryError("Manifest contains duplicate JSON keys")
    if not isinstance(parsed, dict):
        raise TrustBoundaryError("Manifest must be a JSON object")
    return parsed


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

    norm_exp_candidate = validate_full_sha(expected_candidate_sha, label="expected_candidate_sha")
    norm_exp_controller = validate_full_sha(expected_controller_sha, label="expected_controller_sha")
    norm_exp_repo = validate_repository_slug(expected_repository, label="expected_repository").lower()
    norm_exp_run = validate_run_id(expected_run_id, label="expected_run_id")

    actual_candidate = validate_full_sha(str(manifest.get("candidate_sha", "")), label="manifest.candidate_sha")
    actual_controller = validate_full_sha(str(manifest.get("controller_sha", "")), label="manifest.controller_sha")
    actual_repo = validate_repository_slug(str(manifest.get("repository", "")), label="manifest.repository").lower()
    actual_run = validate_run_id(str(manifest.get("qualifying_run_id", "")), label="manifest.qualifying_run_id")
    actual_tier = str(manifest.get("hardening_tier", ""))

    if actual_candidate != norm_exp_candidate:
        raise TrustBoundaryError("Manifest candidate_sha mismatch")
    if actual_controller != norm_exp_controller:
        raise TrustBoundaryError("Manifest controller_sha mismatch")
    if actual_repo != norm_exp_repo:
        raise TrustBoundaryError("Manifest repository mismatch")
    if actual_run != norm_exp_run:
        raise TrustBoundaryError("Manifest qualifying_run_id mismatch")
    if actual_tier != expected_hardening_tier:
        raise TrustBoundaryError("Manifest hardening_tier mismatch")
    return actual_tier


def _verify_manifest_gates_and_flags(
    manifest: Mapping[str, Any],
    *,
    hardening_tier: str,
    require_passing_gates: bool,
) -> None:
    """Validate boolean flags, non-eligibility of candidate manifests, and mandatory gate outcomes."""
    for bool_field in ("strict_rc_gate", "effective_strict", "strict_approval_eligible"):
        if not isinstance(manifest.get(bool_field), bool):
            raise TrustBoundaryError(f"Manifest {bool_field} must be a boolean")

    if manifest["strict_approval_eligible"] is not False:
        raise TrustBoundaryError("Candidate qualification manifest must never claim strict_approval_eligible=true")

    expected_effective_strict = manifest["strict_rc_gate"] or hardening_tier != "none"
    if manifest["effective_strict"] is not expected_effective_strict:
        raise TrustBoundaryError("Manifest effective_strict is inconsistent with strict_rc_gate and hardening_tier")

    normalized_outcomes = _validate_gate_outcomes(manifest.get("gate_outcomes", {}))
    passed = _candidate_gates_passed(normalized_outcomes, hardening_tier)
    if "candidate_gates_passed" in manifest:
        if not isinstance(manifest["candidate_gates_passed"], bool):
            raise TrustBoundaryError("Manifest candidate_gates_passed must be a boolean")
        if manifest["candidate_gates_passed"] is not passed:
            raise TrustBoundaryError("Manifest candidate_gates_passed is inconsistent with gate_outcomes")

    if require_passing_gates and not passed:
        raise TrustBoundaryError("Manifest mandatory candidate gates did not all pass")


def _verify_manifest_digest_and_files(
    manifest: Mapping[str, Any],
    *,
    evidence_dir: Path,
    expected_digest: str,
) -> None:
    """Verify manifest canonical SHA-256 digest and every listed evidence file digest."""
    norm_exp_digest = validate_sha256_digest(expected_digest, label="expected_digest")
    declared_digest = validate_sha256_digest(str(manifest.get("manifest_digest", "")), label="manifest.manifest_digest")
    computed_digest = compute_manifest_digest(manifest)
    if declared_digest != computed_digest or declared_digest != norm_exp_digest:
        raise TrustBoundaryError("Manifest artifact digest mismatch or tampering detected")

    file_digests = manifest.get("file_digests")
    if not isinstance(file_digests, dict) or not file_digests:
        raise TrustBoundaryError("Manifest file_digests must be a non-empty mapping")

    for raw_rel, raw_digest in file_digests.items():
        if not isinstance(raw_rel, str) or not isinstance(raw_digest, str):
            raise TrustBoundaryError("Manifest file_digests entries must be strings")
        expected_file_digest = validate_sha256_digest(raw_digest, label=f"file_digests[{raw_rel}]")
        resolved = _assert_safe_relative_path(evidence_dir, Path(raw_rel))
        if compute_file_sha256(resolved) != expected_file_digest:
            raise TrustBoundaryError(f"Evidence file digest mismatch for {raw_rel}")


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
    manifest = _load_json_no_duplicates(manifest_path)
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
        cand_manifest = _load_json_no_duplicates(manifest_path)
    except TrustBoundaryError as exc:
        errors.append(f"invalid_candidate_manifest:{exc}")
        return expected_candidate_files, None
    raw_digests = cand_manifest.get("file_digests")
    if not isinstance(raw_digests, dict):
        errors.append("missing_candidate_file_digests")
        return expected_candidate_files, cand_manifest

    for name, digest in sorted(raw_digests.items()):
        if not isinstance(name, str) or not isinstance(digest, str):
            errors.append("invalid_candidate_file_digest_entry")
            continue
        try:
            expected_digest = validate_sha256_digest(digest, label=f"file_digests[{name}]")
        except TrustBoundaryError:
            errors.append(f"invalid_digest_format:candidate-evidence/{name}")
            continue
        expected_candidate_files.add(name)
        rel_from_ws = f"candidate-evidence/{name}"
        if rel_from_ws in bundle_files:
            if bundle_files[rel_from_ws] != expected_digest:
                errors.append(f"digest_mismatch:{rel_from_ws}")
            continue
        try:
            resolved = _assert_safe_relative_path(resolved_ws, Path(rel_from_ws))
            actual = compute_file_sha256(resolved)
            if actual != expected_digest:
                errors.append(f"digest_mismatch:{rel_from_ws}")
            bundle_files[rel_from_ws] = actual
        except TrustBoundaryError as exc:
            errors.append(f"missing_or_invalid:{rel_from_ws}:{exc}")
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
        norm_digest = validate_sha256_digest(
            candidate_qualification_digest, label="candidate_qualification_digest"
        )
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

    return parser


def _resolve_root(raw_root: str | None) -> Path:
    """Resolve the CLI root directory, defaulting to the current working directory."""
    return Path(raw_root).resolve(strict=True) if raw_root else Path.cwd().resolve(strict=True)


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


def _dispatch_cli(args: argparse.Namespace) -> None:
    """Dispatch parsed CLI arguments to the corresponding subcommand handler."""
    if args.command == "validate-ref":
        allowed = tuple(dict.fromkeys(args.allowed)) if args.allowed is not None else ("refs/heads/main",)
        validate_approved_ref(args.ref, allowed_refs=allowed)
    elif args.command == "validate-sha":
        print(validate_full_sha(args.sha, label=args.label))
    elif args.command == "match-target":
        print(
            verify_protected_target_url(
                args.secret_url,
                args.caller_url or None,
                require_https=args.require_https,
            )
        )
    elif args.command == "validate-recovery-inputs":
        _cmd_validate_recovery_inputs(args)
    elif args.command == "build-manifest":
        _cmd_build_manifest(args)
    elif args.command == "verify-manifest":
        _cmd_verify_manifest(args)
    elif args.command == "build-hosted-bundle":
        _cmd_build_hosted_bundle(args)


def _cli() -> int:
    """CLI entrypoint for workflow controller steps."""
    parser = _build_cli_parser()
    args = parser.parse_args()
    try:
        _dispatch_cli(args)
    except TrustBoundaryError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
