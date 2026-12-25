"""Verify FastAPI-serialized responses against frontend wire fixtures."""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter

import pytest
from fastapi.testclient import TestClient

import api.graph_lifecycle_providers as providers
import api.routers.graph_admin as graph_admin
from api.graph_lifecycle import get_graph_with_startup_source, reset_graph
from api.main import app
from api.routers import assertions as assertions_router
from api.services import relationship_index as relationship_index_service
from src.config.settings import get_settings
from src.data.database import (
    configure_sqlite_engine,
    create_engine_from_url,
    create_session_factory,
    init_db,
)
from src.data.relationship_assertion_repository import (
    EvidenceRecord,
    RegisterEvidenceRequest,
    RepositoryTransitionRequest,
)
from src.data.repository import AssetGraphRepository, session_scope
from src.data.resource_authority import ResourceAuthorityScope
from src.data.sample_data import create_sample_database
from src.data.scoped_assertion_repository import ScopedAssertionRepository
from src.governance.relationship_assertion import AssertionProposal, AuthorityContext

UTC = timezone.utc
PREDICATE_ID = "financial.bond.issuer_reference@1"
PURPOSE = "financial_graph_current_view"

pytestmark = pytest.mark.integration


def _reset_runtime_state(monkeypatch: pytest.MonkeyPatch, database_url: str | None = None) -> None:
    """Reset configuration, caches, and graph state deterministically."""
    if database_url:
        monkeypatch.setenv("ASSET_GRAPH_DATABASE_URL", database_url)
        monkeypatch.setenv("DATABASE_URL", database_url)
    else:
        monkeypatch.delenv("ASSET_GRAPH_DATABASE_URL", raising=False)
        monkeypatch.delenv("DATABASE_URL", raising=False)

    get_settings.cache_clear()
    providers.clear_graph_lifecycle_settings_cache()
    relationship_index_service._load_contract_predicates.cache_clear()
    relationship_index_service.invalidate_governed_relationship_index_cache()

    with assertions_router._assertion_persistence_lock:
        runtime = assertions_router._assertion_persistence_runtime
        engine = runtime.engine
        runtime.url = None
        runtime.engine = None
        runtime.session_factory = None
        if engine is not None:
            engine.dispose()

    reset_graph()


@pytest.fixture
def reset_wire_runtime(monkeypatch: pytest.MonkeyPatch):
    """Release cached graph and assertion state even when a check fails."""
    yield
    _reset_runtime_state(monkeypatch)


def test_backend_contract_matches_frontend_fixtures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reset_wire_runtime,
    request: pytest.FixtureRequest,
) -> None:
    """Compare backend responses with the stable fields consumed by frontend tests."""
    db_file = tmp_path / "wire_contract_fixtures.db"
    db_url = f"sqlite:///{db_file}"

    # 1. Initialize SQLite schema with configure_sqlite_engine
    engine = create_engine_from_url(db_url)
    request.addfinalizer(engine.dispose)
    configure_sqlite_engine(engine)
    init_db(engine)

    # 2. Verify HTTP 503 fail-closed when no authoritative graph is published
    _reset_runtime_state(monkeypatch, db_url)
    client = TestClient(app)
    request.addfinalizer(client.close)

    response_503 = client.get("/api/visualization")
    assert response_503.status_code == 503
    payload_503 = response_503.json()
    assert payload_503 == {"detail": "Graph not yet published; awaiting initial rebuild."}

    # 3. Create governed assertion, evidence, and acceptance transition
    factory = create_session_factory(engine)
    now = datetime.now(tz=UTC)
    content_hash = hashlib.sha256(b"wire-contract-evidence-content").hexdigest()

    with session_scope(factory) as session:
        graph_repo = AssetGraphRepository(session)
        sample_db = create_sample_database()
        graph_repo.save_graph(sample_db)

        job_id = graph_repo.create_rebuild_job(requested_by="wire-contract-fixture-generator")
        execution_id = "exec-wire-contract-001"
        graph_repo.mark_rebuild_job_running(job_id, execution_id)

        from src.data.resource_authority import (
            authorize_human_principal,
            bind_tenant_identity_authority,
            mint_platform_shared_authority_scope,
        )
        from src.data.tenant_identity_authority import insert_transition
        from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

        wire_tid = "tid_" + "0" * 32
        harness = T1CustodyHarness(tmp_path / "t1_wire_contract")
        request.addfinalizer(harness.close)
        with harness.engine.begin() as db:
            insert_transition(
                db, "tenant_identity_registry", {"tenant_id": wire_tid, "registration_ref": "wire-shared"}
            )
        for wire_user in ("proposer-wire", "determiner-wire"):
            _, pid = harness.register_human(wire_user)
            harness.grant(wire_tid, pid, ref=f"grant-{wire_user}")
        harness.publish_checkpoint()

        with bind_tenant_identity_authority(harness.config()):
            v_proposer = authorize_human_principal(
                "proposer-wire", expected_tenant_id=wire_tid, config=harness.config()
            )
            v_determiner = authorize_human_principal(
                "determiner-wire", expected_tenant_id=wire_tid, config=harness.config()
            )
            shared_proposer_scope = mint_platform_shared_authority_scope(
                v_proposer,
                principal_id="proposer-wire",
                classification_source="test:wire_contract:propose",
            )
            shared_determiner_scope = mint_platform_shared_authority_scope(
                v_determiner,
                principal_id="determiner-wire",
                classification_source="test:wire_contract:accept",
            )
        authority_cm = bind_tenant_identity_authority(harness.config())
        authority_cm.__enter__()
        request.addfinalizer(lambda: authority_cm.__exit__(None, None, None))
        proposer_repo = ScopedAssertionRepository(session, shared_proposer_scope)
        proposal = AssertionProposal(
            assertion_id="as-wire-1",
            predicate_id=PREDICATE_ID,
            subject_id="AAPL_BOND_2030",
            object_id="AAPL",
            method_id="bond.issuer_id.resolution@1",
            proposition="Apple Inc. is the issuer of AAPL_BOND_2030",
            effective_from=now - timedelta(days=1),
            confidence_status="assessed",
            confidence_bp=9500,
            confidence_type="statistical",
            confidence_method="manual-review",
        )
        proposer_ctx = AuthorityContext(
            actor_id="proposer-wire",
            roles=frozenset({"proposer"}),
            policy_version="grac.v1-policy",
            correlation_id="corr-wire-propose",
        )
        proposer_repo.propose(proposal, proposer_ctx, event_id="ev-wire-propose")

        evidence_record = EvidenceRecord(
            evidence_id="evd-wire-1",
            source_ref="sec://edgar/aapl-bond-prospectus",
            content_sha256=content_hash,
            media_type="application/json",
            visibility="public",
            custody_id="custody-wire-1",
            recorded_at=now - timedelta(hours=2),
        )
        proposer_repo.register_evidence(
            RegisterEvidenceRequest(
                assertion_id="as-wire-1",
                evidence=evidence_record,
                polarity="supporting",
                ctx=proposer_ctx,
                link_id="link-wire-1",
            )
        )

        acceptor_ctx = AuthorityContext(
            actor_id="determiner-wire",
            roles=frozenset({"acceptor"}),
            policy_version="grac.v1-policy",
            correlation_id="corr-wire-accept",
        )
        ScopedAssertionRepository(session, shared_determiner_scope).transition(
            RepositoryTransitionRequest(
                assertion_id="as-wire-1",
                to_state="Accepted",
                ctx=acceptor_ctx,
                expected_sequence=1,
                rationale="Verified against SEC prospectus documentation",
                event_id="ev-wire-accept",
            )
        )

    # 4. Run the rebuild publication lifecycle
    rebuild_response = graph_admin._finalize_rebuild_success(  # pylint: disable=protected-access
        session_factory=factory,
        job_id=job_id,
        execution_id=execution_id,
        graph=sample_db,
        source="real_data",
        job_started_at=perf_counter(),
        lock_lost=threading.Event(),
        cancel_event=threading.Event(),
    )
    assert rebuild_response.status == "persisted"

    reset_graph()
    persisted_graph, startup = get_graph_with_startup_source()
    assert startup is not None and startup.persistence_loaded
    binding = providers.get_verified_binding_for_loaded_graph(persisted_graph)
    assert binding is not None and binding.rebuild_job_id == job_id

    # 5. Verify GET /api/visualization (200)
    response_vis_200 = client.get("/api/visualization")
    assert response_vis_200.status_code == 200
    payload_vis_200 = response_vis_200.json()

    assert payload_vis_200["publication"] is not None
    publication_id = payload_vis_200["publication"]["publication_id"]
    revision_id = payload_vis_200["publication"]["revision_id"]
    assert publication_id
    assert revision_id
    assert (publication_id, revision_id) == (binding.publication_id, binding.revision_id)

    governed_edges = [
        edge
        for edge in payload_vis_200["edges"]
        if edge.get("governance_status") == "governed" and edge.get("source") == "AAPL_BOND_2030"
    ]
    assert len(governed_edges) == 1
    governed_edge = governed_edges[0]
    assert governed_edge["target"] == "AAPL"
    assert governed_edge["relationship_type"] == "corporate_link"
    assert governed_edge["strength"] == 0.8
    assert isinstance(governed_edge["strength"], float)
    assert governed_edge["assertion_id"] == "as-wire-1"
    projection_edge_id = governed_edge["projection_edge_id"]
    expected_edge_id = f"published:{publication_id}:edge:{projection_edge_id}:canonical"
    assert governed_edge["edge_id"] == expected_edge_id

    # 6. Capture GET /api/publications/{publication_id}/edges/{projection_edge_id}/explanation (200)
    explanation_url = f"/api/publications/{publication_id}/edges/{projection_edge_id}/explanation"
    response_exp_200 = client.get(explanation_url)
    assert response_exp_200.status_code == 200
    payload_exp_200 = response_exp_200.json()

    assert payload_exp_200["publication"]["publication_id"] == publication_id
    assert payload_exp_200["publication"]["revision_id"] == revision_id
    assert payload_exp_200["edge"]["projection_edge_id"] == projection_edge_id
    assert payload_exp_200["edge"]["source"] == "AAPL_BOND_2030"
    assert payload_exp_200["edge"]["target"] == "AAPL"
    assert payload_exp_200["edge"]["relationship_type"] == "corporate_link"
    assert payload_exp_200["edge"]["strength"] == "0.8"
    assert isinstance(payload_exp_200["edge"]["strength"], str)
    assert payload_exp_200["edge"]["assertion_id"] == "as-wire-1"

    explanation = payload_exp_200["assertion"]["explanation"]
    assert explanation["assertion_id"] == "as-wire-1"
    assert explanation["predicate_id"] == PREDICATE_ID
    assert explanation["proposition"] == "Apple Inc. is the issuer of AAPL_BOND_2030"
    assert explanation["confidence_bp"] == 9500
    assert len(explanation["evidence"]) == 1
    evidence_entry = explanation["evidence"][0]
    assert evidence_entry["evidence_id"] == "evd-wire-1"
    assert evidence_entry["polarity"] == "supporting"
    assert evidence_entry["source_ref"] == "sec://edgar/aapl-bond-prospectus"

    history = payload_exp_200["assertion"]["history"]
    assert history["assertion_id"] == "as-wire-1"
    assert len(history["events"]) >= 2
    assert history["events"][-1]["to_state"] == "Accepted"

    # Compare stable contract fields to the same captured payloads consumed by Jest.
    fixtures_dir = Path(__file__).resolve().parents[2] / "frontend/__tests__/fixtures/wire-contract"
    fixture_vis = json.loads((fixtures_dir / "visualization_200.json").read_text(encoding="utf-8"))
    fixture_exp = json.loads((fixtures_dir / "explanation_200.json").read_text(encoding="utf-8"))
    fixture_503 = json.loads((fixtures_dir / "visualization_503.json").read_text(encoding="utf-8"))
    fixture_edges = [edge for edge in fixture_vis["edges"] if edge.get("assertion_id") == "as-wire-1"]
    assert len(fixture_edges) == 1
    fixture_edge = fixture_edges[0]
    stable_edge_fields = ("source", "target", "relationship_type", "strength", "assertion_id", "governance_status")
    assert {key: governed_edge[key] for key in stable_edge_fields} == {
        key: fixture_edge[key] for key in stable_edge_fields
    }
    stable_explanation_fields = ("source", "target", "relationship_type", "strength", "assertion_id")
    assert {key: payload_exp_200["edge"][key] for key in stable_explanation_fields} == {
        key: fixture_exp["edge"][key] for key in stable_explanation_fields
    }
    assertion_fields = (
        "assertion_id",
        "predicate_id",
        "proposition",
        "confidence_bp",
        "confidence_method",
        "confidence_status",
        "confidence_type",
    )
    fixture_explanation = fixture_exp["assertion"]["explanation"]
    assert {key: explanation[key] for key in assertion_fields} == {
        key: fixture_explanation[key] for key in assertion_fields
    }
    evidence_fields = ("evidence_id", "polarity", "source_ref", "content_sha256")
    assert {key: evidence_entry[key] for key in evidence_fields} == {
        key: fixture_explanation["evidence"][0][key] for key in evidence_fields
    }
    assert payload_503 == fixture_503


def test_published_edge_explanation_fails_closed_for_unknown_or_invalid_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reset_wire_runtime,
    request: pytest.FixtureRequest,
) -> None:
    """C6: unknown/unqualified published-edge explanations fail closed with uniform 404 and strict optional auth."""
    db_file = tmp_path / "wire_contract_interim_c4.db"
    db_url = f"sqlite:///{db_file}"

    engine = create_engine_from_url(db_url)
    request.addfinalizer(engine.dispose)
    configure_sqlite_engine(engine)
    init_db(engine)
    _reset_runtime_state(monkeypatch, db_url)

    client = TestClient(app)
    request.addfinalizer(client.close)

    # 1. Anonymous request returns uniform 404 + no-store/Vary without probing graph state.
    anon = client.get(
        "/api/publications/pub-interim/edges/edge-interim/explanation",
        headers={"Origin": "http://localhost:3000"},
    )
    assert anon.status_code == 404
    assert anon.json() == {"detail": "unknown publication_id or projection_edge_id"}
    assert anon.headers.get("cache-control") == "no-store"
    vary_tokens = {tok.strip().lower() for tok in (anon.headers.get("vary") or "").split(",") if tok.strip()}
    assert {"authorization", "x-tenant-id", "origin"} <= vary_tokens

    # 2. Invalid Authorization header must NOT downgrade to anonymous 404.
    invalid = client.get(
        "/api/publications/pub-interim/edges/edge-interim/explanation",
        headers={"Authorization": "Bearer invalid-token", "Origin": "http://localhost:3000"},
    )
    assert invalid.status_code == 401
    assert invalid.headers.get("www-authenticate") == "Bearer"
    assert invalid.headers.get("cache-control") == "no-store"

    # 3. Syntactically valid X-Tenant-ID on anonymous request returns fixed 403.
    anon_tenant = client.get(
        "/api/publications/pub-interim/edges/edge-interim/explanation",
        headers={"X-Tenant-ID": "tenant-alpha"},
    )
    assert anon_tenant.status_code == 403
    assert anon_tenant.headers.get("cache-control") == "no-store"
