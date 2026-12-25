"""Focused tests for authority-isolated governed assertion explanation, history, and interim publication APIs."""

from __future__ import annotations

from datetime import datetime, timedelta

# Autouse fixtures are imported directly (rather than via `pytest_plugins`) so
# their autouse behavior stays scoped to this module instead of leaking into
# every test in the session (`pytest_plugins` registers fixtures
# session-wide even when declared in a test module). The `client` fixture is
# redeclared locally instead of imported, since importing it would collide
# with the `client` parameter name used throughout this module's tests.
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from httpx import Response

from api import auth as api_auth
from api.main import app
from api.resource_authority import resolve_read_authority
from api.routers import assertions as assertions_router
from api.routers.assertions import _assertion_repository_session
from src.config.settings import get_settings
from src.data.relationship_assertion_repository import (
    AuthorizedAssertionRead,
    RegisterEvidenceRequest,
    RelationshipAssertionRepository,
)
from src.data.resource_authority import ResourceAuthorityScope
from src.data.scoped_assertion_repository import ScopedAssertionRepository
from src.governance.relationship_assertion import (
    AssertionAsOf,
    AssertionProposal,
    AuthorityContext,
    EvidenceRecord,
)

from .api_assertion_test_support import (
    TENANT_ALPHA,
    TENANT_BETA,
    TEST_TENANT_ID,
    UTC,
    _assert_error_response,
    _bind_synthetic_tenants,
    _decision_payload,
    _headers,
    _mint_tenant_scope,
    _proposal_payload,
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

_GENERIC_404 = "Assertion not found."
_PUBLICATION_404 = "unknown publication_id or projection_edge_id"
_INTEGRITY_503 = "Resource authority verification failed."


@pytest.fixture
def client() -> TestClient:
    """Return a FastAPI test client."""
    return TestClient(app)


def _assert_no_store_and_vary(response: Response, *, expect_origin: bool = False) -> None:
    """Assert Cache-Control: no-store and duplicate-free Vary tokens (preserving Origin when present)."""
    assert response.headers.get("cache-control") == "no-store"
    raw_vary = response.headers.get("vary")
    assert raw_vary is not None
    tokens = [token.strip() for token in raw_vary.split(",") if token.strip()]
    lowered = [token.lower() for token in tokens]
    assert len(lowered) == len(set(lowered)), f"duplicate Vary tokens: {tokens}"
    assert "authorization" in lowered
    assert "x-tenant-id" in lowered
    if expect_origin:
        assert "origin" in lowered


def _create_private_assertion(
    client: TestClient,
    *,
    proposer: str = "proposer_a",
    tenant_id: str = TEST_TENANT_ID,
    assertion_id: str | None = None,
) -> str:
    """Create one tenant-private assertion via the governed command API."""
    target_id = assertion_id or str(uuid4())
    resp = client.post(
        "/api/assertions",
        json=_proposal_payload(target_id),
        headers=_headers(_token(proposer, tenant_id=tenant_id)),
    )
    assert resp.status_code == 200
    return target_id


def _create_shared_assertion(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    *,
    proposer: str = "proposer_a",
    assertion_id: str | None = None,
) -> str:
    """Create one platform-shared assertion via the governed command API."""
    monkeypatch.setenv("PLATFORM_GOVERNANCE_USERNAMES", "admin,proposer_a")
    get_settings.cache_clear()
    target_id = assertion_id or str(uuid4())
    payload = _proposal_payload(target_id)
    payload["resource_class"] = "shared"
    resp = client.post("/api/assertions", json=payload, headers=_headers(_token(proposer)))
    assert resp.status_code == 200
    return target_id


@pytest.mark.unit
@pytest.mark.parametrize("path_suffix", ["", "/history"], ids=["explanation", "history"])
def test_unexpected_read_failure_is_sanitized_with_cache_headers(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    path_suffix: str,
) -> None:
    """Unexpected explanation persistence failures become generic JSON 500 responses with no-store/Vary."""

    def fail_read(*_args: object, **_kwargs: object) -> None:
        """Simulate an unexpected persistence failure containing private detail."""
        raise RuntimeError("private persistence detail")

    monkeypatch.setattr(ScopedAssertionRepository, "get_as_of_for_scopes", fail_read)

    response = client.get(
        f"/api/assertions/{uuid4()}{path_suffix}",
        headers={**_headers(_token("proposer_a")), "Origin": "http://localhost:3000"},
    )

    _assert_error_response(response, 500, "An internal error occurred. Please try again later.")
    _assert_no_store_and_vary(response, expect_origin=True)


@pytest.mark.unit
def test_history_is_monotonic_and_redacted_reads_hide_non_public_evidence(client: TestClient) -> None:
    """Authorized tenant history remains ordered and explanation reads redact restricted evidence."""
    assertion_id = str(uuid4())
    owner_headers = _headers(_token("proposer_a"))
    reviewer_headers = _headers(_token("admin"))

    create = client.post("/api/assertions", json=_proposal_payload(assertion_id), headers=owner_headers)
    assert create.status_code == 200
    accept = client.post(
        f"/api/assertions/{assertion_id}/decisions",
        json=_decision_payload("Accepted", 1, "accept"),
        headers=reviewer_headers,
    )
    assert accept.status_code == 200
    dispute = client.post(
        f"/api/assertions/{assertion_id}/decisions",
        json=_decision_payload("Disputed", 2, "dispute"),
        headers=reviewer_headers,
    )
    assert dispute.status_code == 200

    with _assertion_repository_session() as session:
        repository = ScopedAssertionRepository(
            session,
            _mint_tenant_scope(
                tenant_id=TEST_TENANT_ID,
                principal_id="proposer_a",
                classification_source="test:evidence",
            ),
        )
        repository.register_evidence(
            RegisterEvidenceRequest(
                assertion_id=assertion_id,
                polarity="supporting",
                ctx=AuthorityContext(
                    actor_id="proposer_a",
                    roles=frozenset({"proposer"}),
                    policy_version="grac.v1",
                    correlation_id="corr-test",
                ),
                evidence=EvidenceRecord(
                    evidence_id=str(uuid4()),
                    source_ref="s3://restricted-bucket/proof.json",
                    content_sha256="a" * 64,
                    media_type="application/json",
                    visibility="restricted",
                    custody_id="custody-test",
                    recorded_at=datetime.now(tz=UTC),
                ),
            )
        )
        session.commit()

    history = client.get(f"/api/assertions/{assertion_id}/history", headers=owner_headers)
    assert history.status_code == 200
    _assert_no_store_and_vary(history)
    events = history.json()["events"]
    assert [row["sequence"] for row in events] == [1, 2, 3]
    assert [row["recorded_at"] for row in events] == sorted(row["recorded_at"] for row in events)
    sensitive_event_fields = {"actor_id", "rationale", "policy_version", "correlation_id"}
    assert all(sensitive_event_fields.isdisjoint(row) for row in events)

    read = client.get(f"/api/assertions/{assertion_id}", headers=owner_headers)
    assert read.status_code == 200
    _assert_no_store_and_vary(read)
    read_payload = read.json()
    assert "proposer_actor_id" not in read_payload
    evidence_rows = read_payload["evidence"]
    assert len(evidence_rows) == 1
    assert evidence_rows[0]["redacted"] is True
    assert evidence_rows[0].get("source_ref") is None


@pytest.mark.unit
def test_explanation_loads_only_linked_evidence(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Authorized explanation reads avoid the full projection-source snapshot."""
    assertion_id = str(uuid4())
    evidence_id = str(uuid4())
    owner_headers = _headers(_token("proposer_a"))
    create = client.post("/api/assertions", json=_proposal_payload(assertion_id), headers=owner_headers)
    assert create.status_code == 200

    with _assertion_repository_session() as session:
        repository = ScopedAssertionRepository(
            session,
            _mint_tenant_scope(
                tenant_id=TEST_TENANT_ID,
                principal_id="proposer_a",
                classification_source="test:public-evidence",
            ),
        )
        repository.register_evidence(
            RegisterEvidenceRequest(
                assertion_id=assertion_id,
                polarity="supporting",
                ctx=AuthorityContext(
                    actor_id="proposer_a",
                    roles=frozenset({"proposer"}),
                    policy_version="grac.v1",
                ),
                evidence=EvidenceRecord(
                    evidence_id=evidence_id,
                    source_ref="https://example.test/public-proof.json",
                    content_sha256="b" * 64,
                    media_type="application/json",
                    visibility="public",
                    custody_id="custody-test",
                    recorded_at=datetime.now(tz=UTC),
                ),
            )
        )
        session.commit()

    monkeypatch.setattr(
        RelationshipAssertionRepository,
        "load_projection_source_snapshot",
        lambda _repository: pytest.fail("explanation must not load the full projection snapshot"),
    )

    read = client.get(f"/api/assertions/{assertion_id}", headers=owner_headers)

    assert read.status_code == 200
    _assert_no_store_and_vary(read)
    assert [row["evidence_id"] for row in read.json()["evidence"]] == [evidence_id]
    assert read.json()["evidence"][0]["source_ref"] == "https://example.test/public-proof.json"


@pytest.mark.unit
def test_empty_repository_event_view_fails_closed(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invalid eventless repository view produces a bounded internal error with cache headers."""
    empty_view = cast(
        AuthorizedAssertionRead,
        SimpleNamespace(as_of=cast(AssertionAsOf, SimpleNamespace(events=())), evidence_by_id={}),
    )

    def get_empty_view(*_args: object, **_kwargs: object) -> AuthorizedAssertionRead:
        """Return an invalid view to exercise the API boundary guard."""
        return empty_view

    monkeypatch.setattr(ScopedAssertionRepository, "get_as_of_for_scopes", get_empty_view)

    response = client.get(f"/api/assertions/{uuid4()}", headers=_headers(_token("proposer_a")))

    _assert_error_response(response, 500, "An internal error occurred. Please try again later.")
    _assert_no_store_and_vary(response)


@pytest.mark.unit
@pytest.mark.parametrize("path_suffix", ["", "/history"], ids=["direct", "history"])
def test_direct_read_disclosure_matrix_private_shared_unresolved_missing(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    path_suffix: str,
) -> None:
    """Verify uniform 404 vs authorized 200 across private, shared, unresolved, and nonexistent resources."""
    monkeypatch.setenv("PLATFORM_GOVERNANCE_USERNAMES", "admin")
    get_settings.cache_clear()

    with _bind_synthetic_tenants(
        tmp_path,
        {"proposer_a": TENANT_ALPHA, "admin": TENANT_ALPHA, "proposer_b": TENANT_BETA},
        name="t1_read_matrix",
    ):
        private_id = _create_private_assertion(client, proposer="proposer_a", tenant_id=TENANT_ALPHA)

        shared_id = str(uuid4())
        shared_payload = _proposal_payload(shared_id)
        shared_payload["resource_class"] = "shared"
        assert (
            client.post(
                "/api/assertions",
                json=shared_payload,
                headers=_headers(_token("admin", tenant_id=TENANT_ALPHA)),
            ).status_code
            == 200
        )

        unresolved_id = str(uuid4())
        with _assertion_repository_session() as session:
            RelationshipAssertionRepository(session).propose(
                AssertionProposal(
                    assertion_id=unresolved_id,
                    predicate_id="financial.bond.issuer_reference@1",
                    subject_id="AAPL_BOND_2030",
                    object_id="AAPL",
                    method_id="bond.issuer_id.resolution@1",
                    proposition="Unbound historical row",
                    effective_from=datetime.now(tz=UTC),
                ),
                AuthorityContext(actor_id="legacy", roles=frozenset({"proposer"}), policy_version="grac.v1"),
            )
            session.commit()

        missing_id = str(uuid4())
        alpha_headers = _headers(_token("proposer_a", tenant_id=TENANT_ALPHA))
        beta_headers = _headers(_token("proposer_b", tenant_id=TENANT_BETA))
        platform_headers = _headers(_token("admin", tenant_id=TENANT_ALPHA))

        # Private assertion: owning tenant (and platform user in same tenant) -> 200; foreign & anonymous -> uniform 404.
        for ok_headers in (alpha_headers, {**alpha_headers, "X-Tenant-ID": TENANT_ALPHA}, platform_headers):
            resp = client.get(f"/api/assertions/{private_id}{path_suffix}", headers=ok_headers)
            assert resp.status_code == 200
            _assert_no_store_and_vary(resp)
        for denied_headers in ({}, beta_headers, {**beta_headers, "X-Tenant-ID": TENANT_BETA}):
            resp = client.get(f"/api/assertions/{private_id}{path_suffix}", headers=denied_headers)
            _assert_error_response(resp, 404, _GENERIC_404)
            _assert_no_store_and_vary(resp)

        # Shared assertion: platform governance (no X-Tenant-ID) -> 200;
        # platform WITH X-Tenant-ID (tenant-scoped context), ordinary tenant, anonymous -> uniform 404.
        shared_ok = client.get(f"/api/assertions/{shared_id}{path_suffix}", headers=platform_headers)
        assert shared_ok.status_code == 200
        _assert_no_store_and_vary(shared_ok)
        for denied_headers in (
            {},
            alpha_headers,
            beta_headers,
            {**platform_headers, "X-Tenant-ID": TENANT_ALPHA},
        ):
            resp = client.get(f"/api/assertions/{shared_id}{path_suffix}", headers=denied_headers)
            _assert_error_response(resp, 404, _GENERIC_404)
            _assert_no_store_and_vary(resp)

        # Unresolved & nonexistent assertions: uniform 404 for every principal (indistinguishable detail).
        for target_id in (unresolved_id, missing_id):
            for hdrs in ({}, alpha_headers, beta_headers, platform_headers):
                resp = client.get(f"/api/assertions/{target_id}{path_suffix}", headers=hdrs)
                _assert_error_response(resp, 404, _GENERIC_404)
                _assert_no_store_and_vary(resp)


@pytest.mark.unit
@pytest.mark.parametrize(
    "endpoint_template",
    [
        "/api/assertions/{assertion_id}",
        "/api/assertions/{assertion_id}/history",
        "/api/publications/pub-1/edges/edge-1/explanation",
    ],
    ids=["direct", "history", "publication-explanation"],
)
def test_invalid_credentials_and_headers_never_downgrade_across_all_three_get_routes(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    endpoint_template: str,
) -> None:
    """All three GET routes reject invalid credentials/headers without downgrading to anonymous."""
    assertion_id = _create_private_assertion(client)
    url = endpoint_template.format(assertion_id=assertion_id)
    origin = {"Origin": "http://localhost:3000"}

    # 1. Empty / malformed / non-Bearer / bad JWT / missing exp / missing jti / non-ASCII claim -> 401 + WWW-Authenticate.
    expired_tok = api_auth.create_access_token(
        {"sub": "proposer_a", "tenant_id": TEST_TENANT_ID},
        expires_delta=timedelta(seconds=-30),
    )
    revoked_tok = _token("proposer_a")
    claims = jwt.decode(revoked_tok, api_auth.SECRET_KEY, algorithms=[api_auth.ALGORITHM])
    api_auth.revoke_token(claims["jti"], expires_at=datetime.fromtimestamp(claims["exp"], tz=UTC))
    kelvin_tok = _token("proposer_a", tenant_id="\u212aey-tenant")
    no_jti_tok = jwt.encode(
        {
            "sub": "proposer_a",
            "tenant_id": TEST_TENANT_ID,
            "exp": int((datetime.now(tz=UTC) + timedelta(minutes=5)).timestamp()),
        },
        api_auth.SECRET_KEY,
        algorithm=api_auth.ALGORITHM,
    )

    for bad_auth in (
        "",
        "   ",
        "Basic dXNlcjpwYXNz",
        "Bearer ",
        "Bearer not-a-jwt",
        f"Bearer {expired_tok}",
        f"Bearer {revoked_tok}",
        f"Bearer {kelvin_tok}",
        f"Bearer {no_jti_tok}",
    ):
        resp = client.get(url, headers={"Authorization": bad_auth, **origin})
        assert resp.status_code == 401, f"expected 401 for Authorization={bad_auth!r}, got {resp.status_code}"
        assert resp.headers.get("www-authenticate") == "Bearer"
        _assert_no_store_and_vary(resp, expect_origin=True)

    # 2. Duplicate Authorization header -> 400.
    valid_tok = _token("proposer_a")
    dup_auth = client.get(
        url,
        headers=[
            ("Authorization", f"Bearer {valid_tok}"),
            ("Authorization", f"Bearer {valid_tok}"),
            ("Origin", "http://localhost:3000"),
        ],
    )
    assert dup_auth.status_code == 400
    _assert_no_store_and_vary(dup_auth, expect_origin=True)

    # 3. Disabled user -> 400.
    user_repo = api_auth.UserRepository()
    disabled_tok = _token("proposer_b")
    user_repo.create_or_update_user(
        username="proposer_b",
        hashed_password=api_auth.get_password_hash("proposer_b-pw"),
        user_profile={"is_disabled": True},
    )
    try:
        disabled_resp = client.get(url, headers={**_headers(disabled_tok), **origin})
        assert disabled_resp.status_code == 400
        _assert_no_store_and_vary(disabled_resp, expect_origin=True)
    finally:
        user_repo.create_or_update_user(
            username="proposer_b",
            hashed_password=api_auth.get_password_hash("proposer_b-pw"),
            user_profile={"is_disabled": False},
        )

    # 4. Duplicate or malformed X-Tenant-ID -> 400 even when anonymous.
    dup_tenant = client.get(
        url,
        headers=[("X-Tenant-ID", TEST_TENANT_ID), ("X-Tenant-ID", TEST_TENANT_ID), ("Origin", "http://localhost:3000")],
    )
    assert dup_tenant.status_code == 400
    _assert_no_store_and_vary(dup_tenant, expect_origin=True)
    for bad_tenant in ("", "bad tenant!", "../escape"):
        bad_t_resp = client.get(url, headers={"X-Tenant-ID": bad_tenant, **origin})
        assert bad_t_resp.status_code == 400
        _assert_no_store_and_vary(bad_t_resp, expect_origin=True)

    # Raw non-ASCII Latin-1 X-Tenant-ID header byte (0x80) and Unicode Kelvin sign (\u212a) rejected before casefolding.
    from fastapi import HTTPException as FastAPIHTTPException
    from starlette.requests import Request as StarletteRequest

    non_ascii_req = StarletteRequest(
        {
            "type": "http",
            "method": "GET",
            "path": url,
            "headers": [(b"x-tenant-id", b"\x80ey-tenant")],
        }
    )
    with pytest.raises(FastAPIHTTPException) as non_ascii_exc:
        resolve_read_authority(None, request=non_ascii_req, settings=get_settings())
    assert non_ascii_exc.value.status_code == 400

    kelvin_header_req = cast(
        StarletteRequest,
        SimpleNamespace(
            headers=SimpleNamespace(getlist=lambda name: ["\u212aey-tenant"] if name.lower() == "x-tenant-id" else [])
        ),
    )
    with pytest.raises(FastAPIHTTPException) as kelvin_header_exc:
        resolve_read_authority(None, request=kelvin_header_req, settings=get_settings())
    assert kelvin_header_exc.value.status_code == 400

    # 5. Syntactically valid X-Tenant-ID without an authenticated matching scope -> fixed 403 (incl. anonymous).
    anon_header = client.get(url, headers={"X-Tenant-ID": TEST_TENANT_ID, **origin})
    assert anon_header.status_code == 403
    _assert_no_store_and_vary(anon_header, expect_origin=True)
    spoof_header = client.get(url, headers={**_headers(valid_tok), "X-Tenant-ID": "tenant-foreign", **origin})
    assert spoof_header.status_code == 403
    _assert_no_store_and_vary(spoof_header, expect_origin=True)

    # 6. Stale JWT tenant claim mismatch -> 403 before resource lookup.
    stale_tok = _token("proposer_a", tenant_id="tenant-stale")
    stale_resp = client.get(url, headers={**_headers(stale_tok), **origin})
    assert stale_resp.status_code == 403
    _assert_no_store_and_vary(stale_resp, expect_origin=True)

    # 7. Reserved "default" JWT tenant claim -> 403.
    default_tok = _token("proposer_a", tenant_id="default")
    default_resp = client.get(url, headers={**_headers(default_tok), **origin})
    assert default_resp.status_code == 403
    _assert_no_store_and_vary(default_resp, expect_origin=True)

    # 8. Principal lacking an active grant in T1 custody registry -> deterministic 403.
    with _bind_synthetic_tenants(tmp_path, {"admin": TEST_TENANT_ID}, name="t1_no_proposer_grant"):
        revoked_grant_resp = client.get(url, headers={**_headers(valid_tok), **origin})
        assert revoked_grant_resp.status_code == 403
        _assert_no_store_and_vary(revoked_grant_resp, expect_origin=True)


@pytest.mark.unit
def test_missing_jwt_tenant_claim_never_adopts_server_binding_or_platform_authority(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enrolled tenant and platform users missing a JWT tenant_id claim receive empty scopes (404 / 403 with header)."""
    monkeypatch.setenv("TENANT_ISOLATION_ENFORCED", "false")
    monkeypatch.setenv("TENANT_USER_BINDINGS", f"proposer_a:{TEST_TENANT_ID},admin:{TEST_TENANT_ID}")
    monkeypatch.setenv("PLATFORM_GOVERNANCE_USERNAMES", "admin")
    get_settings.cache_clear()

    private_id = _create_private_assertion(client, proposer="proposer_a", tenant_id=TEST_TENANT_ID)
    shared_id = _create_shared_assertion(client, monkeypatch, proposer="admin")

    # Positive control under TENANT_ISOLATION_ENFORCED=false: explicit verified claim succeeds.
    assert client.get(f"/api/assertions/{private_id}", headers=_headers(_token("proposer_a"))).status_code == 200
    assert client.get(f"/api/assertions/{shared_id}", headers=_headers(_token("admin"))).status_code == 200

    # JWTs with NO tenant_id claim must NEVER adopt TENANT_USER_BINDINGS or User.tenant_id.
    exp_ts = int((datetime.now(tz=UTC) + timedelta(minutes=10)).timestamp())
    no_claim_tenant_tok = jwt.encode(
        {"sub": "proposer_a", "jti": uuid4().hex, "exp": exp_ts},
        api_auth.SECRET_KEY,
        algorithm=api_auth.ALGORITHM,
    )
    no_claim_platform_tok = jwt.encode(
        {"sub": "admin", "jti": uuid4().hex, "exp": exp_ts},
        api_auth.SECRET_KEY,
        algorithm=api_auth.ALGORITHM,
    )

    for target_id in (private_id, shared_id):
        for suffix in ("", "/history"):
            for tok in (no_claim_tenant_tok, no_claim_platform_tok):
                resp = client.get(f"/api/assertions/{target_id}{suffix}", headers=_headers(tok))
                _assert_error_response(resp, 404, _GENERIC_404)
                _assert_no_store_and_vary(resp)
                with_hdr = client.get(
                    f"/api/assertions/{target_id}{suffix}",
                    headers={**_headers(tok), "X-Tenant-ID": TEST_TENANT_ID},
                )
                assert with_hdr.status_code == 403
                _assert_no_store_and_vary(with_hdr)

    # Also verify create_access_token without explicit tenant_id (which injects reserved "default") fails with 403.
    default_fallback_tok = api_auth.create_access_token({"sub": "proposer_a"})
    default_resp = client.get(f"/api/assertions/{private_id}", headers=_headers(default_fallback_tok))
    assert default_resp.status_code == 403
    _assert_no_store_and_vary(default_resp)


@pytest.mark.unit
def test_incompatible_evidence_and_successor_fail_closed_without_disclosure(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Unresolved or cross-scope evidence/successors return generic 503 to owner and uniform 404 to non-owners."""
    get_settings.cache_clear()
    with _bind_synthetic_tenants(
        tmp_path,
        {"proposer_a": TENANT_ALPHA, "admin": TENANT_ALPHA, "proposer_b": TENANT_BETA},
        name="t1_incompat",
    ):
        _run_incompatible_evidence_and_successor_assertions(client)


def _run_incompatible_evidence_and_successor_assertions(client: TestClient) -> None:
    alpha_headers = _headers(_token("proposer_a", tenant_id=TENANT_ALPHA))
    beta_headers = _headers(_token("proposer_b", tenant_id=TENANT_BETA))
    assertion_id = _create_private_assertion(client, proposer="proposer_a", tenant_id=TENANT_ALPHA)

    # Capture timestamp BEFORE linking an unbound legacy evidence row.
    before_bad_ev = client.get(f"/api/assertions/{assertion_id}", headers=alpha_headers)
    assert before_bad_ev.status_code == 200
    t_before_link = before_bad_ev.json()["recorded_at"]

    # Link an UNRESOLVED evidence record directly via raw repository (simulating historical/corrupted state).
    unbound_ev_id = str(uuid4())
    with _assertion_repository_session() as session:
        RelationshipAssertionRepository(session).register_evidence(
            RegisterEvidenceRequest(
                assertion_id=assertion_id,
                polarity="supporting",
                ctx=AuthorityContext(actor_id="proposer_a", roles=frozenset({"proposer"}), policy_version="grac.v1"),
                evidence=EvidenceRecord(
                    evidence_id=unbound_ev_id,
                    source_ref="s3://secret-foreign/leak.pdf",
                    content_sha256="c" * 64,
                    media_type="application/pdf",
                    visibility="public",
                    custody_id="custody-unbound",
                    recorded_at=datetime.now(tz=UTC),
                ),
            )
        )
        session.commit()

    # Historical read BEFORE the unbound link was recorded still succeeds (validates exact <= known_at links).
    historical_ok = client.get(
        f"/api/assertions/{assertion_id}",
        params={"known_at": t_before_link},
        headers=alpha_headers,
    )
    assert historical_ok.status_code == 200
    assert historical_ok.json()["evidence"] == []

    # Current read for authorized owner fails closed with generic 503 (never leaks unbound_ev_id or source_ref!).
    for suffix in ("", "/history"):
        owner_fail = client.get(f"/api/assertions/{assertion_id}{suffix}", headers=alpha_headers)
        _assert_error_response(owner_fail, 503, _INTEGRITY_503)
        assert unbound_ev_id not in owner_fail.text
        assert "secret-foreign" not in owner_fail.text
        _assert_no_store_and_vary(owner_fail)

        # Foreign & anonymous callers STILL get uniform 404 (never 503 oracle!).
        for denied_hdrs in ({}, beta_headers):
            denied = client.get(f"/api/assertions/{assertion_id}{suffix}", headers=denied_hdrs)
            _assert_error_response(denied, 404, _GENERIC_404)
            _assert_no_store_and_vary(denied)

    # Corrupted successor (unbound successor referenced by raw supersede_atomic):
    pred_id = _create_private_assertion(client, proposer="proposer_a", tenant_id=TENANT_ALPHA)
    accept_resp = client.post(
        f"/api/assertions/{pred_id}/decisions",
        json=_decision_payload("Accepted", 1, "accept"),
        headers=_headers(_token("admin", tenant_id=TENANT_ALPHA)),
    )
    assert accept_resp.status_code == 200
    t_before_supersede = accept_resp.json()["event"]["recorded_at"]

    unbound_succ_id = str(uuid4())
    with _assertion_repository_session() as session:
        raw = RelationshipAssertionRepository(session)
        from src.data.relationship_assertion_repository import SupersedeAtomicRequest

        raw.supersede_atomic(
            SupersedeAtomicRequest(
                predecessor_id=pred_id,
                successor_proposal=AssertionProposal(
                    assertion_id=unbound_succ_id,
                    predicate_id="financial.bond.issuer_reference@1",
                    subject_id="AAPL_BOND_2030",
                    object_id="AAPL",
                    method_id="bond.issuer_id.resolution@1",
                    proposition="Unbound successor",
                    effective_from=datetime.now(tz=UTC),
                ),
                proposal_ctx=AuthorityContext(
                    actor_id="proposer_a", roles=frozenset({"proposer"}), policy_version="grac.v1"
                ),
                determination_ctx=AuthorityContext(
                    actor_id="admin", roles=frozenset({"acceptor"}), policy_version="grac.v1"
                ),
                expected_sequence=2,
                rationale="raw supersede",
                accept_rationale="raw accept",
            )
        )
        session.commit()

    # Before supersession: succeeds; after supersession: generic 503 to owner, uniform 404 to non-owner.
    hist_pre = client.get(
        f"/api/assertions/{pred_id}/history", params={"known_at": t_before_supersede}, headers=alpha_headers
    )
    assert hist_pre.status_code == 200
    assert hist_pre.json()["state"] == "Accepted"

    for suffix in ("", "/history"):
        owner_succ_fail = client.get(f"/api/assertions/{pred_id}{suffix}", headers=alpha_headers)
        _assert_error_response(owner_succ_fail, 503, _INTEGRITY_503)
        assert unbound_succ_id not in owner_succ_fail.text
        _assert_no_store_and_vary(owner_succ_fail)
        foreign_succ_fail = client.get(f"/api/assertions/{pred_id}{suffix}", headers=beta_headers)
        _assert_error_response(foreign_succ_fail, 404, _GENERIC_404)


@pytest.mark.unit
def test_bitemporal_bounds_validation_422_and_out_of_bounds_404_carry_cache_headers(client: TestClient) -> None:
    """Malformed datetime returns 422 with cache headers; out-of-bounds bitemporal reads return uniform 404."""
    assertion_id = _create_private_assertion(client)
    owner_headers = _headers(_token("proposer_a"))

    bad_dt = client.get(
        f"/api/assertions/{assertion_id}",
        params={"known_at": "not-a-timestamp"},
        headers={**owner_headers, "Origin": "http://localhost:3000"},
    )
    assert bad_dt.status_code == 422
    _assert_no_store_and_vary(bad_dt, expect_origin=True)

    # Before recorded_at -> uniform 404 (indistinguishable from nonexistent/unauthorized).
    past = (datetime.now(tz=UTC) - timedelta(days=365)).isoformat()
    too_early = client.get(f"/api/assertions/{assertion_id}", params={"known_at": past}, headers=owner_headers)
    _assert_error_response(too_early, 404, _GENERIC_404)
    _assert_no_store_and_vary(too_early)


@pytest.mark.unit
def test_published_edge_explanation_uniform_404_and_no_store_headers_for_unknown_publication(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C6: unknown/unqualified published-edge explanations return uniform 404 with no-store/Vary for all callers."""
    monkeypatch.setenv("PLATFORM_GOVERNANCE_USERNAMES", "admin")
    get_settings.cache_clear()

    for hdrs in (
        {"Origin": "http://localhost:3000"},
        {**_headers(_token("proposer_a")), "Origin": "http://localhost:3000"},
        {**_headers(_token("admin")), "Origin": "http://localhost:3000"},
    ):
        resp = client.get("/api/publications/pub-any/edges/edge-any/explanation", headers=hdrs)
        _assert_error_response(resp, 404, _PUBLICATION_404)
        _assert_no_store_and_vary(resp, expect_origin=True)


@pytest.mark.unit
def test_openapi_declares_optional_bearer_on_get_routes_and_required_on_post_commands(client: TestClient) -> None:
    """OpenAPI accurately expresses optional anonymous/bearer GET security and preserves required POST security."""
    schema = client.get("/openapi.json").json()
    for get_path in (
        "/api/assertions/{assertion_id}",
        "/api/assertions/{assertion_id}/history",
        "/api/publications/{publication_id}/edges/{projection_edge_id}/explanation",
    ):
        assert schema["paths"][get_path]["get"].get("security") == [{"OAuth2PasswordBearer": []}, {}]

    for post_path in (
        "/api/assertions",
        "/api/assertions/{assertion_id}/decisions",
        "/api/assertions/{assertion_id}/supersessions",
    ):
        assert schema["paths"][post_path]["post"].get("security") == [{"OAuth2PasswordBearer": []}]


@pytest.mark.unit
@pytest.mark.parametrize("path_suffix", ["", "/history"], ids=["direct", "history"])
def test_empty_direct_read_scopes_return_uniform_404_before_persistence_resolution(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    path_suffix: str,
) -> None:
    """Anonymous and missing-claim direct/history reads return 404 without touching graph persistence."""
    exp_ts = int((datetime.now(tz=UTC) + timedelta(minutes=10)).timestamp())
    missing_claim_tok = jwt.encode(
        {"sub": "proposer_a", "jti": uuid4().hex, "exp": exp_ts},
        api_auth.SECRET_KEY,
        algorithm=api_auth.ALGORITHM,
    )

    # 1. Fail immediately if URL resolution or session creation is invoked for empty read scopes.
    with monkeypatch.context() as mp:
        mp.setattr(
            assertions_router,
            "_resolve_assertion_persistence_url",
            lambda: pytest.fail("empty read scopes must not resolve graph persistence URL"),
        )
        mp.setattr(
            assertions_router,
            "_assertion_repository_session",
            lambda **_kw: pytest.fail("empty read scopes must not open a repository session"),
        )
        for hdrs in (
            {"Origin": "http://localhost:3000"},
            {**_headers(missing_claim_tok), "Origin": "http://localhost:3000"},
        ):
            resp = client.get(f"/api/assertions/{uuid4()}{path_suffix}", headers=hdrs)
            _assert_error_response(resp, 404, _GENERIC_404)
            _assert_no_store_and_vary(resp, expect_origin=True)

    # 2. When graph persistence is genuinely unconfigured, empty scopes still get uniform 404 while authorized gets 503.
    unconfigured = SimpleNamespace(
        asset_graph_database_url=None,
        database_url=None,
        env="development",
        vercel_env="development",
    )
    monkeypatch.setattr(assertions_router, "get_graph_lifecycle_settings", lambda: unconfigured)

    for hdrs in ({}, _headers(missing_claim_tok)):
        resp = client.get(f"/api/assertions/{uuid4()}{path_suffix}", headers=hdrs)
        _assert_error_response(resp, 404, _GENERIC_404)
        _assert_no_store_and_vary(resp)

    authorized_resp = client.get(
        f"/api/assertions/{uuid4()}{path_suffix}",
        headers={**_headers(_token("proposer_a")), "Origin": "http://localhost:3000"},
    )
    _assert_error_response(authorized_resp, 503, "Graph persistence database not configured")
    _assert_no_store_and_vary(authorized_resp, expect_origin=True)


@pytest.mark.unit
def test_unexpected_get_failures_emit_sanitized_logs_without_leaking_secrets_or_payloads(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unexpected GET persistence and route errors log sanitized structural metadata only."""
    secret_marker = "Bearer top-secret-jwt-value s3://private-bucket/confidential.pdf"
    target_id = str(uuid4())
    auth_headers = {
        **_headers(_token("proposer_a")),
        "Origin": "http://localhost:3000",
        "X-Correlation-ID": "corr-sanitized-500",
    }

    # 1. Persistence/session-mapped unexpected failure with ordinary valid correlation ID.
    with caplog.at_level("ERROR", logger=assertions_router.logger.name), monkeypatch.context() as mp:
        mp.setattr(
            ScopedAssertionRepository,
            "get_as_of_for_scopes",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError(secret_marker)),
        )
        resp_session = client.get(f"/api/assertions/{target_id}", headers=auth_headers)
    _assert_error_response(resp_session, 500, "An internal error occurred. Please try again later.")
    _assert_no_store_and_vary(resp_session, expect_origin=True)
    assert any(
        "error_type=RuntimeError" in rec.getMessage()
        and "route=/api/assertions/{assertion_id}" in rec.getMessage()
        and "correlation_id=corr-sanitized-500" in rec.getMessage()
        for rec in caplog.records
    )
    for rec in caplog.records:
        msg = rec.getMessage()
        assert "top-secret-jwt-value" not in msg
        assert "confidential.pdf" not in msg
        assert target_id not in msg

    # 2. Route-wrapper unexpected failure outside _assertion_repository_session with valid dotted/underscored ID.
    caplog.clear()
    valid_dotted_headers = {**auth_headers, "X-Correlation-ID": "req_01.trace-abc"}
    with caplog.at_level("ERROR", logger=assertions_router.logger.name), monkeypatch.context() as mp:
        mp.setattr(
            assertions_router,
            "resolve_read_authority",
            lambda *_a, **_kw: (_ for _ in ()).throw(ValueError(secret_marker)),
        )
        resp_route = client.get(f"/api/assertions/{target_id}/history", headers=valid_dotted_headers)
    _assert_error_response(resp_route, 500, "An internal error occurred. Please try again later.")
    _assert_no_store_and_vary(resp_route, expect_origin=True)
    assert any(
        "error_type=ValueError" in rec.getMessage()
        and "route=/api/assertions/{assertion_id}/history" in rec.getMessage()
        and "correlation_id=req_01.trace-abc" in rec.getMessage()
        for rec in caplog.records
    )
    for rec in caplog.records:
        msg = rec.getMessage()
        assert "top-secret-jwt-value" not in msg
        assert "confidential.pdf" not in msg
        assert target_id not in msg

    # 3. Missing, oversized (>64 chars), and space/tab-bearing headers via HTTP fall back to neutral "none".
    base_no_corr = {**_headers(_token("proposer_a")), "Origin": "http://localhost:3000"}
    oversized_id = "a" * 65
    http_invalid_headers: list[dict[str, str]] = [
        base_no_corr,
        {**base_no_corr, "X-Correlation-ID": oversized_id},
        {**base_no_corr, "X-Correlation-ID": "bad id with spaces"},
        {**base_no_corr, "X-Correlation-ID": "bad\tid"},
    ]
    for hdrs in http_invalid_headers:
        caplog.clear()
        with caplog.at_level("ERROR", logger=assertions_router.logger.name), monkeypatch.context() as mp:
            mp.setattr(
                assertions_router,
                "resolve_read_authority",
                lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError(secret_marker)),
            )
            resp_bad = client.get(f"/api/assertions/{target_id}", headers=hdrs)
        _assert_error_response(resp_bad, 500, "An internal error occurred. Please try again later.")
        _assert_no_store_and_vary(resp_bad, expect_origin=True)
        assert any("correlation_id=none" in rec.getMessage() for rec in caplog.records)
        for rec in caplog.records:
            msg = rec.getMessage()
            assert oversized_id[:64] not in msg
            assert "bad id" not in msg
            assert "\t" not in msg

    # 4. Direct log-helper verification for embedded control chars (CR/LF/NUL/ESC), non-ASCII, oversized, and None.
    invalid_direct_values: tuple[object, ...] = (
        None,
        "",
        "   ",
        "ok\nforged=1",
        "ok\r\nforged=2",
        "ok\tforged",
        "ok\x00nul",
        "ok\x1b[31mred",
        "corr-\u212a",
        "corr-\u0080",
        "corr-é",
        "a" * 65,
        " corr-leading-space",
    )
    for bad_val in invalid_direct_values:
        caplog.clear()
        fake_req = cast(
            assertions_router.Request,
            SimpleNamespace(
                headers={"x-correlation-id": bad_val} if bad_val is not None else {},
                scope={"route": SimpleNamespace(path="/api/assertions/{assertion_id}")},
            ),
        )
        with caplog.at_level("ERROR", logger=assertions_router.logger.name):
            assertions_router._log_unexpected_read_failure(
                operation="read",
                exc=RuntimeError(secret_marker),
                request=fake_req,
            )
        assert len(caplog.records) == 1
        logged = caplog.records[0].getMessage()
        assert "correlation_id=none" in logged
        assert "\n" not in logged
        assert "\r" not in logged
        assert "\x00" not in logged
        assert "\x1b" not in logged
        assert "forged" not in logged
        assert "top-secret-jwt-value" not in logged

    # Boundary-valid 64-char ASCII correlation ID is preserved verbatim.
    exact_64 = "A" * 64
    assert assertions_router._sanitize_log_correlation_id(exact_64) == exact_64
