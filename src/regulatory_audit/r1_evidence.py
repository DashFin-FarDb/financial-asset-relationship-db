"""Bounded applicant notice checks over reviewed R1 facts."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum, auto

from src.regulatory_audit.r1 import Result, State


class _EvidenceIssue(Enum):
    """Distinguish unusable records from conflicts between usable records."""

    MALFORMED = auto()


_Outcome = bool | None | _EvidenceIssue


@dataclass(frozen=True)
class NoticeObservation:
    """Reviewed notice outcome for a recipient in one assessment scope."""

    recipient: str
    scope: str
    evidence_ref: str
    notified_at: datetime | None
    confirmed_miss: bool = False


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


def _summarize(findings: Mapping[str, set[_Outcome]], refs: set[str], reason: str) -> Result:
    """Report a confirmed miss, otherwise require consistent support across scope."""
    evidence_refs = tuple(sorted(refs))
    # An unusable record cannot contradict a confirmed failure.
    incomplete = {None, _EvidenceIssue.MALFORMED}
    if any(outcomes - incomplete == {False} for outcomes in findings.values()):
        return Result(State.FALSE, f"{reason}_failed", evidence_refs)
    if findings and all(outcomes - {None} == {True} for outcomes in findings.values()):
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


def _notice_outcome(record: NoticeObservation, as_of: datetime) -> _Outcome:
    """Use an explicit miss or an observed notification, by the assessment time."""
    if record.confirmed_miss is True:
        return False if record.notified_at is None else _EvidenceIssue.MALFORMED
    if record.confirmed_miss is not False:
        return _EvidenceIssue.MALFORMED
    if record.notified_at is None:
        return None
    notified = _utc(record.notified_at)
    if notified is None or notified > as_of:
        return _EvidenceIssue.MALFORMED
    return True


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
