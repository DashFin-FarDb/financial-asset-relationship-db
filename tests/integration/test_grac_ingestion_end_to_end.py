# ruff: noqa: F811, S101, S105, S106
"""End-to-end integration tests for the GRAC Ingestion Airlock across FastAPI transports & GRAC projector.v2."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Iterator
from datetime import datetime, timezone

# Import fixtures locally so their autouse scope does not extend to the entire test suite.
from pathlib import Path

import pytest
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from api.routers.assertions import _assertion_repository_session
from api.routers.ingestion import (
    get_shared_quarantine_ledger,
    ingestion_idempotency_store,
    reset_ingestion_runtime_state,
)
from src.data.relationship_assertion_db_models import GRAC_TABLE_NAMES, RelationshipAssertionORM
from src.data.relationship_assertion_repository import RegisterEvidenceRequest, RelationshipAssertionRepository
from src.data.resource_authority_db_models import AssertionResourceAuthorityORM, EvidenceResourceAuthorityORM
from src.governance.relationship_assertion import AssertionProposal, EvidenceRecord
from src.governance.relationship_assertion_contract import load_contract_bundle
from src.ingestion.entity_resolver import CONFIDENCE_TYPE_RESOLUTION, METHOD_EXACT
from src.ingestion.pipeline import (
    build_proposer_authority_context,
    derive_deterministic_assertion_id,
    derive_deterministic_evidence_id,
)
from src.ingestion.security import compute_packet_hmac_sha256, compute_raw_sha256
from src.logic.relationship_projection import ProjectRequest, project
from tests.unit.api_assertion_test_support import (  # noqa: F401
    TENANT_ALPHA,
    TENANT_BETA,
    TENANT_GAMMA,
    _bind_synthetic_tenants,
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
        anon_read = client.get(f"/api/assertions/{assertion_id}")
        assert anon_read.status_code == 404
        read_resp = client.get(f"/api/assertions/{assertion_id}", headers=_headers(proposer_token))
        assert read_resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        assert "Authorization" in (resp.headers.get("vary") or "")
        assert read_resp.headers.get("cache-control") == "no-store"
        assert "Authorization" in (read_resp.headers.get("vary") or "")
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
        assert client.get(f"/api/assertions/{a_id}").status_code == 404
        owner_read = client.get(f"/api/assertions/{a_id}", headers=_headers(proposer_token))
        assert owner_read.status_code == 200
        assert owner_read.json()["evidence"][0]["content_sha256"] == expected_line1_sha256

        # 2. HMAC-SHA256 Signed Webhook: fail closed (403) without trusted tenant mapping; replay refused (401)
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
        before_wh = _ten_table_snapshot()
        before_q_seq = get_shared_quarantine_ledger().total_sequence
        wh_denied = client.post("/api/ingestion/webhooks/bloomberg_sim", content=wh_payload, headers=wh_headers)
        assert wh_denied.status_code == 403
        assert wh_denied.json()["detail"] == "Webhook source lacks a trusted tenant authority mapping."
        assert _ten_table_snapshot() == before_wh
        assert get_shared_quarantine_ledger().total_sequence == before_q_seq

        wh_replay = client.post("/api/ingestion/webhooks/bloomberg_sim", content=wh_payload, headers=wh_headers)
        assert wh_replay.status_code == 401
        assert wh_replay.json()["detail"] == "Webhook signature verification failed"
        assert _ten_table_snapshot() == before_wh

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
        assert op_q.headers.get("cache-control") == "no-store"
        q_payload = op_q.json()
        assert q_payload["chain_valid"] is True
        assert q_payload["total_sequence"] >= 1
        assert "leaked_secret_value_should_never_persist" not in json.dumps(q_payload)

    @staticmethod
    def test_cross_tenant_v2_isolation_stale_idempotency_pre_c5_cache_and_dry_run_safety(
        client,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Prove V2 cross-tenant ID isolation, idempotency authority revalidation, and zero-mutation dry-run."""
        alpha_token = _token("proposer_a", tenant_id=TENANT_ALPHA)
        beta_token = _token("proposer_b", tenant_id=TENANT_BETA)
        shared_payload = [
            {
                "subject": "AAPL_BOND_2030",
                "object": "AAPL",
                "predicate": "bond_issuer",
                "effective_from": "2026-12-05T00:00:00Z",
            }
        ]

        with _bind_synthetic_tenants(
            tmp_path,
            {"proposer_a": TENANT_ALPHA, "proposer_b": TENANT_BETA, "admin": TENANT_ALPHA},
            name="t1_ingest_v2",
        ):
            # 1. Dry-run (valid + invalid records) causes ZERO durable DB or shared quarantine mutations.
            before_dry_db = _ten_table_snapshot()
            before_dry_q = get_shared_quarantine_ledger().total_sequence
            dry_resp = client.post(
                "/api/ingestion/batches?source_id=dry_check&dry_run=true",
                json=[*shared_payload, {"subject": "UNKNOWN_XYZ", "object": "AAPL", "predicate": "bond_issuer"}],
                headers=_headers(alpha_token),
            )
            assert dry_resp.status_code == 200
            assert dry_resp.json()["dry_run_valid_count"] == 1
            assert dry_resp.json()["quarantined_count"] == 1
            assert _ten_table_snapshot() == before_dry_db
            assert get_shared_quarantine_ledger().total_sequence == before_dry_q

            # 2. Same payload ingested by distinct tenants gets distinct V2 assertion & evidence IDs and strict isolation.
            idem_headers_a = {**_headers(alpha_token), "Idempotency-Key": "c5-idem-001"}
            idem_headers_b = {**_headers(beta_token), "Idempotency-Key": "c5-idem-001"}
            resp_a = client.post(
                "/api/ingestion/batches?source_id=v2_feed", json=shared_payload, headers=idem_headers_a
            )
            resp_b = client.post(
                "/api/ingestion/batches?source_id=v2_feed", json=shared_payload, headers=idem_headers_b
            )
            assert resp_a.status_code == 200
            assert resp_b.status_code == 200
            item_a = resp_a.json()["items"][0]
            item_b = resp_b.json()["items"][0]
            assert item_a["assertion_id"] != item_b["assertion_id"]
            assert item_a["evidence_id"] != item_b["evidence_id"]
            assert (
                client.get(f"/api/assertions/{item_a['assertion_id']}", headers=_headers(alpha_token)).status_code
                == 200
            )
            assert (
                client.get(f"/api/assertions/{item_a['assertion_id']}", headers=_headers(beta_token)).status_code == 404
            )
            assert (
                client.get(f"/api/assertions/{item_b['assertion_id']}", headers=_headers(beta_token)).status_code == 200
            )
            assert (
                client.get(f"/api/assertions/{item_b['assertion_id']}", headers=_headers(alpha_token)).status_code
                == 404
            )

            # 3. Pre-C5 cached response under legacy scope ("grac_ingest_batch") cannot bypass C5 authority.
            legacy_res = ingestion_idempotency_store.begin_reservation(
                scope="grac_ingest_batch",
                actor=f"{TENANT_ALPHA}:proposer_a",
                key="legacy-cache-key",
                fingerprint="irrelevant",
            )
            assert legacy_res.reservation_id is not None
            assert ingestion_idempotency_store.complete(
                scope="grac_ingest_batch",
                actor=f"{TENANT_ALPHA}:proposer_a",
                key="legacy-cache-key",
                fingerprint="irrelevant",
                response=resp_a.json(),
                reservation_id=legacy_res.reservation_id,
            )

        # Rebinding proposer_a away from TENANT_ALPHA must deny replay of BOTH new and legacy keys with 403!
        with _bind_synthetic_tenants(
            tmp_path,
            {"proposer_a": TENANT_GAMMA, "proposer_b": TENANT_BETA, "admin": TENANT_ALPHA},
            name="t1_ingest_v2_rebound",
        ):
            before_stale = _ten_table_snapshot()
            stale_replay = client.post(
                "/api/ingestion/batches?source_id=v2_feed",
                json=shared_payload,
                headers=idem_headers_a,
            )
            assert stale_replay.status_code == 403
            legacy_replay = client.post(
                "/api/ingestion/batches?source_id=v2_feed",
                json=shared_payload,
                headers={**_headers(alpha_token), "Idempotency-Key": "legacy-cache-key"},
            )
            assert legacy_replay.status_code == 403
            assert _ten_table_snapshot() == before_stale

    @staticmethod
    def test_v1_historical_retry_reuses_authorized_ids_and_blocks_unresolved_or_foreign(
        client,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Authorized historical V1 assertions/evidence return actual V1 IDs; unresolved V1 fails closed."""
        alpha_token = _token("proposer_a", tenant_id=TENANT_ALPHA)
        effective_from = datetime(2026, 11, 15, 0, 0, 0, tzinfo=UTC)
        record_auth = {
            "subject": "AAPL_BOND_2030",
            "object": "AAPL",
            "predicate": "bond_issuer",
            "effective_from": effective_from.isoformat().replace("+00:00", "Z"),
            "proposition": "Historical V1 authorized bond link",
            "source_ref": "filing://v1-authorized-001",
            "visibility": "public",
        }
        raw_bytes_auth = json.dumps(record_auth, sort_keys=True, separators=(",", ":")).encode("utf-8")
        v1_assertion_id = derive_deterministic_assertion_id(
            "proposer_a",
            {
                "confidence_bp": 10000,
                "confidence_method": METHOD_EXACT,
                "confidence_status": "assessed",
                "confidence_type": CONFIDENCE_TYPE_RESOLUTION,
                "effective_from": effective_from.isoformat(),
                "effective_to": None,
                "method_id": "bond.issuer_id.resolution@1",
                "object_id": "AAPL",
                "predicate_id": "financial.bond.issuer_reference@1",
                "proposition": "Historical V1 authorized bond link",
                "subject_id": "AAPL_BOND_2030",
            },
        )
        v1_evidence_id = derive_deterministic_evidence_id(
            {
                "content_sha256": compute_raw_sha256(raw_bytes_auth),
                "custody_id": "airlock:v1_compat",
                "issued_at": None,
                "licensing": None,
                "media_type": "application/json",
                "observed_at": None,
                "reuse_policy": None,
                "source_ref": "filing://v1-authorized-001",
                "visibility": "public",
            }
        )

        # Seed an explicitly authorized historical V1 assertion + V1 evidence record.
        with _assertion_repository_session() as session:
            raw_repo = RelationshipAssertionRepository(session)
            ctx = build_proposer_authority_context("proposer_a")
            raw_repo.propose(
                AssertionProposal(
                    assertion_id=v1_assertion_id,
                    predicate_id="financial.bond.issuer_reference@1",
                    subject_id="AAPL_BOND_2030",
                    object_id="AAPL",
                    method_id="bond.issuer_id.resolution@1",
                    proposition="Historical V1 authorized bond link",
                    effective_from=effective_from,
                    confidence_status="assessed",
                    confidence_bp=10000,
                    confidence_type=CONFIDENCE_TYPE_RESOLUTION,
                    confidence_method=METHOD_EXACT,
                ),
                ctx,
            )
            session.add(
                AssertionResourceAuthorityORM(
                    assertion_id=v1_assertion_id,
                    resource_class="tenant_private",
                    owner_tenant_id=TENANT_ALPHA,
                    classified_by="custodian",
                    classification_source="audit:v1-classification",
                )
            )
            raw_repo.register_evidence(
                RegisterEvidenceRequest(
                    assertion_id=v1_assertion_id,
                    evidence=EvidenceRecord(
                        evidence_id=v1_evidence_id,
                        source_ref="filing://v1-authorized-001",
                        content_sha256=compute_raw_sha256(raw_bytes_auth),
                        media_type="application/json",
                        visibility="public",
                        custody_id="airlock:v1_compat",
                        recorded_at=datetime.now(tz=UTC),
                    ),
                    polarity="supporting",
                    ctx=ctx,
                )
            )
            session.add(
                EvidenceResourceAuthorityORM(
                    evidence_id=v1_evidence_id,
                    resource_class="tenant_private",
                    owner_tenant_id=TENANT_ALPHA,
                    classified_by="custodian",
                    classification_source="audit:v1-classification",
                )
            )
            session.commit()

        with _bind_synthetic_tenants(
            tmp_path,
            {"proposer_a": TENANT_ALPHA, "proposer_b": TENANT_BETA},
            name="t1_ingest_v1",
        ):
            before_v1_reuse = _ten_table_snapshot()
            reuse_resp = client.post(
                "/api/ingestion/batches?source_id=v1_compat",
                content=b"[" + raw_bytes_auth + b"]",
                headers={
                    **_headers(alpha_token),
                    "Content-Type": "application/json",
                    "Idempotency-Key": "v1-reuse-idem",
                },
            )
            assert reuse_resp.status_code == 200
            reused_item = reuse_resp.json()["items"][0]
            assert reused_item["outcome"] == "idempotent_reuse"
            assert reused_item["assertion_id"] == v1_assertion_id
            assert reused_item["evidence_id"] == v1_evidence_id
            assert _ten_table_snapshot() == before_v1_reuse
            # Returned V1 identifiers resolve via authenticated GET.
            resolved = client.get(f"/api/assertions/{v1_assertion_id}", headers=_headers(alpha_token))
            assert resolved.status_code == 200
            assert resolved.json()["evidence"][0]["evidence_id"] == v1_evidence_id

            # Unresolved historical V1 assertion must fail closed with ZERO duplicate V2 assertion created.
            record_unres = {
                "subject": "AAPL_BOND_2030",
                "object": "AAPL",
                "predicate": "bond_issuer",
                "effective_from": effective_from.isoformat().replace("+00:00", "Z"),
                "proposition": "Historical V1 unresolved bond link",
                "source_ref": "filing://v1-unresolved-001",
            }
            raw_bytes_unres = json.dumps(record_unres, sort_keys=True, separators=(",", ":")).encode("utf-8")
            v1_unres_id = derive_deterministic_assertion_id(
                "proposer_a",
                {
                    "confidence_bp": 10000,
                    "confidence_method": METHOD_EXACT,
                    "confidence_status": "assessed",
                    "confidence_type": CONFIDENCE_TYPE_RESOLUTION,
                    "effective_from": effective_from.isoformat(),
                    "effective_to": None,
                    "method_id": "bond.issuer_id.resolution@1",
                    "object_id": "AAPL",
                    "predicate_id": "financial.bond.issuer_reference@1",
                    "proposition": "Historical V1 unresolved bond link",
                    "subject_id": "AAPL_BOND_2030",
                },
            )
            with _assertion_repository_session() as session:
                RelationshipAssertionRepository(session).propose(
                    AssertionProposal(
                        assertion_id=v1_unres_id,
                        predicate_id="financial.bond.issuer_reference@1",
                        subject_id="AAPL_BOND_2030",
                        object_id="AAPL",
                        method_id="bond.issuer_id.resolution@1",
                        proposition="Historical V1 unresolved bond link",
                        effective_from=effective_from,
                        confidence_status="assessed",
                        confidence_bp=10000,
                        confidence_type=CONFIDENCE_TYPE_RESOLUTION,
                        confidence_method=METHOD_EXACT,
                    ),
                    build_proposer_authority_context("proposer_a"),
                )
                session.commit()

            before_unres_retry = _ten_table_snapshot()
            unres_resp = client.post(
                "/api/ingestion/batches?source_id=v1_compat",
                content=b"[" + raw_bytes_unres + b"]",
                headers={**_headers(alpha_token), "Content-Type": "application/json"},
            )
            assert unres_resp.status_code == 200
            assert unres_resp.json()["quarantined_count"] == 1
            assert unres_resp.json()["items"][0]["quarantine_reason"] == "resource_authority_conflict"
            assert _ten_table_snapshot() == before_unres_retry

    @staticmethod
    def test_websocket_closes_immediately_on_mid_session_tenant_reassignment(
        client,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Revoking/reassigning T1 tenant grant mid-session terminates WebSocket with 1008 and zero DB writes."""
        from src.data.tenant_identity_authority import insert_transition

        alpha_token = _token("proposer_a", tenant_id=TENANT_ALPHA)
        with _bind_synthetic_tenants(tmp_path, {"proposer_a": TENANT_ALPHA}, name="t1_ws_live") as harness:
            with client.websocket_connect(
                "/api/ingestion/ws/packets?source_id=ws_rebind",
                headers=_headers(alpha_token),
            ) as ws:
                # Revoke proposer_a's grant on TENANT_ALPHA and publish a newer custody checkpoint mid-session.
                with harness.engine.begin() as db:
                    rows = db.exec_driver_sql(
                        "SELECT grant_id, principal_id FROM tenant_membership_grants WHERE tenant_id = ?",
                        (TENANT_ALPHA,),
                    ).fetchall()
                    assert len(rows) == 1
                    grant_id, principal_id = rows[0]
                    insert_transition(
                        db,
                        "tenant_identity_registry",
                        {"tenant_id": TENANT_BETA, "registration_ref": "beta-rebind"},
                    )
                    insert_transition(
                        db,
                        "tenant_membership_revocations",
                        {"grant_id": grant_id, "revocation_ref": "ws-mid-session-revoke"},
                    )
                harness.grant(TENANT_BETA, principal_id, ref="ws-reassigned-beta")
                harness.publish_checkpoint()

                before_ws = _ten_table_snapshot()
                ws.send_text(
                    '{"subj":"AAPL_BOND_2030","issr":"AAPL","pred":"bond_issuer","as_of":"2026-09-02T00:00:00Z"}'
                )
                with pytest.raises(WebSocketDisconnect) as closed_exc:
                    ws.receive_json()
                assert closed_exc.value.code == 1008
                assert _ten_table_snapshot() == before_ws


def _ten_table_snapshot() -> dict[str, list[tuple[object, ...]]]:
    """Read complete 10-table GRAC + authority registry + graph-edge state."""
    metadata = RelationshipAssertionORM.metadata
    with _assertion_repository_session() as session:
        snap: dict[str, list[tuple[object, ...]]] = {}
        for name in (*GRAC_TABLE_NAMES, "asset_relationships"):
            tbl = metadata.tables[name]
            snap[name] = [tuple(row) for row in session.execute(select(tbl).order_by(tbl.c.id))]
        for name, pk_col in (
            ("assertion_resource_authority", "assertion_id"),
            ("evidence_resource_authority", "evidence_id"),
        ):
            tbl = metadata.tables[name]
            snap[name] = [tuple(row) for row in session.execute(select(tbl).order_by(tbl.c[pk_col]))]
        return snap
