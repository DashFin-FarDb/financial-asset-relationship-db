"""Provisional DAS-118 product cases P01–P09."""

import pytest

from src.regulatory_audit.r1 import (
    Applicability,
    Classification,
    OverrideObservation,
    Result,
    State,
    assess_assignment,
    assess_override,
)

IN_SCOPE = Applicability(True, Classification.HIGH_RISK)
FUNCTIONS = ("screening", "escalation")


@pytest.mark.parametrize(
    ("facts", "roster", "state", "reason"),
    [
        (IN_SCOPE, {"screening": True, "escalation": True}, State.TRUE, "required_assignments_supported"),
        (IN_SCOPE, {"screening": True, "escalation": False}, State.FALSE, "required_function_unassigned"),
        (IN_SCOPE, None, State.UNDETERMINED, "roster_missing"),
        (IN_SCOPE, {"screening": True}, State.UNDETERMINED, "assignment_evidence_incomplete"),
        (Applicability(False, Classification.UNDETERMINED), {}, State.NOT_APPLICABLE, "outside_eu_scope"),
        (Applicability(True, Classification.UNDETERMINED), {}, State.UNDETERMINED, "classification_unsettled"),
        (Applicability(True, Classification.EXEMPT), {}, State.NOT_APPLICABLE, "high_risk_exception"),
    ],
    ids=["P01", "P02", "P03", "P04", "P07", "P08", "P09"],
)
def test_assignment_cases(facts, roster, state, reason):
    """Check assignment evidence and applicability gates on repeat evaluation."""
    expected = Result(state, reason)
    assert assess_assignment(facts, FUNCTIONS, roster) == expected
    assert assess_assignment(facts, FUNCTIONS, roster) == expected


@pytest.mark.parametrize(
    ("version", "observations", "reason"),
    [
        (
            "v1",
            (OverrideObservation("v1", "attempt", True), OverrideObservation("v1", "attempt", False)),
            "conflicting_override_observations",
        ),
        ("v2", (OverrideObservation("v1", "attempt", True),), "override_evidence_version_mismatch"),
    ],
    ids=["P05", "P06"],
)
def test_override_cases(version, observations, reason):
    """Keep conflicting or version-mismatched observations unresolved."""
    expected = Result(State.UNDETERMINED, reason)
    assert assess_override(IN_SCOPE, version, "attempt", observations) == expected
    assert assess_override(IN_SCOPE, version, "attempt", observations[::-1]) == expected
