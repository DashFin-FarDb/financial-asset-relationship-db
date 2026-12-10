# ruff: noqa: F811, S101, S105, S106
"""End-to-end integration tests for the GRAC Ingestion Airlock across FastAPI transports & GRAC projector.v2."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Iterator
from datetime import datetime, timezone

import pytest
from starlette.websockets import WebSocketDisconnect

from api.routers.assertions import _assertion_repository_session
from api.routers.ingestion import reset_ingestion_runtime_state
from src.data.relationship_assertion_repository import RelationshipAssertionRepository
from src.governance.relationship_assertion_contract import load_contract_bundle
from src.ingestion.security import compute_packet_hmac_sha256
from src.logic.relationship_projection import ProjectRequest, project

# Import fixtures locally so their autouse scope does not extend to the entire test suite.
from tests.unit.api_assertion_test_support import (  # noqa: F401
    _decision_payload,
    _headers,
    _token,
    client,
    configure_graph_persistence,
    initialize_assertion_store,
    seed_users,
)

UTC = timezone.utc


@pytest.fixture(autouse=True)
def _clear_airlock_singletons(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    reset_ingestion_runtime_state()
    monkeypatch.setenv("REBUILD_OPERATOR_USERNAMES", "admin")
    monkeypatch.setenv(
        "GRAC_INGESTION_HMAC_SECRETS_JSON",
        json.dumps({"bloomberg_sim": "0123456789abcdef0123456789abcdef_webhook_key"}),
    )
    from src.config.settings import get_settings

    get_settings.cache_clear()
    yield
    reset_ingestion_runtime_state()
    get_settings.cache_clear()


@pytest.mark.integration
class TestGRACIngestionAirlockEndToEnd:
    """Prove dirty-data ingestion -> Proposed assertion + pre-touch SHA-256 evidence -> reviewer acceptance -> projector.v2."""

    @staticmethod
    def test_reused_rejected_assertion_does_not_report_unlinked_evidence(client) -> None:
        payload = [
            {
                "subject": "AAPL_BOND_2030",
                "object": "AAPL",
                "predicate": "bond_issuer",
                "effective_from": "2026-11-03T00:00:00Z",
            }
        ]
        headers = _headers(_token("proposer_a"))
        first = client.post("/api/ingestion/batches?source_id=rejected_reuse", json=payload, headers=headers)
        assert first.status_code == 200
        assertion_id = first.json()["items"][0]["assertion_id"]
        rejected = client.post(
            f"/api/assertions/{assertion_id}/decisions",
            json=_decision_payload("Rejected", 1, "Not verified"),
            headers=_headers(_token("admin")),
        )
        assert rejected.status_code == 200
        reused = client.post("/api/ingestion/batches?source_id=rejected_reuse", json=payload, headers=headers)
        assert reused.status_code == 200
        assert reused.json()["items"][0]["outcome"] == "idempotent_reuse"
        assert reused.json()["items"][0]["evidence_id"] is None

    @staticmethod
    def test_rest_batch_idempotency_authority_separation_and_projection(client) -> None:
        proposer_token = _token("proposer_a")
        reviewer_token = _token("admin")

        messy_batch = [
            {
                "subjekt": "AAPL_BND_2030",
                "issr": "Apple, Incorporated",
                "pred": "bond_issuer",
                "efective_from": "2026-12-01T00:00:00Z",
            },
            {
                "subject": "TOTALLY_UNKNOWN_INSTRUMENT_999",
                "object": "AAPL",
                "predicate": "financial.bond.issuer_reference@1",
                "effective_from": "2026-12-01T00:00:00Z",
            },
        ]

        headers = {**_headers(proposer_token), "Idempotency-Key": "batch-idem-001"}
        resp = client.post("/api/ingestion/batches?source_id=custodian_drop", json=messy_batch, headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["total_count"] == 2
        assert body["proposed_count"] == 1
        assert body["quarantined_count"] == 1

        proposed_item = body["items"][0]
        assertion_id = proposed_item["assertion_id"]
        assert proposed_item["subject_id"] == "AAPL_BOND_2030"
        assert proposed_item["object_id"] == "AAPL"
        assert 8_500 <= proposed_item["confidence_bp"] <= 9_400

        # Replaying with same Idempotency-Key returns cached 200 response; conflicting payload returns 409
        replay_resp = client.post("/api/ingestion/batches?source_id=custodian_drop", json=messy_batch, headers=headers)
        assert replay_resp.status_code == 200
        assert replay_resp.json() == body

        conflict_resp = client.post("/api/ingestion/batches?source_id=custodian_drop", json=[], headers=headers)
        assert conflict_resp.status_code == 409

        # Without Idempotency-Key, content-addressed UUIDv5 deduplicates at repository level (idempotent_reuse)
        dedup_resp = client.post(
            "/api/ingestion/batches?source_id=custodian_drop",
            json=[messy_batch[0]],
            headers=_headers(proposer_token),
        )
        assert dedup_resp.status_code == 200
        assert dedup_resp.json()["idempotent_reuse_count"] == 1

        # Verify GRAC state is strictly "Proposed" (never self-accepted!) and evidence digest is linked
        read_resp = client.get(f"/api/assertions/{assertion_id}")
        assert read_resp.status_code == 200
        read_body = read_resp.json()
        assert read_body["state"] == "Proposed"
        assert read_body["confidence_status"] == "assessed"
        assert read_body["confidence_bp"] == proposed_item["confidence_bp"]
        assert len(read_body["evidence"]) == 1

        # Proposer principal CANNOT self-accept (GRAC Invariant 12 + operator RBAC)
        self_accept = client.post(
            f"/api/assertions/{assertion_id}/decisions",
            json=_decision_payload("Accepted", 1, "Attempted self-accept"),
            headers=_headers(proposer_token),
        )
        assert self_accept.status_code in {403, 409}

        # Distinct rebuild operator ("admin") accepts the proposed assertion
        accept_resp = client.post(
            f"/api/assertions/{assertion_id}/decisions",
            json=_decision_payload("Accepted", 1, "Verified fuzzy bond issuer resolution"),
            headers=_headers(reviewer_token),
        )
        assert accept_resp.status_code == 200
        assert accept_resp.json()["state"] == "Accepted"

        # Execute GRAC projector.v2 over the snapshot and prove deterministic edge emission
        _contract, predicates_doc, _transitions = load_contract_bundle()
        with _assertion_repository_session() as session:
            snapshot = RelationshipAssertionRepository(session).load_projection_source_snapshot()

        revision = project(
            ProjectRequest(
                assertions=snapshot.assertions,
                events=snapshot.events,
                evidence=snapshot.evidence,
                evidence_links=snapshot.evidence_links,
                predicate_registry=predicates_doc,
                previously_published_scopes=(),
                purpose="financial_graph_current_view",
                effective_at=datetime(2026, 12, 15, 0, 0, 0, tzinfo=UTC),
                known_at=datetime.now(tz=UTC),
            )
        )
        emitted_pairs = {(e.source_id, e.target_id, e.assertion_id) for e in revision.edges}
        assert ("AAPL_BOND_2030", "AAPL", assertion_id) in emitted_pairs
        # Registry strength (0.8) is preserved untouched — never overwritten by fuzzy confidence_bp!
        matching_edge = next(e for e in revision.edges if e.assertion_id == assertion_id)
        assert matching_edge.strength == "0.8"

    @staticmethod
    def test_ndjson_stream_hmac_webhook_websocket_and_operator_quarantine_view(client) -> None:
        proposer_token = _token("proposer_b")
        operator_token = _token("admin")

        # 1. Streaming NDJSON with exact pre-normalization SHA-256 digest proof
        line1 = b'{"subject": "AAPL_BOND_2030", "object": "AAPL", "predicate": "bond_issuer", "effective_from": "2026-11-01T00:00:00Z", "visibility": "public"}'
        line2 = b'{"subject": "AAPL_BOND_2030", "api_key": "leaked_secret_value_should_never_persist"}'
        expected_line1_sha256 = hashlib.sha256(line1).hexdigest()

        ndjson_resp = client.post(
            "/api/ingestion/packets/stream?source_id=live_wire",
            content=line1 + b"\n" + line2 + b"\n",
            headers={**_headers(proposer_token), "Content-Type": "application/x-ndjson"},
        )
        assert ndjson_resp.status_code == 200
        ndjson_data = ndjson_resp.json()
        assert ndjson_data["proposed_count"] == 1
        assert ndjson_data["quarantined_count"] == 1
        assert ndjson_data["items"][0]["raw_packet_sha256"] == expected_line1_sha256
        assert ndjson_data["items"][1]["quarantine_reason"] == "suspected_secret_in_payload"

        # Public evidence record on the proposed assertion carries exact pre-normalization SHA-256
        a_id = ndjson_data["items"][0]["assertion_id"]
        assert client.get(f"/api/assertions/{a_id}").json()["evidence"][0]["content_sha256"] == expected_line1_sha256

        # 2. HMAC-SHA256 Signed Webhook + Replay Refusal
        wh_secret = "0123456789abcdef0123456789abcdef_webhook_key"
        wh_payload = b'{"subj":"AAPL_BOND_2030","issr":"AAPL","pred":"bond_issuer","as_of":"2026-10-01T00:00:00Z"}'
        wh_ts = int(time.time())
        wh_nonce = "wh-nonce-10001"
        wh_sig = compute_packet_hmac_sha256(wh_secret, timestamp=wh_ts, nonce=wh_nonce, payload_bytes=wh_payload)
        wh_headers = {
            "X-Ingestion-Signature-256": f"sha256={wh_sig}",
            "X-Ingestion-Timestamp": str(wh_ts),
            "X-Ingestion-Nonce": wh_nonce,
            "Content-Type": "application/json",
        }
        wh_ok = client.post("/api/ingestion/webhooks/bloomberg_sim", content=wh_payload, headers=wh_headers)
        assert wh_ok.status_code == 200
        assert wh_ok.json()["proposed_count"] == 1

        wh_replay = client.post("/api/ingestion/webhooks/bloomberg_sim", content=wh_payload, headers=wh_headers)
        assert wh_replay.status_code == 401
        assert wh_replay.json()["detail"] == "Webhook signature verification failed"

        # 3. WebSocket Real-Time Packet Stream (query-string token refused; Bearer header accepted)
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f"/api/ingestion/ws/packets?token={proposer_token}"):
                pass

        with client.websocket_connect(
            "/api/ingestion/ws/packets?source_id=ws_feed",
            headers=_headers(proposer_token),
        ) as ws:
            ws.send_text(
                '{"subj":"AAPL_BND_2030","issr":"Apple Inc.","pred":"bond_issuer","as_of":"2026-09-01T00:00:00Z"}'
            )
            ws_ack = ws.receive_json()
            assert ws_ack["outcome"] == "proposed"
            assert ws_ack["subject_id"] == "AAPL_BOND_2030"

        # 4. Operator Quarantine Ledger Inspection (non-operator denied; operator sees verified chain & zero raw secrets)
        non_op_q = client.get("/api/ingestion/quarantine", headers=_headers(proposer_token))
        assert non_op_q.status_code == 403

        op_q = client.get("/api/ingestion/quarantine", headers=_headers(operator_token))
        assert op_q.status_code == 200
        q_payload = op_q.json()
        assert q_payload["chain_valid"] is True
        assert q_payload["total_sequence"] >= 1
        assert "leaked_secret_value_should_never_persist" not in json.dumps(q_payload)
