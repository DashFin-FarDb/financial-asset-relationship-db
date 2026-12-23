# ruff: noqa: S101
"""Unit and SQLite integration tests for ADR 0014 airlock staging tables and two-step outbox."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.data.base import Base
from src.data.database import configure_sqlite_engine
from src.data.relationship_assertion_db_models import GRAC_TABLE_NAMES
from src.data.relationship_assertion_repository import RelationshipAssertionRepository
from src.data.relationship_assertion_schema import ensure_relationship_assertion_schema
from src.data.resource_authority import (
    ResourceAuthorityScope,
    authorize_human_principal,
    bind_tenant_identity_authority,
    mint_tenant_authority_scope,
)
from src.data.resource_authority_schema import ensure_resource_authority_schema
from src.data.scoped_assertion_repository import ScopedAssertionRepository
from src.data.tenant_identity_authority import insert_transition
from src.governance.relationship_assertion import AssertionProposal, AuthorityContext
from src.ingestion.outbox_emitter import (
    AIRLOCK_STAGING_STATES,
    OutboxAuthorityError,
    OutboxConflictError,
    OutboxEnvelope,
    OutboxTransitionError,
    compute_envelope_digest,
    derive_deterministic_assertion_id,
    plan_two_step_emission,
    validate_reviewer_separation,
    validate_staging_transition,
    verify_idempotent_delivery,
)
from src.ingestion.staging_models import (
    AirlockAuthorityError,
    AirlockBase,
    AirlockConflictError,
    AirlockNotFoundError,
    AirlockStagingAuthorityORM,
    AirlockStagingCreate,
    AirlockStagingItem,
    AirlockStagingItemORM,
    AirlockStateTransitionError,
    AirlockValidationError,
)
from src.ingestion.staging_repository import AirlockStagingRepository, StagingTenantBinding
from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

UTC = timezone.utc
TENANT_ALPHA = "tid_" + "a" * 32
TENANT_BETA = "tid_" + "b" * 32


class _T3AuthorityEnv:
    """Isolated T1 registry + custody harness for T3-A airlock staging tests."""

    def __init__(self, tmp_path: Path) -> None:
        self.harness = T1CustodyHarness(tmp_path / "t1_airlock_unit")
        with self.harness.engine.begin() as db:
            insert_transition(db, "tenant_identity_registry", {"tenant_id": TENANT_ALPHA, "registration_ref": "alpha"})
            insert_transition(db, "tenant_identity_registry", {"tenant_id": TENANT_BETA, "registration_ref": "beta"})
        self.principals: dict[str, str] = {}
        self.grants: dict[tuple[str, str], str] = {}
        alpha_users = (
            "ingest-svc-alpha",
            "proposer-a",
            "analyst-alice",
            "reviewer-bob",
            "reviewer-carol",
            "reviewer-dave",
            "impostor-actor",
            "actor-1",
            "backup-member-alpha",
        )
        beta_users = ("ingest-svc-beta", "proposer-b", "reviewer-b")
        for username in (*alpha_users, *beta_users):
            _, principal_id = self.harness.register_human(username)
            self.principals[username] = principal_id
        for username in alpha_users:
            self.grants[(TENANT_ALPHA, username)] = self.harness.grant(
                TENANT_ALPHA,
                self.principals[username],
                ref=f"grant-alpha-{username}",
            )
        for username in beta_users:
            self.grants[(TENANT_BETA, username)] = self.harness.grant(
                TENANT_BETA,
                self.principals[username],
                ref=f"grant-beta-{username}",
            )
        self.harness.publish_checkpoint()
        self._ctx = bind_tenant_identity_authority(self.harness.config())

    def __enter__(self) -> _T3AuthorityEnv:
        self._ctx.__enter__()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        try:
            self._ctx.__exit__(exc_type, exc, tb)
        finally:
            self.harness.close()

    def scope(
        self,
        username: str,
        tenant_id: str = TENANT_ALPHA,
        *,
        classification_source: str = "test:airlock_outbox",
    ) -> ResourceAuthorityScope:
        """Mint a live T2-verified tenant authority scope for ``username``."""
        verified = authorize_human_principal(username, expected_tenant_id=tenant_id)
        return mint_tenant_authority_scope(
            verified,
            principal_id=username,
            classification_source=classification_source,
        )

    def binding(
        self,
        username: str,
        tenant_id: str = TENANT_ALPHA,
        *,
        classification_source: str = "test:airlock_outbox",
    ) -> StagingTenantBinding:
        """Mint a T2-verified ``StagingTenantBinding``."""
        return StagingTenantBinding(
            self.scope(username, tenant_id, classification_source=classification_source),
        )


def _sha256(data: bytes) -> str:
    """Return the lowercase hex SHA-256 digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


class _SteppingClock:
    """Deterministic UTC clock that advances one second per call."""

    def __init__(self, start: datetime | None = None) -> None:
        self._current = start or datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        value = self._current
        self._current = value + timedelta(seconds=1)
        return value


def _build_graph_repo(
    tmp_path: Path,
    *,
    scope: ResourceAuthorityScope,
) -> tuple[Session, ScopedAssertionRepository]:
    """Create an isolated SQLite ``grac.v1`` graph database and scoped repository."""
    graph_db = tmp_path / "graph_grac_v1.db"
    graph_engine = configure_sqlite_engine(create_engine(f"sqlite:///{graph_db}"))
    Base.metadata.create_all(graph_engine)
    ensure_relationship_assertion_schema(graph_engine)
    ensure_resource_authority_schema(graph_engine)
    session = Session(graph_engine)
    return session, ScopedAssertionRepository(session, scope, clock=_SteppingClock())


def _build_staging_repo(tmp_path: Path) -> AirlockStagingRepository:
    """Create an isolated SQLite ``coordination`` airlock staging database and repository."""
    coord_db = tmp_path / "coordination_airlock.db"
    coord_engine = create_engine(f"sqlite:///{coord_db}")
    repo = AirlockStagingRepository(coord_engine, clock=_SteppingClock())
    repo.ensure_sqlite_schema()
    return repo


def _sample_proposal(item: AirlockStagingItem, assertion_id: str) -> AssertionProposal:
    """Build a deterministic ``AssertionProposal`` from a staged airlock item."""
    meta = item.payload_metadata
    return AssertionProposal(
        assertion_id=assertion_id,
        predicate_id=str(meta.get("predicate_id", "owns_stake")),
        subject_id=str(meta.get("subject_id", "EQ_ACME")),
        object_id=str(meta.get("object_id", "EQ_TARGET")),
        method_id="airlock.webhook.v1",
        proposition=f"staged delivery {item.delivery_key} from {item.source_id}",
        effective_from=datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC),
    )


def _proposer_ctx(actor_id: str = "ingest-svc-alpha") -> AuthorityContext:
    """Build an authenticated upstream proposer ``AuthorityContext``."""
    return AuthorityContext(
        actor_id=actor_id,
        roles=frozenset({"proposer"}),
        policy_version="grac.v1.policy.2026-12",
        correlation_id="corr-airlock-001",
    )


def _reviewer_ctx(actor_id: str = "reviewer-bob", roles: frozenset[str] | None = None) -> AuthorityContext:
    """Build an authenticated reviewer ``AuthorityContext``."""
    resolved_roles = roles if roles is not None else frozenset({"acceptor"})
    return AuthorityContext(
        actor_id=actor_id,
        roles=cast(frozenset[Any], resolved_roles),
        policy_version="grac.v1.policy.2026-12",
        correlation_id="corr-airlock-review-001",
    )


@pytest.mark.unit
class TestOutboxEmitterPureStateMachine:
    """Verify deterministic digesting, assertion ID derivation, transitions, and emission planning."""

    @staticmethod
    def test_envelope_digest_is_deterministic_and_sensitive() -> None:
        """Verify envelope digest stability and tenant sensitivity."""
        raw_hash = _sha256(b'{"event":"corp_filing"}')
        d1 = compute_envelope_digest(
            tenant_id="tenant-a",
            delivery_key="deliv-1",
            raw_packet_sha256=raw_hash,
            source_id="sec-edgar",
            actor_id="ingest-bot",
            payload_metadata_json='{"schema":"v1"}',
        )
        d2 = compute_envelope_digest(
            tenant_id="tenant-a",
            delivery_key="deliv-1",
            raw_packet_sha256=raw_hash,
            source_id="sec-edgar",
            actor_id="ingest-bot",
            payload_metadata_json='{"schema":"v1"}',
        )
        d3 = compute_envelope_digest(
            tenant_id="tenant-b",
            delivery_key="deliv-1",
            raw_packet_sha256=raw_hash,
            source_id="sec-edgar",
            actor_id="ingest-bot",
            payload_metadata_json='{"schema":"v1"}',
        )
        assert d1 == d2
        assert len(d1) == 64
        assert d1 != d3

    @staticmethod
    def test_deterministic_assertion_id_is_tenant_scoped_and_uuid_formatted() -> None:
        """Verify deterministic assertion IDs are tenant-scoped RFC 9562 UUIDv8 strings."""
        id_a1 = derive_deterministic_assertion_id("tenant-a", "k-100")
        id_a2 = derive_deterministic_assertion_id("tenant-a", "k-100")
        id_b1 = derive_deterministic_assertion_id("tenant-b", "k-100")
        assert id_a1 == id_a2
        assert id_a1 != id_b1
        assert len(id_a1) == 36
        assert id_a1.count("-") == 4
        assert id_a1[14] == "8"

    @staticmethod
    def test_staging_transition_matrix_and_terminal_states() -> None:
        """Verify allowed and forbidden staging state transitions."""
        assert set(AIRLOCK_STAGING_STATES) == {
            "PROPOSED",
            "ESCALATED",
            "APPROVED_PENDING_EMIT",
            "EMITTED",
            "REJECTED",
            "SUPERSEDED_STAGING",
            "REVOKED_STAGING",
        }
        validate_staging_transition("PROPOSED", "ESCALATED")
        validate_staging_transition("ESCALATED", "APPROVED_PENDING_EMIT")
        validate_staging_transition("APPROVED_PENDING_EMIT", "EMITTED")

        with pytest.raises(OutboxTransitionError):
            validate_staging_transition("PROPOSED", "EMITTED")
        with pytest.raises(OutboxTransitionError):
            validate_staging_transition("EMITTED", "REVOKED_STAGING")
        with pytest.raises(OutboxTransitionError):
            validate_staging_transition("REJECTED", "APPROVED_PENDING_EMIT")

    @staticmethod
    def test_reviewer_separation_rejects_self_approval() -> None:
        """Verify reviewer_id must be non-empty and distinct from proposer_id."""
        validate_reviewer_separation("proposer-1", "reviewer-2")
        with pytest.raises(OutboxAuthorityError):
            validate_reviewer_separation("alice", "alice")
        with pytest.raises(OutboxAuthorityError):
            validate_reviewer_separation("alice", "   ")

    @staticmethod
    def test_verify_idempotent_delivery_detects_conflicting_replays() -> None:
        """Verify idempotent delivery matching and conflicting replay rejection."""
        raw_hash = _sha256(b"pkt-1")
        digest = _sha256(b"env-1")
        existing = OutboxEnvelope(
            tenant_id="tenant-a",
            delivery_key="dk-1",
            envelope_digest_sha256=digest,
            raw_packet_sha256=raw_hash,
            source_id="src-1",
            actor_id="actor-1",
            state="PROPOSED",
        )
        assert (
            verify_idempotent_delivery(
                existing,
                tenant_id="tenant-a",
                delivery_key="dk-1",
                envelope_digest_sha256=digest,
                raw_packet_sha256=raw_hash,
                actor_id="actor-1",
            )
            == "idempotent_match"
        )
        with pytest.raises(OutboxConflictError, match="envelope digest mismatch"):
            verify_idempotent_delivery(
                existing,
                tenant_id="tenant-a",
                delivery_key="dk-1",
                envelope_digest_sha256=_sha256(b"different"),
                raw_packet_sha256=raw_hash,
                actor_id="actor-1",
            )
        with pytest.raises(OutboxConflictError, match="actor_id mismatch"):
            verify_idempotent_delivery(
                existing,
                tenant_id="tenant-a",
                delivery_key="dk-1",
                envelope_digest_sha256=digest,
                raw_packet_sha256=raw_hash,
                actor_id="actor-2",
            )

    @staticmethod
    def test_plan_two_step_emission_modes() -> None:
        """Verify emit, idempotent_ack, conflict, and already_emitted planning modes."""
        digest = _sha256(b"env")
        raw_hash = _sha256(b"raw")
        target_id = derive_deterministic_assertion_id("tenant-a", "dk-emit")

        approved = OutboxEnvelope(
            tenant_id="tenant-a",
            delivery_key="dk-emit",
            envelope_digest_sha256=digest,
            raw_packet_sha256=raw_hash,
            source_id="src-1",
            actor_id="proposer-1",
            reviewer_id="reviewer-1",
            state="APPROVED_PENDING_EMIT",
        )
        fresh_plan = plan_two_step_emission(approved, expected_digest_sha256=digest)
        assert fresh_plan.action == "emit"
        assert fresh_plan.target_assertion_id == target_id

        retry_plan = plan_two_step_emission(
            approved,
            expected_digest_sha256=digest,
            existing_graph_assertion_id=target_id,
        )
        assert retry_plan.action == "idempotent_ack"
        assert retry_plan.target_assertion_id == target_id

        with pytest.raises(OutboxConflictError):
            plan_two_step_emission(
                approved,
                expected_digest_sha256=digest,
                existing_graph_assertion_id="00000000-0000-0000-0000-000000000000",
            )

        emitted = OutboxEnvelope(
            tenant_id="tenant-a",
            delivery_key="dk-emit",
            envelope_digest_sha256=digest,
            raw_packet_sha256=raw_hash,
            source_id="src-1",
            actor_id="proposer-1",
            reviewer_id="reviewer-1",
            state="EMITTED",
            emitted_assertion_id=target_id,
        )
        already_plan = plan_two_step_emission(emitted, expected_digest_sha256=digest)
        assert already_plan.action == "already_emitted"
        assert already_plan.target_assertion_id == target_id


@pytest.mark.unit
class TestSchemaIsolationAndZeroBodyCustody:
    """Verify strict upstream isolation from grac.v1 and zero raw evidence body storage."""

    @staticmethod
    def test_zero_grac_schema_modification_and_zero_foreign_keys() -> None:
        """Verify airlock tables stay isolated from Base and hold zero foreign keys."""
        # Airlock tables must never pollute src.data.base.Base (grac.v1 registry).
        assert "airlock_staging_items" not in Base.metadata.tables
        assert "airlock_staging_authority" not in Base.metadata.tables
        assert set(AirlockBase.metadata.tables.keys()) == {"airlock_staging_items", "airlock_staging_authority"}

        # Zero foreign keys from airlock_staging_items into relationship_* or any other table.
        table = AirlockStagingItemORM.__table__
        assert len(table.foreign_keys) == 0

        # airlock_staging_authority only references airlock_staging_items(tenant_id, staging_id).
        receipt_table = AirlockStagingAuthorityORM.__table__
        fk_targets = {fk.target_fullname for fk in receipt_table.foreign_keys}
        assert fk_targets == {"airlock_staging_items.tenant_id", "airlock_staging_items.staging_id"}

        # Frozen grac.v1 table list remains intact and untouched.
        assert len(GRAC_TABLE_NAMES) == 7
        for grac_table in GRAC_TABLE_NAMES:
            assert grac_table in Base.metadata.tables
            assert grac_table not in AirlockBase.metadata.tables

    @staticmethod
    def test_rejects_raw_evidence_bodies_in_payload_metadata() -> None:
        """Verify unlisted keys, raw body fields, binary bytes, and oversized strings fail closed."""
        bad_payloads: list[dict[str, Any]] = [
            {"raw_body": "sensitive transcript"},
            {"filing_text": "unlisted key attempting to store raw document"},
            {"body": "arbitrary raw body"},
            {"vault_ref": "x" * 600},
            {"raw_payload": "bytes-here"},
            {"vault_ref": b"binary-bytes"},
        ]
        for bad in bad_payloads:
            with pytest.raises(AirlockValidationError):
                AirlockStagingCreate(
                    tenant_id="tenant-a",
                    delivery_key="dk-bad",
                    raw_packet_sha256=_sha256(b"x"),
                    source_id="src-1",
                    actor_id="actor-1",
                    payload_metadata=bad,
                )

    @staticmethod
    def test_postgresql_runtime_ddl_fails_closed() -> None:
        """Verify PostgreSQL runtime DDL is rejected without requiring a DB driver or credentials."""
        pg_engine = cast(Engine, SimpleNamespace(url="postgresql://localhost:5432/fardb_coord"))
        repo = AirlockStagingRepository(pg_engine)
        with pytest.raises(RuntimeError, match="coordination Supabase ledger"):
            repo.ensure_sqlite_schema()


@pytest.mark.integration
class TestAirlockStagingRepositorySQLite:
    """SQLite integration tests across separate coordination and grac.v1 graph databases."""

    @staticmethod
    def test_idempotent_stage_and_conflict_rejection(tmp_path: Path) -> None:
        """Verify idempotent staging, conflict rejection, and tenant-scoped staging_id isolation."""
        staging_repo = _build_staging_repo(tmp_path)
        raw_hash = _sha256(b'{"subject":"EQ_A","object":"EQ_B"}')

        with _T3AuthorityEnv(tmp_path) as env:
            alpha_binding = env.binding("ingest-svc-alpha", TENANT_ALPHA)
            beta_binding = env.binding("ingest-svc-beta", TENANT_BETA)

            create_req = AirlockStagingCreate(
                tenant_id=TENANT_ALPHA,
                delivery_key="webhook-001",
                staging_id="evt-shared-001",
                raw_packet_sha256=raw_hash,
                source_id="bloomberg-feed",
                actor_id="ingest-svc-alpha",
                payload_metadata={"predicate_id": "owns_stake", "subject_id": "EQ_A", "object_id": "EQ_B"},
            )
            first = staging_repo.stage_item(create_req, tenant_binding=alpha_binding)
            second = staging_repo.stage_item(create_req, tenant_binding=alpha_binding)
            assert second.staging_id == first.staging_id
            assert second.envelope_digest_sha256 == first.envelope_digest_sha256
            assert second.state == "PROPOSED"

            # Conflicting replay with different metadata (different envelope digest) must fail.
            conflicting = AirlockStagingCreate(
                tenant_id=TENANT_ALPHA,
                delivery_key="webhook-001",
                raw_packet_sha256=raw_hash,
                source_id="bloomberg-feed",
                actor_id="ingest-svc-alpha",
                payload_metadata={"predicate_id": "owns_stake", "subject_id": "EQ_A", "object_id": "EQ_DIFFERENT"},
            )
            with pytest.raises(AirlockConflictError, match="envelope digest mismatch"):
                staging_repo.stage_item(conflicting, tenant_binding=alpha_binding)

            # Same-tenant staging_id collision with a new delivery_key raises AirlockConflictError (not IntegrityError).
            same_tenant_sid_collision = AirlockStagingCreate(
                tenant_id=TENANT_ALPHA,
                delivery_key="webhook-002",
                staging_id="evt-shared-001",
                raw_packet_sha256=raw_hash,
                source_id="bloomberg-feed",
                actor_id="ingest-svc-alpha",
                payload_metadata={"predicate_id": "owns_stake", "subject_id": "EQ_A", "object_id": "EQ_B"},
            )
            with pytest.raises(AirlockConflictError):
                staging_repo.stage_item(same_tenant_sid_collision, tenant_binding=alpha_binding)

            # Same delivery_key and staging_id in a different tenant is isolated and allowed.
            other_tenant = AirlockStagingCreate(
                tenant_id=TENANT_BETA,
                delivery_key="webhook-001",
                staging_id="evt-shared-001",
                raw_packet_sha256=raw_hash,
                source_id="bloomberg-feed",
                actor_id="ingest-svc-beta",
                payload_metadata={"predicate_id": "owns_stake", "subject_id": "EQ_A", "object_id": "EQ_DIFFERENT"},
            )
            beta_item = staging_repo.stage_item(other_tenant, tenant_binding=beta_binding)
            assert beta_item.tenant_id == TENANT_BETA
            assert beta_item.staging_id == "evt-shared-001"

    @staticmethod
    def test_strict_tenant_isolation_on_queries_and_mutations(tmp_path: Path) -> None:
        """Verify mandatory verified-authority tenant isolation on reads and mutations."""
        staging_repo = _build_staging_repo(tmp_path)
        with _T3AuthorityEnv(tmp_path) as env:
            alpha_binding = env.binding("proposer-a", TENANT_ALPHA)
            beta_binding = env.binding("proposer-b", TENANT_BETA)
            beta_reviewer_binding = env.binding("reviewer-b", TENANT_BETA)

            item_a = staging_repo.stage_item(
                AirlockStagingCreate(
                    tenant_id=TENANT_ALPHA,
                    delivery_key="dk-iso-1",
                    raw_packet_sha256=_sha256(b"a"),
                    source_id="src-a",
                    actor_id="proposer-a",
                    payload_metadata={"vault_ref": "vault://opaque/1"},
                ),
                tenant_binding=alpha_binding,
            )
            staging_repo.stage_item(
                AirlockStagingCreate(
                    tenant_id=TENANT_BETA,
                    delivery_key="dk-iso-2",
                    raw_packet_sha256=_sha256(b"b"),
                    source_id="src-b",
                    actor_id="proposer-b",
                    payload_metadata={"vault_ref": "vault://opaque/2"},
                ),
                tenant_binding=beta_binding,
            )

            # Cross-tenant reads return None / isolated lists.
            assert staging_repo.get_item(tenant_id=beta_binding, staging_id=item_a.staging_id) is None
            assert staging_repo.get_by_delivery_key(tenant_id=beta_binding, delivery_key="dk-iso-1") is None
            alpha_items, alpha_total = staging_repo.list_items(tenant_id=alpha_binding)
            assert alpha_total == 1
            assert [i.staging_id for i in alpha_items] == [item_a.staging_id]

            # Cross-tenant mutations raise AirlockNotFoundError.
            with pytest.raises(AirlockNotFoundError):
                staging_repo.escalate_item(
                    tenant_id=beta_binding,
                    staging_id=item_a.staging_id,
                    rationale="cross-tenant attempt",
                )
            with pytest.raises(AirlockNotFoundError):
                staging_repo.approve_for_emission(
                    tenant_id=beta_reviewer_binding,
                    staging_id=item_a.staging_id,
                    reviewer_ctx=_reviewer_ctx("reviewer-b"),
                    rationale="cross-tenant approval",
                )

            # Raw string tenant_id fails closed at the T3 repository boundary.
            with pytest.raises(AirlockAuthorityError, match="verified T2 ResourceAuthorityScope"):
                staging_repo.list_items(tenant_id=TENANT_ALPHA)  # type: ignore[arg-type]

    @staticmethod
    def test_proposer_reviewer_separation_enforced(tmp_path: Path) -> None:
        """Verify reviewer authority role binding and proposer/reviewer separation."""
        staging_repo = _build_staging_repo(tmp_path)
        with _T3AuthorityEnv(tmp_path) as env:
            alice_binding = env.binding("analyst-alice", TENANT_ALPHA)
            bob_binding = env.binding("reviewer-bob", TENANT_ALPHA)

            staged = staging_repo.stage_item(
                AirlockStagingCreate(
                    tenant_id=TENANT_ALPHA,
                    delivery_key="dk-sep-1",
                    raw_packet_sha256=_sha256(b"sep"),
                    source_id="src-1",
                    actor_id="analyst-alice",
                    payload_metadata={"vault_ref": "vault://opaque/sep"},
                ),
                tenant_binding=alice_binding,
            )
            escalated = staging_repo.escalate_item(
                tenant_id=alice_binding,
                staging_id=staged.staging_id,
                rationale="ambiguous entity confidence",
            )
            assert escalated.state == "ESCALATED"

            # Reviewer lacking acceptor role must be blocked.
            with pytest.raises(AirlockAuthorityError, match="lacks required role"):
                staging_repo.approve_for_emission(
                    tenant_id=bob_binding,
                    staging_id=staged.staging_id,
                    reviewer_ctx=_reviewer_ctx("reviewer-bob", roles=frozenset({"proposer"})),
                    rationale="unauthorized role attempt",
                )

            # Self-approval must be blocked.
            with pytest.raises(AirlockAuthorityError, match="distinct from proposer_id"):
                staging_repo.approve_for_emission(
                    tenant_id=alice_binding,
                    staging_id=staged.staging_id,
                    reviewer_ctx=_reviewer_ctx("analyst-alice"),
                    rationale="self approval attempt",
                )

            # Distinct authorized reviewer succeeds.
            approved = staging_repo.approve_for_emission(
                tenant_id=bob_binding,
                staging_id=staged.staging_id,
                reviewer_ctx=_reviewer_ctx("reviewer-bob"),
                rationale="verified against filing digest",
            )
            assert approved.state == "APPROVED_PENDING_EMIT"
            assert approved.reviewer_id == "reviewer-bob"

    @staticmethod
    def test_concurrent_issuer_emissions_persist_one_proposal(tmp_path: Path) -> None:
        """Two workers replaying one approved delivery must observe the same durable effect."""
        coordination = create_engine(f"sqlite:///{tmp_path / 'issuer-staging.db'}")
        staging = AirlockStagingRepository(coordination, clock=_SteppingClock())
        staging.ensure_sqlite_schema()
        with _T3AuthorityEnv(tmp_path) as env:
            proposer_binding = env.binding("ingest-svc-alpha", TENANT_ALPHA)
            reviewer_binding = env.binding("reviewer-bob", TENANT_ALPHA)
            staged = staging.stage_item(
                AirlockStagingCreate(
                    tenant_id=TENANT_ALPHA,
                    delivery_key="bond-issuer-42",
                    raw_packet_sha256=_sha256(b"issuer-filing-42"),
                    source_id="issuer-filings",
                    actor_id="ingest-svc-alpha",
                    payload_metadata={
                        "predicate_id": "financial.bond.issuer_reference@1",
                        "subject_id": "BOND_42",
                        "object_id": "EQ_ISSUER",
                    },
                ),
                tenant_binding=proposer_binding,
            )
            staging.approve_for_emission(
                tenant_id=reviewer_binding,
                staging_id=staged.staging_id,
                reviewer_ctx=_reviewer_ctx(),
                rationale="checked filing",
            )
            observer, _ = _build_graph_repo(tmp_path, scope=env.scope("ingest-svc-alpha", TENANT_ALPHA))
            engine = observer.get_bind()
            both_entered = Event()
            ready = Barrier(2, action=both_entered.set)

            @event.listens_for(coordination, "before_cursor_execute")
            def synchronize_writers(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
                """Require both workers to reach the staging write boundary before either can proceed."""
                if statement == "BEGIN IMMEDIATE":
                    ready.wait(timeout=10)

            def emit() -> tuple[str, str, str]:
                """Use a separate graph transaction and fresh verified authority per simultaneous request."""
                with bind_tenant_identity_authority(env.harness.config()), Session(engine) as session:
                    scope = env.scope(
                        "ingest-svc-alpha",
                        TENANT_ALPHA,
                        classification_source="test:airlock_outbox:concurrent",
                    )
                    item, assertion, event_row, action = staging.emit_approved_to_grac_with_outcome(
                        tenant_id=StagingTenantBinding(scope),
                        delivery_key=staged.delivery_key,
                        proposal_builder=_sample_proposal,
                        proposer_ctx=_proposer_ctx(),
                        graph_repo=ScopedAssertionRepository(session, scope, clock=_SteppingClock()),
                        commit_graph=session.commit,
                        expected_digest_sha256=staged.envelope_digest_sha256,
                    )
                    assert item.state == "EMITTED"
                    assert item.emitted_assertion_id == assertion.assertion_id
                    assert item.emitted_event_id == event_row.event_id
                    return action, assertion.assertion_id, event_row.event_id

            with observer:
                with ThreadPoolExecutor(max_workers=2) as workers:
                    first, second = [
                        future.result(timeout=20) for future in (workers.submit(emit), workers.submit(emit))
                    ]
                assert both_entered.is_set()
                assert {first[0], second[0]} == {"emit", "already_emitted"}
                assert first[1:] == second[1:]
                rows = observer.execute(text("SELECT predicate_id, subject_id, object_id FROM relationship_assertions"))
                assert rows.all() == [("financial.bond.issuer_reference@1", "BOND_42", "EQ_ISSUER")]
                assert observer.scalar(text("SELECT COUNT(*) FROM relationship_assertion_events")) == 1
                assert staging.list_pending_emissions(tenant_id=proposer_binding) == []

    @staticmethod
    def test_two_step_outbox_emission_crash_recovery_and_idempotency(tmp_path: Path) -> None:
        """Verify durable graph commit ordering, crash recovery, and idempotent replay."""
        staging_repo = _build_staging_repo(tmp_path)
        with _T3AuthorityEnv(tmp_path) as env:
            proposer_scope = env.scope("ingest-svc-alpha", TENANT_ALPHA, classification_source="test:outbox:emit")
            proposer_binding = StagingTenantBinding(proposer_scope)
            reviewer_binding = env.binding("reviewer-carol", TENANT_ALPHA)
            graph_session, graph_repo = _build_graph_repo(tmp_path, scope=proposer_scope)
            try:
                staged = staging_repo.stage_item(
                    AirlockStagingCreate(
                        tenant_id=TENANT_ALPHA,
                        delivery_key="dk-outbox-42",
                        raw_packet_sha256=_sha256(b"filing-42"),
                        source_id="sec-13d",
                        actor_id="ingest-svc-alpha",
                        payload_metadata={
                            "predicate_id": "owns_stake",
                            "subject_id": "EQ_INVESTOR",
                            "object_id": "EQ_ISSUER",
                        },
                    ),
                    tenant_binding=proposer_binding,
                )

                # Cannot emit before approval.
                with pytest.raises(AirlockStateTransitionError):
                    staging_repo.emit_approved_to_grac(
                        tenant_id=proposer_binding,
                        delivery_key="dk-outbox-42",
                        proposal_builder=_sample_proposal,
                        proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                        graph_repo=graph_repo,
                        commit_graph=graph_session.commit,
                    )

                staging_repo.approve_for_emission(
                    tenant_id=reviewer_binding,
                    staging_id=staged.staging_id,
                    reviewer_ctx=_reviewer_ctx("reviewer-carol"),
                    rationale="human review passed",
                )
                pending = staging_repo.list_pending_emissions(tenant_id=proposer_binding)
                assert [p.staging_id for p in pending] == [staged.staging_id]

                # Wrong expected digest must fail before touching graph_repo.
                with pytest.raises(AirlockConflictError, match="envelope digest mismatch"):
                    staging_repo.emit_approved_to_grac(
                        tenant_id=proposer_binding,
                        delivery_key="dk-outbox-42",
                        proposal_builder=_sample_proposal,
                        proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                        graph_repo=graph_repo,
                        commit_graph=graph_session.commit,
                        expected_digest_sha256=_sha256(b"wrong-digest"),
                    )

                # Wrong proposer actor (even with matching repository scope) must fail the staged-actor check.
                impostor_scope = env.scope("impostor-actor", TENANT_ALPHA, classification_source="test:outbox:impostor")
                impostor_repo = ScopedAssertionRepository(graph_session, impostor_scope)
                with pytest.raises(AirlockAuthorityError, match="staged upstream actor_id"):
                    staging_repo.emit_approved_to_grac(
                        tenant_id=StagingTenantBinding(impostor_scope),
                        delivery_key="dk-outbox-42",
                        proposal_builder=_sample_proposal,
                        proposer_ctx=_proposer_ctx("impostor-actor"),
                        graph_repo=impostor_repo,
                        commit_graph=graph_session.commit,
                    )

                # If graph commit fails, staging must remain APPROVED_PENDING_EMIT (never acknowledged).
                def _failing_graph_commit() -> None:
                    """Roll back the graph session and simulate a commit failure."""
                    graph_session.rollback()
                    raise RuntimeError("simulated graph commit failure")

                with pytest.raises(RuntimeError, match="simulated graph commit failure"):
                    staging_repo.emit_approved_to_grac(
                        tenant_id=proposer_binding,
                        delivery_key="dk-outbox-42",
                        proposal_builder=_sample_proposal,
                        proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                        graph_repo=graph_repo,
                        commit_graph=_failing_graph_commit,
                        expected_digest_sha256=staged.envelope_digest_sha256,
                    )
                after_commit_fail = staging_repo.get_by_delivery_key(
                    tenant_id=proposer_binding,
                    delivery_key="dk-outbox-42",
                )
                assert after_commit_fail is not None
                assert after_commit_fail.state == "APPROVED_PENDING_EMIT"

                # Simulate crash AFTER Step 1 (graph_repo.propose + commit_graph) and BEFORE Step 2 (outbox ack).
                def _simulate_crash_after_graph_commit(_assertion_id: str) -> None:
                    """Raise after graph commit to simulate a worker crash before staging ack."""
                    raise RuntimeError("simulated worker crash before outbox ack")

                with pytest.raises(RuntimeError, match="simulated worker crash"):
                    staging_repo.emit_approved_to_grac(
                        tenant_id=proposer_binding,
                        delivery_key="dk-outbox-42",
                        proposal_builder=_sample_proposal,
                        proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                        graph_repo=graph_repo,
                        commit_graph=graph_session.commit,
                        expected_digest_sha256=staged.envelope_digest_sha256,
                        on_graph_committed=_simulate_crash_after_graph_commit,
                    )

                # Staging item must still be APPROVED_PENDING_EMIT while graph has the Proposed assertion.
                mid_state = staging_repo.get_by_delivery_key(tenant_id=proposer_binding, delivery_key="dk-outbox-42")
                assert mid_state is not None
                assert mid_state.state == "APPROVED_PENDING_EMIT"
                assert mid_state.emitted_assertion_id is None

                # Retry recovers idempotently and acknowledges outbox to EMITTED.
                emitted_item, assertion_1, event_1 = staging_repo.emit_approved_to_grac(
                    tenant_id=proposer_binding,
                    delivery_key="dk-outbox-42",
                    proposal_builder=_sample_proposal,
                    proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                    graph_repo=graph_repo,
                    commit_graph=graph_session.commit,
                    expected_digest_sha256=staged.envelope_digest_sha256,
                )
                assert emitted_item.state == "EMITTED"
                assert emitted_item.emitted_assertion_id == assertion_1.assertion_id
                assert emitted_item.emitted_event_id == event_1.event_id
                assert emitted_item.emitted_at is not None
                assert staging_repo.list_pending_emissions(tenant_id=proposer_binding) == []

                # Second retry after EMITTED is fully idempotent.
                replayed_item, assertion_2, event_2 = staging_repo.emit_approved_to_grac(
                    tenant_id=proposer_binding,
                    delivery_key="dk-outbox-42",
                    proposal_builder=_sample_proposal,
                    proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                    graph_repo=graph_repo,
                    commit_graph=graph_session.commit,
                    expected_digest_sha256=staged.envelope_digest_sha256,
                )
                assert replayed_item.state == "EMITTED"
                assert assertion_2.assertion_id == assertion_1.assertion_id
                assert event_2.event_id == event_1.event_id
            finally:
                graph_session.close()

    @staticmethod
    def test_sqlite_immutability_triggers_block_envelope_tampering_and_deletes(tmp_path: Path) -> None:
        """Verify SQLite triggers block updates to immutable envelope columns, row deletes, and receipt tampering."""
        coord_db = tmp_path / "coord_triggers.db"
        engine = create_engine(f"sqlite:///{coord_db}")
        repo = AirlockStagingRepository(engine, clock=_SteppingClock())
        repo.ensure_sqlite_schema()

        with _T3AuthorityEnv(tmp_path) as env:
            staged = repo.stage_item(
                AirlockStagingCreate(
                    tenant_id=TENANT_ALPHA,
                    delivery_key="dk-imm-1",
                    raw_packet_sha256=_sha256(b"imm"),
                    source_id="src-1",
                    actor_id="actor-1",
                    payload_metadata={"vault_ref": "vault://opaque/imm"},
                ),
                tenant_binding=env.binding("actor-1", TENANT_ALPHA),
            )

        # Updating an immutable envelope column must abort via SQLite trigger.
        with pytest.raises(IntegrityError, match="envelope fields are immutable"), engine.begin() as conn:
            conn.execute(
                text("UPDATE airlock_staging_items SET actor_id = 'tampered' WHERE staging_id = :sid"),
                {"sid": staged.staging_id},
            )

        # Deleting a staging row must abort via SQLite trigger.
        with pytest.raises(IntegrityError, match="cannot be deleted"), engine.begin() as conn:
            conn.execute(
                text("DELETE FROM airlock_staging_items WHERE staging_id = :sid"),
                {"sid": staged.staging_id},
            )

        # Updating, deleting, or replacing an authority receipt must abort via SQLite triggers.
        with pytest.raises(IntegrityError, match="receipts are immutable"), engine.begin() as conn:
            conn.execute(
                text("UPDATE airlock_staging_authority SET registry_principal_id = :pid WHERE staging_id = :sid"),
                {"pid": "f" * 32, "sid": staged.staging_id},
            )
        with pytest.raises(IntegrityError, match="cannot be deleted"), engine.begin() as conn:
            conn.execute(
                text("DELETE FROM airlock_staging_authority WHERE staging_id = :sid"),
                {"sid": staged.staging_id},
            )
        with pytest.raises(IntegrityError, match="receipts are immutable"), engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO airlock_staging_authority "
                    "(tenant_id, staging_id, delivery_key, envelope_digest_sha256, registry_principal_id, grant_id, "
                    "custody_sequence, custody_digest, created_at) "
                    "VALUES (:tid, :sid, :dk, :dig, :pid, :gid, 1, :cdig, :ts)"
                ),
                {
                    "tid": staged.tenant_id,
                    "sid": staged.staging_id,
                    "dk": staged.delivery_key,
                    "dig": staged.envelope_digest_sha256,
                    "pid": "e" * 32,
                    "gid": "d" * 32,
                    "cdig": "c" * 64,
                    "ts": datetime.now(UTC).isoformat(),
                },
            )

        # Mismatched delivery_key / envelope_digest_sha256 receipt insert must abort via SQLite trigger.
        seed_historical_staging_item(
            repo,
            AirlockStagingCreate(
                tenant_id=TENANT_ALPHA,
                staging_id="sid-mismatch-target",
                delivery_key="dk-mismatch-real",
                raw_packet_sha256=_sha256(b"mismatch"),
                source_id="src-1",
                actor_id="actor-1",
                payload_metadata={},
            ),
            TENANT_ALPHA,
        )
        with pytest.raises(IntegrityError, match="must match its staging item envelope"), engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO airlock_staging_authority "
                    "(tenant_id, staging_id, delivery_key, envelope_digest_sha256, registry_principal_id, grant_id, "
                    "custody_sequence, custody_digest, created_at) "
                    "VALUES (:tid, 'sid-mismatch-target', 'dk-mismatch-forged', :dig, :pid, :gid, 1, :cdig, :ts)"
                ),
                {
                    "tid": TENANT_ALPHA,
                    "dig": "f" * 64,
                    "pid": "e" * 32,
                    "gid": "d" * 32,
                    "cdig": "c" * 64,
                    "ts": datetime.now(UTC).isoformat(),
                },
            )

    @staticmethod
    def test_revoked_item_blocks_emission_and_load_for_update_requires_key(tmp_path: Path) -> None:
        """Verify revoked items cannot emit to grac.v1 and _load_for_update requires a lookup key."""
        staging_repo = _build_staging_repo(tmp_path)
        with _T3AuthorityEnv(tmp_path) as env:
            proposer_scope = env.scope("ingest-svc-alpha", TENANT_ALPHA)
            proposer_binding = StagingTenantBinding(proposer_scope)
            carol_binding = env.binding("reviewer-carol", TENANT_ALPHA)
            dave_binding = env.binding("reviewer-dave", TENANT_ALPHA)
            graph_session, graph_repo = _build_graph_repo(tmp_path, scope=proposer_scope)
            try:
                staged = staging_repo.stage_item(
                    AirlockStagingCreate(
                        tenant_id=TENANT_ALPHA,
                        delivery_key="dk-revoke-1",
                        raw_packet_sha256=_sha256(b"revoke-1"),
                        source_id="sec-13d",
                        actor_id="ingest-svc-alpha",
                        payload_metadata={"predicate_id": "owns_stake", "subject_id": "EQ_1", "object_id": "EQ_2"},
                    ),
                    tenant_binding=proposer_binding,
                )
                staging_repo.approve_for_emission(
                    tenant_id=carol_binding,
                    staging_id=staged.staging_id,
                    reviewer_ctx=_reviewer_ctx("reviewer-carol"),
                    rationale="approved initially",
                )
                revoked = staging_repo.revoke_item(
                    tenant_id=dave_binding,
                    staging_id=staged.staging_id,
                    reviewer_ctx=_reviewer_ctx("reviewer-dave", roles=frozenset({"retractor"})),
                    rationale="filing withdrawn before emit",
                )
                assert revoked.state == "REVOKED_STAGING"

                with pytest.raises(AirlockStateTransitionError):
                    staging_repo.emit_approved_to_grac(
                        tenant_id=proposer_binding,
                        delivery_key="dk-revoke-1",
                        proposal_builder=_sample_proposal,
                        proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                        graph_repo=graph_repo,
                        commit_graph=graph_session.commit,
                    )

                with staging_repo._read_session() as session, pytest.raises(AirlockValidationError):
                    staging_repo._load_for_update(session, tenant_id=TENANT_ALPHA)
            finally:
                graph_session.close()

    @staticmethod
    def test_outbox_rejects_raw_repo_shared_or_foreign_scope_and_preserves_states_on_conflict(tmp_path: Path) -> None:
        """Verify C5-4/T3 outbox authority guards and immutable failure state preservation."""
        staging_repo = _build_staging_repo(tmp_path)
        with _T3AuthorityEnv(tmp_path) as env:
            alpha_scope = env.scope("ingest-svc-alpha", TENANT_ALPHA, classification_source="test:airlock_outbox:emit")
            alpha_binding = StagingTenantBinding(alpha_scope)
            carol_binding = env.binding("reviewer-carol", TENANT_ALPHA)
            graph_session, scoped_alpha = _build_graph_repo(tmp_path, scope=alpha_scope)
            try:
                # Reserved "default" and noncanonical / oversized tenant IDs are rejected at staging boundary.
                for bad_tenant in ("default", "t" * 65, "bad tenant!"):
                    with pytest.raises(AirlockValidationError):
                        staging_repo.stage_item(
                            AirlockStagingCreate(
                                tenant_id=bad_tenant,
                                delivery_key=f"dk-bad-{len(bad_tenant)}",
                                raw_packet_sha256=_sha256(b"default"),
                                source_id="sec-13d",
                                actor_id="ingest-svc-alpha",
                                payload_metadata={},
                            ),
                            tenant_binding=alpha_binding,
                        )

                staged = staging_repo.stage_item(
                    AirlockStagingCreate(
                        tenant_id=TENANT_ALPHA,
                        delivery_key="dk-auth-guard-1",
                        raw_packet_sha256=_sha256(b"auth-guard-1"),
                        source_id="sec-13d",
                        actor_id="ingest-svc-alpha",
                        payload_metadata={"predicate_id": "owns_stake", "subject_id": "EQ_1", "object_id": "EQ_2"},
                    ),
                    tenant_binding=alpha_binding,
                )
                staging_repo.approve_for_emission(
                    tenant_id=carol_binding,
                    staging_id=staged.staging_id,
                    reviewer_ctx=_reviewer_ctx("reviewer-carol"),
                    rationale="approved for authority tests",
                )

                # 1. Raw RelationshipAssertionRepository is rejected fail-closed.
                with pytest.raises(TypeError, match="ScopedAssertionRepository"):
                    staging_repo.emit_approved_to_grac(
                        tenant_id=alpha_binding,
                        delivery_key="dk-auth-guard-1",
                        proposal_builder=_sample_proposal,
                        proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                        graph_repo=RelationshipAssertionRepository(graph_session),  # type: ignore[arg-type]
                        commit_graph=graph_session.commit,
                    )

                # 2. Foreign-tenant graph scope is rejected fail-closed.
                beta_scope = env.scope("ingest-svc-beta", TENANT_BETA, classification_source="test:foreign")
                foreign_repo = ScopedAssertionRepository(graph_session, beta_scope)
                with pytest.raises(AirlockAuthorityError, match="does not match staging authority"):
                    staging_repo.emit_approved_to_grac(
                        tenant_id=alpha_binding,
                        delivery_key="dk-auth-guard-1",
                        proposal_builder=_sample_proposal,
                        proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                        graph_repo=foreign_repo,
                        commit_graph=graph_session.commit,
                    )

                # 3. Unresolved graph collision preserves APPROVED_PENDING_EMIT without acknowledgement.
                target_id = derive_deterministic_assertion_id(TENANT_ALPHA, "dk-auth-guard-1")
                RelationshipAssertionRepository(graph_session).propose(
                    _sample_proposal(staged, target_id),
                    _proposer_ctx("ingest-svc-alpha"),
                )
                graph_session.commit()
                with pytest.raises(AirlockConflictError, match="conflicts with existing resource authority"):
                    staging_repo.emit_approved_to_grac(
                        tenant_id=alpha_binding,
                        delivery_key="dk-auth-guard-1",
                        proposal_builder=_sample_proposal,
                        proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                        graph_repo=scoped_alpha,
                        commit_graph=graph_session.commit,
                    )
                still_pending = staging_repo.get_by_delivery_key(
                    tenant_id=alpha_binding,
                    delivery_key="dk-auth-guard-1",
                )
                assert still_pending is not None
                assert still_pending.state == "APPROVED_PENDING_EMIT"
                assert still_pending.emitted_assertion_id is None

                # 4. Already-emitted replay failure preserves EMITTED unchanged (never resets to APPROVED_PENDING_EMIT).
                staged_ok = staging_repo.stage_item(
                    AirlockStagingCreate(
                        tenant_id=TENANT_ALPHA,
                        delivery_key="dk-emitted-preserve-1",
                        raw_packet_sha256=_sha256(b"emitted-preserve-1"),
                        source_id="sec-13d",
                        actor_id="ingest-svc-alpha",
                        payload_metadata={"predicate_id": "owns_stake", "subject_id": "EQ_1", "object_id": "EQ_2"},
                    ),
                    tenant_binding=alpha_binding,
                )
                staging_repo.approve_for_emission(
                    tenant_id=carol_binding,
                    staging_id=staged_ok.staging_id,
                    reviewer_ctx=_reviewer_ctx("reviewer-carol"),
                    rationale="approved for emit preservation",
                )
                emitted, _a, _e = staging_repo.emit_approved_to_grac(
                    tenant_id=alpha_binding,
                    delivery_key="dk-emitted-preserve-1",
                    proposal_builder=_sample_proposal,
                    proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                    graph_repo=scoped_alpha,
                    commit_graph=graph_session.commit,
                )
                assert emitted.state == "EMITTED"

                def _wrong_prop(item: AirlockStagingItem, aid: str) -> AssertionProposal:
                    base = _sample_proposal(item, aid)
                    return AssertionProposal(
                        assertion_id=base.assertion_id,
                        predicate_id=base.predicate_id,
                        subject_id=base.subject_id,
                        object_id=base.object_id,
                        method_id=base.method_id,
                        proposition="mutated proposition on replay",
                        effective_from=base.effective_from,
                    )

                with pytest.raises(AirlockConflictError, match="proposition mismatch"):
                    staging_repo.emit_approved_to_grac(
                        tenant_id=alpha_binding,
                        delivery_key="dk-emitted-preserve-1",
                        proposal_builder=_wrong_prop,
                        proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                        graph_repo=scoped_alpha,
                        commit_graph=graph_session.commit,
                    )
                preserved = staging_repo.get_by_delivery_key(
                    tenant_id=alpha_binding,
                    delivery_key="dk-emitted-preserve-1",
                )
                assert preserved == emitted
                assert preserved is not None
                assert preserved.state == "EMITTED"
            finally:
                graph_session.close()


def seed_historical_staging_item(repo: AirlockStagingRepository, payload: AirlockStagingCreate, stored_key: str) -> str:
    """Insert a historical staging row without an ownership receipt (pre-T3 legacy row)."""
    from src.ingestion.staging_models import serialize_payload_metadata

    metadata = serialize_payload_metadata(payload.payload_metadata)
    digest = compute_envelope_digest(
        tenant_id=stored_key,
        delivery_key=payload.delivery_key,
        raw_packet_sha256=payload.raw_packet_sha256,
        source_id=payload.source_id,
        actor_id=payload.actor_id,
        payload_metadata_json=metadata,
    )
    now = datetime.now(UTC)
    with repo._write_session() as session:  # pylint: disable=protected-access
        session.add(
            AirlockStagingItemORM(
                staging_id=payload.staging_id or "historical-id",
                tenant_id=stored_key,
                delivery_key=payload.delivery_key,
                state="PROPOSED",
                envelope_digest_sha256=digest,
                raw_packet_sha256=payload.raw_packet_sha256,
                source_id=payload.source_id,
                actor_id=payload.actor_id,
                payload_metadata_json=metadata,
                created_at=now,
                updated_at=now,
            )
        )
    return digest


def test_t3_historical_row_without_receipt_is_denied_without_mutation_or_retrospective_attachment(
    tmp_path: Path,
) -> None:
    """Historical rows without receipts (even canonical tid_<32 hex>) fail closed with zero mutation."""
    engine = create_engine(f"sqlite:///{tmp_path / 'historical_t3.db'}")
    repo = AirlockStagingRepository(engine)
    try:
        repo.ensure_sqlite_schema()
        canonical_payload = AirlockStagingCreate(
            tenant_id=TENANT_ALPHA,
            staging_id="historical-canonical-id",
            delivery_key="historic-canonical-key",
            raw_packet_sha256="a" * 64,
            source_id="feed",
            actor_id="proposer-a",
            payload_metadata={},
        )
        canonical_digest = seed_historical_staging_item(repo, canonical_payload, TENANT_ALPHA)
        mixed_case_payload = AirlockStagingCreate(
            tenant_id=TENANT_ALPHA,
            staging_id="historical-mixed-id",
            delivery_key="historic-mixed-key",
            raw_packet_sha256="b" * 64,
            source_id="feed",
            actor_id="proposer-a",
            payload_metadata={},
        )
        seed_historical_staging_item(repo, mixed_case_payload, "Tenant-Alpha")

        with _T3AuthorityEnv(tmp_path) as env:
            binding = env.binding("proposer-a", TENANT_ALPHA)
            reviewer_binding = env.binding("reviewer-bob", TENANT_ALPHA)

            # Reads exclude unverified historical rows.
            assert repo.get_item(tenant_id=binding, staging_id="historical-canonical-id") is None
            assert repo.get_by_delivery_key(tenant_id=binding, delivery_key="historic-canonical-key") is None
            rows, total = repo.list_items(tenant_id=binding)
            assert (rows, total) == ([], 0)

            # Retry / retrospective receipt attachment fails closed without attaching a receipt.
            with pytest.raises(AirlockAuthorityError, match="lacks verified ownership receipt"):
                repo.stage_item(
                    replace(canonical_payload, envelope_digest_sha256=canonical_digest), tenant_binding=binding
                )

            # Review / escalation fail closed.
            with pytest.raises(AirlockAuthorityError, match="lacks verified ownership receipt"):
                repo.escalate_item(
                    tenant_id=binding,
                    staging_id="historical-canonical-id",
                    rationale="attempt to claim historical row",
                )
            with pytest.raises(AirlockAuthorityError, match="lacks verified ownership receipt"):
                repo.approve_for_emission(
                    tenant_id=reviewer_binding,
                    staging_id="historical-canonical-id",
                    reviewer_ctx=_reviewer_ctx("reviewer-bob"),
                    rationale="attempt to approve historical row",
                )

        # Verify historical rows remain untouched and zero receipts were created.
        with engine.connect() as conn:
            receipt_count = conn.execute(text("SELECT COUNT(*) FROM airlock_staging_authority")).scalar_one()
            item_rows = conn.execute(
                text(
                    "SELECT tenant_id, staging_id, state, envelope_digest_sha256 FROM airlock_staging_items ORDER BY staging_id"
                )
            ).all()
        assert receipt_count == 0
        assert len(item_rows) == 2
        assert item_rows[0] == (TENANT_ALPHA, "historical-canonical-id", "PROPOSED", canonical_digest)
        assert item_rows[1][0] == "Tenant-Alpha"
        assert item_rows[1][2] == "PROPOSED"
    finally:
        engine.dispose()


def test_t3_atomic_receipt_creation_and_rollback_on_partial_receipt_failure(tmp_path: Path) -> None:
    """Staging item and ownership receipt persist atomically; receipt failure leaves zero orphan rows."""
    engine = create_engine(f"sqlite:///{tmp_path / 'atomic_receipt.db'}")
    repo = AirlockStagingRepository(engine)
    try:
        repo.ensure_sqlite_schema()
        with _T3AuthorityEnv(tmp_path) as env:
            binding = env.binding("proposer-a", TENANT_ALPHA)

            # Force a failure on airlock_staging_authority insert to prove atomic rollback.
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "CREATE TRIGGER trg_test_fail_receipt_insert "
                        "BEFORE INSERT ON airlock_staging_authority "
                        "BEGIN SELECT RAISE(ABORT, 'simulated receipt write failure'); END;"
                    )
                )

            with pytest.raises(AirlockConflictError, match="staging conflict"):
                repo.stage_item(
                    AirlockStagingCreate(
                        tenant_id=TENANT_ALPHA,
                        delivery_key="dk-atomic-fail",
                        staging_id="sid-atomic-fail",
                        raw_packet_sha256=_sha256(b"atomic-fail"),
                        source_id="src-atomic",
                        actor_id="proposer-a",
                        payload_metadata={},
                    ),
                    tenant_binding=binding,
                )

            with engine.connect() as conn:
                assert conn.execute(text("SELECT COUNT(*) FROM airlock_staging_items")).scalar_one() == 0
                assert conn.execute(text("SELECT COUNT(*) FROM airlock_staging_authority")).scalar_one() == 0

            # Drop simulated failure trigger and confirm normal atomic staging persists both rows.
            with engine.begin() as conn:
                conn.execute(text("DROP TRIGGER trg_test_fail_receipt_insert"))

            staged = repo.stage_item(
                AirlockStagingCreate(
                    tenant_id=TENANT_ALPHA,
                    delivery_key="dk-atomic-ok",
                    staging_id="sid-atomic-ok",
                    raw_packet_sha256=_sha256(b"atomic-ok"),
                    source_id="src-atomic",
                    actor_id="proposer-a",
                    payload_metadata={},
                ),
                tenant_binding=binding,
            )
            with engine.connect() as conn:
                receipt = conn.execute(
                    text(
                        "SELECT tenant_id, staging_id, delivery_key, envelope_digest_sha256, "
                        "registry_principal_id, grant_id, custody_sequence "
                        "FROM airlock_staging_authority WHERE tenant_id = :tid AND staging_id = :sid"
                    ),
                    {"tid": TENANT_ALPHA, "sid": staged.staging_id},
                ).one()
            assert receipt[0] == TENANT_ALPHA
            assert receipt[1] == "sid-atomic-ok"
            assert receipt[2] == "dk-atomic-ok"
            assert receipt[3] == staged.envelope_digest_sha256
            assert receipt[4] == env.principals["proposer-a"]
            assert receipt[5] == env.grants[(TENANT_ALPHA, "proposer-a")]
            assert receipt[6] >= 1
    finally:
        engine.dispose()


def test_t3_revoked_proposer_denied_while_other_authorized_member_processes_item(tmp_path: Path) -> None:
    """Revoking the original proposer denies them new ops without invalidating tenant ownership for other members."""
    staging_repo = _build_staging_repo(tmp_path)
    with _T3AuthorityEnv(tmp_path) as env:
        proposer_binding = env.binding("proposer-a", TENANT_ALPHA)
        staged = staging_repo.stage_item(
            AirlockStagingCreate(
                tenant_id=TENANT_ALPHA,
                delivery_key="dk-revoked-proposer",
                raw_packet_sha256=_sha256(b"revoked-proposer"),
                source_id="src-1",
                actor_id="proposer-a",
                payload_metadata={"predicate_id": "owns_stake", "subject_id": "EQ_1", "object_id": "EQ_2"},
            ),
            tenant_binding=proposer_binding,
        )

        # Revoke proposer-a's grant and advance custody.
        old_grant = env.grants[(TENANT_ALPHA, "proposer-a")]
        env.harness.revoke(old_grant, ref="revoke-proposer-a")
        env.harness.publish_checkpoint()

        # Revoked original proposer is denied using their old scope.
        with pytest.raises(AirlockAuthorityError):
            staging_repo.get_item(tenant_id=proposer_binding, staging_id=staged.staging_id)

        # Another legitimately authorized tenant member can still read and approve the item.
        reviewer_binding = env.binding("reviewer-bob", TENANT_ALPHA)
        fetched = staging_repo.get_item(tenant_id=reviewer_binding, staging_id=staged.staging_id)
        assert fetched is not None
        assert fetched.staging_id == staged.staging_id

        approved = staging_repo.approve_for_emission(
            tenant_id=reviewer_binding,
            staging_id=staged.staging_id,
            reviewer_ctx=_reviewer_ctx("reviewer-bob"),
            rationale="approved after original proposer left",
        )
        assert approved.state == "APPROVED_PENDING_EMIT"

        # Re-granting proposer-a with a new grant must NOT resurrect the old revoked scope.
        env.harness.grant(TENANT_ALPHA, env.principals["proposer-a"], ref="regrant-proposer-a")
        env.harness.publish_checkpoint()
        with pytest.raises(AirlockAuthorityError):
            staging_repo.get_item(tenant_id=proposer_binding, staging_id=staged.staging_id)

        # Freshly authorized scope under the new grant succeeds.
        fresh_binding = env.binding("proposer-a", TENANT_ALPHA)
        refetched = staging_repo.get_item(tenant_id=fresh_binding, staging_id=staged.staging_id)
        assert refetched is not None
        assert refetched.state == "APPROVED_PENDING_EMIT"
