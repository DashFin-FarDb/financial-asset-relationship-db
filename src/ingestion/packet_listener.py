"""Low-level ``asyncio`` TLS-TCP and HMAC-signed UDP real-time packet listeners for GRAC Airlock.

Security invariants:
- Every TCP and UDP packet must carry a signed envelope ``{"kid", "ts", "nonce", "sig", "data"}``
  verified via constant-time HMAC-SHA256 + timestamp replay window + single-use nonce BEFORE
  ``data`` is passed into ``IngestionAirlockPipeline``.
- Unsigned UDP or TCP listeners are impossible: empty ``secrets_by_id`` raises ``ValueError`` at init.
- Non-loopback TCP listeners require a configured TLS ``ssl.SSLContext`` (TLS 1.2+ minimum).
- Strict per-connection idle read timeouts, concurrent peer limits, and frame size caps block DoS/Slowloris.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import ssl
import struct
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from src.data.resource_authority import (
    ResourceAccessDeniedError,
    ResourceAuthorityScope,
    TenantAuthorityUnavailableError,
    authorize_service_principal,
    mint_tenant_authority_scope,
    require_verified_authority_scope,
)
from src.data.resource_authority_db_models import RESOURCE_CLASS_TENANT_PRIVATE
from src.ingestion.pipeline import (
    IngestionAirlockPipeline,
    IngestionItemOutcome,
    _default_metrics_recorder,
    build_proposer_authority_context,
)
from src.ingestion.security import (
    DEFAULT_MAX_PACKET_BYTES,
    DEFAULT_REPLAY_WINDOW_SECONDS,
    IngestionSecurityError,
    NonceReplayCache,
    PacketFramingError,
    SignedPacketVerificationRequest,
    canonicalize_record_bytes,
    compute_packet_hmac_sha256,
    compute_raw_sha256,
    parse_untrusted_json_packet,
    reserve_hmac_envelope,
    verify_hmac_envelope,
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def build_signed_packet_datagram(
    *,
    key_id: str,
    secret: str,
    timestamp: int,
    nonce: str,
    data: Mapping[str, Any],
) -> bytes:
    """Construct a canonical HMAC-signed JSON packet frame for TCP/UDP clients."""
    data_bytes = canonicalize_record_bytes(data)
    sig = compute_packet_hmac_sha256(
        secret,
        timestamp=timestamp,
        nonce=nonce,
        payload_bytes=data_bytes,
    )
    envelope = {
        "data": dict(data),
        "kid": key_id,
        "nonce": nonce,
        "sig": sig,
        "ts": int(timestamp),
    }
    return canonicalize_record_bytes(envelope)


def _parse_signed_packet(
    raw_frame: bytes,
    *,
    secrets_by_id: Mapping[str, str],
    replay_cache: NonceReplayCache,
    max_packet_bytes: int = DEFAULT_MAX_PACKET_BYTES,
    replay_window_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS,
    now_epoch_seconds: float | None = None,
) -> tuple[SignedPacketVerificationRequest, dict[str, Any]]:
    """Parse the envelope and preserve the canonical signed bytes."""
    envelope = parse_untrusted_json_packet(raw_frame, max_bytes=max_packet_bytes)
    required_keys = {"kid", "ts", "nonce", "sig", "data"}
    if set(envelope.keys()) != required_keys:
        raise PacketFramingError("invalid_signed_packet_envelope_keys")

    key_id = str(envelope["kid"])
    data_obj = envelope["data"]
    if not isinstance(data_obj, dict):
        raise PacketFramingError("signed_packet_data_must_be_object")

    data_bytes = canonicalize_record_bytes(data_obj)
    return (
        SignedPacketVerificationRequest(
            source_id=key_id,
            signature_header=str(envelope["sig"]),
            timestamp_raw=envelope["ts"],
            nonce=str(envelope["nonce"]),
            payload_bytes=data_bytes,
            secrets_by_id=secrets_by_id,
            replay_cache=replay_cache,
            replay_window_seconds=replay_window_seconds,
            now_epoch_seconds=now_epoch_seconds,
        ),
        data_obj,
    )


def verify_and_extract_signed_packet_frame(
    raw_frame: bytes,
    *,
    secrets_by_id: Mapping[str, str],
    replay_cache: NonceReplayCache,
    max_packet_bytes: int = DEFAULT_MAX_PACKET_BYTES,
    replay_window_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS,
    now_epoch_seconds: float | None = None,
) -> tuple[str, bytes, dict[str, Any]]:
    """Verify and consume a signed frame for immediate-use callers."""
    request, data = _parse_signed_packet(
        raw_frame,
        secrets_by_id=secrets_by_id,
        replay_cache=replay_cache,
        max_packet_bytes=max_packet_bytes,
        replay_window_seconds=replay_window_seconds,
        now_epoch_seconds=now_epoch_seconds,
    )
    verify_hmac_envelope(request)
    return request.source_id, request.payload_bytes, data


def _validate_hmac_secrets(secrets_by_id: Mapping[str, str]) -> dict[str, str]:
    if not secrets_by_id:
        raise ValueError("Packet listener requires at least one configured HMAC secret (unsigned packets forbidden)")
    cleaned: dict[str, str] = {}
    for kid, sec in secrets_by_id.items():
        if not isinstance(kid, str) or not kid.strip() or not isinstance(sec, str) or len(sec.strip()) < 32:
            raise ValueError("Each packet listener HMAC secret must have a valid key_id and >= 32-character secret")
        cleaned[kid.strip()] = sec.strip()
    return cleaned


@dataclass(frozen=True, slots=True)
class PacketListenerConfig:
    """Security and framing parameters for TCP and UDP packet listeners."""

    max_packet_bytes: int = DEFAULT_MAX_PACKET_BYTES
    replay_window_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS
    idle_timeout_seconds: float = 15.0
    max_concurrent_connections: int = 64
    framing_mode: str = "ndjson"  # "ndjson" or "length_prefixed"


def _resolve_listener_authority_scope(
    *,
    key_id: str,
    secret: str,
    dry_run: bool,
    authority_resolver: Callable[[str], ResourceAuthorityScope | None] | None,
) -> tuple[ResourceAuthorityScope | None, str | None]:
    """Resolve and validate a T2-verified tenant-private scope from authenticated ``key_id`` + ``secret``."""
    expected_principal = f"packet:{key_id}"
    if authority_resolver is None:
        if dry_run:
            return None, None
        try:
            grant = authorize_service_principal(secret)
        except TenantAuthorityUnavailableError:
            return None, "custody_authority_unavailable"
        except ResourceAccessDeniedError:
            return None, "unmapped_packet_source_authority"
        return (
            mint_tenant_authority_scope(
                grant,
                principal_id=expected_principal,
                classification_source=f"packet:{key_id}",
            ),
            None,
        )
    try:
        scope = authority_resolver(key_id)
    except TenantAuthorityUnavailableError:
        return None, "custody_authority_unavailable"
    except ResourceAccessDeniedError:
        return None, "unmapped_packet_source_authority"
    if scope is None:
        if dry_run:
            return None, None
        return None, "unmapped_packet_source_authority"
    if (
        not isinstance(scope, ResourceAuthorityScope)
        or scope.resource_class != RESOURCE_CLASS_TENANT_PRIVATE
        or scope.tenant_id is None
        or scope.principal_id != expected_principal
    ):
        return None, "invalid_packet_source_authority"
    try:
        require_verified_authority_scope(scope, reverify=True)
    except TenantAuthorityUnavailableError:
        return None, "custody_authority_unavailable"
    except ResourceAccessDeniedError:
        return None, "invalid_packet_source_authority"
    return scope, None


class SignedUDPDatagramProtocol(asyncio.DatagramProtocol):
    """``asyncio.DatagramProtocol`` verifying HMAC-SHA256 envelopes before invoking GRAC Airlock."""

    def __init__(
        self,
        *,
        pipeline_factory: Callable[[Session | None], IngestionAirlockPipeline],
        session_provider: Callable[[], AbstractContextManager[Session | None]],
        secrets_by_id: Mapping[str, str],
        authority_resolver: Callable[[str], ResourceAuthorityScope | None] | None = None,
        replay_cache: NonceReplayCache | None = None,
        config: PacketListenerConfig | None = None,
        dry_run: bool = False,
    ) -> None:
        """Initialize the HMAC-SHA256 verified UDP datagram listener."""
        self._secrets = _validate_hmac_secrets(secrets_by_id)
        self._pipeline_factory = pipeline_factory
        self._session_provider = session_provider
        self._authority_resolver = authority_resolver
        self._replay_cache = replay_cache or NonceReplayCache()
        self._config = config or PacketListenerConfig()
        self._dry_run = dry_run
        self.processed_outcomes: deque[IngestionItemOutcome] = deque(maxlen=1024)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:  # noqa: ARG002
        """Verify HMAC signature and trusted source authority before opening any durable session or pipeline."""
        with contextlib.ExitStack() as stack:
            try:
                request, data_dict = _parse_signed_packet(
                    data,
                    secrets_by_id=self._secrets,
                    replay_cache=self._replay_cache,
                    max_packet_bytes=self._config.max_packet_bytes,
                    replay_window_seconds=self._config.replay_window_seconds,
                )
                consume_nonce = stack.enter_context(reserve_hmac_envelope(request))
                key_id, data_bytes = request.source_id, request.payload_bytes
            except IngestionSecurityError as exc:
                _default_metrics_recorder("udp_packet", "quarantined", exc.reason_code)
                self.processed_outcomes.append(
                    IngestionItemOutcome(
                        outcome="quarantined",
                        raw_packet_sha256=compute_raw_sha256(data),
                        quarantine_reason=exc.reason_code,
                    )
                )
                return

            authority_scope, authority_error = _resolve_listener_authority_scope(
                key_id=key_id,
                secret=self._secrets[key_id],
                dry_run=self._dry_run,
                authority_resolver=self._authority_resolver,
            )
            if authority_error is not None:
                _default_metrics_recorder("udp_packet", "quarantined", authority_error)
                self.processed_outcomes.append(
                    IngestionItemOutcome(
                        outcome="quarantined",
                        raw_packet_sha256=compute_raw_sha256(data_bytes),
                        quarantine_reason=authority_error,
                    )
                )
                return

            try:
                session = stack.enter_context(self._session_provider())
            except Exception:
                reason = "packet_session_unavailable"
                _default_metrics_recorder("udp_packet", "quarantined", reason)
                outcome = IngestionItemOutcome(
                    outcome="quarantined",
                    raw_packet_sha256=compute_raw_sha256(data_bytes),
                    quarantine_reason=reason,
                )
                self.processed_outcomes.append(outcome)
                return
            else:
                if not self._dry_run and session is None:
                    _default_metrics_recorder("udp_packet", "quarantined", "invalid_packet_source_authority")
                    self.processed_outcomes.append(
                        IngestionItemOutcome(
                            outcome="quarantined",
                            raw_packet_sha256=compute_raw_sha256(data_bytes),
                            quarantine_reason="invalid_packet_source_authority",
                        )
                    )
                    return
                pipeline = self._pipeline_factory(session)
                if authority_scope is not None and authority_scope.tenant_id != pipeline.tenant_id:
                    _default_metrics_recorder("udp_packet", "quarantined", "invalid_packet_source_authority")
                    self.processed_outcomes.append(
                        IngestionItemOutcome(
                            outcome="quarantined",
                            raw_packet_sha256=compute_raw_sha256(data_bytes),
                            quarantine_reason="invalid_packet_source_authority",
                        )
                    )
                    return
                proposer_ctx = build_proposer_authority_context(f"packet:{key_id}")
                try:
                    consume_nonce()
                except IngestionSecurityError as exc:
                    _default_metrics_recorder("udp_packet", "quarantined", exc.reason_code)
                    outcome = IngestionItemOutcome(
                        outcome="quarantined",
                        raw_packet_sha256=compute_raw_sha256(data_bytes),
                        quarantine_reason=exc.reason_code,
                    )
                    self.processed_outcomes.append(outcome)
                    return
                outcome = pipeline.ingest_structured_record(
                    data_dict,
                    raw_bytes=data_bytes,
                    source_id=key_id,
                    transport="udp_packet",
                    proposer_ctx=proposer_ctx,
                    session=None if self._dry_run else session,
                    authority_scope=authority_scope,
                    dry_run=self._dry_run,
                )
                self.processed_outcomes.append(outcome)


class SignedTCPPacketServer:
    """Framed ``asyncio`` TCP server (TLS 1.2+ enforced outside explicit loopback test mode)."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        pipeline_factory: Callable[[Session | None], IngestionAirlockPipeline],
        session_provider: Callable[[], AbstractContextManager[Session | None]],
        secrets_by_id: Mapping[str, str],
        authority_resolver: Callable[[str], ResourceAuthorityScope | None] | None = None,
        ssl_context: ssl.SSLContext | None = None,
        allow_plaintext_loopback: bool = False,
        replay_cache: NonceReplayCache | None = None,
        config: PacketListenerConfig | None = None,
        dry_run: bool = False,
    ) -> None:
        """Initialize the TLS-guarded, HMAC-verified framed TCP packet listener."""
        self._secrets = _validate_hmac_secrets(secrets_by_id)
        if ssl_context is None:
            if not (allow_plaintext_loopback and host in _LOOPBACK_HOSTS):
                raise ValueError("TLS ssl_context is mandatory for TCP packet listeners outside loopback testing")
        else:
            if hasattr(ssl, "TLSVersion") and ssl_context.minimum_version < ssl.TLSVersion.TLSv1_2:
                ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2

        self._host = host
        self._port = port
        self._ssl_context = ssl_context
        self._pipeline_factory = pipeline_factory
        self._session_provider = session_provider
        self._authority_resolver = authority_resolver
        self._replay_cache = replay_cache or NonceReplayCache()
        self._config = config or PacketListenerConfig()
        if self._config.framing_mode not in {"ndjson", "length_prefixed"}:
            raise ValueError("framing_mode must be 'ndjson' or 'length_prefixed'")
        self._dry_run = dry_run
        self._conn_semaphore = asyncio.Semaphore(self._config.max_concurrent_connections)
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> tuple[str, int]:
        """Start listening and return the bound ``(host, port)``."""
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self._host,
            port=self._port,
            ssl=self._ssl_context,
            limit=self._config.max_packet_bytes + 1024,
        )
        sockets: Sequence[Any] = self._server.sockets or ()
        if not sockets:
            return self._host, self._port
        sockname = sockets[0].getsockname()
        return str(sockname[0]), int(sockname[1])

    async def stop(self) -> None:
        """Close the listener cleanly."""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _read_next_frame(self, reader: asyncio.StreamReader) -> bytes | None:
        if self._config.framing_mode == "length_prefixed":
            try:
                hdr = await asyncio.wait_for(reader.readexactly(4), timeout=self._config.idle_timeout_seconds)
            except asyncio.IncompleteReadError as exc:
                if not exc.partial:
                    return None
                raise PacketFramingError("truncated_length_prefix") from exc
            (frame_len,) = struct.unpack(">I", hdr)
            if frame_len == 0 or frame_len > self._config.max_packet_bytes:
                raise PacketFramingError("packet_exceeds_max_bytes")
            try:
                return await asyncio.wait_for(reader.readexactly(frame_len), timeout=self._config.idle_timeout_seconds)
            except asyncio.IncompleteReadError as exc:
                raise PacketFramingError("truncated_length_prefixed_frame") from exc

        line = await asyncio.wait_for(reader.readline(), timeout=self._config.idle_timeout_seconds)
        if not line:
            return None
        if len(line) > self._config.max_packet_bytes:
            raise PacketFramingError("packet_exceeds_max_bytes")
        return line.rstrip(b"\r\n")

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._conn_semaphore.locked():
            writer.close()
            await writer.wait_closed()
            return

        async with self._conn_semaphore:
            try:
                while True:
                    try:
                        frame = await self._read_next_frame(reader)
                    except asyncio.TimeoutError:
                        break
                    except PacketFramingError as exc:
                        err_resp = {"outcome": "quarantined", "quarantine_reason": exc.reason_code}
                        await self._write_ack(writer, err_resp)
                        break

                    if frame is None:
                        break
                    if not frame.strip():
                        continue

                    outcome_dict = self._process_frame_sync(frame)
                    await self._write_ack(writer, outcome_dict)
            finally:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()

    def _process_frame_sync(self, frame: bytes) -> dict[str, Any]:
        with contextlib.ExitStack() as stack:
            try:
                request, data_dict = _parse_signed_packet(
                    frame,
                    secrets_by_id=self._secrets,
                    replay_cache=self._replay_cache,
                    max_packet_bytes=self._config.max_packet_bytes,
                    replay_window_seconds=self._config.replay_window_seconds,
                )
                consume_nonce = stack.enter_context(reserve_hmac_envelope(request))
                key_id, data_bytes = request.source_id, request.payload_bytes
            except IngestionSecurityError as exc:
                _default_metrics_recorder("tcp_packet", "quarantined", exc.reason_code)
                return IngestionItemOutcome(
                    outcome="quarantined",
                    raw_packet_sha256=compute_raw_sha256(frame),
                    quarantine_reason=exc.reason_code,
                ).to_dict()

            authority_scope, authority_error = _resolve_listener_authority_scope(
                key_id=key_id,
                secret=self._secrets[key_id],
                dry_run=self._dry_run,
                authority_resolver=self._authority_resolver,
            )
            if authority_error is not None:
                _default_metrics_recorder("tcp_packet", "quarantined", authority_error)
                return IngestionItemOutcome(
                    outcome="quarantined",
                    raw_packet_sha256=compute_raw_sha256(data_bytes),
                    quarantine_reason=authority_error,
                ).to_dict()

            try:
                session = stack.enter_context(self._session_provider())
            except Exception:
                reason = "packet_session_unavailable"
                _default_metrics_recorder("tcp_packet", "quarantined", reason)
                outcome = IngestionItemOutcome(
                    outcome="quarantined",
                    raw_packet_sha256=compute_raw_sha256(data_bytes),
                    quarantine_reason=reason,
                )
                return outcome.to_dict()
            else:
                if not self._dry_run and session is None:
                    _default_metrics_recorder("tcp_packet", "quarantined", "invalid_packet_source_authority")
                    return IngestionItemOutcome(
                        outcome="quarantined",
                        raw_packet_sha256=compute_raw_sha256(data_bytes),
                        quarantine_reason="invalid_packet_source_authority",
                    ).to_dict()
                pipeline = self._pipeline_factory(session)
                if authority_scope is not None and authority_scope.tenant_id != pipeline.tenant_id:
                    _default_metrics_recorder("tcp_packet", "quarantined", "invalid_packet_source_authority")
                    return IngestionItemOutcome(
                        outcome="quarantined",
                        raw_packet_sha256=compute_raw_sha256(data_bytes),
                        quarantine_reason="invalid_packet_source_authority",
                    ).to_dict()
                proposer_ctx = build_proposer_authority_context(f"packet:{key_id}")
                try:
                    consume_nonce()
                except IngestionSecurityError as exc:
                    _default_metrics_recorder("tcp_packet", "quarantined", exc.reason_code)
                    outcome = IngestionItemOutcome(
                        outcome="quarantined",
                        raw_packet_sha256=compute_raw_sha256(data_bytes),
                        quarantine_reason=exc.reason_code,
                    )
                    return outcome.to_dict()
                outcome = pipeline.ingest_structured_record(
                    data_dict,
                    raw_bytes=data_bytes,
                    source_id=key_id,
                    transport="tcp_packet",
                    proposer_ctx=proposer_ctx,
                    session=None if self._dry_run else session,
                    authority_scope=authority_scope,
                    dry_run=self._dry_run,
                )
                return outcome.to_dict()

    async def _write_ack(self, writer: asyncio.StreamWriter, payload: Mapping[str, Any]) -> None:
        encoded = json.dumps(dict(payload), sort_keys=True, separators=(",", ":")).encode("utf-8")
        if self._config.framing_mode == "length_prefixed":
            writer.write(struct.pack(">I", len(encoded)) + encoded)
        else:
            writer.write(encoded + b"\n")
        await writer.drain()
