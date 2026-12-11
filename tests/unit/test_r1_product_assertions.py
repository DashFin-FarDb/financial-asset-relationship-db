"""Provisional DAS-118 product cases P01–P09."""

from typing import cast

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

pytestmark = pytest.mark.unit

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
def test_assignment_cases(facts: Applicability, roster: dict[str, bool] | None, state: State, reason: str) -> None:
    """Check assignment evidence and applicability gates on repeat evaluation."""
    expected = Result(state, reason)
    assert assess_assignment(facts, FUNCTIONS, roster) == expected
    assert assess_assignment(facts, FUNCTIONS, roster) == expected


@pytest.mark.parametrize(
    ("version", "observations", "reason", "refs"),
    [
        (
            "v1",
            (OverrideObservation("v1", "attempt", True, "obs-b"), OverrideObservation("v1", "attempt", False, "obs-a")),
            "conflicting_override_observations",
            ("obs-a", "obs-b"),
        ),
        (
            "v2",
            (OverrideObservation("v1", "attempt", True, "obs-v1"),),
            "override_evidence_version_mismatch",
            ("obs-v1",),
        ),
    ],
    ids=["P05", "P06"],
)
def test_override_cases(
    version: str, observations: tuple[OverrideObservation, ...], reason: str, refs: tuple[str, ...]
) -> None:
    """Keep conflicting or version-mismatched observations unresolved."""
    expected = Result(State.UNDETERMINED, reason, refs)
    assert assess_override(IN_SCOPE, version, "attempt", observations) == expected
    assert assess_override(IN_SCOPE, version, "attempt", observations[::-1]) == expected


@pytest.mark.parametrize(
    ("facts", "state", "reason"),
    [
        (Applicability(None, Classification.EXEMPT), State.NOT_APPLICABLE, "high_risk_exception"),
        (Applicability(False, Classification.EXEMPT), State.NOT_APPLICABLE, "outside_eu_scope"),
        (Applicability(cast(bool, "false"), Classification.HIGH_RISK), State.UNDETERMINED, "eu_nexus_unsettled"),
    ],
)
def test_applicability_gate_precedence(facts: Applicability, state: State, reason: str) -> None:
    """Preserve settled exclusions and require a real Boolean nexus."""
    expected = Result(state, reason)
    assert assess_assignment(facts, FUNCTIONS, {"screening": True, "escalation": True}) == expected
    assert assess_override(facts, "v1", "attempt", ()) == expected


@pytest.mark.parametrize("bad_outcome", [1, 0, "false"])
def test_override_requires_boolean_observations(bad_outcome: object) -> None:
    """Reject malformed evidence even when a valid observation is also present."""
    observations = (
        OverrideObservation("v1", "attempt", True, "valid"),
        OverrideObservation("v1", "attempt", cast(bool, bad_outcome), "malformed"),
    )
    assert assess_override(IN_SCOPE, "v1", "attempt", observations) == Result(
        State.UNDETERMINED, "invalid_override_outcome", ("malformed", "valid")
    )


@pytest.mark.parametrize(("version", "attempt"), [("", "attempt"), ("v1", " "), (" ", "attempt"), ("v1", "")])
def test_override_requires_bound_identity(version: str, attempt: str) -> None:
    """Matching blank identifiers do not establish an override."""
    evidence = (OverrideObservation(version, attempt, True, "unbound"),)
    assert assess_override(IN_SCOPE, version, attempt, evidence) == Result(
        State.UNDETERMINED, "override_identity_unsettled"
    )


@pytest.mark.parametrize("version", ["v1", "v2"], ids=["current", "prior"])
@pytest.mark.parametrize("bad_ref", ["", " ", None, 123, []], ids=["empty", "blank", "null", "number", "unhashable"])
def test_override_rejects_malformed_evidence_refs(version: str, bad_ref: object) -> None:
    """Return an unresolved result and retain only usable references."""
    observations = (
        OverrideObservation("v1", "attempt", True, "valid"),
        OverrideObservation("v1", "attempt", True, cast(str, bad_ref)),
    )
    expected = Result(State.UNDETERMINED, "invalid_override_evidence_ref", ("valid",))
    assert assess_override(IN_SCOPE, version, "attempt", observations) == expected
    assert assess_override(IN_SCOPE, version, "attempt", observations[::-1]) == expected


@pytest.mark.parametrize(
    ("succeeded", "expected"),
    [
        (True, Result(State.TRUE, "override_observed", ("current",))),
        (False, Result(State.FALSE, "override_failed", ("current",))),
    ],
)
def test_override_uses_current_evidence_when_available(succeeded: bool, expected: Result) -> None:
    """Usable current observations take precedence over prior-version records."""
    observations = (
        OverrideObservation("v1", "attempt", True, ""),
        OverrideObservation("v2", "attempt", succeeded, "current"),
    )
    assert assess_override(IN_SCOPE, "v2", "attempt", observations) == expected
