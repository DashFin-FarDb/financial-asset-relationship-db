# ruff: noqa: S101
"""Restricted-PostgreSQL-login qualification tests for Audit Objective 3 supersession proposer RBAC.

Proves end-to-end against an attested disposable PostgreSQL 16 cluster with real
capability-role separation (``fardb_runtime_auth`` / ``fardb_runtime_graph`` /
``fardb_runtime_coordination``) and separate restricted logins (``fardb_login_auth``,
``fardb_login_graph``, and ``fardb_login_coordination``):
- Viewer-denial on ``POST /api/assertions/{id}/supersessions`` with default env unset
  (HTTP 403, zero durable mutations across all 10 GRAC + authority tables).
- Permitted-role (``operator`` and ``analyst``) + distinct ``admin`` determiner
  supersession succeeding (HTTP 200) under restricted PostgreSQL logins.
- Concurrent supersession races (viewer + permitted proposer, and two concurrent
  permitted proposers against the same accepted predecessor) proving exactly one
  intended supersession commits and zero unauthorized mutations occur.
"""

from __future__ import annotations

import contextvars
import logging
import os
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from api import database as api_database
from api.auth import create_access_token, get_password_hash
from api.main import app
from api.metrics import AUTH_ACCESS_DENIED_TOTAL
from api.routers import assertions as assertions_router
from src.config.settings import get_settings
from src.data.database import (
    RUNTIME_CAPABILITY_ROLES,
    create_session_factory,
    verify_database_schema,
    verify_runtime_database_authority,
)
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
    _reset_assertion_persistence_runtime,
    _supersession_headers,
)

pytestmark = pytest.mark.integration

_TENANT_ALPHA = "tid_" + "1" * 32
_TEN_TABLES: tuple[str, ...] = (*GRAC_TABLE_NAMES, "asset_relationships", *RESOURCE_AUTHORITY_TABLE_NAMES)
_PG_CONNECT_ARGS = {"connect_timeout": 5, "options": "-c statement_timeout=15000 -c lock_timeout=10000"}
_UTC = timezone.utc
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _PgQualificationEnv:
    """Disposable PostgreSQL database names, target URLs, and restricted runtime URLs."""

    base_url: str
    use_attested_harness: bool
    auth_db_name: str
    graph_db_name: str
    coord_db_name: str
    auth_target_url: str
    graph_target_url: str
    coord_target_url: str
    auth_runtime_url: str
    graph_runtime_url: str
    coord_runtime_url: str
    created_dbs: tuple[str, ...]
    created_logins: tuple[str, ...]


def _resolve_disposable_postgres_target() -> tuple[str, bool] | None:
    """Return ``(admin_url, use_attested_harness)`` when a disposable PostgreSQL target is configured."""
    if os.environ.get("FARDB_EPHEMERAL_POSTGRES_LEDGER_TESTS") == "1":
        val = (os.environ.get("FARDB_EPHEMERAL_POSTGRES_URL") or "").strip()
        if not val:
            pytest.fail("FARDB_EPHEMERAL_POSTGRES_URL is required when FARDB_EPHEMERAL_POSTGRES_LEDGER_TESTS=1")
        from scripts.postgresql_ledger import PlannedTarget, assert_profile_write_allowed
        from tests.integration.postgresql_disposable_cluster import attested_connection

        target = PlannedTarget(
            logical_targets=("graph",),
            profile="graph",
            lineage="fresh-v1",
            execution_class="loopback",
            fingerprint="0" * 64,
            database_url=val,
        )
        assert_profile_write_allowed(target)
        with attested_connection(val):
            pass
        return val, True

    standalone = (os.environ.get("FARDB_OBJ3_DISPOSABLE_PG_URL") or "").strip()
    if not standalone:
        return None
    if os.environ.get("FARDB_OBJ3_DISPOSABLE_PG_OPT_IN") != "1":
        pytest.fail(
            "FARDB_OBJ3_DISPOSABLE_PG_OPT_IN=1 is required when FARDB_OBJ3_DISPOSABLE_PG_URL is set "
            "to confirm destructive DDL against a disposable loopback PostgreSQL instance"
        )
    from tests.integration.postgresql_disposable_cluster import validate_effective_loopback_url

    validate_effective_loopback_url(standalone)
    return standalone, False


def _replace_db_name(base_url: str, db_name: str) -> str:
    """Return a PostgreSQL URL targeting ``db_name`` on the same attested loopback server."""
    parts = urlsplit(base_url)
    return urlunsplit((parts.scheme, parts.netloc, f"/{db_name}", parts.query, parts.fragment))


def _runtime_login_url(target_url: str, username: str, password: str) -> str:
    """Build a PostgreSQL URL authenticating as a restricted runtime login."""
    parts = urlsplit(target_url)
    host = parts.hostname or "127.0.0.1"
    port = f":{parts.port}" if parts.port is not None else ""
    return urlunsplit((parts.scheme, f"{username}:{password}@{host}{port}", parts.path, parts.query, parts.fragment))


def _open_admin_connection(url: str, *, use_attested_harness: bool):
    """Open an admin psycopg2 connection via the attested harness or validated loopback URL."""
    import psycopg2

    from tests.integration.postgresql_disposable_cluster import connect_owned_attested

    return connect_owned_attested(url) if use_attested_harness else psycopg2.connect(url, connect_timeout=5)


def _apply_profile_sql_directly(target_url: str, manifest: object, profile: str) -> None:
    """Apply the exact manifest SQL migrations for ``profile`` directly to a disposable loopback database."""
    import psycopg2

    migrations = manifest.migrations_for_profile(profile)  # type: ignore[attr-defined]
    conn = psycopg2.connect(target_url, connect_timeout=5)
    try:
        with conn, conn.cursor() as cur:
            for migration in migrations:
                cur.execute(migration.path.read_text(encoding="utf-8"))
    finally:
        conn.close()


def _bootstrap_pg_environment(base_url: str, *, use_attested_harness: bool) -> _PgQualificationEnv:
    """Bootstrap capability roles, three disposable DBs, three restricted logins, and ledger profiles."""
    from psycopg2 import sql

    from scripts.postgresql_ledger import PlannedTarget, apply_profile_to_database, load_and_validate_manifest
    from tests.integration.postgresql_disposable_cluster import (
        ContainerCliRunner,
        execute_capability_bootstrap,
        record_created_role,
    )

    manifest = load_and_validate_manifest()
    suffix = uuid4().hex[:10]
    auth_db_name = f"obj3_auth_{suffix}"
    graph_db_name = f"obj3_graph_{suffix}"
    coord_db_name = f"obj3_coord_{suffix}"
    auth_login = "fardb_login_auth"
    graph_login = "fardb_login_graph"
    coord_login = "fardb_login_coordination"
    auth_pw = f"obj3-auth-{uuid4().hex}"
    graph_pw = f"obj3-graph-{uuid4().hex}"
    coord_pw = f"obj3-coord-{uuid4().hex}"

    auth_target_url = _replace_db_name(base_url, auth_db_name)
    graph_target_url = _replace_db_name(base_url, graph_db_name)
    coord_target_url = _replace_db_name(base_url, coord_db_name)

    created_dbs: list[str] = []
    created_logins: list[str] = []
    try:
        admin_conn = _open_admin_connection(base_url, use_attested_harness=use_attested_harness)
        admin_conn.autocommit = True
        try:
            with admin_conn.cursor() as cur:
                cur.execute(
                    "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
                    (["fardb_runtime_auth", "fardb_runtime_graph", "fardb_runtime_coordination"],),
                )
                preexisting = {row[0] for row in cur.fetchall()}
                execute_capability_bootstrap(cur, target_database_url=base_url)
                cur.execute(
                    "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
                    (["fardb_runtime_auth", "fardb_runtime_graph", "fardb_runtime_coordination"],),
                )
                for (role_name,) in cur.fetchall():
                    if use_attested_harness and role_name not in preexisting:
                        record_created_role(admin_conn, role_name, canonical_test_role=True)

                for db_name in (auth_db_name, graph_db_name, coord_db_name):
                    cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
                    created_dbs.append(db_name)

                for login_name, pw, capability_role in (
                    (auth_login, auth_pw, "fardb_runtime_auth"),
                    (graph_login, graph_pw, RUNTIME_CAPABILITY_ROLES["graph"]),
                    (coord_login, coord_pw, RUNTIME_CAPABILITY_ROLES["coordination"]),
                ):
                    cur.execute(
                        sql.SQL(
                            "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                            "NOBYPASSRLS NOREPLICATION PASSWORD %s"
                        ).format(sql.Identifier(login_name)),
                        (pw,),
                    )
                    created_logins.append(login_name)
                    if use_attested_harness:
                        record_created_role(admin_conn, login_name, canonical_test_role=True)
                    cur.execute(
                        sql.SQL("GRANT {} TO {}").format(
                            sql.Identifier(capability_role),
                            sql.Identifier(login_name),
                        )
                    )
        finally:
            admin_conn.close()

        for profile_name, target_url in (
            ("auth", auth_target_url),
            ("graph", graph_target_url),
            ("coordination", coord_target_url),
        ):
            if use_attested_harness:
                planned = PlannedTarget(
                    logical_targets=(profile_name,),
                    profile=profile_name,
                    lineage="fresh-v1",
                    execution_class="loopback",
                    fingerprint="0" * 64,
                    database_url=target_url,
                )
                with ContainerCliRunner(target_url) as runner:
                    apply_profile_to_database(planned, manifest, runner=runner)
            else:
                _apply_profile_sql_directly(target_url, manifest, profile_name)
    except BaseException:
        try:
            _drop_disposable_resources(
                base_url,
                created_dbs,
                created_logins,
                use_attested_harness=use_attested_harness,
            )
        except Exception:
            _LOGGER.warning("Failed to clean up partially created disposable PostgreSQL resources", exc_info=True)
        raise

    return _PgQualificationEnv(
        base_url=base_url,
        use_attested_harness=use_attested_harness,
        auth_db_name=auth_db_name,
        graph_db_name=graph_db_name,
        coord_db_name=coord_db_name,
        auth_target_url=auth_target_url,
        graph_target_url=graph_target_url,
        coord_target_url=coord_target_url,
        auth_runtime_url=_runtime_login_url(auth_target_url, auth_login, auth_pw),
        graph_runtime_url=_runtime_login_url(graph_target_url, graph_login, graph_pw),
        coord_runtime_url=_runtime_login_url(coord_target_url, coord_login, coord_pw),
        created_dbs=tuple(created_dbs),
        created_logins=tuple(created_logins),
    )


def _seed_auth_users(env: _PgQualificationEnv) -> None:
    """Seed test credentials as the migration owner before binding the read-only auth runtime login."""
    seed_conn = _open_admin_connection(env.auth_target_url, use_attested_harness=env.use_attested_harness)
    try:
        with seed_conn, seed_conn.cursor() as cur:
            for username in ("admin", "operator_alpha", "proposer_a", "viewer_alpha"):
                cur.execute(
                    "INSERT INTO user_credentials (username, email, full_name, hashed_password, disabled) "
                    "VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT (username) DO UPDATE SET hashed_password = EXCLUDED.hashed_password, disabled = 0",
                    (username, None, None, get_password_hash(f"{username}-pg-pw"), 0),
                )
    finally:
        seed_conn.close()


def _drop_disposable_resources(
    base_url: str,
    created_dbs: Sequence[str],
    created_logins: Sequence[str],
    *,
    use_attested_harness: bool,
) -> None:
    """Drop disposable qualification databases and restricted logins created by this test."""
    if not created_dbs and not created_logins:
        return
    from psycopg2 import sql

    from tests.integration.postgresql_disposable_cluster import owned_role_oid

    cleanup_conn = _open_admin_connection(base_url, use_attested_harness=use_attested_harness)
    cleanup_conn.autocommit = True
    try:
        with cleanup_conn.cursor() as cur:
            for db_name in created_dbs:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid()",
                    (db_name,),
                )
                cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))
            for login_name in created_logins:
                if not use_attested_harness or owned_role_oid(login_name) is not None:
                    cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(login_name)))
    finally:
        cleanup_conn.close()


def _cleanup_pg_environment(env: _PgQualificationEnv, *, test_failed: bool) -> None:
    """Drop disposable qualification databases and restricted logins."""
    try:
        _drop_disposable_resources(
            env.base_url,
            env.created_dbs,
            env.created_logins,
            use_attested_harness=env.use_attested_harness,
        )
    except Exception:
        if not test_failed:
            raise


def _ten_table_snapshot(sf: sessionmaker[Session]) -> dict[str, list[tuple[object, ...]]]:
    """Capture complete durable rows across all 7 GRAC tables, asset_relationships, and both authority registries."""
    metadata = RelationshipAssertionORM.metadata
    with sf() as session:
        return {
            name: [
                tuple(row)
                for row in session.execute(
                    select(metadata.tables[name]).order_by(*metadata.tables[name].primary_key.columns)
                ).all()
            ]
            for name in _TEN_TABLES
        }


def _tenant_token(username: str, tenant_id: str = _TENANT_ALPHA) -> str:
    """Mint a JWT bearer token bound to a specific canonical tenant_id."""
    return create_access_token({"sub": username, "tenant_id": tenant_id})


def _create_accepted_assertion(
    client: TestClient,
    *,
    proposer_token: str,
    reviewer_token: str,
    tenant_id: str = _TENANT_ALPHA,
) -> str:
    """Create and accept a tenant-private predecessor assertion ready for supersession."""
    assertion_id = str(uuid4())
    proposal_body: dict[str, object] = {**_proposal_payload(assertion_id), "resource_class": "tenant_private"}
    decision_body: dict[str, object] = {
        **_decision_payload("Accepted", 1, "Accept predecessor"),
        "resource_class": "tenant_private",
    }
    proposer_headers = {**_headers(proposer_token), "X-Tenant-ID": tenant_id}
    reviewer_headers = {**_headers(reviewer_token), "X-Tenant-ID": tenant_id}

    created = client.post("/api/assertions", json=proposal_body, headers=proposer_headers)
    assert created.status_code == 200, f"Predecessor creation failed: {created.status_code} {created.text}"
    accepted = client.post(
        f"/api/assertions/{assertion_id}/decisions",
        json=decision_body,
        headers=reviewer_headers,
    )
    assert accepted.status_code == 200, f"Predecessor acceptance failed: {accepted.status_code} {accepted.text}"
    return assertion_id


def _supersede_body(successor_id: str, rationale: str) -> dict[str, object]:
    """Build a valid tenant-private supersession request payload."""
    return {
        "expected_sequence": 2,
        "rationale": rationale,
        "accept_rationale": f"Accept: {rationale}",
        "successor_proposal": {
            **_proposal_payload(successor_id),
            "effective_from": datetime.now(tz=_UTC).isoformat(),
        },
    }


def _run_concurrent_pair(
    left_fn: Callable[[Barrier], tuple[int, dict[str, object]]],
    right_fn: Callable[[Barrier], tuple[int, dict[str, object]]],
) -> tuple[tuple[int, dict[str, object]], tuple[int, dict[str, object]]]:
    """Execute two HTTP supersession calls simultaneously behind a 2-party barrier."""
    barrier = Barrier(2)
    left_ctx = contextvars.copy_context()
    right_ctx = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=2) as pool:
        left_fut = pool.submit(left_ctx.run, left_fn, barrier)
        right_fut = pool.submit(right_ctx.run, right_fn, barrier)
        return left_fut.result(timeout=30), right_fut.result(timeout=30)


def _make_concurrent_supersession_worker(
    predecessor_id: str,
    admin_tok: str,
    proposer_jwt: str,
    successor_id: str,
    rationale: str,
) -> Callable[[Barrier], tuple[int, dict[str, object]]]:
    """Build a barrier-synchronized worker that posts one supersession request via TestClient."""

    def _worker(barrier: Barrier) -> tuple[int, dict[str, object]]:
        with TestClient(app) as thread_client:
            barrier.wait(timeout=10)
            resp = thread_client.post(
                f"/api/assertions/{predecessor_id}/supersessions",
                json=_supersede_body(successor_id, rationale),
                headers={**_supersession_headers(admin_tok, proposer_jwt), "X-Tenant-ID": _TENANT_ALPHA},
            )
            return resp.status_code, resp.json()

    return _worker


def _verify_viewer_denial_and_permitted_roles(
    client: TestClient,
    graph_sf: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    tokens: dict[str, str],
) -> None:
    """Verify viewer fails closed (403, zero durable mutations) and operator/analyst succeed (200)."""
    pred_a = _create_accepted_assertion(client, proposer_token=tokens["operator"], reviewer_token=tokens["admin"])
    before_a = _ten_table_snapshot(graph_sf)
    denied_before = AUTH_ACCESS_DENIED_TOTAL.labels(
        required_role="analyst"
    )._value.get()  # pylint: disable=protected-access

    viewer_resp = client.post(
        f"/api/assertions/{pred_a}/supersessions",
        json=_supersede_body(str(uuid4()), "PG viewer denial attempt"),
        headers={**_supersession_headers(tokens["admin"], tokens["viewer"]), "X-Tenant-ID": _TENANT_ALPHA},
    )
    assert viewer_resp.status_code == 403
    assert "analyst, operator, or admin role required" in viewer_resp.json()["detail"]
    assert (
        AUTH_ACCESS_DENIED_TOTAL.labels(required_role="analyst")._value.get() == denied_before + 1
    )  # pylint: disable=protected-access
    assert _ten_table_snapshot(graph_sf) == before_a

    # Permitted operator proposer + distinct admin determiner succeeds (HTTP 200).
    succ_op = str(uuid4())
    op_resp = client.post(
        f"/api/assertions/{pred_a}/supersessions",
        json=_supersede_body(succ_op, "PG operator permitted supersession"),
        headers={**_supersession_headers(tokens["admin"], tokens["operator"]), "X-Tenant-ID": _TENANT_ALPHA},
    )
    assert op_resp.status_code == 200, f"Operator supersession failed: {op_resp.status_code} {op_resp.text}"
    assert op_resp.json()["state"] == "Superseded"
    with graph_sf() as session:
        binding = session.get(AssertionResourceAuthorityORM, succ_op)
        assert binding is not None
        assert (binding.resource_class, binding.owner_tenant_id, binding.classified_by) == (
            "tenant_private",
            _TENANT_ALPHA,
            "operator_alpha",
        )

    # Permitted analyst proposer + distinct admin determiner succeeds (HTTP 200).
    monkeypatch.setenv("ANALYST_USERNAMES", "proposer_a")
    get_settings.cache_clear()
    pred_b = _create_accepted_assertion(client, proposer_token=tokens["analyst"], reviewer_token=tokens["admin"])
    succ_analyst = str(uuid4())
    analyst_resp = client.post(
        f"/api/assertions/{pred_b}/supersessions",
        json=_supersede_body(succ_analyst, "PG analyst permitted supersession"),
        headers={**_supersession_headers(tokens["admin"], tokens["analyst"]), "X-Tenant-ID": _TENANT_ALPHA},
    )
    assert (
        analyst_resp.status_code == 200
    ), f"Analyst supersession failed: {analyst_resp.status_code} {analyst_resp.text}"
    assert analyst_resp.json()["state"] == "Superseded"
    with graph_sf() as session:
        binding = session.get(AssertionResourceAuthorityORM, succ_analyst)
        assert binding is not None
        assert (binding.resource_class, binding.owner_tenant_id, binding.classified_by) == (
            "tenant_private",
            _TENANT_ALPHA,
            "proposer_a",
        )


def _verify_concurrent_supersession_races(
    client: TestClient,
    graph_sf: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    tokens: dict[str, str],
) -> None:
    """Verify concurrent viewer+operator and operator+analyst races yield exactly one valid supersession."""
    # Race 1: Concurrent viewer + permitted operator against the same predecessor.
    monkeypatch.delenv("ANALYST_USERNAMES", raising=False)
    get_settings.cache_clear()
    pred_race_1 = _create_accepted_assertion(client, proposer_token=tokens["operator"], reviewer_token=tokens["admin"])
    succ_race_viewer = str(uuid4())
    succ_race_op = str(uuid4())

    (viewer_status, _viewer_json), (op_status, op_json) = _run_concurrent_pair(
        _make_concurrent_supersession_worker(
            pred_race_1, tokens["admin"], tokens["viewer"], succ_race_viewer, "Concurrent viewer attempt"
        ),
        _make_concurrent_supersession_worker(
            pred_race_1, tokens["admin"], tokens["operator"], succ_race_op, "Concurrent operator supersession"
        ),
    )
    assert viewer_status == 403
    assert op_status == 200
    assert op_json["state"] == "Superseded"
    with graph_sf() as session:
        assert session.get(RelationshipAssertionORM, succ_race_op) is not None
        assert session.get(AssertionResourceAuthorityORM, succ_race_op) is not None
        assert session.get(RelationshipAssertionORM, succ_race_viewer) is None
        assert session.get(AssertionResourceAuthorityORM, succ_race_viewer) is None

    # Race 2: Two concurrent permitted proposers racing on the same predecessor.
    monkeypatch.setenv("ANALYST_USERNAMES", "proposer_a")
    get_settings.cache_clear()
    pred_race_2 = _create_accepted_assertion(client, proposer_token=tokens["operator"], reviewer_token=tokens["admin"])
    succ_race_2_op = str(uuid4())
    succ_race_2_analyst = str(uuid4())

    (status_1, body_1), (status_2, body_2) = _run_concurrent_pair(
        _make_concurrent_supersession_worker(
            pred_race_2, tokens["admin"], tokens["operator"], succ_race_2_op, "Concurrent permitted operator"
        ),
        _make_concurrent_supersession_worker(
            pred_race_2, tokens["admin"], tokens["analyst"], succ_race_2_analyst, "Concurrent permitted analyst"
        ),
    )
    outcomes = sorted((status_1, status_2))
    assert outcomes[0] == 200 and outcomes[1] in {
        409,
        422,
    }, f"Expected one 200 and one fail-closed 409/422 for concurrent supersession race, got {outcomes}"
    winner_id = succ_race_2_op if status_1 == 200 else succ_race_2_analyst
    loser_id = succ_race_2_analyst if status_1 == 200 else succ_race_2_op
    winner_body = body_1 if status_1 == 200 else body_2
    assert winner_body["state"] == "Superseded"

    with graph_sf() as session:
        assert session.get(RelationshipAssertionORM, winner_id) is not None
        assert session.get(AssertionResourceAuthorityORM, winner_id) is not None
        assert session.get(RelationshipAssertionORM, loser_id) is None
        assert session.get(AssertionResourceAuthorityORM, loser_id) is None


def test_supersession_proposer_rbac_postgresql_restricted_logins(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Qualify Audit Objective 3 supersession proposer RBAC end-to-end on restricted PostgreSQL logins."""
    resolved = _resolve_disposable_postgres_target()
    if resolved is None:
        pytest.skip("PostgreSQL disposable cluster URL not configured")
    assert resolved is not None
    base_url, use_attested_harness = resolved

    env: _PgQualificationEnv | None = None
    graph_runtime_engine: Engine | None = None
    coord_runtime_engine: Engine | None = None
    harness: T1CustodyHarness | None = None
    test_failed = False

    try:
        env = _bootstrap_pg_environment(base_url, use_attested_harness=use_attested_harness)
        _seed_auth_users(env)

        graph_runtime_engine = create_engine(env.graph_runtime_url, future=True, connect_args=_PG_CONNECT_ARGS)
        verify_database_schema(graph_runtime_engine, required_capabilities={"graph"})
        verify_runtime_database_authority(graph_runtime_engine, required_capabilities={"graph"})
        graph_sf = create_session_factory(graph_runtime_engine)

        coord_runtime_engine = create_engine(env.coord_runtime_url, future=True, connect_args=_PG_CONNECT_ARGS)
        verify_database_schema(coord_runtime_engine, required_capabilities={"coordination"})
        verify_runtime_database_authority(coord_runtime_engine, required_capabilities={"coordination"})

        monkeypatch.setattr(api_database, "DATABASE_URL", env.auth_runtime_url)
        monkeypatch.setattr(api_database, "DATABASE_TYPE", "postgresql")
        monkeypatch.setattr(api_database, "DATABASE_PATH", env.auth_runtime_url)
        monkeypatch.setenv("API_DB_POOL_ENABLED", "false")
        monkeypatch.setenv("DATABASE_URL", env.auth_runtime_url)
        monkeypatch.setenv("ASSET_GRAPH_DATABASE_URL", env.graph_runtime_url)
        monkeypatch.setenv("COORDINATION_DATABASE_URL", env.coord_runtime_url)
        monkeypatch.setenv("REBUILD_OPERATOR_USERNAMES", "admin,operator_alpha")
        monkeypatch.delenv("ANALYST_USERNAMES", raising=False)
        monkeypatch.delenv("STRICT_ASSERTION_PROPOSER_RBAC", raising=False)
        monkeypatch.delenv("PLATFORM_GOVERNANCE_USERNAMES", raising=False)
        get_settings.cache_clear()
        _reset_assertion_persistence_runtime()

        api_database.verify_schema_compatibility()
        api_database.verify_runtime_access_catalog()
        api_database.verify_runtime_authority()

        harness = T1CustodyHarness(tmp_path / "t1_obj3_pg")
        with harness.engine.begin() as db:
            insert_transition(db, "tenant_identity_registry", {"tenant_id": _TENANT_ALPHA, "registration_ref": "alpha"})
        for username in ("admin", "operator_alpha", "proposer_a", "viewer_alpha"):
            _, principal_id = harness.register_human(username)
            harness.grant(_TENANT_ALPHA, principal_id, ref=f"g-pg-{username}")
        harness.publish_checkpoint()

        tokens = {
            "admin": _tenant_token("admin"),
            "operator": _tenant_token("operator_alpha"),
            "analyst": _tenant_token("proposer_a"),
            "viewer": _tenant_token("viewer_alpha"),
        }

        with bind_tenant_identity_authority(harness.config()), TestClient(app) as client:
            _verify_viewer_denial_and_permitted_roles(client, graph_sf, monkeypatch, tokens)
            _verify_concurrent_supersession_races(client, graph_sf, monkeypatch, tokens)
    except BaseException:
        test_failed = True
        raise
    finally:
        if harness is not None:
            harness.close()
        _reset_assertion_persistence_runtime()
        assertions_router._assertion_persistence_runtime.url = None
        if graph_runtime_engine is not None:
            graph_runtime_engine.dispose()
        if coord_runtime_engine is not None:
            coord_runtime_engine.dispose()
        get_settings.cache_clear()
        if env is not None:
            _cleanup_pg_environment(env, test_failed=test_failed)
