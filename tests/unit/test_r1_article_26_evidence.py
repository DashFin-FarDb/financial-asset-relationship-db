"""Provisional R1 cases for Article 26 notice and retention evidence."""

import json
from datetime import datetime, timedelta, timezone
from typing import cast

import pytest

from src.regulatory_audit.r1 import Result, State
from src.regulatory_audit.r1_evidence import (
    NoticeObservation,
    RetentionObservation,
    assess_applicant_notice,
    assess_deployer_retention,
    assess_worker_notice,
)
from src.regulatory_audit.r1_extraction import extract_applicant_notice

pytestmark = pytest.mark.unit

SCOPE = "r1-deployment-v2"
AS_OF = datetime(2028, 9, 2, tzinfo=timezone.utc)
FIRST_USE = datetime(2028, 3, 1, tzinfo=timezone.utc)
BEFORE_USE = FIRST_USE - timedelta(seconds=1)
DEADLINE = datetime(2028, 9, 1, tzinfo=timezone.utc)


def notice(recipient, timestamp=BEFORE_USE, *, missed=False, scope=SCOPE, ref=None):
    """Build a synthetic reviewed notice observation."""
    return NoticeObservation(recipient, scope, recipient if ref is None else ref, timestamp, missed)


@pytest.mark.parametrize(
    ("applies", "cohort", "records", "expected"),
    [
        (
            True,
            ("a", "b"),
            (notice("a"), notice("b", AS_OF)),
            Result(State.TRUE, "applicant_notice_supported", ("a", "b")),
        ),
        (
            True,
            ("a", "b"),
            (notice("a"), notice("b", None, missed=True)),
            Result(State.FALSE, "applicant_notice_failed", ("a", "b")),
        ),
        (True, ("a", "b"), (notice("a"),), Result(State.UNDETERMINED, "applicant_notice_evidence_unsettled", ("a",))),
        (
            True,
            cast(tuple[str, ...], "ab"),
            (notice("a"), notice("b")),
            Result(State.UNDETERMINED, "applicant_notice_scope_unsettled"),
        ),
        (
            True,
            ("a",),
            cast(tuple[NoticeObservation, ...], (object(),)),
            Result(State.UNDETERMINED, "applicant_notice_evidence_unsettled"),
        ),
        (True, None, (notice("a"),), Result(State.UNDETERMINED, "applicant_notice_scope_unsettled")),
        (
            True,
            ("a",),
            (notice("a", scope="r1-deployment-v1"),),
            Result(State.UNDETERMINED, "applicant_notice_evidence_unsettled"),
        ),
        (
            True,
            ("a",),
            (notice("a"), notice("a", None, missed=True, ref="miss")),
            Result(State.UNDETERMINED, "applicant_notice_evidence_unsettled", ("a", "miss")),
        ),
        (True, ("a",), (notice("a", ref=" "),), Result(State.UNDETERMINED, "applicant_notice_evidence_unsettled")),
        (False, None, (), Result(State.NOT_APPLICABLE, "article_26_duty_excluded")),
        (None, None, (), Result(State.UNDETERMINED, "article_26_applicability_unsettled")),
    ],
)
def test_applicant_notice(applies, cohort, records, expected):
    """Check the settled cohort without imposing the worker notice cutoff."""
    params = {
        "rule_version": "r1-notice-v1",
        "assessed_at": AS_OF,
        "scope_ref": SCOPE,
        "applies": applies,
        "applicability_ref": "applicability-review" if applies is not None else None,
        "recipients": cohort,
    }
    exported = extract_applicant_notice(**params, observations=records)
    assert exported == extract_applicant_notice(**params, observations=records[::-1])
    assert json.loads(json.dumps(exported)) == {
        "schema_version": 1,
        "obligation_id": "R1-APPLICANT-NOTICE",
        "rule_version": "r1-notice-v1",
        "assessed_at": AS_OF.isoformat(),
        "scope_ref": SCOPE,
        "applicability_ref": params["applicability_ref"],
        "applies": applies,
        "outcome": expected.state.value,
        "reason": expected.reason,
        "evidence_refs": list(expected.evidence_refs),
    }
    assert assess_applicant_notice(applies, SCOPE, cohort, records, AS_OF) == expected
    assert assess_applicant_notice(applies, SCOPE, cohort, records[::-1], AS_OF) == expected


@pytest.mark.parametrize(
    ("applies", "first_use", "recipients", "records", "expected"),
    [
        (
            True,
            FIRST_USE,
            ("worker", "rep"),
            (notice("worker"), notice("rep")),
            Result(State.TRUE, "worker_notice_supported", ("rep", "worker")),
        ),
        (
            True,
            FIRST_USE,
            ("worker", "rep"),
            (notice("worker"), notice("rep", FIRST_USE)),
            Result(State.FALSE, "worker_notice_failed", ("rep", "worker")),
        ),
        (
            True,
            FIRST_USE,
            ("worker",),
            (notice("worker", AS_OF),),
            Result(State.FALSE, "worker_notice_failed", ("worker",)),
        ),
        (
            True,
            FIRST_USE,
            ("worker", "rep"),
            (notice("worker"),),
            Result(State.UNDETERMINED, "worker_notice_evidence_unsettled", ("worker",)),
        ),
        (True, None, ("worker",), (notice("worker"),), Result(State.UNDETERMINED, "first_use_unsettled")),
        (True, FIRST_USE, None, (notice("worker"),), Result(State.UNDETERMINED, "worker_notice_scope_unsettled")),
        (
            True,
            FIRST_USE,
            ("worker",),
            (notice("worker"), notice("worker", FIRST_USE, ref="late")),
            Result(State.UNDETERMINED, "worker_notice_evidence_unsettled", ("late", "worker")),
        ),
        (False, None, None, (), Result(State.NOT_APPLICABLE, "article_26_duty_excluded")),
    ],
)
def test_worker_notice(applies, first_use, recipients, records, expected):
    """Check strict pre-use timing and reviewed recipient coverage."""
    assert assess_worker_notice(applies, SCOPE, recipients, records, AS_OF, first_use) == expected
    assert assess_worker_notice(applies, SCOPE, recipients, records[::-1], AS_OF, first_use) == expected


def retained(until=DEADLINE, *, ended=False, scope=SCOPE, ref="log-ref"):
    """Build synthetic evidence of continuous retention for one log."""
    return RetentionObservation("log", scope, ref, until, ended)


@pytest.mark.parametrize(
    ("applies", "inventory", "records", "expected"),
    [
        (
            True,
            {"log": DEADLINE},
            (retained(ended=True),),
            Result(State.TRUE, "deployer_retention_supported", ("log-ref",)),
        ),
        (True, {"log": DEADLINE}, (retained(AS_OF),), Result(State.TRUE, "deployer_retention_supported", ("log-ref",))),
        (
            True,
            {"log": DEADLINE},
            (retained(DEADLINE - timedelta(seconds=1), ended=True),),
            Result(State.FALSE, "deployer_retention_failed", ("log-ref",)),
        ),
        (
            True,
            {"log": DEADLINE},
            (retained(DEADLINE - timedelta(seconds=1)),),
            Result(State.UNDETERMINED, "deployer_retention_evidence_unsettled", ("log-ref",)),
        ),
        (True, {"log": DEADLINE}, (), Result(State.UNDETERMINED, "deployer_retention_evidence_unsettled")),
        (True, None, (retained(),), Result(State.UNDETERMINED, "deployer_retention_scope_unsettled")),
        (
            True,
            {"log": DEADLINE.replace(tzinfo=None)},
            (retained(),),
            Result(State.UNDETERMINED, "deployer_retention_evidence_unsettled", ("log-ref",)),
        ),
        (
            True,
            {"log": DEADLINE},
            (retained(scope="r1-deployment-v1"),),
            Result(State.UNDETERMINED, "deployer_retention_evidence_unsettled"),
        ),
        (
            True,
            {"log": DEADLINE},
            (retained(), retained(DEADLINE - timedelta(seconds=1), ended=True, ref="deleted")),
            Result(State.UNDETERMINED, "deployer_retention_evidence_unsettled", ("deleted", "log-ref")),
        ),
        (
            True,
            {"log": DEADLINE},
            (retained(AS_OF + timedelta(seconds=1)),),
            Result(State.UNDETERMINED, "deployer_retention_evidence_unsettled", ("log-ref",)),
        ),
        (False, None, (), Result(State.NOT_APPLICABLE, "article_26_duty_excluded")),
        (None, {"log": DEADLINE}, (retained(),), Result(State.UNDETERMINED, "article_26_applicability_unsettled")),
    ],
)
def test_deployer_retention(applies, inventory, records, expected):
    """Check the reviewed deadline, continuity and custody applicability."""
    assert assess_deployer_retention(applies, SCOPE, inventory, records, AS_OF) == expected
    assert assess_deployer_retention(applies, SCOPE, inventory, records[::-1], AS_OF) == expected


@pytest.mark.parametrize(
    ("conclusive", "expected"),
    [
        (notice("a"), Result(State.UNDETERMINED, "applicant_notice_evidence_unsettled", ("a", "incomplete"))),
        (notice("a", None, missed=True), Result(State.FALSE, "applicant_notice_failed", ("a", "incomplete"))),
    ],
)
def test_incomplete_notice_does_not_mask_conclusive_evidence(conclusive: NoticeObservation, expected: Result) -> None:
    """An incomplete account keeps support unsettled without masking a confirmed miss."""
    records = (conclusive, notice("a", None, ref="incomplete"))
    assert assess_applicant_notice(True, SCOPE, ("a",), records, AS_OF) == expected
    assert assess_applicant_notice(True, SCOPE, ("a",), records[::-1], AS_OF) == expected


@pytest.mark.parametrize(
    ("end", "state", "reason"),
    [
        (DEADLINE, State.TRUE, "deployer_retention_supported"),
        (DEADLINE - timedelta(seconds=1), State.FALSE, "deployer_retention_failed"),
    ],
)
def test_incomplete_retention_does_not_mask_conclusive_evidence(end: datetime, state: State, reason: str) -> None:
    """An earlier observation can coexist with later proof or early deletion."""
    records = (
        retained(end - timedelta(seconds=1), ref="earlier"),
        retained(end, ended=True, ref="conclusive"),
    )
    expected = Result(state, reason, ("conclusive", "earlier"))
    assert assess_deployer_retention(True, SCOPE, {"log": DEADLINE}, records, AS_OF) == expected
    assert assess_deployer_retention(True, SCOPE, {"log": DEADLINE}, records[::-1], AS_OF) == expected


@pytest.mark.parametrize("bad_id", [[], "", 123], ids=["unhashable", "blank", "number"])
def test_malformed_notice_recipient_is_unresolved(bad_id: object) -> None:
    """An unbound in-scope observation cannot be assigned to a recipient."""
    records = (notice("a"), NoticeObservation(cast(str, bad_id), SCOPE, "bad", BEFORE_USE))
    expected = Result(State.UNDETERMINED, "applicant_notice_recipient_unsettled")
    assert assess_applicant_notice(True, SCOPE, ("a",), records, AS_OF) == expected
    assert assess_applicant_notice(True, SCOPE, ("a",), records[::-1], AS_OF) == expected
    assert assess_worker_notice(True, SCOPE, ("a",), records, AS_OF, FIRST_USE) == Result(
        State.UNDETERMINED, "worker_notice_recipient_unsettled"
    )


@pytest.mark.parametrize("bad_id", [[], "", 123], ids=["unhashable", "blank", "number"])
def test_malformed_retention_log_identity_is_unresolved(bad_id: object) -> None:
    """An unbound in-scope observation cannot be assigned to a log."""
    records = (retained(), RetentionObservation(cast(str, bad_id), SCOPE, "bad", DEADLINE, False))
    expected = Result(State.UNDETERMINED, "deployer_retention_log_identity_unsettled")
    assert assess_deployer_retention(True, SCOPE, {"log": DEADLINE}, records, AS_OF) == expected
    assert assess_deployer_retention(True, SCOPE, {"log": DEADLINE}, records[::-1], AS_OF) == expected


def test_self_contradictory_notice_stays_unresolved() -> None:
    """An account cannot claim a confirmed miss and include a delivery time."""
    records = (notice("a"), notice("a", missed=True, ref="contradiction"))
    expected = Result(State.UNDETERMINED, "applicant_notice_evidence_unsettled", ("a", "contradiction"))
    assert assess_applicant_notice(True, SCOPE, ("a",), records, AS_OF) == expected
    assert assess_applicant_notice(True, SCOPE, ("a",), records[::-1], AS_OF) == expected


def test_malformed_notice_does_not_mask_confirmed_miss() -> None:
    """A malformed notice cannot mask an otherwise settled failure."""
    records = (
        notice("a", None, missed=True, ref="miss"),
        notice("a", AS_OF + timedelta(seconds=1), ref="future"),
    )
    expected = Result(State.FALSE, "applicant_notice_failed", ("future", "miss"))
    assert assess_applicant_notice(True, SCOPE, ("a",), records, AS_OF) == expected
    assert assess_applicant_notice(True, SCOPE, ("a",), records[::-1], AS_OF) == expected
