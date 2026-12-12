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
    if assessed_at.utcoffset() is None:
        raise ValueError("Assessment time must include a timezone")
    if not rule_version.strip() or not scope_ref.strip():
        raise ValueError("Rule version and scope reference are required")
    if applies is not None and (applicability_ref is None or not applicability_ref.strip()):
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
        "outcome": result.state,
        "reason": result.reason,
        "evidence_refs": list(result.evidence_refs),
    }
