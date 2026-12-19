"""SSRF-hardened outbound REST/HTTP API pull connector integrated with ``ResilientIngestionAdapter``.

Enforces:
- Explicit HTTPS host allowlist + DNS private/loopback/link-local/metadata IP blocking.
- ``allow_redirects=False`` to block HTTP 301/302 redirect-based SSRF.
- Incremental response byte ceiling (``max_batch_bytes``) and strict connect/read timeouts.
- Circuit breaker, bounded exponential retries, and optional ``FreshnessSLA`` via ``ingestion_resilience.py``.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import certifi
import requests
import urllib3
from sqlalchemy.orm import Session

from src.data.ingestion_resilience import (
    FreshnessSLA,
    ProviderCircuitBreaker,
    RetryPolicy,
)
from src.data.resource_authority import ResourceAuthorityScope
from src.governance.relationship_assertion import AuthorityContext
from src.ingestion.pipeline import IngestionAirlockPipeline, IngestionBatchReport
from src.ingestion.security import (
    DEFAULT_MAX_BATCH_BYTES,
    PacketFramingError,
    SSRFBlockedError,
    is_json_batch_document,
    looks_like_ndjson,
    validate_outbound_url,
    validate_source_identifier,
)
from src.logic.reconciliation_engine import RebuildCancelledError

UTC = timezone.utc


@dataclass(frozen=True, slots=True)
class FetchedHTTPPayload:
    """Bounded raw bytes and content-type fetched from an allowlisted external endpoint."""

    raw_bytes: bytes
    content_type: str
    status_code: int


HttpTransportCallable = Callable[[str, Mapping[str, str], tuple[float, float], int], FetchedHTTPPayload]


def _fetch_from_pinned_address(
    *,
    address: str,
    port: int,
    scheme: str,
    ascii_host: str,
    target: str,
    request_headers: Mapping[str, str],
    timeout: tuple[float, float],
    max_bytes: int,
) -> FetchedHTTPPayload:
    """Open a single pinned connection to ``address`` while verifying TLS against ``ascii_host``."""
    pool: urllib3.HTTPConnectionPool
    if scheme == "https":
        pool = urllib3.HTTPSConnectionPool(
            address,
            port=port,
            cert_reqs="CERT_REQUIRED",
            ca_certs=certifi.where(),
            assert_hostname=ascii_host,
            server_hostname=ascii_host,
        )
    else:
        pool = urllib3.HTTPConnectionPool(address, port=port)
    try:
        resp = pool.urlopen(
            "GET",
            target,
            headers=request_headers,
            timeout=urllib3.Timeout(connect=timeout[0], read=timeout[1]),
            redirect=False,
            retries=False,
            preload_content=False,
        )
        try:
            if 300 <= resp.status < 400:
                raise SSRFBlockedError("outbound_redirect_forbidden")
            if resp.status >= 400:
                raise requests.HTTPError(f"HTTP status {resp.status}")

            chunks: list[bytes] = []
            total = 0
            for chunk in resp.stream(amt=16_384, decode_content=True):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise PacketFramingError("batch_exceeds_max_bytes", (f"max_batch_bytes:{max_bytes}",))
                chunks.append(chunk)

            content_type = (resp.headers.get("Content-Type") or "application/json").split(";", 1)[0].strip().lower()
            return FetchedHTTPPayload(
                raw_bytes=b"".join(chunks),
                content_type=content_type,
                status_code=int(resp.status),
            )
        finally:
            resp.close()
    finally:
        pool.close()


def _default_requests_transport(
    url: str,
    headers: Mapping[str, str],
    timeout: tuple[float, float],
    max_bytes: int,
) -> FetchedHTTPPayload:
    """Connect across vetted DNS addresses in order while retaining IDNA TLS hostname verification."""
    parsed = urlsplit(url)
    hostname = parsed.hostname
    if hostname is None:
        raise SSRFBlockedError("invalid_outbound_url")
    try:
        ascii_host = hostname.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise SSRFBlockedError("invalid_outbound_url") from exc

    resolved: list[Any] = []

    def capture_addresses(host: str, port: int, **kwargs: Any) -> list[Any]:
        addresses = socket.getaddrinfo(host, port, **kwargs)
        resolved.extend(addresses)
        return addresses

    # Validate the exact addresses used to connect, rather than relying on an earlier DNS lookup.
    validate_outbound_url(
        url,
        allowed_hosts=frozenset({hostname.lower(), ascii_host.lower()}),
        allow_http_loopback=parsed.scheme == "http",
        resolver=capture_addresses,
    )
    validated_addresses = list(dict.fromkeys(str(info[4][0]) for info in resolved))
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    host_header = f"[{ascii_host}]" if ":" in ascii_host and not ascii_host.startswith("[") else ascii_host
    if parsed.port is not None:
        host_header = f"{host_header}:{parsed.port}"
    request_headers = {key: value for key, value in headers.items() if key.lower() != "host"}
    request_headers["Host"] = host_header
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query

    last_conn_err: Exception | None = None
    for address in validated_addresses:
        try:
            return _fetch_from_pinned_address(
                address=address,
                port=port,
                scheme=parsed.scheme,
                ascii_host=ascii_host,
                target=target,
                request_headers=request_headers,
                timeout=timeout,
                max_bytes=max_bytes,
            )
        except (SSRFBlockedError, PacketFramingError, requests.HTTPError):
            raise
        except (urllib3.exceptions.HTTPError, OSError) as exc:
            last_conn_err = exc
            continue

    if last_conn_err is not None:
        raise last_conn_err
    raise SSRFBlockedError("outbound_dns_resolution_empty")


class ResilientGRACAPIConnector:
    """Pulls JSON or NDJSON assertion feeds from allowlisted external REST APIs into GRAC Airlock."""

    def __init__(
        self,
        *,
        provider_name: str,
        allowed_hosts: frozenset[str],
        pipeline: IngestionAirlockPipeline,
        circuit_breaker: ProviderCircuitBreaker | None = None,
        retry_policy: RetryPolicy | None = None,
        freshness_sla: FreshnessSLA | None = None,
        allow_http_loopback: bool = False,
        max_batch_bytes: int = DEFAULT_MAX_BATCH_BYTES,
        timeout: tuple[float, float] = (3.05, 10.0),
        transport_fn: HttpTransportCallable | None = None,
        dns_resolver: Callable[..., list[Any]] | None = None,
    ) -> None:
        """Initialize the SSRF-hardened REST API pull connector."""
        self.provider_name = validate_source_identifier(provider_name)
        self.allowed_hosts = frozenset(h.strip().lower() for h in allowed_hosts if h.strip())
        if not self.allowed_hosts:
            raise ValueError("allowed_hosts must contain at least one explicit hostname")
        self.pipeline = pipeline
        self.circuit_breaker = circuit_breaker or ProviderCircuitBreaker(self.provider_name)
        self.retry_policy = retry_policy or RetryPolicy()
        self.freshness_sla = freshness_sla
        self.allow_http_loopback = allow_http_loopback
        self.max_batch_bytes = max_batch_bytes
        self.timeout = timeout
        self._transport = transport_fn or _default_requests_transport
        self._dns_resolver = dns_resolver

    def pull_and_ingest(
        self,
        url: str,
        *,
        proposer_ctx: AuthorityContext,
        session: Session | None,
        authority_scope: ResourceAuthorityScope | None = None,
        headers: Mapping[str, str] | None = None,
        default_effective_from: datetime | None = None,
        dry_run: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> IngestionBatchReport:
        """Validate ``url`` against SSRF, fetch with circuit breaker & retries, and run GRAC Airlock."""
        self.pipeline._validate_authority_scope(  # noqa: SLF001
            authority_scope=authority_scope,
            proposer_ctx=proposer_ctx,
            session=None if dry_run else session,
            dry_run=dry_run,
        )
        validated_url = validate_outbound_url(
            url,
            allowed_hosts=self.allowed_hosts,
            allow_http_loopback=self.allow_http_loopback,
            resolver=self._dns_resolver,
        )

        safe_headers = {"Accept": "application/json, application/x-ndjson"}
        if headers:
            for k, v in headers.items():
                if "\r" in k or "\n" in k or "\r" in v or "\n" in v:
                    raise PacketFramingError("crlf_header_injection_forbidden")
                safe_headers[k] = v

        fetched = self._fetch_with_resilience(validated_url, safe_headers, cancel_event=cancel_event)
        raw = fetched.raw_bytes

        if fetched.content_type in {"application/x-ndjson", "application/jsonl"} or looks_like_ndjson(raw):
            return self.pipeline.ingest_ndjson_lines(
                raw.splitlines(),
                source_id=self.provider_name,
                transport="api_pull",
                proposer_ctx=proposer_ctx,
                session=None if dry_run else session,
                authority_scope=authority_scope,
                fallback_source_ref=validated_url,
                default_effective_from=default_effective_from,
                freshness_sla=self.freshness_sla,
                dry_run=dry_run,
            )

        if is_json_batch_document(raw):
            return self.pipeline.ingest_raw_json_batch(
                raw,
                source_id=self.provider_name,
                transport="api_pull",
                proposer_ctx=proposer_ctx,
                session=None if dry_run else session,
                authority_scope=authority_scope,
                fallback_source_ref=validated_url,
                default_effective_from=default_effective_from,
                freshness_sla=self.freshness_sla,
                dry_run=dry_run,
            )

        item = self.pipeline.ingest_raw_packet(
            raw,
            source_id=self.provider_name,
            transport="api_pull",
            proposer_ctx=proposer_ctx,
            session=None if dry_run else session,
            authority_scope=authority_scope,
            fallback_source_ref=validated_url,
            default_effective_from=default_effective_from,
            freshness_sla=self.freshness_sla,
            dry_run=dry_run,
        )
        return IngestionBatchReport(
            source_id=self.provider_name,
            transport="api_pull",
            total_count=1,
            proposed_count=1 if item.outcome == "proposed" else 0,
            idempotent_reuse_count=1 if item.outcome == "idempotent_reuse" else 0,
            dry_run_valid_count=1 if item.outcome == "dry_run_valid" else 0,
            quarantined_count=1 if item.outcome == "quarantined" else 0,
            items=(item,),
        )

    def _fetch_with_resilience(
        self,
        validated_url: str,
        headers: Mapping[str, str],
        *,
        cancel_event: threading.Event | None,
    ) -> FetchedHTTPPayload:
        last_exc: Exception | None = None
        for attempt in range(1, self.retry_policy.max_attempts + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise RebuildCancelledError("API pull cancelled")
            self.circuit_breaker.before_call()
            try:
                result = self._transport(validated_url, headers, self.timeout, self.max_batch_bytes)
            except (SSRFBlockedError, PacketFramingError):
                self.circuit_breaker.record_failure()
                raise
            except Exception as exc:  # pylint: disable=broad-exception-caught
                last_exc = exc
                state = self.circuit_breaker.record_failure()
                if state.value == "open" or attempt >= self.retry_policy.max_attempts:
                    raise
                delay = self.retry_policy.delay_for_attempt(attempt)
                if delay > 0:
                    if cancel_event is not None:
                        if cancel_event.wait(timeout=delay):
                            raise RebuildCancelledError("API pull cancelled during backoff") from exc
                    else:
                        time.sleep(delay)
                continue
            self.circuit_breaker.record_success()
            return result

        if last_exc is not None:  # pragma: no cover
            raise last_exc
        raise RuntimeError("Outbound API pull failed")  # pragma: no cover
