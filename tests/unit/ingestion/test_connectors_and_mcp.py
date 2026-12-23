# ruff: noqa: S101, S105, S106
"""Unit tests for outbound REST API & MCP pull connectors, FastMCP server tools, and operator CLI."""

from __future__ import annotations

import json
import socket
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_server import _build_mcp_app, graph
from scripts.ingest_grac_data import main as cli_main
from src.data.ingestion_resilience import FreshnessSLA, RetryPolicy
from src.ingestion.connectors.api_connector import (
    FetchedHTTPPayload,
    ResilientGRACAPIConnector,
    _default_requests_transport,
)
from src.ingestion.connectors.mcp_connector import (
    GRACMCPPullConnector,
    build_sanitized_stdio_env,
    validate_allowlisted_stdio_command,
)
from src.ingestion.entity_resolver import CanonicalEntity, DeterministicEntityResolver
from src.ingestion.pipeline import IngestionAirlockPipeline, build_proposer_authority_context
from src.ingestion.quarantine import QuarantineLedger
from src.ingestion.security import PacketFramingError, SSRFBlockedError, compute_raw_sha256
from src.models.financial_models import AssetClass, Bond, Equity


def _make_pipeline() -> IngestionAirlockPipeline:
    resolver = DeterministicEntityResolver(
        [
            CanonicalEntity("AAPL_BOND_2030", "AAPL30", "Apple 2030 Senior Note", "Bond"),
            CanonicalEntity("AAPL", "AAPL", "Apple Inc.", "Equity"),
        ]
    )
    return IngestionAirlockPipeline(entity_resolver=resolver, quarantine_ledger=QuarantineLedger())


def _public_dns(_host: str, port: int, **_kw):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


@pytest.mark.unit
class TestOutboundAPIConnector:
    """Verify SSRF enforcement, transient retry recovery, and messy feed ingestion on API pulls."""

    @staticmethod
    def test_cli_rejects_entity_file_outside_allowed_root(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        root = tmp_path / "allowed"
        root.mkdir()
        source = root / "feed.json"
        source.write_text("[]", encoding="utf-8")
        outside = tmp_path / "outside.json"
        outside.write_text("[]", encoding="utf-8")
        assert (
            cli_main(["--file", str(source), "--allowed-root", str(root), "--entities-json", str(outside), "--dry-run"])
            == 2
        )
        assert json.loads(capsys.readouterr().err)["error"] == "batch_file_escapes_allowed_root"

    @staticmethod
    def test_configured_freshness_quarantines_missing_stale_and_future_observations() -> None:
        now = datetime.now(timezone.utc)
        base = {
            "subject": "AAPL_BOND_2030",
            "object": "AAPL",
            "predicate": "bond_issuer",
            "effective_from": "2026-12-09T00:00:00Z",
        }
        records = [
            base,
            {**base, "observed_at": (now - timedelta(hours=1)).isoformat()},
            {**base, "observed_at": (now + timedelta(hours=1)).isoformat()},
            {**base, "observed_at": now.isoformat()},
        ]
        raw = json.dumps(records).encode()
        connector = ResilientGRACAPIConnector(
            provider_name="partner_feed",
            allowed_hosts=frozenset({"partner.example.com"}),
            pipeline=_make_pipeline(),
            freshness_sla=FreshnessSLA(max_staleness_seconds=60),
            transport_fn=lambda *_: FetchedHTTPPayload(raw, "application/json", 200),
            dns_resolver=_public_dns,
        )
        report = connector.pull_and_ingest(
            "https://partner.example.com/feed",
            proposer_ctx=build_proposer_authority_context("connector:partner"),
            session=None,
            dry_run=True,
        )
        assert [item.quarantine_reason for item in report.items] == [
            "missing_observed_at_for_freshness",
            "stale_observation",
            "future_observation",
            None,
        ]
        assert report.dry_run_valid_count == 1

    @staticmethod
    def test_cli_dry_run_resolves_from_requested_database(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        from sqlalchemy.orm import Session

        from src.data.database import create_engine_from_url, init_db
        from src.data.db_models import AssetORM

        url = f"sqlite:///{tmp_path / 'assets.db'}"
        engine = create_engine_from_url(url)
        init_db(engine)
        with Session(engine) as session:
            session.add_all(
                [
                    AssetORM(
                        id="CUSTOM_BOND",
                        symbol="CBOND",
                        name="Custom bond",
                        asset_class="Bond",
                        sector="Test",
                        price=100,
                        currency="USD",
                    ),
                    AssetORM(
                        id="CUSTOM_ISSUER",
                        symbol="CISSUER",
                        name="Custom issuer",
                        asset_class="Equity",
                        sector="Test",
                        price=100,
                        currency="USD",
                    ),
                ]
            )
            session.commit()
        engine.dispose()
        packet = tmp_path / "feed.json"
        packet.write_text(
            json.dumps(
                [
                    {
                        "subject": "CUSTOM_BOND",
                        "object": "CUSTOM_ISSUER",
                        "predicate": "bond_issuer",
                        "effective_from": "2026-12-09T00:00:00Z",
                    }
                ]
            ),
            encoding="utf-8",
        )
        assert (
            cli_main(["--file", str(packet), "--allowed-root", str(tmp_path), "--database-url", url, "--dry-run"]) == 0
        )
        assert json.loads(capsys.readouterr().out)["dry_run_valid_count"] == 1

    @staticmethod
    def test_batch_and_multiline_csv_hash_received_record_bytes() -> None:
        pipeline = _make_pipeline()
        context = build_proposer_authority_context("connector:partner")
        item = b'{ "subject" : "AAPL_BOND_2030", "object":"AAPL", "predicate":"bond_issuer", "effective_from":"2026-12-09T00:00:00Z" }'
        json_report = pipeline.ingest_raw_json_batch(
            b'{"source_ref":"batch", "records": [ ' + item + b" ]}",
            source_id="partner_feed",
            transport="api_pull",
            proposer_ctx=context,
            session=None,
            dry_run=True,
        )
        assert json_report.items[0].raw_packet_sha256 == compute_raw_sha256(item)

        row = b'AAPL_BOND_2030,AAPL,bond_issuer,2026-12-09T00:00:00Z,"issuer\r\nrecord"\r\n'
        csv_report = pipeline.ingest_csv_bytes(
            b"subject,object,predicate,effective_from,proposition\r\n" + row,
            source_id="partner_feed",
            transport="csv",
            proposer_ctx=context,
            session=None,
            dry_run=True,
        )
        assert csv_report.items[0].raw_packet_sha256 == compute_raw_sha256(row)

    @staticmethod
    def test_oversized_csv_field_is_quarantined() -> None:
        report = _make_pipeline().ingest_csv_bytes(
            b"subject\n" + b"x" * 140_000,
            source_id="partner_feed",
            transport="csv",
            proposer_ctx=build_proposer_authority_context("connector:partner"),
            session=None,
            dry_run=True,
        )
        assert report.items[0].quarantine_reason == "malformed_csv"

    @staticmethod
    def test_normalized_credentials_are_quarantined_before_persistence() -> None:
        outcome = _make_pipeline().ingest_structured_record(
            {
                "subject": "AAPL_BOND_2030",
                "object": "AAPL",
                "predicate": "bond_issuer",
                "effective_from": "2026-12-09T00:00:00Z",
                "proposition": "AKIA\u200b" + "A" * 16,
            },
            source_id="partner_feed",
            transport="api_pull",
            proposer_ctx=build_proposer_authority_context("connector:partner"),
            session=None,
            dry_run=True,
        )
        assert outcome.outcome == "quarantined"
        assert outcome.quarantine_reason == "suspected_secret_in_payload"

    @staticmethod
    def test_pinned_transport_handles_real_response_and_refuses_redirect() -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302 if self.path == "/redirect" else 200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            assert _default_requests_transport(url + "/feed", {}, (2, 2), 100).raw_bytes == b"{}"
            with pytest.raises(SSRFBlockedError, match="outbound_redirect_forbidden"):
                _default_requests_transport(url + "/redirect", {}, (2, 2), 100)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    @staticmethod
    def test_dns_rebinding_to_private_address_is_blocked_before_connect(monkeypatch: pytest.MonkeyPatch) -> None:
        def private_dns(_host, port, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        def forbidden_pool(*_args, **_kwargs):
            raise AssertionError("private destination must never be connected")

        monkeypatch.setattr("src.ingestion.connectors.api_connector.socket.getaddrinfo", private_dns)
        monkeypatch.setattr("src.ingestion.connectors.api_connector.urllib3.HTTPSConnectionPool", forbidden_pool)
        connector = ResilientGRACAPIConnector(
            provider_name="partner_feed",
            allowed_hosts=frozenset({"partner.example.com"}),
            pipeline=_make_pipeline(),
            dns_resolver=_public_dns,
        )
        with pytest.raises(SSRFBlockedError, match="outbound_private_or_reserved_ip_blocked"):
            connector.pull_and_ingest(
                "https://partner.example.com/feed",
                proposer_ctx=build_proposer_authority_context("connector:partner"),
                session=None,
                dry_run=True,
            )

    @staticmethod
    def test_transport_pins_vetted_address_and_preserves_tls_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
        observed: dict = {}

        class FakeResponse:
            status = 200
            headers = {"Content-Type": "application/json"}

            def stream(self, **_kwargs):
                return iter([b"{}"])

            def close(self):
                pass

        class FakePool:
            def __init__(self, address, **kwargs):
                observed["address"] = address
                observed["tls"] = kwargs

            def urlopen(self, method, target, **kwargs):
                observed["request"] = (method, target, kwargs)
                return FakeResponse()

            def close(self):
                pass

        monkeypatch.setattr("src.ingestion.connectors.api_connector.socket.getaddrinfo", _public_dns)
        monkeypatch.setattr("src.ingestion.connectors.api_connector.urllib3.HTTPSConnectionPool", FakePool)
        result = _default_requests_transport(
            "https://partner.example.com/feed?q=1", {"host": "attacker.invalid"}, (1.0, 2.0), 100
        )
        assert result.raw_bytes == b"{}"
        assert observed["address"] == "93.184.216.34"
        assert observed["tls"]["assert_hostname"] == "partner.example.com"
        assert observed["tls"]["server_hostname"] == "partner.example.com"
        assert observed["tls"]["cert_reqs"] == "CERT_REQUIRED"
        assert observed["request"][1] == "/feed?q=1"
        assert observed["request"][2]["headers"]["Host"] == "partner.example.com"
        assert observed["request"][2]["redirect"] is False

    @staticmethod
    def test_json_content_type_with_ndjson_is_processed_as_multiple_records() -> None:
        raw = (
            b'{"subject":"AAPL_BOND_2030","object":"AAPL","predicate":"bond_issuer","effective_from":"2026-12-09T00:00:00Z"}\n'
            b'{"subject":"unknown","object":"AAPL","predicate":"bond_issuer","effective_from":"2026-12-09T00:00:00Z"}\n'
        )
        connector = ResilientGRACAPIConnector(
            provider_name="partner_feed",
            allowed_hosts=frozenset({"partner.example.com"}),
            pipeline=_make_pipeline(),
            transport_fn=lambda *_: FetchedHTTPPayload(raw, "application/json", 200),
            dns_resolver=_public_dns,
        )
        report = connector.pull_and_ingest(
            "https://partner.example.com/feed",
            proposer_ctx=build_proposer_authority_context("connector:partner"),
            session=None,
            dry_run=True,
        )
        assert report.total_count == 2
        assert report.dry_run_valid_count == 1
        assert report.quarantined_count == 1

    @staticmethod
    def test_malformed_first_ndjson_line_does_not_hide_following_record() -> None:
        raw = (
            b"{broken}\n"
            b'{"subject":"AAPL_BOND_2030","object":"AAPL","predicate":"bond_issuer",'
            b'"effective_from":"2026-12-09T00:00:00Z"}\n'
        )
        connector = ResilientGRACAPIConnector(
            provider_name="partner_feed",
            allowed_hosts=frozenset({"partner.example.com"}),
            pipeline=_make_pipeline(),
            transport_fn=lambda *_: FetchedHTTPPayload(raw, "application/json", 200),
            dns_resolver=_public_dns,
        )
        report = connector.pull_and_ingest(
            "https://partner.example.com/feed",
            proposer_ctx=build_proposer_authority_context("connector:partner"),
            session=None,
            dry_run=True,
        )
        assert report.total_count == 2
        assert report.dry_run_valid_count == 1
        assert report.quarantined_count == 1

    @staticmethod
    def test_single_record_with_records_string_is_not_treated_as_batch() -> None:
        raw = json.dumps(
            {
                "subject": "AAPL_BOND_2030",
                "object": "AAPL",
                "predicate": "bond_issuer",
                "effective_from": "2026-12-09T00:00:00Z",
                "proposition": "records",
            }
        ).encode()
        connector = ResilientGRACAPIConnector(
            provider_name="partner_feed",
            allowed_hosts=frozenset({"partner.example.com"}),
            pipeline=_make_pipeline(),
            transport_fn=lambda *_: FetchedHTTPPayload(raw, "application/json", 200),
            dns_resolver=_public_dns,
        )
        report = connector.pull_and_ingest(
            "https://partner.example.com/feed",
            proposer_ctx=build_proposer_authority_context("connector:partner"),
            session=None,
            dry_run=True,
        )
        assert report.dry_run_valid_count == 1

    @staticmethod
    def test_duplicate_csv_headers_are_quarantined() -> None:
        report = _make_pipeline().ingest_csv_bytes(
            b"subject,subject,object,predicate\nAAPL_BOND_2030,other,AAPL,bond_issuer\n",
            source_id="partner_feed",
            transport="csv",
            proposer_ctx=build_proposer_authority_context("connector:partner"),
            session=None,
            dry_run=True,
        )
        assert report.quarantined_count == 1
        assert report.items[0].quarantine_reason == "duplicate_csv_headers"

    @staticmethod
    def test_retries_transient_failure_then_ingests_messy_feed() -> None:
        attempts = {"count": 0}

        def flaky_transport(url: str, _headers, _timeout, _max_bytes) -> FetchedHTTPPayload:
            assert url == "https://partner.example.com/bonds.ndjson"
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise ConnectionError("transient reset")
            ndjson_body = (
                b'{"subj":"AAPL_BND_2030","issr":"Apple Inc.","pred":"bond_issuer","as_of":"2026-12-09T00:00:00Z"}\n'
                b'{"subj":"UNKNOWN_XYZ","issr":"AAPL","pred":"bond_issuer","as_of":"2026-12-09T00:00:00Z"}\n'
            )
            return FetchedHTTPPayload(raw_bytes=ndjson_body, content_type="application/x-ndjson", status_code=200)

        connector = ResilientGRACAPIConnector(
            provider_name="partner_feed",
            allowed_hosts=frozenset({"partner.example.com"}),
            pipeline=_make_pipeline(),
            retry_policy=RetryPolicy(max_attempts=2, initial_delay_seconds=0.0, max_delay_seconds=0.0),
            transport_fn=flaky_transport,
            dns_resolver=_public_dns,
        )
        report = connector.pull_and_ingest(
            "https://partner.example.com/bonds.ndjson",
            proposer_ctx=build_proposer_authority_context("connector:partner"),
            session=None,
            dry_run=True,
        )
        assert attempts["count"] == 2
        assert report.total_count == 2
        assert report.dry_run_valid_count == 1
        assert report.quarantined_count == 1

    @staticmethod
    def test_blocks_unlisted_host_without_calling_network() -> None:
        called = {"network": False}

        def forbidden_transport(*_args):
            called["network"] = True
            raise AssertionError("network must not be called")

        connector = ResilientGRACAPIConnector(
            provider_name="partner_feed",
            allowed_hosts=frozenset({"partner.example.com"}),
            pipeline=_make_pipeline(),
            transport_fn=forbidden_transport,
            dns_resolver=_public_dns,
        )
        with pytest.raises(SSRFBlockedError):
            connector.pull_and_ingest(
                "https://attacker.example.org/steal",
                proposer_ctx=build_proposer_authority_context("connector:partner"),
                session=None,
                dry_run=True,
            )
        assert called["network"] is False


@pytest.mark.unit
class TestMCPConnectorsAndFastMCPTools:
    """Verify sanitized MCP stdio env, outbound MCP session pull, and inbound FastMCP tools."""

    @staticmethod
    @pytest.mark.asyncio
    async def test_pretty_json_object_is_one_mcp_packet() -> None:
        class FakeSession:
            async def read_resource(self, _uri: str):
                payload = {
                    "subject": "AAPL_BOND_2030",
                    "object": "AAPL",
                    "predicate": "bond_issuer",
                    "effective_from": "2026-12-09T00:00:00Z",
                }
                return SimpleNamespace(contents=[SimpleNamespace(text=json.dumps(payload, indent=2))])

        connector = GRACMCPPullConnector(source_id="ext_mcp", pipeline=_make_pipeline())
        report = await connector.pull_resource_and_ingest(
            FakeSession(),
            "bonds://feed/latest",
            proposer_ctx=build_proposer_authority_context("mcp_pull:ext"),
            db_session=None,
            dry_run=True,
        )
        assert report.total_count == 1
        assert report.dry_run_valid_count == 1

    @staticmethod
    def test_stdio_env_sanitizer_strips_host_secrets_and_command_allowlist() -> None:
        dirty_env = {
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "SECRET_KEY": "top-secret-jwt-key",
            "DATABASE_URL": "postgresql://user:pass@db/prod",
            "POSTGRES_URL": "postgresql://user:pass@db/prod",
            "GITHUB_TOKEN": "ghp_secret",
            "CUSTOM_API_KEY": "12345",
        }
        clean_env = build_sanitized_stdio_env(dirty_env)
        assert set(clean_env.keys()) == {"PATH", "LANG"}

        assert (
            validate_allowlisted_stdio_command(
                "/usr/bin/mcp-bonds", allowed_executables=frozenset({"/usr/bin/mcp-bonds"})
            )
            == "/usr/bin/mcp-bonds"
        )
        with pytest.raises(PacketFramingError):
            validate_allowlisted_stdio_command("/tmp/mcp-bonds", allowed_executables=frozenset({"mcp-bonds"}))
        with pytest.raises(PacketFramingError):
            validate_allowlisted_stdio_command("mcp-bonds; rm -rf /", allowed_executables=frozenset({"mcp-bonds"}))

    @staticmethod
    @pytest.mark.asyncio
    async def test_outbound_mcp_pull_connector_ingests_tool_and_resource_outputs() -> None:
        class FakeMCPSession:
            async def read_resource(self, uri: str):
                assert uri == "bonds://feed/latest"
                return SimpleNamespace(
                    contents=[
                        SimpleNamespace(
                            text='[{"subj":"AAPL_BOND_2030","issr":"Apple Inc","pred":"bond_issuer","as_of":"2026-12-09T00:00:00Z"}]'
                        )
                    ]
                )

            async def call_tool(self, name: str, arguments: dict):
                assert name == "fetch_issuer_claims"
                assert arguments == {"sector": "Technology"}
                return SimpleNamespace(
                    content=[
                        SimpleNamespace(
                            text='{"subject":"AAPL_BND_2030","object":"AAPL","predicate":"bond_issuer","effective_from":"03/04/2026"}'
                        )
                    ]
                )

        connector = GRACMCPPullConnector(source_id="ext_mcp", pipeline=_make_pipeline())
        ctx = build_proposer_authority_context("mcp_pull:ext")
        fake_session = FakeMCPSession()

        res_report = await connector.pull_resource_and_ingest(
            fake_session,
            "bonds://feed/latest",
            proposer_ctx=ctx,
            db_session=None,
            dry_run=True,
        )
        assert res_report.dry_run_valid_count == 1

        tool_report = await connector.call_tool_and_ingest(
            fake_session,
            "fetch_issuer_claims",
            {"sector": "Technology"},
            proposer_ctx=ctx,
            db_session=None,
            dry_run=True,
        )
        assert tool_report.quarantined_count == 1
        assert tool_report.items[0].quarantine_reason == "ambiguous_datetime_format"

    @staticmethod
    @pytest.mark.asyncio
    async def test_fastmcp_server_ingest_and_quarantine_tools() -> None:
        original_assets = dict(graph._graph.assets)
        try:
            graph._graph.assets.clear()
            graph._graph.assets["AAPL"] = Equity(
                id="AAPL",
                symbol="AAPL",
                name="Apple Inc.",
                asset_class=AssetClass.EQUITY,
                sector="Technology",
                price=180.0,
            )
            graph._graph.assets["AAPL_BOND_2030"] = Bond(
                id="AAPL_BOND_2030",
                symbol="AAPL30",
                name="Apple 2030 Bond",
                asset_class=AssetClass.FIXED_INCOME,
                sector="Technology",
                price=99.5,
                yield_to_maturity=4.5,
                coupon_rate=4.0,
                maturity_date="2030-05-01",
                credit_rating="AA+",
                issuer_id="AAPL",
            )
            mcp_app = _build_mcp_app()

            # Missing auth_token when dry_run=False must fail closed
            unauth_res = await mcp_app.call_tool(
                "ingest_grac_assertions",
                {"records_json": '{"subject":"AAPL_BOND_2030","object":"AAPL"}', "dry_run": False},
            )
            unauth_text = unauth_res[0][0].text if isinstance(unauth_res, tuple) else unauth_res[0].text
            assert json.loads(unauth_text)["error"] == "authentication_required"

            # Dry-run fuzzy ingestion via FastMCP tool
            batch_payload = json.dumps(
                [
                    {
                        "subj": "AAPL_BND_2030",
                        "issr": "Apple Incorporated",
                        "pred": "bond_issuer",
                        "as_of": "2026-12-09T00:00:00Z",
                    },
                    {"subj": "BAD_UNKNOWN", "issr": "AAPL", "pred": "bond_issuer", "as_of": "2026-12-09T00:00:00Z"},
                ]
            )
            dry_res = await mcp_app.call_tool(
                "ingest_grac_assertions",
                {"records_json": batch_payload, "source_id": "mcp_test", "dry_run": True},
            )
            dry_text = dry_res[0][0].text if isinstance(dry_res, tuple) else dry_res[0].text
            parsed_report = json.loads(dry_text)
            assert parsed_report["dry_run_valid_count"] == 1
            assert parsed_report["quarantined_count"] == 1

            # Unauthenticated quarantine summary call must fail closed
            q_res = await mcp_app.call_tool("get_grac_quarantine_summary", {"limit": 5})
            q_text = q_res[0][0].text if isinstance(q_res, tuple) else q_res[0].text
            q_data = json.loads(q_text)
            assert q_data["error"] == "authentication_required"
        finally:
            graph._graph.assets.clear()
            graph._graph.assets.update(original_assets)


@pytest.mark.unit
class TestOperatorCLI:
    """Verify CLI CSV/NDJSON dry-run, path traversal blocking, and quarantine spool verification."""

    @staticmethod
    def test_cli_csv_dry_run_and_quarantine_verification(
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from src.data.database import create_engine_from_url, create_session_factory, init_db
        from src.data.repository import AssetGraphRepository, session_scope
        from src.data.sample_data import create_sample_database

        drops = tmp_path / "drops"
        drops.mkdir()
        spool = tmp_path / "quarantine.ndjson"
        csv_file = drops / "messy_feed.csv"
        csv_file.write_text(
            "Subjekt,Issr,Pred,Efective_From\n"
            "AAPL_BND_2030,Apple Incorporated,bond_issuer,2026-12-09T00:00:00Z\n"
            "AAPL_BOND_2030,AAPL,bond_issuer,04/05/2026\n",
            encoding="utf-8",
        )

        # Incompatible --dry-run + --quarantine-spool must fail closed without creating any spool file.
        with pytest.raises(SystemExit) as dry_spool_exc:
            cli_main(
                [
                    "--file",
                    str(csv_file),
                    "--allowed-root",
                    str(drops),
                    "--quarantine-spool",
                    str(spool),
                    "--dry-run",
                ]
            )
        assert dry_spool_exc.value.code == 2
        assert not spool.exists()
        capsys.readouterr()

        # Pure --dry-run executes cleanly with zero persistent spool or DB writes.
        rc = cli_main(
            [
                "--file",
                str(csv_file),
                "--allowed-root",
                str(drops),
                "--dry-run",
            ]
        )
        assert rc == 0
        assert not spool.exists()
        out = json.loads(capsys.readouterr().out)
        assert out["dry_run_valid_count"] == 1
        assert out["quarantined_count"] == 1
        assert out["items"][0]["subject_id"] == "AAPL_BOND_2030"
        assert out["items"][0]["object_id"] == "AAPL"
        assert out["items"][1]["quarantine_reason"] == "ambiguous_datetime_format"

        # Durable CLI ingestion requires explicit --tenant-id bound in TENANT_USER_BINDINGS.
        db_path = tmp_path / "cli_graph.db"
        db_url = f"sqlite:///{db_path.as_posix()}"
        engine = create_engine_from_url(db_url)
        try:
            init_db(engine)
            with session_scope(create_session_factory(engine)) as session:
                AssetGraphRepository(session).save_graph(create_sample_database())
        finally:
            engine.dispose()

        with pytest.raises(SystemExit) as missing_tenant_exc:
            cli_main(
                [
                    "--file",
                    str(csv_file),
                    "--allowed-root",
                    str(drops),
                    "--database-url",
                    db_url,
                    "--proposer",
                    "cli_alpha",
                ]
            )
        assert missing_tenant_exc.value.code == 2
        capsys.readouterr()

        from api import auth as api_auth
        from api.models import UserInDB
        from src.data.resource_authority import bind_tenant_identity_authority
        from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

        harness = T1CustodyHarness(tmp_path / "t1_cli_csv")
        tenant_alpha = harness.register_tenant("tenant-alpha")
        tenant_beta = harness.register_tenant("tenant-beta")
        _, p_cli = harness.register_human("cli_alpha")
        harness.grant(tenant_alpha, p_cli, ref="g-cli-alpha")
        harness.publish_checkpoint()
        monkeypatch.setattr(
            api_auth,
            "get_user",
            lambda username: (
                UserInDB(username=username, hashed_password="h", disabled=False) if username == "cli_alpha" else None
            ),
        )
        monkeypatch.setenv(
            "CLI_ALPHA_TOKEN", api_auth.create_access_token({"sub": "cli_alpha", "tenant_id": tenant_alpha})
        )
        try:
            with bind_tenant_identity_authority(harness.config()):
                mismatched_rc = cli_main(
                    [
                        "--file",
                        str(csv_file),
                        "--allowed-root",
                        str(drops),
                        "--database-url",
                        db_url,
                        "--proposer",
                        "cli_alpha",
                        "--tenant-id",
                        tenant_beta,
                        "--auth-token-env",
                        "CLI_ALPHA_TOKEN",
                        "--quarantine-spool",
                        str(spool),
                    ]
                )
                assert mismatched_rc == 2
                assert not spool.exists()
                capsys.readouterr()

                durable_rc = cli_main(
                    [
                        "--file",
                        str(csv_file),
                        "--allowed-root",
                        str(drops),
                        "--database-url",
                        db_url,
                        "--proposer",
                        "cli_alpha",
                        "--tenant-id",
                        tenant_alpha,
                        "--auth-token-env",
                        "CLI_ALPHA_TOKEN",
                        "--quarantine-spool",
                        str(spool),
                    ]
                )
                assert durable_rc == 0
                durable_out = json.loads(capsys.readouterr().out)
                assert durable_out["proposed_count"] == 1
                assert durable_out["quarantined_count"] == 1
        finally:
            harness.close()

        verify_rc = cli_main(["--verify-quarantine", str(spool)])
        assert verify_rc == 0
        verify_out = json.loads(capsys.readouterr().out)
        assert verify_out == {"chain_valid": True, "verification_error": None, "verified_receipt_count": 1}

        # Escape attempt outside --allowed-root must exit with code 2
        outside = tmp_path / "outside.csv"
        outside.write_text("subject,object\nA,B\n", encoding="utf-8")
        escape_rc = cli_main(["--file", str(outside), "--allowed-root", str(drops), "--dry-run"])
        assert escape_rc == 2

        # Missing quarantine spool file must fail closed with exit code 2
        missing_rc = cli_main(["--verify-quarantine", str(tmp_path / "does_not_exist.ndjson")])
        assert missing_rc == 2
        capsys.readouterr()

    @staticmethod
    @pytest.mark.asyncio
    async def test_connectors_and_mcp_enforce_authority_scope_and_tenant_quarantine(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Connectors require verified tenant-private scopes for durable writes; MCP scopes ingestion & quarantine."""
        from types import SimpleNamespace

        from sqlalchemy import select

        from api.auth import UserRepository, create_access_token, get_password_hash
        from api.routers import assertions as assertions_router
        from api.routers import ingestion as ingestion_router
        from src.config.settings import get_settings
        from src.data.database import create_engine_from_url, create_session_factory, init_db
        from src.data.repository import AssetGraphRepository, session_scope
        from src.data.resource_authority import (
            ResourceAccessDeniedError,
            authorize_service_principal,
            bind_tenant_identity_authority,
            mint_tenant_authority_scope,
        )
        from src.data.resource_authority_db_models import AssertionResourceAuthorityORM
        from src.data.sample_data import create_sample_database
        from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

        harness = T1CustodyHarness(tmp_path / "t1_conn_mcp")
        tenant_alpha = harness.register_tenant("tenant-alpha")
        tenant_beta = harness.register_tenant("tenant-beta")
        api_secret = "api-bot-secret-" + "a" * 32
        p_api_bot, _ = harness.register_service(api_secret, ref="api_bot")
        _, p_mcp_proposer = harness.register_human("mcp_proposer")
        _, p_mcp_operator = harness.register_human("mcp_operator")
        harness.grant(tenant_alpha, p_api_bot, ref="g-api-bot")
        harness.grant(tenant_alpha, p_mcp_proposer, ref="g-mcp-proposer")
        harness.grant(tenant_alpha, p_mcp_operator, ref="g-mcp-operator")
        harness.publish_checkpoint()

        db_path = tmp_path / "connector_mcp.db"
        db_url = f"sqlite:///{db_path.as_posix()}"
        engine = create_engine_from_url(db_url)
        init_db(engine)
        sf = create_session_factory(engine)
        with session_scope(sf) as session:
            AssetGraphRepository(session).save_graph(create_sample_database())

        try:
            resolver = DeterministicEntityResolver.from_fardb_assets(create_sample_database().assets.values())
            pipeline = IngestionAirlockPipeline(entity_resolver=resolver, tenant_id=tenant_alpha)
            record_bytes = (
                b'{"subject":"AAPL_BOND_2030","object":"AAPL","predicate":"bond_issuer",'
                b'"effective_from":"2026-12-10T00:00:00Z"}'
            )

            with bind_tenant_identity_authority(harness.config()):
                # 1. API connector fails closed without authority_scope on durable write and succeeds with T2 scope.
                api_conn = ResilientGRACAPIConnector(
                    provider_name="sec_feed",
                    allowed_hosts=frozenset({"feeds.example.com"}),
                    pipeline=pipeline,
                    transport_fn=lambda _u, _h, _t, _m: FetchedHTTPPayload(record_bytes, "application/json", 200),
                    dns_resolver=lambda *_a, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))],
                )
                with session_scope(sf) as session:
                    with pytest.raises(ResourceAccessDeniedError):
                        api_conn.pull_and_ingest(
                            "https://feeds.example.com/feed.json",
                            proposer_ctx=build_proposer_authority_context("api_bot"),
                            session=session,
                            dry_run=False,
                        )
                    grant = authorize_service_principal(api_secret, expected_tenant_id=tenant_alpha)
                    scope = mint_tenant_authority_scope(
                        grant,
                        principal_id="api_bot",
                        classification_source="test:api_connector",
                    )
                    rep = api_conn.pull_and_ingest(
                        "https://feeds.example.com/feed.json",
                        proposer_ctx=build_proposer_authority_context("api_bot"),
                        session=session,
                        authority_scope=scope,
                        dry_run=False,
                    )
                    assert rep.proposed_count == 1
                    binding = session.get(AssertionResourceAuthorityORM, rep.items[0].assertion_id)
                    assert binding is not None
                    assert (binding.resource_class, binding.owner_tenant_id) == ("tenant_private", tenant_alpha)

                # 2. MCP pull connector fails closed without authority_scope on durable write.
                class _FakeMCP:
                    async def call_tool(self, _name: str, _args: dict[str, object]) -> object:
                        return SimpleNamespace(content=[SimpleNamespace(text=record_bytes.decode("utf-8"))])

                mcp_conn = GRACMCPPullConnector(source_id="mcp_feed", pipeline=pipeline)
                with session_scope(sf) as session, pytest.raises(ResourceAccessDeniedError):
                    await mcp_conn.call_tool_and_ingest(
                        _FakeMCP(),
                        "fetch_bonds",
                        proposer_ctx=build_proposer_authority_context("mcp_bot"),
                        db_session=session,
                        dry_run=False,
                    )

                # 3. FastMCP durable tool & quarantine summary enforce T1 registry + custody and tenant filtering.
                user_repo = UserRepository()
                user_repo.create_or_update_user(
                    username="mcp_proposer",
                    hashed_password=get_password_hash("mcp_proposer-pw"),
                    user_profile={"is_disabled": False},
                )
                user_repo.create_or_update_user(
                    username="mcp_operator",
                    hashed_password=get_password_hash("mcp_operator-pw"),
                    user_profile={"is_disabled": False},
                )
                monkeypatch.setenv("REBUILD_OPERATOR_USERNAMES", "mcp_operator")
                get_settings.cache_clear()
                monkeypatch.setattr(
                    assertions_router,
                    "get_graph_lifecycle_settings",
                    lambda: SimpleNamespace(asset_graph_database_url=db_url, database_url=None, vercel_env=None),
                )
                with assertions_router._assertion_persistence_lock:
                    assertions_router._assertion_persistence_runtime.url = None
                    assertions_router._assertion_persistence_runtime.engine = None
                    assertions_router._assertion_persistence_runtime.session_factory = None

                mcp_app = _build_mcp_app()
                # Unbound/stale token rejected on durable MCP ingestion.
                stale_tok = create_access_token({"sub": "mcp_proposer", "tenant_id": tenant_beta})
                rejected = await mcp_app.call_tool(
                    "ingest_grac_assertions",
                    {"records_json": record_bytes.decode("utf-8"), "auth_token": stale_tok, "dry_run": False},
                )
                rej_text = rejected[0][0].text if isinstance(rejected, tuple) else rejected[0].text
                assert json.loads(rej_text)["error"] == "ingestion_rejected"

                # Valid bound token persists tenant-private assertion with registry row.
                good_tok = create_access_token({"sub": "mcp_proposer", "tenant_id": tenant_alpha})
                ok = await mcp_app.call_tool(
                    "ingest_grac_assertions",
                    {
                        "records_json": record_bytes.decode("utf-8"),
                        "source_id": "mcp_bound",
                        "auth_token": good_tok,
                        "dry_run": False,
                    },
                )
                ok_text = ok[0][0].text if isinstance(ok, tuple) else ok[0].text
                ok_body = json.loads(ok_text)
                assert ok_body["outcome"] == "proposed"
                with session_scope(sf) as session:
                    bindings = (
                        session.execute(
                            select(AssertionResourceAuthorityORM).where(
                                AssertionResourceAuthorityORM.assertion_id == ok_body["assertion_id"]
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert len(bindings) == 1
                    assert bindings[0].owner_tenant_id == tenant_alpha

                # FastMCP quarantine summary returns ONLY the authenticated operator's tenant receipts.
                shared_ledger = QuarantineLedger()
                r_alpha = shared_ledger.record(
                    source_id="feed_a",
                    transport="mcp_tool",
                    raw_packet_sha256="a" * 64,
                    reason_code="invalid_packet",
                    tenant_id=tenant_alpha,
                )
                shared_ledger.record(
                    source_id="feed_b",
                    transport="mcp_tool",
                    raw_packet_sha256="b" * 64,
                    reason_code="invalid_packet",
                    tenant_id=tenant_beta,
                )
                monkeypatch.setattr(
                    ingestion_router, "get_shared_quarantine_ledger", lambda _settings=None: shared_ledger
                )
                op_tok = create_access_token({"sub": "mcp_operator", "tenant_id": tenant_alpha})
                q_res = await mcp_app.call_tool("get_grac_quarantine_summary", {"auth_token": op_tok, "limit": 20})
                q_text = q_res[0][0].text if isinstance(q_res, tuple) else q_res[0].text
                q_body = json.loads(q_text)
                assert [r["receipt_id"] for r in q_body["receipts"]] == [r_alpha.receipt_id]
        finally:
            harness.close()
            with assertions_router._assertion_persistence_lock:
                prev = assertions_router._assertion_persistence_runtime.engine
                assertions_router._assertion_persistence_runtime.url = None
                assertions_router._assertion_persistence_runtime.engine = None
                assertions_router._assertion_persistence_runtime.session_factory = None
                if prev is not None:
                    prev.dispose()
            engine.dispose()
            get_settings.cache_clear()

    @staticmethod
    def test_lone_surrogate_extra_csv_columns_and_mcp_error_flag_fail_closed() -> None:
        from types import SimpleNamespace

        from src.data.sample_data import create_sample_database
        from src.ingestion.connectors.mcp_connector import _extract_mcp_text_payload

        with pytest.raises(PacketFramingError, match="mcp_tool_error_result"):
            _extract_mcp_text_payload(
                SimpleNamespace(isError=True, content=[SimpleNamespace(text='{"subject":"AAPL"}')]),
                max_bytes=4096,
            )

        sample = create_sample_database()
        resolver = DeterministicEntityResolver.from_fardb_assets(sample.assets.values())
        pipeline = IngestionAirlockPipeline(entity_resolver=resolver)
        ctx = build_proposer_authority_context("test:actor")

        # Batch containing lone surrogate \ud800 quarantines fail-closed without UnicodeEncodeError crash
        surrogate_batch = b'[{"subject":"AAPL_BOND_2030","object":"AAPL","predicate":"bond_issuer","effective_from":"2026-12-09T00:00:00Z","source_ref":"\\ud800"}]'
        batch_rep = pipeline.ingest_raw_json_batch(
            surrogate_batch,
            source_id="test_feed",
            transport="rest_batch",
            proposer_ctx=ctx,
            session=None,
            dry_run=True,
        )
        assert batch_rep.quarantined_count == 1
        assert batch_rep.items[0].quarantine_reason == "invalid_unicode_surrogate"

        # CSV row with extra unheadered column quarantines batch as malformed_csv
        extra_col_csv = (
            b"subject,object,predicate,effective_from\n"
            b"AAPL_BOND_2030,AAPL,bond_issuer,2026-12-09T00:00:00Z,EXTRA_UNHEADERED\n"
        )
        csv_rep = pipeline.ingest_csv_bytes(
            extra_col_csv,
            source_id="test_feed",
            transport="cli_file",
            proposer_ctx=ctx,
            session=None,
            dry_run=True,
        )
        assert csv_rep.quarantined_count == 1
        assert csv_rep.items[0].quarantine_reason == "malformed_csv"

    @staticmethod
    @pytest.mark.asyncio
    async def test_durable_mode_requires_both_verified_authority_and_session_across_pipeline_and_connectors(
        tmp_path: Path,
    ) -> None:
        """dry_run=False fails closed on missing scope or missing session before parsing, fetching, or quarantining."""
        from src.data.database import create_engine_from_url, create_session_factory, init_db
        from src.data.repository import session_scope
        from src.data.resource_authority import ResourceAccessDeniedError, ResourceAuthorityScope
        from src.data.sample_data import create_sample_database

        db_path = tmp_path / "durable_guard.db"
        spool_path = tmp_path / "durable_guard_quarantine.ndjson"
        engine = create_engine_from_url(f"sqlite:///{db_path.as_posix()}")
        init_db(engine)
        sf = create_session_factory(engine)
        try:
            ledger = QuarantineLedger(spool_path=spool_path)
            resolver = DeterministicEntityResolver.from_fardb_assets(create_sample_database().assets.values())
            pipeline = IngestionAirlockPipeline(
                entity_resolver=resolver,
                quarantine_ledger=ledger,
                tenant_id="tenant-alpha",
            )
            ctx = build_proposer_authority_context("durable_actor")
            valid_scope = ResourceAuthorityScope.for_tenant(
                tenant_id="tenant-alpha",
                principal_id="durable_actor",
                classification_source="test:durable_guard",
            )

            with session_scope(sf) as live_session:
                # Every pipeline entry point rejects (session=None, scope=None), (session=None, scope=valid),
                # and (session=live, scope=None) on malformed input with ZERO durable quarantine writes.
                for sess_arg, scope_arg in ((None, None), (None, valid_scope), (live_session, None)):
                    with pytest.raises(ResourceAccessDeniedError):
                        pipeline.ingest_raw_packet(
                            b"{not-valid-json",
                            source_id="feed",
                            transport="rest_batch",
                            proposer_ctx=ctx,
                            session=sess_arg,
                            authority_scope=scope_arg,
                            dry_run=False,
                        )
                    with pytest.raises(ResourceAccessDeniedError):
                        pipeline.ingest_structured_record(
                            {"subject": "UNKNOWN_BAD"},
                            source_id="feed",
                            transport="rest_batch",
                            proposer_ctx=ctx,
                            session=sess_arg,
                            authority_scope=scope_arg,
                            dry_run=False,
                        )
                    with pytest.raises(ResourceAccessDeniedError):
                        pipeline.ingest_raw_json_batch(
                            b"{not-a-batch",
                            source_id="feed",
                            transport="rest_batch",
                            proposer_ctx=ctx,
                            session=sess_arg,
                            authority_scope=scope_arg,
                            dry_run=False,
                        )
                    with pytest.raises(ResourceAccessDeniedError):
                        pipeline.ingest_ndjson_lines(
                            [b"{bad-line"],
                            source_id="feed",
                            transport="ndjson_stream",
                            proposer_ctx=ctx,
                            session=sess_arg,
                            authority_scope=scope_arg,
                            dry_run=False,
                        )
                    with pytest.raises(ResourceAccessDeniedError):
                        pipeline.ingest_csv_bytes(
                            b"subject,subject\nA,B\n",
                            source_id="feed",
                            transport="cli_file",
                            proposer_ctx=ctx,
                            session=sess_arg,
                            authority_scope=scope_arg,
                            dry_run=False,
                        )

                # API connector rejects dry_run=False with missing scope or session BEFORE invoking transport.
                http_calls = {"count": 0}

                def _forbidden_transport(*_args):
                    http_calls["count"] += 1
                    raise AssertionError("HTTP transport must not run without verified authority and DB session")

                api_conn = ResilientGRACAPIConnector(
                    provider_name="sec_feed",
                    allowed_hosts=frozenset({"feeds.example.com"}),
                    pipeline=pipeline,
                    transport_fn=_forbidden_transport,
                    dns_resolver=_public_dns,
                )
                for sess_arg, scope_arg in ((None, None), (None, valid_scope), (live_session, None)):
                    with pytest.raises(ResourceAccessDeniedError):
                        api_conn.pull_and_ingest(
                            "https://feeds.example.com/feed.json",
                            proposer_ctx=ctx,
                            session=sess_arg,
                            authority_scope=scope_arg,
                            dry_run=False,
                        )
                assert http_calls["count"] == 0

                # MCP pull connector rejects dry_run=False with missing scope or session BEFORE invoking remote MCP.
                mcp_calls = {"count": 0}

                class _ForbiddenMCP:
                    async def read_resource(self, _uri: str):
                        mcp_calls["count"] += 1
                        raise AssertionError("read_resource must not run without verified authority and DB session")

                    async def call_tool(self, _name: str, _args: dict[str, object]):
                        mcp_calls["count"] += 1
                        raise AssertionError("call_tool must not run without verified authority and DB session")

                mcp_conn = GRACMCPPullConnector(source_id="mcp_feed", pipeline=pipeline)
                for sess_arg, scope_arg in ((None, None), (None, valid_scope), (live_session, None)):
                    with pytest.raises(ResourceAccessDeniedError):
                        await mcp_conn.pull_resource_and_ingest(
                            _ForbiddenMCP(),
                            "bonds://feed/latest",
                            proposer_ctx=ctx,
                            db_session=sess_arg,
                            authority_scope=scope_arg,
                            dry_run=False,
                        )
                    with pytest.raises(ResourceAccessDeniedError):
                        await mcp_conn.call_tool_and_ingest(
                            _ForbiddenMCP(),
                            "fetch_bonds",
                            proposer_ctx=ctx,
                            db_session=sess_arg,
                            authority_scope=scope_arg,
                            dry_run=False,
                        )
                assert mcp_calls["count"] == 0

            assert ledger.total_sequence == 0
            assert spool_path.read_text(encoding="utf-8") == ""
        finally:
            engine.dispose()

    @staticmethod
    def test_cli_authority_enforces_configured_auth_store_disabled_users_and_unconfigured_operator_mode(
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Verify all 7 CLI authority acceptance cases, including fresh subprocess without auth DB config."""
        import os
        import subprocess
        import sys

        from sqlalchemy import select

        from src.config.settings import get_settings
        from src.data.database import create_engine_from_url, create_session_factory, init_db
        from src.data.relationship_assertion_db_models import GRAC_TABLE_NAMES, RelationshipAssertionORM
        from src.data.repository import AssetGraphRepository, session_scope
        from src.data.resource_authority_db_models import (
            RESOURCE_AUTHORITY_TABLE_NAMES,
            AssertionResourceAuthorityORM,
        )
        from src.data.sample_data import create_sample_database

        repo_root = Path(__file__).resolve().parents[3]
        drops = tmp_path / "cli_auth_drops"
        drops.mkdir()
        packet = drops / "feed.json"
        packet.write_text(
            json.dumps(
                [
                    {
                        "subject": "AAPL_BOND_2030",
                        "object": "AAPL",
                        "predicate": "bond_issuer",
                        "effective_from": "2026-12-11T00:00:00Z",
                    }
                ]
            ),
            encoding="utf-8",
        )
        spool = tmp_path / "cli_auth_spool.ndjson"
        db_path = tmp_path / "cli_auth_graph.db"
        db_url = f"sqlite:///{db_path.as_posix()}"
        engine = create_engine_from_url(db_url)
        init_db(engine)
        sf = create_session_factory(engine)
        with session_scope(sf) as session:
            AssetGraphRepository(session).save_graph(create_sample_database())

        def _graph_snapshot() -> dict[str, list[tuple[object, ...]]]:
            meta = RelationshipAssertionORM.metadata
            snap: dict[str, list[tuple[object, ...]]] = {}
            with session_scope(sf) as s:
                for tbl_name in (*GRAC_TABLE_NAMES, "asset_relationships", *RESOURCE_AUTHORITY_TABLE_NAMES):
                    tbl = meta.tables[tbl_name]
                    pk_cols = list(tbl.primary_key.columns)
                    snap[tbl_name] = [tuple(r) for r in s.execute(select(tbl).order_by(*pk_cols)).all()]
            return snap

        try:
            # 0. Dry-run with nonexistent SQLite DB path fails closed and NEVER creates the file on disk.
            missing_db = tmp_path / "must_not_be_created.db"
            missing_rc = cli_main(
                [
                    "--file",
                    str(packet),
                    "--allowed-root",
                    str(drops),
                    "--database-url",
                    f"sqlite:///{missing_db.as_posix()}",
                    "--dry-run",
                ]
            )
            assert missing_rc == 2
            assert not missing_db.exists()
            capsys.readouterr()

            from api import auth as api_auth
            from api.models import UserInDB
            from src.data.resource_authority import bind_tenant_identity_authority
            from tests.unit.api.test_tenant_identity_authority_routes import T1CustodyHarness

            harness = T1CustodyHarness(tmp_path / "t1_cli_auth")
            tenant_alpha = harness.register_tenant("tenant-alpha")
            tenant_beta = harness.register_tenant("tenant-beta")
            _, p_active = harness.register_human("cli_active_op", disabled=False)
            _, p_disabled = harness.register_human("cli_disabled_op", disabled=True)
            cli_svc_secret = "cli-subproc-svc-" + "s" * 32
            p_svc, _ = harness.register_service(cli_svc_secret, ref="cli-svc-op")
            harness.grant(tenant_alpha, p_active, ref="g-cli-active")
            harness.grant(tenant_alpha, p_disabled, ref="g-cli-disabled")
            harness.grant(tenant_alpha, p_svc, ref="g-cli-svc")
            harness.publish_checkpoint()
            monkeypatch.setattr(
                api_auth,
                "get_user",
                lambda username: (
                    UserInDB(username=username, hashed_password="h", disabled=(username == "cli_disabled_op"))
                    if username in {"cli_active_op", "cli_disabled_op"}
                    else None
                ),
            )
            monkeypatch.setenv(
                "CLI_ACTIVE_JWT", api_auth.create_access_token({"sub": "cli_active_op", "tenant_id": tenant_alpha})
            )
            monkeypatch.setenv(
                "CLI_DISABLED_JWT", api_auth.create_access_token({"sub": "cli_disabled_op", "tenant_id": tenant_alpha})
            )
            monkeypatch.setenv(
                "CLI_GHOST_JWT", api_auth.create_access_token({"sub": "cli_ghost_op", "tenant_id": tenant_alpha})
            )
            get_settings.cache_clear()
            initial_snap = _graph_snapshot()

            with bind_tenant_identity_authority(harness.config()):
                # Case 3: Configured auth store, disabled user -> denied; graph and quarantine unchanged.
                disabled_rc = cli_main(
                    [
                        "--file",
                        str(packet),
                        "--allowed-root",
                        str(drops),
                        "--database-url",
                        db_url,
                        "--proposer",
                        "cli_disabled_op",
                        "--tenant-id",
                        tenant_alpha,
                        "--auth-token-env",
                        "CLI_DISABLED_JWT",
                        "--quarantine-spool",
                        str(spool),
                    ]
                )
                assert disabled_rc == 2
                assert json.loads(capsys.readouterr().err)["error"] == "authority_denied"
                assert not spool.exists()
                assert _graph_snapshot() == initial_snap

                # Case 4: Configured auth store, nonexistent user -> denied; graph and quarantine unchanged.
                ghost_rc = cli_main(
                    [
                        "--file",
                        str(packet),
                        "--allowed-root",
                        str(drops),
                        "--database-url",
                        db_url,
                        "--proposer",
                        "cli_ghost_op",
                        "--tenant-id",
                        tenant_alpha,
                        "--auth-token-env",
                        "CLI_GHOST_JWT",
                        "--quarantine-spool",
                        str(spool),
                    ]
                )
                assert ghost_rc == 2
                assert json.loads(capsys.readouterr().err)["error"] == "authority_denied"
                assert not spool.exists()
                assert _graph_snapshot() == initial_snap

                # Case 5: Custody outage -> denied; graph and quarantine unchanged.
                outage_cfg = harness.config(read_latest=lambda: (_ for _ in ()).throw(RuntimeError("custody offline")))
                with bind_tenant_identity_authority(outage_cfg):
                    broken_rc = cli_main(
                        [
                            "--file",
                            str(packet),
                            "--allowed-root",
                            str(drops),
                            "--database-url",
                            db_url,
                            "--proposer",
                            "cli_active_op",
                            "--tenant-id",
                            tenant_alpha,
                            "--auth-token-env",
                            "CLI_ACTIVE_JWT",
                            "--quarantine-spool",
                            str(spool),
                        ]
                    )
                assert broken_rc == 2
                assert json.loads(capsys.readouterr().err)["error"] == "authority_denied"
                assert not spool.exists()
                assert _graph_snapshot() == initial_snap

                # Case 6: Missing or mismatched tenant binding -> denied; graph and quarantine unchanged.
                for bad_proposer, bad_tenant in (("cli_unbound_op", tenant_alpha), ("cli_active_op", tenant_beta)):
                    denied_rc = cli_main(
                        [
                            "--file",
                            str(packet),
                            "--allowed-root",
                            str(drops),
                            "--database-url",
                            db_url,
                            "--proposer",
                            bad_proposer,
                            "--tenant-id",
                            bad_tenant,
                            "--auth-token-env",
                            "CLI_ACTIVE_JWT",
                            "--quarantine-spool",
                            str(spool),
                        ]
                    )
                    assert denied_rc == 2
                    assert json.loads(capsys.readouterr().err)["error"] == "authority_denied"
                    assert not spool.exists()
                    assert _graph_snapshot() == initial_snap

                # Case 2: Configured T1 auth store + custody, active authenticated user -> succeeds.
                active_rc = cli_main(
                    [
                        "--file",
                        str(packet),
                        "--allowed-root",
                        str(drops),
                        "--database-url",
                        db_url,
                        "--proposer",
                        "cli_active_op",
                        "--tenant-id",
                        tenant_alpha,
                        "--auth-token-env",
                        "CLI_ACTIVE_JWT",
                    ]
                )
                assert active_rc == 0
                active_out = json.loads(capsys.readouterr().out)
                assert active_out["proposed_count"] == 1
                with session_scope(sf) as session:
                    bindings = session.execute(select(AssertionResourceAuthorityORM)).scalars().all()
                    assert len(bindings) == 1
                    assert bindings[0].owner_tenant_id == tenant_alpha
                    assert bindings[0].classified_by == "cli_active_op"

            # Case 1: Fresh CLI subprocess without T1 custody fails closed; with T1 auth DB + custody + service cred succeeds.
            sub_db_path = tmp_path / "cli_unconfigured_subprocess_graph.db"
            sub_db_url = f"sqlite:///{sub_db_path.as_posix()}"
            sub_engine = create_engine_from_url(sub_db_url)
            try:
                init_db(sub_engine)
                sub_sf = create_session_factory(sub_engine)
                with session_scope(sub_sf) as s:
                    AssetGraphRepository(s).save_graph(create_sample_database())
            finally:
                sub_engine.dispose()

            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k
                not in {
                    "DATABASE_URL",
                    "POSTGRES_URL",
                    "SECRET_KEY",
                    "TENANT_USER_BINDINGS",
                    "FARDB_TENANT_AUTH_DATABASE_URL",
                    "FARDB_TENANT_CUSTODY_JOURNAL_DIR",
                    "FARDB_TENANT_CUSTODY_PUBLIC_KEY",
                }
            }
            clean_env["PYTHONPATH"] = str(repo_root)
            clean_env["TENANT_USER_BINDINGS"] = f"cli_active_op:{tenant_alpha}"
            # Legacy TENANT_USER_BINDINGS alone without T1 custody or verified credential must fail closed.
            denied_proc = subprocess.run(
                [
                    sys.executable,
                    str(repo_root / "scripts" / "ingest_grac_data.py"),
                    "--file",
                    str(packet),
                    "--allowed-root",
                    str(drops),
                    "--database-url",
                    sub_db_url,
                    "--proposer",
                    "cli_active_op",
                    "--tenant-id",
                    tenant_alpha,
                ],
                cwd=str(repo_root),
                env=clean_env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert denied_proc.returncode == 2
            assert json.loads(denied_proc.stderr)["error"] == "authority_denied"

            # With T1 auth DB + custody journal + bound service credential env, fresh subprocess succeeds cleanly.
            clean_env["FARDB_TENANT_AUTH_DATABASE_URL"] = harness.auth_database_url
            clean_env["FARDB_TENANT_CUSTODY_JOURNAL_DIR"] = str(harness.journal)
            clean_env["FARDB_TENANT_CUSTODY_PUBLIC_KEY"] = str(harness.public_key)
            clean_env["CLI_SUBPROC_SVC_SECRET"] = cli_svc_secret
            proc = subprocess.run(
                [
                    sys.executable,
                    str(repo_root / "scripts" / "ingest_grac_data.py"),
                    "--file",
                    str(packet),
                    "--allowed-root",
                    str(drops),
                    "--database-url",
                    sub_db_url,
                    "--proposer",
                    "cli_active_op",
                    "--tenant-id",
                    tenant_alpha,
                    "--service-credential-env",
                    "CLI_SUBPROC_SVC_SECRET",
                ],
                cwd=str(repo_root),
                env=clean_env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
            proc_out = json.loads(proc.stdout)
            assert proc_out["proposed_count"] == 1
            verify_engine = create_engine_from_url(sub_db_url)
            try:
                with session_scope(create_session_factory(verify_engine)) as s:
                    sub_bindings = s.execute(select(AssertionResourceAuthorityORM)).scalars().all()
                    assert len(sub_bindings) == 1
                    assert sub_bindings[0].resource_class == "tenant_private"
                    assert sub_bindings[0].owner_tenant_id == tenant_alpha
                    assert sub_bindings[0].classified_by == "cli_active_op"
            finally:
                verify_engine.dispose()
                harness.close()
        finally:
            get_settings.cache_clear()
            engine.dispose()
