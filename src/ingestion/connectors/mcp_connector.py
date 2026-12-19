"""Model Context Protocol (MCP) pull connector with sanitized environment and SSRF confinement.

Supports pulling dirty or structured relationship observations from:
- Allowlisted MCP tool invocations (``call_tool``)
- Allowlisted MCP resources (``read_resource``)

Security invariants:
- Subprocess ``stdio`` MCP servers receive ONLY a scrubbed minimal environment allowlist — host
  ``SECRET_KEY``, ``DATABASE_URL``, ``POSTGRES_URL``, and ``*TOKEN*``/``*SECRET*`` variables are stripped.
- Remote HTTP/SSE MCP servers must pass ``validate_outbound_url`` (HTTPS + host allowlist + non-private IP).
- Tool/resource outputs are treated as untrusted bytes and routed strictly through ``IngestionAirlockPipeline``.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from src.data.resource_authority import ResourceAuthorityScope
from src.governance.relationship_assertion import AuthorityContext
from src.ingestion.pipeline import IngestionAirlockPipeline, IngestionBatchReport
from src.ingestion.security import (
    DEFAULT_MAX_BATCH_BYTES,
    IngestionSecurityError,
    PacketFramingError,
    is_json_batch_document,
    looks_like_ndjson,
    validate_outbound_url,
    validate_source_identifier,
)

SAFE_STDIO_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "TMPDIR",
        "PYTHONPATH",
        "VIRTUAL_ENV",
    }
)


def build_sanitized_stdio_env(
    base_env: Mapping[str, str] | None = None,
    *,
    extra_allowed_keys: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Return a minimal environment dictionary stripped of all host credentials and DB URLs."""
    source = os.environ if base_env is None else base_env
    allowed_upper = {k.upper() for k in (SAFE_STDIO_ENV_ALLOWLIST | extra_allowed_keys)}
    forbidden_substrings = ("SECRET", "TOKEN", "PASSWORD", "PASSWD", "DATABASE_URL", "POSTGRES", "API_KEY", "PRIVATE")

    scrubbed: dict[str, str] = {}
    for key, val in source.items():
        upper = key.upper()
        if any(sub in upper for sub in forbidden_substrings):
            continue
        if upper in allowed_upper:
            scrubbed[key] = str(val)
    return scrubbed


def validate_allowlisted_stdio_command(
    command: str,
    *,
    allowed_executables: frozenset[str],
) -> str:
    """Verify an MCP ``stdio`` executable matches an explicit operator allowlist without shell metacharacters."""
    cleaned = (command or "").strip()
    if not cleaned or any(ch in cleaned for ch in (";", "&", "|", "`", "$", "\n", "\r", "\x00")):
        raise PacketFramingError("invalid_mcp_stdio_command")
    if cleaned not in allowed_executables:
        raise PacketFramingError("mcp_stdio_command_not_allowlisted")
    return cleaned


def _extract_mcp_text_payload(result: Any, *, max_bytes: int) -> bytes:
    """Extract UTF-8 payload bytes from MCP ``CallToolResult`` or ``ReadResourceResult`` shapes."""
    if getattr(result, "isError", False) is True or getattr(result, "is_error", False) is True:
        raise PacketFramingError("mcp_tool_error_result")
    if isinstance(result, Mapping) and (result.get("isError") is True or result.get("is_error") is True):
        raise PacketFramingError("mcp_tool_error_result")
    if isinstance(result, bytes):
        raw = result
    elif isinstance(result, str):
        raw = result.encode("utf-8")
    else:
        contents = getattr(result, "contents", None) or getattr(result, "content", None)
        if contents is None and isinstance(result, (list, tuple)):
            contents = result[0] if isinstance(result, tuple) and result else result
        if not contents:
            raise PacketFramingError("empty_mcp_payload")
        parts: list[str] = []
        for item in contents:
            if isinstance(item, str):
                parts.append(item)
            elif hasattr(item, "text") and item.text is not None:
                parts.append(str(item.text))
            elif hasattr(item, "content") and isinstance(item.content, str):
                parts.append(item.content)
        raw = "\n".join(parts).encode("utf-8")

    if not raw:
        raise PacketFramingError("empty_mcp_payload")
    if len(raw) > max_bytes:
        raise PacketFramingError("batch_exceeds_max_bytes", (f"max_batch_bytes:{max_bytes}",))
    return raw


class GRACMCPPullConnector:
    """Ingests structured or messy records from an MCP ``ClientSession`` into GRAC Airlock."""

    def __init__(
        self,
        *,
        source_id: str,
        pipeline: IngestionAirlockPipeline,
        allowed_remote_hosts: frozenset[str] = frozenset(),
        max_batch_bytes: int = DEFAULT_MAX_BATCH_BYTES,
    ) -> None:
        """Initialize the Model Context Protocol pull connector."""
        self.source_id = validate_source_identifier(source_id)
        self.pipeline = pipeline
        self.allowed_remote_hosts = frozenset(h.strip().lower() for h in allowed_remote_hosts if h.strip())
        self.max_batch_bytes = max_batch_bytes

    def validate_remote_mcp_url(
        self,
        server_url: str,
        *,
        allow_http_loopback: bool = False,
        dns_resolver: Callable[..., list[Any]] | None = None,
    ) -> str:
        """Validate a remote HTTP/SSE MCP server URL against SSRF and private IP ranges."""
        return validate_outbound_url(
            server_url,
            allowed_hosts=self.allowed_remote_hosts,
            allow_http_loopback=allow_http_loopback,
            resolver=dns_resolver,
        )

    async def pull_resource_and_ingest(
        self,
        mcp_session: Any,
        resource_uri: str,
        *,
        proposer_ctx: AuthorityContext,
        db_session: Session | None,
        authority_scope: ResourceAuthorityScope | None = None,
        default_effective_from: datetime | None = None,
        dry_run: bool = False,
    ) -> IngestionBatchReport:
        """Read ``resource_uri`` from an active MCP session and route output through GRAC Airlock."""
        self.pipeline._validate_authority_scope(  # noqa: SLF001
            authority_scope=authority_scope,
            proposer_ctx=proposer_ctx,
            session=None if dry_run else db_session,
            dry_run=dry_run,
        )
        uri_clean = (resource_uri or "").strip()
        if not uri_clean or len(uri_clean) > 1024:
            raise PacketFramingError("invalid_mcp_resource_uri")
        result = await mcp_session.read_resource(uri_clean)
        raw_bytes = _extract_mcp_text_payload(result, max_bytes=self.max_batch_bytes)
        return self._ingest_extracted_bytes(
            raw_bytes,
            source_ref=f"mcp://{self.source_id}/resource/{uri_clean}",
            proposer_ctx=proposer_ctx,
            db_session=db_session,
            authority_scope=authority_scope,
            default_effective_from=default_effective_from,
            dry_run=dry_run,
        )

    async def call_tool_and_ingest(
        self,
        mcp_session: Any,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        proposer_ctx: AuthorityContext,
        db_session: Session | None,
        authority_scope: ResourceAuthorityScope | None = None,
        default_effective_from: datetime | None = None,
        dry_run: bool = False,
    ) -> IngestionBatchReport:
        """Invoke ``tool_name`` on an active MCP session and route output through GRAC Airlock."""
        self.pipeline._validate_authority_scope(  # noqa: SLF001
            authority_scope=authority_scope,
            proposer_ctx=proposer_ctx,
            session=None if dry_run else db_session,
            dry_run=dry_run,
        )
        safe_tool = validate_source_identifier(tool_name)
        result = await mcp_session.call_tool(safe_tool, dict(arguments or {}))
        raw_bytes = _extract_mcp_text_payload(result, max_bytes=self.max_batch_bytes)
        return self._ingest_extracted_bytes(
            raw_bytes,
            source_ref=f"mcp://{self.source_id}/tool/{safe_tool}",
            proposer_ctx=proposer_ctx,
            db_session=db_session,
            authority_scope=authority_scope,
            default_effective_from=default_effective_from,
            dry_run=dry_run,
        )

    def _ingest_extracted_bytes(
        self,
        raw_bytes: bytes,
        *,
        source_ref: str,
        proposer_ctx: AuthorityContext,
        db_session: Session | None,
        authority_scope: ResourceAuthorityScope | None,
        default_effective_from: datetime | None,
        dry_run: bool,
    ) -> IngestionBatchReport:
        if is_json_batch_document(raw_bytes):
            return self.pipeline.ingest_raw_json_batch(
                raw_bytes,
                source_id=self.source_id,
                transport="mcp_pull",
                proposer_ctx=proposer_ctx,
                session=None if dry_run else db_session,
                authority_scope=authority_scope,
                fallback_source_ref=source_ref,
                default_effective_from=default_effective_from,
                dry_run=dry_run,
            )

        lines = [line for line in raw_bytes.splitlines() if line.strip()]
        if looks_like_ndjson(raw_bytes):
            return self.pipeline.ingest_ndjson_lines(
                lines,
                source_id=self.source_id,
                transport="mcp_pull",
                proposer_ctx=proposer_ctx,
                session=None if dry_run else db_session,
                authority_scope=authority_scope,
                fallback_source_ref=source_ref,
                default_effective_from=default_effective_from,
                dry_run=dry_run,
            )

        item = self.pipeline.ingest_raw_packet(
            raw_bytes,
            source_id=self.source_id,
            transport="mcp_pull",
            proposer_ctx=proposer_ctx,
            session=None if dry_run else db_session,
            authority_scope=authority_scope,
            fallback_source_ref=source_ref,
            default_effective_from=default_effective_from,
            dry_run=dry_run,
        )
        return IngestionBatchReport(
            source_id=self.source_id,
            transport="mcp_pull",
            total_count=1,
            proposed_count=1 if item.outcome == "proposed" else 0,
            idempotent_reuse_count=1 if item.outcome == "idempotent_reuse" else 0,
            dry_run_valid_count=1 if item.outcome == "dry_run_valid" else 0,
            quarantined_count=1 if item.outcome == "quarantined" else 0,
            items=(item,),
        )


__all__ = [
    "GRACMCPPullConnector",
    "IngestionSecurityError",
    "SAFE_STDIO_ENV_ALLOWLIST",
    "build_sanitized_stdio_env",
    "validate_allowlisted_stdio_command",
]
