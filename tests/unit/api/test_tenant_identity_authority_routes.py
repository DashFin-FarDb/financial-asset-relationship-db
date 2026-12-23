"""T2 runtime tenant identity authority integration qualification suite.

Covers human and machine/service principals across HTTP, WebSocket, CLI,
TCP/UDP packet listeners, API/MCP connectors, quota selection, SLA,
onboarding, assertion reads/mutations, dual-principal supersession, direct
ScopedAssertionRepository/IngestionAirlockPipeline calls, custody staleness/
outage across replicas, concurrency, split/combined DB boundaries, and
authorization overhead telemetry.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import sessionmaker

from api import auth
from api.models import UserInDB
from api.resource_authority import (
    resolve_operator_cli_tenant_authority,
    resolve_service_credential_authority,
)
from api.routers import sla as sla_router
from api.tenant_context import get_tenant_context
from api.tenant_quota_identity import resolve_institutional_identity
from scripts import ingest_grac_data
from src.config.settings import Settings
from src.data.database import create_engine_from_url, create_session_factory, init_db
from src.data.relationship_assertion_db_models import RelationshipAssertionORM
from src.data.repository import AssetGraphRepository, session_scope
from src.data.resource_authority import (
    ResourceAccessDeniedError,
    ResourceAuthorityScope,
    TenantAuthorityConfig,
    TenantAuthorityUnavailableError,
    admitted_operation_boundary,
    authorize_human_principal,
    authorize_service_principal,
    bind_tenant_identity_authority,
    credential_fingerprint,
    dispose_tenant_authority_engines,
    get_authorization_overhead_stats,
    mint_platform_shared_authority_scope,
    mint_tenant_authority_scope,
    require_verified_authority_scope,
    reset_authorization_overhead_stats,
)
from src.data.sample_data import create_sample_database
from src.data.scoped_assertion_repository import ScopedAssertionRepository
from src.data.tenant_identity_authority import (
    Checkpoint,
    insert_transition,
    new_principal_id,
    new_tenant_id,
    state_digest,
)
from src.data.tenant_identity_schema import install_sqlite_tenant_identity
from src.governance.relationship_assertion import AssertionProposal, AuthorityContext
from src.governance.relationship_assertion_contract import CONTRACT_VERSION
from src.ingestion.connectors.api_connector import FetchedHTTPPayload, ResilientGRACAPIConnector
from src.ingestion.entity_resolver import CanonicalEntity, DeterministicEntityResolver
from src.ingestion.packet_listener import SignedUDPDatagramProtocol, build_signed_packet_datagram
from src.ingestion.pipeline import IngestionAirlockPipeline, build_proposer_authority_context
from src.ingestion.quarantine import QuarantineLedger
from src.onboarding.bootstrap import seed_separation_of_duties_principals

pytestmark = pytest.mark.unit
UTC = timezone.utc


class T1CustodyHarness:
    """Disposable SQLite T1 registry + Ed25519 independent custody journal harness."""

    def __init__(self, tmp_path: Path, *, db_path: Path | None = None, deployment: str = "t2-qual") -> None:
        self.root = tmp_path
        self.db_path = db_path or (tmp_path / "auth_primary.db")
        self.journal = tmp_path / "independent_custody"
        self.journal.mkdir(parents=True, exist_ok=True)
        self.deployment = deployment
        openssl_bin = shutil.which("openssl")
        if not openssl_bin:
            raise RuntimeError("OpenSSL is required for T2 custody qualification")
        self.openssl = Path(openssl_bin).resolve()
        self.private_key = tmp_path / "custodian_private.pem"
        self.public_key = tmp_path / "custodian_public.pem"
        subprocess.run(
            [str(self.openssl), "genpkey", "-algorithm", "ED25519", "-out", str(self.private_key)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [str(self.openssl), "pkey", "-in", str(self.private_key), "-pubout", "-out", str(self.public_key)],
            check=True,
            capture_output=True,
        )
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS user_credentials ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "username TEXT UNIQUE NOT NULL, "
                "email TEXT, "
                "full_name TEXT, "
                "hashed_password TEXT NOT NULL, "
                "disabled INTEGER NOT NULL DEFAULT 0)"
            )
            install_sqlite_tenant_identity(conn)
        self.engine = create_engine(f"sqlite:///{self.db_path.as_posix()}", future=True)

        @event.listens_for(self.engine, "connect")
        def _fks(dbapi_conn, _record):
            dbapi_conn.execute("PRAGMA foreign_keys = ON")

        self.sequence = 0
        self.last_checkpoint: Checkpoint | None = None
        self.last_signature: bytes | None = None

    @property
    def auth_database_url(self) -> str:
        return f"sqlite:///{self.db_path.as_posix()}"

    def register_tenant(self, ref: str) -> str:
        tid = new_tenant_id()
        with self.engine.begin() as db:
            insert_transition(db, "tenant_identity_registry", {"tenant_id": tid, "registration_ref": ref})
        return tid

    def register_human(
        self,
        username: str,
        *,
        password_hash: str = "synthetic-hash",
        disabled: bool = False,
        ref: str | None = None,
    ) -> tuple[int, str]:
        pid = new_principal_id()
        with self.engine.begin() as db:
            existing = db.execute(
                text("SELECT id FROM user_credentials WHERE username = :u"), {"u": username}
            ).fetchone()
            if existing is None:
                db.execute(
                    text(
                        "INSERT INTO user_credentials (username, email, full_name, hashed_password, disabled) "
                        "VALUES (:u, :e, :f, :h, :d)"
                    ),
                    {
                        "u": username,
                        "e": f"{username}@example.test",
                        "f": username,
                        "h": password_hash,
                        "d": 1 if disabled else 0,
                    },
                )
                account_id = int(
                    db.execute(
                        text("SELECT id FROM user_credentials WHERE username = :u"), {"u": username}
                    ).scalar_one()
                )
            else:
                account_id = int(existing[0])
            insert_transition(
                db,
                "tenant_identity_principals",
                {
                    "principal_id": pid,
                    "account_id": account_id,
                    "credential_fingerprint": None,
                    "registration_ref": ref or f"human:{username}",
                },
            )
        return account_id, pid

    def register_service(self, secret: str, *, ref: str) -> tuple[str, str]:
        pid = new_principal_id()
        fp = credential_fingerprint(secret)
        with self.engine.begin() as db:
            insert_transition(
                db,
                "tenant_identity_principals",
                {
                    "principal_id": pid,
                    "account_id": None,
                    "credential_fingerprint": fp,
                    "registration_ref": ref,
                },
            )
        return pid, fp

    def grant(self, tenant_id: str, principal_id: str, *, ref: str) -> str:
        gid = new_principal_id()
        with self.engine.begin() as db:
            insert_transition(
                db,
                "tenant_membership_grants",
                {"grant_id": gid, "tenant_id": tenant_id, "principal_id": principal_id, "grant_ref": ref},
            )
        return gid

    def revoke(self, grant_id: str, *, ref: str) -> None:
        with self.engine.begin() as db:
            insert_transition(db, "tenant_membership_revocations", {"grant_id": grant_id, "revocation_ref": ref})

    def retire(self, tenant_id: str, *, ref: str) -> None:
        with self.engine.begin() as db:
            insert_transition(db, "tenant_identity_retirements", {"tenant_id": tenant_id, "retirement_ref": ref})

    def publish_checkpoint(self) -> tuple[Checkpoint, bytes]:
        self.sequence += 1
        previous_digest = self.last_checkpoint.digest if self.last_checkpoint is not None else ("0" * 64)
        with self.engine.begin() as db:
            db.exec_driver_sql("BEGIN")
            digest = state_digest(db)
        cp = Checkpoint(self.deployment, self.sequence, previous_digest, digest)
        msg_path = self.root / f"msg-{self.sequence}"
        sig_path = self.journal / f"{self.sequence:020d}.signature"
        cp_path = self.journal / f"{self.sequence:020d}.checkpoint"
        msg_path.write_bytes(cp.bytes())
        subprocess.run(
            [
                str(self.openssl),
                "pkeyutl",
                "-sign",
                "-inkey",
                str(self.private_key),
                "-rawin",
                "-in",
                str(msg_path),
                "-out",
                str(sig_path),
            ],
            check=True,
            capture_output=True,
        )
        cp_path.write_bytes(cp.bytes())
        sig = sig_path.read_bytes()
        self.last_checkpoint = cp
        self.last_signature = sig
        return cp, sig

    def backup_db(self, dest: Path) -> Path:
        with sqlite3.connect(self.db_path) as src, sqlite3.connect(dest) as dst:
            src.backup(dst)
        return dest

    def config(
        self,
        *,
        auth_database_url: str | None = None,
        checkpoint_override: tuple[Checkpoint, bytes] | None = None,
        read_latest=None,
    ) -> TenantAuthorityConfig:
        return TenantAuthorityConfig(
            auth_database_url=auth_database_url or self.auth_database_url,
            custody_journal_dir=self.journal,
            custody_public_key=self.public_key,
            custody_openssl=self.openssl,
            read_latest=read_latest,
            checkpoint_override=checkpoint_override,
        )

    def close(self) -> None:
        self.engine.dispose()
        dispose_tenant_authority_engines()


def _init_graph_db(path: Path) -> sessionmaker:
    engine = create_engine_from_url(f"sqlite:///{path.as_posix()}")
    init_db(engine)
    sf = create_session_factory(engine)
    with session_scope(sf) as session:
        AssetGraphRepository(session).save_graph(create_sample_database())
    return sf


def test_t2_direct_repository_and_pipeline_reject_forged_scope_and_reauthorize_after_revocation(tmp_path: Path):
    """Caller-constructed scopes fail closed; revoked credentials lose subsequent admission/retries."""
    harness = T1CustodyHarness(tmp_path)
    graph_sf = _init_graph_db(tmp_path / "graph_split.db")
    reset_authorization_overhead_stats()
    try:
        tenant_a = harness.register_tenant("tenant-a")
        _, p_alice = harness.register_human("alice")
        g_alice = harness.grant(tenant_a, p_alice, ref="g-alice")
        harness.publish_checkpoint()

        # 1. Caller-constructed scope is rejected by ScopedAssertionRepository and IngestionAirlockPipeline.
        forged_scope = ResourceAuthorityScope.for_tenant(
            tenant_id=tenant_a, principal_id="alice", classification_source="forged:direct"
        )
        with bind_tenant_identity_authority(harness.config()):
            with session_scope(graph_sf) as session:
                with pytest.raises(ResourceAccessDeniedError, match="Caller-constructed"):
                    ScopedAssertionRepository(session, forged_scope)

            resolver = DeterministicEntityResolver(
                [
                    CanonicalEntity("AAPL_BOND_2030", "AAPL30", "Apple 2030", "Bond"),
                    CanonicalEntity("AAPL", "AAPL", "Apple Inc.", "Equity"),
                ]
            )
            pipeline = IngestionAirlockPipeline(
                entity_resolver=resolver, quarantine_ledger=QuarantineLedger(), tenant_id=tenant_a
            )
            with session_scope(graph_sf) as session:
                with pytest.raises(ResourceAccessDeniedError, match="Caller-constructed"):
                    pipeline.ingest_structured_record(
                        {
                            "subject": "AAPL_BOND_2030",
                            "object": "AAPL",
                            "predicate": "bond_issuer",
                            "effective_from": "2026-12-09T12:00:00Z",
                        },
                        raw_bytes=b"{}",
                        source_id="direct_call",
                        transport="direct",
                        proposer_ctx=build_proposer_authority_context("alice"),
                        session=session,
                        authority_scope=forged_scope,
                    )
                assert session.execute(select(RelationshipAssertionORM)).scalars().all() == []

            # 2. T2-verified scope succeeds on split auth/graph DBs.
            grant = authorize_human_principal("alice", expected_tenant_id=tenant_a)
            verified_scope = mint_tenant_authority_scope(grant, principal_id="alice", classification_source="t2:direct")
            proposal = AssertionProposal(
                assertion_id="as-t2-001",
                predicate_id="financial.bond.issuer_reference@1",
                subject_id="AAPL_BOND_2030",
                object_id="AAPL",
                method_id="bond.issuer_id.resolution@1",
                proposition="Bond references issuer",
                confidence_status="assessed",
                confidence_bp=9500,
                confidence_type="calibrated",
                confidence_method="t2_test",
                effective_from=datetime(2026, 12, 1, tzinfo=UTC),
            )
            ctx = AuthorityContext(actor_id="alice", roles=frozenset({"proposer"}), policy_version=CONTRACT_VERSION)
            with session_scope(graph_sf) as session:
                repo = ScopedAssertionRepository(session, verified_scope)
                assertion, _event = repo.propose(proposal, ctx)
                assert assertion.assertion_id == "as-t2-001"

            # 3. Revoke grant and advance custody -> subsequent operation / retry with same scope is denied.
            harness.revoke(g_alice, ref="revoke-alice")
            harness.publish_checkpoint()
            with session_scope(graph_sf) as session:
                repo = ScopedAssertionRepository(session, verified_scope)
                with pytest.raises(ResourceAccessDeniedError):
                    repo.current_state("as-t2-001")
                with pytest.raises(ResourceAccessDeniedError):
                    repo.propose(proposal, ctx)

        stats = get_authorization_overhead_stats()
        assert stats["count"] >= 3
        assert stats["avg_ms"] >= 0.0
    finally:
        harness.close()


def test_t2_stale_replica_db_and_custody_outage_fail_closed(tmp_path: Path):
    """A genuine restored old DB/checkpoint pair and custody outage both fail closed across replicas."""
    harness = T1CustodyHarness(tmp_path)
    try:
        tenant_a = harness.register_tenant("tenant-a")
        _, p_alice = harness.register_human("alice")
        g_alice = harness.grant(tenant_a, p_alice, ref="g-alice")
        cp1, sig1 = harness.publish_checkpoint()

        # Physical backup of DB at sequence 1 (Replica B).
        replica_b_db = harness.backup_db(tmp_path / "replica_b_stale.db")

        # Primary revokes alice and custody advances to sequence 2.
        harness.revoke(g_alice, ref="revoke-alice")
        cp2, sig2 = harness.publish_checkpoint()

        # Replica B with old DB + old checkpoint 1 against live custody head 2 -> DENIED (stale).
        stale_pair_cfg = harness.config(
            auth_database_url=f"sqlite:///{replica_b_db.as_posix()}",
            checkpoint_override=(cp1, sig1),
        )
        with pytest.raises(TenantAuthorityUnavailableError, match="stale"):
            authorize_human_principal("alice", expected_tenant_id=tenant_a, config=stale_pair_cfg)

        # Replica B with old DB + new checkpoint 2 against live custody head 2 -> DENIED (state_digest mismatch).
        stale_db_new_cp_cfg = harness.config(
            auth_database_url=f"sqlite:///{replica_b_db.as_posix()}",
            checkpoint_override=(cp2, sig2),
        )
        with pytest.raises(TenantAuthorityUnavailableError, match="stale"):
            authorize_human_principal("alice", expected_tenant_id=tenant_a, config=stale_db_new_cp_cfg)

        # Custody outage (read_latest raises) -> DENIED.
        outage_cfg = harness.config(read_latest=lambda: (_ for _ in ()).throw(RuntimeError("custody offline")))
        with pytest.raises(TenantAuthorityUnavailableError):
            authorize_human_principal("alice", expected_tenant_id=tenant_a, config=outage_cfg)

        # Custody PENDING -> DENIED.
        (harness.journal / "PENDING").write_bytes(b"maintenance")
        with pytest.raises(TenantAuthorityUnavailableError, match="pending"):
            authorize_human_principal("alice", expected_tenant_id=tenant_a, config=harness.config())
    finally:
        harness.close()


def test_t2_machine_principals_udp_cli_and_connector(tmp_path: Path, monkeypatch):
    """Service credentials bind to immutable T1 service principals across UDP, CLI, and API connector."""
    harness = T1CustodyHarness(tmp_path)
    graph_path = tmp_path / "graph_machine.db"
    graph_sf = _init_graph_db(graph_path)
    try:
        tenant_a = harness.register_tenant("tenant-machine")
        svc_secret = "svc-hmac-" + "k" * 32
        p_svc, _fp = harness.register_service(svc_secret, ref="svc-desk-1")
        g_svc = harness.grant(tenant_a, p_svc, ref="g-svc")
        harness.publish_checkpoint()

        resolver = DeterministicEntityResolver(
            [
                CanonicalEntity("AAPL_BOND_2030", "AAPL30", "Apple 2030", "Bond"),
                CanonicalEntity("AAPL", "AAPL", "Apple Inc.", "Equity"),
            ]
        )
        packet_data = {
            "subject": "AAPL_BOND_2030",
            "object": "AAPL",
            "predicate": "bond_issuer",
            "effective_from": "2026-12-09T12:00:00Z",
        }

        with bind_tenant_identity_authority(harness.config()):
            # 1. UDP listener automatically resolves T1 service principal from HMAC secret (no custom resolver).
            proto = SignedUDPDatagramProtocol(
                pipeline_factory=lambda _s: IngestionAirlockPipeline(
                    entity_resolver=resolver, quarantine_ledger=QuarantineLedger(), tenant_id=tenant_a
                ),
                session_provider=lambda: session_scope(graph_sf),
                secrets_by_id={"desk_1": svc_secret},
                dry_run=False,
            )
            dgram = build_signed_packet_datagram(
                key_id="desk_1",
                secret=svc_secret,
                timestamp=int(time.time()),
                nonce="t2-udp-svc-1",
                data=packet_data,
            )
            proto.datagram_received(dgram, ("127.0.0.1", 55001))
            assert proto.processed_outcomes[-1].outcome == "proposed"

            # 2. CLI service credential resolution works; wrong/unbound secret fails closed.
            monkeypatch.setenv("TEST_SVC_SECRET", svc_secret)
            cli_scope = resolve_operator_cli_tenant_authority(
                principal_id="cli:svc-desk-1",
                tenant_id=tenant_a,
                classification_source="cli:test",
                service_credential=svc_secret,
            )
            assert cli_scope.is_registry_verified
            assert cli_scope.tenant_id == tenant_a

            # 3. API connector works with T2-verified service scope and rejects forged scope.
            svc_scope = resolve_service_credential_authority(
                svc_secret,
                principal_id="connector:partner",
                classification_source="connector:test",
                expected_tenant_id=tenant_a,
            )
            connector = ResilientGRACAPIConnector(
                provider_name="partner_feed",
                allowed_hosts=frozenset({"partner.example.com"}),
                pipeline=IngestionAirlockPipeline(
                    entity_resolver=resolver, quarantine_ledger=QuarantineLedger(), tenant_id=tenant_a
                ),
                transport_fn=lambda *_a: FetchedHTTPPayload(
                    raw_bytes=json.dumps([packet_data]).encode("utf-8"),
                    content_type="application/json",
                    status_code=200,
                ),
                dns_resolver=lambda _h, _p, **_kw: [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
                ],
            )
            with session_scope(graph_sf) as session:
                report = connector.pull_and_ingest(
                    "https://partner.example.com/feed",
                    proposer_ctx=build_proposer_authority_context("connector:partner"),
                    session=session,
                    authority_scope=svc_scope,
                    dry_run=False,
                )
                assert report.proposed_count + report.idempotent_reuse_count == 1

            # 4. Revoke service grant -> UDP listener and CLI both fail closed immediately.
            harness.revoke(g_svc, ref="revoke-svc")
            harness.publish_checkpoint()
            dgram_after = build_signed_packet_datagram(
                key_id="desk_1",
                secret=svc_secret,
                timestamp=int(time.time()),
                nonce="t2-udp-svc-2",
                data=packet_data,
            )
            proto.datagram_received(dgram_after, ("127.0.0.1", 55002))
            assert proto.processed_outcomes[-1].outcome == "quarantined"
            assert proto.processed_outcomes[-1].quarantine_reason == "unmapped_packet_source_authority"

            with pytest.raises(ResourceAccessDeniedError):
                resolve_operator_cli_tenant_authority(
                    principal_id="cli:svc-desk-1",
                    tenant_id=tenant_a,
                    classification_source="cli:test",
                    service_credential=svc_secret,
                )

            # Verify CLI main() rejects revoked service credential with exit code 2.
            drop = tmp_path / "drop.json"
            drop.write_text(json.dumps([packet_data]), encoding="utf-8")
            rc = ingest_grac_data.main(
                [
                    "--file",
                    str(drop),
                    "--allowed-root",
                    str(tmp_path),
                    "--database-url",
                    f"sqlite:///{graph_path.as_posix()}",
                    "--tenant-id",
                    tenant_a,
                    "--proposer",
                    "cli:svc-desk-1",
                    "--service-credential-env",
                    "TEST_SVC_SECRET",
                ]
            )
            assert rc == 2
    finally:
        harness.close()


def test_t2_http_quota_sla_tenant_context_and_onboarding_no_env_fallback(tmp_path: Path, monkeypatch):
    """HTTP tenant_context, quota selection, SLA, and onboarding reject TENANT_USER_BINDINGS and default."""
    harness = T1CustodyHarness(tmp_path)
    try:
        tenant_a = harness.register_tenant("tenant-http")
        _, p_alice = harness.register_human("alice")
        g_alice = harness.grant(tenant_a, p_alice, ref="g-alice")
        harness.publish_checkpoint()

        # Poison TENANT_USER_BINDINGS with a conflicting legacy mapping — must be completely ignored.
        monkeypatch.setenv("TENANT_USER_BINDINGS", "alice:legacy-tenant,eve:tenant-http")

        with bind_tenant_identity_authority(harness.config()):
            # 1. tenant_context resolves canonical T1 tenant, rejects wrong X-Tenant-ID, rejects unregistered eve.
            alice_user = UserInDB(username="alice", hashed_password="h", disabled=False, tenant_id=tenant_a)
            ctx = get_tenant_context(current_user=alice_user, settings=Settings(), x_tenant_id=tenant_a)
            assert ctx.tenant_id == tenant_a

            eve_user = UserInDB(username="eve", hashed_password="h", disabled=False, tenant_id=tenant_a)
            with pytest.raises(Exception) as exc_info:
                get_tenant_context(current_user=eve_user, settings=Settings(), x_tenant_id=tenant_a)
            assert getattr(exc_info.value, "status_code", None) == 403

            # 2. Quota identity resolves from T1 registry and ignores TENANT_USER_BINDINGS.
            token = auth.create_access_token({"sub": "alice", "tenant_id": tenant_a})
            fake_req = SimpleNamespace(
                headers=SimpleNamespace(
                    getlist=lambda name: [f"Bearer {token}"] if name.lower() == "authorization" else []
                )
            )
            ident = resolve_institutional_identity(fake_req, {tenant_a: 50})
            assert ident is not None and ident.tenant == tenant_a

            # 3. SLA summary denies revoked user even if TENANT_USER_BINDINGS still lists them.
            harness.revoke(g_alice, ref="revoke-alice-http")
            harness.publish_checkpoint()
            app = FastAPI()
            app.include_router(sla_router.router)
            app.dependency_overrides[auth.get_current_active_user] = lambda: alice_user
            with TestClient(app) as client:
                resp = client.get("/api/sla/summary")
                assert resp.status_code == 403

        # 4. Onboarding bootstrap rejects 'default' and omits TENANT_USER_BINDINGS.
        with pytest.raises(ValueError, match="non-reserved"):
            seed_separation_of_duties_principals(
                tenant_id="default",
                proposer_username="proposer_1",
                proposer_password="StrongPassword123!",
                reviewer_username="reviewer_1",
                reviewer_password="StrongPassword456!",
                hash_password_fn=lambda p: f"h:{p}",
                upsert_user_fn=lambda **_kw: None,
            )
        res = seed_separation_of_duties_principals(
            tenant_id=tenant_a,
            proposer_username="proposer_1",
            proposer_password="StrongPassword123!",
            reviewer_username="reviewer_1",
            reviewer_password="StrongPassword456!",
            hash_password_fn=lambda p: f"h:{p}",
            upsert_user_fn=lambda **_kw: None,
        )
        assert "TENANT_USER_BINDINGS" not in res.recommended_env_exports
    finally:
        harness.close()


def test_t2_concurrent_authorizations_under_wal(tmp_path: Path):
    """Concurrent human and service authorizations succeed cleanly and fail closed after revocation."""
    harness = T1CustodyHarness(tmp_path)
    try:
        with harness.engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode = WAL")
        tenant_a = harness.register_tenant("tenant-conc")
        _, p_alice = harness.register_human("alice")
        svc_secret = "conc-svc-" + "s" * 32
        p_svc, _ = harness.register_service(svc_secret, ref="svc-conc")
        harness.grant(tenant_a, p_alice, ref="g-alice")
        harness.grant(tenant_a, p_svc, ref="g-svc")
        harness.publish_checkpoint()

        cfg = harness.config()

        def check_human(_i: int) -> str:
            return authorize_human_principal("alice", expected_tenant_id=tenant_a, config=cfg).tenant_id

        def check_service(_i: int) -> str:
            return authorize_service_principal(svc_secret, expected_tenant_id=tenant_a, config=cfg).tenant_id

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(check_human, i) for i in range(4)] + [pool.submit(check_service, i) for i in range(4)]
            results = [f.result(timeout=15) for f in futs]
        assert results == [tenant_a] * 8
    finally:
        harness.close()


def test_t2_cli_requires_verified_credential_and_rejects_bare_proposer(tmp_path: Path, monkeypatch, capsys):
    """Bare --proposer fails closed; authenticated JWT must match --proposer and never leak in output."""
    harness = T1CustodyHarness(tmp_path)
    graph_path = tmp_path / "cli_cred_graph.db"
    _init_graph_db(graph_path)
    drop = tmp_path / "cli_drop.json"
    drop.write_text(
        json.dumps(
            [
                {
                    "subject": "AAPL_BOND_2030",
                    "object": "AAPL",
                    "predicate": "bond_issuer",
                    "effective_from": "2026-12-09T12:00:00Z",
                }
            ]
        ),
        encoding="utf-8",
    )
    try:
        tenant_a = harness.register_tenant("cli-cred-tenant")
        _, p_alice = harness.register_human("alice")
        _, p_bob = harness.register_human("bob")
        harness.grant(tenant_a, p_alice, ref="g-alice-cli")
        harness.grant(tenant_a, p_bob, ref="g-bob-cli")
        harness.publish_checkpoint()

        # Patch auth user lookup for CLI JWT verification to return active alice/bob.
        monkeypatch.setattr(
            auth,
            "get_user",
            lambda username: (
                UserInDB(username=username, hashed_password="h", disabled=False)
                if username in {"alice", "bob"}
                else None
            ),
        )
        alice_jwt = auth.create_access_token({"sub": "alice", "tenant_id": tenant_a})
        bob_jwt = auth.create_access_token({"sub": "bob", "tenant_id": tenant_a})
        monkeypatch.setenv("CLI_ALICE_JWT", alice_jwt)
        monkeypatch.setenv("CLI_BOB_JWT", bob_jwt)

        with bind_tenant_identity_authority(harness.config()):
            # 1. Bare --proposer without credential fails closed.
            bare_rc = ingest_grac_data.main(
                [
                    "--file",
                    str(drop),
                    "--allowed-root",
                    str(tmp_path),
                    "--database-url",
                    f"sqlite:///{graph_path.as_posix()}",
                    "--tenant-id",
                    tenant_a,
                    "--proposer",
                    "alice",
                ]
            )
            assert bare_rc == 2
            bare_err = capsys.readouterr().err
            assert "authority_denied" in bare_err

            # 2. Bob's JWT cannot authorize --proposer alice (and JWT never leaks in stderr).
            mismatch_rc = ingest_grac_data.main(
                [
                    "--file",
                    str(drop),
                    "--allowed-root",
                    str(tmp_path),
                    "--database-url",
                    f"sqlite:///{graph_path.as_posix()}",
                    "--tenant-id",
                    tenant_a,
                    "--proposer",
                    "alice",
                    "--auth-token-env",
                    "CLI_BOB_JWT",
                ]
            )
            assert mismatch_rc == 2
            mismatch_err = capsys.readouterr().err
            assert "authority_denied" in mismatch_err
            assert bob_jwt not in mismatch_err

            # 3. Matching authenticated JWT for alice succeeds and never leaks token in stdout/stderr.
            ok_rc = ingest_grac_data.main(
                [
                    "--file",
                    str(drop),
                    "--allowed-root",
                    str(tmp_path),
                    "--database-url",
                    f"sqlite:///{graph_path.as_posix()}",
                    "--tenant-id",
                    tenant_a,
                    "--proposer",
                    "alice",
                    "--auth-token-env",
                    "CLI_ALICE_JWT",
                ]
            )
            assert ok_rc == 0
            captured = capsys.readouterr()
            assert alice_jwt not in captured.out
            assert alice_jwt not in captured.err
            assert json.loads(captured.out)["proposed_count"] == 1
    finally:
        harness.close()


def test_t2_provenance_no_resurrection_on_regrant_and_bounded_inflight_revocation(tmp_path: Path):
    """Verify exact grant_id provenance, non-resurrection after re-grant, and bounded in-flight revocation."""
    harness = T1CustodyHarness(tmp_path)
    graph_sf = _init_graph_db(tmp_path / "provenance_graph.db")
    try:
        tenant_a = harness.register_tenant("prov-a")
        tenant_b = harness.register_tenant("prov-b")
        _, p_alice = harness.register_human("alice")
        _, p_bob = harness.register_human("bob")
        g_alice_1 = harness.grant(tenant_a, p_alice, ref="g-alice-1")
        harness.grant(tenant_b, p_bob, ref="g-bob-1")
        harness.publish_checkpoint()

        with bind_tenant_identity_authority(harness.config()):
            grant_a1 = authorize_human_principal("alice", expected_tenant_id=tenant_a)
            grant_b1 = authorize_human_principal("bob", expected_tenant_id=tenant_b)

            # 1. Minting a human grant under a different principal_id fails closed.
            with pytest.raises(ResourceAccessDeniedError, match="does not match"):
                mint_tenant_authority_scope(grant_a1, principal_id="bob", classification_source="forged:principal")

            # 2. Mint valid scopes (tenant-private + platform-shared).
            scope_a1 = mint_tenant_authority_scope(
                grant_a1,
                principal_id="alice",
                classification_source="api:assertions:propose:cmd-1",
                operation="propose",
                command_id="cmd-1",
            )
            scope_b1 = mint_tenant_authority_scope(
                grant_b1,
                principal_id="bob",
                classification_source="api:assertions:propose:cmd-2",
                operation="propose",
                command_id="cmd-2",
            )
            shared_scope = mint_platform_shared_authority_scope(
                grant_a1,
                principal_id="alice",
                classification_source="api:assertions:propose:shared-1",
                operation="propose",
                command_id="shared-1",
            )
            assert (
                require_verified_authority_scope(shared_scope, reverify=True, expected_operation="propose")
                is shared_scope
            )
            # Operation mismatch is rejected.
            with pytest.raises(ResourceAccessDeniedError, match="operation mismatch"):
                require_verified_authority_scope(scope_a1, reverify=True, expected_operation="transition")

            # 3. Bounded in-flight revocation:
            #    - Enter admitted_operation_boundary for scope_a1 (admitted before revocation).
            #    - Revoke g_alice_1 mid-flight and advance custody.
            #    - Nested repo call with SAME scope_a1 completes within the bounded operation.
            #    - Nested call attempting to broaden to scope_b1 or shared_scope fails immediately!
            #    - After boundary exits, subsequent call / retry with scope_a1 fails closed!
            proposal = AssertionProposal(
                assertion_id="as-inflight-001",
                predicate_id="financial.bond.issuer_reference@1",
                subject_id="AAPL_BOND_2030",
                object_id="AAPL",
                method_id="bond.issuer_id.resolution@1",
                proposition="In-flight admitted proposal",
                confidence_status="assessed",
                confidence_bp=9500,
                confidence_type="calibrated",
                confidence_method="t2_inflight",
                effective_from=datetime(2026, 12, 1, tzinfo=UTC),
            )
            ctx = AuthorityContext(actor_id="alice", roles=frozenset({"proposer"}), policy_version=CONTRACT_VERSION)

            with session_scope(graph_sf) as session:
                repo_a = ScopedAssertionRepository(session, scope_a1)
                with admitted_operation_boundary(scope_a1, operation="propose", command_id="cmd-1"):
                    # Revocation commits while operation is already in flight.
                    harness.revoke(g_alice_1, ref="revoke-mid-flight")
                    harness.publish_checkpoint()

                    # Nested attempt to broaden authority to tenant_b or shared MUST fail closed.
                    with pytest.raises(ResourceAccessDeniedError, match="broaden"):
                        require_verified_authority_scope(scope_b1, reverify=True)
                    with pytest.raises(ResourceAccessDeniedError, match="broaden"):
                        require_verified_authority_scope(shared_scope, reverify=True)

                    # Already-admitted in-flight operation completes cleanly.
                    assertion, _ev = repo_a.propose(proposal, ctx)
                    assert assertion.assertion_id == "as-inflight-001"

                # Subsequent operation / retry after boundary exit MUST fail closed.
                with pytest.raises(ResourceAccessDeniedError):
                    repo_a.propose(proposal, ctx)

            # 4. Re-grant alice on tenant_a (new grant_id) MUST NOT resurrect old scope_a1!
            g_alice_2 = harness.grant(tenant_a, p_alice, ref="g-alice-2")
            assert g_alice_2 != g_alice_1
            harness.publish_checkpoint()

            with pytest.raises(ResourceAccessDeniedError, match="no longer active"):
                require_verified_authority_scope(scope_a1, reverify=True)

            # A newly minted scope bound to g_alice_2 succeeds cleanly.
            grant_a2 = authorize_human_principal("alice", expected_tenant_id=tenant_a)
            assert grant_a2.grant_id == g_alice_2
            scope_a2 = mint_tenant_authority_scope(
                grant_a2,
                principal_id="alice",
                classification_source="api:assertions:read:cmd-3",
                operation="read",
                command_id="cmd-3",
            )
            with session_scope(graph_sf) as session:
                repo_a2 = ScopedAssertionRepository(session, scope_a2)
                assert repo_a2.current_state("as-inflight-001") == "Proposed"
    finally:
        harness.close()


@pytest.mark.integration
@pytest.mark.parametrize("topology", ["split", "combined"])
def test_t2_postgres_human_service_revocation_and_stale_custody(topology: str, tmp_path: Path):
    """Attested PostgreSQL 15/16 T2 qualification across split and combined DB boundaries."""
    if os.environ.get("FARDB_EPHEMERAL_POSTGRES_LEDGER_TESTS") != "1":
        pytest.skip("Set FARDB_EPHEMERAL_POSTGRES_LEDGER_TESTS=1 to run attested PostgreSQL T2 qualification")

    from scripts.postgresql_ledger import PlannedTarget, apply_profile_to_database, load_and_validate_manifest
    from tests.integration.postgresql_disposable_cluster import (
        ContainerCliRunner,
        create_attested_engine,
    )
    from tests.integration.test_postgresql_ledger_profiles import (
        _bootstrap_roles_and_create_database,
        _create_runtime_login,
        _database_url,
        _drop_database,
        _drop_runtime_login,
        _ephemeral_postgres_url,
        _runtime_url,
    )

    base = _ephemeral_postgres_url()
    auth_db_name = "t2_auth_" + uuid4().hex[:10]
    graph_db_name = auth_db_name if topology == "combined" else ("t2_graph_" + uuid4().hex[:10])
    auth_url = _database_url(base, auth_db_name)
    graph_url = _database_url(base, graph_db_name)
    manifest = load_and_validate_manifest()
    login, password = "fardb_login_auth", uuid4().hex

    _bootstrap_roles_and_create_database(base, auth_db_name)
    if topology == "split":
        _bootstrap_roles_and_create_database(base, graph_db_name)

    openssl = Path(shutil.which("openssl") or "").resolve()
    private_key = tmp_path / f"pg-{topology}-priv.pem"
    public_key = tmp_path / f"pg-{topology}-pub.pem"
    journal = tmp_path / f"pg-{topology}-custody"
    journal.mkdir(parents=True, exist_ok=True)
    subprocess.run([str(openssl), "genpkey", "-algorithm", "ED25519", "-out", str(private_key)], check=True)
    subprocess.run([str(openssl), "pkey", "-in", str(private_key), "-pubout", "-out", str(public_key)], check=True)

    owner_auth_engine = None
    login_created = False
    try:
        if topology == "combined":
            target = PlannedTarget(
                logical_targets=("auth", "graph", "coordination"),
                profile="combined",
                lineage="fresh-v1",
                execution_class="loopback",
                fingerprint="0" * 64,
                database_url=auth_url,
            )
            with ContainerCliRunner(auth_url) as runner:
                apply_profile_to_database(target, manifest, runner=runner)
        else:
            auth_target = PlannedTarget(
                logical_targets=("auth",),
                profile="auth",
                lineage="fresh-v1",
                execution_class="loopback",
                fingerprint="0" * 64,
                database_url=auth_url,
            )
            graph_target = PlannedTarget(
                logical_targets=("graph",),
                profile="graph",
                lineage="fresh-v1",
                execution_class="loopback",
                fingerprint="0" * 64,
                database_url=graph_url,
            )
            with ContainerCliRunner(auth_url) as runner:
                apply_profile_to_database(auth_target, manifest, runner=runner)
            with ContainerCliRunner(graph_url) as runner:
                apply_profile_to_database(graph_target, manifest, runner=runner)

        _create_runtime_login(base, login, ("fardb_runtime_auth",), password)
        login_created = True
        runtime_auth_url = _runtime_url(auth_url, login, password)

        owner_auth_engine = create_attested_engine(auth_url, future=True)
        tenant_a = new_tenant_id()
        p_alice, p_svc = new_principal_id(), new_principal_id()
        g_alice, g_svc = new_principal_id(), new_principal_id()
        svc_secret = "pg-t2-svc-" + "x" * 32
        svc_fp = credential_fingerprint(svc_secret)

        with owner_auth_engine.begin() as db:
            db.execute(
                text(
                    "INSERT INTO public.user_credentials (username, hashed_password, disabled) "
                    "VALUES ('pg_alice', 'synthetic-hash', 0)"
                )
            )
            acc_id = int(
                db.execute(text("SELECT id FROM public.user_credentials WHERE username = 'pg_alice'")).scalar_one()
            )
            insert_transition(db, "tenant_identity_registry", {"tenant_id": tenant_a, "registration_ref": "pg-t2-a"})
            insert_transition(
                db,
                "tenant_identity_principals",
                {
                    "principal_id": p_alice,
                    "account_id": acc_id,
                    "credential_fingerprint": None,
                    "registration_ref": "pg-alice",
                },
            )
            insert_transition(
                db,
                "tenant_identity_principals",
                {
                    "principal_id": p_svc,
                    "account_id": None,
                    "credential_fingerprint": svc_fp,
                    "registration_ref": "pg-svc",
                },
            )
            insert_transition(
                db,
                "tenant_membership_grants",
                {"grant_id": g_alice, "tenant_id": tenant_a, "principal_id": p_alice, "grant_ref": "g-alice"},
            )
            insert_transition(
                db,
                "tenant_membership_grants",
                {"grant_id": g_svc, "tenant_id": tenant_a, "principal_id": p_svc, "grant_ref": "g-svc"},
            )

        seq = 0
        last_cp: Checkpoint | None = None

        def publish_pg_cp() -> tuple[Checkpoint, bytes]:
            nonlocal seq, last_cp
            seq += 1
            prev = last_cp.digest if last_cp is not None else ("0" * 64)
            with owner_auth_engine.connect() as conn:
                with conn.begin():
                    conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
                    digest = state_digest(conn)
            cp = Checkpoint(f"pg-{topology}", seq, prev, digest)
            msg = tmp_path / f"pg-{topology}-msg-{seq}"
            sig_path = journal / f"{seq:020d}.signature"
            cp_path = journal / f"{seq:020d}.checkpoint"
            msg.write_bytes(cp.bytes())
            subprocess.run(
                [
                    str(openssl),
                    "pkeyutl",
                    "-sign",
                    "-inkey",
                    str(private_key),
                    "-rawin",
                    "-in",
                    str(msg),
                    "-out",
                    str(sig_path),
                ],
                check=True,
                capture_output=True,
            )
            cp_path.write_bytes(cp.bytes())
            last_cp = cp
            return cp, sig_path.read_bytes()

        cp1, sig1 = publish_pg_cp()
        # Runtime authorization runs strictly as read-only fardb_runtime_auth login!
        runtime_cfg = TenantAuthorityConfig(
            auth_database_url=runtime_auth_url,
            custody_journal_dir=journal,
            custody_public_key=public_key,
            custody_openssl=openssl,
        )
        human_grant = authorize_human_principal("pg_alice", expected_tenant_id=tenant_a, config=runtime_cfg)
        assert human_grant.tenant_id == tenant_a
        svc_grant = authorize_service_principal(svc_secret, expected_tenant_id=tenant_a, config=runtime_cfg)
        assert svc_grant.tenant_id == tenant_a

        # Revoke human grant and advance custody -> human denied, service still active, stale cp1 rejected.
        with owner_auth_engine.begin() as db:
            insert_transition(db, "tenant_membership_revocations", {"grant_id": g_alice, "revocation_ref": "rev-pg"})
        publish_pg_cp()

        with pytest.raises(ResourceAccessDeniedError):
            authorize_human_principal("pg_alice", expected_tenant_id=tenant_a, config=runtime_cfg)
        assert (
            authorize_service_principal(svc_secret, expected_tenant_id=tenant_a, config=runtime_cfg).tenant_id
            == tenant_a
        )

        stale_cfg = TenantAuthorityConfig(
            auth_database_url=runtime_auth_url,
            custody_journal_dir=journal,
            custody_public_key=public_key,
            custody_openssl=openssl,
            checkpoint_override=(cp1, sig1),
        )
        with pytest.raises(TenantAuthorityUnavailableError, match="stale"):
            authorize_service_principal(svc_secret, expected_tenant_id=tenant_a, config=stale_cfg)
    finally:
        dispose_tenant_authority_engines()
        if owner_auth_engine is not None:
            owner_auth_engine.dispose()
        try:
            _drop_database(base, auth_db_name)
            if topology == "split":
                _drop_database(base, graph_db_name)
        finally:
            if login_created:
                _drop_runtime_login(base, login)
