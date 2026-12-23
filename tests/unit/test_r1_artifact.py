"""Test artifact publication without an AGC checkout."""

import hashlib
import os
from pathlib import Path
from typing import cast

import pytest

from src.regulatory_audit.r1 import State
from src.regulatory_audit.r1_artifact import write_assertion_artifact
from src.regulatory_audit.r1_extraction import AssertionRecord

pytestmark = pytest.mark.unit

RECORD: AssertionRecord = {
    "schema_version": 1,
    "obligation_id": "R1-APPLICANT-NOTICE",
    "rule_version": "notice-v1",
    "assessed_at": "2040-01-15T00:00:00+00:00",
    "scope_ref": "deployment",
    "applicability_ref": "review",
    "applies": True,
    "outcome": State.TRUE,
    "reason": "applicant_notice_supported",
    "evidence_refs": ["notice"],
}
CONTENTS = (
    b'{"applicability_ref":"review","applies":true,"assessed_at":"2040-01-15T00:00:00+00:00",'
    b'"evidence_refs":["notice"],"obligation_id":"R1-APPLICANT-NOTICE","outcome":"True",'
    b'"reason":"applicant_notice_supported","rule_version":"notice-v1","schema_version":1,'
    b'"scope_ref":"deployment"}\n'
)


def test_assertion_artifact_bytes_digest_and_no_overwrite(tmp_path: Path) -> None:
    """Publish exact bytes and preserve the existing artifact on a collision."""
    path = tmp_path / "notice.json"
    assert write_assertion_artifact(RECORD, path) == hashlib.sha256(CONTENTS).hexdigest()
    assert path.read_bytes() == CONTENTS
    with pytest.raises(FileExistsError):
        write_assertion_artifact({**RECORD, "reason": "changed"}, path)
    assert path.read_bytes() == CONTENTS
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("malformed", [None, {}, {**RECORD, "extra": True}])
def test_assertion_artifact_rejects_bad_shape(tmp_path: Path, malformed: object) -> None:
    """Reject missing, extra and non-record input before publication."""
    with pytest.raises(ValueError, match="exactly the assertion record fields"):
        write_assertion_artifact(cast(AssertionRecord, malformed), tmp_path / "notice.json")
    assert not list(tmp_path.iterdir())


def test_assertion_artifact_failed_write_can_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Discard partial staging bytes and publish successfully on retry."""
    path = tmp_path / "notice.json"

    def fail_sync(_descriptor: int) -> None:
        """Simulate a device failure before the artifact is published."""
        raise OSError("simulated sync failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_sync)
        with pytest.raises(OSError, match="simulated sync failure"):
            write_assertion_artifact(RECORD, path)
    assert not list(tmp_path.iterdir())
    assert write_assertion_artifact(RECORD, path) == hashlib.sha256(CONTENTS).hexdigest()
    assert path.read_bytes() == CONTENTS


def test_artifact_parent_sync_failure_is_retryable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A published artifact remains confirmable after a transient directory sync failure."""
    from src.regulatory_audit import r1_artifact

    path = tmp_path / "notice.json"
    original = r1_artifact._sync_parent
    calls = 0

    def fail_parent_once(target: Path) -> None:
        """Fail the first post-link parent sync, then delegate to real sync on retry."""
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("directory sync failed")
        original(target)

    with monkeypatch.context() as patch:
        patch.setattr(r1_artifact, "_sync_parent", fail_parent_once)
        with pytest.raises(OSError, match="directory sync failed"):
            write_assertion_artifact(RECORD, path)
        assert path.read_bytes() == CONTENTS
        assert write_assertion_artifact(RECORD, path) == hashlib.sha256(CONTENTS).hexdigest()
    assert calls == 2


@pytest.mark.parametrize(
    "field,value",
    [
        ("schema_version", 2),
        ("schema_version", True),
        ("evidence_refs", "notice"),
        ("scope_ref", ""),
        ("applies", 1),
        ("outcome", []),
        ("outcome", "invalid"),
    ],
)
def test_artifact_rejects_invalid_values(tmp_path: Path, field: str, value: object) -> None:
    """TypedDict field declarations are checked before publication."""
    with pytest.raises(ValueError, match="invalid field values"):
        write_assertion_artifact(cast(AssertionRecord, {**dict(RECORD), field: value}), tmp_path / "notice.json")


def test_artifact_skips_parent_directory_sync_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Native Windows does not support os.open on directories for fsync."""
    from src.regulatory_audit.r1_artifact import _sync_parent

    path = tmp_path / "notice.json"

    def fail_open(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("os.open should not be called on Windows")

    with monkeypatch.context() as patch:
        patch.setattr(os, "name", "nt")
        patch.setattr(os, "open", fail_open)
        _sync_parent(path)
