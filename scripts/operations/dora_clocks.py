"""Track DORA reporting deadlines on enrolled GitHub issues."""

import calendar
import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone

FIELDS = ("aware", "major", "initial", "intermediate", "updated", "final")
MARKER = "<!-- fardb-dora-clock -->"


def deadlines(body: str) -> str:
    """Calculate deadlines from one UTC milestone block."""
    blocks = re.findall(r"(?m)^\s*```dora-clock\s*\n(.*?)^\s*```[ \t]*$", body, re.DOTALL)
    if len(blocks) != 1:
        raise ValueError("Record one dora-clock block")
    milestones = {}
    for line in blocks[0].strip().splitlines():
        key, separator, value = line.partition(":")
        if not separator or key not in FIELDS or key in milestones:
            raise ValueError("Unexpected or repeated milestone")
        value = value.strip()
        if value and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
            raise ValueError("Milestones must be UTC timestamps")
        milestones[key] = datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    aware, major, initial, intermediate, updated, final = (milestones.get(key) for key in FIELDS)
    actual = [value for value in (aware, major, initial, intermediate, updated, final) if value is not None]
    now = datetime.now(timezone.utc)
    if actual != sorted(actual) or any(value > now for value in actual):
        raise ValueError("Milestones are out of order or in the future")
    if (
        aware is None
        or (initial and not major)
        or (intermediate and not initial)
        or (updated and not intermediate)
        or (final and not intermediate)
    ):
        raise ValueError("A required predecessor milestone is missing")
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
    for name, due, submitted in checks:
        if submitted:
            status = "submitted on time" if submitted <= due else "submitted late"
        else:
            status = "OVERDUE" if now >= due else "pending"
        lines.append(f"{name} — {due.isoformat()} — **{status}**")
    return "\n".join(lines)


def gh(*args: str, stdin: str | None = None) -> str:
    """Run the GitHub CLI without evaluating issue content as shell code."""
    return subprocess.run(["gh", "api", *args], input=stdin, text=True, capture_output=True, check=True).stdout


def main() -> int:
    """Update one bot-owned deadline comment per enrolled open issue."""
    repo = os.environ["GITHUB_REPOSITORY"]
    issues = gh("--paginate", "--slurp", f"repos/{repo}/issues?state=open&labels=dora-incident&per_page=100")
    failed = False
    for page in json.loads(issues):
        for issue in page:
            if "pull_request" in issue:
                continue
            number = issue["number"]
            try:
                result = deadlines(issue["body"] or "")
            except (ValueError, OverflowError):
                result = "**Milestones need correction.** Check the UTC milestone block and dependencies."
                failed = True
            failed |= "**OVERDUE**" in result or "**submitted late**" in result
            body = f"{MARKER}\n### DORA reporting clocks\n\n{result}"
            endpoint = f"repos/{repo}/issues/{number}/comments"
            comments = json.loads(gh("--paginate", "--slurp", f"{endpoint}?per_page=100"))
            current = next(
                (
                    item
                    for page in comments
                    for item in page
                    if item["user"]["login"] == "github-actions[bot]" and item["body"].startswith(MARKER)
                ),
                None,
            )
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
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
