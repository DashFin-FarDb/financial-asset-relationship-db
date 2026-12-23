"""SLA arithmetic, integrity and disclosure boundary regression tests."""

import hashlib
import json
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY, generate_latest

from api.rate_limit import limiter
from api.routers.sla import router
from api.sla_metrics import render_sla_metrics
from api.sla_models import MonthlySLAReport, SLAInventory, SLAWindow, proposed_credit, report_summary
from api.sla_store import read_inventory, read_report
from api.tenant_context import TenantContext, get_tenant_context
from src.config.settings import Settings, get_settings
from src.data.resource_authority import bind_tenant_identity_authority
from src.data.tenant_identity_authority import insert_transition
from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

pytestmark = pytest.mark.unit
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
TID_INST = "tid_" + "1" * 32
TID_OTHER = "tid_" + "2" * 32
TID_ANOTHER = "tid_" + "3" * 32


@pytest.fixture(autouse=True)
def _isolated_sla_authority():
    """Avoid limiter state shared with other tests."""
    limiter.reset()
    yield
    limiter.reset()


def _sla_t1_harness(tmp_path):
    """Create a T1 registry + custody harness with verified viewer/reader/other-user grants."""
    harness = T1CustodyHarness(tmp_path / "t1_sla")
    with harness.engine.begin() as db:
        insert_transition(db, "tenant_identity_registry", {"tenant_id": TID_INST, "registration_ref": "inst"})
        insert_transition(db, "tenant_identity_registry", {"tenant_id": TID_OTHER, "registration_ref": "other"})
        insert_transition(db, "tenant_identity_registry", {"tenant_id": TID_ANOTHER, "registration_ref": "another"})
    _, p_viewer = harness.register_human("viewer")
    _, p_reader = harness.register_human("reader")
    _, p_other = harness.register_human("other-user")
    g_viewer = harness.grant(TID_INST, p_viewer, ref="g-viewer")
    harness.grant(TID_INST, p_reader, ref="g-reader")
    harness.grant(TID_OTHER, p_other, ref="g-other")
    harness.publish_checkpoint()
    return harness, p_viewer, g_viewer


def report_data(tenant: str = "institution"):
    """Return a closed-month aggregate with all required scope variables."""
    return dict(
        schema_version=1,
        tenant=tenant,
        deployment="staging",
        month="2026-11",
        observed_through="2026-12-01T00:00:00Z",
        probe_model="independent-read-write-minutes-v1",
        eligible_minutes=43200,
        downtime_minutes=44,
        excluded_minutes=0,
        unknown_minutes=0,
        latency_population="standard-queries-excluding-4xx-and-over-quota",
        latency_samples=100,
        latency_p95_seconds=0.24,
        latency_p99_seconds=0.49,
    )


def evidence(tmp_path, tenant: str = "institution"):
    """Write a content-addressed record and independent enrollment inventory."""
    content = json.dumps(report_data(tenant=tenant)).encode()
    digest = hashlib.sha256(content).hexdigest()
    directory = tmp_path / tenant
    directory.mkdir()
    path = directory / f"2026-11-{digest}.json"
    path.write_bytes(content)
    inventory = SLAInventory(
        schema_version=1,
        deployment="staging",
        windows=[SLAWindow(tenant=tenant, month="2026-11", sha256=digest)],
    )
    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(inventory.model_dump_json(), encoding="utf-8")
    return inventory, inventory_path, path


@pytest.mark.parametrize(
    "availability,credit", [(100, 0), (99.9, 0), (99, 10), (98.99, 25), (95, 25), (94.99, 50), (None, None)]
)
def test_exclusive_credit_boundaries(availability, credit):
    """Credit tiers are non-additive and preserve their exact boundary semantics."""
    assert proposed_credit(availability) == credit


def test_closed_report_uses_minutes_and_allowlisted_fields():
    """Closed-month availability uses eligible minutes, without leaking source fields."""
    report = MonthlySLAReport.model_validate(report_data())
    window = SLAWindow(tenant="institution", month="2026-11", sha256="a" * 64)
    summary = report_summary(report, window, NOW)
    assert summary["availability_percent"] == pytest.approx(100 * (43200 - 44) / 43200)
    assert summary["proposed_credit_percent"] == 10
    assert summary["settlement_eligible"] is True
    assert "tenant" not in summary
    assert "sha256" not in summary
    assert "probe_model" not in summary
    assert "latency_population" not in summary


def test_missing_coverage_and_zero_eligible_minutes_never_claim_uptime():
    """Unknown minutes and entirely excluded windows cannot earn a numeric credit."""
    window = SLAWindow(tenant="institution", month="2026-11", sha256="a" * 64)
    data = report_data()
    data.update(eligible_minutes=43199, unknown_minutes=1)
    missing = report_summary(MonthlySLAReport.model_validate(data), window, NOW)
    assert missing["coverage_complete"] is False
    assert missing["availability_percent"] is None
    data.update(eligible_minutes=0, downtime_minutes=0, unknown_minutes=0, excluded_minutes=43200)
    excluded = report_summary(MonthlySLAReport.model_validate(data), window, NOW)
    assert excluded["settlement_eligible"] is False
    assert excluded["proposed_credit_percent"] is None


def test_month_to_date_is_observed_but_not_settleable():
    """Fresh month-to-date latency can alert before final monthly settlement."""
    data = report_data()
    data.update(observed_through="2026-11-01T00:01:00Z", eligible_minutes=1, downtime_minutes=0)
    report = MonthlySLAReport.model_validate(data)
    window = SLAWindow(tenant="institution", month="2026-11", sha256="a" * 64)
    current = report_summary(report, window, datetime(2026, 11, 1, 0, 2, tzinfo=timezone.utc))
    assert current["coverage_complete"] is True
    assert current["latency_p95_seconds"] == pytest.approx(0.24)
    assert current["settlement_eligible"] is False
    stale = report_summary(report, window, datetime(2026, 11, 1, 0, 7, tzinfo=timezone.utc))
    assert stale["coverage_complete"] is False
    assert stale["availability_percent"] is None


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": True},
        {"eligible_minutes": True},
        {"unknown_minutes": 1},
        {"downtime_minutes": 43201},
        {"latency_p95_seconds": float("nan")},
        {"latency_p95_seconds": True},
        {"latency_p95_seconds": 0.6},
        {"month": "../../x"},
        {"observed_through": "2026-12-01T00:00:01Z"},
        {"proprietary_agc_logic": "private"},
    ],
)
def test_malformed_or_oversharing_records_rejected(change):
    """Reject ambiguous types, impossible coverage and unapproved payload fields."""
    data = report_data()
    data.update(change)
    with pytest.raises(ValueError):
        MonthlySLAReport.model_validate(data)


def test_integrity_binding_and_private_metrics(tmp_path):
    """A missing or tampered report yields incomplete coverage, never zero downtime."""
    inventory, _, path = evidence(tmp_path)
    assert read_report(str(tmp_path), inventory, inventory.windows[0]).tenant == "institution"
    metrics = render_sla_metrics(inventory, str(tmp_path), NOW).decode()
    assert 'fardb_sla_availability_percent{deployment="staging",month="2026-11",tenant="institution"}' in metrics
    assert b"fardb_sla_report_complete" not in generate_latest(REGISTRY)
    original = path.read_bytes()
    path.unlink()
    missing = render_sla_metrics(inventory, str(tmp_path), NOW).decode()
    assert 'fardb_sla_report_complete{deployment="staging",month="2026-11",tenant="institution"} 0.0' in missing
    path.write_bytes(original + b"\n")
    incomplete = render_sla_metrics(inventory, str(tmp_path), NOW).decode()
    assert 'fardb_sla_report_complete{deployment="staging",month="2026-11",tenant="institution"} 0.0' in incomplete
    assert "fardb_sla_availability_percent{" not in incomplete


def test_duplicate_inventory_rejected(tmp_path):
    """Reject duplicate JSON keys and ambiguous tenant/month enrollment."""
    path = tmp_path / "bad.json"
    path.write_text('{"schema_version":1,"schema_version":1}', encoding="utf-8")
    with pytest.raises(ValueError):
        read_inventory(str(path))
    inventory, _, _ = evidence(tmp_path)
    with pytest.raises(ValueError):
        SLAInventory(schema_version=1, deployment="staging", windows=inventory.windows * 2)


def test_authenticated_summary_and_dedicated_scrape_token(tmp_path, monkeypatch):
    """Tenant summaries and cross-tenant metric exports use separate credentials."""
    import secrets

    _, inventory_path, _ = evidence(tmp_path, tenant=TID_INST)
    token = secrets.token_urlsafe(32)
    settings = Settings(
        sla_inventory_path=str(inventory_path), sla_reports_directory=str(tmp_path), sla_metrics_token=token
    )
    from unittest.mock import Mock

    monkeypatch.setattr("api.routers.sla.datetime", Mock(now=lambda tz: NOW))
    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(router)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    harness, p_viewer, g_viewer = _sla_t1_harness(tmp_path)
    try:
        with bind_tenant_identity_authority(harness.config()):
            assert client.get("/api/sla/summary?month=2026-11").status_code == 401
            app.dependency_overrides[get_tenant_context] = lambda: TenantContext(TID_OTHER, "other-user", True)
            assert client.get("/api/sla/summary?month=2026-11").status_code == 404
            app.dependency_overrides[get_tenant_context] = lambda: TenantContext(TID_INST, "viewer", True)
            result = client.get("/api/sla/summary?month=2026-11")
            assert result.status_code == 200
            assert result.headers["Cache-Control"] == "no-store"
            assert result.headers["Vary"] == "Authorization"
            assert result.json()["proposed_credit_percent"] == 10
            # Reassign viewer from TID_INST to TID_ANOTHER -> 403 on stale context
            harness.revoke(g_viewer, ref="revoke-viewer")
            g_viewer_other = harness.grant(TID_ANOTHER, p_viewer, ref="grant-viewer-another")
            harness.publish_checkpoint()
            assert client.get("/api/sla/summary?month=2026-11").status_code == 403
            # Revoke all grants for viewer -> 403
            harness.revoke(g_viewer_other, ref="revoke-viewer-all")
            harness.publish_checkpoint()
            assert client.get("/api/sla/summary?month=2026-11").status_code == 403
            challenge = client.get("/api/sla/metrics")
            assert challenge.status_code == 401
            assert challenge.headers["WWW-Authenticate"] == 'Bearer realm="sla-monitoring"'
            assert client.get("/api/sla/metrics", headers={"Authorization": "Bearer user-jwt"}).status_code == 401
            assert client.get("/api/sla/metrics", headers={"Authorization": "Bearer " + token}).status_code == 200
    finally:
        harness.close()


def test_report_symlink_cannot_escape_configured_directory(tmp_path):
    """Reject even valid-looking names when a tenant directory escapes its root."""
    root = tmp_path / "reports"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (root / "institution").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation unavailable on this host")
    inventory = SLAInventory(
        schema_version=1,
        deployment="staging",
        windows=[SLAWindow(tenant="institution", month="2026-11", sha256="a" * 64)],
    )
    with pytest.raises(ValueError, match="outside"):
        read_report(str(root), inventory, inventory.windows[0])


def test_real_tenant_header_guard_cannot_select_another_report(tmp_path, monkeypatch):
    """Use the existing verified-user boundary instead of trusting a tenant header."""
    from types import SimpleNamespace

    from api.auth import get_current_active_user

    _, path, _ = evidence(tmp_path, tenant=TID_INST)
    settings = Settings(
        sla_inventory_path=str(path), sla_reports_directory=str(tmp_path), tenant_isolation_enforced=True
    )
    from unittest.mock import Mock

    monkeypatch.setattr("api.routers.sla.datetime", Mock(now=lambda tz: NOW))
    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(router)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_current_active_user] = lambda: SimpleNamespace(username="reader", tenant_id=TID_INST)
    client = TestClient(app)
    harness, _, _ = _sla_t1_harness(tmp_path)
    try:
        with bind_tenant_identity_authority(harness.config()):
            assert client.get("/api/sla/summary?month=2026-11", headers={"X-Tenant-ID": TID_OTHER}).status_code == 403
            assert client.get("/api/sla/summary?month=2026-11").status_code == 200
            assert client.get("/api/sla/summary?month=9999-12").status_code == 422
    finally:
        harness.close()


def test_report_and_inventory_read_budget(tmp_path):
    """Bound one scrape without adding a stale evidence cache."""
    inventory, _, path = evidence(tmp_path)
    path.write_bytes(b" " * 8193)
    with pytest.raises(ValueError, match="size limit"):
        read_report(str(tmp_path), inventory, inventory.windows[0])
    windows = [SLAWindow(tenant=f"tenant-{index}", month="2026-11", sha256="a" * 64) for index in range(257)]
    with pytest.raises(ValueError):
        SLAInventory(schema_version=1, deployment="staging", windows=windows)


def test_nested_json_is_invalid_evidence_not_a_failed_scrape(tmp_path):
    """An over-nested report cannot abort other tenants' metrics export."""
    inventory, _, path = evidence(tmp_path)
    path.write_bytes(b'{"a":' + b"[" * 2000 + b"0" + b"]" * 2000 + b"}")
    metrics = render_sla_metrics(inventory, str(tmp_path), NOW).decode()
    assert 'fardb_sla_report_complete{deployment="staging",month="2026-11",tenant="institution"} 0.0' in metrics


def test_legacy_runtime_symlink_loop_is_incomplete_evidence(tmp_path, monkeypatch):
    """Normalize the RuntimeError emitted by Path.resolve on Python 3.10-3.12."""
    from unittest.mock import Mock

    inventory, _, _ = evidence(tmp_path)
    monkeypatch.setattr("api.sla_store.Path.resolve", Mock(side_effect=RuntimeError("Symlink loop")))
    metrics = render_sla_metrics(inventory, str(tmp_path), NOW).decode()
    assert 'fardb_sla_report_complete{deployment="staging",month="2026-11",tenant="institution"} 0.0' in metrics


def test_unapproved_exclusions_suppress_compliance():
    """A declared exclusion cannot create settlement eligibility without receipts."""
    data = report_data()
    data.update(eligible_minutes=43199, excluded_minutes=1)
    summary = report_summary(
        MonthlySLAReport.model_validate(data), SLAWindow(tenant="institution", month="2026-11", sha256="a" * 64), NOW
    )
    assert summary["coverage_complete"] is False
    assert summary["availability_percent"] is None
    assert summary["settlement_eligible"] is False


@pytest.mark.parametrize("field,value", [("tenant", "other"), ("deployment", "other"), ("month", "2026-10")])
def test_report_identity_mismatch_with_valid_hash_rejected(tmp_path, field, value):
    """A valid content hash cannot substitute a different enrolled identity."""
    data = report_data()
    data[field] = value
    if field == "month":
        data.update(observed_through="2026-11-01T00:00:00Z", eligible_minutes=44640)
    MonthlySLAReport.model_validate(data)
    content = json.dumps(data).encode()
    digest = hashlib.sha256(content).hexdigest()
    directory = tmp_path / "institution"
    directory.mkdir()
    (directory / f"2026-11-{digest}.json").write_bytes(content)
    window = SLAWindow(tenant="institution", month="2026-11", sha256=digest)
    inventory = SLAInventory(schema_version=1, deployment="staging", windows=[window])
    with pytest.raises(ValueError, match="identity mismatch"):
        read_report(str(tmp_path), inventory, window)


def test_mounted_monitoring_secret_precedence(tmp_path, monkeypatch):
    """An invalid explicit secret file must never fall back to the environment."""
    from src.config.settings import load_settings

    token = "t" * 40
    path = tmp_path / "token"
    path.write_text(token)
    monkeypatch.setenv("SLA_METRICS_TOKEN_FILE", str(path))
    monkeypatch.setenv("SLA_METRICS_TOKEN", "e" * 40)
    assert load_settings().sla_metrics_token == token
    path.unlink()
    with pytest.raises(ValueError, match="secret file unavailable"):
        load_settings()
