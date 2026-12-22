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
        from src.data.resource_authority import bind_tenant_identity_authority
        from src.data.resource_authority_db_models import AssertionResourceAuthorityORM
        from src.data.sample_data import create_sample_database
        from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

        harness = T1CustodyHarness(tmp_path / "t1_udp")
        tenant_alpha = harness.register_tenant("tenant-alpha")
        db_path = tmp_path / "udp_listener.db"
        engine = create_engine_from_url(f"sqlite:///{db_path.as_posix()}")
        init_db(engine)
        sf = create_session_factory(engine)
        with session_scope(sf) as session:
            AssetGraphRepository(session).save_graph(create_sample_database())

        try:
            ledger = QuarantineLedger()
            secret = "test-" + "z" * 32
            unbound_secret = "test-" + "u" * 32
            p_desk, _ = harness.register_service(secret, ref="desk_1")
            harness.grant(tenant_alpha, p_desk, ref="g-desk-1")
            harness.publish_checkpoint()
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

            with bind_tenant_identity_authority(harness.config()):
                # 1. Durable UDP with unbound secret fails closed with zero DB and zero quarantine writes.
                unmapped_proto = SignedUDPDatagramProtocol(
                    pipeline_factory=lambda _s: IngestionAirlockPipeline(
                        entity_resolver=resolver,
                        quarantine_ledger=ledger,
                        tenant_id=tenant_alpha,
                    ),
                    session_provider=lambda: session_scope(sf),
                    secrets_by_id={"desk_1": unbound_secret},
                    dry_run=False,
                )
                dgram_1 = build_signed_packet_datagram(
                    key_id="desk_1",
                    secret=unbound_secret,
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

                # 2. Durable UDP with T1-bound service credential persists bound assertion.
                bound_proto = SignedUDPDatagramProtocol(
                    pipeline_factory=lambda _s: IngestionAirlockPipeline(
                        entity_resolver=resolver,
                        quarantine_ledger=ledger,
                        tenant_id=tenant_alpha,
                    ),
                    session_provider=lambda: session_scope(sf),
                    secrets_by_id={"desk_1": secret},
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
                    assert (binding.resource_class, binding.owner_tenant_id) == ("tenant_private", tenant_alpha)
        finally:
            harness.close()
            engine.dispose()

    @staticmethod
    @pytest.mark.asyncio
    async def test_durable_udp_and_tcp_reject_unauthenticated_replayed_malformed_and_unmapped_with_zero_durable_writes(
        tmp_path,
    ) -> None:
        """Durable UDP/TCP listeners never open sessions, build pipelines, or write quarantine on auth/mapping failures."""
        from sqlalchemy import select

        from src.data.database import create_engine_from_url, create_session_factory, init_db
        from src.data.relationship_assertion_db_models import RelationshipAssertionORM
        from src.data.repository import AssetGraphRepository, session_scope
        from src.data.resource_authority import (
            ResourceAuthorityScope,
            authorize_service_principal,
            bind_tenant_identity_authority,
            mint_tenant_authority_scope,
        )
        from src.data.resource_authority_db_models import AssertionResourceAuthorityORM
        from src.data.sample_data import create_sample_database
        from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

        harness = T1CustodyHarness(tmp_path / "t1_udp_tcp")
        tenant_alpha = harness.register_tenant("tenant-alpha")
        tenant_beta = harness.register_tenant("tenant-beta")
        db_path = tmp_path / "udp_tcp_zero_mutation.db"
        spool_path = tmp_path / "durable_quarantine.ndjson"
        engine = create_engine_from_url(f"sqlite:///{db_path.as_posix()}")
        init_db(engine)
        sf = create_session_factory(engine)
        with session_scope(sf) as session:
            AssetGraphRepository(session).save_graph(create_sample_database())

        try:
            durable_ledger = QuarantineLedger(spool_path=spool_path)
            secret = "test-" + "q" * 32
            beta_secret = "test-" + "b" * 32
            p_alpha, _ = harness.register_service(secret, ref="desk_alpha")
            p_beta, _ = harness.register_service(beta_secret, ref="desk_beta")
            harness.grant(tenant_alpha, p_alpha, ref="g-alpha")
            harness.grant(tenant_beta, p_beta, ref="g-beta")
            harness.publish_checkpoint()
            resolver = DeterministicEntityResolver(
                [
                    CanonicalEntity("AAPL_BOND_2030", "AAPL30", "Apple 2030 Senior Note", "Bond"),
                    CanonicalEntity("AAPL", "AAPL", "Apple Inc.", "Equity"),
                ]
            )
            counters = {"sessions": 0, "pipelines": 0}

            @contextmanager
            def _counted_session():
                counters["sessions"] += 1
                with session_scope(sf) as s:
                    yield s

            def _counted_pipeline(_session):
                counters["pipelines"] += 1
                return IngestionAirlockPipeline(
                    entity_resolver=resolver,
                    quarantine_ledger=durable_ledger,
                    tenant_id=tenant_alpha,
                )

            def _resolver(kid: str) -> ResourceAuthorityScope | None:
                if kid == "desk_alpha":
                    grant = authorize_service_principal(secret, expected_tenant_id=tenant_alpha)
                    return mint_tenant_authority_scope(
                        grant,
                        principal_id=f"packet:{kid}",
                        classification_source=f"listener:test:{kid}",
                    )
                if kid == "desk_beta":
                    grant = authorize_service_principal(beta_secret, expected_tenant_id=tenant_beta)
                    return mint_tenant_authority_scope(
                        grant,
                        principal_id=f"packet:{kid}",
                        classification_source=f"listener:test:{kid}",
                    )
                return None

            now_ts = int(time.time())
            packet_data = {
                "subject": "AAPL_BOND_2030",
                "object": "AAPL",
                "predicate": "bond_issuer",
                "effective_from": "2026-12-10T12:00:00Z",
            }
            secrets = {"desk_alpha": secret, "desk_unmapped": secret, "desk_beta": beta_secret}
            ctx_mgr = bind_tenant_identity_authority(harness.config())
            ctx_mgr.__enter__()

            # --- 1. Durable UDP negative cases ---
            udp = SignedUDPDatagramProtocol(
                pipeline_factory=_counted_pipeline,
                session_provider=_counted_session,
                secrets_by_id=secrets,
                authority_resolver=_resolver,
                dry_run=False,
            )
            valid_udp = build_signed_packet_datagram(
                key_id="desk_alpha",
                secret=secret,
                timestamp=now_ts,
                nonce="udp-neg-valid-1",
                data=packet_data,
            )
            forged_udp = valid_udp.replace(b"udp-neg-valid-1", b"udp-neg-forged-1")
            unmapped_udp = build_signed_packet_datagram(
                key_id="desk_unmapped",
                secret=secret,
                timestamp=now_ts,
                nonce="udp-neg-unmapped-1",
                data=packet_data,
            )

            for bad_pkt in (b"{not-json", b'{"only":"bad_keys"}', forged_udp, unmapped_udp):
                udp.datagram_received(bad_pkt, ("127.0.0.1", 55100))
                assert udp.processed_outcomes[-1].outcome == "quarantined"
                assert udp.processed_outcomes[-1].quarantine_receipt_id is None
            assert counters == {"sessions": 0, "pipelines": 0}
            assert durable_ledger.total_sequence == 0
            assert spool_path.read_text(encoding="utf-8") == ""

            # Valid mapped UDP succeeds (1 session, 1 pipeline, 1 persisted bound assertion)
            udp.datagram_received(valid_udp, ("127.0.0.1", 55101))
            assert udp.processed_outcomes[-1].outcome == "proposed"
            assert counters == {"sessions": 1, "pipelines": 1}

            # Replay of identical UDP datagram must NOT open session, build pipeline, or write durable quarantine
            udp.datagram_received(valid_udp, ("127.0.0.1", 55102))
            assert udp.processed_outcomes[-1].outcome == "quarantined"
            assert udp.processed_outcomes[-1].quarantine_reason == "packet_nonce_replayed"
            assert udp.processed_outcomes[-1].quarantine_receipt_id is None
            assert counters == {"sessions": 1, "pipelines": 1}
            assert durable_ledger.total_sequence == 0
            assert spool_path.read_text(encoding="utf-8") == ""

            # Tenant-mismatched mapped key fails closed without unhandled exception or durable mutation
            mismatch_udp = build_signed_packet_datagram(
                key_id="desk_beta",
                secret=beta_secret,
                timestamp=now_ts,
                nonce="udp-neg-mismatch-1",
                data=packet_data,
            )
            udp.datagram_received(mismatch_udp, ("127.0.0.1", 55103))
            assert udp.processed_outcomes[-1].outcome == "quarantined"
            assert udp.processed_outcomes[-1].quarantine_reason == "invalid_packet_source_authority"
            assert udp.processed_outcomes[-1].quarantine_receipt_id is None
            assert durable_ledger.total_sequence == 0

            # --- 2. Durable TCP negative + positive cases ---
            counters["sessions"] = 0
            counters["pipelines"] = 0
            tcp_server = SignedTCPPacketServer(
                host="127.0.0.1",
                port=0,
                pipeline_factory=_counted_pipeline,
                session_provider=_counted_session,
                secrets_by_id=secrets,
                authority_resolver=_resolver,
                allow_plaintext_loopback=True,
                config=PacketListenerConfig(framing_mode="length_prefixed"),
                dry_run=False,
            )
            host, port = await tcp_server.start()
            try:
                reader, writer = await asyncio.open_connection(host, port)

                async def _send_and_recv(raw_frame: bytes) -> dict[str, object]:
                    writer.write(struct.pack(">I", len(raw_frame)) + raw_frame)
                    await writer.drain()
                    hdr = await reader.readexactly(4)
                    (length,) = struct.unpack(">I", hdr)
                    return json.loads((await reader.readexactly(length)).decode("utf-8"))

                valid_tcp = build_signed_packet_datagram(
                    key_id="desk_alpha",
                    secret=secret,
                    timestamp=now_ts,
                    nonce="tcp-neg-valid-1",
                    data={**packet_data, "proposition": "Durable TCP mapped positive"},
                )
                forged_tcp = valid_tcp.replace(b"tcp-neg-valid-1", b"tcp-neg-forged-1")
                unmapped_tcp = build_signed_packet_datagram(
                    key_id="desk_unmapped",
                    secret=secret,
                    timestamp=now_ts,
                    nonce="tcp-neg-unmapped-1",
                    data=packet_data,
                )

                for bad_frame in (b"{broken", b'{"kid":"x"}', forged_tcp, unmapped_tcp):
                    ack = await _send_and_recv(bad_frame)
                    assert ack["outcome"] == "quarantined"
                    assert ack["quarantine_receipt_id"] is None
                assert counters == {"sessions": 0, "pipelines": 0}
                assert durable_ledger.total_sequence == 0
                assert spool_path.read_text(encoding="utf-8") == ""

                # Valid mapped TCP frame persists cleanly
                ok_ack = await _send_and_recv(valid_tcp)
                assert ok_ack["outcome"] == "proposed"
                assert counters == {"sessions": 1, "pipelines": 1}

                # Replay on TCP must NOT open session, build pipeline, or write durable quarantine
                replay_ack = await _send_and_recv(valid_tcp)
                assert replay_ack["outcome"] == "quarantined"
                assert replay_ack["quarantine_reason"] == "packet_nonce_replayed"
                assert replay_ack["quarantine_receipt_id"] is None
                assert counters == {"sessions": 1, "pipelines": 1}
                assert durable_ledger.total_sequence == 0
                assert spool_path.read_text(encoding="utf-8") == ""

                # Verify exact durable DB state: only the 2 valid mapped assertions exist, both bound to tenant-alpha.
                with session_scope(sf) as session:
                    assertions = session.execute(select(RelationshipAssertionORM)).scalars().all()
                    bindings = session.execute(select(AssertionResourceAuthorityORM)).scalars().all()
                    assert len(assertions) == 2
                    assert len(bindings) == 2
                    assert all(
                        b.resource_class == "tenant_private" and b.owner_tenant_id == tenant_alpha for b in bindings
                    )

                writer.close()
                await writer.wait_closed()
            finally:
                await tcp_server.stop()
        finally:
            ctx_mgr.__exit__(None, None, None)
            harness.close()
            engine.dispose()


@pytest.mark.parametrize("transport", ["tcp", "udp"])
@pytest.mark.parametrize("failure", ["provider", "enter"])
def test_session_failure_allows_same_packet_retry(transport, failure):
    """TCP and UDP release only the pre-ingestion reservation and exclude parallel duplicates."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    acquired = Event()
    resume = Event()
    calls = 0
    secret = "test-" + "x" * 32
    frame = build_signed_packet_datagram(
        key_id="desk_1",
        secret=secret,
        timestamp=int(time.time()),
        nonce="recoverable-nonce-001",
        data={
            "subj": "AAPL_BND_2030",
            "issr": "Apple Incorporated",
            "pred": "bond_issuer",
            "as_of": "2026-12-09T12:00:00Z",
        },
    )

    @contextmanager
    def session(*, fail_entry=False):
        if fail_entry:
            raise RuntimeError("session entry failed")
        yield None

    def provider():
        nonlocal calls
        calls += 1
        if calls == 1:
            acquired.set()
            assert resume.wait(5)
            if failure == "provider":
                raise RuntimeError("session acquisition failed")
            return session(fail_entry=True)
        return session()

    options = dict(
        pipeline_factory=lambda _session: _make_dry_pipeline(QuarantineLedger()),
        session_provider=provider,
        secrets_by_id={"desk_1": secret},
        dry_run=True,
    )
    if transport == "tcp":
        listener = SignedTCPPacketServer(host="127.0.0.1", port=0, allow_plaintext_loopback=True, **options)

        def deliver(packet):
            return listener._process_frame_sync(packet)  # pylint: disable=protected-access

    else:
        listener = SignedUDPDatagramProtocol(**options)

        def deliver(packet):
            listener.datagram_received(packet, ("127.0.0.1", 55000))
            return listener.processed_outcomes[-1].to_dict()

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(deliver, frame)
        try:
            assert acquired.wait(5)
            assert deliver(frame)["quarantine_reason"] == "packet_nonce_replayed"
            assert calls == 1
        finally:
            resume.set()
        assert first.result(timeout=5)["quarantine_reason"] == "packet_session_unavailable"
    assert deliver(frame)["outcome"] == "dry_run_valid"
    assert deliver(frame)["quarantine_reason"] == "packet_nonce_replayed"
    expired = build_signed_packet_datagram(
        key_id="desk_1",
        secret=secret,
        timestamp=int(time.time()) - 1000,
        nonce="expired-session-nonce",
        data={},
    )
    assert deliver(expired)["quarantine_reason"] == "packet_timestamp_outside_replay_window"
    assert calls == 2


def test_udp_retains_nonce_after_ambiguous_ingestion_result():
    """A failure after entering ingestion must not reopen the replay window."""
    from unittest.mock import Mock

    pipeline = Mock(spec=IngestionAirlockPipeline)
    pipeline.ingest_structured_record.side_effect = RuntimeError("ingestion result unknown")
    secret = "test-" + "x" * 32
    listener = SignedUDPDatagramProtocol(
        pipeline_factory=lambda _session: pipeline,
        session_provider=_null_session,
        secrets_by_id={"desk_1": secret},
        dry_run=True,
    )
    frame = build_signed_packet_datagram(
        key_id="desk_1",
        secret=secret,
        timestamp=int(time.time()),
        nonce="ambiguous-result-nonce",
        data={},
    )
    with pytest.raises(RuntimeError, match="ingestion result unknown"):
        listener.datagram_received(frame, ("127.0.0.1", 55000))
    listener.datagram_received(frame, ("127.0.0.1", 55000))
    assert listener.processed_outcomes[-1].quarantine_reason == "packet_nonce_replayed"
    pipeline.ingest_structured_record.assert_called_once()
