"""Track DORA reporting deadlines on enrolled GitHub issues."""

import json
import os
import shutil
import subprocess
import sys

if __package__:
    from scripts.operations import dora_deadlines as _package_deadlines

    deadlines = _package_deadlines.deadlines
else:
    import dora_deadlines as _script_deadlines

    deadlines = _script_deadlines.deadlines

MARKER = "<!-- fardb-dora-clock -->"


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
