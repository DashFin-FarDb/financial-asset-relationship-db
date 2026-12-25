"""Staging promotion verification script."""

import argparse
import ipaddress
import json
import os
import re
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, TypedDict
from urllib.parse import urlparse

UTC = timezone.utc
DEFAULT_MAX_EVIDENCE_AGE_DAYS = 14
_PLACEHOLDER_OWNERS = frozenset({"", "tbd", "todo", "n/a", "none", "pending", "<owner>", "unknown"})
_TABLE_ROLE_PATTERN_TEMPLATE = r"^\s*\|\s*{role}\s*\|\s*([^|\n]+?)\s*\|"
_KV_ROLE_PATTERN_TEMPLATE = r"^\s*{role}\s*:\s*([^\n]+)$"
_CAPTURE_DATE_PATTERN = re.compile(
    r"(?:\*\*Evidence capture date:\*\*|evidence_capture_date\s*:)\s*(\d{4}-\d{2}-\d{2}(?:T[0-9:+-]+Z?)?)",
    re.IGNORECASE,
)
_EXPIRY_DATE_PATTERN = re.compile(
    r"(?:\*\*Evidence expiry date(?:\s*\(UTC\))?:\*\*|evidence_expires_at\s*:)\s*(\d{4}-\d{2}-\d{2}(?:T[0-9:+-]+Z?)?)",
    re.IGNORECASE,
)
_SOD_WAIVER_PATTERN = re.compile(r"^\s*sod_waiver\s*:\s*\S+", re.IGNORECASE | re.MULTILINE)
_FULL_GIT_SHA_PATTERN = re.compile(r"^[0-9a-fA-F]{40}$")
_SHA256_DIGEST_PATTERN = re.compile(r"^sha256:[0-9a-fA-F]{64}$")
_SUPPORTED_EVIDENCE_VERSIONS = frozenset({"1", "1.0", "2", "2.0"})
_REPO_SLUG_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TARGET_COMMIT_PATTERN = re.compile(
    r"(?:\*\*Target commit SHA:\*\*|target_commit_sha\s*:)\s*`?([^\s`|]+)`?",
    re.IGNORECASE,
)
_CONTROLLER_COMMIT_PATTERN = re.compile(
    r"(?:\*\*Controller commit SHA:\*\*|controller_commit_sha\s*:)\s*`?([^\s`|]+)`?",
    re.IGNORECASE,
)
_EVIDENCE_RECORD_SHA_PATTERN = re.compile(
    r"(?:\*\*Evidence record SHA:\*\*|evidence_record_sha\s*:)\s*`?([^\s`|]+)`?",
    re.IGNORECASE,
)
_HOSTED_BUNDLE_DIGEST_PATTERN = re.compile(
    r"(?:\*\*Hosted bundle digest:\*\*|hosted_bundle_digest\s*:)\s*`?([^\s`|]+)`?",
    re.IGNORECASE,
)
_CANDIDATE_DIGEST_PATTERN = re.compile(
    r"(?:\*\*Candidate qualification digest:\*\*|candidate_qualification_digest\s*:)\s*`?([^\s`|]+)`?",
    re.IGNORECASE,
)
_LEGACY_ARTIFACT_DIGEST_PATTERN = re.compile(
    r"(?:\*\*Artifact digest:\*\*|artifact_digest\s*:)\s*`?([^\s`|]+)`?",
    re.IGNORECASE,
)
_STRICT_ALLOWED_HARDENING_TIERS = frozenset({"p0", "p1", "p2", "p3"})
_STRICT_ELIGIBLE_PATTERN = re.compile(
    r"(?:\*\*Strict approval eligible:\*\*|strict_approval_eligible\s*:)\s*`?([^\s`|]+)`?",
    re.IGNORECASE,
)
_ALL_GATES_PASSED_PATTERN = re.compile(
    r"(?:\*\*All gates passed:\*\*|all_gates_passed\s*:)\s*`?([^\s`|]+)`?",
    re.IGNORECASE,
)
_HARDENING_TIER_PATTERN = re.compile(
    r"(?:\*\*Hardening tier:\*\*|hardening_tier\s*:)\s*`?([^\s`|]+)`?",
    re.IGNORECASE,
)
_EVIDENCE_VERSION_PATTERN = re.compile(
    r"(?:\*\*Evidence version:\*\*|evidence_version\s*:)\s*`?([^\s`|]+)`?",
    re.IGNORECASE,
)
_TARGET_ENV_PATTERN = re.compile(
    r"(?:\*\*Target environment:\*\*|target_environment\s*:)\s*`?([^\s`|]+)`?",
    re.IGNORECASE,
)
_TARGET_BASE_URL_PATTERN = re.compile(
    r"(?:\*\*Target base URL:\*\*|target_base_url\s*:)\s*`?([^\s`|]+)`?",
    re.IGNORECASE,
)
_QUALIFYING_RUN_URL_PATTERN = re.compile(
    r"(?:\*\*Qualifying run URL:\*\*|qualifying_run_url\s*:)\s*`?([^\s`|]+)`?",
    re.IGNORECASE,
)
_GITHUB_RUN_URL_ANY_PATTERN = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/actions/runs/([^\s)\]`\"']+)",
    re.IGNORECASE,
)
_FORBIDDEN_ORIGIN_CHARS = frozenset({"@", "?", "#", ";"})

REPO_ROOT = Path(__file__).resolve().parent.parent
DISTINCT_BOUNDARY_PATTERN = re.compile(
    "|".join(
        (
            r"\basset_graph_database_url\b[^\n]{0,80}\bdistinct\b",
            r"\bdistinct\b[^\n]{0,80}\basset_graph_database_url\b",
        )
    )
)


class JsonScanState(TypedDict):
    """Mutable scanner state used to extract brace-balanced JSON blocks."""

    start: int | None
    depth: int
    in_string: bool
    escaped: bool


def _check_provider_labels(content: str, missing: List[str]) -> None:
    """Check for provider and hosting labels."""
    if "supabase" not in content:
        missing.append("Supabase provider label")
    if "vercel mapping" not in content and "vercel project" not in content and "deployment url" not in content:
        missing.append("Vercel mapping (frontend/backend traffic)")


def _check_distinct_boundary(content: str, missing: List[str]) -> None:
    """Check for distinct graph boundary definitions."""
    distinct_confirmed = DISTINCT_BOUNDARY_PATTERN.search(content) is not None
    if not distinct_confirmed and "approved exception" not in content and "shared-boundary statement" not in content:
        missing.append("Distinct ASSET_GRAPH_DATABASE_URL boundary or approved exception")


def _check_coordination_boundary(content: str, missing: List[str]) -> None:
    """Check for coordination boundary definitions."""
    if (
        "coordination_database_url" not in content
        and "coordination shares" not in content
        and "shared-boundary statement" not in content
        and "fallback boundary" not in content
    ):
        missing.append("Coordination boundary or explicit shared-boundary statement")


def _check_database_boundaries(content: str, missing: List[str]) -> None:
    """Check for required database boundary definitions."""
    if not re.search(r"\bdatabase_url\b", content):
        missing.append("DATABASE_URL boundary confirmation")

    asset_graph_present = "asset_graph_database_url" in content
    if not asset_graph_present:
        missing.append("ASSET_GRAPH_DATABASE_URL boundary confirmation")
    else:
        _check_distinct_boundary(content, missing)
    _check_coordination_boundary(content, missing)


def _advance_json_scan(state: JsonScanState, char: str, index: int) -> tuple[int, int] | None:
    """Advance the JSON span scanner by one character."""
    if state["in_string"]:
        if state["escaped"]:
            state["escaped"] = False
        elif char == "\\":
            state["escaped"] = True
        elif char == '"':
            state["in_string"] = False
        return None

    if char == '"':
        state["in_string"] = True
        return None

    if char == "{":
        if state["depth"] == 0:
            state["start"] = index
        state["depth"] += 1
        return None

    if char == "}" and state["depth"] > 0:
        state["depth"] -= 1
        if state["depth"] == 0 and state["start"] is not None:
            start = state["start"]
            state["start"] = None
            return (start, index + 1)

    return None


def _extract_balanced_json_objects(source: str) -> List[str]:
    """Extract brace-balanced JSON object candidates from source text."""
    state: JsonScanState = {"start": None, "depth": 0, "in_string": False, "escaped": False}
    blocks: List[str] = []
    for index, char in enumerate(source):
        span = _advance_json_scan(state, char, index)
        if span is not None:
            blocks.append(source[span[0] : span[1]])
    return blocks


def _json_object_has_persistence_proof(data: dict[str, object]) -> bool:
    """Return whether a parsed JSON object contains the persistence proof fields."""
    observed_fields = data.get("observed_fields")
    if isinstance(observed_fields, dict):
        return (
            observed_fields.get("graph_persistence_configured") is True
            and observed_fields.get("graph.persistence_enabled") is True
            and observed_fields.get("graph.persistence_loaded") is True
            and observed_fields.get("graph.startup_source") == "persisted"
        )

    graph_data = data.get("graph")
    if isinstance(graph_data, dict):
        return (
            data.get("graph_persistence_configured") is True
            and graph_data.get("persistence_enabled") is True
            and graph_data.get("persistence_loaded") is True
            and graph_data.get("startup_source") == "persisted"
        )

    return False


def _parse_json_block(block: str) -> dict[str, object] | None:
    """Parse a JSON block and return a dict payload if it is valid."""
    try:
        data = json.loads(block)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _iter_parsed_json_blocks(content_raw: str) -> List[dict[str, object]]:
    """Extract and parse candidate JSON blocks from a blob of markdown text."""
    fenced_blocks = re.findall(r"```(?:json)?[ \t]*\n(.*?)```", content_raw, re.IGNORECASE | re.DOTALL)
    candidate_blocks: List[str] = []
    for fenced_block in fenced_blocks:
        candidate_blocks.extend(_extract_balanced_json_objects(fenced_block))
    if not candidate_blocks:
        candidate_blocks = _extract_balanced_json_objects(content_raw)

    parsed_blocks: List[dict[str, object]] = []
    for block in candidate_blocks:
        parsed_block = _parse_json_block(block)
        if parsed_block is not None:
            parsed_blocks.append(parsed_block)
    return parsed_blocks


def _repo_relative_evidence_path(evidence_file: str) -> Path:
    """Validate the caller-provided evidence path as a repo-relative path."""
    normalized = evidence_file.replace("\\", "/")
    candidate = Path(normalized)
    if candidate.is_absolute() or any(part in ("", ".", "..") for part in candidate.parts):
        print(f"Error: Invalid evidence file path {evidence_file}. Evidence must be a repo-relative path.")
        sys.exit(1)
    return candidate


def _open_repo_file_no_symlink(path: Path):
    """Open a file under the repo root without following symlinks."""
    repo_fd = os.open(REPO_ROOT, os.O_RDONLY | os.O_DIRECTORY)
    current_fd = repo_fd
    try:
        parts = path.parts
        for index, part in enumerate(parts):
            is_last = index == len(parts) - 1
            flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
            if not is_last:
                flags |= os.O_DIRECTORY
            next_fd = os.open(part, flags, dir_fd=current_fd)
            if current_fd != repo_fd:
                os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except Exception:
        if current_fd != repo_fd:
            os.close(current_fd)
        raise
    finally:
        os.close(repo_fd)


def _read_evidence_file(evidence_file: str) -> str:
    """Read an evidence file within the repo without following symlinks."""
    relative_path = _repo_relative_evidence_path(evidence_file)
    file_fd = _open_repo_file_no_symlink(relative_path)
    try:
        if not stat.S_ISREG(os.fstat(file_fd).st_mode):
            raise OSError(f"Evidence path {evidence_file} is not a regular file.")
        handle = os.fdopen(file_fd, "r", encoding="utf-8")
    except Exception:
        try:
            os.close(file_fd)
        except OSError:
            # Best-effort cleanup: ignore close errors so the original exception is re-raised.
            pass
        raise

    with handle:
        return handle.read()


def _check_persistence_proof(content_raw: str, missing: List[str]) -> None:
    """Check for durability/persistence proofs by parsing JSON payloads."""
    found_all_in_one = any(
        _json_object_has_persistence_proof(parsed_block) for parsed_block in _iter_parsed_json_blocks(content_raw)
    )

    if not found_all_in_one:
        missing.append(
            "Complete durable graph proof in a single JSON block (requires graph_persistence_configured, "
            "graph.persistence_enabled, graph.persistence_loaded, and graph.startup_source == 'persisted')"
        )

    content_lower = content_raw.lower()
    if (
        "durable preview" not in content_lower
        and "non-durable preview" not in content_lower
        and "preview durability label" not in content_lower
    ):
        missing.append("Durable/non-durable preview label")


def _check_urls(content: str, missing: List[str]) -> None:
    """Check for valid, specific URLs and reject generic Actions URLs."""
    if "/actions/runs/" not in content and "/artifacts/" not in content:
        missing.append("Specific workflow run URL or artifact URL")

    generic_actions_pattern = r"https://github\.com/[^/\s)]+/[^/\s)]+/actions(?!/runs/)(?:[^\s)]*)?"
    if re.search(generic_actions_pattern, content):
        missing.append("Generic Actions URLs are not allowed")


def _check_operational_evidence(content: str, missing: List[str]) -> None:
    """Check for smoke tests, ownership, and scanner summaries."""
    checks = [
        (("asset smoke evidence", "/api/assets?per_page=1"), "Asset smoke evidence"),
        (("hosted readiness",), "hosted readiness"),
        (("health json", "health.json"), "health JSON"),
        (
            ("named owners", "deploy operator", "promotion approver"),
            "Named owners (deploy, promotion, rollback, restore, persistence-verification)",
        ),
        (("scanner summary", "security scanner"), "Scanner summary"),
    ]
    for patterns, err_msg in checks:
        if not any(p in content for p in patterns):
            missing.append(err_msg)

    # Simple heuristic for unredacted secrets/tokens (allow common redaction markers)
    keywords = "|".join(["password", "secret", "token", "key"])
    secret_pattern = (
        rf"(?i)(?:\b|_)({keywords})(?:\b|_)['\"]?[ \t]*[:=][ \t]*['\"]?" r"(?![^\s]*?(?:redacted|x{4,}))[\S\*]{8,}"
    )
    if re.search(secret_pattern, content):
        missing.append("Non-redacted evidence found (secrets/tokens must be redacted)")


REQUIRED_HARDENING_IDS = (
    "H-P0-01",
    "H-P0-02",
    "H-P0-03",
    "H-P0-04",
    "H-P0-06",
)
TOPOLOGY_MARKER_PATTERN = re.compile(
    r"topology\s*:\s*jobs\s*=\s*asset_graph\s*;\s*locks\s*=\s*coordination",
    re.IGNORECASE,
)
# Bare PASS is rejected; require an opaque run/artifact reference after '|'.
# Capture a single non-space token (no reluctant quantifier / backtracking).
DB_AUTHZ_PASS_PATTERN = re.compile(
    r"^\s*db_authz\s*:\s*PASS\s*\|\s*(\S+)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
# Allowlist: run/artifact-shaped refs with a numeric id (>=3 digits). Rejects
# denylist-evading placeholders such as TBD/TODO/N/A and angle-bracket templates.
DB_AUTHZ_OPAQUE_REF_PATTERN = re.compile(
    r"^(?:"
    r"\d{6,}"  # bare GitHub Actions run id
    r"|run-\d{3,}"  # run-123
    r"|artifact-\d{3,}"  # artifact-456
    r"|[A-Za-z0-9][A-Za-z0-9._-]{0,64}-run-\d{3,}"  # 1506-run-123456
    r")$",
    re.IGNORECASE,
)
DB_AUTHZ_OPAQUE_REF_ERROR = (
    "db_authz opaque ref must match run-<digits>, artifact-<digits>, "
    "<prefix>-run-<digits>, or a numeric workflow run id (>=6 digits)"
)
HARDENING_IDS_LINE_PATTERN = re.compile(r"hardening_ids\s*:\s*([^\n]+)", re.IGNORECASE)
HARDENING_ID_TOKEN_PATTERN = re.compile(r"^H-P0-\d{2}$")


def _hardening_id_tokens(ids_blob: str) -> set[str]:
    """Split a hardening_ids value on commas and keep exact H-P0-NN tokens."""
    tokens: set[str] = set()
    for raw_token in ids_blob.split(","):
        # Drop trailing `# ...` comments on a comma segment before matching.
        without_comment = raw_token.split("#", 1)[0]
        token = without_comment.strip().upper()
        if HARDENING_ID_TOKEN_PATTERN.fullmatch(token):
            tokens.add(token)
    return tokens


def _check_hardening_ids(content: str, missing: List[str]) -> None:
    """Require the P0 hardening_ids marker with exact foundation IDs."""
    ids_match = HARDENING_IDS_LINE_PATTERN.search(content)
    if ids_match is None:
        missing.append("hardening_ids marker with P0 foundation IDs")
        return
    ids_tokens = _hardening_id_tokens(ids_match.group(1))
    missing_ids = [item_id for item_id in REQUIRED_HARDENING_IDS if item_id not in ids_tokens]
    if missing_ids:
        missing.append("hardening_ids missing required IDs: " + ", ".join(missing_ids))


def _check_hardening_topology(content: str, missing: List[str]) -> None:
    """Require the jobs/locks topology marker."""
    if TOPOLOGY_MARKER_PATTERN.search(content) is None:
        missing.append("topology: jobs=asset_graph; locks=coordination")


def _check_hardening_db_authz(content: str, missing: List[str]) -> None:
    """Require db_authz PASS with an allowlisted opaque run/artifact ref."""
    authz_match = DB_AUTHZ_PASS_PATTERN.search(content)
    if authz_match is None:
        missing.append("db_authz: PASS|<opaque-ref> (bare PASS is not accepted)")
        return
    opaque_ref = authz_match.group(1).strip()
    if DB_AUTHZ_OPAQUE_REF_PATTERN.fullmatch(opaque_ref) is None:
        missing.append(DB_AUTHZ_OPAQUE_REF_ERROR)


def _check_hardening_foundation(content: str, missing: List[str]) -> None:
    """Check P0 hardening backlog markers required for staging promotion."""
    _check_hardening_ids(content, missing)
    _check_hardening_topology(content, missing)
    _check_hardening_db_authz(content, missing)


def _extract_named_role(content: str, table_label: str, kv_key: str) -> str | None:
    """Extract a named owner from either the sign-off Markdown table or a key-value marker."""
    table_match = re.search(
        _TABLE_ROLE_PATTERN_TEMPLATE.format(role=re.escape(table_label)),
        content,
        re.IGNORECASE | re.MULTILINE,
    )
    if table_match is not None:
        raw = table_match.group(1).strip().strip("`*@ ")
        if raw.lower() not in _PLACEHOLDER_OWNERS:
            return raw

    kv_match = re.search(
        _KV_ROLE_PATTERN_TEMPLATE.format(role=re.escape(kv_key)),
        content,
        re.IGNORECASE | re.MULTILINE,
    )
    if kv_match is not None:
        raw = kv_match.group(1).strip().strip("`*@ ")
        if raw.lower() not in _PLACEHOLDER_OWNERS:
            return raw
    return None


def _parse_iso_utc(raw: str) -> datetime | None:
    """Parse an ISO date (YYYY-MM-DD) or ISO-8601 datetime into a UTC-aware datetime."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # Date-only values expire at end of UTC day; datetimes default to UTC
        if len(raw.strip()) == 10:
            parsed = parsed.replace(hour=23, minute=59, second=59, tzinfo=UTC)
        else:
            parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _normalize_sod_identity(identity: str) -> str:
    """Canonicalize an operator/approver handle so '@Alice' and 'alice' compare equal."""
    return identity.strip().lstrip("@").lower()


def check_separation_of_duties(
    content_raw: str,
    missing: List[str],
    *,
    require_explicit: bool = False,
) -> None:
    """Enforce separation of duties between Deploy operator and Promotion approver (H-P3-05)."""
    deploy_operator = _extract_named_role(content_raw, "Deploy operator", "deploy_operator")
    promotion_approver = _extract_named_role(content_raw, "Promotion approver", "promotion_approver")

    if require_explicit:
        if not deploy_operator:
            missing.append("Separation of duties (H-P3-05): named Deploy operator is required")
        if not promotion_approver:
            missing.append("Separation of duties (H-P3-05): named Promotion approver is required")
        if not deploy_operator or not promotion_approver:
            return

    if (
        deploy_operator
        and promotion_approver
        and _normalize_sod_identity(deploy_operator) == _normalize_sod_identity(promotion_approver)
    ):
        if require_explicit or _SOD_WAIVER_PATTERN.search(content_raw) is None:
            missing.append(
                "Separation of duties (H-P3-05): Deploy operator and Promotion approver must be distinct individuals"
            )


def _is_date_only_iso(raw: str) -> bool:
    """Return True when ``raw`` is a YYYY-MM-DD date without a time component."""
    return len(raw.strip()) == 10 and "T" not in raw and " " not in raw


def check_evidence_expiry(
    content_raw: str,
    missing: List[str],
    *,
    require_explicit: bool = False,
    max_age_days: int = DEFAULT_MAX_EVIDENCE_AGE_DAYS,
    now: datetime | None = None,
) -> None:
    """Enforce evidence packet expiry, accurate future-date rejection, and maximum capture age (H-P3-05)."""
    current_time = now.astimezone(UTC) if now is not None else datetime.now(UTC)

    expiry_match = _EXPIRY_DATE_PATTERN.search(content_raw)
    capture_match = _CAPTURE_DATE_PATTERN.search(content_raw)
    expiry_dt: datetime | None = None
    capture_dt: datetime | None = None

    if expiry_match is not None:
        expiry_dt = _parse_iso_utc(expiry_match.group(1))
        if expiry_dt is None:
            missing.append("Evidence expiry (H-P3-05): unparseable evidence_expires_at date")
        elif expiry_dt < current_time:
            missing.append(f"Evidence expiry (H-P3-05): evidence packet expired on {expiry_match.group(1)}")

    if capture_match is not None:
        raw_capture = capture_match.group(1).strip()
        capture_dt = _parse_iso_utc(raw_capture)
        if capture_dt is None:
            missing.append("Evidence expiry (H-P3-05): unparseable Evidence capture date")
        else:
            is_future = (
                capture_dt.date() > current_time.date() if _is_date_only_iso(raw_capture) else capture_dt > current_time
            )
            if is_future:
                missing.append(f"Evidence expiry (H-P3-05): evidence capture date {raw_capture} is in the future")
            elif current_time - capture_dt > timedelta(days=max_age_days):
                missing.append(
                    f"Evidence expiry (H-P3-05): evidence capture date {raw_capture} "
                    f"exceeds maximum age of {max_age_days} days"
                )

    if expiry_dt is not None and capture_dt is not None:
        if expiry_dt < capture_dt:
            missing.append("Evidence expiry (H-P3-05): expiry date precedes capture date")
        elif require_explicit and (expiry_dt - capture_dt) > timedelta(days=max_age_days):
            missing.append(f"Evidence expiry (H-P3-05): expiry window exceeds maximum allowed {max_age_days} days")

    if require_explicit:
        if capture_match is None:
            missing.append("Evidence expiry (H-P3-05): Evidence capture date is required")
        if expiry_match is None:
            missing.append("Evidence expiry (H-P3-05): evidence_expires_at / Evidence expiry date is required")


def _parse_json_block_unique_keys(block: str) -> tuple[dict[str, object] | None, bool]:
    """Parse JSON block rejecting duplicate keys; return ``(data, has_duplicate_keys)``."""
    duplicate_found = False

    def _check_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        """Collect JSON object key-value pairs while flagging duplicate keys."""
        nonlocal duplicate_found
        result: dict[str, object] = {}
        for k, v in pairs:
            if k in result:
                duplicate_found = True
            result[k] = v
        return result

    try:
        data = json.loads(block, object_pairs_hook=_check_pairs)
    except json.JSONDecodeError:
        return None, False
    if not isinstance(data, dict):
        return None, False
    return data, duplicate_found


def _iter_parsed_json_blocks_with_dup_flag(content_raw: str) -> List[tuple[dict[str, object], bool]]:
    """Extract candidate JSON blocks along with whether each block had duplicate keys."""
    fenced_blocks = re.findall(r"```(?:json)?[ \t]*\n(.*?)```", content_raw, re.IGNORECASE | re.DOTALL)
    candidate_blocks: List[str] = []
    for fenced_block in fenced_blocks:
        candidate_blocks.extend(_extract_balanced_json_objects(fenced_block))
    if not candidate_blocks:
        candidate_blocks = _extract_balanced_json_objects(content_raw)

    parsed_blocks: List[tuple[dict[str, object], bool]] = []
    for block in candidate_blocks:
        parsed_block, has_dups = _parse_json_block_unique_keys(block)
        if parsed_block is not None:
            parsed_blocks.append((parsed_block, has_dups))
    return parsed_blocks


def _normalize_target_base_url(raw_url: str) -> str | None:
    """Normalize a canonical origin ``scheme://host[:port]``, rejecting credentials/query/fragment/multi-slash/ambiguous IPv6."""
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
    if scheme not in {"http", "https"} or not parsed.netloc or parsed.hostname is None:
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


def _extract_single_marker(
    content_raw: str,
    pattern: re.Pattern[str],
    label: str,
    missing: List[str],
) -> str | None:
    """Extract a unique non-placeholder marker; record a failure on conflicting or duplicate markers."""
    matches = [m.group(1).strip().strip("`*@ ") for m in pattern.finditer(content_raw)]
    cleaned = [val for val in matches if val and val.lower() not in _PLACEHOLDER_OWNERS]
    unique_lower = {val.lower(): val for val in cleaned}
    if len(unique_lower) > 1:
        missing.append(f"Target identity: conflicting {label} markers found")
        return None
    if len(cleaned) > 1:
        missing.append(f"Target identity: duplicate {label} markers found")
        return None
    if not cleaned:
        return None
    return cleaned[0]


def _check_sha_marker(
    actual_val: str | None,
    expected_val: str | None,
    *,
    label: str,
    required: bool,
    missing: List[str],
) -> None:
    """Validate a 40-char Git SHA marker against syntax and an optional expected SHA."""
    if expected_val is not None and _FULL_GIT_SHA_PATTERN.fullmatch(expected_val.strip()) is None:
        missing.append(f"Target identity: expected {label} must be a full 40-character hex Git SHA")
        return
    if actual_val is None:
        if required:
            missing.append(f"Target identity: {label} (full 40-character Git SHA) is required")
    elif _FULL_GIT_SHA_PATTERN.fullmatch(actual_val) is None:
        missing.append(f"Target identity: {label} must be a full 40-character hex Git SHA")
    elif expected_val is not None and actual_val.lower() != expected_val.strip().lower():
        missing.append(f"Target identity: {label} {actual_val} does not match expected {label} {expected_val.strip()}")


def _check_digest_marker(
    digest_val: str | None,
    expected_digest: str | None,
    *,
    label: str,
    required: bool,
    missing: List[str],
) -> None:
    """Validate a SHA-256 digest marker against syntax and an optional expected digest."""
    if expected_digest is not None and _SHA256_DIGEST_PATTERN.fullmatch(expected_digest.strip()) is None:
        missing.append(f"Target identity: expected_{label} must match sha256:<64-hex>")
        return
    if digest_val is None:
        if required:
            missing.append(f"Target identity: {label} (sha256:<64-hex>) is required")
    elif _SHA256_DIGEST_PATTERN.fullmatch(digest_val) is None:
        missing.append(f"Target identity: {label} must match sha256:<64-hex>")
    elif expected_digest is not None and digest_val.lower() != expected_digest.strip().lower():
        missing.append(f"Target identity: {label} {digest_val} does not match expected {expected_digest.strip()}")


def _check_evidence_version(content_raw: str, *, require_explicit: bool, missing: List[str]) -> None:
    """Require supported evidence_version in strict mode and reject unsupported versions whenever declared."""
    version_val = _extract_single_marker(content_raw, _EVIDENCE_VERSION_PATTERN, "evidence_version", missing)
    if version_val is None:
        if require_explicit:
            missing.append("Target identity: evidence_version is required in required mode")
        return
    if version_val.lower() not in _SUPPORTED_EVIDENCE_VERSIONS:
        missing.append(f"Target identity: unsupported evidence_version {version_val!r}")


def _normalize_tier_token(raw: str) -> str:
    """Normalize a hardening_tier token by stripping Markdown and trailing punctuation."""
    return raw.strip().strip("`*@ ,.;:").lower()


def _check_eligibility_markers(
    content_raw: str,
    missing: List[str],
) -> tuple[str | None, str | None, set[str]]:
    """Validate Markdown eligibility markers and return (strict_val, gates_val, normalized_tiers)."""
    strict_val = _extract_single_marker(content_raw, _STRICT_ELIGIBLE_PATTERN, "strict_approval_eligible", missing)
    gates_val = _extract_single_marker(content_raw, _ALL_GATES_PASSED_PATTERN, "all_gates_passed", missing)
    tier_matches = [_normalize_tier_token(m.group(1)) for m in _HARDENING_TIER_PATTERN.finditer(content_raw)]

    valid_tiers: set[str] = set()
    for tier in tier_matches:
        if tier == "none":
            missing.append("Target identity: soft rehearsal (hardening_tier=none) cannot satisfy strict promotion")
        elif tier not in _STRICT_ALLOWED_HARDENING_TIERS:
            missing.append(f"Target identity: unsupported hardening_tier {tier!r} (allowed: P0-P3)")
        else:
            valid_tiers.add(tier)

    if len(valid_tiers) > 1:
        missing.append("Target identity: conflicting hardening_tier markers found")
    if strict_val is not None and strict_val.lower() != "true":
        missing.append("Target identity: strict_approval_eligible must be true (failed/non-qualifying run rejected)")
    if gates_val is not None and gates_val.lower() != "true":
        missing.append("Target identity: all_gates_passed must be true (failed/non-qualifying run rejected)")
    return strict_val, gates_val, valid_tiers


def _check_json_bool_flag(
    block: dict[str, object],
    field: str,
    seen_values: set[bool],
    missing: List[str],
) -> None:
    """Validate a strict boolean eligibility field in an embedded JSON block."""
    if field not in block:
        return
    val = block[field]
    if not isinstance(val, bool):
        missing.append(f"Target identity: embedded JSON {field} must be a boolean")
        return
    seen_values.add(val)
    if val is False:
        missing.append(f"Target identity: embedded JSON {field} is false")


def _check_json_hardening_tier(
    block: dict[str, object],
    json_tiers: set[str],
    missing: List[str],
) -> None:
    """Validate an embedded JSON ``hardening_tier`` field against the strict P0-P3 allowlist."""
    if "hardening_tier" not in block:
        return
    tier_json = block["hardening_tier"]
    if not isinstance(tier_json, str) or not tier_json.strip():
        missing.append("Target identity: embedded JSON hardening_tier must be a non-empty string")
        return
    norm_tier = _normalize_tier_token(tier_json)
    if norm_tier == "none":
        missing.append("Target identity: embedded JSON hardening_tier=none cannot satisfy strict promotion")
    elif norm_tier not in _STRICT_ALLOWED_HARDENING_TIERS:
        missing.append(f"Target identity: embedded JSON unsupported hardening_tier {norm_tier!r}")
    else:
        json_tiers.add(norm_tier)


def _check_contradictory_json_sets(
    strict_vals: set[bool],
    gates_vals: set[bool],
    json_tiers: set[str],
    missing: List[str],
) -> None:
    """Record failures when multiple embedded JSON blocks disagree on eligibility or tier."""
    for seen, field in (
        (strict_vals, "strict_approval_eligible"),
        (gates_vals, "all_gates_passed"),
        (json_tiers, "hardening_tier"),
    ):
        if len(seen) > 1:
            missing.append(f"Target identity: contradictory embedded JSON {field} values")


def _check_eligibility_json_blocks(
    content_raw: str,
    missing: List[str],
) -> tuple[bool, bool, set[str]]:
    """Validate eligibility fields across all embedded JSON blocks, rejecting duplicates and contradictions."""
    strict_vals: set[bool] = set()
    gates_vals: set[bool] = set()
    json_tiers: set[str] = set()

    for block, has_dups in _iter_parsed_json_blocks_with_dup_flag(content_raw):
        if has_dups:
            missing.append("Target identity: embedded JSON block must not contain duplicate keys")
            continue
        _check_json_bool_flag(block, "strict_approval_eligible", strict_vals, missing)
        _check_json_bool_flag(block, "all_gates_passed", gates_vals, missing)
        _check_json_hardening_tier(block, json_tiers, missing)

    _check_contradictory_json_sets(strict_vals, gates_vals, json_tiers, missing)
    return (strict_vals == {True}), (gates_vals == {True}), json_tiers


def _check_qualifying_eligibility(content_raw: str, *, require_explicit: bool, missing: List[str]) -> None:
    """Reject failed, duplicate-key, contradictory, or soft-rehearsal evidence; require explicit flags in strict mode.

    Note: this validates evidence-record assertions against controller expectations only.
    Live GitHub Actions run/artifact OIDC provenance and authenticated Environment approvals
    remain separately verified hosted release gates.
    """
    strict_val, gates_val, marker_tiers = _check_eligibility_markers(content_raw, missing)
    json_strict_true, json_gates_true, json_tiers = _check_eligibility_json_blocks(content_raw, missing)

    if marker_tiers and json_tiers and marker_tiers != json_tiers:
        missing.append("Target identity: hardening_tier marker disagrees with embedded JSON hardening_tier")

    strict_marker_true = strict_val is not None and strict_val.lower() == "true"
    gates_marker_true = gates_val is not None and gates_val.lower() == "true"
    if require_explicit and not (strict_marker_true or json_strict_true):
        missing.append("Target identity: strict_approval_eligible=true is required in required mode")
    if require_explicit and not (gates_marker_true or json_gates_true):
        missing.append("Target identity: all_gates_passed=true is required in required mode")


def _check_target_commit(
    commit_val: str | None,
    expected_commit: str | None,
    need_commit: bool,
    missing: List[str],
) -> None:
    """Validate declared target_commit_sha against full 40-hex syntax and expected commit."""
    if expected_commit is not None and _FULL_GIT_SHA_PATTERN.fullmatch(expected_commit.strip()) is None:
        missing.append("Target identity: expected_commit must be a full 40-character hex Git SHA")
        return
    if commit_val is None:
        if need_commit:
            missing.append("Target identity: target_commit_sha (full 40-character Git SHA) is required")
    elif _FULL_GIT_SHA_PATTERN.fullmatch(commit_val) is None:
        missing.append("Target identity: target_commit_sha must be a full 40-character hex Git SHA")
    elif expected_commit is not None and commit_val.lower() != expected_commit.strip().lower():
        missing.append(
            f"Target identity: target_commit_sha {commit_val} does not match expected commit {expected_commit.strip()}"
        )


def _check_run_provenance(
    content_raw: str,
    expected_repository: str | None,
    expected_run_id: str | None,
    missing: List[str],
) -> None:
    """Verify repository and evidence-producing run ID without allowing mixed/malformed/foreign runs."""
    expected_repo_lower: str | None = None
    if expected_repository is not None:
        clean_repo = expected_repository.strip()
        if not _REPO_SLUG_PATTERN.fullmatch(clean_repo):
            missing.append("Target identity: expected_repository must be a valid owner/repo slug")
            return
        expected_repo_lower = clean_repo.lower()

    clean_run_id: str | None = None
    if expected_run_id is not None:
        clean_run_id = expected_run_id.strip()
        if not clean_run_id.isdigit():
            missing.append("Target identity: expected_run_id must be numeric")
            return

    if expected_repo_lower is None and clean_run_id is None:
        return

    designated = _extract_single_marker(content_raw, _QUALIFYING_RUN_URL_PATTERN, "qualifying_run_url", missing)
    if designated is not None:
        m = _GITHUB_RUN_URL_ANY_PATTERN.fullmatch(designated)
        if m is None or not m.group(2).isdigit():
            missing.append("Target identity: qualifying_run_url must be a valid numeric GitHub Actions run URL")
            return
        if expected_repo_lower is not None and m.group(1).lower() != expected_repo_lower:
            missing.append(
                f"Target identity: qualifying_run_url repository {m.group(1)} does not match {expected_repository}"
            )
        if clean_run_id is not None and m.group(2) != clean_run_id:
            missing.append(
                f"Target identity: qualifying_run_url run id {m.group(2)} does not match expected {clean_run_id}"
            )
        return

    all_matches = list(_GITHUB_RUN_URL_ANY_PATTERN.finditer(content_raw))
    if not all_matches:
        missing.append("Target identity: no GitHub Actions workflow run URL found")
        return

    malformed_ids = [m.group(2) for m in all_matches if not m.group(2).isdigit()]
    if malformed_ids:
        missing.append(f"Target identity: malformed non-numeric workflow run id(s): {', '.join(malformed_ids)}")
        return

    found_repos = {m.group(1).lower() for m in all_matches}
    if expected_repo_lower is not None and found_repos != {expected_repo_lower}:
        missing.append(f"Target identity: workflow run URLs must reference only repository {expected_repository}")

    if clean_run_id is not None:
        scoped_matches = (
            [m for m in all_matches if m.group(1).lower() == expected_repo_lower]
            if expected_repo_lower is not None
            else all_matches
        )
        found_run_ids = {m.group(2) for m in scoped_matches}
        if found_run_ids != {clean_run_id}:
            missing.append(
                f"Target identity: workflow run URLs must match only controller-expected run id {clean_run_id}"
            )


def _check_target_url_and_repo(
    content_raw: str,
    url_val: str | None,
    expected_base_url: str | None,
    expected_repository: str | None,
    expected_run_id: str | None,
    need_url: bool,
    missing: List[str],
) -> str | None:
    """Validate canonical target_base_url and controller-expected repository/run provenance."""
    normalized_url = _normalize_target_base_url(url_val) if url_val is not None else None
    normalized_expected = _normalize_target_base_url(expected_base_url) if expected_base_url is not None else None
    if expected_base_url is not None and normalized_expected is None:
        missing.append("Target identity: expected_base_url is malformed")
    elif url_val is None:
        if need_url:
            missing.append("Target identity: target_base_url is required")
    elif normalized_url is None:
        missing.append(
            "Target identity: target_base_url must be a valid canonical http(s) origin without credentials/path"
        )
    elif normalized_expected is not None and normalized_url != normalized_expected:
        missing.append(
            f"Target identity: target_base_url {normalized_url} does not match expected {normalized_expected}"
        )

    _check_run_provenance(content_raw, expected_repository, expected_run_id, missing)
    return normalized_url


def _extract_json_identity_field(
    block: dict[str, object],
    field: str,
    missing: List[str],
) -> tuple[str | None, bool]:
    """Extract a string identity field from top-level and/or observed_fields; detect type/conflict errors."""
    values: list[str] = []
    has_error = False
    containers: list[dict[str, object]] = [block]
    observed = block.get("observed_fields")
    if isinstance(observed, dict):
        containers.append(observed)

    for container in containers:
        if field not in container:
            continue
        raw = container[field]
        if not isinstance(raw, str) or not raw.strip():
            missing.append(f"Target identity: persistence JSON {field} must be a non-empty string")
            has_error = True
        else:
            values.append(raw.strip())

    if has_error:
        return None, True
    if len({v.lower() for v in values}) > 1:
        missing.append(f"Target identity: conflicting persistence JSON {field} values")
        return None, True
    return (values[0] if values else None), False


def _check_json_field_binding(
    block: dict[str, object],
    *,
    field: str,
    expected_val: str | None,
    marker_label: str,
    require_in_proof: bool,
    missing: List[str],
) -> None:
    """Validate one string identity field inside a persistence JSON block against its declared marker."""
    actual_val, has_err = _extract_json_identity_field(block, field, missing)
    if has_err:
        return
    if actual_val is None:
        if require_in_proof:
            missing.append(f"Target identity: persistence JSON proof missing required {field}")
    elif expected_val is not None and actual_val.lower() != expected_val.lower():
        missing.append(f"Target identity: persistence JSON {field} does not match {marker_label}")


def _check_persistence_json_identity(
    content_raw: str,
    *,
    commit_val: str | None,
    controller_sha_val: str | None = None,
    evidence_record_sha_val: str | None = None,
    hosted_bundle_digest_val: str | None = None,
    env_val: str | None,
    normalized_url: str | None,
    require_in_proof: bool,
    missing: List[str],
) -> None:
    """Bind persistence proof JSON (top-level or observed_fields format) to declared target identity."""
    bindings = (
        ("commit_sha", commit_val, "target_commit_sha", require_in_proof),
        (
            "controller_sha",
            controller_sha_val,
            "controller_commit_sha",
            require_in_proof or controller_sha_val is not None,
        ),
        ("evidence_record_sha", evidence_record_sha_val, "evidence_record_sha", False),
        (
            "hosted_bundle_digest",
            hosted_bundle_digest_val,
            "hosted_bundle_digest",
            require_in_proof or hosted_bundle_digest_val is not None,
        ),
        ("environment", env_val, "target_environment", require_in_proof),
    )
    proof_blocks = [
        (block, has_dups)
        for block, has_dups in _iter_parsed_json_blocks_with_dup_flag(content_raw)
        if _json_object_has_persistence_proof(block)
    ]
    for block, has_dups in proof_blocks:
        if has_dups:
            missing.append("Target identity: persistence JSON proof must not contain duplicate keys")
            continue

        for field, expected_val, marker_label, field_required in bindings:
            _check_json_field_binding(
                block,
                field=field,
                expected_val=expected_val,
                marker_label=marker_label,
                require_in_proof=field_required,
                missing=missing,
            )

        block_url, url_err = _extract_json_identity_field(block, "base_url", missing)
        if not url_err:
            if block_url is None and require_in_proof:
                missing.append("Target identity: persistence JSON proof missing required base_url")
            elif block_url is not None and normalized_url is not None:
                if _normalize_target_base_url(block_url) != normalized_url:
                    missing.append("Target identity: persistence JSON base_url does not match target_base_url")


def _extract_target_identity_markers(content_raw: str, missing: List[str]) -> dict[str, str | None]:
    """Extract all single-value target-identity markers from an evidence packet."""
    return {
        "commit": _extract_single_marker(content_raw, _TARGET_COMMIT_PATTERN, "target_commit_sha", missing),
        "controller_sha": _extract_single_marker(
            content_raw, _CONTROLLER_COMMIT_PATTERN, "controller_commit_sha", missing
        ),
        "evidence_record_sha": _extract_single_marker(
            content_raw, _EVIDENCE_RECORD_SHA_PATTERN, "evidence_record_sha", missing
        ),
        "hosted_bundle_digest": _extract_single_marker(
            content_raw, _HOSTED_BUNDLE_DIGEST_PATTERN, "hosted_bundle_digest", missing
        ),
        "candidate_digest": _extract_single_marker(
            content_raw, _CANDIDATE_DIGEST_PATTERN, "candidate_qualification_digest", missing
        ),
        "legacy_artifact_digest": _extract_single_marker(
            content_raw, _LEGACY_ARTIFACT_DIGEST_PATTERN, "artifact_digest", missing
        ),
        "environment": _extract_single_marker(content_raw, _TARGET_ENV_PATTERN, "target_environment", missing),
        "base_url": _extract_single_marker(content_raw, _TARGET_BASE_URL_PATTERN, "target_base_url", missing),
    }


def _check_target_environment(
    env_val: str | None,
    expected_environment: str | None,
    *,
    required: bool,
    missing: List[str],
) -> None:
    """Validate declared ``target_environment`` against an optional expected environment."""
    if env_val is None:
        if required:
            missing.append("Target identity: target_environment is required")
    elif expected_environment is not None and env_val.lower() != expected_environment.strip().lower():
        missing.append(
            f"Target identity: target_environment {env_val!r} does not match expected {expected_environment.strip()!r}"
        )


def _has_all_required_expectations(expectations: tuple[str | None, ...]) -> bool:
    """Return True when every mandatory strict-mode expectation is a non-empty string."""
    return all(val is not None and bool(val.strip()) for val in expectations)


def _check_expected_identity_markers(
    markers: dict[str, str | None],
    *,
    expected_commit: str | None,
    expected_controller_sha: str | None,
    expected_evidence_record_sha: str | None,
    expected_hosted_bundle_digest: str | None,
    expected_candidate_digest: str | None,
    expected_environment: str | None,
    require_explicit: bool,
    missing: List[str],
) -> None:
    """Compare extracted target-identity markers against controller-supplied expectations."""
    if markers["legacy_artifact_digest"] is not None:
        missing.append(
            "Target identity: legacy artifact_digest alias is not accepted; declare hosted_bundle_digest explicitly"
        )
    _check_target_commit(markers["commit"], expected_commit, require_explicit or expected_commit is not None, missing)
    _check_sha_marker(
        markers["controller_sha"],
        expected_controller_sha,
        label="controller_commit_sha",
        required=require_explicit or expected_controller_sha is not None,
        missing=missing,
    )
    _check_sha_marker(
        markers["evidence_record_sha"],
        expected_evidence_record_sha,
        label="evidence_record_sha",
        required=False,
        missing=missing,
    )
    _check_digest_marker(
        markers["hosted_bundle_digest"],
        expected_hosted_bundle_digest,
        label="hosted_bundle_digest",
        required=require_explicit or expected_hosted_bundle_digest is not None,
        missing=missing,
    )
    _check_digest_marker(
        markers["candidate_digest"],
        expected_candidate_digest,
        label="candidate_qualification_digest",
        required=expected_candidate_digest is not None,
        missing=missing,
    )
    _check_target_environment(
        markers["environment"],
        expected_environment,
        required=require_explicit or expected_environment is not None,
        missing=missing,
    )


def check_target_identity(
    content_raw: str,
    missing: List[str],
    *,
    expected_commit: str | None = None,
    expected_controller_sha: str | None = None,
    expected_evidence_record_sha: str | None = None,
    expected_hosted_bundle_digest: str | None = None,
    expected_candidate_digest: str | None = None,
    expected_environment: str | None = None,
    expected_base_url: str | None = None,
    expected_repository: str | None = None,
    expected_run_id: str | None = None,
    require_explicit: bool = False,
) -> None:
    """Verify claimed report identity against controller-supplied expected target values.

    When ``require_explicit=True``, all seven mandatory controller expectations
    (``expected_commit``, ``expected_controller_sha``, ``expected_hosted_bundle_digest``,
    ``expected_environment``, ``expected_base_url``, ``expected_repository``,
    ``expected_run_id``) plus a supported ``evidence_version`` and explicit
    ``strict_approval_eligible=true`` / ``all_gates_passed=true`` are required.
    ``expected_evidence_record_sha`` is validated against any declared
    ``evidence_record_sha`` marker without requiring self-referential embedding
    (the promotion controller enforces the exact revision via pinned Git byte
    comparison). ``expected_candidate_digest`` is validated independently from
    ``hosted_bundle_digest`` whenever supplied or declared; legacy ``artifact_digest``
    aliases are rejected (intentional v2 schema break; no historical callers exist).
    """
    _check_evidence_version(content_raw, require_explicit=require_explicit, missing=missing)
    _check_qualifying_eligibility(content_raw, require_explicit=require_explicit, missing=missing)

    required_expectations = (
        expected_commit,
        expected_controller_sha,
        expected_hosted_bundle_digest,
        expected_environment,
        expected_base_url,
        expected_repository,
        expected_run_id,
    )
    if require_explicit and not _has_all_required_expectations(required_expectations):
        missing.append(
            "Target identity: all seven controller expectations (expected_commit, expected_controller_sha, "
            "expected_hosted_bundle_digest, expected_environment, expected_base_url, expected_repository, "
            "expected_run_id) are required in required mode"
        )
        return

    markers = _extract_target_identity_markers(content_raw, missing)
    _check_expected_identity_markers(
        markers,
        expected_commit=expected_commit,
        expected_controller_sha=expected_controller_sha,
        expected_evidence_record_sha=expected_evidence_record_sha,
        expected_hosted_bundle_digest=expected_hosted_bundle_digest,
        expected_candidate_digest=expected_candidate_digest,
        expected_environment=expected_environment,
        require_explicit=require_explicit,
        missing=missing,
    )

    normalized_url = _check_target_url_and_repo(
        content_raw,
        markers["base_url"],
        expected_base_url,
        expected_repository,
        expected_run_id,
        require_explicit or expected_base_url is not None,
        missing,
    )
    _check_persistence_json_identity(
        content_raw,
        commit_val=markers["commit"],
        controller_sha_val=markers["controller_sha"],
        evidence_record_sha_val=markers["evidence_record_sha"] or expected_evidence_record_sha,
        hosted_bundle_digest_val=markers["hosted_bundle_digest"],
        env_val=markers["environment"],
        normalized_url=normalized_url,
        require_in_proof=require_explicit,
        missing=missing,
    )


def verify_staging_promotion(
    evidence_file: str,
    *,
    enforce_sod: bool = False,
    enforce_expiry: bool = False,
    max_evidence_age_days: int = DEFAULT_MAX_EVIDENCE_AGE_DAYS,
    now: datetime | None = None,
    expected_commit: str | None = None,
    expected_controller_sha: str | None = None,
    expected_evidence_record_sha: str | None = None,
    expected_hosted_bundle_digest: str | None = None,
    expected_candidate_digest: str | None = None,
    expected_environment: str | None = None,
    expected_base_url: str | None = None,
    expected_repository: str | None = None,
    expected_run_id: str | None = None,
    require_target_identity: bool = False,
) -> None:
    """Verify baseline items in a staging promotion evidence file."""
    evidence_path_obj = REPO_ROOT / _repo_relative_evidence_path(evidence_file)
    if not evidence_path_obj.exists():
        print(f"Error: Evidence path {evidence_file} does not exist.")
        sys.exit(1)
    if not evidence_path_obj.is_file():
        print(f"Error: Evidence path {evidence_file} is not a regular file.")
        sys.exit(1)

    try:
        content_raw = _read_evidence_file(evidence_file)
    except OSError as exc:
        print(f"Error: {exc}")
        sys.exit(1)
    content_lower = content_raw.lower()

    missing: List[str] = []

    _check_provider_labels(content_lower, missing)
    _check_database_boundaries(content_lower, missing)
    _check_persistence_proof(content_raw, missing)
    _check_urls(content_lower, missing)
    _check_operational_evidence(content_lower, missing)
    _check_hardening_foundation(content_raw, missing)
    check_separation_of_duties(content_raw, missing, require_explicit=enforce_sod)
    check_evidence_expiry(
        content_raw,
        missing,
        require_explicit=enforce_expiry,
        max_age_days=max_evidence_age_days,
        now=now,
    )
    check_target_identity(
        content_raw,
        missing,
        expected_commit=expected_commit,
        expected_controller_sha=expected_controller_sha,
        expected_evidence_record_sha=expected_evidence_record_sha,
        expected_hosted_bundle_digest=expected_hosted_bundle_digest,
        expected_candidate_digest=expected_candidate_digest,
        expected_environment=expected_environment,
        expected_base_url=expected_base_url,
        expected_repository=expected_repository,
        expected_run_id=expected_run_id,
        require_explicit=require_target_identity,
    )

    if missing:
        print(
            "Staging promotion blocked. The following required baseline items "
            "are missing or not explicitly confirmed in the evidence file:"
        )
        for item in missing:
            print(f"  - {item}")
        sys.exit(1)

    print("Staging promotion verification passed. All baseline items are present.")
    sys.exit(0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify staging promotion baseline items in an evidence file.")
    parser.add_argument("evidence_file", help="Path to the release-candidate evidence Markdown file.")
    parser.add_argument(
        "--enforce-sod",
        action="store_true",
        help="Require explicit distinct Deploy operator and Promotion approver (H-P3-05).",
    )
    parser.add_argument(
        "--enforce-expiry",
        action="store_true",
        help="Require an explicit non-expired capture/expiry date on the RC evidence packet (H-P3-05).",
    )
    parser.add_argument(
        "--max-evidence-age-days",
        type=int,
        default=DEFAULT_MAX_EVIDENCE_AGE_DAYS,
        help=f"Maximum allowed evidence age in days (default: {DEFAULT_MAX_EVIDENCE_AGE_DAYS}).",
    )
    parser.add_argument("--expected-commit", default=None, help="Expected 40-char hex Git commit SHA.")
    parser.add_argument(
        "--expected-controller-sha",
        default=None,
        help="Expected 40-char hex Git commit SHA of the trusted release controller.",
    )
    parser.add_argument(
        "--expected-evidence-record-sha",
        default=None,
        help="Expected 40-char hex Git commit SHA of the evidence record (rejects conflicting declared markers).",
    )
    parser.add_argument(
        "--expected-hosted-bundle-digest",
        default=None,
        help="Expected sha256:<64-hex> digest of the verified hosted release-evidence bundle.",
    )
    parser.add_argument(
        "--expected-candidate-digest",
        default=None,
        help="Optional expected sha256:<64-hex> digest of the preliminary candidate-qualification manifest.",
    )
    parser.add_argument("--expected-environment", default=None, help="Expected target environment name.")
    parser.add_argument("--expected-base-url", default=None, help="Expected canonical target base URL.")
    parser.add_argument("--expected-repository", default=None, help="Expected GitHub owner/repo for run URLs.")
    parser.add_argument("--expected-run-id", default=None, help="Controller-supplied expected GitHub Actions run id.")
    parser.add_argument(
        "--require-target-identity",
        action="store_true",
        help=(
            "Require all seven controller expectations (expected_commit, expected_controller_sha, "
            "expected_hosted_bundle_digest, expected_environment, expected_base_url, expected_repository, "
            "expected_run_id), supported evidence_version, and explicit strict_approval_eligible/all_gates_passed=true."
        ),
    )
    args = parser.parse_args()

    verify_staging_promotion(
        args.evidence_file,
        enforce_sod=args.enforce_sod,
        enforce_expiry=args.enforce_expiry,
        max_evidence_age_days=args.max_evidence_age_days,
        expected_commit=args.expected_commit,
        expected_controller_sha=args.expected_controller_sha,
        expected_evidence_record_sha=args.expected_evidence_record_sha,
        expected_hosted_bundle_digest=args.expected_hosted_bundle_digest,
        expected_candidate_digest=args.expected_candidate_digest,
        expected_environment=args.expected_environment,
        expected_base_url=args.expected_base_url,
        expected_repository=args.expected_repository,
        expected_run_id=args.expected_run_id,
        require_target_identity=args.require_target_identity,
    )
