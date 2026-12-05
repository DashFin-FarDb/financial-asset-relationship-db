"""Validated, disclosure-limited monthly SLA report contracts."""

import calendar
import re
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StrictInt, field_validator, model_validator

Count = Annotated[StrictInt, Field(ge=0)]
Identifier = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]


def month_bounds(month: str) -> tuple[datetime, datetime]:
    """Resolve an ASCII UTC calendar month without accepting path characters."""
    if not month.isascii() or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month, flags=re.ASCII):
        raise ValueError("Invalid reporting month")
    year, number = (int(part) for part in month.split("-"))
    if not 1 <= year < 9999:
        raise ValueError("Reporting year outside supported range")
    start = datetime(year, number, 1, tzinfo=timezone.utc)
    return start, start + timedelta(days=calendar.monthrange(year, number)[1])


class SLAWindow(BaseModel):
    """An independently enrolled report window and its content address."""

    model_config = ConfigDict(extra="forbid")
    tenant: Identifier
    month: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    rps_target: Annotated[StrictInt, Field(ge=1, le=1_000_000)] = 50

    @field_validator("month")
    @classmethod
    def validate_month(cls, value: str) -> str:
        """Require a portable calendar-month identifier."""
        month_bounds(value)
        return value


class SLAInventory(BaseModel):
    """Explicit enrollment, including an intentional empty inventory."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Annotated[StrictInt, Field(ge=1, le=1)]
    deployment: Identifier
    windows: list[SLAWindow] = Field(max_length=256)

    @model_validator(mode="after")
    def unique_windows(self) -> "SLAInventory":
        """Reject contradictory duplicate tenant/month enrollments."""
        identities = [(window.tenant, window.month) for window in self.windows]
        if len(identities) != len(set(identities)):
            raise ValueError("Duplicate enrolled report window")
        return self


class MonthlySLAReport(BaseModel):
    """Owner-produced aggregates from independent probes and eligible queries.

    This schema checks recorded arithmetic and scope. File integrity does not
    independently attest that probes ran or validate their underlying receipts.
    """

    model_config = ConfigDict(extra="forbid")
    schema_version: Annotated[StrictInt, Field(ge=1, le=1)]
    tenant: Identifier
    deployment: Identifier
    month: str
    observed_through: datetime
    probe_model: Literal["independent-read-write-minutes-v1"]
    eligible_minutes: Count
    downtime_minutes: Count
    excluded_minutes: Count
    unknown_minutes: Count
    latency_population: Literal["standard-queries-excluding-4xx-and-over-quota"]
    latency_samples: Count
    latency_p95_seconds: Annotated[FiniteFloat, Field(ge=0, strict=True)] | None
    latency_p99_seconds: Annotated[FiniteFloat, Field(ge=0, strict=True)] | None

    @model_validator(mode="after")
    def validate_window_counts(self) -> "MonthlySLAReport":
        """Bind all minute counts to an exact elapsed UTC window."""
        start, end = month_bounds(self.month)
        cutoff = self.observed_through
        if cutoff.utcoffset() != timedelta(0) or cutoff.second or cutoff.microsecond:
            raise ValueError("Observation cutoff must be an aligned UTC minute")
        if not start <= cutoff <= end:
            raise ValueError("Observation cutoff outside reporting month")
        expected = int((cutoff - start).total_seconds() // 60)
        if self.eligible_minutes + self.excluded_minutes + self.unknown_minutes != expected:
            raise ValueError("Minute coverage does not match observation window")
        if self.downtime_minutes > self.eligible_minutes:
            raise ValueError("Downtime exceeds eligible minutes")
        return self

    @model_validator(mode="after")
    def validate_latency(self) -> "MonthlySLAReport":
        """Require an ordered percentile pair only for an observed population."""
        pair = (self.latency_p95_seconds, self.latency_p99_seconds)
        if self.latency_samples == 0:
            if pair != (None, None):
                raise ValueError("Empty latency population has no percentiles")
        elif pair[0] is None or pair[1] is None or pair[0] > pair[1]:
            raise ValueError("Invalid latency percentile pair")
        return self


class SLASummary(BaseModel):
    """The sole tenant-facing disclosure contract, excluding all source evidence."""

    model_config = ConfigDict(extra="forbid")
    profile: Literal["proposed-institutional-v1"]
    month: str
    deployment: Identifier
    observed_through: datetime
    coverage_complete: bool
    month_closed: bool
    settlement_eligible: bool
    eligible_minutes: Count
    unknown_minutes: Count
    excluded_minutes: Count
    availability_percent: Annotated[FiniteFloat, Field(ge=0, le=100)] | None
    latency_p95_seconds: Annotated[FiniteFloat, Field(ge=0)] | None
    latency_p99_seconds: Annotated[FiniteFloat, Field(ge=0)] | None
    proposed_credit_percent: Literal[0, 10, 25, 50] | None
    rps_target: Annotated[StrictInt, Field(ge=1)]
    availability_target_percent: Annotated[FiniteFloat, Field(ge=0, le=100)]
    latency_p95_target_seconds: Annotated[FiniteFloat, Field(ge=0)]
    latency_p99_target_seconds: Annotated[FiniteFloat, Field(ge=0)]


def proposed_credit(availability: float | None) -> int | None:
    """Return one non-additive informational availability tier."""
    if availability is None:
        return None
    for threshold, credit in ((95, 50), (99, 25), (99.9, 10)):
        if availability < threshold:
            return credit
    return 0


def report_summary(report: MonthlySLAReport, window: SLAWindow, now: datetime) -> dict:
    """Allowlist client fields and distinguish observed coverage from settlement."""
    start, end = month_bounds(report.month)
    cutoff = report.observed_through
    if cutoff > now:
        raise ValueError("Observation cutoff is in the future")
    closed = now >= end
    fresh = cutoff == end if closed else now - cutoff <= timedelta(minutes=5)
    complete = cutoff > start and report.unknown_minutes == 0 and report.excluded_minutes == 0 and fresh
    availability = None
    if complete and report.eligible_minutes:
        availability = 100 * (report.eligible_minutes - report.downtime_minutes) / report.eligible_minutes
    return {
        "profile": "proposed-institutional-v1",
        "month": report.month,
        "deployment": report.deployment,
        "observed_through": cutoff.isoformat(),
        "coverage_complete": complete,
        "month_closed": closed,
        "settlement_eligible": closed and complete and report.eligible_minutes > 0,
        "eligible_minutes": report.eligible_minutes,
        "unknown_minutes": report.unknown_minutes,
        "excluded_minutes": report.excluded_minutes,
        "availability_percent": availability,
        "latency_p95_seconds": report.latency_p95_seconds if complete else None,
        "latency_p99_seconds": report.latency_p99_seconds if complete else None,
        "proposed_credit_percent": proposed_credit(availability),
        "rps_target": window.rps_target,
        "availability_target_percent": 99.9,
        "latency_p95_target_seconds": 0.25,
        "latency_p99_target_seconds": 0.5,
    }
