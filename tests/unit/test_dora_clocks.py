"""Regression checks for DORA deadlines and resilient issue reconciliation."""

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts.operations import dora_clocks as clocks
from scripts.operations.dora_deadlines import FIELDS

pytestmark = pytest.mark.unit
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def block(**values):
    """Build a milestone block with empty pending fields."""
    return "```dora-clock\n" + "\n".join(f"{key}: {values.get(key, '')}" for key in FIELDS) + "\n```"


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_indented_milestones_and_line_endings(newline):
    """Indented UTC fields work for browser CRLF and local LF content."""
    body = block(aware="2026-11-01T00:00:00Z", major="2026-11-01T23:00:00Z")
    body = body.replace("aware:", "  aware:").replace("\n", newline)
    assert "Initial notification — 2026-11-02T00:00:00+00:00" in clocks.deadlines(body, now=NOW)


def test_late_classification_uses_four_hours():
    """Classification after the awareness cap starts its own four-hour limit."""
    body = block(aware="2026-11-01T00:00:00Z", major="2026-11-03T00:00:00Z")
    assert "Initial notification — 2026-11-03T04:00:00+00:00" in clocks.deadlines(body, now=NOW)


def test_intermediate_and_final_use_submission_anchors():
    """The latest intermediate update sets the calendar-month RCA deadline."""
    body = block(
        aware="2026-10-01T00:00:00Z",
        major="2026-10-01T01:00:00Z",
        initial="2026-10-01T02:00:00Z",
        intermediate="2026-10-03T00:00:00Z",
        updated="2026-10-31T00:00:00Z",
    )
    result = clocks.deadlines(body, now=NOW)
    assert "Intermediate report — 2026-10-04T02:00:00+00:00" in result
    assert "Final report and RCA — 2026-11-30T00:00:00+00:00" in result


@pytest.mark.parametrize(
    "body",
    [
        block(aware="2027-01-01T00:00:00Z"),
        block(aware="2026-11-01T00:00:00Z", initial="2026-11-01T01:00:00Z"),
        block(aware="2026-11-01T00:00:00Z", major="2026-10-31T00:00:00Z"),
        block(aware="2026-11-01T00:00:00Z") + "\n" + block(),
        "```dora-clock\naware:",
    ],
)
def test_invalid_milestones_fail_closed(body):
    """Reject future, missing, reordered, duplicate and incomplete evidence."""
    with pytest.raises(ValueError):
        clocks.deadlines(body, now=NOW)


def test_closed_reporting_history_keeps_lateness_without_failing_job(monkeypatch):
    """A completed late submission remains visible without perpetual incident paging."""
    issue = {
        "number": 1,
        "body": block(
            aware="2026-01-01T00:00:00Z",
            major="2026-01-01T01:00:00Z",
            initial="2026-01-01T06:00:00Z",
            intermediate="2026-01-02T00:00:00Z",
            final="2026-01-03T00:00:00Z",
        ),
    }
    calls = []

    def fake(*args, stdin=None):
        """Return a deleted-account comment and capture the resulting update."""
        calls.append((args, stdin))
        return '[[{"user": null, "body": "old"}]]' if "--paginate" in args else "{}"

    monkeypatch.setattr(clocks, "gh", fake)
    assert clocks.update_issue("org/repo", issue) is False
    assert "submitted late" in calls[-1][1]


def test_api_failure_does_not_skip_later_issues(monkeypatch):
    """An API error fails the run while later enrolled issues still reconcile."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setattr(clocks, "gh", lambda *args: json.dumps([[{"number": 1}, {"number": 2}]]))
    visited = []

    def update(repo, issue):
        """Fail one issue and record the next invocation."""
        visited.append(issue["number"])
        if issue["number"] == 1:
            raise subprocess.CalledProcessError(1, "gh")
        return False

    monkeypatch.setattr(clocks, "update_issue", update)
    assert clocks.main() == 1
    assert visited == [1, 2]


def test_duplicate_comments_are_removed(monkeypatch):
    """Reconciliation leaves a single current bot clock comment."""
    calls = []
    comments = [{"id": n, "user": {"login": "github-actions[bot]"}, "body": clocks.MARKER} for n in (1, 2)]

    def fake(*args, stdin=None):
        """Return duplicates and capture deletion calls."""
        calls.append(args)
        return json.dumps([comments]) if "--paginate" in args else "{}"

    monkeypatch.setattr(clocks, "gh", fake)
    clocks.update_issue("org/repo", {"number": 1, "body": block(aware="2026-01-01T00:00:00Z")})
    assert ("--method", "DELETE", "repos/org/repo/issues/comments/2") in calls


def test_closed_event_is_reconciled(monkeypatch):
    """A close event includes its issue even after it leaves the open inventory."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("DORA_EVENT_ISSUE", "4")
    monkeypatch.setattr(clocks, "gh", lambda *args: '{"number": 4}' if args[0].endswith("/4") else "[]")
    visited = []
    monkeypatch.setattr(clocks, "update_issue", lambda repo, issue: visited.append(issue["number"]) or False)
    assert clocks.main() == 0
    assert visited == [4]


def test_inventory_timeout_has_bounded_failure(monkeypatch):
    """Inventory transport failures return a sanitized configuration failure."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")

    def timeout(*args):
        """Simulate a stalled inventory request."""
        raise subprocess.TimeoutExpired("gh", 15)

    monkeypatch.setattr(clocks, "gh", timeout)
    assert clocks.main() == 2


def test_unenrollment_replaces_stale_clock(monkeypatch):
    """Removing the label explicitly ends tracking instead of leaving stale deadlines."""
    bodies = []

    def fake(*args, stdin=None):
        """Capture the updated clock body."""
        if stdin:
            bodies.append(json.loads(stdin)["body"])
        return "[]" if "--paginate" in args else "{}"

    monkeypatch.setattr(clocks, "gh", fake)
    assert clocks.update_issue("org/repo", {"number": 1, "body": "", "labels": []}) is False
    assert "Tracking stopped" in bodies[0]


def test_inventory_mode_does_not_write_comments(monkeypatch, capsys):
    """The workflow fans out issue IDs before serialized per-issue writes."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("DORA_LIST_ISSUES", "true")
    monkeypatch.delenv("DORA_EVENT_ISSUE", raising=False)
    monkeypatch.setattr(clocks, "gh", lambda *args: '[[{"number": 1}, {"number": 2, "pull_request": {}}]]')
    assert clocks.main() == 0
    assert json.loads(capsys.readouterr().out) == [1]


@pytest.mark.parametrize("arguments", [["scripts/operations/dora_clocks.py"], ["-m", "scripts.operations.dora_clocks"]])
def test_entrypoints_reach_configuration_validation(arguments, monkeypatch):
    """Both supported CLI forms import successfully before checking configuration."""
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    result = subprocess.run(
        [sys.executable, *arguments],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 2
    assert result.stdout == ""
