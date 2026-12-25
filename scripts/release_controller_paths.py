"""Stdlib-only path, origin, SHA, digest, and safe JSON helpers for release controllers.

Split out from ``scripts/release_controller_guard.py`` so input/path/origin
validation stays cohesive, low-complexity, and independently testable.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_FULL_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_POSITIVE_INT_RE = re.compile(r"^[1-9]\d*$")
_TIMEOUT_RE = re.compile(r"^\d+(?:\.\d+)?$")
_BASE_URL_LABEL_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_FORBIDDEN_ORIGIN_CHARS = frozenset({"@", "?", "#", ";"})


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


def _has_traversal_segment(owner: str, repo: str, full_slug: str) -> bool:
    """Return True if an owner/repo slug contains dot-segment traversal."""
    return owner in {".", ".."} or repo in {".", ".."} or ".." in full_slug


def validate_repository_slug(value: str, *, label: str = "repository") -> str:
    """Validate a GitHub ``owner/repo`` repository slug."""
    cleaned = value.strip() if isinstance(value, str) else ""
    if _REPO_SLUG_RE.fullmatch(cleaned) is None:
        raise TrustBoundaryError(f"{label} must be a valid owner/repo slug")
    owner, repo = cleaned.split("/", 1)
    if _has_traversal_segment(owner, repo, cleaned):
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


def _clean_origin_text(raw_url: str) -> str | None:
    """Reject non-strings, whitespace/control characters, and forbidden origin delimiters."""
    if not isinstance(raw_url, str):
        return None
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ch in _FORBIDDEN_ORIGIN_CHARS for ch in cleaned):
        return None
    return cleaned


def _parse_origin_components(raw_url: str, *, require_https: bool) -> tuple[str, str, int | None] | None:
    """Parse and validate scheme, host, and optional port for a canonical HTTP(S) origin."""
    cleaned = _clean_origin_text(raw_url)
    if cleaned is None:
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


def _resolve_relative_under_root(raw_path: str | Path, resolved_root: Path, *, label: str) -> Path:
    """Convert ``raw_path`` to a relative path guaranteed to stay inside ``resolved_root``."""
    text = str(raw_path).strip()
    if not text or "\x00" in text:
        raise TrustBoundaryError(f"Invalid {label}")
    candidate = Path(text)
    if not candidate.is_absolute():
        return candidate
    try:
        return candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise TrustBoundaryError(f"{label} escapes allowed root directory") from exc


def _assert_path_stat(target: Path, *, allow_missing: bool, expect_dir: bool, label: str) -> Path:
    """Verify ``target`` is not a symlink and matches the expected file/directory type."""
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


def validate_path_within_root(
    raw_path: str | Path,
    *,
    root: Path,
    allow_missing: bool = False,
    expect_dir: bool = False,
    label: str = "path",
) -> Path:
    """Validate that a caller-supplied path stays strictly inside ``root`` without symlink traversal."""
    try:
        resolved_root = root.resolve(strict=True)
    except OSError as exc:
        raise TrustBoundaryError(f"Invalid root directory for {label}") from exc

    rel = _resolve_relative_under_root(raw_path, resolved_root, label=label)
    target = (
        resolved_root
        if (not rel.parts or rel == Path("."))
        else _assert_no_symlink_walk(resolved_root, rel, label=label)
    )
    return _assert_path_stat(target, allow_missing=allow_missing, expect_dir=expect_dir, label=label)


def _assert_safe_relative_path(base_dir: Path, rel_path: Path) -> Path:
    """Resolve a path under ``base_dir`` while rejecting traversal, symlinks, and non-regular files."""
    if rel_path.is_absolute() or any(part in ("", ".", "..") for part in rel_path.parts):
        raise TrustBoundaryError(f"Unsafe artifact path: {rel_path}")
    try:
        resolved_base = base_dir.resolve(strict=True)
    except OSError as exc:
        raise TrustBoundaryError("Evidence directory is missing or unreadable") from exc
    current = _assert_no_symlink_walk(resolved_base, rel_path, label="artifact")
    return _assert_path_stat(current, allow_missing=False, expect_dir=False, label=f"artifact {rel_path}")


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


def load_json_no_duplicates(path: Path) -> dict[str, Any]:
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
