"""Route the R1 applicant notice check and carry independent screening results."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from src.regulatory_audit.r1 import Applicability, Classification, Result, State
from src.regulatory_audit.r1_evidence import NoticeObservation
from src.regulatory_audit.r1_extraction import AssertionRecord, extract_applicant_notice


@dataclass(frozen=True)
class ReviewedRoute:
    """Reviewed facts for one system use, operator role and assessment scope."""

    role: Literal["provider", "deployer"] | None
    recruitment_use: bool | None
    applicability: Applicability
    date_applies: bool | None = None

    def applicant_notice_applies(self) -> bool | None:
        """Select the bounded R1 deployer check from reviewed facts."""
        facts = self.applicability
        if (
            self.role == "provider"
            or self.recruitment_use is False
            or self.date_applies is False
            or facts.eu_nexus is False
            or facts.classification is Classification.EXEMPT
        ):
            return False
        if (
            self.role == "deployer"
            and self.recruitment_use is True
            and self.date_applies is True
            and facts.eu_nexus is True
            and facts.classification is Classification.HIGH_RISK
        ):
            return True
        return None


def assess_prohibition_screening(reviewed_prohibited_use: bool | None, prohibition_review_ref: str | None) -> Result:
    """Evaluate reviewed prohibition screening independently of notice export."""
    if reviewed_prohibited_use is not True and reviewed_prohibited_use is not False:
        return Result(State.UNDETERMINED, "prohibition_review_unsettled")
    if not isinstance(prohibition_review_ref, str) or not prohibition_review_ref.strip():
        raise ValueError("Settled prohibition screening requires a review reference")
    return Result(
        State.FALSE if reviewed_prohibited_use else State.TRUE,
        "reviewed_prohibition_found" if reviewed_prohibited_use else "reviewed_prohibition_absent",
        (prohibition_review_ref,),
    )


def assess_r1_use(
    *,
    route: ReviewedRoute,
    rule_version: str,
    assessed_at: datetime,
    scope_ref: str,
    applicability_ref: str | None,
    recipients: tuple[str, ...] | None,
    observations: tuple[NoticeObservation, ...],
    reviewed_prohibited_use: bool | None,
    prohibition_review_ref: str | None,
) -> tuple[AssertionRecord, Result]:
    """Return notice evidence and an independent reviewed prohibition result."""
    screening = assess_prohibition_screening(reviewed_prohibited_use, prohibition_review_ref)

    notice = extract_applicant_notice(
        rule_version=rule_version,
        assessed_at=assessed_at,
        scope_ref=scope_ref,
        applies=route.applicant_notice_applies(),
        applicability_ref=applicability_ref,
        recipients=recipients,
        observations=observations,
    )
    return notice, screening
