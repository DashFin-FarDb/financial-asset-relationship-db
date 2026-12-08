"""Tests for the SLO Evaluator."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import partial
from importlib.util import find_spec, module_from_spec
from unittest.mock import MagicMock

import prometheus_client
import pytest
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

from api.slo_evaluator import SLOEvaluationResult, SLOEvaluator
from src.config.settings import Settings

pytestmark = pytest.mark.unit


@dataclass(frozen=True)
class SLOExpectation:
    """Grouped expected results for SLO evaluation tests."""

    method_name: str
    metrics: dict[str, float]
    slo_name: str
    is_compliant: bool
    value: float
    threshold: float


@pytest.fixture
def mock_settings() -> Settings:
    """Provide a basic settings fixture."""
    return Settings(
        slo_api_latency_avg_seconds=0.1,
        slo_api_latency_min_requests=10,
        slo_rebuild_duration_max_seconds=300,
        slo_error_rate_threshold=0.01,
    )


@pytest.mark.parametrize(
    "expectation",
    [
        SLOExpectation(
            method_name="evaluate_api_latency",
            metrics={"http_duration_sum": 0.5, "http_duration_count": 10.0},
            slo_name="api_latency",
            is_compliant=True,
            value=0.05,
            threshold=0.1,
        ),
        SLOExpectation(
            method_name="evaluate_api_latency",
            metrics={"http_duration_sum": 2.0, "http_duration_count": 10.0},
            slo_name="api_latency",
            is_compliant=False,
            value=0.2,
            threshold=0.1,
        ),
        SLOExpectation(
            method_name="evaluate_api_latency",
            metrics={"http_duration_sum": 0.0, "http_duration_count": 0.0},
            slo_name="api_latency",
            is_compliant=True,
            value=0.0,
            threshold=0.1,
        ),
        SLOExpectation(
            method_name="evaluate_api_latency",
            metrics={"http_duration_sum": 1.5, "http_duration_count": 9.0},
            slo_name="api_latency",
            is_compliant=True,
            value=1.5 / 9.0,
            threshold=0.1,
        ),
        SLOExpectation(
            method_name="evaluate_rebuild_duration",
            metrics={"rebuild_duration_sum": 500.0, "rebuild_duration_count": 2.0},
            slo_name="rebuild_duration",
            is_compliant=True,
            value=250.0,
            threshold=300.0,
        ),
        SLOExpectation(
            method_name="evaluate_error_rate",
            metrics={"http_requests_total": 1000.0, "http_requests_error": 5.0},
            slo_name="error_rate",
            is_compliant=True,
            value=0.005,
            threshold=0.01,
        ),
        SLOExpectation(
            method_name="evaluate_error_rate",
            metrics={"http_requests_total": 100.0, "http_requests_error": 2.0},
            slo_name="error_rate",
            is_compliant=False,
            value=0.02,
            threshold=0.01,
        ),
    ],
)
def test_slo_evaluations(mock_settings: Settings, expectation: SLOExpectation, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test various SLO evaluations via parametrization."""
    evaluator = SLOEvaluator(settings=mock_settings)
    evaluator._trigger_side_effects = False
    monkeypatch.setattr("api.slo_evaluator.REGISTRY", CollectorRegistry())
    eval_method = getattr(evaluator, expectation.method_name)

    result = eval_method(expectation.metrics)

    assert result.slo_name == expectation.slo_name
    assert result.is_compliant is expectation.is_compliant
    assert result.current_value == pytest.approx(expectation.value)
    assert result.threshold == pytest.approx(expectation.threshold)
    assert result.margin == pytest.approx(expectation.threshold - expectation.value)


def test_evaluate_all(mock_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test evaluating all SLOs via _collect_metrics."""
    evaluator = SLOEvaluator(settings=mock_settings)

    # Mock _collect_metrics to avoid needing a populated registry
    def mock_collect() -> dict[str, float]:
        """Mock metric collection."""
        return {
            "http_duration_sum": 0.5,
            "http_duration_count": 10.0,
            "rebuild_duration_sum": 500.0,
            "rebuild_duration_count": 2.0,
            "http_requests_total": 1000.0,
            "http_requests_error": 5.0,
        }

    monkeypatch.setattr(evaluator, "_collect_metrics", mock_collect)

    verdict = MagicMock()
    availability = MagicMock()
    monkeypatch.setattr("api.slo_evaluator.update_slo_compliance_status", verdict)
    monkeypatch.setattr("api.slo_evaluator.update_slo_data_available", availability)

    results = evaluator.evaluate_all(trigger_side_effects=False)
    verdict.assert_not_called()
    availability.assert_not_called()
    assert len(results) == 3
    assert all(r.is_compliant for r in results)


def test_collect_metrics_logic(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test the core logic of iterating over REGISTRY and extracting metrics."""
    test_registry = CollectorRegistry()

    # Register some dummy metrics
    duration_hist = Histogram(
        "http_request_duration_seconds",
        "test",
        ["method", "route", "status_group"],
        registry=test_registry,
        buckets=(0.1, 0.5, 1.0),
    )
    duration_hist.labels(method="GET", route="/", status_group="2xx").observe(0.05)
    duration_hist.labels(method="GET", route="/", status_group="2xx").observe(0.15)

    rebuild_hist = Histogram("graph_rebuild_duration_seconds", "test", registry=test_registry, buckets=(300,))
    rebuild_hist.observe(200)

    requests_total = Counter("http_requests", "test", ["method", "route", "status_group"], registry=test_registry)
    requests_total.labels(method="GET", route="/", status_group="2xx").inc(10)
    requests_total.labels(method="GET", route="/", status_group="5xx").inc(2)

    # Patch REGISTRY to point to our test registry
    monkeypatch.setattr("api.slo_evaluator.REGISTRY", test_registry)

    evaluator = SLOEvaluator()
    metrics = evaluator._collect_metrics()

    assert metrics["http_duration_sum"] == pytest.approx(0.20)
    assert metrics["http_duration_count"] == pytest.approx(2.0)
    assert metrics["rebuild_duration_sum"] == pytest.approx(200.0)
    assert metrics["http_requests_total"] == pytest.approx(12.0)
    assert metrics["http_requests_error"] == pytest.approx(2.0)


def test_transition_safe_logging(mock_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that logs are only emitted on transition to/from breach."""
    evaluator = SLOEvaluator(settings=mock_settings)
    evaluator._last_compliance = {}  # Reset shared state for test

    mock_log = MagicMock()
    monkeypatch.setattr("api.slo_evaluator.log_event", mock_log)
    monkeypatch.setattr("api.slo_evaluator.update_slo_compliance_status", MagicMock())
    monkeypatch.setattr("api.slo_evaluator.update_slo_data_available", MagicMock())

    breached = SLOEvaluationResult("api_latency", False, 0.5, 0.1, -0.4)
    compliant = SLOEvaluationResult("api_latency", True, 0.05, 0.1, 0.05)

    # 1. First run - Breached. Should log.
    evaluator._record_and_log(breached, data_available=True)
    assert mock_log.call_count == 1
    assert mock_log.call_args[0][2].event == "slo_breach_detected"

    # 2. Second run - Still Breached. Should NOT log again.
    mock_log.reset_mock()
    evaluator._record_and_log(breached, data_available=True)
    assert mock_log.call_count == 0

    # 3. Third run - Recovered. Should log recovery.
    mock_log.reset_mock()
    evaluator._record_and_log(compliant, data_available=True)
    assert mock_log.call_count == 1
    assert mock_log.call_args[0][2].event == "slo_recovery_detected"

    # 4. Fourth run - Still Compliant. Should NOT log.
    mock_log.reset_mock()
    evaluator._record_and_log(compliant, data_available=True)
    assert mock_log.call_count == 0


def test_api_latency_breach_not_logged_below_min_sample(
    mock_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for FARDB-API-9: a cold-start-skewed small sample must not emit a breach event."""
    evaluator = SLOEvaluator(settings=mock_settings)
    monkeypatch.setattr(SLOEvaluator, "_last_compliance", {})

    mock_log = MagicMock()
    monkeypatch.setattr("api.slo_evaluator.log_event", mock_log)
    monkeypatch.setattr("api.slo_evaluator.update_slo_compliance_status", MagicMock())
    monkeypatch.setattr("api.slo_evaluator.update_slo_data_available", MagicMock())

    evaluator.evaluate_api_latency({"http_duration_sum": 1.5, "http_duration_count": 9.0})
    assert mock_log.call_count == 0

    evaluator.evaluate_api_latency({"http_duration_sum": 1.6, "http_duration_count": 10.0})
    assert mock_log.call_count == 1
    assert mock_log.call_args[0][1] == logging.ERROR


def test_slo_availability_starts_zero_without_initializing_verdicts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Load a fresh metrics module with an isolated registry, as at startup."""
    registry = CollectorRegistry()
    for metric_type in (Counter, Gauge, Histogram):
        monkeypatch.setattr(prometheus_client, metric_type.__name__, partial(metric_type, registry=registry))
    spec = find_spec("api.metrics")
    assert spec is not None
    assert spec.loader is not None
    spec.loader.exec_module(module_from_spec(spec))

    for name in ("api_latency", "rebuild_duration", "error_rate"):
        labels = {"slo_name": name}
        assert registry.get_sample_value("slo_data_available", labels) == 0
        assert registry.get_sample_value("slo_compliance_status", labels) is None


@pytest.mark.parametrize(
    ("minimum", "sample_counts", "expected"),
    [
        pytest.param(10, (0, 0, 0), ((0, 0, 0), (1, 1, 1)), id="no-samples"),
        pytest.param(10, (9, 1, 1), ((0, 1, 1), (1, 1, 1)), id="below-latency-minimum"),
        pytest.param(10, (10, 1, 1), ((1, 1, 1), (0, 1, 1)), id="at-latency-minimum"),
        pytest.param(0, (0, 0, 0), ((0, 0, 0), (1, 1, 1)), id="zero-minimum-no-samples"),
        pytest.param(0, (1, 0, 0), ((1, 0, 0), (0, 1, 1)), id="zero-minimum-one-sample"),
    ],
)
def test_data_availability_and_verdict_are_independent(
    mock_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    minimum: int,
    sample_counts: tuple[int, int, int],
    expected: tuple[tuple[int, int, int], tuple[int, int, int]],
) -> None:
    """Check published gauges without mutating the shared test registry."""
    registry = CollectorRegistry()
    for metric, attr in (
        ("slo_data_available", "SLO_DATA_AVAILABLE"),
        ("slo_compliance_status", "SLO_COMPLIANCE_STATUS"),
    ):
        gauge = Gauge(metric, "isolated test gauge", ["slo_name"], registry=registry)
        monkeypatch.setattr(f"api.metrics.{attr}", gauge)
    monkeypatch.setattr("api.slo_evaluator.REGISTRY", registry)
    monkeypatch.setattr(SLOEvaluator, "_last_compliance", {})
    latency = Histogram("http_request_duration_seconds", "test", registry=registry)
    rebuilds = Histogram("graph_rebuild_duration_seconds", "test", registry=registry, buckets=(300,))
    requests = Counter("http_requests", "test", registry=registry)
    latency_count, rebuild_count, request_count = sample_counts
    for _ in range(latency_count):
        latency.observe(0.2)
    for _ in range(rebuild_count):
        rebuilds.observe(100)
    requests.inc(request_count)
    settings = mock_settings.model_copy(update={"slo_api_latency_min_requests": minimum})
    results = SLOEvaluator(settings=settings).evaluate_all()

    expected_availability, expected_verdicts = expected
    for result, available, verdict in zip(results, expected_availability, expected_verdicts, strict=True):
        labels = {"slo_name": result.slo_name}
        assert registry.get_sample_value("slo_data_available", labels) == available
        assert registry.get_sample_value("slo_compliance_status", labels) == verdict
        assert result.is_compliant is bool(verdict)
