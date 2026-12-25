"""Regression tests for NEW-003: non-blocking DB I/O and worker-owned sessions in api/routers/research_runs.py."""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from api.auth import User, get_current_active_user
from api.routers.research_runs import get_research_run_repository
from api.routers.research_runs import router as research_runs_router
from api.tenant_context import TenantContext, get_tenant_context
from src.config.settings import get_settings
from src.data.database import create_engine_from_url
from src.data.research_run_repository import ResearchRunRepository

pytestmark = pytest.mark.unit
_VALID_SHA = "c" * 64


class _BlockingResearchRunRepository(ResearchRunRepository):
    """Repository subclass that records worker thread IDs and blocks on a controlled gate."""

    def __init__(self, engine, *, entered: threading.Event, release: threading.Event) -> None:
        super().__init__(engine)
        self._entered = entered
        self._release = release
        self.block_list = False
        self.thread_ids: list[int] = []

    def create_run(self, payload):
        self.thread_ids.append(threading.get_ident())
        return super().create_run(payload)

    def list_runs(self, **kwargs):
        self.thread_ids.append(threading.get_ident())
        if self.block_list:
            self._entered.set()
            self._release.wait(timeout=5.0)
        return super().list_runs(**kwargs)

    def get_run(self, run_id: str, *, tenant_id: str | None = None):
        self.thread_ids.append(threading.get_ident())
        return super().get_run(run_id, tenant_id=tenant_id)

    def link_assertion(self, run_id: str, assertion_id: str, *, tenant_id: str = "default") -> None:
        self.thread_ids.append(threading.get_ident())
        return super().link_assertion(run_id, assertion_id, tenant_id=tenant_id)

    def list_linked_assertions(self, run_id: str, *, tenant_id: str | None = None) -> list[str]:
        self.thread_ids.append(threading.get_ident())
        return super().list_linked_assertions(run_id, tenant_id=tenant_id)


def _build_app(
    repo: ResearchRunRepository,
    *,
    user: User,
) -> FastAPI:
    app = FastAPI()
    app.include_router(research_runs_router)

    @app.get("/api/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    fake_settings = SimpleNamespace(
        admin_username="admin",
        rebuild_operator_usernames=(),
        analyst_usernames=("alice",),
    )
    app.dependency_overrides[get_research_run_repository] = lambda: repo
    app.dependency_overrides[get_current_active_user] = lambda: user
    app.dependency_overrides[get_tenant_context] = lambda: TenantContext(
        tenant_id="default", actor_id=user.username, isolation_enforced=False
    )
    app.dependency_overrides[get_settings] = lambda: fake_settings
    return app


@pytest.mark.asyncio
async def test_research_runs_blocking_query_does_not_block_independent_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """An independent async request must remain responsive while a research_runs DB query blocks."""
    monkeypatch.setenv("ANALYST_USERNAMES", "alice")
    monkeypatch.delenv("REBUILD_OPERATOR_USERNAMES", raising=False)

    db_file = tmp_path / "research_runs.db"
    engine = create_engine_from_url(f"sqlite:///{db_file}")
    entered = threading.Event()
    release = threading.Event()
    repo = _BlockingResearchRunRepository(engine, entered=entered, release=release)
    repo.ensure_sqlite_schema()

    analyst = User(username="alice", roles=("analyst",))
    app = _build_app(repo, user=analyst)
    event_loop_thread_id = threading.get_ident()

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Create a run and verify DB work ran off the event loop in one worker thread.
            repo.thread_ids.clear()
            create_resp = await client.post(
                "/api/research-runs",
                json={
                    "run_id": "run-nb-001",
                    "domain_id": "financial",
                    "method_id": "filing_extract@1",
                    "input_digest_sha256": _VALID_SHA,
                    "parameters": {"source": "10-K"},
                },
            )
            assert create_resp.status_code == 201
            assert len(repo.thread_ids) == 2
            assert all(tid != event_loop_thread_id for tid in repo.thread_ids)
            # Both create_run and list_linked_assertions executed on the same worker thread.
            assert repo.thread_ids[0] == repo.thread_ids[1]

            # 2. Start a controlled blocking GET /api/research-runs query.
            repo.block_list = True
            slow_task = asyncio.create_task(client.get("/api/research-runs"))
            assert await asyncio.to_thread(entered.wait, 5.0)

            # 3. Independent async request completes promptly while the DB query is still blocked!
            started = time.monotonic()
            ping_resp = await client.get("/api/ping")
            elapsed = time.monotonic() - started
            assert ping_resp.status_code == 200
            assert ping_resp.json() == {"ok": True}
            assert elapsed < 0.25
            assert not slow_task.done()

            # 4. Release the blocked DB query and confirm it returns the persisted row.
            release.set()
            list_resp = await slow_task
            assert list_resp.status_code == 200
            assert list_resp.json()["total"] == 1
            assert list_resp.json()["items"][0]["run_id"] == "run-nb-001"

            # 5. Link assertion and fetch run also execute off the event loop with worker-owned sessions.
            repo.block_list = False
            repo.thread_ids.clear()
            link_resp = await client.post(
                "/api/research-runs/run-nb-001/assertions",
                json={"assertion_id": "assert-nb-1"},
            )
            assert link_resp.status_code == 201
            assert link_resp.json()["linked_assertion_ids"] == ["assert-nb-1"]
            assert len(set(repo.thread_ids)) == 1
            assert repo.thread_ids[0] != event_loop_thread_id

            repo.thread_ids.clear()
            get_resp = await client.get("/api/research-runs/run-nb-001")
            assert get_resp.status_code == 200
            assert get_resp.json()["linked_assertion_ids"] == ["assert-nb-1"]
            assert len(set(repo.thread_ids)) == 1
            assert repo.thread_ids[0] != event_loop_thread_id

            # 6. Negative cases preserved (404 on missing run).
            missing_resp = await client.get("/api/research-runs/does-not-exist")
            assert missing_resp.status_code == 404
    finally:
        release.set()
        engine.dispose()
