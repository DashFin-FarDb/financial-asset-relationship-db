"""Test artifact publication without an AGC checkout."""

import hashlib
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
    original_write = Path.write_bytes

    def partial_write(staged: Path, data: bytes) -> int:
        """Write a prefix before simulating a device error."""
        original_write(staged, data[:5])
        raise OSError("simulated write failure")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_bytes", partial_write)
        with pytest.raises(OSError, match="simulated write failure"):
            write_assertion_artifact(RECORD, path)
    assert not list(tmp_path.iterdir())
    assert write_assertion_artifact(RECORD, path) == hashlib.sha256(CONTENTS).hexdigest()
    assert path.read_bytes() == CONTENTS
