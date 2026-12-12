"""Exercise flowchart routing over synthetic reviewed R1 facts."""

import json
from datetime import datetime, timezone
from typing import cast

import pytest

from src.regulatory_audit.r1 import Applicability, Classification, Result, State
from src.regulatory_audit.r1_evidence import NoticeObservation
from src.regulatory_audit.r1_routing import ReviewedRoute, assess_prohibition_screening, assess_r1_use

pytestmark = pytest.mark.unit
AS_OF = datetime(2028, 9, 2, tzinfo=timezone.utc)
SCOPE = "recruitment-deployment-v2"


@pytest.mark.parametrize(
    ("route", "expected"),
    [
        (ReviewedRoute("deployer", True, Applicability(True, Classification.HIGH_RISK), True), State.TRUE),
        (ReviewedRoute("deployer", True, Applicability(True, Classification.HIGH_RISK)), State.UNDETERMINED),
        (ReviewedRoute("deployer", True, Applicability(True, Classification.HIGH_RISK), False), State.NOT_APPLICABLE),
        (ReviewedRoute("provider", True, Applicability(True, Classification.HIGH_RISK)), State.NOT_APPLICABLE),
        (ReviewedRoute("deployer", False, Applicability(True, Classification.HIGH_RISK)), State.NOT_APPLICABLE),
        (ReviewedRoute("deployer", True, Applicability(True, Classification.EXEMPT)), State.NOT_APPLICABLE),
        (ReviewedRoute("deployer", True, Applicability(None, Classification.HIGH_RISK)), State.UNDETERMINED),
        (ReviewedRoute("deployer", True, Applicability(True, Classification.UNDETERMINED)), State.UNDETERMINED),
    ],
)
def test_notice_route_and_export(route: ReviewedRoute, expected: State) -> None:
    """Keep deterministic exports, excluded duties and unsettled routing distinct."""
    a = NoticeObservation("applicant-a", SCOPE, "notice-a", AS_OF)
    b = NoticeObservation("applicant-b", SCOPE, "notice-b", AS_OF)
    first, _ = assess_r1_use(
        route=route,
        rule_version="r1-notice-v1",
        assessed_at=AS_OF,
        scope_ref=SCOPE,
        applicability_ref="route-review",
        recipients=("applicant-a", "applicant-b"),
        observations=(a, b),
        reviewed_prohibited_use=None,
        prohibition_review_ref=None,
    )
    replay, _ = assess_r1_use(
        route=route,
        rule_version="r1-notice-v1",
        assessed_at=AS_OF,
        scope_ref=SCOPE,
        applicability_ref="route-review",
        recipients=("applicant-a", "applicant-b"),
        observations=(b, a),
        reviewed_prohibited_use=None,
        prohibition_review_ref=None,
    )
    assert json.dumps(first) == json.dumps(replay)
    assert json.loads(json.dumps(first))["outcome"] == expected.value
    assert first["evidence_refs"] == (["notice-a", "notice-b"] if expected is State.TRUE else [])


@pytest.mark.parametrize(
    ("classification", "notice_state"),
    [(Classification.HIGH_RISK, State.UNDETERMINED), (Classification.EXEMPT, State.NOT_APPLICABLE)],
)
@pytest.mark.parametrize(
    ("found", "screening"),
    [
        (True, Result(State.FALSE, "reviewed_prohibition_found", ("screen-review",))),
        (False, Result(State.TRUE, "reviewed_prohibition_absent", ("screen-review",))),
        (None, Result(State.UNDETERMINED, "prohibition_review_unsettled")),
        (cast(bool, 0), Result(State.UNDETERMINED, "prohibition_review_unsettled")),
        (cast(bool, "false"), Result(State.UNDETERMINED, "prohibition_review_unsettled")),
    ],
)
def test_prohibition_screening_is_independent(
    classification: Classification, notice_state: State, found: bool | None, screening: Result
) -> None:
    """Duty exclusion never skips or supplies a result for the prohibition check."""
    notice, result = assess_r1_use(
        route=ReviewedRoute("deployer", True, Applicability(True, classification), True),
        rule_version="r1-notice-v1",
        assessed_at=AS_OF,
        scope_ref=SCOPE,
        applicability_ref="route-review",
        recipients=("applicant-a",),
        observations=(),
        reviewed_prohibited_use=found,
        prohibition_review_ref="screen-review" if found is not None else None,
    )
    assert notice["outcome"] is notice_state
    assert result == screening


def test_combined_export_rejects_missing_notice_reference() -> None:
    """The combined export still requires a settled notice reference."""
    with pytest.raises(ValueError, match="Settled applicability requires"):
        assess_r1_use(
            route=ReviewedRoute("deployer", True, Applicability(True, Classification.EXEMPT), True),
            rule_version="r1-notice-v1",
            assessed_at=AS_OF,
            scope_ref=SCOPE,
            applicability_ref=None,
            recipients=None,
            observations=(),
            reviewed_prohibited_use=True,
            prohibition_review_ref="screen-review",
        )


def test_standalone_prohibition_screening() -> None:
    """Evaluate a reviewed prohibition without any notice inputs."""
    assert assess_prohibition_screening(True, "screen-review") == Result(
        State.FALSE, "reviewed_prohibition_found", ("screen-review",)
    )
