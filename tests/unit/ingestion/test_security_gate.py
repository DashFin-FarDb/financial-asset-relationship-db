# ruff: noqa: S101, S105, S106
"""Unit tests for GRAC Ingestion Airlock security framing, HMAC anti-replay, secret-leak, and SSRF guards."""

from __future__ import annotations

import base64
import socket
from pathlib import Path

import pytest

from src.ingestion.security import (
    NonceReplayCache,
    PacketFramingError,
    PathConfinementError,
    SecretLeakDetectedError,
    SignatureVerificationError,
    SignedPacketVerificationRequest,
    SSRFBlockedError,
    compute_packet_hmac_sha256,
    parse_untrusted_json_batch,
    parse_untrusted_json_packet,
    validate_confined_file_path,
    validate_outbound_url,
    verify_hmac_envelope,
)


@pytest.mark.unit
class TestPacketFramingAndSecretGuard:
    """Verify strict framing bounds, duplicate JSON key refusal, and embedded secret detection."""

    @staticmethod
    def test_rejects_duplicate_json_keys() -> None:
        raw = b'{"subject": "AAPL_BOND_2030", "subject": "MSFT_BOND", "object": "AAPL"}'
        with pytest.raises(PacketFramingError) as exc_info:
            parse_untrusted_json_packet(raw)
        assert exc_info.value.reason_code == "duplicate_json_key"
        assert "MSFT_BOND" not in str(exc_info.value)

    @staticmethod
    def test_rejects_non_finite_json_constants() -> None:
        for bad in (b'{"x": NaN}', b'{"x": Infinity}', b'{"x": -Infinity}'):
            with pytest.raises(PacketFramingError) as exc_info:
                parse_untrusted_json_packet(bad)
            assert exc_info.value.reason_code == "non_finite_json_constant"

    @staticmethod
    def test_rejects_null_bytes_and_control_characters() -> None:
        with pytest.raises(PacketFramingError) as exc_info:
            parse_untrusted_json_packet(b'{"subject": "AAPL\x00"}')
        assert exc_info.value.reason_code == "null_byte_forbidden"

        with pytest.raises(PacketFramingError) as exc_ctrl:
            parse_untrusted_json_packet(b'{"subject": "AAPL\x07"}')
        assert exc_ctrl.value.reason_code == "control_character_forbidden"

    @staticmethod
    def test_rejects_oversized_packet_and_excessive_depth() -> None:
        oversized = b'{"a": "' + (b"x" * 600) + b'"}'
        with pytest.raises(PacketFramingError) as exc_size:
            parse_untrusted_json_packet(oversized, max_bytes=512)
        assert exc_size.value.reason_code == "packet_exceeds_max_bytes"

        nested = ('{"a":' * 15) + "1" + ("}" * 15)
        with pytest.raises(PacketFramingError) as exc_depth:
            parse_untrusted_json_packet(nested.encode("utf-8"), max_depth=8)
        assert exc_depth.value.reason_code == "json_max_depth_exceeded"

    @staticmethod
    def test_strips_leading_utf8_bom_cleanly() -> None:
        bom_packet = "\ufeff".encode("utf-8") + b'{"subject": "AAPL_BOND_2030", "object": "AAPL"}'
        parsed = parse_untrusted_json_packet(bom_packet)
        assert parsed["object"] == "AAPL"

    @staticmethod
    def test_detects_embedded_credentials_without_echoing_secret_bytes() -> None:
        secret_key_name = b'{"subject": "AAPL_BOND_2030", "api_key": "super_sensitive_token_value_12345"}'
        with pytest.raises(SecretLeakDetectedError) as exc_key:
            parse_untrusted_json_packet(secret_key_name)
        assert exc_key.value.reason_code == "suspected_secret_in_payload"
        assert "super_sensitive_token_value_12345" not in repr(exc_key.value.diagnostics)

        segments = (b'{"alg":"none"}', b'{"sub":"test-marker"}', b"invalid-fixture-signature")
        jwt_like = ".".join(base64.urlsafe_b64encode(segment).decode().rstrip("=") for segment in segments)
        raw_jwt = f'{{"subject": "AAPL_BOND_2030", "proposition": "Leak {jwt_like}"}}'.encode()
        with pytest.raises(SecretLeakDetectedError) as exc_val:
            parse_untrusted_json_packet(raw_jwt)
        assert exc_val.value.reason_code == "suspected_secret_in_payload"
        assert jwt_like not in repr(exc_val.value.diagnostics)

    @staticmethod
    def test_batch_parser_enforces_record_limits() -> None:
        raw = b'[{"subject":"A","object":"B"},{"subject":"C","object":"D"},{"subject":"E","object":"F"}]'
        with pytest.raises(PacketFramingError) as exc_info:
            parse_untrusted_json_batch(raw, max_records=2)
        assert exc_info.value.reason_code == "batch_exceeds_max_records"


@pytest.mark.unit
class TestHMACAndAntiReplay:
    """Verify constant-time HMAC-SHA256 signature validation, freshness window, and nonce replay cache."""

    @staticmethod
    def test_valid_hmac_passes_and_replay_is_rejected() -> None:
        secret = "0123456789abcdef0123456789abcdef_hmac_secret"
        payload = b'{"subject":"AAPL_BOND_2030","object":"AAPL"}'
        ts = 1_760_000_000
        nonce = "nonce-unique-0001"
        sig = compute_packet_hmac_sha256(secret, timestamp=ts, nonce=nonce, payload_bytes=payload)
        cache = NonceReplayCache()

        req = SignedPacketVerificationRequest(
            source_id="feed_alpha",
            signature_header=f"sha256={sig}",
            timestamp_raw=ts,
            nonce=nonce,
            payload_bytes=payload,
            secrets_by_id={"feed_alpha": secret},
            replay_cache=cache,
            replay_window_seconds=300,
            now_epoch_seconds=float(ts + 10),
        )
        verify_hmac_envelope(req)

        # Immediate replay of identical signed packet must fail closed
        with pytest.raises(SignatureVerificationError) as replay_exc:
            verify_hmac_envelope(req)
        assert replay_exc.value.reason_code == "packet_nonce_replayed"

    @staticmethod
    def test_forged_signature_does_not_burn_legitimate_nonce() -> None:
        secret = "0123456789abcdef0123456789abcdef_hmac_secret"
        payload = b'{"subject":"AAPL_BOND_2030","object":"AAPL"}'
        ts = 1_760_000_000
        nonce = "nonce-victim-0002"
        cache = NonceReplayCache()

        bad_req = SignedPacketVerificationRequest(
            source_id="feed_alpha",
            signature_header="0" * 64,
            timestamp_raw=ts,
            nonce=nonce,
            payload_bytes=payload,
            secrets_by_id={"feed_alpha": secret},
            replay_cache=cache,
            now_epoch_seconds=float(ts),
        )
        with pytest.raises(SignatureVerificationError) as bad_exc:
            verify_hmac_envelope(bad_req)
        assert bad_exc.value.reason_code == "hmac_signature_mismatch"

        # Legitimate caller with the same nonce must still succeed because bad sig didn't pollute cache
        valid_sig = compute_packet_hmac_sha256(secret, timestamp=ts, nonce=nonce, payload_bytes=payload)
        good_req = SignedPacketVerificationRequest(
            source_id="feed_alpha",
            signature_header=valid_sig,
            timestamp_raw=ts,
            nonce=nonce,
            payload_bytes=payload,
            secrets_by_id={"feed_alpha": secret},
            replay_cache=cache,
            now_epoch_seconds=float(ts),
        )
        verify_hmac_envelope(good_req)

    @staticmethod
    def test_stale_timestamp_is_rejected() -> None:
        secret = "0123456789abcdef0123456789abcdef_hmac_secret"
        payload = b'{"subject":"AAPL_BOND_2030","object":"AAPL"}'
        ts = 1_760_000_000
        nonce = "nonce-stale-0003"
        sig = compute_packet_hmac_sha256(secret, timestamp=ts, nonce=nonce, payload_bytes=payload)
        req = SignedPacketVerificationRequest(
            source_id="feed_alpha",
            signature_header=sig,
            timestamp_raw=ts,
            nonce=nonce,
            payload_bytes=payload,
            secrets_by_id={"feed_alpha": secret},
            replay_cache=NonceReplayCache(),
            replay_window_seconds=300,
            now_epoch_seconds=float(ts + 301),
        )
        with pytest.raises(SignatureVerificationError) as exc_info:
            verify_hmac_envelope(req)
        assert exc_info.value.reason_code == "packet_timestamp_outside_replay_window"


@pytest.mark.unit
class TestSSRFAndPathConfinement:
    """Verify outbound URL SSRF protection and local file path traversal confinement."""

    @staticmethod
    def test_ssrf_blocks_non_https_unlisted_hosts_and_private_ips() -> None:
        def public_dns(_host: str, port: int, **_kw):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        def metadata_dns(_host: str, port: int, **_kw):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]

        def ipv6_mapped_private_dns(_host: str, port: int, **_kw):
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:10.0.0.5", port, 0, 0))]

        valid = validate_outbound_url(
            "https://feeds.example.com/v1/bonds",
            allowed_hosts=frozenset({"feeds.example.com"}),
            resolver=public_dns,
        )
        assert valid == "https://feeds.example.com/v1/bonds"

        # HTTP forbidden
        with pytest.raises(SSRFBlockedError) as http_exc:
            validate_outbound_url(
                "http://feeds.example.com/v1/bonds",
                allowed_hosts=frozenset({"feeds.example.com"}),
                resolver=public_dns,
            )
        assert http_exc.value.reason_code == "outbound_https_required"

        # Host not in allowlist
        with pytest.raises(SSRFBlockedError) as host_exc:
            validate_outbound_url(
                "https://evil.example.net/v1/bonds",
                allowed_hosts=frozenset({"feeds.example.com"}),
                resolver=public_dns,
            )
        assert host_exc.value.reason_code == "outbound_host_not_allowlisted"

        # DNS rebinding to AWS/GCP cloud metadata 169.254.169.254
        with pytest.raises(SSRFBlockedError) as meta_exc:
            validate_outbound_url(
                "https://feeds.example.com/latest/meta-data",
                allowed_hosts=frozenset({"feeds.example.com"}),
                resolver=metadata_dns,
            )
        assert meta_exc.value.reason_code == "outbound_private_or_reserved_ip_blocked"

        # IPv4-mapped IPv6 RFC1918 private address
        with pytest.raises(SSRFBlockedError) as v6_exc:
            validate_outbound_url(
                "https://feeds.example.com/internal",
                allowed_hosts=frozenset({"feeds.example.com"}),
                resolver=ipv6_mapped_private_dns,
            )
        assert v6_exc.value.reason_code == "outbound_private_or_reserved_ip_blocked"

    @staticmethod
    def test_path_confinement_blocks_traversal_and_escaping_symlinks(tmp_path: Path) -> None:
        allowed_dir = tmp_path / "drops"
        allowed_dir.mkdir()
        inside_file = allowed_dir / "batch.json"
        inside_file.write_text("[]", encoding="utf-8")

        outside_file = tmp_path / "secret.json"
        outside_file.write_text("[]", encoding="utf-8")

        assert validate_confined_file_path(inside_file, allowed_root=allowed_dir) == inside_file.resolve()

        with pytest.raises(PathConfinementError) as trav_exc:
            validate_confined_file_path(allowed_dir / ".." / "secret.json", allowed_root=allowed_dir)
        assert trav_exc.value.reason_code == "batch_file_escapes_allowed_root"

        escape_link = allowed_dir / "symlink_escape.json"
        escape_link.symlink_to(outside_file)
        with pytest.raises(PathConfinementError) as sym_exc:
            validate_confined_file_path(escape_link, allowed_root=allowed_dir)
        assert sym_exc.value.reason_code == "batch_file_escapes_allowed_root"


def test_public_nonce_reservation_excludes_replay_and_counts_toward_capacity():
    """An aborted reservation permits retry and a committed one remains exclusive."""
    cache = NonceReplayCache(max_entries=1)
    with cache.reserve("feed", "nonce") as commit:
        assert commit is not None
        assert not cache.check_and_record("feed", "nonce")
        with pytest.raises(SignatureVerificationError) as error:
            cache.check_and_record("feed", "other")
        assert error.value.reason_code == "replay_cache_capacity_exhausted"
    with cache.reserve("feed", "nonce") as retry:
        assert retry is not None
        retry()
    assert not cache.check_and_record("feed", "nonce")


def test_authenticated_nonce_reservation_rechecks_signature_expiry(monkeypatch):
    """Acquisition time cannot extend the original signed timestamp window."""
    from src.ingestion import security

    now = [1_000]
    monkeypatch.setattr(security.time, "time", lambda: now[0])
    secret = "test-" + "x" * 32
    req = SignedPacketVerificationRequest(
        source_id="feed",
        nonce="expiry-test-nonce",
        timestamp_raw=1_000,
        payload_bytes=b"{}",
        secrets_by_id={"feed": secret},
        replay_cache=NonceReplayCache(),
        replay_window_seconds=5,
        signature_header=compute_packet_hmac_sha256(
            secret, timestamp=1_000, nonce="expiry-test-nonce", payload_bytes=b"{}"
        ),
    )
    with security.reserve_hmac_envelope(req) as commit:
        now[0] = 1_006
        with pytest.raises(SignatureVerificationError) as error:
            commit()
        assert error.value.reason_code == "packet_timestamp_outside_replay_window"
    with pytest.raises(SignatureVerificationError) as error:
        verify_hmac_envelope(req)
    assert error.value.reason_code == "packet_timestamp_outside_replay_window"
