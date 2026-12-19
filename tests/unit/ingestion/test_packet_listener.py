# ruff: noqa: S101, S105, S106
"""Unit tests for SignedTCPPacketServer and SignedUDPDatagramProtocol real-time packet listeners."""

from __future__ import annotations

import asyncio
import json
import struct
import time
from contextlib import contextmanager

import pytest

from src.ingestion.entity_resolver import CanonicalEntity, DeterministicEntityResolver
from src.ingestion.packet_listener import (
    PacketListenerConfig,
    SignedTCPPacketServer,
    SignedUDPDatagramProtocol,
    build_signed_packet_datagram,
)
from src.ingestion.pipeline import IngestionAirlockPipeline
from src.ingestion.quarantine import QuarantineLedger


def _make_dry_pipeline(ledger: QuarantineLedger) -> IngestionAirlockPipeline:
    resolver = DeterministicEntityResolver(
        [
            CanonicalEntity("AAPL_BOND_2030", "AAPL30", "Apple 2030 Senior Note", "Bond"),
            CanonicalEntity("AAPL", "AAPL", "Apple Inc.", "Equity"),
        ]
    )
    return IngestionAirlockPipeline(entity_resolver=resolver, quarantine_ledger=ledger)


@contextmanager
def _null_session():
    yield None


@pytest.mark.unit
class TestPacketListeners:
    """Verify HMAC-signed UDP and framed TCP packet listeners fail closed on unsigned/forged traffic."""

    @staticmethod
    def test_udp_retains_only_bounded_recent_outcomes() -> None:
        ledger = QuarantineLedger()
        proto = SignedUDPDatagramProtocol(
            pipeline_factory=lambda _s: _make_dry_pipeline(ledger),
            session_provider=_null_session,
            secrets_by_id={"desk_1": "test-" + "x" * 32},
            dry_run=True,
        )
        for _ in range(1025):
            proto.datagram_received(b"{}", ("127.0.0.1", 1234))
        assert len(proto.processed_outcomes) == 1024

    @staticmethod
    def test_refuses_unsigned_udp_and_non_tls_public_tcp_at_startup() -> None:
        ledger = QuarantineLedger()
        with pytest.raises(ValueError, match="unsigned packets forbidden"):
            SignedUDPDatagramProtocol(
                pipeline_factory=lambda _s: _make_dry_pipeline(ledger),
                session_provider=_null_session,
                secrets_by_id={},
                dry_run=True,
            )

        secret = "0123456789abcdef0123456789abcdef_tcp_secret"
        with pytest.raises(ValueError, match="TLS ssl_context is mandatory"):
            SignedTCPPacketServer(
                host="0.0.0.0",  # noqa: S104 - explicitly verifying rejection of non-loopback non-TLS bind
                port=0,
                pipeline_factory=lambda _s: _make_dry_pipeline(ledger),
                session_provider=_null_session,
                secrets_by_id={"desk_1": secret},
                ssl_context=None,
                allow_plaintext_loopback=True,
                dry_run=True,
            )

    @staticmethod
    def test_signed_udp_accepts_authentic_messy_packet_and_quarantines_spoofed() -> None:
        ledger = QuarantineLedger()
        secret = "test-" + "x" * 32
        proto = SignedUDPDatagramProtocol(
            pipeline_factory=lambda _s: _make_dry_pipeline(ledger),
            session_provider=_null_session,
            secrets_by_id={"desk_1": secret},
            dry_run=True,
        )

        now_ts = int(time.time())
        valid_dgram = build_signed_packet_datagram(
            key_id="desk_1",
            secret=secret,
            timestamp=now_ts,
            nonce="udp-nonce-00001",
            data={
                "subj": "AAPL_BND_2030",
                "issr": "Apple Incorporated",
                "pred": "bond_issuer",
                "as_of": "2026-12-09T12:00:00Z",
            },
        )
        proto.datagram_received(valid_dgram, ("127.0.0.1", 55000))
        assert len(proto.processed_outcomes) == 1
        assert proto.processed_outcomes[0].outcome == "dry_run_valid"
        assert proto.processed_outcomes[0].subject_id == "AAPL_BOND_2030"
        assert proto.processed_outcomes[0].object_id == "AAPL"

        # Replay of identical UDP datagram must be quarantined as packet_nonce_replayed
        proto.datagram_received(valid_dgram, ("127.0.0.1", 55000))
        assert proto.processed_outcomes[1].outcome == "quarantined"
        assert proto.processed_outcomes[1].quarantine_reason == "packet_nonce_replayed"

        # Forged UDP datagram quarantined as hmac_signature_mismatch
        forged = valid_dgram.replace(b"udp-nonce-00001", b"udp-nonce-99999")
        proto.datagram_received(forged, ("127.0.0.1", 55000))
        assert proto.processed_outcomes[2].outcome == "quarantined"
        assert proto.processed_outcomes[2].quarantine_reason == "hmac_signature_mismatch"

    @staticmethod
    @pytest.mark.asyncio
    async def test_length_prefixed_tcp_packet_server_roundtrip() -> None:
        ledger = QuarantineLedger()
        secret = "0123456789abcdef0123456789abcdef_tcp_secret"
        server = SignedTCPPacketServer(
            host="127.0.0.1",
            port=0,
            pipeline_factory=lambda _s: _make_dry_pipeline(ledger),
            session_provider=_null_session,
            secrets_by_id={"desk_tcp": secret},
            allow_plaintext_loopback=True,
            config=PacketListenerConfig(framing_mode="length_prefixed"),
            dry_run=True,
        )
        host, port = await server.start()
        try:
            reader, writer = await asyncio.open_connection(host, port)
            frame = build_signed_packet_datagram(
                key_id="desk_tcp",
                secret=secret,
                timestamp=int(time.time()),
                nonce="tcp-nonce-00001",
                data={
                    "subject": "AAPL_BOND_2030",
                    "object": "AAPL",
                    "predicate": "financial.bond.issuer_reference@1",
                    "effective_from": "2026-12-09T00:00:00Z",
                },
            )
            writer.write(struct.pack(">I", len(frame)) + frame)
            await writer.drain()

            ack_hdr = await reader.readexactly(4)
            (ack_len,) = struct.unpack(">I", ack_hdr)
            ack_body = await reader.readexactly(ack_len)
            ack = json.loads(ack_body.decode("utf-8"))

            assert ack["outcome"] == "dry_run_valid"
            assert ack["confidence_bp"] == 10_000
            writer.close()
            await writer.wait_closed()
        finally:
            await server.stop()

    @staticmethod
    def test_durable_udp_listener_fails_closed_when_unmapped_and_persists_when_bound(tmp_path) -> None:
        """Durable packet listener fails closed without trusted authority_resolver and binds authority when mapped."""
        from sqlalchemy import select

        from src.data.database import create_engine_from_url, create_session_factory, init_db
        from src.data.relationship_assertion_db_models import RelationshipAssertionORM
        from src.data.repository import AssetGraphRepository, session_scope
        from src.data.resource_authority import ResourceAuthorityScope
        from src.data.resource_authority_db_models import AssertionResourceAuthorityORM
        from src.data.sample_data import create_sample_database

        db_path = tmp_path / "udp_listener.db"
        engine = create_engine_from_url(f"sqlite:///{db_path.as_posix()}")
        init_db(engine)
        sf = create_session_factory(engine)
        with session_scope(sf) as session:
            AssetGraphRepository(session).save_graph(create_sample_database())

        try:
            ledger = QuarantineLedger()
            secret = "test-" + "z" * 32
            resolver = DeterministicEntityResolver(
                [
                    CanonicalEntity("AAPL_BOND_2030", "AAPL30", "Apple 2030 Senior Note", "Bond"),
                    CanonicalEntity("AAPL", "AAPL", "Apple Inc.", "Equity"),
                ]
            )
            now_ts = int(time.time())
            packet_data = {
                "subject": "AAPL_BOND_2030",
                "object": "AAPL",
                "predicate": "bond_issuer",
                "effective_from": "2026-12-09T12:00:00Z",
            }

            # 1. Durable UDP without authority_resolver fails closed with zero DB and zero quarantine writes.
            unmapped_proto = SignedUDPDatagramProtocol(
                pipeline_factory=lambda _s: IngestionAirlockPipeline(
                    entity_resolver=resolver,
                    quarantine_ledger=ledger,
                    tenant_id="tenant-alpha",
                ),
                session_provider=lambda: session_scope(sf),
                secrets_by_id={"desk_1": secret},
                dry_run=False,
            )
            dgram_1 = build_signed_packet_datagram(
                key_id="desk_1",
                secret=secret,
                timestamp=now_ts,
                nonce="udp-durable-unmapped-1",
                data=packet_data,
            )
            unmapped_proto.datagram_received(dgram_1, ("127.0.0.1", 55001))
            assert unmapped_proto.processed_outcomes[-1].outcome == "quarantined"
            assert unmapped_proto.processed_outcomes[-1].quarantine_reason == "unmapped_packet_source_authority"
            assert ledger.total_sequence == 0
            with session_scope(sf) as session:
                assert session.execute(select(RelationshipAssertionORM)).scalars().all() == []

            # 2. Durable UDP with trusted key_id -> tenant-private authority_resolver persists bound assertion.
            bound_proto = SignedUDPDatagramProtocol(
                pipeline_factory=lambda _s: IngestionAirlockPipeline(
                    entity_resolver=resolver,
                    quarantine_ledger=ledger,
                    tenant_id="tenant-alpha",
                ),
                session_provider=lambda: session_scope(sf),
                secrets_by_id={"desk_1": secret},
                authority_resolver=lambda kid: (
                    ResourceAuthorityScope.for_tenant(
                        tenant_id="tenant-alpha",
                        principal_id=f"packet:{kid}",
                        classification_source=f"listener:udp:{kid}",
                    )
                    if kid == "desk_1"
                    else None
                ),
                dry_run=False,
            )
            dgram_2 = build_signed_packet_datagram(
                key_id="desk_1",
                secret=secret,
                timestamp=now_ts,
                nonce="udp-durable-bound-1",
                data=packet_data,
            )
            bound_proto.datagram_received(dgram_2, ("127.0.0.1", 55002))
            outcome = bound_proto.processed_outcomes[-1]
            assert outcome.outcome == "proposed"
            assert outcome.assertion_id is not None
            with session_scope(sf) as session:
                binding = session.get(AssertionResourceAuthorityORM, outcome.assertion_id)
                assert binding is not None
                assert (binding.resource_class, binding.owner_tenant_id) == ("tenant_private", "tenant-alpha")
        finally:
            engine.dispose()
