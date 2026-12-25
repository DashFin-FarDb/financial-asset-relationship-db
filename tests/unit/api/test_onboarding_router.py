"""Unit tests for the FastAPI /api/onboarding/* endpoints."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import api.routers.onboarding as onboarding_router_module
from api.auth import User, get_current_active_user
from api.routers.onboarding import router as onboarding_router
from src.config.settings import get_settings
from src.data.resource_authority import bind_tenant_identity_authority
from src.data.sample_data import create_sample_database
from src.data.tenant_identity_authority import insert_transition
from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

_TENANT_ALPHA = "tid_" + "a" * 32
_TENANT_OTHER = "tid_" + "b" * 32


@pytest.fixture(autouse=True)
def _bind_onboarding_t1_custody(tmp_path: Path) -> Iterator[None]:
    """Bind verified synthetic T1 custody authority for onboarding router unit tests."""
    harness = T1CustodyHarness(tmp_path / "t1_onboarding")
    with harness.engine.begin() as db:
        insert_transition(db, "tenant_identity_registry", {"tenant_id": _TENANT_ALPHA, "registration_ref": "alpha"})
        insert_transition(db, "tenant_identity_registry", {"tenant_id": _TENANT_OTHER, "registration_ref": "other"})
    for username in ("alice_proposer", "bob_reviewer", "viewer_only"):
        _, principal_id = harness.register_human(username)
        harness.grant(_TENANT_ALPHA, principal_id, ref=f"grant-{username}")
    harness.publish_checkpoint()
    try:
        with bind_tenant_identity_authority(harness.config()):
            yield
    finally:
        harness.close()


def _build_onboarding_client(
    user: User | None = None,
    *,
    tenant_isolation_enforced: bool = True,
) -> TestClient:
    """Create an isolated FastAPI TestClient mounting the onboarding router."""
    fake_settings = SimpleNamespace(
        admin_username="admin",
        rebuild_operator_usernames=("bob_reviewer",),
        analyst_usernames=("alice_proposer",),
        tenant_isolation_enforced=tenant_isolation_enforced,
        default_tenant_id="default",
        grac_ingestion_quarantine_spool_path=None,
    )

    app = FastAPI()
    app.include_router(onboarding_router)
    app.dependency_overrides[get_settings] = lambda: fake_settings
    if user is not None:
        app.dependency_overrides[get_current_active_user] = lambda: user
    return TestClient(app)


def test_public_blueprint_returns_stages_and_security_headers() -> None:
    """GET /api/onboarding/blueprint succeeds unauthenticated with strict no-store/nosniff headers."""
    client = _build_onboarding_client(user=None)
    resp = client.get("/api/onboarding/blueprint")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.headers.get("x-content-type-options") == "nosniff"

    body = resp.json()
    assert body["contract_version"] == "grac.v1"
    assert body["attestation_version"] == "v2"
    assert "financial" in body["registered_domains"]
    assert "human_resources" in body["registered_domains"]
    assert len(body["stages"]) == 4


def test_onboarding_status_enforces_tenant_isolation_and_redacts_agc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /api/onboarding/status enforces TenantContext and returns disclosure-safe AGC summary."""
    monkeypatch.setenv("ANALYST_USERNAMES", "alice_proposer")
    monkeypatch.setenv("REBUILD_OPERATOR_USERNAMES", "bob_reviewer")
    monkeypatch.setattr(onboarding_router_module, "get_graph", create_sample_database)

    alice = User(username="alice_proposer", roles=("analyst",), tenant_id=_TENANT_ALPHA)
    client = _build_onboarding_client(alice, tenant_isolation_enforced=True)

    ok_resp = client.get("/api/onboarding/status", headers={"X-Tenant-ID": _TENANT_ALPHA})
    assert ok_resp.status_code == 200
    payload = ok_resp.json()
    assert payload["tenant_id"] == _TENANT_ALPHA
    assert payload["actor_id"] == "alice_proposer"
    assert "analyst" in payload["actor_roles"]
    assert payload["can_propose_assertions"] is True
    assert payload["can_operate_rebuilds"] is False
    assert payload["separation_of_duties_configured"] is True
    assert payload["agc_readiness"]["proprietary_details_redacted"] is True
    assert payload["agc_readiness"]["deterministic_canonicalization_ready"] is True

    airlock = payload["ingestion_airlock_readiness"]
    assert airlock["chain_valid"] is True
    assert isinstance(airlock["total_sequence"], int)
    assert airlock["total_sequence"] >= 0
    assert airlock["payloads_and_digests_redacted"] is True
    assert set(airlock.keys()) == {"chain_valid", "total_sequence", "payloads_and_digests_redacted"}

    cross_resp = client.get("/api/onboarding/status", headers={"X-Tenant-ID": _TENANT_OTHER})
    assert cross_resp.status_code == 403


def test_domain_verification_enforces_rbac_and_handles_unknown_domains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /api/onboarding/domains/{domain_id}/verify denies viewer-only users and verifies registered domains."""
    monkeypatch.setenv("ANALYST_USERNAMES", "alice_proposer")
    monkeypatch.delenv("REBUILD_OPERATOR_USERNAMES", raising=False)

    viewer = User(username="viewer_only", roles=("viewer",), tenant_id=_TENANT_ALPHA)
    viewer_client = _build_onboarding_client(viewer)
    denied = viewer_client.post("/api/onboarding/domains/financial/verify")
    assert denied.status_code == 403

    analyst = User(username="alice_proposer", roles=("analyst",), tenant_id=_TENANT_ALPHA)
    analyst_client = _build_onboarding_client(analyst)

    fin = analyst_client.post("/api/onboarding/domains/financial/verify")
    assert fin.status_code == 200
    assert fin.json()["passed"] is True
    assert fin.json()["agc_precheck_status"] == "digest_verified"

    missing = analyst_client.post("/api/onboarding/domains/nonexistent_domain/verify")
    assert missing.status_code == 404


def test_preflight_proposal_endpoint_checks_caller_against_intended_acceptor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /api/onboarding/preflight-proposal binds proposer_id to TenantContext.actor_id."""
    monkeypatch.setenv("ANALYST_USERNAMES", "alice_proposer")
    analyst = User(username="alice_proposer", roles=("analyst",), tenant_id=_TENANT_ALPHA)
    client = _build_onboarding_client(analyst)

    valid_resp = client.post(
        "/api/onboarding/preflight-proposal",
        json={
            "assertion_id": "grac-v1-onboard-01",
            "predicate_id": "financial.bond.issuer_reference@1",
            "subject_id": "AAPL_BOND_2030",
            "object_id": "AAPL",
            "method_id": "bond.issuer_id.resolution@1",
            "proposition": "AAPL_BOND_2030 references AAPL",
            "effective_from": "2026-08-01T00:00:00Z",
            "confidence_status": "not_assessed",
            "intended_acceptor_id": "bob_reviewer",
        },
    )
    assert valid_resp.status_code == 200
    assert valid_resp.json()["valid"] is True

    self_accept_resp = client.post(
        "/api/onboarding/preflight-proposal",
        json={
            "assertion_id": "grac-v1-onboard-02",
            "predicate_id": "financial.bond.issuer_reference@1",
            "subject_id": "AAPL_BOND_2030",
            "object_id": "AAPL",
            "method_id": "bond.issuer_id.resolution@1",
            "proposition": "Self determination attempt",
            "effective_from": "2026-08-01T00:00:00Z",
            "confidence_status": "not_assessed",
            "intended_acceptor_id": "alice_proposer",
        },
    )
    assert self_accept_resp.status_code == 200
    assert self_accept_resp.json()["valid"] is False
    assert self_accept_resp.json()["separation_of_duties_ready"] is False


def test_onboarding_status_airlock_readiness_fails_closed_without_disclosure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /api/onboarding/status fails closed on quarantine ledger errors without leaking payloads or digests."""
    import api.routers.onboarding as onboarding_module

    def _broken_ledger(_settings: object = None) -> object:
        raise RuntimeError("corrupted spool /secret/path digest=deadbeef")

    monkeypatch.setattr(onboarding_module, "get_shared_quarantine_ledger", _broken_ledger)

    alice = User(username="alice_proposer", roles=("analyst",), tenant_id=_TENANT_ALPHA)
    client = _build_onboarding_client(alice, tenant_isolation_enforced=True)
    resp = client.get("/api/onboarding/status", headers={"X-Tenant-ID": _TENANT_ALPHA})
    assert resp.status_code == 200
    airlock = resp.json()["ingestion_airlock_readiness"]
    assert airlock == {
        "chain_valid": False,
        "total_sequence": 0,
        "payloads_and_digests_redacted": True,
    }
    assert "deadbeef" not in resp.text
    assert "/secret/path" not in resp.text


def test_onboarding_status_airlock_cache_and_sanitized_logging(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Airlock readiness caches unchanged ledger checks, invalidates on mutation, and logs sanitized warnings."""
    import logging

    import api.routers.onboarding as onboarding_module

    class _FakeLedger:
        def __init__(self) -> None:
            self.total_sequence = 2
            self.head_sha256 = "a" * 64
            self._spool_path = None
            self.verify_calls = 0
            self.next_result: tuple[bool, int, str | None] = (True, 2, None)

        def verify_integrity(self) -> tuple[bool, int, str | None]:
            self.verify_calls += 1
            return self.next_result

    fake_ledger = _FakeLedger()
    monkeypatch.setattr(onboarding_module, "get_shared_quarantine_ledger", lambda _settings=None: fake_ledger)
    monkeypatch.setattr(onboarding_module, "_airlock_cache_entry", None)

    alice = User(username="alice_proposer", roles=("analyst",), tenant_id=_TENANT_ALPHA)
    client = _build_onboarding_client(alice, tenant_isolation_enforced=True)

    # First call verifies once; second call hits cache
    resp1 = client.get("/api/onboarding/status", headers={"X-Tenant-ID": _TENANT_ALPHA})
    resp2 = client.get("/api/onboarding/status", headers={"X-Tenant-ID": _TENANT_ALPHA})
    assert resp1.status_code == 200
    assert resp2.status_code == 200
    assert resp1.json()["ingestion_airlock_readiness"]["chain_valid"] is True
    assert fake_ledger.verify_calls == 1

    # Mutating ledger state invalidates cache; failure logs sanitized warning without secret paths/digests
    fake_ledger.total_sequence = 3
    fake_ledger.head_sha256 = "b" * 64
    fake_ledger.next_result = (False, 3, "mismatch /secret/spool deadbeef")
    with caplog.at_level(logging.WARNING, logger="api.routers.onboarding"):
        resp3 = client.get("/api/onboarding/status", headers={"X-Tenant-ID": _TENANT_ALPHA})
    assert resp3.status_code == 200
    assert resp3.json()["ingestion_airlock_readiness"]["chain_valid"] is False
    assert fake_ledger.verify_calls == 2
    assert "integrity_check_failed" in caplog.text
    assert "/secret/spool" not in caplog.text
    assert "deadbeef" not in caplog.text
