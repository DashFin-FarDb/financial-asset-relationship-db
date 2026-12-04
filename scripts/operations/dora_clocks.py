"""Track DORA reporting deadlines on enrolled GitHub issues."""

import calendar
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone

FIELDS = ("aware", "major", "initial", "intermediate", "updated", "final")
MARKER = "<!-- fardb-dora-clock -->"


def milestone_lines(body: str) -> list[str]:
    """Extract exactly one bounded fenced block using linear scanning."""
    if len(body.encode()) > 256_000:
        raise ValueError("Issue body exceeds size limit")
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in body.splitlines():
        stripped = line.strip()
        if stripped == "```dora-clock":
            if current is not None:
                raise ValueError("Nested milestone block")
            current = []
        elif stripped == "```" and current is not None:
            blocks.append(current)
            current = None
        elif current is not None:
            current.append(line)
    if current is not None or len(blocks) != 1:
        raise ValueError("Record one complete dora-clock block")
    return blocks[0]


def parse_milestones(body: str, now: datetime) -> dict[str, datetime | None]:
    """Parse timestamp fields and enforce chronological dependencies."""
    milestones = {}
    for line in milestone_lines(body):
        if not line.strip():
            continue
        key, separator, value = line.partition(":")
        key = key.strip()
        if not separator or key not in FIELDS or key in milestones:
            raise ValueError("Unexpected or repeated milestone")
        milestones[key] = parse_timestamp(value.strip())
    validate_sequence(milestones, now)
    return milestones


def parse_timestamp(value: str) -> datetime | None:
    """Parse an optional canonical UTC timestamp."""
    if not value:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value, flags=re.ASCII):
        raise ValueError("Milestones must be UTC timestamps")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def validate_sequence(milestones: dict[str, datetime | None], now: datetime) -> None:
    """Require known predecessors and chronological observations."""
    actual = [timestamp for key in FIELDS if (timestamp := milestones.get(key)) is not None]
    if actual != sorted(actual) or any(value > now for value in actual):
        raise ValueError("Milestones are out of order or in the future")
    if milestones.get("aware") is None:
        raise ValueError("Awareness milestone required")
    for field, predecessor in (
        ("initial", "major"),
        ("intermediate", "initial"),
        ("updated", "intermediate"),
        ("final", "intermediate"),
    ):
        if milestones.get(field) is not None and milestones.get(predecessor) is None:
            raise ValueError("A required predecessor milestone is missing")


def deadlines(body: str, *, now: datetime | None = None) -> str:
    """Calculate reporting deadlines with an explicit clock for reproducible checks."""
    now = now or datetime.now(timezone.utc)
    milestones = parse_milestones(body, now)
    aware, major, initial, intermediate, updated, final = (milestones.get(key) for key in FIELDS)
    if aware is None:
        raise ValueError("Awareness milestone required")
    awareness_limit = aware + timedelta(hours=24)
    lines = [f"Awareness +24h triage checkpoint — {awareness_limit.isoformat()}"]
    if major is None:
        lines.append("Classification pending. Review awareness checkpoint with Compliance.")
        if now >= awareness_limit:
            lines.append("**OVERDUE** internal classification review.")
        return "\n".join(lines)
    initial_due = major + timedelta(hours=4)
    if major <= awareness_limit:
        initial_due = min(initial_due, awareness_limit)
    checks = [("Initial notification", initial_due, initial)]
    if initial:
        checks.append(("Intermediate report", initial + timedelta(hours=72), intermediate))
    anchor = updated or intermediate
    if anchor:
        year, month = (anchor.year + 1, 1) if anchor.month == 12 else (anchor.year, anchor.month + 1)
        due = anchor.replace(year=year, month=month, day=min(anchor.day, calendar.monthrange(year, month)[1]))
        checks.append(("Final report and RCA", due, final))
    lines.extend(format_deadline(name, due, submitted, now) for name, due, submitted in checks)
    return "\n".join(lines)


def format_deadline(name: str, due: datetime, submitted: datetime | None, now: datetime) -> str:
    """Keep historic lateness visible while distinguishing pending work."""
    if submitted:
        status = "submitted on time" if submitted <= due else "submitted late"
    else:
        status = "OVERDUE" if now >= due else "pending"
    return f"{name} — {due.isoformat()} — **{status}**"


def gh(*args: str, stdin: str | None = None) -> str:
    """Run the GitHub CLI without evaluating issue content as shell code."""
    executable = shutil.which("gh")
    if executable is None:
        raise FileNotFoundError("GitHub CLI unavailable")
    return subprocess.run(
        [executable, "api", *args], input=stdin, text=True, capture_output=True, check=True, timeout=15
    ).stdout


def clock_comments(pages: list[list[dict]]) -> list[dict]:
    """Select only bot-owned DORA comments, including duplicates."""
    return [
        item
        for page in pages
        for item in page
        if (item.get("user") or {}).get("login") == "github-actions[bot]"
        and (item.get("body") or "").startswith(MARKER)
    ]


def update_issue(repo: str, issue: dict) -> bool:
    """Reconcile one enrolled issue, preserving prior reports after submission."""
    number = issue["number"]
    invalid = False
    try:
        result = deadlines(issue.get("body") or "")
    except (ValueError, OverflowError):
        result = "**Milestones need correction.** Check the UTC milestone block and dependencies."
        invalid = True
    if "labels" in issue and not any(label.get("name") == "dora-incident" for label in issue["labels"]):
        result = "Tracking stopped: this issue is no longer enrolled. Retain incident evidence in protected storage."
        invalid = False
    body = f"{MARKER}\n### DORA reporting clocks\n\n{result}"
    endpoint = f"repos/{repo}/issues/{number}/comments"
    pages = json.loads(gh("--paginate", "--slurp", f"{endpoint}?per_page=100"))
    matches = clock_comments(pages)
    current = matches[0] if matches else None
    if current is None:
        gh("--method", "POST", endpoint, "--input", "-", stdin=json.dumps({"body": body}))
    elif current["body"] != body:
        gh(
            "--method",
            "PATCH",
            f"repos/{repo}/issues/comments/{current['id']}",
            "--input",
            "-",
            stdin=json.dumps({"body": body}),
        )
    for duplicate in matches[1:]:
        gh("--method", "DELETE", f"repos/{repo}/issues/comments/{duplicate['id']}")
    return invalid or "**OVERDUE**" in result


def issue_pages(repo: str) -> list[list[dict]]:
    """Read one event issue or the scheduled open inventory."""
    event_number = os.environ.get("DORA_EVENT_ISSUE", "")
    if event_number:
        if not event_number.isascii() or not event_number.isdecimal():
            raise ValueError("Invalid event issue number")
        return [[json.loads(gh(f"repos/{repo}/issues/{event_number}"))]]
    return json.loads(gh("--paginate", "--slurp", f"repos/{repo}/issues?state=open&labels=dora-incident&per_page=100"))


def main() -> int:
    """Process every enrolled issue even if one API operation fails."""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo:
        print("Missing repository configuration", file=sys.stderr)
        return 2
    try:
        pages = issue_pages(repo)
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Issue inventory: {type(exc).__name__}", file=sys.stderr)
        return 2
    if os.environ.get("DORA_LIST_ISSUES") == "true":
        print(json.dumps([issue["number"] for page in pages for issue in page if "pull_request" not in issue]))
        return 0
    failed = False
    for page in pages:
        for issue in page:
            if "pull_request" in issue:
                continue
            try:
                issue_failed = update_issue(repo, issue)
                failed = failed or issue_failed
            except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as exc:
                print(f"Issue {issue.get('number')}: {type(exc).__name__}", file=sys.stderr)
                failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
