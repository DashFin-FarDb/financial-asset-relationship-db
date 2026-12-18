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
    evidence_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class OverrideObservation:
    """Outcome observed for one system version and override attempt."""

    version: str
    attempt: str
    succeeded: bool
    evidence_ref: str


def _gated_result(facts: Applicability) -> Result | None:
    """Return a settled exclusion or unresolved gate before testing evidence."""
    if facts.eu_nexus is False:
        return Result(State.NOT_APPLICABLE, "outside_eu_scope")
    if facts.classification is Classification.EXEMPT:
        return Result(State.NOT_APPLICABLE, "high_risk_exception")
    if facts.eu_nexus is not True:
        return Result(State.UNDETERMINED, "eu_nexus_unsettled")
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


def _is_nonblank_text(value: object) -> bool:
    """Check an identifier or reference without coercing malformed values."""
    return isinstance(value, str) and bool(value.strip())


def _assess_current_override(observations: tuple[OverrideObservation, ...], refs: tuple[str, ...]) -> Result:
    """Compare version-matched observations with usable evidence references."""
    if any(record.succeeded is not True and record.succeeded is not False for record in observations):
        return Result(State.UNDETERMINED, "invalid_override_outcome", refs)
    outcomes = {record.succeeded for record in observations}
    if len(outcomes) > 1:
        return Result(State.UNDETERMINED, "conflicting_override_observations", refs)
    if True in outcomes:
        return Result(State.TRUE, "override_observed", refs)
    return Result(State.FALSE, "override_failed", refs)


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
    if not (_is_nonblank_text(version) and _is_nonblank_text(attempt)):
        return Result(State.UNDETERMINED, "override_identity_unsettled")

    relevant = tuple(record for record in observations if record.attempt == attempt)
    if not relevant:
        return Result(State.UNDETERMINED, "override_evidence_missing")
    current = tuple(record for record in relevant if record.version == version)
    selected = current or relevant
    valid_refs = tuple(record.evidence_ref for record in selected if _is_nonblank_text(record.evidence_ref))
    refs = tuple(sorted(set(valid_refs)))
    if len(valid_refs) != len(selected):
        return Result(State.UNDETERMINED, "invalid_override_evidence_ref", refs)
    if not current:
        return Result(State.UNDETERMINED, "override_evidence_version_mismatch", refs)
    return _assess_current_override(current, refs)
