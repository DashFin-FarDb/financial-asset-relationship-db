"""Focused tests for protected governed assertion command APIs."""

from __future__ import annotations

import os
from dataclasses import dataclass

# Autouse fixtures are imported directly (rather than via `pytest_plugins`) so
# their autouse behavior stays scoped to this module instead of leaking into
# every test in the session (`pytest_plugins` registers fixtures
# session-wide even when declared in a test module). The `client` fixture is
# redeclared locally instead of imported, since importing it would collide
# with the `client` parameter name used throughout this module's tests.
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from api.auth import User, create_access_token
from api.main import app
from api.routers import assertions as assertions_router
from src.config.settings import get_settings
from src.data.relationship_assertion_db_models import GRAC_TABLE_NAMES, RelationshipAssertionORM
from src.data.relationship_assertion_repository import RelationshipAssertionRepository
from src.data.resource_authority_db_models import RESOURCE_AUTHORITY_TABLE_NAMES, AssertionResourceAuthorityORM
from src.data.scoped_assertion_repository import ScopedAssertionRepository
from src.governance.relationship_assertion import AssertionProposal, AuthorityContext

from .api_assertion_test_support import (
    TENANT_ALPHA,
    TENANT_BETA,
    TENANT_GAMMA,
    _assert_error_response,
    _bind_synthetic_tenants,
    _decision_payload,
    _headers,
    _proposal_payload,
    _supersession_headers,
    _token,
    configure_graph_persistence,
    initialize_assertion_store,
    seed_users,
)

# `configure_graph_persistence`, `initialize_assertion_store`, and `seed_users` are
# pytest autouse fixtures used implicitly by every test in this module. Reference
# them here (rather than a per-import noqa comment) so the import stays a single,
# lint-stable block instead of flip-flopping between merged/split import styles.
_ = (configure_graph_persistence, initialize_assertion_store, seed_users)


@pytest.fixture
def client() -> TestClient:
    """Return a FastAPI test client."""
    return TestClient(app)


@dataclass(frozen=True)
class _DecisionAuthorizationCase:
    """One protected decision authorization expectation."""

    proposer: str
    actor: str
    to_state: str
    expected_status: int


@pytest.mark.unit
def test_assertion_proposal_requires_authentication(client: TestClient) -> None:
    """Proposal commands reject anonymous callers."""
    assertion_id = str(uuid4())
    response = client.post("/api/assertions", json=_proposal_payload(assertion_id))
    assert response.status_code == 401


@pytest.mark.unit
def test_proposal_propagates_correlation_id(client: TestClient) -> None:
    """Authenticated command responses preserve the request correlation identifier."""
    headers = _headers(_token("proposer_a"))
    headers["X-Correlation-ID"] = "corr-assertion-api"

    response = client.post(
        "/api/assertions",
        json=_proposal_payload(str(uuid4())),
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json()["event"]["correlation_id"] == "corr-assertion-api"


@pytest.mark.unit
def test_idempotent_reuse_and_foreign_reuse_rejection(client: TestClient) -> None:
    """Equivalent reuse is reported only for the proposer of record."""
    assertion_id = str(uuid4())
    owner_headers = _headers(_token("proposer_a"))
    payload = _proposal_payload(assertion_id)

    first = client.post("/api/assertions", json=payload, headers=owner_headers)
    assert first.status_code == 200
    assert first.json()["idempotent_reuse"] is False
    event_id = first.json()["event"]["event_id"]

    second = client.post("/api/assertions", json=payload, headers=owner_headers)
    assert second.status_code == 200
    assert second.json()["idempotent_reuse"] is True
    assert second.json()["event"]["event_id"] == event_id

    foreign = client.post("/api/assertions", json=payload, headers=_headers(_token("proposer_b")))
    assert foreign.status_code == 409


@pytest.mark.unit
@pytest.mark.parametrize(
    "case",
    [
        _DecisionAuthorizationCase("proposer_a", "proposer_a", "Accepted", 403),
        _DecisionAuthorizationCase("admin", "admin", "Accepted", 409),
        _DecisionAuthorizationCase("proposer_a", "proposer_b", "Withdrawn", 409),
    ],
    ids=["reviewer-boundary", "same-principal", "foreign-withdrawal"],
)
def test_decision_authorization_matrix(client: TestClient, case: _DecisionAuthorizationCase) -> None:
    """Decision routes enforce reviewer, actor-separation, and ownership rules."""
    assertion_id = str(uuid4())
    owner_headers = _headers(_token(case.proposer))
    create = client.post("/api/assertions", json=_proposal_payload(assertion_id), headers=owner_headers)
    assert create.status_code == 200

    decision = client.post(
        f"/api/assertions/{assertion_id}/decisions",
        json=_decision_payload(case.to_state, 1, "test decision"),
        headers=_headers(_token(case.actor)),
    )
    assert decision.status_code == case.expected_status


@pytest.mark.unit
def test_supersession_conflict_rolls_back_successor_write(client: TestClient) -> None:
    """A stale supersession conflict rolls back every successor write."""
    predecessor_id = str(uuid4())
    successor_id = str(uuid4())
    owner_headers = _headers(_token("proposer_a"))
    reviewer_token = _token("admin")
    reviewer_headers = _headers(reviewer_token)

    create = client.post("/api/assertions", json=_proposal_payload(predecessor_id), headers=owner_headers)
    assert create.status_code == 200
    accept = client.post(
        f"/api/assertions/{predecessor_id}/decisions",
        json=_decision_payload("Accepted", 1, "accept"),
        headers=reviewer_headers,
    )
    assert accept.status_code == 200

    supersede = client.post(
        f"/api/assertions/{predecessor_id}/supersessions",
        json={
            "expected_sequence": 1,
            "rationale": "supersede predecessor",
            "accept_rationale": "accept successor",
            "successor_proposal": _proposal_payload(successor_id),
        },
        headers=_supersession_headers(reviewer_token, _token("proposer_b")),
    )
    assert supersede.status_code == 409

    predecessor_history = client.get(f"/api/assertions/{predecessor_id}/history", headers=owner_headers)
    assert predecessor_history.status_code == 200
    assert [row["sequence"] for row in predecessor_history.json()["events"]] == [1, 2]

    successor_read = client.get(f"/api/assertions/{successor_id}", headers=owner_headers)
    assert successor_read.status_code == 404


@pytest.mark.unit
def test_self_supersession_maps_to_conflict(client: TestClient) -> None:
    """Self-supersession is a bounded 409 rather than an unhandled domain error."""
    assertion_id = str(uuid4())
    owner_headers = _headers(_token("proposer_a"))
    reviewer_token = _token("admin")
    reviewer_headers = _headers(reviewer_token)
    assert (
        client.post("/api/assertions", json=_proposal_payload(assertion_id), headers=owner_headers).status_code == 200
    )
    assert (
        client.post(
            f"/api/assertions/{assertion_id}/decisions",
            json=_decision_payload("Accepted", 1, "accept"),
            headers=reviewer_headers,
        ).status_code
        == 200
    )

    response = client.post(
        f"/api/assertions/{assertion_id}/supersessions",
        json={
            "expected_sequence": 2,
            "rationale": "invalid self-supersession",
            "accept_rationale": "accept successor",
            "successor_proposal": _proposal_payload(assertion_id),
        },
        headers=_supersession_headers(reviewer_token, _token("proposer_b")),
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "self-supersession is forbidden"


@pytest.mark.unit
def test_unexpected_command_failure_is_sanitized(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unexpected repository failures become generic 500 responses."""

    def fail_proposal(*_args: object, **_kwargs: object) -> None:
        """Simulate an unexpected persistence failure containing private detail."""
        raise RuntimeError("private persistence detail")

    monkeypatch.setattr(ScopedAssertionRepository, "propose", fail_proposal)
    response = client.post(
        "/api/assertions",
        json=_proposal_payload(str(uuid4())),
        headers=_headers(_token("proposer_a")),
    )

    _assert_error_response(response, 500, "An internal error occurred. Please try again later.")


@pytest.mark.unit
def test_unknown_decision_and_supersession_return_uniform_forbidden(client: TestClient) -> None:
    """Commands targeting an absent predecessor return uniform generic HTTP 403 (Decision C3-1)."""
    assertion_id = str(uuid4())
    reviewer_token = _token("admin")
    reviewer_headers = _headers(reviewer_token)

    decision = client.post(
        f"/api/assertions/{assertion_id}/decisions",
        json=_decision_payload("Accepted", 1, "accept"),
        headers=reviewer_headers,
    )
    supersession = client.post(
        f"/api/assertions/{assertion_id}/supersessions",
        json={
            "expected_sequence": 1,
            "rationale": "supersede predecessor",
            "accept_rationale": "accept successor",
            "successor_proposal": _proposal_payload(str(uuid4())),
        },
        headers=_supersession_headers(reviewer_token, _token("proposer_b")),
    )

    _assert_error_response(decision, 403, "Access denied.")
    _assert_error_response(supersession, 403, "Access denied.")


@pytest.mark.unit
def test_supersession_requires_header_proposal_credential(client: TestClient) -> None:
    """Supersession rejects missing, malformed, and body-carried proposer credentials."""
    predecessor_id = str(uuid4())
    reviewer_token = _token("admin")
    proposer_token = _token("proposer_b")
    payload = {
        "expected_sequence": 1,
        "rationale": "supersede predecessor",
        "accept_rationale": "accept successor",
        "successor_proposal": _proposal_payload(str(uuid4())),
    }

    missing = client.post(
        f"/api/assertions/{predecessor_id}/supersessions",
        json=payload,
        headers=_headers(reviewer_token),
    )
    malformed_headers = _headers(reviewer_token)
    malformed_headers["X-Proposal-Authorization"] = proposer_token
    malformed = client.post(
        f"/api/assertions/{predecessor_id}/supersessions",
        json=payload,
        headers=malformed_headers,
    )
    legacy_payload = dict(payload)
    legacy_payload["proposal_bearer_token"] = proposer_token
    body_credential = client.post(
        f"/api/assertions/{predecessor_id}/supersessions",
        json=legacy_payload,
        headers=_supersession_headers(reviewer_token, proposer_token),
    )

    assert missing.status_code == 401
    assert malformed.status_code == 401
    assert missing.headers["WWW-Authenticate"] == "Bearer"
    assert malformed.headers["WWW-Authenticate"] == "Bearer"
    assert body_credential.status_code == 422


@pytest.mark.unit
def test_invalid_proposal_contract_returns_unprocessable_entity(client: TestClient) -> None:
    """Request validation rejects values outside the frozen confidence vocabulary."""
    payload = _proposal_payload(str(uuid4()))
    payload["confidence_status"] = "unsupported"

    response = client.post(
        "/api/assertions",
        json=payload,
        headers=_headers(_token("proposer_a")),
    )

    assert response.status_code == 422


@pytest.mark.unit
def test_assertion_store_does_not_fall_back_in_development(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Development keeps requiring an explicit durable graph database URL."""
    settings = SimpleNamespace(
        asset_graph_database_url=None,
        database_url=os.environ["DATABASE_URL"],
        env="development",
        vercel_env="development",
    )
    monkeypatch.setattr(assertions_router, "get_graph_lifecycle_settings", lambda: settings)

    response = client.get(f"/api/assertions/{uuid4()}", headers=_headers(_token("proposer_a")))

    _assert_error_response(response, 503, "Graph persistence database not configured")


@pytest.mark.unit
@pytest.mark.parametrize("deployment_env", ["preview", "staging"])
def test_assertion_store_uses_hosted_database_fallback(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    deployment_env: str,
) -> None:
    """Preview and staging use the supported durable application database fallback."""
    settings = SimpleNamespace(
        asset_graph_database_url=None,
        database_url=os.environ["DATABASE_URL"],
        env=deployment_env,
        vercel_env=deployment_env,
    )
    monkeypatch.setattr(assertions_router, "get_graph_lifecycle_settings", lambda: settings)

    response = client.get(f"/api/assertions/{uuid4()}", headers=_headers(_token("proposer_a")))

    assert response.status_code == 404


@pytest.mark.unit
def test_invalid_assertion_persistence_url_maps_to_service_unavailable(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed graph persistence configuration produces a bounded 503."""
    settings = SimpleNamespace(asset_graph_database_url="not a database url", database_url=None)
    monkeypatch.setattr(assertions_router, "get_graph_lifecycle_settings", lambda: settings)

    response = client.get(f"/api/assertions/{uuid4()}", headers=_headers(_token("proposer_a")))

    _assert_error_response(response, 503, "Graph persistence database is misconfigured")


@pytest.mark.unit
def test_decision_operator_audit_receives_request(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reviewer authorization receives request metadata for security auditing."""
    assertion_id = str(uuid4())
    assert (
        client.post(
            "/api/assertions",
            json=_proposal_payload(assertion_id),
            headers=_headers(_token("proposer_a")),
        ).status_code
        == 200
    )
    audited_paths: list[str] = []

    def allow_operator(*, current_user: User, settings: object, request: Request) -> User:
        """Capture the request supplied to the operator authorization boundary."""
        audited_paths.append(request.url.path)
        return current_user

    monkeypatch.setattr(assertions_router, "get_current_rebuild_operator_user", allow_operator)
    response = client.post(
        f"/api/assertions/{assertion_id}/decisions",
        json=_decision_payload("Accepted", 1, "accept"),
        headers=_headers(_token("admin")),
    )

    assert response.status_code == 200
    assert audited_paths == [f"/api/assertions/{assertion_id}/decisions"]


@pytest.mark.unit
def test_get_published_edge_explanation_success(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exact publication-owned edge returns 200 with the correct envelope and bitemporal bounds."""
    from datetime import datetime, timezone

    from src.data.relationship_assertion_repository import PersistedProjectionRevision, PublishedProjectionRevision
    from src.governance.relationship_assertion import Assertion, AssertionAsOf, AssertionEvent
    from src.logic.relationship_projection import GovernedScope, ProjectionEdge, ProjectionRevision

    now = datetime.now(tz=timezone.utc)

    edge = ProjectionEdge(
        source_id="BOND",
        target_id="ISSUER",
        edge_type="corporate_link",
        strength="0.9",
        direction="canonical",
        assertion_id="assertion-test",
    )
    revision = ProjectionRevision(
        purpose="financial_graph_current_view",
        effective_at=now,
        known_at=now,
        contract_version="contract.v1",
        projector_version="projector.v1",
        edge_set_hash="0" * 64,
        projection_hash="1" * 64,
        edges=(edge,),
        governed_scopes=(
            GovernedScope(purpose="financial_graph_current_view", predicate_id="financial.bond.issuer_reference@1"),
        ),
    )
    persisted = PersistedProjectionRevision(
        revision_id="revision-test",
        created_at=now,
        revision=revision,
        edge_ids=("projection-edge-test",),
    )
    published = PublishedProjectionRevision(
        persisted=persisted,
        publication_id="pub-test",
        rebuild_job_id="job-test",
        execution_id="exec-test",
        published_at=now,
    )

    get_as_of_calls = 0
    assertion_obj = Assertion(
        assertion_id="assertion-test",
        predicate_id="financial.bond.issuer_reference@1",
        subject_id="BOND",
        object_id="ISSUER",
        method_id="bond.issuer_id.resolution@1",
        proposition="test",
        confidence_status="assessed",
        confidence_bp=100,
        confidence_type="type",
        confidence_method="method",
        effective_from=now,
        effective_to=None,
        recorded_at=now,
    )
    event_obj = AssertionEvent(
        event_id="event-test",
        assertion_id="assertion-test",
        sequence=1,
        from_state=None,
        to_state="Accepted",
        authority="acceptor",
        actor_id="admin",
        rationale="test",
        policy_version="contract.v1",
        recorded_at=now,
    )
    as_of = AssertionAsOf(
        assertion=assertion_obj,
        state="Accepted",
        events=(event_obj,),
        evidence_links=(),
        known_at=now,
        effective_at=now,
    )

    from src.data.relationship_assertion_repository import (
        AuthorizedAssertionRead,
        QualifiedPublishedEdgeExplanation,
    )
    from src.data.scoped_assertion_repository import ScopedSharedPublicationRepository

    def mock_get_qualified_explanation(
        _cls: object,
        _session: object,
        pub_id: str,
        edge_id: str,
    ) -> QualifiedPublishedEdgeExplanation | None:
        """Return a qualified shared published edge explanation for the test publication and edge ID."""
        nonlocal get_as_of_calls
        if pub_id == "pub-test" and edge_id == "projection-edge-test":
            get_as_of_calls += 1
            assert as_of.known_at == now
            assert as_of.effective_at == now
            return QualifiedPublishedEdgeExplanation(
                published=published,
                edge=edge,
                projection_edge_id=edge_id,
                authorized_assertion=AuthorizedAssertionRead(
                    as_of=as_of,
                    evidence_by_id={},
                    resource_class="shared",
                    owner_tenant_id=None,
                ),
            )
        return None

    monkeypatch.setattr(
        ScopedSharedPublicationRepository,
        "get_qualified_shared_published_edge_explanation",
        classmethod(mock_get_qualified_explanation),
    )
    response = client.get("/api/publications/pub-test/edges/projection-edge-test/explanation")
    assert response.status_code == 200
    data = response.json()
    assert data["publication"]["publication_id"] == "pub-test"
    assert data["edge"]["projection_edge_id"] == "projection-edge-test"
    assert data["assertion"]["explanation"]["assertion_id"] == "assertion-test"
    assert get_as_of_calls == 1


@pytest.mark.unit
def test_get_published_edge_explanation_unknown_publication_returns_404(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown publication returns bounded 404."""
    from src.data.scoped_assertion_repository import ScopedSharedPublicationRepository

    monkeypatch.setattr(
        ScopedSharedPublicationRepository,
        "get_qualified_shared_published_edge_explanation",
        classmethod(lambda _cls, _session, pub_id, edge_id: None),
    )
    response = client.get("/api/publications/unknown-pub/edges/edge-1/explanation")
    assert response.status_code == 404
    assert response.json()["detail"] == "unknown publication_id or projection_edge_id"


@pytest.mark.unit
def test_get_published_edge_explanation_wrong_edge_returns_404(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Edge belonging to another publication returns indistinguishable 404."""
    from src.data.scoped_assertion_repository import ScopedSharedPublicationRepository

    monkeypatch.setattr(
        ScopedSharedPublicationRepository,
        "get_qualified_shared_published_edge_explanation",
        classmethod(lambda _cls, _session, pub_id, edge_id: None),
    )

    response = client.get("/api/publications/pub-test/edges/wrong-edge-id/explanation")
    assert response.status_code == 404
    assert response.json()["detail"] == "unknown publication_id or projection_edge_id"


@pytest.mark.unit
def test_get_published_edge_explanation_strict_zip_mismatch_returns_503(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Strict-zip mismatch (edge_ids and revision.edges mismatch) on an authorized publication returns 503."""
    from datetime import datetime, timezone

    from src.data.relationship_assertion_repository import (
        AuthorizedAssertionRead,
        PersistedProjectionRevision,
        PublishedProjectionRevision,
        QualifiedPublishedEdgeExplanation,
    )
    from src.data.scoped_assertion_repository import ScopedSharedPublicationRepository
    from src.governance.relationship_assertion import Assertion, AssertionAsOf, AssertionEvent
    from src.logic.relationship_projection import ProjectionEdge, ProjectionRevision

    now = datetime.now(tz=timezone.utc)
    edge = ProjectionEdge(
        source_id="BOND",
        target_id="ISSUER",
        edge_type="corporate_link",
        strength="0.9",
        direction="canonical",
        assertion_id="assertion-test",
    )
    revision = ProjectionRevision(
        purpose="financial_graph_current_view",
        effective_at=now,
        known_at=now,
        contract_version="contract.v1",
        projector_version="projector.v1",
        edge_set_hash="0" * 64,
        projection_hash="1" * 64,
        edges=(edge,),
        governed_scopes=(),
    )
    # Mismatch: edge_ids has length 2, edges has length 1
    persisted = PersistedProjectionRevision(
        revision_id="revision-test",
        created_at=now,
        revision=revision,
        edge_ids=("projection-edge-test", "another-edge-id"),
    )
    published = PublishedProjectionRevision(
        persisted=persisted,
        publication_id="pub-test",
        rebuild_job_id="job-test",
        execution_id="exec-test",
        published_at=now,
    )
    as_of = AssertionAsOf(
        assertion=Assertion(
            assertion_id="assertion-test",
            predicate_id="financial.bond.issuer_reference@1",
            subject_id="BOND",
            object_id="ISSUER",
            method_id="bond.issuer_id.resolution@1",
            proposition="test",
            confidence_status="assessed",
            confidence_bp=100,
            confidence_type="type",
            confidence_method="method",
            effective_from=now,
            effective_to=None,
            recorded_at=now,
        ),
        state="Accepted",
        events=(
            AssertionEvent(
                event_id="event-test",
                assertion_id="assertion-test",
                sequence=1,
                from_state=None,
                to_state="Accepted",
                authority="acceptor",
                actor_id="admin",
                rationale="test",
                policy_version="contract.v1",
                recorded_at=now,
            ),
        ),
        evidence_links=(),
        known_at=now,
        effective_at=now,
    )
    authorized_result = QualifiedPublishedEdgeExplanation(
        published=published,
        edge=edge,
        projection_edge_id="projection-edge-test",
        authorized_assertion=AuthorizedAssertionRead(
            as_of=as_of,
            evidence_by_id={},
            resource_class="shared",
            owner_tenant_id=None,
        ),
    )
    monkeypatch.setattr(
        ScopedSharedPublicationRepository,
        "get_qualified_shared_published_edge_explanation",
        classmethod(lambda _cls, _session, pub_id, edge_id: authorized_result),
    )

    response = client.get("/api/publications/pub-test/edges/projection-edge-test/explanation")
    assert response.status_code == 503
    assert response.json()["detail"] == "Graph publication metadata is inconsistent"


def _ten_table_api_snapshot() -> dict[str, list[tuple[object, ...]]]:
    """Read complete rows across all 7 GRAC tables, asset_relationships, and both C2 registries."""
    from sqlalchemy import select

    metadata = RelationshipAssertionORM.metadata
    tables = (*GRAC_TABLE_NAMES, "asset_relationships", *RESOURCE_AUTHORITY_TABLE_NAMES)
    with assertions_router._assertion_repository_session() as session:
        return {
            name: [
                tuple(row)
                for row in session.execute(
                    select(metadata.tables[name]).order_by(*metadata.tables[name].primary_key.columns)
                ).all()
            ]
            for name in tables
        }


@pytest.mark.unit
def test_unresolved_raw_assertion_fails_closed_with_uniform_403_and_unchanged_ten_tables(
    client: TestClient,
) -> None:
    """An unbound legacy GRAC row (no registry binding) fails closed with generic 403 and zero state mutation."""
    from datetime import datetime, timezone

    unresolved_id = str(uuid4())
    with assertions_router._assertion_repository_session() as session:
        RelationshipAssertionRepository(session).propose(
            AssertionProposal(
                assertion_id=unresolved_id,
                predicate_id="financial.bond.issuer_reference@1",
                subject_id="AAPL_BOND_2030",
                object_id="AAPL",
                method_id="bond.issuer_id.resolution@1",
                proposition="Unbound historical assertion",
                effective_from=datetime.now(tz=timezone.utc),
            ),
            AuthorityContext(actor_id="legacy_actor", roles=frozenset({"proposer"}), policy_version="grac.v1"),
        )
        session.commit()

    before = _ten_table_api_snapshot()
    decide = client.post(
        f"/api/assertions/{unresolved_id}/decisions",
        json=_decision_payload("Accepted", 1, "Attempt mutate unbound"),
        headers=_headers(_token("admin")),
    )
    supersede = client.post(
        f"/api/assertions/{unresolved_id}/supersessions",
        json={
            "expected_sequence": 1,
            "rationale": "Attempt supersede unbound",
            "accept_rationale": "Attempt accept",
            "successor_proposal": _proposal_payload(str(uuid4())),
        },
        headers=_supersession_headers(_token("admin"), _token("proposer_b")),
    )
    repropose = client.post(
        "/api/assertions",
        json=_proposal_payload(unresolved_id),
        headers=_headers(_token("proposer_a")),
    )
    after = _ten_table_api_snapshot()

    _assert_error_response(decide, 403, "Access denied.")
    _assert_error_response(supersede, 403, "Access denied.")
    _assert_error_response(repropose, 403, "Access denied.")
    assert after == before


@pytest.mark.unit
def test_command_binding_rejects_missing_stale_duplicate_reserved_and_incomplete_tokens(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Commands fail closed on missing/stale/duplicate/reserved bindings and non-expiring/jti-less tokens."""
    import jwt

    from api.auth import ALGORITHM, SECRET_KEY

    payload = _proposal_payload(str(uuid4()))

    # 1. Missing exp or jti claim rejected with 401.
    no_exp = jwt.encode({"sub": "proposer_a", "tenant_id": "tenant-test", "jti": "j1"}, SECRET_KEY, algorithm=ALGORITHM)
    no_jti = jwt.encode(
        {"sub": "proposer_a", "tenant_id": "tenant-test", "exp": 4102444800},
        SECRET_KEY,
        algorithm=ALGORITHM,
    )
    assert client.post("/api/assertions", json=payload, headers=_headers(no_exp)).status_code == 401
    assert client.post("/api/assertions", json=payload, headers=_headers(no_jti)).status_code == 401

    # 2. Reserved literal "default" tenant fails closed with 403 even if placed in TENANT_USER_BINDINGS.
    monkeypatch.setenv("TENANT_USER_BINDINGS", "proposer_a:default")
    default_tok = create_access_token({"sub": "proposer_a", "tenant_id": "default"})
    assert client.post("/api/assertions", json=payload, headers=_headers(default_tok)).status_code == 403

    # 3. Duplicate/ambiguous server bindings fail closed with 403.
    monkeypatch.setenv("TENANT_USER_BINDINGS", "proposer_a:tenant-alpha,proposer_a:tenant-beta")
    alpha_tok = create_access_token({"sub": "proposer_a", "tenant_id": "tenant-alpha"})
    assert client.post("/api/assertions", json=payload, headers=_headers(alpha_tok)).status_code == 403

    # 4. Stale JWT claim mismatching current server binding fails closed with 403.
    monkeypatch.setenv("TENANT_USER_BINDINGS", "proposer_a:tenant-beta")
    assert client.post("/api/assertions", json=payload, headers=_headers(alpha_tok)).status_code == 403


@pytest.mark.unit
def test_platform_shared_commands_and_dual_principal_supersession_across_tenants(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Shared commands require PLATFORM_GOVERNANCE_USERNAMES + explicit intent + RBAC + no X-Tenant-ID."""
    monkeypatch.setenv("REBUILD_OPERATOR_USERNAMES", "admin")
    monkeypatch.setenv("ANALYST_USERNAMES", "proposer_a")
    monkeypatch.setenv("STRICT_ASSERTION_PROPOSER_RBAC", "true")
    monkeypatch.delenv("PLATFORM_GOVERNANCE_USERNAMES", raising=False)
    get_settings.cache_clear()

    proposer_a_tok = _token("proposer_a", tenant_id=TENANT_ALPHA)
    admin_tok = _token("admin", tenant_id=TENANT_BETA)
    proposer_b_tok = _token("proposer_b", tenant_id=TENANT_GAMMA)

    pred_id = str(uuid4())
    succ_id = str(uuid4())
    shared_proposal = {**_proposal_payload(pred_id), "resource_class": "shared"}

    with _bind_synthetic_tenants(
        tmp_path,
        {"proposer_a": TENANT_ALPHA, "admin": TENANT_BETA, "proposer_b": TENANT_GAMMA},
        name="t1_shared_cmd",
    ):
        # Without PLATFORM_GOVERNANCE_USERNAMES, even admin/analyst fails closed on shared intent.
        assert client.post("/api/assertions", json=shared_proposal, headers=_headers(proposer_a_tok)).status_code == 403
        assert client.post("/api/assertions", json=shared_proposal, headers=_headers(admin_tok)).status_code == 403

        # Enable separate platform governance for proposer_a (tenant-alpha) and admin (tenant-beta).
        monkeypatch.setenv("PLATFORM_GOVERNANCE_USERNAMES", "proposer_a,admin")
        get_settings.cache_clear()

        # X-Tenant-ID header is forbidden on shared commands.
        with_tenant_hdr = {**_headers(proposer_a_tok), "X-Tenant-ID": TENANT_ALPHA}
        assert client.post("/api/assertions", json=shared_proposal, headers=with_tenant_hdr).status_code == 403

        # Valid shared proposal commits with ("shared", None) and per-command provenance UUID (ignoring client corr header).
        created = client.post(
            "/api/assertions",
            json=shared_proposal,
            headers={**_headers(proposer_a_tok), "X-Correlation-ID": "untrusted-client-header"},
        )
        assert created.status_code == 200
        with assertions_router._assertion_repository_session() as session:
            binding = session.get(AssertionResourceAuthorityORM, pred_id)
            assert binding is not None
            assert (binding.resource_class, binding.owner_tenant_id, binding.classified_by) == (
                "shared",
                None,
                "proposer_a",
            )
            assert binding.classification_source.startswith("api:assertions:propose:")
            assert "untrusted-client-header" not in binding.classification_source

        # Shared acceptance by admin (enrolled in tenant-beta, also in PLATFORM_GOVERNANCE_USERNAMES).
        accepted = client.post(
            f"/api/assertions/{pred_id}/decisions",
            json={**_decision_payload("Accepted", 1, "Platform accept"), "resource_class": "shared"},
            headers=_headers(admin_tok),
        )
        assert accepted.status_code == 200

        # Nested successor_proposal.resource_class is explicitly forbidden (422).
        nested_class_payload = {
            "expected_sequence": 2,
            "rationale": "Nested class rejected",
            "accept_rationale": "Accept",
            "resource_class": "shared",
            "successor_proposal": {**_proposal_payload(succ_id), "resource_class": "tenant_private"},
        }
        assert (
            client.post(
                f"/api/assertions/{pred_id}/supersessions",
                json=nested_class_payload,
                headers=_supersession_headers(admin_tok, proposer_a_tok),
            ).status_code
            == 422
        )

        # Secondary proposer RBAC enforced independently: grant proposer_b platform governance so only proposer RBAC denies.
        monkeypatch.setenv("PLATFORM_GOVERNANCE_USERNAMES", "proposer_a,admin,proposer_b")
        get_settings.cache_clear()
        valid_shared_supersede = {
            "expected_sequence": 2,
            "rationale": "Platform supersede",
            "accept_rationale": "Platform accept successor",
            "resource_class": "shared",
            "successor_proposal": _proposal_payload(succ_id),
        }
        assert (
            client.post(
                f"/api/assertions/{pred_id}/supersessions",
                json=valid_shared_supersede,
                headers=_supersession_headers(admin_tok, proposer_b_tok),
            ).status_code
            == 403
        )

        # Dual-principal shared supersession succeeds across unrelated tenant enrollments (alpha + beta) and inherits shared!
        superseded = client.post(
            f"/api/assertions/{pred_id}/supersessions",
            json=valid_shared_supersede,
            headers=_supersession_headers(admin_tok, proposer_a_tok),
        )
        assert superseded.status_code == 200
        assert superseded.json()["state"] == "Superseded"
        with assertions_router._assertion_repository_session() as session:
            succ_binding = session.get(AssertionResourceAuthorityORM, succ_id)
            assert succ_binding is not None
            assert (succ_binding.resource_class, succ_binding.owner_tenant_id, succ_binding.classified_by) == (
                "shared",
                None,
                "proposer_a",
            )
            assert succ_binding.classification_source.startswith("api:assertions:supersede:")
    get_settings.cache_clear()


@pytest.mark.unit
def test_command_rejects_duplicate_headers_revoked_tokens_and_disabled_users(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Duplicate auth/tenant headers (400), revoked tokens (401), and disabled users fail closed."""
    from datetime import datetime, timezone

    import jwt

    from api import auth as api_auth

    proposer_tok = _token("proposer_a")
    admin_tok = _token("admin")
    payload = _proposal_payload(str(uuid4()))

    # 1. Duplicate Authorization, X-Tenant-ID, and X-Proposal-Authorization headers -> 400.
    dup_auth = client.post(
        "/api/assertions",
        json=payload,
        headers=[("Authorization", f"Bearer {proposer_tok}"), ("Authorization", f"Bearer {proposer_tok}")],
    )
    assert dup_auth.status_code == 400

    dup_tenant = client.post(
        "/api/assertions",
        json=payload,
        headers=[
            ("Authorization", f"Bearer {proposer_tok}"),
            ("X-Tenant-ID", "tenant-test"),
            ("X-Tenant-ID", "tenant-test"),
        ],
    )
    assert dup_tenant.status_code == 400

    dup_prop = client.post(
        f"/api/assertions/{uuid4()}/supersessions",
        json={
            "expected_sequence": 1,
            "rationale": "dup header",
            "accept_rationale": "dup header",
            "successor_proposal": _proposal_payload(str(uuid4())),
        },
        headers=[
            ("Authorization", f"Bearer {admin_tok}"),
            ("X-Proposal-Authorization", f"Bearer {proposer_tok}"),
            ("X-Proposal-Authorization", f"Bearer {proposer_tok}"),
        ],
    )
    assert dup_prop.status_code == 400

    # 2. Revoked token rejected with 401 on both primary and secondary command credentials.
    revoked_tok = _token("proposer_a")
    claims = jwt.decode(revoked_tok, api_auth.SECRET_KEY, algorithms=[api_auth.ALGORITHM])
    api_auth.revoke_token(claims["jti"], expires_at=datetime.fromtimestamp(claims["exp"], tz=timezone.utc))
    assert client.post("/api/assertions", json=payload, headers=_headers(revoked_tok)).status_code == 401
    assert (
        client.post(
            f"/api/assertions/{uuid4()}/supersessions",
            json={
                "expected_sequence": 1,
                "rationale": "revoked secondary",
                "accept_rationale": "revoked secondary",
                "successor_proposal": _proposal_payload(str(uuid4())),
            },
            headers=_supersession_headers(admin_tok, revoked_tok),
        ).status_code
        == 401
    )

    # 3. Disabled user fails closed on both primary (400) and secondary (401) credentials.
    monkeypatch.setenv("TENANT_USER_BINDINGS", "proposer_a:tenant-test,admin:tenant-test,proposer_b:tenant-test")
    disabled_tok = _token("proposer_b")
    user_repo = api_auth.UserRepository()
    user_repo.create_or_update_user(
        username="proposer_b",
        hashed_password=api_auth.get_password_hash("proposer_b-pw"),
        user_profile={"is_disabled": True},
    )
    try:
        assert client.post("/api/assertions", json=payload, headers=_headers(disabled_tok)).status_code == 400
        assert (
            client.post(
                f"/api/assertions/{uuid4()}/supersessions",
                json={
                    "expected_sequence": 1,
                    "rationale": "disabled secondary",
                    "accept_rationale": "disabled secondary",
                    "successor_proposal": _proposal_payload(str(uuid4())),
                },
                headers=_supersession_headers(admin_tok, disabled_tok),
            ).status_code
            == 401
        )
    finally:
        user_repo.create_or_update_user(
            username="proposer_b",
            hashed_password=api_auth.get_password_hash("proposer_b-pw"),
            user_profile={"is_disabled": False},
        )

    # 4. Whitespace-padded stored username fails closed with bounded 403 (never HTTP 500) and is cleaned up.
    from api.database import execute

    padded_slug = f"padded_user_{uuid4().hex[:8]}"
    padded_name = f" {padded_slug} "
    user_repo.create_or_update_user(
        username=padded_name,
        hashed_password=api_auth.get_password_hash("padded-pw"),
        user_profile={"is_disabled": False},
    )
    try:
        monkeypatch.setenv("TENANT_USER_BINDINGS", f"{padded_slug}:tenant-test")
        padded_tok = _token(padded_name)
        assert client.post("/api/assertions", json=payload, headers=_headers(padded_tok)).status_code == 403
    finally:
        execute("DELETE FROM user_credentials WHERE username = ?", (padded_name,))

    # 5. Non-ASCII Kelvin-sign tenant claim or server binding rejected before casefolding.
    kelvin_tok = _token("proposer_a", tenant_id="\u212aey-tenant")
    monkeypatch.setenv("TENANT_USER_BINDINGS", "proposer_a:key-tenant")
    assert client.post("/api/assertions", json=payload, headers=_headers(kelvin_tok)).status_code == 401
    valid_key_tok = _token("proposer_a", tenant_id="key-tenant")
    monkeypatch.setenv("TENANT_USER_BINDINGS", "proposer_a:\u212aey-tenant")
    assert client.post("/api/assertions", json=payload, headers=_headers(valid_key_tok)).status_code == 403


@pytest.mark.unit
def test_command_openapi_security_and_required_secondary_header_contract(client: TestClient) -> None:
    """OpenAPI declares primary OAuth2 bearer on all commands and required X-Proposal-Authorization on supersession."""
    schema = client.get("/openapi.json").json()
    schemes = schema["components"]["securitySchemes"]
    assert "OAuth2PasswordBearer" in schemes
    assert schemes["OAuth2PasswordBearer"]["type"] == "oauth2"

    for path in (
        "/api/assertions",
        "/api/assertions/{assertion_id}/decisions",
        "/api/assertions/{assertion_id}/supersessions",
    ):
        post_op = schema["paths"][path]["post"]
        assert post_op.get("security") == [{"OAuth2PasswordBearer": []}]

    supersede_params = schema["paths"]["/api/assertions/{assertion_id}/supersessions"]["post"].get("parameters", [])
    prop_headers = [
        param
        for param in supersede_params
        if param.get("in") == "header" and param.get("name") == "X-Proposal-Authorization"
    ]
    assert len(prop_headers) == 1
    assert prop_headers[0]["required"] is True

    # Missing primary or secondary header still returns exact runtime 401 (never 422).
    missing_primary = client.post("/api/assertions", json=_proposal_payload(str(uuid4())))
    _assert_error_response(missing_primary, 401, "Not authenticated")
    missing_secondary = client.post(
        f"/api/assertions/{uuid4()}/supersessions",
        json={
            "expected_sequence": 1,
            "rationale": "missing secondary",
            "accept_rationale": "missing secondary",
            "successor_proposal": _proposal_payload(str(uuid4())),
        },
        headers=_headers(_token("admin")),
    )
    _assert_error_response(missing_secondary, 401, "Could not validate proposal credentials")
