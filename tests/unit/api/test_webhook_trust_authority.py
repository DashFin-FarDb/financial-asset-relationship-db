"""Positive and negative qualification for Audit Objective 8 (PR 8/14: Webhook Trust)."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from api.routers import ingestion as ingestion_router
from src.config.settings import Settings
from src.data.database import create_engine_from_url, create_session_factory, init_db
from src.data.relationship_assertion_db_models import RelationshipAssertionORM
from src.data.repository import AssetGraphRepository, session_scope
from src.data.resource_authority import (
    bind_tenant_identity_authority,
    dispose_tenant_authority_engines,
)
from src.data.resource_authority_db_models import (
    RESOURCE_CLASS_TENANT_PRIVATE,
    AssertionResourceAuthorityORM,
)
from src.data.sample_data import create_sample_database
from src.ingestion.security import compute_packet_hmac_sha256
from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

pytestmark = pytest.mark.unit


def _sign_headers(
    secret: str,
    payload: bytes,
    *,
    nonce: str,
    timestamp: int | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    ts = int(time.time()) if timestamp is None else timestamp
    sig = compute_packet_hmac_sha256(secret, timestamp=ts, nonce=nonce, payload_bytes=payload)
    headers = {
        "X-Ingestion-Signature-256": f"sha256={sig}",
        "X-Ingestion-Timestamp": str(ts),
        "X-Ingestion-Nonce": nonce,
        "Content-Type": "application/json",
    }
    if extra:
        headers.update(extra)
    return headers


def _sample_webhook_payload(as_of: str = "2026-10-01T00:00:00Z") -> bytes:
    return json.dumps(
        [
            {
                "subj": "AAPL_BOND_2030",
                "issr": "AAPL",
                "pred": "bond_issuer",
                "as_of": as_of,
            }
        ]
    ).encode("utf-8")


@pytest.fixture()
def webhook_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Provision isolated graph DB, T1 custody registry, and FastAPI TestClient for webhook tests."""
    graph_db = tmp_path / "graph_webhook.db"
    graph_url = f"sqlite:///{graph_db.as_posix()}"
    graph_engine = create_engine_from_url(graph_url)
    init_db(graph_engine)
    graph_session_factory = create_session_factory(graph_engine)

    sample_graph = create_sample_database()
    with session_scope(graph_session_factory) as session:
        AssetGraphRepository(session).save_graph(sample_graph)

    harness = T1CustodyHarness(tmp_path, deployment="obj8-webhook-qual")
    tenant_a = harness.register_tenant("tenant-alpha")
    tenant_b = harness.register_tenant("tenant-beta")

    mapped_secret = "webhook-mapped-secret-0123456789abcdef0123456789"
    unmapped_secret = "webhook-unmapped-secret-fedcba9876543210fedcba98"

    svc_pid, _ = harness.register_service(mapped_secret, ref="webhook:bloomberg_wh")
    grant_a = harness.grant(tenant_a, svc_pid, ref="grant-webhook-alpha")
    harness.publish_checkpoint()

    authority_cfg = harness.config()

    test_settings = Settings(
        database_url=harness.auth_database_url,
        asset_graph_database_url=graph_url,
        secret_key="test-secret-key-for-webhook-trust-qualification-only",
        grac_ingestion_hmac_secrets_json=json.dumps(
            {
                "bloomberg_wh": mapped_secret,
                "unmapped_wh": unmapped_secret,
            }
        ),
    )

    @contextmanager
    def _session_ctx():
        with session_scope(graph_session_factory) as sess:
            yield sess

    monkeypatch.setattr(ingestion_router, "get_settings", lambda: test_settings)
    monkeypatch.setattr(ingestion_router, "_assertion_repository_session", _session_ctx)
    ingestion_router._shared_replay_cache.clear()

    app = FastAPI()
    app.include_router(ingestion_router.router)

    def _assertion_count() -> int:
        with session_scope(graph_session_factory) as sess:
            return int(sess.execute(select(func.count(RelationshipAssertionORM.id))).scalar_one())

    with bind_tenant_identity_authority(authority_cfg):
        try:
            yield {
                "client": TestClient(app),
                "harness": harness,
                "tenant_a": tenant_a,
                "tenant_b": tenant_b,
                "grant_a": grant_a,
                "mapped_secret": mapped_secret,
                "unmapped_secret": unmapped_secret,
                "graph_session_factory": graph_session_factory,
                "assertion_count": _assertion_count,
                "authority_cfg": authority_cfg,
            }
        finally:
            ingestion_router._shared_replay_cache.clear()
            dispose_tenant_authority_engines()
            harness.engine.dispose()
            graph_engine.dispose()


def test_registered_webhook_service_principal_ingests_for_verified_tenant(webhook_env: dict[str, Any]) -> None:
    """Valid HMAC + registered T1 service principal ingests tenant-private assertions for its verified tenant."""
    client: TestClient = webhook_env["client"]
    secret: str = webhook_env["mapped_secret"]
    tenant_a: str = webhook_env["tenant_a"]

    payload = _sample_webhook_payload("2026-10-01T00:00:00Z")
    resp = client.post(
        "/api/ingestion/webhooks/bloomberg_wh",
        content=payload,
        headers=_sign_headers(secret, payload, nonce="wh-nonce-ok-001"),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["proposed_count"] == 1, body
    assert body["quarantined_count"] == 0
    assert webhook_env["assertion_count"]() == 1

    with session_scope(webhook_env["graph_session_factory"]) as sess:
        ownership = sess.execute(select(AssertionResourceAuthorityORM)).scalar_one()
        assert ownership.resource_class == RESOURCE_CLASS_TENANT_PRIVATE
        assert ownership.owner_tenant_id == tenant_a
        assert ownership.classification_source == "api:ingestion:webhook:bloomberg_wh"
        assertion = sess.execute(select(RelationshipAssertionORM)).scalar_one()
        assert assertion.subject_id == "AAPL_BOND_2030"
        assert assertion.object_id == "AAPL"

    # Matching X-Tenant-ID header also succeeds
    payload_2 = _sample_webhook_payload("2026-10-02T00:00:00Z")
    resp_2 = client.post(
        "/api/ingestion/webhooks/bloomberg_wh",
        content=payload_2,
        headers=_sign_headers(
            secret,
            payload_2,
            nonce="wh-nonce-ok-002",
            extra={"X-Tenant-ID": tenant_a},
        ),
    )
    assert resp_2.status_code == 200, resp_2.text
    assert resp_2.json()["proposed_count"] == 1
    assert webhook_env["assertion_count"]() == 2


def test_unmapped_webhook_hmac_secret_fails_closed_without_durable_writes(webhook_env: dict[str, Any]) -> None:
    """Valid HMAC secret absent from T1 registry fails closed (403) with zero durable writes and consumes nonce."""
    client: TestClient = webhook_env["client"]
    unmapped_secret: str = webhook_env["unmapped_secret"]

    payload = _sample_webhook_payload("2026-10-01T00:00:00Z")
    headers = _sign_headers(unmapped_secret, payload, nonce="wh-nonce-unmapped-001")
    resp = client.post("/api/ingestion/webhooks/unmapped_wh", content=payload, headers=headers)
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Webhook source lacks a trusted tenant authority mapping."
    assert webhook_env["assertion_count"]() == 0

    # Replaying the same signed webhook fails closed with 401
    replay = client.post("/api/ingestion/webhooks/unmapped_wh", content=payload, headers=headers)
    assert replay.status_code == 401
    assert webhook_env["assertion_count"]() == 0


def test_webhook_rejects_foreign_or_malformed_tenant_header(webhook_env: dict[str, Any]) -> None:
    """Registered webhook cannot spoof another tenant via X-Tenant-ID or send malformed headers."""
    client: TestClient = webhook_env["client"]
    secret: str = webhook_env["mapped_secret"]
    tenant_b: str = webhook_env["tenant_b"]

    payload = _sample_webhook_payload("2026-10-01T00:00:00Z")
    resp_foreign = client.post(
        "/api/ingestion/webhooks/bloomberg_wh",
        content=payload,
        headers=_sign_headers(
            secret,
            payload,
            nonce="wh-nonce-foreign-001",
            extra={"X-Tenant-ID": tenant_b},
        ),
    )
    assert resp_foreign.status_code == 403
    assert webhook_env["assertion_count"]() == 0

    resp_malformed = client.post(
        "/api/ingestion/webhooks/bloomberg_wh",
        content=payload,
        headers=_sign_headers(
            secret,
            payload,
            nonce="wh-nonce-malformed-001",
            extra={"X-Tenant-ID": "INVALID TENANT!"},
        ),
    )
    assert resp_malformed.status_code == 400
    assert webhook_env["assertion_count"]() == 0


def test_revoked_webhook_grant_and_stale_custody_fail_closed(webhook_env: dict[str, Any]) -> None:
    """Revoking the service grant denies new webhook admission (403); stale custody fails closed (503)."""
    client: TestClient = webhook_env["client"]
    harness: T1CustodyHarness = webhook_env["harness"]
    secret: str = webhook_env["mapped_secret"]
    grant_a: str = webhook_env["grant_a"]

    # Revoke grant WITHOUT publishing a new checkpoint -> stale custody fails closed with 503
    harness.revoke(grant_a, ref="revoke-webhook-alpha")
    payload = _sample_webhook_payload("2026-10-01T00:00:00Z")
    stale_headers = _sign_headers(secret, payload, nonce="wh-nonce-stale-001")
    resp_stale = client.post(
        "/api/ingestion/webhooks/bloomberg_wh",
        content=payload,
        headers=stale_headers,
    )
    assert resp_stale.status_code == 503
    assert webhook_env["assertion_count"]() == 0

    # Nonce is NOT released after transient 503; replaying the same nonce fails closed with 401.
    resp_stale_replay = client.post(
        "/api/ingestion/webhooks/bloomberg_wh",
        content=payload,
        headers=stale_headers,
    )
    assert resp_stale_replay.status_code == 401
    assert webhook_env["assertion_count"]() == 0

    # Publish checkpoint so revocation is attested -> fails closed with 403
    harness.publish_checkpoint()
    resp_revoked = client.post(
        "/api/ingestion/webhooks/bloomberg_wh",
        content=payload,
        headers=_sign_headers(secret, payload, nonce="wh-nonce-revoked-001"),
    )
    assert resp_revoked.status_code == 403
    assert webhook_env["assertion_count"]() == 0


def test_concurrent_webhook_replay_allows_exactly_one_admission(webhook_env: dict[str, Any]) -> None:
    """Concurrent submissions reusing one signed webhook nonce admit exactly one request and deny all replays."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    client: TestClient = webhook_env["client"]
    secret: str = webhook_env["mapped_secret"]
    payload = _sample_webhook_payload("2026-10-03T00:00:00Z")
    headers = _sign_headers(secret, payload, nonce="wh-nonce-concurrent-001")
    barrier = threading.Barrier(6)

    authority_cfg = webhook_env["authority_cfg"]

    def _fire() -> int:
        with bind_tenant_identity_authority(authority_cfg):
            barrier.wait(timeout=5.0)
            resp = client.post("/api/ingestion/webhooks/bloomberg_wh", content=payload, headers=headers)
            return resp.status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        statuses = list(pool.map(lambda _i: _fire(), range(6)))

    assert statuses.count(200) == 1
    assert statuses.count(401) == 5
    assert webhook_env["assertion_count"]() == 1


def test_webhook_rejects_unsigned_query_params_cross_source_replay_and_shared_secrets(
    webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unsigned query controls, cross-source replay, shared secrets, and late custody failures fail closed."""
    from src.data.resource_authority import ResourceAccessDeniedError, TenantAuthorityUnavailableError

    client: TestClient = webhook_env["client"]
    secret: str = webhook_env["mapped_secret"]
    payload = _sample_webhook_payload("2026-10-04T00:00:00Z")

    # 1. Unsigned query parameters are rejected fail-closed with 400.
    for qs in ("dry_run=true", "allow_fuzzy=false", "default_effective_from=2026-10-01T00:00:00Z"):
        resp_qs = client.post(
            f"/api/ingestion/webhooks/bloomberg_wh?{qs}",
            content=payload,
            headers=_sign_headers(secret, payload, nonce=f"wh-nonce-qs-{qs[:5]}"),
        )
        assert resp_qs.status_code == 400
    assert webhook_env["assertion_count"]() == 0

    # 2. Cross-source replay: packet signed for bloomberg_wh is rejected when sent to unmapped_wh.
    signed_for_bloomberg = _sign_headers(secret, payload, nonce="wh-nonce-cross-src-001")
    resp_cross = client.post("/api/ingestion/webhooks/unmapped_wh", content=payload, headers=signed_for_bloomberg)
    assert resp_cross.status_code == 401
    assert webhook_env["assertion_count"]() == 0

    # 3. Shared HMAC secret across two configured sources fails closed with 503.
    orig_get_settings = ingestion_router.get_settings
    shared_settings = Settings(
        database_url=webhook_env["harness"].auth_database_url,
        secret_key="test-secret-key-for-webhook-trust-qualification-only",
        grac_ingestion_hmac_secrets_json=json.dumps(
            {
                "source_a": secret,
                "source_b": secret,
            }
        ),
    )
    monkeypatch.setattr(ingestion_router, "get_settings", lambda: shared_settings)
    resp_shared = client.post(
        "/api/ingestion/webhooks/source_a",
        content=payload,
        headers=_sign_headers(secret, payload, nonce="wh-nonce-shared-001"),
    )
    assert resp_shared.status_code == 503
    monkeypatch.setattr(ingestion_router, "get_settings", orig_get_settings)

    # 4. Late custody/revocation exceptions inside the worker map to 503/403 (never 500).
    class _LateFailPipeline:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        def ingest_raw_json_batch(self, *_a: Any, **_kw: Any) -> Any:
            raise self._exc

    monkeypatch.setattr(
        ingestion_router,
        "build_runtime_pipeline",
        lambda *_a, **_kw: _LateFailPipeline(TenantAuthorityUnavailableError("late_custody_outage")),
    )
    resp_late_503 = client.post(
        "/api/ingestion/webhooks/bloomberg_wh",
        content=payload,
        headers=_sign_headers(secret, payload, nonce="wh-nonce-late-503"),
    )
    assert resp_late_503.status_code == 503

    monkeypatch.setattr(
        ingestion_router,
        "build_runtime_pipeline",
        lambda *_a, **_kw: _LateFailPipeline(ResourceAccessDeniedError("late_revocation")),
    )
    resp_late_403 = client.post(
        "/api/ingestion/webhooks/bloomberg_wh",
        content=payload,
        headers=_sign_headers(secret, payload, nonce="wh-nonce-late-403"),
    )
    assert resp_late_403.status_code == 403
    assert webhook_env["assertion_count"]() == 0
