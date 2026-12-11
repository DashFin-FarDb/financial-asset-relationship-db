"""Bounded R1 product predicates over previously assessed facts and evidence."""

from collections.abc import Mapping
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


@dataclass(frozen=True)
class OverrideObservation:
    """Outcome observed for one system version and override attempt."""

    version: str
    attempt: str
    succeeded: bool


def _gated_result(facts: Applicability) -> Result | None:
    if facts.eu_nexus is False:
        return Result(State.NOT_APPLICABLE, "outside_eu_scope")
    if facts.eu_nexus is None:
        return Result(State.UNDETERMINED, "eu_nexus_unsettled")
    if facts.classification is Classification.EXEMPT:
        return Result(State.NOT_APPLICABLE, "high_risk_exception")
    if facts.classification is not Classification.HIGH_RISK:
        return Result(State.UNDETERMINED, "classification_unsettled")
    return None


def assess_assignment(
    facts: Applicability,
    required_functions: tuple[str, ...],
    roster: Mapping[str, bool | None] | None,
) -> Result:
    """Assess assignments using current, reviewed roster facts.

    True represents a supported assignment and accepted determination.
    False represents confirmed non-assignment. Missing or None is unknown.
    """
    gate = _gated_result(facts)
    if gate is not None:
        return gate
    if not required_functions:
        return Result(State.UNDETERMINED, "required_functions_unsettled")
    if roster is None:
        return Result(State.UNDETERMINED, "roster_missing")
    assignments = tuple(roster.get(function) for function in required_functions)
    if any(assignment is False for assignment in assignments):
        return Result(State.FALSE, "required_function_unassigned")
    if all(assignment is True for assignment in assignments):
        return Result(State.TRUE, "required_assignments_supported")
    return Result(State.UNDETERMINED, "assignment_evidence_incomplete")


def assess_override(
    facts: Applicability,
    version: str,
    attempt: str,
    observations: tuple[OverrideObservation, ...],
) -> Result:
    """Assess one override attempt from equally applicable observations."""
    gate = _gated_result(facts)
    if gate is not None:
        return gate
    relevant = tuple(record for record in observations if record.attempt == attempt)
    outcomes = {record.succeeded for record in relevant if record.version == version}
    if not outcomes:
        reason = "override_evidence_version_mismatch" if relevant else "override_evidence_missing"
        return Result(State.UNDETERMINED, reason)
    if len(outcomes) > 1:
        return Result(State.UNDETERMINED, "conflicting_override_observations")
    if True in outcomes:
        return Result(State.TRUE, "override_observed")
    return Result(State.FALSE, "override_failed")
