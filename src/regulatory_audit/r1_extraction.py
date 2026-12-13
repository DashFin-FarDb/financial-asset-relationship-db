"""Extract a replayable R1 applicant notice assessment for the product handoff."""

from datetime import datetime, timezone
from typing import Literal, TypedDict

from src.regulatory_audit.r1 import State
from src.regulatory_audit.r1_evidence import NoticeObservation, assess_applicant_notice


class AssertionRecord(TypedDict):
    """Versioned JSON record exported by the regulatory product."""

    schema_version: Literal[1]
    obligation_id: str
    rule_version: str
    assessed_at: str
    scope_ref: str
    applicability_ref: str | None
    applies: bool | None
    outcome: State
    reason: str
    evidence_refs: list[str]


def extract_applicant_notice(
    *,
    rule_version: str,
    assessed_at: datetime,
    scope_ref: str,
    applies: bool | None,
    applicability_ref: str | None,
    recipients: tuple[str, ...] | None,
    observations: tuple[NoticeObservation, ...],
) -> AssertionRecord:
    """Evaluate reviewed facts and preserve the assessment context and result."""
    if not isinstance(assessed_at, datetime) or assessed_at.utcoffset() is None:
        raise ValueError("Assessment time must include a timezone")
    if not isinstance(rule_version, str) or not rule_version.strip():
        raise ValueError("Rule version is required")
    if not isinstance(scope_ref, str) or not scope_ref.strip():
        raise ValueError("Scope reference must be a nonblank string")
    if applies is not None and not isinstance(applies, bool):
        raise ValueError("Applicability must be a Boolean or None")
    if applicability_ref is not None and (not isinstance(applicability_ref, str) or not applicability_ref.strip()):
        raise ValueError("Applicability reference must be a nonblank string")
    if applies is not None and applicability_ref is None:
        raise ValueError("Settled applicability requires a determination reference")
    assessment_time = assessed_at.astimezone(timezone.utc)
    result = assess_applicant_notice(applies, scope_ref, recipients, observations, assessment_time)
    return {
        "schema_version": 1,
        "obligation_id": "R1-APPLICANT-NOTICE",
        "rule_version": rule_version,
        "assessed_at": assessment_time.isoformat(),
        "scope_ref": scope_ref,
        "applicability_ref": applicability_ref,
        "applies": applies,
        "outcome": result.state,
        "reason": result.reason,
        "evidence_refs": list(result.evidence_refs),
    }
