"""Provisional R1 product checks for provider logging and retention."""

from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta, timezone
from typing import cast

import pytest

from src.regulatory_audit.r1 import Result, State
from src.regulatory_audit.r1_evidence import (
    RecordingObservation,
    RetentionObservation,
    assess_deployer_retention,
    assess_provider_recording,
    assess_provider_retention,
)

pytestmark = pytest.mark.unit

SCOPE = "r1-provider-v2"
AS_OF = datetime(2028, 9, 2, tzinfo=timezone.utc)
DEADLINE = AS_OF - timedelta(days=1)


@pytest.mark.parametrize(
    ("applies", "events", "records", "expected"),
    [
        (
            True,
            ("screen", "override"),
            (
                RecordingObservation("screen", SCOPE, "trace-b", DEADLINE, True),
                RecordingObservation("override", SCOPE, "trace-a", DEADLINE, True),
            ),
            Result(State.TRUE, "provider_recording_supported", ("trace-a", "trace-b")),
        ),
        (
            True,
            ("screen", "override"),
            (RecordingObservation("screen", SCOPE, "observed-miss", DEADLINE, False),),
            Result(State.FALSE, "provider_recording_failed", ("observed-miss",)),
        ),
        (
            True,
            ("screen", "override"),
            (RecordingObservation("screen", SCOPE, "trace", DEADLINE, True),),
            Result(State.UNDETERMINED, "provider_recording_evidence_unsettled", ("trace",)),
        ),
        (
            True,
            ("screen",),
            (
                RecordingObservation("screen", SCOPE, "hit", DEADLINE, True),
                RecordingObservation("screen", SCOPE, "miss", DEADLINE, False),
            ),
            Result(State.UNDETERMINED, "provider_recording_evidence_unsettled", ("hit", "miss")),
        ),
        (
            True,
            ("screen",),
            (RecordingObservation("screen", "r1-provider-v1", "prior", DEADLINE, True),),
            Result(State.UNDETERMINED, "provider_recording_evidence_unsettled"),
        ),
        (
            True,
            ("screen",),
            (RecordingObservation("screen", SCOPE, "future", AS_OF + timedelta(seconds=1), True),),
            Result(State.UNDETERMINED, "provider_recording_evidence_unsettled", ("future",)),
        ),
        (
            True,
            ("screen",),
            (RecordingObservation(cast(str, []), SCOPE, "unbound", DEADLINE, True),),
            Result(State.UNDETERMINED, "provider_recording_event_identity_unsettled"),
        ),
        (True, None, (), Result(State.UNDETERMINED, "provider_recording_scope_unsettled")),
        (False, None, (), Result(State.NOT_APPLICABLE, "article_12_duty_excluded")),
        (None, None, (), Result(State.UNDETERMINED, "article_12_applicability_unsettled")),
    ],
)
def test_provider_recording(
    applies: bool | None,
    events: tuple[str, ...] | None,
    records: tuple[RecordingObservation, ...],
    expected: Result,
) -> None:
    """Check selected automatic recording events and replay order."""
    assert assess_provider_recording(applies, SCOPE, events, records, AS_OF) == expected
    assert assess_provider_recording(applies, SCOPE, events, records[::-1], AS_OF) == expected


@pytest.mark.parametrize(
    ("applies", "deadlines", "records", "expected"),
    [
        (
            True,
            {"log": DEADLINE},
            (RetentionObservation("log", SCOPE, "exact", DEADLINE, True),),
            Result(State.TRUE, "provider_retention_supported", ("exact",)),
        ),
        (
            True,
            {"log": DEADLINE},
            (RetentionObservation("log", SCOPE, "deleted", DEADLINE - timedelta(seconds=1), True),),
            Result(State.FALSE, "provider_retention_failed", ("deleted",)),
        ),
        (
            True,
            {"log": DEADLINE},
            (RetentionObservation("log", SCOPE, "partial", DEADLINE - timedelta(seconds=1), False),),
            Result(State.UNDETERMINED, "provider_retention_evidence_unsettled", ("partial",)),
        ),
        (
            True,
            {"log": DEADLINE},
            (
                RetentionObservation("log", SCOPE, "kept", DEADLINE, False),
                RetentionObservation("log", SCOPE, "deleted", DEADLINE - timedelta(seconds=1), True),
            ),
            Result(State.UNDETERMINED, "provider_retention_evidence_unsettled", ("deleted", "kept")),
        ),
        (
            True,
            {"log": DEADLINE},
            (RetentionObservation("log", "r1-deployer-v2", "other-custody", DEADLINE, False),),
            Result(State.UNDETERMINED, "provider_retention_evidence_unsettled"),
        ),
        (True, {"log": DEADLINE}, (), Result(State.UNDETERMINED, "provider_retention_evidence_unsettled")),
        (True, None, (), Result(State.UNDETERMINED, "provider_retention_scope_unsettled")),
        (False, None, (), Result(State.NOT_APPLICABLE, "article_19_duty_excluded")),
        (None, None, (), Result(State.UNDETERMINED, "article_19_applicability_unsettled")),
    ],
)
def test_provider_retention(
    applies: bool | None,
    deadlines: dict[str, datetime] | None,
    records: tuple[RetentionObservation, ...],
    expected: Result,
) -> None:
    """Check established provider custody without crediting deployer evidence."""
    assert assess_provider_retention(applies, SCOPE, deadlines, records, AS_OF) == expected
    assert assess_provider_retention(applies, SCOPE, deadlines, records[::-1], AS_OF) == expected


@pytest.mark.parametrize(
    "bad_record",
    [
        RecordingObservation("screen", SCOPE, "future", AS_OF + timedelta(seconds=1), True),
        RecordingObservation("screen", SCOPE, "bad-outcome", DEADLINE, cast(bool, "true")),
        RecordingObservation("screen", SCOPE, "naive-time", DEADLINE.replace(tzinfo=None), False),
        RecordingObservation("screen", SCOPE, "", DEADLINE, True),
    ],
)
def test_malformed_recording_does_not_disappear(bad_record: RecordingObservation) -> None:
    """Malformed evidence leaves the event unresolved even alongside a valid trace."""
    records = (RecordingObservation("screen", SCOPE, "good", DEADLINE, True), bad_record)
    refs = tuple(sorted(ref for ref in ("good", bad_record.evidence_ref) if ref))
    expected = Result(State.UNDETERMINED, "provider_recording_evidence_unsettled", refs)
    assert assess_provider_recording(True, SCOPE, ("screen",), records, AS_OF) == expected
    assert assess_provider_recording(True, SCOPE, ("screen",), records[::-1], AS_OF) == expected


@pytest.mark.parametrize(
    "bad_record",
    [
        RetentionObservation("log", SCOPE, "future", AS_OF + timedelta(seconds=1), False),
        RetentionObservation("log", SCOPE, "bad-ended", DEADLINE, cast(bool, "false")),
        RetentionObservation("log", SCOPE, "", DEADLINE, True),
    ],
)
def test_malformed_retention_does_not_disappear(bad_record: RetentionObservation) -> None:
    """Malformed evidence cannot settle provider retention in either input order."""
    good = RetentionObservation("log", SCOPE, "good", DEADLINE, True)
    refs = tuple(sorted(ref for ref in ("good", bad_record.evidence_ref) if ref))
    expected = Result(State.UNDETERMINED, "provider_retention_evidence_unsettled", refs)
    assert assess_provider_retention(True, SCOPE, {"log": DEADLINE}, (good, bad_record), AS_OF) == expected
    assert assess_provider_retention(True, SCOPE, {"log": DEADLINE}, (bad_record, good), AS_OF) == expected


def test_incomplete_recording_does_not_override_confirmed_miss() -> None:
    """A missing outcome is compatible with a reviewed failure on the same event."""
    records = (
        RecordingObservation("screen", SCOPE, "incomplete", DEADLINE, None),
        RecordingObservation("screen", SCOPE, "confirmed-miss", DEADLINE, False),
    )
    assert assess_provider_recording(True, SCOPE, ("screen",), records, AS_OF) == Result(
        State.FALSE, "provider_recording_failed", ("confirmed-miss", "incomplete")
    )


def test_provider_recording_reports_unsettled_assessment_time() -> None:
    """An invalid assessment instant is distinct from an unknown event scope."""
    result = assess_provider_recording(True, SCOPE, ("screen",), (), AS_OF.replace(tzinfo=None))
    assert result == Result(State.UNDETERMINED, "assessment_time_unsettled")


@pytest.mark.parametrize("events", [123, iter(("screen",)), ()])
def test_provider_recording_rejects_unsettled_event_container(events: object) -> None:
    """Malformed or single-pass scope inputs cannot produce vacuous support."""
    assert assess_provider_recording(True, SCOPE, cast(tuple[str, ...], events), (), AS_OF) == Result(
        State.UNDETERMINED, "provider_recording_scope_unsettled"
    )


@pytest.mark.parametrize("observations", [None, 123, (None,)])
def test_provider_recording_rejects_malformed_observation_container(observations: object) -> None:
    """Malformed observation input leaves the assessment unresolved."""
    evidence = cast(tuple[RecordingObservation, ...], observations)
    assert assess_provider_recording(True, SCOPE, ("screen",), evidence, AS_OF) == Result(
        State.UNDETERMINED, "provider_recording_evidence_unsettled"
    )


@pytest.mark.parametrize(
    ("assess", "reason"),
    [(assess_provider_retention, "provider_retention"), (assess_deployer_retention, "deployer_retention")],
)
@pytest.mark.parametrize("later_ended", [False, True])
def test_conflicting_retention_timeline_stays_unresolved(assess, reason: str, later_ended: bool) -> None:
    """Conflicting end dates and post-deletion observations cannot settle retention."""
    early_end = RetentionObservation("log", SCOPE, "first-end", DEADLINE - timedelta(days=2), True)
    later = RetentionObservation("log", SCOPE, "later", DEADLINE - timedelta(days=1), later_ended)
    expected = Result(State.UNDETERMINED, f"{reason}_evidence_unsettled", ("first-end", "later"))
    assert assess(True, SCOPE, {"log": DEADLINE}, (early_end, later), AS_OF) == expected
    assert assess(True, SCOPE, {"log": DEADLINE}, (later, early_end), AS_OF) == expected


def test_malformed_recording_does_not_mask_confirmed_miss() -> None:
    """A malformed observation cannot reverse an otherwise settled recording failure."""
    records = (
        RecordingObservation("screen", SCOPE, "confirmed-miss", DEADLINE, False),
        RecordingObservation("screen", SCOPE, "future", AS_OF + timedelta(seconds=1), True),
    )
    expected = Result(State.FALSE, "provider_recording_failed", ("confirmed-miss", "future"))
    assert assess_provider_recording(True, SCOPE, ("screen",), records, AS_OF) == expected
    assert assess_provider_recording(True, SCOPE, ("screen",), records[::-1], AS_OF) == expected


@pytest.mark.parametrize(
    ("assess", "reason"),
    [(assess_provider_retention, "provider_retention"), (assess_deployer_retention, "deployer_retention")],
)
def test_malformed_retention_does_not_mask_confirmed_failure(assess, reason: str) -> None:
    """A malformed observation cannot contradict an otherwise settled early deletion."""
    records = (
        RetentionObservation("log", SCOPE, "deleted", DEADLINE - timedelta(seconds=1), True),
        RetentionObservation("log", SCOPE, "future", AS_OF + timedelta(seconds=1), False),
    )
    expected = Result(State.FALSE, f"{reason}_failed", ("deleted", "future"))
    assert assess(True, SCOPE, {"log": DEADLINE}, records, AS_OF) == expected
    assert assess(True, SCOPE, {"log": DEADLINE}, records[::-1], AS_OF) == expected


@pytest.mark.parametrize(
    ("assess", "reason"),
    [(assess_provider_retention, "provider_retention"), (assess_deployer_retention, "deployer_retention")],
)
@pytest.mark.parametrize("observations", [None, 123, (None,)])
def test_retention_rejects_malformed_observation_container(assess, reason: str, observations: object) -> None:
    """Malformed retention evidence leaves both custody assessments unresolved."""
    evidence = cast(tuple[RetentionObservation, ...], observations)
    assert assess(True, SCOPE, {"log": DEADLINE}, evidence, AS_OF) == Result(
        State.UNDETERMINED, f"{reason}_evidence_unsettled"
    )


class _MissingDeadline(Mapping[str, datetime]):
    """Enumerate a log whose deadline cannot be retrieved."""

    def __iter__(self) -> Iterator[str]:
        return iter(("log",))

    def __len__(self) -> int:
        return 1

    def __getitem__(self, log_id: str) -> datetime:
        raise KeyError(log_id)


@pytest.mark.parametrize(
    ("assess", "reason"),
    [(assess_provider_retention, "provider_retention"), (assess_deployer_retention, "deployer_retention")],
)
@pytest.mark.parametrize("records", [(), (RetentionObservation("log", SCOPE, "observed", DEADLINE, True),)])
def test_retention_with_unavailable_deadline(assess, reason: str, records: tuple[RetentionObservation, ...]) -> None:
    """Preserve usable evidence references while leaving retention unresolved."""
    assert assess(True, SCOPE, _MissingDeadline(), records, AS_OF) == Result(
        State.UNDETERMINED, f"{reason}_evidence_unsettled", tuple(record.evidence_ref for record in records)
    )


@pytest.mark.parametrize(
    ("assess", "reason"),
    [(assess_provider_retention, "provider_retention"), (assess_deployer_retention, "deployer_retention")],
)
@pytest.mark.parametrize("deadlines", [("log",), "log", 123])
def test_retention_rejects_non_mapping_deadlines(assess, reason: str, deadlines: object) -> None:
    """A malformed inventory cannot settle the retention scope."""
    evidence = cast(Mapping[str, datetime], deadlines)
    assert assess(True, SCOPE, evidence, (), AS_OF) == Result(State.UNDETERMINED, f"{reason}_scope_unsettled")
