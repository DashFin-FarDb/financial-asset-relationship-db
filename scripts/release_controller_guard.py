"""Shared stdlib-only release-controller trust-boundary and evidence provenance helpers.

Used by release-verification workflows and promotion verifiers to enforce:
- Approved dispatch ref validation (default: refs/heads/main only)
- Full 40-character hexadecimal Git SHA validation (rejecting branches/tags/short SHAs)
- Canonical HTTP(S) target-origin normalization and protected-target exact matching
- Deterministic SHA-256 manifest generation and fail-closed verification for
  candidate qualification artifacts passed across runner boundaries as data only.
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
_FORBIDDEN_ORIGIN_CHARS = frozenset({"@", "?", "#", ";"})

MANDATORY_CANDIDATE_GATES = (
    "persistence",
    "restart",
    "recovery",
    "api",
    "security",
)
VALID_HARDENING_TIERS = frozenset({"none", "P0", "P1", "P2", "P3"})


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


def validate_sha256_digest(value: str, *, label: str = "artifact_digest") -> str:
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
    if owner in {".", ".."} or repo in {".", ".."} or ".." in cleaned:
        raise TrustBoundaryError(f"{label} must not contain path traversal segments")
    return cleaned


def validate_run_id(value: str, *, current_run_id: str | None = None, label: str = "run_id") -> str:
    """Validate a positive numeric GitHub Actions run ID and optionally reject self-reference."""
    cleaned = value.strip() if isinstance(value, str) else ""
    if _POSITIVE_INT_RE.fullmatch(cleaned) is None:
        raise TrustBoundaryError(f"{label} must be a positive numeric GitHub Actions run ID")
    if current_run_id is not None and cleaned == current_run_id.strip():
        raise TrustBoundaryError(f"{label} must not equal the current workflow run ID")
    return cleaned


def normalize_canonical_origin(raw_url: str, *, require_https: bool = False) -> str | None:
    """Normalize ``scheme://host[:port]``, rejecting credentials, paths, queries, fragments, or bad IPv6."""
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
    if port is not None and not (1 <= port <= 65535):
        return None

    host = parsed.hostname.lower()
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return None
        formatted_host = f"[{host}]"
    else:
        formatted_host = host

    if port is not None and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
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
            raise TrustBoundaryError(
                "Caller-supplied base_url does not match the protected Environment target origin"
            )

    return canonical_secret


def _assert_safe_relative_path(base_dir: Path, rel_path: Path) -> Path:
    """Resolve a path under ``base_dir`` while rejecting traversal, symlinks, and non-regular files."""
    if rel_path.is_absolute() or any(part in ("", ".", "..") for part in rel_path.parts):
        raise TrustBoundaryError(f"Unsafe artifact path: {rel_path}")
    current = base_dir.resolve()
    for part in rel_path.parts:
        candidate = current / part
        if candidate.is_symlink():
            raise TrustBoundaryError(f"Symlink rejected in artifact path: {rel_path}")
        current = candidate
    st = os.lstat(current)
    if not stat.S_ISREG(st.st_mode):
        raise TrustBoundaryError(f"Artifact path is not a regular file: {rel_path}")
    return current


def compute_file_sha256(path: Path) -> str:
    """Compute canonical ``sha256:<hex>`` digest of a regular file."""
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            hasher.update(chunk)
    return f"sha256:{hasher.hexdigest()}"


def compute_manifest_digest(manifest: Mapping[str, Any]) -> str:
    """Compute deterministic ``sha256:<hex>`` digest over canonicalized manifest JSON."""
    payload = {key: value for key, value in manifest.items() if key != "manifest_digest"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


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
    """Build a versioned candidate qualification manifest with per-file and overall SHA-256 digests."""
    norm_candidate = validate_full_sha(candidate_sha, label="candidate_sha")
    norm_controller = validate_full_sha(controller_sha, label="controller_sha")
    norm_repo = validate_repository_slug(repository, label="repository")
    norm_run_id = validate_run_id(qualifying_run_id, label="qualifying_run_id")
    if hardening_tier not in VALID_HARDENING_TIERS:
        raise TrustBoundaryError(f"Unsupported hardening_tier: {hardening_tier!r}")

    file_digests: dict[str, str] = {}
    for raw_rel in sorted(set(evidence_files)):
        rel = Path(raw_rel)
        resolved = _assert_safe_relative_path(evidence_dir, rel)
        file_digests[rel.as_posix()] = compute_file_sha256(resolved)

    effective_strict = strict_rc_gate or hardening_tier != "none"
    manifest: dict[str, Any] = {
        "manifest_version": CURRENT_MANIFEST_VERSION,
        "candidate_sha": norm_candidate,
        "controller_sha": norm_controller,
        "repository": norm_repo,
        "qualifying_run_id": norm_run_id,
        "hardening_tier": hardening_tier,
        "strict_rc_gate": bool(strict_rc_gate),
        "effective_strict": effective_strict,
        "strict_approval_eligible": hardening_tier != "none",
        "gate_outcomes": {str(k): str(v) for k, v in sorted(gate_outcomes.items())},
        "file_digests": file_digests,
    }
    manifest["manifest_digest"] = compute_manifest_digest(manifest)
    return manifest


def _load_json_no_duplicates(path: Path) -> dict[str, Any]:
    """Load a JSON object from disk, rejecting duplicate keys."""
    duplicate_found = False

    def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal duplicate_found
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                duplicate_found = True
            out[k] = v
        return out

    try:
        parsed = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_pairs)
    except (OSError, json.JSONDecodeError) as exc:
        raise TrustBoundaryError(f"Malformed JSON manifest {path}: {exc}") from exc
    if duplicate_found:
        raise TrustBoundaryError(f"Manifest {path} contains duplicate JSON keys")
    if not isinstance(parsed, dict):
        raise TrustBoundaryError(f"Manifest {path} must be a JSON object")
    return parsed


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
) -> dict[str, Any]:
    """Verify candidate qualification manifest provenance, digest, and file integrity (fail closed)."""
    if manifest_path.is_symlink():
        raise TrustBoundaryError("Manifest path must not be a symlink")
    manifest = _load_json_no_duplicates(manifest_path)

    version = str(manifest.get("manifest_version", ""))
    if version not in SUPPORTED_MANIFEST_VERSIONS:
        raise TrustBoundaryError(f"Unsupported manifest_version: {version!r}")

    norm_exp_candidate = validate_full_sha(expected_candidate_sha, label="expected_candidate_sha")
    norm_exp_controller = validate_full_sha(expected_controller_sha, label="expected_controller_sha")
    norm_exp_repo = validate_repository_slug(expected_repository, label="expected_repository").lower()
    norm_exp_run = validate_run_id(expected_run_id, label="expected_run_id")
    norm_exp_digest = validate_sha256_digest(expected_digest, label="expected_digest")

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

    declared_digest = validate_sha256_digest(
        str(manifest.get("manifest_digest", "")), label="manifest.manifest_digest"
    )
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

    return manifest


def _cli() -> int:
    """CLI entrypoint for workflow controller steps."""
    parser = argparse.ArgumentParser(description="Release-controller trust-boundary validation helper.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ref = sub.add_parser("validate-ref")
    p_ref.add_argument("--ref", required=True)
    p_ref.add_argument("--allowed", action="append", default=["refs/heads/main"])

    p_sha = sub.add_parser("validate-sha")
    p_sha.add_argument("--sha", required=True)
    p_sha.add_argument("--label", default="sha")

    p_target = sub.add_parser("match-target")
    p_target.add_argument("--secret-url", required=True)
    p_target.add_argument("--caller-url", default="")
    p_target.add_argument("--require-https", action="store_true")

    p_build = sub.add_parser("build-manifest")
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
    p_verify.add_argument("--manifest", required=True)
    p_verify.add_argument("--evidence-dir", required=True)
    p_verify.add_argument("--expected-candidate-sha", required=True)
    p_verify.add_argument("--expected-controller-sha", required=True)
    p_verify.add_argument("--expected-repository", required=True)
    p_verify.add_argument("--expected-run-id", required=True)
    p_verify.add_argument("--expected-digest", required=True)
    p_verify.add_argument("--expected-hardening-tier", required=True)

    args = parser.parse_args()
    try:
        if args.command == "validate-ref":
            validate_approved_ref(args.ref, allowed_refs=tuple(dict.fromkeys(args.allowed)))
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
        elif args.command == "build-manifest":
            outcomes: dict[str, str] = {}
            for item in args.gate_outcome:
                if "=" not in item:
                    raise TrustBoundaryError(f"Invalid --gate-outcome value: {item!r}")
                key, val = item.split("=", 1)
                outcomes[key.strip()] = val.strip()
            manifest = build_qualification_manifest(
                candidate_sha=args.candidate_sha,
                controller_sha=args.controller_sha,
                repository=args.repository,
                qualifying_run_id=args.run_id,
                hardening_tier=args.hardening_tier,
                strict_rc_gate=args.strict_rc_gate.strip().lower() == "true",
                gate_outcomes=outcomes,
                evidence_dir=Path(args.evidence_dir),
                evidence_files=args.files,
            )
            out_path = Path(args.output)
            out_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(manifest["manifest_digest"])
        elif args.command == "verify-manifest":
            verify_qualification_manifest(
                Path(args.manifest),
                evidence_dir=Path(args.evidence_dir),
                expected_candidate_sha=args.expected_candidate_sha,
                expected_controller_sha=args.expected_controller_sha,
                expected_repository=args.expected_repository,
                expected_run_id=args.expected_run_id,
                expected_digest=args.expected_digest,
                expected_hardening_tier=args.expected_hardening_tier,
            )
    except TrustBoundaryError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
