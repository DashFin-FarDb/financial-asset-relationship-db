# ruff: noqa: S101
"""Unit and SQLite integration tests for ADR 0014 airlock staging tables and two-step outbox."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.data.base import Base
from src.data.database import configure_sqlite_engine
from src.data.relationship_assertion_db_models import GRAC_TABLE_NAMES
from src.data.relationship_assertion_repository import RelationshipAssertionRepository
from src.data.relationship_assertion_schema import ensure_relationship_assertion_schema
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
    AirlockStagingCreate,
    AirlockStagingItem,
    AirlockStagingItemORM,
    AirlockStateTransitionError,
    AirlockValidationError,
)
from src.ingestion.staging_repository import AirlockStagingRepository

UTC = timezone.utc


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _SteppingClock:
    def __init__(self, start: datetime | None = None) -> None:
        self._current = start or datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        value = self._current
        self._current = value + timedelta(seconds=1)
        return value


def _build_graph_repo(tmp_path: Path) -> tuple[Session, RelationshipAssertionRepository]:
    graph_db = tmp_path / "graph_grac_v1.db"
    graph_engine = configure_sqlite_engine(create_engine(f"sqlite:///{graph_db}"))
    Base.metadata.create_all(graph_engine)
    ensure_relationship_assertion_schema(graph_engine)
    session = Session(graph_engine)
    return session, RelationshipAssertionRepository(session, clock=_SteppingClock())


def _build_staging_repo(tmp_path: Path) -> AirlockStagingRepository:
    coord_db = tmp_path / "coordination_airlock.db"
    coord_engine = create_engine(f"sqlite:///{coord_db}")
    repo = AirlockStagingRepository(coord_engine, clock=_SteppingClock())
    repo.ensure_sqlite_schema()
    return repo


def _sample_proposal(item: AirlockStagingItem, assertion_id: str) -> AssertionProposal:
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
    return AuthorityContext(
        actor_id=actor_id,
        roles=frozenset({"proposer"}),
        policy_version="grac.v1.policy.2026-12",
        correlation_id="corr-airlock-001",
    )


@pytest.mark.unit
class TestOutboxEmitterPureStateMachine:
    """Verify deterministic digesting, assertion ID derivation, transitions, and emission planning."""

    @staticmethod
    def test_envelope_digest_is_deterministic_and_sensitive() -> None:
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
        id_a1 = derive_deterministic_assertion_id("tenant-a", "k-100")
        id_a2 = derive_deterministic_assertion_id("tenant-a", "k-100")
        id_b1 = derive_deterministic_assertion_id("tenant-b", "k-100")
        assert id_a1 == id_a2
        assert id_a1 != id_b1
        assert len(id_a1) == 36
        assert id_a1.count("-") == 4

    @staticmethod
    def test_staging_transition_matrix_and_terminal_states() -> None:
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
        validate_reviewer_separation("proposer-1", "reviewer-2")
        with pytest.raises(OutboxAuthorityError):
            validate_reviewer_separation("alice", "alice")
        with pytest.raises(OutboxAuthorityError):
            validate_reviewer_separation("alice", "   ")

    @staticmethod
    def test_verify_idempotent_delivery_detects_conflicting_replays() -> None:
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
        # Airlock tables must never pollute src.data.base.Base (grac.v1 registry).
        assert "airlock_staging_items" not in Base.metadata.tables
        assert set(AirlockBase.metadata.tables.keys()) == {"airlock_staging_items"}

        # Zero foreign keys from airlock_staging_items into relationship_* or any other table.
        table = AirlockStagingItemORM.__table__
        assert len(table.foreign_keys) == 0

        # Frozen grac.v1 table list remains intact and untouched.
        assert len(GRAC_TABLE_NAMES) == 7
        for grac_table in GRAC_TABLE_NAMES:
            assert grac_table in Base.metadata.tables
            assert grac_table not in AirlockBase.metadata.tables

    @staticmethod
    def test_rejects_raw_evidence_bodies_in_payload_metadata() -> None:
        bad_payloads: list[dict[str, Any]] = [
            {"raw_body": "sensitive transcript"},
            {"nested": {"evidence_body": "pii-blob"}},
            {"raw_payload": "bytes-here"},
            {"chunk": b"binary-bytes"},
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
        pg_engine = create_engine("postgresql+psycopg2://user:pass@localhost:5432/fardb_coord")
        repo = AirlockStagingRepository(pg_engine)
        with pytest.raises(RuntimeError, match="coordination Supabase ledger"):
            repo.ensure_sqlite_schema()


@pytest.mark.integration
class TestAirlockStagingRepositorySQLite:
    """SQLite integration tests across separate coordination and grac.v1 graph databases."""

    @staticmethod
    def test_idempotent_stage_and_conflict_rejection(tmp_path: Path) -> None:
        staging_repo = _build_staging_repo(tmp_path)
        raw_hash = _sha256(b'{"subject":"EQ_A","object":"EQ_B"}')

        create_req = AirlockStagingCreate(
            tenant_id="tenant-alpha",
            delivery_key="webhook-001",
            raw_packet_sha256=raw_hash,
            source_id="bloomberg-feed",
            actor_id="ingest-svc-alpha",
            payload_metadata={"predicate_id": "owns_stake", "subject_id": "EQ_A", "object_id": "EQ_B"},
        )
        first = staging_repo.stage_item(create_req)
        second = staging_repo.stage_item(create_req)
        assert second.staging_id == first.staging_id
        assert second.envelope_digest_sha256 == first.envelope_digest_sha256
        assert second.state == "PROPOSED"

        # Conflicting replay with different metadata (different envelope digest) must fail.
        conflicting = AirlockStagingCreate(
            tenant_id="tenant-alpha",
            delivery_key="webhook-001",
            raw_packet_sha256=raw_hash,
            source_id="bloomberg-feed",
            actor_id="ingest-svc-alpha",
            payload_metadata={"predicate_id": "owns_stake", "subject_id": "EQ_A", "object_id": "EQ_DIFFERENT"},
        )
        with pytest.raises(AirlockConflictError, match="envelope digest mismatch"):
            staging_repo.stage_item(conflicting)

        # Same delivery_key in a different tenant is isolated and allowed.
        other_tenant = AirlockStagingCreate(
            tenant_id="tenant-beta",
            delivery_key="webhook-001",
            raw_packet_sha256=raw_hash,
            source_id="bloomberg-feed",
            actor_id="ingest-svc-beta",
            payload_metadata={"predicate_id": "owns_stake", "subject_id": "EQ_A", "object_id": "EQ_DIFFERENT"},
        )
        beta_item = staging_repo.stage_item(other_tenant)
        assert beta_item.tenant_id == "tenant-beta"
        assert beta_item.staging_id != first.staging_id

    @staticmethod
    def test_strict_tenant_isolation_on_queries_and_mutations(tmp_path: Path) -> None:
        staging_repo = _build_staging_repo(tmp_path)
        item_a = staging_repo.stage_item(
            AirlockStagingCreate(
                tenant_id="tenant-alpha",
                delivery_key="dk-iso-1",
                raw_packet_sha256=_sha256(b"a"),
                source_id="src-a",
                actor_id="proposer-a",
                payload_metadata={"vault_ref": "vault://opaque/1"},
            )
        )
        staging_repo.stage_item(
            AirlockStagingCreate(
                tenant_id="tenant-beta",
                delivery_key="dk-iso-2",
                raw_packet_sha256=_sha256(b"b"),
                source_id="src-b",
                actor_id="proposer-b",
                payload_metadata={"vault_ref": "vault://opaque/2"},
            )
        )

        # Cross-tenant reads return None / isolated lists.
        assert staging_repo.get_item(tenant_id="tenant-beta", staging_id=item_a.staging_id) is None
        assert staging_repo.get_by_delivery_key(tenant_id="tenant-beta", delivery_key="dk-iso-1") is None
        alpha_items, alpha_total = staging_repo.list_items(tenant_id="tenant-alpha")
        assert alpha_total == 1
        assert [i.staging_id for i in alpha_items] == [item_a.staging_id]

        # Cross-tenant mutations raise AirlockNotFoundError.
        with pytest.raises(AirlockNotFoundError):
            staging_repo.escalate_item(
                tenant_id="tenant-beta",
                staging_id=item_a.staging_id,
                rationale="cross-tenant attempt",
            )
        with pytest.raises(AirlockNotFoundError):
            staging_repo.approve_for_emission(
                tenant_id="tenant-beta",
                staging_id=item_a.staging_id,
                reviewer_id="reviewer-b",
                rationale="cross-tenant approval",
            )

        # Empty tenant_id fails validation.
        with pytest.raises(AirlockValidationError):
            staging_repo.list_items(tenant_id="   ")

    @staticmethod
    def test_proposer_reviewer_separation_enforced(tmp_path: Path) -> None:
        staging_repo = _build_staging_repo(tmp_path)
        staged = staging_repo.stage_item(
            AirlockStagingCreate(
                tenant_id="tenant-alpha",
                delivery_key="dk-sep-1",
                raw_packet_sha256=_sha256(b"sep"),
                source_id="src-1",
                actor_id="analyst-alice",
                payload_metadata={"vault_ref": "vault://opaque/sep"},
            )
        )
        escalated = staging_repo.escalate_item(
            tenant_id="tenant-alpha",
            staging_id=staged.staging_id,
            rationale="ambiguous entity confidence",
        )
        assert escalated.state == "ESCALATED"

        # Self-approval must be blocked.
        with pytest.raises(AirlockAuthorityError, match="distinct from proposer_id"):
            staging_repo.approve_for_emission(
                tenant_id="tenant-alpha",
                staging_id=staged.staging_id,
                reviewer_id="analyst-alice",
                rationale="self approval attempt",
            )

        # Distinct reviewer succeeds.
        approved = staging_repo.approve_for_emission(
            tenant_id="tenant-alpha",
            staging_id=staged.staging_id,
            reviewer_id="reviewer-bob",
            rationale="verified against filing digest",
        )
        assert approved.state == "APPROVED_PENDING_EMIT"
        assert approved.reviewer_id == "reviewer-bob"

    @staticmethod
    def test_two_step_outbox_emission_crash_recovery_and_idempotency(tmp_path: Path) -> None:
        staging_repo = _build_staging_repo(tmp_path)
        graph_session, graph_repo = _build_graph_repo(tmp_path)
        try:
            staged = staging_repo.stage_item(
                AirlockStagingCreate(
                    tenant_id="tenant-alpha",
                    delivery_key="dk-outbox-42",
                    raw_packet_sha256=_sha256(b"filing-42"),
                    source_id="sec-13d",
                    actor_id="ingest-svc-alpha",
                    payload_metadata={
                        "predicate_id": "owns_stake",
                        "subject_id": "EQ_INVESTOR",
                        "object_id": "EQ_ISSUER",
                    },
                )
            )

            # Cannot emit before approval.
            with pytest.raises(AirlockStateTransitionError):
                staging_repo.emit_approved_to_grac(
                    tenant_id="tenant-alpha",
                    delivery_key="dk-outbox-42",
                    proposal_builder=_sample_proposal,
                    proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                    graph_repo=graph_repo,
                )

            staging_repo.approve_for_emission(
                tenant_id="tenant-alpha",
                staging_id=staged.staging_id,
                reviewer_id="reviewer-carol",
                rationale="human review passed",
            )
            pending = staging_repo.list_pending_emissions(tenant_id="tenant-alpha")
            assert [p.staging_id for p in pending] == [staged.staging_id]

            # Wrong expected digest must fail before touching graph_repo.
            with pytest.raises(AirlockConflictError, match="envelope digest mismatch"):
                staging_repo.emit_approved_to_grac(
                    tenant_id="tenant-alpha",
                    delivery_key="dk-outbox-42",
                    proposal_builder=_sample_proposal,
                    proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                    graph_repo=graph_repo,
                    expected_digest_sha256=_sha256(b"wrong-digest"),
                )

            # Wrong proposer actor must fail before touching graph_repo.
            with pytest.raises(AirlockAuthorityError, match="does not match staged upstream actor_id"):
                staging_repo.emit_approved_to_grac(
                    tenant_id="tenant-alpha",
                    delivery_key="dk-outbox-42",
                    proposal_builder=_sample_proposal,
                    proposer_ctx=_proposer_ctx("impostor-actor"),
                    graph_repo=graph_repo,
                )

            # Simulate crash AFTER Step 1 (graph_repo.propose) and BEFORE Step 2 (outbox ack).
            def _simulate_crash_after_graph_commit(_assertion_id: str) -> None:
                graph_session.commit()
                raise RuntimeError("simulated worker crash before outbox ack")

            with pytest.raises(RuntimeError, match="simulated worker crash"):
                staging_repo.emit_approved_to_grac(
                    tenant_id="tenant-alpha",
                    delivery_key="dk-outbox-42",
                    proposal_builder=_sample_proposal,
                    proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                    graph_repo=graph_repo,
                    expected_digest_sha256=staged.envelope_digest_sha256,
                    on_graph_committed=_simulate_crash_after_graph_commit,
                )

            # Staging item must still be APPROVED_PENDING_EMIT while graph has the Proposed assertion.
            mid_state = staging_repo.get_by_delivery_key(tenant_id="tenant-alpha", delivery_key="dk-outbox-42")
            assert mid_state is not None
            assert mid_state.state == "APPROVED_PENDING_EMIT"
            assert mid_state.emitted_assertion_id is None

            # Retry recovers idempotently and acknowledges outbox to EMITTED.
            emitted_item, assertion_1, event_1 = staging_repo.emit_approved_to_grac(
                tenant_id="tenant-alpha",
                delivery_key="dk-outbox-42",
                proposal_builder=_sample_proposal,
                proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                graph_repo=graph_repo,
                expected_digest_sha256=staged.envelope_digest_sha256,
            )
            graph_session.commit()
            assert emitted_item.state == "EMITTED"
            assert emitted_item.emitted_assertion_id == assertion_1.assertion_id
            assert emitted_item.emitted_event_id == event_1.event_id
            assert emitted_item.emitted_at is not None
            assert staging_repo.list_pending_emissions(tenant_id="tenant-alpha") == []

            # Second retry after EMITTED is fully idempotent.
            replayed_item, assertion_2, event_2 = staging_repo.emit_approved_to_grac(
                tenant_id="tenant-alpha",
                delivery_key="dk-outbox-42",
                proposal_builder=_sample_proposal,
                proposer_ctx=_proposer_ctx("ingest-svc-alpha"),
                graph_repo=graph_repo,
                expected_digest_sha256=staged.envelope_digest_sha256,
            )
            assert replayed_item.state == "EMITTED"
            assert assertion_2.assertion_id == assertion_1.assertion_id
            assert event_2.event_id == event_1.event_id
        finally:
            graph_session.close()

    @staticmethod
    def test_sqlite_immutability_triggers_block_envelope_tampering_and_deletes(tmp_path: Path) -> None:
        coord_db = tmp_path / "coord_triggers.db"
        engine = create_engine(f"sqlite:///{coord_db}")
        repo = AirlockStagingRepository(engine, clock=_SteppingClock())
        repo.ensure_sqlite_schema()

        staged = repo.stage_item(
            AirlockStagingCreate(
                tenant_id="tenant-alpha",
                delivery_key="dk-imm-1",
                raw_packet_sha256=_sha256(b"imm"),
                source_id="src-1",
                actor_id="actor-1",
                payload_metadata={"vault_ref": "vault://opaque/imm"},
            )
        )

        # Updating an immutable envelope column must abort via SQLite trigger.
        with pytest.raises(IntegrityError, match="envelope fields are immutable"):
            with engine.begin() as conn:
                conn.execute(
                    text("UPDATE airlock_staging_items SET actor_id = 'tampered' WHERE staging_id = :sid"),
                    {"sid": staged.staging_id},
                )

        # Deleting a staging row must abort via SQLite trigger.
        with pytest.raises(IntegrityError, match="cannot be deleted"):
            with engine.begin() as conn:
                conn.execute(
                    text("DELETE FROM airlock_staging_items WHERE staging_id = :sid"),
                    {"sid": staged.staging_id},
                )
