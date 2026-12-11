"""Provisional R1 product checks for provider logging and retention."""

from datetime import datetime, timedelta, timezone
from typing import cast

import pytest

from src.regulatory_audit.r1 import Result, State
from src.regulatory_audit.r1_evidence import (
    RecordingObservation,
    RetentionObservation,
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
