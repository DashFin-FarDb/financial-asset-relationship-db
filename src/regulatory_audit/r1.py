"""Bounded R1 product predicates over previously assessed facts and evidence."""

from dataclasses import dataclass
from enum import Enum


class State(str, Enum):
    """Result of assessing a single bounded assertion."""

    TRUE = "True"
    FALSE = "False"
    UNDETERMINED = "Undetermined"
    NOT_APPLICABLE = "Not Applicable"


class Classification(str, Enum):
    """Recorded classification supplied by the product review."""

    HIGH_RISK = "high_risk"
    EXEMPT = "high_risk_exception"
    UNDETERMINED = "undetermined"


@dataclass(frozen=True)
class Applicability:
    """Settled inputs for the scoped high-risk duty at the assessment date."""

    eu_nexus: bool | None
    classification: Classification


@dataclass(frozen=True)
class Result:
    """Assertion state with a stable reason for review and replay."""

    state: State
    reason: str
    evidence_refs: tuple[str, ...] = ()
