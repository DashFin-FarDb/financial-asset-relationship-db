# ruff: noqa: S101
"""Qualification tests for Audit Objective 3: supersession proposer RBAC enforcement."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from api import auth as api_auth
from api.auth import UserRepository, create_access_token, get_password_hash
from api.database import execute
from api.main import app
from api.metrics import AUTH_ACCESS_DENIED_TOTAL
from api.routers.assertions import _assertion_repository_session
from src.config.settings import get_settings
from src.data.relationship_assertion_db_models import GRAC_TABLE_NAMES, RelationshipAssertionORM
from src.data.resource_authority import bind_tenant_identity_authority
from src.data.resource_authority_db_models import (
    RESOURCE_AUTHORITY_TABLE_NAMES,
    AssertionResourceAuthorityORM,
)
from src.data.tenant_identity_authority import insert_transition
from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness
from tests.unit.api_assertion_test_support import (
    _decision_payload,
    _headers,
    _proposal_payload,
    _supersession_headers,
    configure_graph_persistence,
    initialize_assertion_store,
    seed_users,
)

_ = (configure_graph_persistence, initialize_assertion_store, seed_users)

TENANT_ALPHA = "tid_" + "1" * 32
TENANT_BETA = "tid_" + "2" * 32


@pytest.fixture
def client() -> TestClient:
    """Return a FastAPI test client."""
    return TestClient(app)


def _tenant_token(username: str, tenant_id: str) -> str:
    """Create a JWT bearer token bound to a specific canonical tenant_id."""
    return create_access_token({"sub": username, "tenant_id": tenant_id})


def _ten_table_snapshot() -> dict[str, list[tuple[object, ...]]]:
    """Capture all rows across the 7 GRAC tables, asset_relationships, and both authority registries."""
    metadata = RelationshipAssertionORM.metadata
    tables = (*GRAC_TABLE_NAMES, "asset_relationships", *RESOURCE_AUTHORITY_TABLE_NAMES)
    with _assertion_repository_session() as session:
        return {
            name: [
                tuple(row)
                for row in session.execute(
                    select(metadata.tables[name]).order_by(*metadata.tables[name].primary_key.columns)
                ).all()
            ]
            for name in tables
        }


def _create_accepted_assertion(
    client: TestClient,
    *,
    proposer_token: str,
    reviewer_token: str,
    tenant_id: str | None = TENANT_ALPHA,
    resource_class: str = "tenant_private",
) -> str:
    """Create and accept a predecessor assertion ready for supersession."""
    assertion_id = str(uuid4())
    proposal_body: dict[str, object] = {**_proposal_payload(assertion_id), "resource_class": resource_class}
    decision_body: dict[str, object] = {
        **_decision_payload("Accepted", 1, "Accept predecessor"),
        "resource_class": resource_class,
    }
    proposer_headers = _headers(proposer_token)
    reviewer_headers = _headers(reviewer_token)
    if resource_class == "tenant_private" and tenant_id is not None:
        proposer_headers["X-Tenant-ID"] = tenant_id
        reviewer_headers["X-Tenant-ID"] = tenant_id

    created = client.post("/api/assertions", json=proposal_body, headers=proposer_headers)
    assert created.status_code == 200, f"Predecessor creation failed: {created.status_code} {created.text}"
    accepted = client.post(
        f"/api/assertions/{assertion_id}/decisions",
        json=decision_body,
        headers=reviewer_headers,
    )
    assert accepted.status_code == 200, f"Predecessor acceptance failed: {accepted.status_code} {accepted.text}"
    return assertion_id


@pytest.fixture(autouse=True)
def _t1_supersession_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Bind T1 custody harness with distinct admin, operator, analyst, viewer, and foreign principals."""
    harness = T1CustodyHarness(tmp_path / "t1_supersession_rbac")
    with harness.engine.begin() as db:
        insert_transition(db, "tenant_identity_registry", {"tenant_id": TENANT_ALPHA, "registration_ref": "alpha"})
        insert_transition(db, "tenant_identity_registry", {"tenant_id": TENANT_BETA, "registration_ref": "beta"})

    extra_users = ("viewer_alpha", "operator_alpha")
    user_repo = UserRepository()
    for username in extra_users:
        user_repo.create_or_update_user(
            username=username,
            hashed_password=get_password_hash(f"{username}-pw"),
            user_profile={"is_disabled": False},
        )

    _, p_admin = harness.register_human("admin")
    _, p_proposer_a = harness.register_human("proposer_a")
    _, p_viewer_alpha = harness.register_human("viewer_alpha")
    _, p_operator_alpha = harness.register_human("operator_alpha")
    _, p_proposer_b = harness.register_human("proposer_b")

    grants = {
        "admin": harness.grant(TENANT_ALPHA, p_admin, ref="g-admin"),
        "proposer_a": harness.grant(TENANT_ALPHA, p_proposer_a, ref="g-proposer-a"),
        "viewer_alpha": harness.grant(TENANT_ALPHA, p_viewer_alpha, ref="g-viewer-alpha"),
        "operator_alpha": harness.grant(TENANT_ALPHA, p_operator_alpha, ref="g-operator-alpha"),
        "proposer_b": harness.grant(TENANT_BETA, p_proposer_b, ref="g-proposer-b"),
    }
    harness.publish_checkpoint()

    app.state.obj3_harness = harness
    app.state.obj3_grants = grants

    monkeypatch.setenv("REBUILD_OPERATOR_USERNAMES", "admin,operator_alpha")
    monkeypatch.delenv("ANALYST_USERNAMES", raising=False)
    monkeypatch.delenv("STRICT_ASSERTION_PROPOSER_RBAC", raising=False)
    monkeypatch.delenv("PLATFORM_GOVERNANCE_USERNAMES", raising=False)
    get_settings.cache_clear()

    try:
        with bind_tenant_identity_authority(harness.config()):
            yield
    finally:
        harness.close()
        for username in extra_users:
            execute("DELETE FROM user_credentials WHERE username = ?", (username,))
        get_settings.cache_clear()


@pytest.mark.unit
def test_viewer_proposer_fails_closed_by_default_without_strict_or_analyst_env(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Viewer in X-Proposal-Authorization is denied (403) even when ANALYST_USERNAMES and STRICT flag are unset."""
    monkeypatch.delenv("ANALYST_USERNAMES", raising=False)
    monkeypatch.delenv("STRICT_ASSERTION_PROPOSER_RBAC", raising=False)
    get_settings.cache_clear()

    admin_tok = _tenant_token("admin", TENANT_ALPHA)
    operator_tok = _tenant_token("operator_alpha", TENANT_ALPHA)
    viewer_tok = _tenant_token("viewer_alpha", TENANT_ALPHA)

    pred_id = _create_accepted_assertion(client, proposer_token=operator_tok, reviewer_token=admin_tok)
    before = _ten_table_snapshot()
    denied_before = AUTH_ACCESS_DENIED_TOTAL.labels(
        required_role="analyst"
    )._value.get()  # pylint: disable=protected-access

    response = client.post(
        f"/api/assertions/{pred_id}/supersessions",
        json={
            "expected_sequence": 2,
            "rationale": "Viewer bypass attempt",
            "accept_rationale": "Accept viewer successor",
            "successor_proposal": _proposal_payload(str(uuid4())),
        },
        headers={**_supersession_headers(admin_tok, viewer_tok), "X-Tenant-ID": TENANT_ALPHA},
    )

    after = _ten_table_snapshot()
    assert response.status_code == 403
    assert "analyst, operator, or admin role required" in response.json()["detail"]
    assert (
        AUTH_ACCESS_DENIED_TOTAL.labels(required_role="analyst")._value.get() == denied_before + 1
    )  # pylint: disable=protected-access
    assert after == before


@pytest.mark.unit
def test_viewer_proposer_fails_closed_when_analyst_allowlist_configured(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-proposer viewer in X-Proposal-Authorization is denied (403) with zero durable mutations."""
    monkeypatch.setenv("ANALYST_USERNAMES", "proposer_a")
    get_settings.cache_clear()

    admin_tok = _tenant_token("admin", TENANT_ALPHA)
    proposer_tok = _tenant_token("proposer_a", TENANT_ALPHA)
    viewer_tok = _tenant_token("viewer_alpha", TENANT_ALPHA)

    pred_id = _create_accepted_assertion(client, proposer_token=proposer_tok, reviewer_token=admin_tok)
    before = _ten_table_snapshot()

    response = client.post(
        f"/api/assertions/{pred_id}/supersessions",
        json={
            "expected_sequence": 2,
            "rationale": "Unprivileged viewer proposer",
            "accept_rationale": "Accept successor",
            "successor_proposal": _proposal_payload(str(uuid4())),
        },
        headers={**_supersession_headers(admin_tok, viewer_tok), "X-Tenant-ID": TENANT_ALPHA},
    )

    assert response.status_code == 403
    assert _ten_table_snapshot() == before


@pytest.mark.unit
def test_authorized_analyst_proposer_and_distinct_determiner_succeeds_tenant_private(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Authorized analyst proposer + distinct authorized determiner succeeds and inherits tenant-private binding."""
    monkeypatch.setenv("ANALYST_USERNAMES", "proposer_a")
    get_settings.cache_clear()

    admin_tok = _tenant_token("admin", TENANT_ALPHA)
    proposer_tok = _tenant_token("proposer_a", TENANT_ALPHA)

    pred_id = _create_accepted_assertion(client, proposer_token=proposer_tok, reviewer_token=admin_tok)
    succ_id = str(uuid4())

    response = client.post(
        f"/api/assertions/{pred_id}/supersessions",
        json={
            "expected_sequence": 2,
            "rationale": "Authorized tenant-private supersession",
            "accept_rationale": "Authorized acceptance",
            "successor_proposal": _proposal_payload(succ_id),
        },
        headers={**_supersession_headers(admin_tok, proposer_tok), "X-Tenant-ID": TENANT_ALPHA},
    )

    assert response.status_code == 200
    assert response.json()["state"] == "Superseded"
    with _assertion_repository_session() as session:
        succ_binding = session.get(AssertionResourceAuthorityORM, succ_id)
        assert succ_binding is not None
        assert (succ_binding.resource_class, succ_binding.owner_tenant_id, succ_binding.classified_by) == (
            "tenant_private",
            TENANT_ALPHA,
            "proposer_a",
        )


@pytest.mark.unit
def test_distinct_operator_proposer_succeeds_without_analyst_env(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An operator inherits analyst role and may act as distinct proposer even when ANALYST_USERNAMES is unset."""
    monkeypatch.delenv("ANALYST_USERNAMES", raising=False)
    monkeypatch.delenv("STRICT_ASSERTION_PROPOSER_RBAC", raising=False)
    get_settings.cache_clear()

    admin_tok = _tenant_token("admin", TENANT_ALPHA)
    operator_tok = _tenant_token("operator_alpha", TENANT_ALPHA)

    pred_id = _create_accepted_assertion(client, proposer_token=operator_tok, reviewer_token=admin_tok)
    succ_id = str(uuid4())

    response = client.post(
        f"/api/assertions/{pred_id}/supersessions",
        json={
            "expected_sequence": 2,
            "rationale": "Operator-as-proposer supersession",
            "accept_rationale": "Admin acceptance",
            "successor_proposal": _proposal_payload(succ_id),
        },
        headers={**_supersession_headers(admin_tok, operator_tok), "X-Tenant-ID": TENANT_ALPHA},
    )

    assert response.status_code == 200
    assert response.json()["state"] == "Superseded"


@pytest.mark.unit
def test_revoked_proposer_token_and_revoked_t1_grant_fail_closed(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both JWT revocation (401) and T1 membership grant revocation (403) on proposer fail closed with zero mutations."""
    monkeypatch.setenv("ANALYST_USERNAMES", "proposer_a")
    get_settings.cache_clear()

    admin_tok = _tenant_token("admin", TENANT_ALPHA)
    proposer_tok = _tenant_token("proposer_a", TENANT_ALPHA)
    pred_id = _create_accepted_assertion(client, proposer_token=proposer_tok, reviewer_token=admin_tok)
    before = _ten_table_snapshot()

    # 1. Revoked JWT on X-Proposal-Authorization -> 401.
    revoked_jwt = _tenant_token("proposer_a", TENANT_ALPHA)
    claims = jwt.decode(revoked_jwt, api_auth.SECRET_KEY, algorithms=[api_auth.ALGORITHM])
    api_auth.revoke_token(claims["jti"], expires_at=datetime.fromtimestamp(claims["exp"], tz=timezone.utc))
    revoked_jwt_resp = client.post(
        f"/api/assertions/{pred_id}/supersessions",
        json={
            "expected_sequence": 2,
            "rationale": "Revoked JWT proposer",
            "accept_rationale": "Accept",
            "successor_proposal": _proposal_payload(str(uuid4())),
        },
        headers={**_supersession_headers(admin_tok, revoked_jwt), "X-Tenant-ID": TENANT_ALPHA},
    )
    assert revoked_jwt_resp.status_code == 401
    assert _ten_table_snapshot() == before

    # 2. Revoked T1 grant on proposer_a -> 403.
    harness = app.state.obj3_harness
    harness.revoke(app.state.obj3_grants["proposer_a"], ref="revoke-proposer-a-obj3")
    harness.publish_checkpoint()

    revoked_grant_resp = client.post(
        f"/api/assertions/{pred_id}/supersessions",
        json={
            "expected_sequence": 2,
            "rationale": "Revoked T1 grant proposer",
            "accept_rationale": "Accept",
            "successor_proposal": _proposal_payload(str(uuid4())),
        },
        headers={**_supersession_headers(admin_tok, proposer_tok), "X-Tenant-ID": TENANT_ALPHA},
    )
    assert revoked_grant_resp.status_code == 403
    assert _ten_table_snapshot() == before


@pytest.mark.unit
def test_foreign_tenant_proposer_fails_closed(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Authorized analyst from a foreign tenant in X-Proposal-Authorization fails closed (403) with zero mutations."""
    monkeypatch.setenv("ANALYST_USERNAMES", "proposer_a,proposer_b")
    get_settings.cache_clear()

    admin_tok = _tenant_token("admin", TENANT_ALPHA)
    proposer_alpha_tok = _tenant_token("proposer_a", TENANT_ALPHA)
    proposer_beta_tok = _tenant_token("proposer_b", TENANT_BETA)

    pred_id = _create_accepted_assertion(client, proposer_token=proposer_alpha_tok, reviewer_token=admin_tok)
    before = _ten_table_snapshot()

    response = client.post(
        f"/api/assertions/{pred_id}/supersessions",
        json={
            "expected_sequence": 2,
            "rationale": "Foreign tenant proposer attempt",
            "accept_rationale": "Accept",
            "successor_proposal": _proposal_payload(str(uuid4())),
        },
        headers={**_supersession_headers(admin_tok, proposer_beta_tok), "X-Tenant-ID": TENANT_ALPHA},
    )

    assert response.status_code == 403
    assert _ten_table_snapshot() == before


@pytest.mark.unit
def test_same_principal_proposer_and_determiner_fails_closed(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same principal in Authorization and X-Proposal-Authorization fails closed (409) with zero mutations."""
    monkeypatch.setenv("ANALYST_USERNAMES", "proposer_a")
    get_settings.cache_clear()

    admin_tok = _tenant_token("admin", TENANT_ALPHA)
    proposer_tok = _tenant_token("proposer_a", TENANT_ALPHA)

    pred_id = _create_accepted_assertion(client, proposer_token=proposer_tok, reviewer_token=admin_tok)
    before = _ten_table_snapshot()

    response = client.post(
        f"/api/assertions/{pred_id}/supersessions",
        json={
            "expected_sequence": 2,
            "rationale": "Same-principal supersession",
            "accept_rationale": "Self-accept",
            "successor_proposal": _proposal_payload(str(uuid4())),
        },
        headers={**_supersession_headers(admin_tok, admin_tok), "X-Tenant-ID": TENANT_ALPHA},
    )

    assert response.status_code == 409
    assert _ten_table_snapshot() == before


@pytest.mark.unit
def test_platform_shared_supersession_enforces_proposer_rbac_and_preserves_shared_inheritance(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Platform-shared supersession denies viewer even with platform governance, and allows authorized analyst."""
    monkeypatch.setenv("PLATFORM_GOVERNANCE_USERNAMES", "admin,operator_alpha,viewer_alpha,proposer_b")
    monkeypatch.delenv("ANALYST_USERNAMES", raising=False)
    monkeypatch.delenv("STRICT_ASSERTION_PROPOSER_RBAC", raising=False)
    get_settings.cache_clear()

    admin_tok = _tenant_token("admin", TENANT_ALPHA)
    operator_tok = _tenant_token("operator_alpha", TENANT_ALPHA)
    viewer_tok = _tenant_token("viewer_alpha", TENANT_ALPHA)
    proposer_beta_tok = _tenant_token("proposer_b", TENANT_BETA)

    pred_id = _create_accepted_assertion(
        client,
        proposer_token=operator_tok,
        reviewer_token=admin_tok,
        tenant_id=None,
        resource_class="shared",
    )
    before = _ten_table_snapshot()

    # 1. Viewer with PLATFORM_GOVERNANCE_USERNAMES still fails closed (403) when ANALYST_USERNAMES is unset.
    viewer_resp = client.post(
        f"/api/assertions/{pred_id}/supersessions",
        json={
            "expected_sequence": 2,
            "rationale": "Shared viewer bypass attempt",
            "accept_rationale": "Accept",
            "resource_class": "shared",
            "successor_proposal": _proposal_payload(str(uuid4())),
        },
        headers=_supersession_headers(admin_tok, viewer_tok),
    )
    assert viewer_resp.status_code == 403
    assert _ten_table_snapshot() == before

    # 2. Authorized analyst (from another tenant enrollment) + distinct admin both in PLATFORM_GOVERNANCE_USERNAMES succeeds.
    monkeypatch.setenv("ANALYST_USERNAMES", "proposer_b")
    get_settings.cache_clear()
    succ_id = str(uuid4())
    ok_resp = client.post(
        f"/api/assertions/{pred_id}/supersessions",
        json={
            "expected_sequence": 2,
            "rationale": "Authorized shared supersession",
            "accept_rationale": "Authorized shared acceptance",
            "resource_class": "shared",
            "successor_proposal": _proposal_payload(succ_id),
        },
        headers=_supersession_headers(admin_tok, proposer_beta_tok),
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["state"] == "Superseded"
    with _assertion_repository_session() as session:
        succ_binding = session.get(AssertionResourceAuthorityORM, succ_id)
        assert succ_binding is not None
        assert (succ_binding.resource_class, succ_binding.owner_tenant_id, succ_binding.classified_by) == (
            "shared",
            None,
            "proposer_b",
        )
