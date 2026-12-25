"""Integration tests for NEW-005: ratified shutdown state machine across rebuild & ingestion endpoints."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text

from api import graph_lifecycle
from api.auth import User, get_current_rebuild_operator_user
from api.graph_lifecycle import (
    GraphRuntimeLifecycleState,
    RuntimeShuttingDownError,
    begin_drain,
    begin_rebuild,
    begin_shutdown,
    complete_shutdown,
    get_runtime_lifecycle_state,
    reset_graph,
    restart_runtime,
)
from api.graph_lifecycle_providers import AuthoritativeGraphUnavailableError
from api.resource_authority import AuthenticatedCommandPrincipal, get_primary_command_principal
from api.routers import graph_admin as graph_admin_router_module
from api.routers import ingestion as ingestion_router_module
from api.routers.graph_admin import router as graph_admin_router
from api.routers.ingestion import get_airlock_staging_repository
from api.routers.ingestion import router as ingestion_router
from api.tenant_context import TenantContext, get_tenant_context
from src.config.settings import get_settings
from src.data.database import create_engine_from_url
from src.data.resource_authority import bind_tenant_identity_authority
from src.data.tenant_identity_authority import insert_transition
from src.ingestion.staging_repository import AirlockStagingRepository
from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

pytestmark = pytest.mark.integration
_TENANT_ID = "tid_" + "5" * 32
_SHA_1 = "1" * 64
_SHA_2 = "2" * 64


@pytest.fixture(autouse=True)
def _reset_lifecycle() -> Iterator[None]:
    reset_graph()
    yield
    reset_graph()


def _staging_payload(delivery_key: str, sha: str) -> dict[str, object]:
    return {
        "delivery_key": delivery_key,
        "raw_packet_sha256": sha,
        "source_id": "feed_alpha",
        "payload_metadata": {},
    }


def _build_shutdown_test_app(
    staging_repo: AirlockStagingRepository,
    *,
    monkeypatch: pytest.MonkeyPatch,
) -> FastAPI:
    monkeypatch.setenv("ANALYST_USERNAMES", "alice")
    monkeypatch.setenv("REBUILD_OPERATOR_USERNAMES", "alice")

    user = User(username="alice", roles=("admin", "operator", "analyst"))
    principal = AuthenticatedCommandPrincipal(
        user=user,
        verified_tenant_claim=_TENANT_ID,
        jti="jti-shutdown-test",
        exp=9999999999,
    )
    fake_settings = SimpleNamespace(
        admin_username="alice",
        rebuild_operator_usernames=("alice",),
        analyst_usernames=("alice",),
        use_real_data_fetcher=False,
    )

    monkeypatch.setattr(ingestion_router_module, "get_settings", lambda: fake_settings)
    monkeypatch.setattr(graph_admin_router_module, "get_graph_lifecycle_settings", lambda: fake_settings)

    app = FastAPI()
    app.include_router(graph_admin_router)
    app.include_router(ingestion_router)
    app.dependency_overrides[get_current_rebuild_operator_user] = lambda: user
    app.dependency_overrides[get_tenant_context] = lambda: TenantContext(
        tenant_id=_TENANT_ID, actor_id="alice", isolation_enforced=True
    )
    app.dependency_overrides[get_primary_command_principal] = lambda: principal
    app.dependency_overrides[get_airlock_staging_repository] = lambda: staging_repo
    app.dependency_overrides[get_settings] = lambda: fake_settings
    return app


def _setup_t1_harness(tmp_path) -> T1CustodyHarness:
    harness = T1CustodyHarness(tmp_path / "t1_shutdown")
    with harness.engine.begin() as db:
        insert_transition(
            db, "tenant_identity_registry", {"tenant_id": _TENANT_ID, "registration_ref": "shutdown-test"}
        )
    _, p_alice = harness.register_human("alice")
    harness.grant(_TENANT_ID, p_alice, ref="g-alice")
    harness.publish_checkpoint()
    return harness


def test_shutdown_state_machine_never_implicitly_revived() -> None:
    """SHUTTING_DOWN and STOPPED must reject begin_rebuild() and get_graph() without reviving state."""
    begin_drain()
    assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.SHUTTING_DOWN

    with pytest.raises(RuntimeShuttingDownError):
        begin_rebuild()
    assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.SHUTTING_DOWN

    with pytest.raises(AuthoritativeGraphUnavailableError):
        graph_lifecycle.get_graph()
    assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.SHUTTING_DOWN

    complete_shutdown()
    assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.STOPPED

    with pytest.raises(RuntimeShuttingDownError):
        begin_rebuild()
    assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.STOPPED

    with pytest.raises(AuthoritativeGraphUnavailableError):
        graph_lifecycle.get_graph()
    assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.STOPPED

    # Explicit restart transitions STOPPED -> UNINITIALIZED and permits legitimate initialization.
    restart_runtime()
    assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.UNINITIALIZED
    begin_rebuild()
    assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.REBUILDING


@pytest.mark.asyncio
async def test_drain_before_admission_denies_rebuild_and_ingestion_with_zero_db_mutation(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Authorized rebuild and ingestion endpoints return 503 during SHUTTING_DOWN/STOPPED with zero DB rows."""
    db_path = tmp_path / "shutdown_staging.db"
    engine = create_engine_from_url(f"sqlite:///{db_path}")
    staging_repo = AirlockStagingRepository(engine)
    staging_repo.ensure_sqlite_schema()
    app = _build_shutdown_test_app(staging_repo, monkeypatch=monkeypatch)

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for enter_state, expected_state in (
                (begin_drain, GraphRuntimeLifecycleState.SHUTTING_DOWN),
                (begin_shutdown, GraphRuntimeLifecycleState.STOPPED),
            ):
                enter_state()
                assert get_runtime_lifecycle_state() == expected_state

                rebuild_resp = await client.post("/api/graph/rebuild", headers={"Idempotency-Key": "k-drain-1"})
                assert rebuild_resp.status_code == 503
                assert rebuild_resp.headers.get("cache-control") == "no-store"
                assert get_runtime_lifecycle_state() == expected_state

                stage_resp = await client.post(
                    "/api/ingestion/staging",
                    json=_staging_payload("dk-denied-1", _SHA_1),
                )
                assert stage_resp.status_code == 503
                assert get_runtime_lifecycle_state() == expected_state

                batch_resp = await client.post("/api/ingestion/batches", json={"items": []})
                assert batch_resp.status_code == 503
                assert get_runtime_lifecycle_state() == expected_state

            # Verify committed DB state has ZERO staging rows.
            with engine.connect() as conn:
                row_count = conn.execute(text("SELECT COUNT(*) FROM airlock_staging_items")).scalar_one()
            assert row_count == 0
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_already_admitted_operation_completes_while_subsequent_retry_is_denied_and_restart_works(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Already-admitted bounded staging op commits cleanly during drain; subsequent ops fail 503; restart recovers."""
    db_path = tmp_path / "inflight_staging.db"
    engine = create_engine_from_url(f"sqlite:///{db_path}")
    entered = threading.Event()
    release = threading.Event()
    gate_armed = True

    class _GatedStagingRepository(AirlockStagingRepository):
        def stage_item(self, create_req, *, tenant_binding):
            nonlocal gate_armed
            if gate_armed:
                gate_armed = False
                entered.set()
                release.wait(timeout=5.0)
            return super().stage_item(create_req, tenant_binding=tenant_binding)

    staging_repo = _GatedStagingRepository(engine)
    staging_repo.ensure_sqlite_schema()
    harness = _setup_t1_harness(tmp_path)
    app = _build_shutdown_test_app(staging_repo, monkeypatch=monkeypatch)

    try:
        with bind_tenant_identity_authority(harness.config()):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                # 1. Admit first staging operation before drain starts.
                admitted_task = asyncio.create_task(
                    client.post("/api/ingestion/staging", json=_staging_payload("dk-admitted-1", _SHA_1))
                )
                assert await asyncio.to_thread(entered.wait, 5.0)

                # 2. Transition to SHUTTING_DOWN while first op is in flight.
                begin_drain()
                assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.SHUTTING_DOWN

                # 3. Subsequent admission / retry during drain is immediately denied with 503.
                denied_resp = await client.post(
                    "/api/ingestion/staging",
                    json=_staging_payload("dk-after-drain-2", _SHA_2),
                )
                assert denied_resp.status_code == 503

                # 4. Allow already-admitted operation to finish and commit cleanly.
                release.set()
                admitted_resp = await admitted_task
                assert admitted_resp.status_code == 200
                assert admitted_resp.json()["delivery_key"] == "dk-admitted-1"

                # Committed DB state contains ONLY the already-admitted row.
                with engine.connect() as conn:
                    keys = [
                        r[0]
                        for r in conn.execute(
                            text("SELECT delivery_key FROM airlock_staging_items ORDER BY delivery_key")
                        )
                    ]
                assert keys == ["dk-admitted-1"]

                # 5. Finalize shutdown -> STOPPED -> explicit restart -> legitimate operation succeeds again.
                complete_shutdown()
                assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.STOPPED
                restart_runtime()
                assert get_runtime_lifecycle_state() == GraphRuntimeLifecycleState.UNINITIALIZED

                after_restart = await client.post(
                    "/api/ingestion/staging",
                    json=_staging_payload("dk-after-restart-3", _SHA_2),
                )
                assert after_restart.status_code == 200
                assert after_restart.json()["delivery_key"] == "dk-after-restart-3"
    finally:
        release.set()
        harness.close()
        engine.dispose()
