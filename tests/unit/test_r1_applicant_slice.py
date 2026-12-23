"""Exercise provisional applicant-notice replay with synthetic observations."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.regulatory_audit.r1 import State
from src.regulatory_audit.r1_artifact import write_assertion_artifact
from src.regulatory_audit.r1_evidence import NoticeObservation
from src.regulatory_audit.r1_extraction import extract_applicant_notice

pytestmark = pytest.mark.unit

SCOPE = "synthetic-deployment"
RECEIVED = datetime(2040, 1, 14, tzinfo=timezone.utc)
AS_OF = datetime(2040, 1, 15, tzinfo=timezone.utc)
NOTIFIED = NoticeObservation("applicant", SCOPE, "delivery", RECEIVED)
OMITTED = NoticeObservation("applicant", SCOPE, "omission", None, confirmed_miss=True)


@pytest.mark.parametrize(
    ("applies", "observations", "outcome", "reason"),
    [
        (True, (NOTIFIED,), State.TRUE, "applicant_notice_supported"),
        (True, (OMITTED,), State.FALSE, "applicant_notice_failed"),
        (True, (), State.UNDETERMINED, "applicant_notice_evidence_unsettled"),
        (True, (NOTIFIED, OMITTED), State.UNDETERMINED, "applicant_notice_evidence_unsettled"),
        (False, (), State.NOT_APPLICABLE, "article_26_duty_excluded"),
        (None, (NOTIFIED,), State.UNDETERMINED, "article_26_applicability_unsettled"),
    ],
)
def test_synthetic_notice_replay(
    tmp_path: Path,
    applies: bool | None,
    observations: tuple[NoticeObservation, ...],
    outcome: State,
    reason: str,
) -> None:
    """Keep all four outcomes distinguishable in the canonical wire record."""
    paths = [tmp_path / "original.json", tmp_path / "reordered.json"]
    for records, path in zip((observations, observations[::-1]), paths, strict=True):
        record = extract_applicant_notice(
            rule_version="synthetic-v1",
            assessed_at=AS_OF,
            scope_ref=SCOPE,
            applies=applies,
            applicability_ref="synthetic-review" if applies is not None else None,
            recipients=("applicant",),
            observations=records,
        )
        write_assertion_artifact(record, path)
    assert paths[0].read_bytes() == paths[1].read_bytes()
    wire = json.loads(paths[0].read_bytes())
    assert wire["outcome"] == outcome.value
    assert wire["reason"] == reason
    assert wire["schema_version"] == 1
    assert wire["rule_version"] == "synthetic-v1"


def test_malformed_support_does_not_count_as_confirmed_delivery() -> None:
    """A valid delivery with a malformed observation leaves support unsettled."""
    from src.regulatory_audit.r1_evidence import assess_applicant_notice

    malformed = NoticeObservation("applicant", SCOPE, "malformed", datetime(2040, 1, 14))
    result = assess_applicant_notice(True, SCOPE, ("applicant",), (NOTIFIED, malformed), AS_OF)
    assert result.state == State.UNDETERMINED


@pytest.mark.parametrize("applies", [True, False, None])
def test_blank_scope_is_rejected(applies: bool | None) -> None:
    """A blank scope cannot identify an assessment, even when excluded or unsettled."""
    with pytest.raises(ValueError, match="Scope reference"):
        extract_applicant_notice(
            rule_version="synthetic-v1",
            assessed_at=AS_OF,
            scope_ref=" ",
            applies=applies,
            applicability_ref="synthetic-review" if applies is not None else None,
            recipients=("applicant",),
            observations=(NOTIFIED,),
        )


def test_pending_observation_keeps_support_unsettled() -> None:
    """Pending evidence in the assessed scope prevents a supported conclusion."""
    from src.regulatory_audit.r1_evidence import assess_applicant_notice

    pending = NoticeObservation("applicant", SCOPE, "pending", None)
    result = assess_applicant_notice(True, SCOPE, ("applicant",), (NOTIFIED, pending), AS_OF)
    assert result.state == State.UNDETERMINED
