"""Bounded notice and logging checks over reviewed R1 facts."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum, auto

from src.regulatory_audit.r1 import Result, State


class _EvidenceIssue(Enum):
    """Distinguish unusable records from conflicts between usable records."""

    MALFORMED = auto()
    CONTRADICTORY = auto()


_Outcome = bool | None | _EvidenceIssue


@dataclass(frozen=True)
class NoticeObservation:
    """Reviewed notice outcome for a recipient in one assessment scope."""

    recipient: str
    scope: str
    evidence_ref: str
    notified_at: datetime | None
    confirmed_miss: bool = False


@dataclass(frozen=True)
class RecordingObservation:
    """Reviewed automatic recording result for one exercised event."""

    event_id: str
    scope: str
    evidence_ref: str
    observed_at: datetime
    automatically_recorded: bool | None


@dataclass(frozen=True)
class RetentionObservation:
    """Reviewed continuous retention through an instant, or ending at it."""

    log_id: str
    scope: str
    evidence_ref: str
    retained_until: datetime
    ended: bool


def _utc(value: datetime | None) -> datetime | None:
    """Require a timezone so replay cannot depend on the host clock or locale."""
    if isinstance(value, datetime) and value.utcoffset() is not None:
        return value.astimezone(timezone.utc)
    return None


def _applicability(applies: bool | None, article: str = "article_26") -> Result | None:
    """Evaluate the recorded applicability decision before evidence."""
    if applies is False:
        return Result(State.NOT_APPLICABLE, f"{article}_duty_excluded")
    if applies is not True:
        return Result(State.UNDETERMINED, f"{article}_applicability_unsettled")
    return None


def _summarize(
    findings: Mapping[str, set[_Outcome]],
    refs: set[str],
    reason: str,
    *,
    allow_pending: bool = False,
) -> Result:
    """Report a confirmed miss, otherwise require consistent support across scope."""
    evidence_refs = tuple(sorted(refs))
    # An unusable record cannot contradict a confirmed failure.
    incomplete = {None, _EvidenceIssue.MALFORMED}
    if any(outcomes - incomplete == {False} for outcomes in findings.values()):
        return Result(State.FALSE, f"{reason}_failed", evidence_refs)
    supported = (
        all(outcomes - {None} == {True} for outcomes in findings.values())
        if allow_pending
        else all(outcomes == {True} for outcomes in findings.values())
    )
    if findings and supported:
        return Result(State.TRUE, f"{reason}_supported", evidence_refs)
    return Result(State.UNDETERMINED, f"{reason}_evidence_unsettled", evidence_refs)


def _usable_ref(value: object) -> bool:
    """Require a usable evidence identifier without coercion."""
    return isinstance(value, str) and bool(value.strip())


def _notice_findings(
    scope: str,
    recipients: tuple[str, ...] | None,
    observations: tuple[NoticeObservation, ...],
    evaluate: Callable[[NoticeObservation], _Outcome],
    reason: str,
) -> Result:
    """Evaluate only the established recipient cohort and current scope."""
    if (
        not _usable_ref(scope)
        or not isinstance(recipients, tuple)
        or not recipients
        or not all(map(_usable_ref, recipients))
    ):
        return Result(State.UNDETERMINED, f"{reason}_scope_unsettled")
    if not isinstance(observations, tuple) or any(not isinstance(record, NoticeObservation) for record in observations):
        return Result(State.UNDETERMINED, f"{reason}_evidence_unsettled")
    findings: dict[str, set[_Outcome]] = {recipient: set() for recipient in recipients}
    refs: set[str] = set()
    for record in observations:
        if record.scope != scope:
            continue
        if not _usable_ref(record.recipient):
            return Result(State.UNDETERMINED, f"{reason}_recipient_unsettled")
        if record.recipient not in findings:
            continue
        usable = _usable_ref(record.evidence_ref)
        if usable:
            refs.add(record.evidence_ref)
        findings[record.recipient].add(evaluate(record) if usable else _EvidenceIssue.MALFORMED)
    return _summarize(findings, refs, reason)


def _notice_outcome(record: NoticeObservation, as_of: datetime, before: datetime | None = None) -> _Outcome:
    """Use an explicit miss or an observed notification, with optional cutoff."""
    if record.confirmed_miss is True:
        return False if record.notified_at is None else _EvidenceIssue.MALFORMED
    if record.confirmed_miss is not False:
        return _EvidenceIssue.MALFORMED
    if record.notified_at is None:
        return None
    notified = _utc(record.notified_at)
    if notified is None or notified > as_of:
        return _EvidenceIssue.MALFORMED
    return before is None or notified < before


def assess_applicant_notice(
    applies: bool | None,
    scope: str,
    recipients: tuple[str, ...] | None,
    observations: tuple[NoticeObservation, ...],
    as_of: datetime,
) -> Result:
    """Check notification evidence for the settled Art. 26(11) applicant cohort."""
    gate = _applicability(applies)
    if gate is not None:
        return gate
    cutoff = _utc(as_of)
    if cutoff is None:
        return Result(State.UNDETERMINED, "assessment_time_unsettled")
    return _notice_findings(
        scope, recipients, observations, lambda record: _notice_outcome(record, cutoff), "applicant_notice"
    )


def assess_worker_notice(
    applies: bool | None,
    scope: str,
    recipients: tuple[str, ...] | None,
    observations: tuple[NoticeObservation, ...],
    as_of: datetime,
    first_use: datetime | None,
) -> Result:
    """Check Art. 26(7) worker and representative notices before workplace use."""
    gate = _applicability(applies)
    if gate is not None:
        return gate
    cutoff, use = _utc(as_of), _utc(first_use)
    if cutoff is None or use is None or use > cutoff:
        return Result(State.UNDETERMINED, "first_use_unsettled")
    return _notice_findings(
        scope, recipients, observations, lambda record: _notice_outcome(record, cutoff, use), "worker_notice"
    )


def _recording_outcome(record: RecordingObservation, as_of: datetime) -> _Outcome:
    """Distinguish a missing event outcome from malformed recording evidence."""
    observed = _utc(record.observed_at)
    outcome = record.automatically_recorded
    if observed is None or observed > as_of or (outcome is not None and type(outcome) is not bool):
        return _EvidenceIssue.MALFORMED
    return outcome


def assess_provider_recording(
    applies: bool | None,
    scope: str,
    expected_events: tuple[str, ...] | None,
    observations: tuple[RecordingObservation, ...],
    as_of: datetime,
) -> Result:
    """Check automatic recording for the selected Art. 12(1) event exercises."""
    gate = _applicability(applies, "article_12")
    if gate is not None:
        return gate
    cutoff = _utc(as_of)
    if cutoff is None:
        return Result(State.UNDETERMINED, "assessment_time_unsettled")
    if not _usable_ref(scope) or not isinstance(expected_events, tuple) or not expected_events:
        return Result(State.UNDETERMINED, "provider_recording_scope_unsettled")
    if not all(map(_usable_ref, expected_events)):
        return Result(State.UNDETERMINED, "provider_recording_scope_unsettled")
    if not isinstance(observations, tuple):
        return Result(State.UNDETERMINED, "provider_recording_evidence_unsettled")

    findings: dict[str, set[_Outcome]] = {event_id: set() for event_id in expected_events}
    refs: set[str] = set()
    for record in observations:
        if not isinstance(record, RecordingObservation):
            return Result(State.UNDETERMINED, "provider_recording_evidence_unsettled")
        if record.scope != scope:
            continue
        if not _usable_ref(record.event_id):
            return Result(State.UNDETERMINED, "provider_recording_event_identity_unsettled")
        if record.event_id not in findings:
            continue
        outcome: _Outcome = _EvidenceIssue.MALFORMED
        if _usable_ref(record.evidence_ref):
            refs.add(record.evidence_ref)
            outcome = _recording_outcome(record, cutoff)
        findings[record.event_id].add(outcome)
    return _summarize(findings, refs, "provider_recording", allow_pending=True)


def _retention_outcome(retained_until: datetime, ended: bool, deadline: datetime) -> _Outcome:
    """Distinguish early deletion from evidence that merely ends before the deadline."""
    if retained_until >= deadline:
        return True
    return False if ended else None


def _retention_timeline_conflicts(timeline: set[tuple[datetime, bool]]) -> bool:
    """Check for different end times or retention observed after a confirmed end."""
    ends = {instant for instant, ended in timeline if ended}
    return bool(ends) and max(instant for instant, _ in timeline) > min(ends)


def _assess_log_retention(
    records: list[RetentionObservation],
    deadline: datetime | None,
    cutoff: datetime,
    refs: set[str],
) -> set[_Outcome]:
    """Assess one log's evidence and check its timeline for contradictions."""
    outcomes: set[_Outcome] = set()
    timeline: set[tuple[datetime, bool]] = set()
    for record in records:
        usable = _usable_ref(record.evidence_ref)
        if usable:
            refs.add(record.evidence_ref)
        retained_until = _utc(record.retained_until)
        if not usable or retained_until is None or retained_until > cutoff or type(record.ended) is not bool:
            outcomes.add(_EvidenceIssue.MALFORMED)
            continue
        timeline.add((retained_until, record.ended))
        outcomes.add(
            _retention_outcome(retained_until, record.ended, deadline)
            if deadline is not None
            else _EvidenceIssue.MALFORMED
        )
    if _retention_timeline_conflicts(timeline):
        outcomes.add(_EvidenceIssue.CONTRADICTORY)
    return outcomes


def _assess_retention(
    applies: bool | None,
    scope: str,
    deadlines: Mapping[str, datetime] | None,
    observations: tuple[RetentionObservation, ...],
    as_of: datetime,
    *,
    article: str,
    reason: str,
) -> Result:
    """Check continuous retention within one reviewed custody scope."""
    gate = _applicability(applies, article)
    if gate is not None:
        return gate
    cutoff = _utc(as_of)
    if (
        cutoff is None
        or not _usable_ref(scope)
        or not isinstance(deadlines, Mapping)
        or not deadlines
        or not all(map(_usable_ref, deadlines))
    ):
        return Result(State.UNDETERMINED, f"{reason}_scope_unsettled")

    if not isinstance(observations, tuple):
        return Result(State.UNDETERMINED, f"{reason}_evidence_unsettled")

    by_log: dict[str, list[RetentionObservation]] = {log_id: [] for log_id in deadlines}
    for record in observations:
        if not isinstance(record, RetentionObservation):
            return Result(State.UNDETERMINED, f"{reason}_evidence_unsettled")
        if record.scope != scope:
            continue
        if not _usable_ref(record.log_id):
            return Result(State.UNDETERMINED, f"{reason}_log_identity_unsettled")
        if record.log_id in by_log:
            by_log[record.log_id].append(record)

    refs: set[str] = set()
    findings = {
        log_id: _assess_log_retention(records, _utc(deadlines.get(log_id)), cutoff, refs)
        for log_id, records in by_log.items()
    }
    return _summarize(findings, refs, reason, allow_pending=True)


def assess_deployer_retention(
    applies: bool | None,
    scope: str,
    deadlines: Mapping[str, datetime] | None,
    observations: tuple[RetentionObservation, ...],
    as_of: datetime,
) -> Result:
    """Check Art. 26(6) retention against reviewed deployer custody deadlines."""
    return _assess_retention(
        applies, scope, deadlines, observations, as_of, article="article_26", reason="deployer_retention"
    )


def assess_provider_retention(
    applies: bool | None,
    scope: str,
    deadlines: Mapping[str, datetime] | None,
    observations: tuple[RetentionObservation, ...],
    as_of: datetime,
) -> Result:
    """Check Art. 19(1) retention against reviewed provider custody deadlines."""
    return _assess_retention(
        applies, scope, deadlines, observations, as_of, article="article_19", reason="provider_retention"
    )
