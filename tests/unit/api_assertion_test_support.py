"""Shared fixtures and request builders for focused governed assertion API tests."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from api.auth import UserRepository, create_access_token, get_password_hash
from api.main import app
from api.routers import assertions as assertions_router
from api.services import relationship_index as relationship_index_service
from src.config.settings import get_settings
from src.data.database import create_engine_from_url, init_db
from src.data.resource_authority import (
    ResourceAuthorityScope,
    authorize_human_principal,
    bind_tenant_identity_authority,
    mint_tenant_authority_scope,
)
from src.data.tenant_identity_authority import insert_transition
from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

UTC = timezone.utc
TEST_TENANT_ID = "tid_" + "e" * 32
TENANT_ALPHA = "tid_" + "a" * 32
TENANT_BETA = "tid_" + "b" * 32
TENANT_GAMMA = "tid_" + "c" * 32
TEST_TENANT_BINDINGS = f"admin:{TEST_TENANT_ID},proposer_a:{TEST_TENANT_ID},proposer_b:{TEST_TENANT_ID}"
_ACTIVE_HARNESS: T1CustodyHarness | None = None


@contextmanager
def _bind_synthetic_tenants(
    tmp_path: Path, grants: dict[str, str], *, name: str = "t1_custom"
) -> Iterator[T1CustodyHarness]:
    """Bind a verified T1 synthetic custody authority for explicit username -> tenant_id grants."""
    global _ACTIVE_HARNESS
    harness = T1CustodyHarness(tmp_path / name)
    previous = _ACTIVE_HARNESS
    try:
        with harness.engine.begin() as db:
            for tenant_id in sorted(set(grants.values())):
                insert_transition(
                    db,
                    "tenant_identity_registry",
                    {"tenant_id": tenant_id, "registration_ref": f"reg-{tenant_id[-6:]}"},
                )
        for username, tenant_id in grants.items():
            _, principal_id = harness.register_human(username)
            harness.grant(tenant_id, principal_id, ref=f"grant-{username}-{tenant_id[-6:]}")
        harness.publish_checkpoint()
        _ACTIVE_HARNESS = harness
        with bind_tenant_identity_authority(harness.config()):
            yield harness
    finally:
        _ACTIVE_HARNESS = previous
        harness.close()


def _mint_tenant_scope(
    *,
    tenant_id: str,
    principal_id: str,
    classification_source: str,
) -> ResourceAuthorityScope:
    """Mint a verified tenant-private ResourceAuthorityScope through the active T1 custody harness."""
    assert _ACTIVE_HARNESS is not None, "T1 custody harness is not bound"
    verified = authorize_human_principal(
        principal_id,
        expected_tenant_id=tenant_id,
        config=_ACTIVE_HARNESS.config(),
    )
    return mint_tenant_authority_scope(
        verified,
        principal_id=principal_id,
        classification_source=classification_source,
    )


class _AssertionStoreState:
    """Hold the URL of the module-owned assertion test store."""

    database_url: str | None = None


_assertion_store = _AssertionStoreState()


def _iso_now() -> str:
    """Return a current UTC instant in API-compatible form."""
    return datetime.now(tz=UTC).isoformat()


def _token(username: str, *, tenant_id: str = TEST_TENANT_ID) -> str:
    """Create a bearer token for a seeded test principal with an explicit tenant binding."""
    return create_access_token({"sub": username, "tenant_id": tenant_id})


def _headers(token: str) -> dict[str, str]:
    """Build authorization headers for one API request."""
    return {"Authorization": f"Bearer {token}"}


def _supersession_headers(reviewer_token: str, proposer_token: str) -> dict[str, str]:
    """Build reviewer and distinct proposer authorization headers."""
    headers = _headers(reviewer_token)
    headers["X-Proposal-Authorization"] = f"Bearer {proposer_token}"
    return headers


def _proposal_payload(assertion_id: str) -> dict[str, object]:
    """Build a valid governed assertion proposal payload."""
    return {
        "assertion_id": assertion_id,
        "predicate_id": "financial.bond.issuer_reference@1",
        "subject_id": "AAPL_BOND_2030",
        "object_id": "AAPL",
        "method_id": "bond.issuer_id.resolution@1",
        "proposition": "Bond issuer_id references AAPL",
        "effective_from": _iso_now(),
    }


def _decision_payload(to_state: str, expected_sequence: int, rationale: str) -> dict[str, object]:
    """Build a lifecycle decision payload."""
    return {"to_state": to_state, "expected_sequence": expected_sequence, "rationale": rationale}


def _assert_error_response(response: Response, status_code: int, detail: str) -> None:
    """Assert the bounded JSON error contract for one API response."""
    assert response.status_code == status_code
    assert response.json() == {"detail": detail}


def _reset_assertion_persistence_runtime() -> None:
    """Discard the process-wide cached assertion engine between test modules."""
    with assertions_router._assertion_persistence_lock:
        runtime = assertions_router._assertion_persistence_runtime
        engine = runtime.engine
        runtime.url = None
        runtime.engine = None
        runtime.session_factory = None
        if engine is not None:
            engine.dispose()


@pytest.fixture(scope="module", autouse=True)
def initialize_assertion_store(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Initialize a module-isolated assertion store matching application startup."""
    database_path: Path = tmp_path_factory.mktemp("assertion-store") / "assertions.db"
    _assertion_store.database_url = f"sqlite:///{database_path.as_posix()}"
    _reset_assertion_persistence_runtime()
    engine = create_engine_from_url(_assertion_store.database_url)
    try:
        init_db(engine)
        from src.data.database import create_session_factory, session_scope
        from src.data.repository import AssetGraphRepository
        from src.data.sample_data import create_sample_database

        session_factory = create_session_factory(engine)
        with session_scope(session_factory) as session:
            AssetGraphRepository(session).save_graph(create_sample_database())
        yield
    finally:
        _reset_assertion_persistence_runtime()
        _assertion_store.database_url = None
        engine.dispose()


@pytest.fixture(autouse=True)
def configure_graph_persistence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Bind focused API tests to the durable test graph database and synthetic T1 custody authority."""
    relationship_index_service._load_contract_predicates.cache_clear()
    relationship_index_service.invalidate_governed_relationship_index_cache()

    if _assertion_store.database_url is None:
        raise RuntimeError("isolated assertion store is not initialized")
    database_url = _assertion_store.database_url
    settings = SimpleNamespace(
        asset_graph_database_url=database_url,
        database_url=None,
        vercel_env=None,
    )

    monkeypatch.setenv("TENANT_USER_BINDINGS", TEST_TENANT_BINDINGS)
    monkeypatch.setenv("ANALYST_USERNAMES", "proposer_a,proposer_b")
    get_settings.cache_clear()
    monkeypatch.setattr(
        assertions_router,
        "get_graph_lifecycle_settings",
        lambda: settings,
    )
    monkeypatch.setattr(
        relationship_index_service,
        "get_graph_lifecycle_settings",
        lambda: settings,
    )

    from src.data.resource_authority import _BOUND_AUTHORITY_CONFIG

    if _BOUND_AUTHORITY_CONFIG.get() is not None:
        yield
        return

    with _bind_synthetic_tenants(
        tmp_path,
        {"admin": TEST_TENANT_ID, "proposer_a": TEST_TENANT_ID, "proposer_b": TEST_TENANT_ID},
        name="t1_assertion_auth",
    ):
        yield


@pytest.fixture
def client() -> TestClient:
    """Return a FastAPI test client."""
    return TestClient(app)


@pytest.fixture(autouse=True)
def seed_users() -> Iterator[None]:
    """Create the principals used by protected assertion API tests."""
    repository = UserRepository()
    existing_admin = repository.get_user("admin")
    for username in ("admin", "proposer_a", "proposer_b"):
        repository.create_or_update_user(
            username=username,
            hashed_password=get_password_hash(f"{username}-pw"),
            user_profile={"is_disabled": False},
        )
    yield
    if existing_admin is not None:
        repository.create_or_update_user(
            username="admin",
            hashed_password=existing_admin.hashed_password,
            user_profile=cast(
                UserRepository.UserProfile,
                {
                    "user_email": existing_admin.email,
                    "user_full_name": existing_admin.full_name,
                    "is_disabled": existing_admin.disabled,
                },
            ),
        )
    else:
        from api.auth import seed_credentials_from_settings
        from src.config.settings import load_settings

        seed_credentials_from_settings(repository, load_settings())
