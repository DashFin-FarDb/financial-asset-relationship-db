"""Unified GRAC Ingestion Airlock pipeline shared across HTTP, Webhook, WebSocket, TCP/UDP, API/MCP, and CLI.

Guarantees:
1. Pre-normalization SHA-256 digesting of raw ingress bytes (zero evidence body custody).
2. Deterministic messy-data normalization and 4-tier integer-bp entity resolution.
3. Fail-closed Quarantine Receipt emission on security, contract, date, or entity ambiguity errors.
4. Strict GRAC v1 authority compliance: emits ``Proposed`` assertions + ``EvidenceRecord`` + ``EvidenceLink``
   under an explicit ``proposer`` ``AuthorityContext`` (never self-accepting or writing read-model edges).
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy.orm import Session

from src.data.ingestion_resilience import FreshnessSLA
from src.data.resource_authority import (
    ResourceAccessDeniedError,
    ResourceAuthorityConflictError,
    ResourceAuthorityScope,
    require_verified_authority_scope,
)
from src.data.resource_authority_db_models import RESOURCE_CLASS_TENANT_PRIVATE
from src.data.scoped_assertion_repository import (
    ScopedAssertionRepository,
    ScopedIngestProposalRequest,
)
from src.governance.relationship_assertion import (
    AssertionProposal,
    AuthorityContext,
    EvidenceRecord,
    RelationshipAssertionError,
)
from src.governance.relationship_assertion_contract import CONTRACT_VERSION
from src.ingestion.entity_resolver import (
    CONFIDENCE_TYPE_RESOLUTION,
    DeterministicEntityResolver,
    EntityCandidateScore,
    EntityResolutionFailure,
)
from src.ingestion.normalizer import DirtyRecordNormalizer, NormalizationFailure
from src.ingestion.quarantine import (
    DEFAULT_TENANT_ID,
    QuarantineLedger,
    QuarantineReceipt,
    _normalize_tenant_id,
)
from src.ingestion.security import (
    DEFAULT_MAX_BATCH_BYTES,
    DEFAULT_MAX_BATCH_RECORDS,
    DEFAULT_MAX_JSON_DEPTH,
    DEFAULT_MAX_PACKET_BYTES,
    IngestionSecurityError,
    PacketFramingError,
    assert_no_embedded_credentials,
    canonicalize_record_bytes,
    compute_raw_sha256,
    decode_strict_utf8_no_nulls,
    parse_untrusted_json_batch,
    parse_untrusted_json_packet,
    validate_source_identifier,
)

UTC = timezone.utc
GRAC_INGEST_ASSERTION_NAMESPACE: UUID = uuid5(NAMESPACE_URL, "https://dashfin.fardb/grac/v1/ingestion/assertion")
GRAC_INGEST_EVIDENCE_NAMESPACE: UUID = uuid5(NAMESPACE_URL, "https://dashfin.fardb/grac/v1/ingestion/evidence")
GRAC_INGEST_ASSERTION_NAMESPACE_V2: UUID = uuid5(NAMESPACE_URL, "https://dashfin.fardb/grac/v2/ingestion/assertion")
GRAC_INGEST_EVIDENCE_NAMESPACE_V2: UUID = uuid5(NAMESPACE_URL, "https://dashfin.fardb/grac/v2/ingestion/evidence")

ItemOutcomeKind = Literal["proposed", "idempotent_reuse", "dry_run_valid", "quarantined"]


@dataclass(frozen=True, slots=True)
class IngestionItemOutcome:
    """Per-packet / per-record outcome produced by ``IngestionAirlockPipeline``."""

    outcome: ItemOutcomeKind
    raw_packet_sha256: str
    assertion_id: str | None = None
    evidence_id: str | None = None
    subject_id: str | None = None
    object_id: str | None = None
    predicate_id: str | None = None
    confidence_bp: int | None = None
    confidence_method: str | None = None
    quarantine_receipt_id: str | None = None
    quarantine_reason: str | None = None
    header_repairs: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize item outcome to a clean JSON-compatible dict."""
        return {
            "assertion_id": self.assertion_id,
            "confidence_bp": self.confidence_bp,
            "confidence_method": self.confidence_method,
            "evidence_id": self.evidence_id,
            "header_repairs": list(self.header_repairs),
            "object_id": self.object_id,
            "outcome": self.outcome,
            "predicate_id": self.predicate_id,
            "quarantine_reason": self.quarantine_reason,
            "quarantine_receipt_id": self.quarantine_receipt_id,
            "raw_packet_sha256": self.raw_packet_sha256,
            "subject_id": self.subject_id,
        }


@dataclass(frozen=True, slots=True)
class IngestionBatchReport:
    """Aggregate report across a batch, NDJSON stream, API/MCP pull, or CLI run."""

    source_id: str
    transport: str
    total_count: int
    proposed_count: int
    idempotent_reuse_count: int
    dry_run_valid_count: int
    quarantined_count: int
    items: tuple[IngestionItemOutcome, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize batch report to a deterministic JSON-compatible dict."""
        return {
            "dry_run_valid_count": self.dry_run_valid_count,
            "idempotent_reuse_count": self.idempotent_reuse_count,
            "items": [item.to_dict() for item in self.items],
            "proposed_count": self.proposed_count,
            "quarantined_count": self.quarantined_count,
            "source_id": self.source_id,
            "total_count": self.total_count,
            "transport": self.transport,
        }


def build_proposer_authority_context(
    actor_id: str,
    *,
    correlation_id: str | None = None,
) -> AuthorityContext:
    """Build a strictly least-privilege ``proposer`` GRAC ``AuthorityContext``."""
    return AuthorityContext(
        actor_id=actor_id,
        roles=frozenset({"proposer"}),
        policy_version=CONTRACT_VERSION,
        correlation_id=correlation_id,
    )


def derive_deterministic_assertion_id(proposer_actor_id: str, proposal_fields: Mapping[str, Any]) -> str:
    """Derive a 36-char UUIDv5 ``assertion_id`` binding proposer + canonical proposition fields."""
    canonical = json.dumps(
        {"actor_id": proposer_actor_id, "proposal": dict(proposal_fields)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return str(uuid5(GRAC_INGEST_ASSERTION_NAMESPACE, canonical))


def derive_deterministic_evidence_id(evidence_fields: Mapping[str, Any]) -> str:
    """Derive a 36-char UUIDv5 ``evidence_id`` binding all 9 immutable evidence identity fields."""
    canonical = json.dumps(
        dict(evidence_fields),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return str(uuid5(GRAC_INGEST_EVIDENCE_NAMESPACE, canonical))


def _require_tenant_private_scope(
    authority_scope: ResourceAuthorityScope,
    *,
    reverify: bool = True,
) -> ResourceAuthorityScope:
    """Ensure direct ingestion ID derivation and persistence use a T2-verified tenant-private scope."""
    if not isinstance(authority_scope, ResourceAuthorityScope):
        raise ResourceAccessDeniedError("Durable ingestion requires a verified tenant-private ResourceAuthorityScope")
    if authority_scope.resource_class != RESOURCE_CLASS_TENANT_PRIVATE or authority_scope.tenant_id is None:
        raise ResourceAccessDeniedError("Resource access denied")
    return require_verified_authority_scope(authority_scope, reverify=reverify)


def derive_scoped_assertion_id(
    authority_scope: ResourceAuthorityScope,
    proposer_actor_id: str,
    proposal_fields: Mapping[str, Any],
) -> str:
    """Derive a V2 tenant-namespaced UUIDv5 ``assertion_id`` for private direct ingestion."""
    scope = _require_tenant_private_scope(authority_scope, reverify=False)
    canonical = json.dumps(
        {
            "actor_id": proposer_actor_id,
            "proposal": dict(proposal_fields),
            "resource_class": scope.resource_class,
            "tenant_id": scope.tenant_id,
            "version": "v2",
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return str(uuid5(GRAC_INGEST_ASSERTION_NAMESPACE_V2, canonical))


def derive_scoped_evidence_id(
    authority_scope: ResourceAuthorityScope,
    evidence_fields: Mapping[str, Any],
) -> str:
    """Derive a V2 tenant-namespaced UUIDv5 ``evidence_id`` for private direct ingestion."""
    scope = _require_tenant_private_scope(authority_scope, reverify=False)
    canonical = json.dumps(
        {
            "evidence": dict(evidence_fields),
            "resource_class": scope.resource_class,
            "tenant_id": scope.tenant_id,
            "version": "v2",
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return str(uuid5(GRAC_INGEST_EVIDENCE_NAMESPACE_V2, canonical))


def _default_metrics_recorder(transport: str, outcome: str, reason: str) -> None:
    """Best-effort hook into Prometheus counters when ``api.metrics`` is loaded."""
    try:
        from api.metrics import record_grac_ingestion_packet

        record_grac_ingestion_packet(transport=transport, outcome=outcome, reason=reason)
    except Exception:  # pragma: no cover - standalone CLI without api package metrics
        return


def _default_duration_observer(transport: str, duration_seconds: float) -> None:
    try:
        from api.metrics import observe_grac_ingestion_duration

        observe_grac_ingestion_duration(transport=transport, duration_seconds=duration_seconds)
    except Exception:  # pragma: no cover
        return


class IngestionAirlockPipeline:
    """Stateless, thread-safe orchestrator converting untrusted dirty inputs into GRAC proposals."""

    def __init__(
        self,
        *,
        entity_resolver: DeterministicEntityResolver,
        normalizer: DirtyRecordNormalizer | None = None,
        quarantine_ledger: QuarantineLedger | None = None,
        max_packet_bytes: int = DEFAULT_MAX_PACKET_BYTES,
        max_batch_bytes: int = DEFAULT_MAX_BATCH_BYTES,
        max_batch_records: int = DEFAULT_MAX_BATCH_RECORDS,
        max_json_depth: int = DEFAULT_MAX_JSON_DEPTH,
        allow_fuzzy: bool = True,
        tenant_id: str = DEFAULT_TENANT_ID,
        metrics_recorder: Callable[[str, str, str], None] | None = None,
        duration_observer: Callable[[str, float], None] | None = None,
    ) -> None:
        """Initialize the GRAC Ingestion Airlock pipeline orchestrator."""
        self.entity_resolver = entity_resolver
        self.normalizer = normalizer or DirtyRecordNormalizer()
        self.quarantine_ledger = quarantine_ledger or QuarantineLedger()
        self.max_packet_bytes = max_packet_bytes
        self.max_batch_bytes = max_batch_bytes
        self.max_batch_records = max_batch_records
        self.max_json_depth = max_json_depth
        self.allow_fuzzy = allow_fuzzy
        self.tenant_id = _normalize_tenant_id(tenant_id)
        self._record_metric = metrics_recorder or _default_metrics_recorder
        self._observe_duration = duration_observer or _default_duration_observer

    def _validate_authority_scope(
        self,
        *,
        authority_scope: ResourceAuthorityScope | None,
        proposer_ctx: AuthorityContext,
        session: Session | None,
        dry_run: bool,
    ) -> ResourceAuthorityScope | None:
        """Fail closed before parsing or quarantine when durable ingestion lacks authority or a DB session."""
        if dry_run:
            if authority_scope is None:
                return None
            scope = _require_tenant_private_scope(authority_scope)
            if scope.tenant_id != self.tenant_id:
                raise ResourceAccessDeniedError("Resource access denied")
            scope.require_principal(proposer_ctx.actor_id)
            return scope

        if authority_scope is None:
            raise ResourceAccessDeniedError(
                "Durable ingestion requires a verified tenant-private ResourceAuthorityScope"
            )
        scope = _require_tenant_private_scope(authority_scope)
        if scope.tenant_id != self.tenant_id:
            raise ResourceAccessDeniedError("Resource access denied")
        scope.require_principal(proposer_ctx.actor_id)
        if session is None:
            raise ResourceAccessDeniedError(
                "Durable ingestion requires an active database session (set dry_run=True for non-durable validation)"
            )
        return scope

    def _quarantine(
        self,
        *,
        source_id: str,
        transport: str,
        raw_packet_sha256: str,
        reason_code: str,
        diagnostics: Sequence[str] = (),
        candidates: Sequence[EntityCandidateScore] = (),
        dry_run: bool = False,
    ) -> IngestionItemOutcome:
        target_ledger = QuarantineLedger() if dry_run else self.quarantine_ledger
        receipt: QuarantineReceipt = target_ledger.record(
            source_id=source_id,
            transport=transport,
            raw_packet_sha256=raw_packet_sha256,
            reason_code=reason_code,
            diagnostics=diagnostics,
            candidates=candidates,
            tenant_id=self.tenant_id,
        )
        self._record_metric(transport, "quarantined", receipt.reason_code)
        return IngestionItemOutcome(
            outcome="quarantined",
            raw_packet_sha256=raw_packet_sha256,
            quarantine_receipt_id=receipt.receipt_id,
            quarantine_reason=receipt.reason_code,
        )

    def ingest_raw_packet(
        self,
        raw_bytes: bytes,
        *,
        source_id: str,
        transport: str,
        proposer_ctx: AuthorityContext,
        session: Session | None,
        authority_scope: ResourceAuthorityScope | None = None,
        media_type: str = "application/json",
        fallback_source_ref: str | None = None,
        default_effective_from: datetime | None = None,
        freshness_sla: FreshnessSLA | None = None,
        dry_run: bool = False,
    ) -> IngestionItemOutcome:
        """Process one raw byte packet end-to-end; never raises on untrusted data errors."""
        verified_scope = self._validate_authority_scope(
            authority_scope=authority_scope,
            proposer_ctx=proposer_ctx,
            session=session,
            dry_run=dry_run,
        )
        raw_sha256 = compute_raw_sha256(raw_bytes)
        try:
            safe_source = validate_source_identifier(source_id)
        except IngestionSecurityError as exc:
            return self._quarantine(
                source_id="invalid_source",
                transport=transport,
                raw_packet_sha256=raw_sha256,
                reason_code=exc.reason_code,
                diagnostics=exc.diagnostics,
                dry_run=dry_run,
            )

        try:
            parsed_dict = parse_untrusted_json_packet(
                raw_bytes,
                max_bytes=self.max_packet_bytes,
                max_depth=self.max_json_depth,
            )
        except IngestionSecurityError as exc:
            return self._quarantine(
                source_id=safe_source,
                transport=transport,
                raw_packet_sha256=raw_sha256,
                reason_code=exc.reason_code,
                diagnostics=exc.diagnostics,
                dry_run=dry_run,
            )

        return self._process_parsed_record(
            parsed_dict,
            raw_sha256=raw_sha256,
            source_id=safe_source,
            transport=transport,
            proposer_ctx=proposer_ctx,
            session=session,
            authority_scope=verified_scope,
            media_type=media_type,
            fallback_source_ref=fallback_source_ref or f"grac-airlock://{transport}/{safe_source}/{raw_sha256[:16]}",
            default_effective_from=default_effective_from,
            freshness_sla=freshness_sla,
            dry_run=dry_run,
        )

    def ingest_structured_record(
        self,
        record: Mapping[str, Any],
        *,
        raw_bytes: bytes | None = None,
        source_id: str,
        transport: str,
        proposer_ctx: AuthorityContext,
        session: Session | None,
        authority_scope: ResourceAuthorityScope | None = None,
        media_type: str = "application/json",
        fallback_source_ref: str | None = None,
        default_effective_from: datetime | None = None,
        freshness_sla: FreshnessSLA | None = None,
        dry_run: bool = False,
    ) -> IngestionItemOutcome:
        """Process a pre-parsed dict (e.g. CSV row or validated JSON batch element) fail-closed."""
        verified_scope = self._validate_authority_scope(
            authority_scope=authority_scope,
            proposer_ctx=proposer_ctx,
            session=session,
            dry_run=dry_run,
        )
        try:
            safe_source = validate_source_identifier(source_id)
            if not isinstance(record, Mapping):
                raise PacketFramingError("batch_item_must_be_object")
            record_dict = dict(record)
            assert_no_embedded_credentials(record_dict)
            effective_bytes = raw_bytes if raw_bytes is not None else canonicalize_record_bytes(record_dict)
            if len(effective_bytes) > self.max_packet_bytes:
                raise PacketFramingError("packet_exceeds_max_bytes")
            raw_sha256 = compute_raw_sha256(effective_bytes)
        except UnicodeEncodeError:
            fallback_bytes = raw_bytes if raw_bytes is not None else b""
            return self._quarantine(
                source_id=source_id[:32] if source_id else "invalid_source",
                transport=transport,
                raw_packet_sha256=compute_raw_sha256(fallback_bytes),
                reason_code="invalid_unicode_surrogate",
                dry_run=dry_run,
            )
        except IngestionSecurityError as exc:
            fallback_bytes = raw_bytes if raw_bytes is not None else b""
            return self._quarantine(
                source_id=source_id[:32] if source_id else "invalid_source",
                transport=transport,
                raw_packet_sha256=compute_raw_sha256(fallback_bytes),
                reason_code=exc.reason_code,
                diagnostics=exc.diagnostics,
                dry_run=dry_run,
            )

        return self._process_parsed_record(
            record_dict,
            raw_sha256=raw_sha256,
            source_id=safe_source,
            transport=transport,
            proposer_ctx=proposer_ctx,
            session=session,
            authority_scope=verified_scope,
            media_type=media_type,
            fallback_source_ref=fallback_source_ref or f"grac-airlock://{transport}/{safe_source}/{raw_sha256[:16]}",
            default_effective_from=default_effective_from,
            freshness_sla=freshness_sla,
            dry_run=dry_run,
        )

    @staticmethod
    def _evaluate_freshness_sla(observed_at: datetime | None, freshness_sla: FreshnessSLA | None) -> str:
        """Return a quarantine reason code when ``observed_at`` violates ``freshness_sla``, else empty string."""
        if freshness_sla is None:
            return ""
        if observed_at is None:
            return "missing_observed_at_for_freshness"
        age_seconds = (datetime.now(tz=UTC) - observed_at).total_seconds()
        if age_seconds > freshness_sla.max_staleness_seconds:
            return "stale_observation"
        if age_seconds < -freshness_sla.max_future_skew_seconds:
            return "future_observation"
        return ""

    def _persist_proposal_and_evidence(
        self,
        *,
        session: Session,
        authority_scope: ResourceAuthorityScope,
        proposal: AssertionProposal,
        proposer_ctx: AuthorityContext,
        evidence_id: str,
        legacy_assertion_id: str | None,
        legacy_evidence_id: str | None,
        raw_sha256: str,
        media_type: str,
        custody_id: str,
        normalized: Any,
    ) -> tuple[bool, str, str | None]:
        """Atomically persist/reuse a tenant-private proposal and evidence via ``ScopedAssertionRepository``."""
        scoped_repo = ScopedAssertionRepository(session, authority_scope)
        candidate_event_id = str(uuid4())
        evidence_rec = EvidenceRecord(
            evidence_id=evidence_id,
            source_ref=normalized.source_ref,
            content_sha256=raw_sha256,
            media_type=media_type[:128],
            visibility=normalized.visibility,
            custody_id=custody_id,
            recorded_at=datetime.now(tz=UTC),
            observed_at=normalized.observed_at,
            issued_at=normalized.issued_at,
        )
        persisted_assertion, propose_event, persisted_evidence, _link = scoped_repo.propose_with_evidence(
            ScopedIngestProposalRequest(
                proposal=proposal,
                ctx=proposer_ctx,
                evidence=evidence_rec,
                polarity=normalized.polarity,
                legacy_assertion_id=legacy_assertion_id,
                legacy_evidence_id=legacy_evidence_id,
                event_id=candidate_event_id,
            )
        )
        idempotent_reuse = propose_event.event_id != candidate_event_id
        linked_evidence_id = persisted_evidence.evidence_id if persisted_evidence is not None else None
        return idempotent_reuse, persisted_assertion.assertion_id, linked_evidence_id

    @staticmethod
    def _derive_candidate_proposal_and_ids(
        *,
        authority_scope: ResourceAuthorityScope | None,
        proposer_actor_id: str,
        normalized: Any,
        subject_id: str,
        object_id: str,
        combined_bp: int,
        combined_method: str,
        raw_sha256: str,
        media_type: str,
        custody_id: str,
    ) -> tuple[AssertionProposal, str, str, str]:
        """Build the canonical candidate AssertionProposal and deterministic V1/V2 IDs."""
        spec = normalized.predicate_spec
        proposition_text = (
            normalized.proposition or f"Ingested proposition: {subject_id} relates to {object_id} via {spec.id}"
        )
        proposal_identity_fields = {
            "confidence_bp": combined_bp,
            "confidence_method": combined_method,
            "confidence_status": "assessed",
            "confidence_type": CONFIDENCE_TYPE_RESOLUTION,
            "effective_from": normalized.effective_from.isoformat(),
            "effective_to": normalized.effective_to.isoformat() if normalized.effective_to else None,
            "method_id": normalized.method_id,
            "object_id": object_id,
            "predicate_id": spec.id,
            "proposition": proposition_text,
            "subject_id": subject_id,
        }
        evidence_identity_fields = {
            "content_sha256": raw_sha256,
            "custody_id": custody_id,
            "issued_at": normalized.issued_at.isoformat() if normalized.issued_at else None,
            "licensing": None,
            "media_type": media_type[:128],
            "observed_at": normalized.observed_at.isoformat() if normalized.observed_at else None,
            "reuse_policy": None,
            "source_ref": normalized.source_ref,
            "visibility": normalized.visibility,
        }
        legacy_assertion_id = derive_deterministic_assertion_id(proposer_actor_id, proposal_identity_fields)
        legacy_evidence_id = derive_deterministic_evidence_id(evidence_identity_fields)
        if authority_scope is not None:
            assertion_id = derive_scoped_assertion_id(authority_scope, proposer_actor_id, proposal_identity_fields)
            evidence_id = derive_scoped_evidence_id(authority_scope, evidence_identity_fields)
        else:
            assertion_id = legacy_assertion_id
            evidence_id = legacy_evidence_id
        proposal = AssertionProposal(
            assertion_id=assertion_id,
            predicate_id=spec.id,
            subject_id=subject_id,
            object_id=object_id,
            method_id=normalized.method_id,
            proposition=proposition_text,
            effective_from=normalized.effective_from,
            confidence_status="assessed",
            confidence_bp=combined_bp,
            confidence_type=CONFIDENCE_TYPE_RESOLUTION,
            confidence_method=combined_method,
            effective_to=normalized.effective_to,
        )
        return proposal, evidence_id, legacy_assertion_id, legacy_evidence_id

    def _process_parsed_record(
        self,
        parsed_dict: Mapping[str, Any],
        *,
        raw_sha256: str,
        source_id: str,
        transport: str,
        proposer_ctx: AuthorityContext,
        session: Session | None,
        authority_scope: ResourceAuthorityScope | None,
        media_type: str,
        fallback_source_ref: str,
        default_effective_from: datetime | None,
        freshness_sla: FreshnessSLA | None,
        dry_run: bool,
    ) -> IngestionItemOutcome:
        try:
            normalized = self.normalizer.normalize(
                parsed_dict,
                fallback_source_ref=fallback_source_ref,
                default_effective_from=default_effective_from,
            )
            # Normalization can join characters that previously obscured a credential.
            assert_no_embedded_credentials(
                [normalized.raw_subject, normalized.raw_object, normalized.proposition, normalized.source_ref]
            )
        except (NormalizationFailure, IngestionSecurityError) as exc:
            return self._quarantine(
                source_id=source_id,
                transport=transport,
                raw_packet_sha256=raw_sha256,
                reason_code=exc.reason_code,
                diagnostics=exc.diagnostics,
                dry_run=dry_run,
            )
        except UnicodeEncodeError:
            return self._quarantine(
                source_id=source_id,
                transport=transport,
                raw_packet_sha256=raw_sha256,
                reason_code="invalid_unicode_surrogate",
                dry_run=dry_run,
            )

        freshness_reason = self._evaluate_freshness_sla(normalized.observed_at, freshness_sla)
        if freshness_reason:
            return self._quarantine(
                source_id=source_id,
                transport=transport,
                raw_packet_sha256=raw_sha256,
                reason_code=freshness_reason,
                dry_run=dry_run,
            )

        spec = normalized.predicate_spec
        try:
            subj_match = self.entity_resolver.resolve(
                normalized.raw_subject,
                slot="subject",
                required_type=spec.subject_type,
                allow_fuzzy=self.allow_fuzzy,
            )
            obj_match = self.entity_resolver.resolve(
                normalized.raw_object,
                slot="object",
                required_type=spec.object_type,
                allow_fuzzy=self.allow_fuzzy,
            )
        except EntityResolutionFailure as exc:
            return self._quarantine(
                source_id=source_id,
                transport=transport,
                raw_packet_sha256=raw_sha256,
                reason_code=exc.reason_code,
                diagnostics=(f"slot:{exc.slot}",),
                candidates=exc.candidates,
                dry_run=dry_run,
            )

        subject_id = subj_match.entity.entity_id
        object_id = obj_match.entity.entity_id
        if subject_id == object_id:
            return self._quarantine(
                source_id=source_id,
                transport=transport,
                raw_packet_sha256=raw_sha256,
                reason_code="self_referential_subject_object",
                dry_run=dry_run,
            )

        combined_bp = min(subj_match.confidence_bp, obj_match.confidence_bp)
        combined_method = (
            subj_match.confidence_method
            if subj_match.confidence_bp <= obj_match.confidence_bp
            else obj_match.confidence_method
        )
        custody_id = f"airlock:{source_id}"[:128]
        try:
            proposal, evidence_id, legacy_assertion_id, legacy_evidence_id = self._derive_candidate_proposal_and_ids(
                authority_scope=authority_scope,
                proposer_actor_id=proposer_ctx.actor_id,
                normalized=normalized,
                subject_id=subject_id,
                object_id=object_id,
                combined_bp=combined_bp,
                combined_method=combined_method,
                raw_sha256=raw_sha256,
                media_type=media_type,
                custody_id=custody_id,
            )
        except UnicodeEncodeError:
            return self._quarantine(
                source_id=source_id,
                transport=transport,
                raw_packet_sha256=raw_sha256,
                reason_code="invalid_unicode_surrogate",
                dry_run=dry_run,
            )

        if dry_run or session is None:
            self._record_metric(transport, "dry_run_valid", "ok")
            return IngestionItemOutcome(
                outcome="dry_run_valid",
                raw_packet_sha256=raw_sha256,
                assertion_id=proposal.assertion_id,
                evidence_id=evidence_id,
                subject_id=subject_id,
                object_id=object_id,
                predicate_id=spec.id,
                confidence_bp=combined_bp,
                confidence_method=combined_method,
                header_repairs=normalized.header_repairs,
            )

        if authority_scope is None:
            raise ResourceAccessDeniedError(
                "Durable ingestion requires a verified tenant-private ResourceAuthorityScope"
            )

        try:
            idempotent_reuse, persisted_assertion_id, linked_evidence_id = self._persist_proposal_and_evidence(
                session=session,
                authority_scope=authority_scope,
                proposal=proposal,
                proposer_ctx=proposer_ctx,
                evidence_id=evidence_id,
                legacy_assertion_id=legacy_assertion_id,
                legacy_evidence_id=legacy_evidence_id,
                raw_sha256=raw_sha256,
                media_type=media_type,
                custody_id=custody_id,
                normalized=normalized,
            )
        except ResourceAuthorityConflictError:
            return self._quarantine(
                source_id=source_id,
                transport=transport,
                raw_packet_sha256=raw_sha256,
                reason_code="resource_authority_conflict",
                diagnostics=(),
                dry_run=dry_run,
            )
        except RelationshipAssertionError as exc:
            return self._quarantine(
                source_id=source_id,
                transport=transport,
                raw_packet_sha256=raw_sha256,
                reason_code="grac_domain_rejection",
                diagnostics=(f"error:{type(exc).__name__}",),
                dry_run=dry_run,
            )

        outcome_kind: ItemOutcomeKind = "idempotent_reuse" if idempotent_reuse else "proposed"
        self._record_metric(transport, outcome_kind, "ok")
        return IngestionItemOutcome(
            outcome=outcome_kind,
            raw_packet_sha256=raw_sha256,
            assertion_id=persisted_assertion_id,
            evidence_id=linked_evidence_id,
            subject_id=subject_id,
            object_id=object_id,
            predicate_id=spec.id,
            confidence_bp=combined_bp,
            confidence_method=combined_method,
            header_repairs=normalized.header_repairs,
        )

    def ingest_raw_json_batch(
        self,
        raw_bytes: bytes,
        *,
        source_id: str,
        transport: str,
        proposer_ctx: AuthorityContext,
        session: Session | None,
        authority_scope: ResourceAuthorityScope | None = None,
        fallback_source_ref: str | None = None,
        default_effective_from: datetime | None = None,
        freshness_sla: FreshnessSLA | None = None,
        dry_run: bool = False,
    ) -> IngestionBatchReport:
        """Parse and process a JSON batch body (array or ``{"records": [...]}``) into a report."""
        verified_scope = self._validate_authority_scope(
            authority_scope=authority_scope,
            proposer_ctx=proposer_ctx,
            session=session,
            dry_run=dry_run,
        )
        started = time.monotonic()
        try:
            safe_source = validate_source_identifier(source_id)
            items_with_bytes = parse_untrusted_json_batch(
                raw_bytes,
                max_batch_bytes=self.max_batch_bytes,
                max_packet_bytes=self.max_packet_bytes,
                max_records=self.max_batch_records,
                max_depth=self.max_json_depth,
            )
        except IngestionSecurityError as exc:
            outcome = self._quarantine(
                source_id=source_id[:32] if source_id else "invalid_source",
                transport=transport,
                raw_packet_sha256=compute_raw_sha256(raw_bytes),
                reason_code=exc.reason_code,
                diagnostics=exc.diagnostics,
                dry_run=dry_run,
            )
            self._observe_duration(transport, time.monotonic() - started)
            return self._summarize_outcomes(source_id or "invalid_source", transport, (outcome,))

        outcomes: list[IngestionItemOutcome] = []
        for idx, (item_bytes, item_dict) in enumerate(items_with_bytes):
            ref = f"{fallback_source_ref}#item={idx}" if fallback_source_ref else None
            outcomes.append(
                self.ingest_structured_record(
                    item_dict,
                    raw_bytes=item_bytes,
                    source_id=safe_source,
                    transport=transport,
                    proposer_ctx=proposer_ctx,
                    session=session,
                    authority_scope=verified_scope,
                    media_type="application/json",
                    fallback_source_ref=ref,
                    default_effective_from=default_effective_from,
                    freshness_sla=freshness_sla,
                    dry_run=dry_run,
                )
            )

        self._observe_duration(transport, time.monotonic() - started)
        return self._summarize_outcomes(safe_source, transport, outcomes)

    def ingest_ndjson_lines(
        self,
        raw_lines: Sequence[bytes],
        *,
        source_id: str,
        transport: str,
        proposer_ctx: AuthorityContext,
        session: Session | None,
        authority_scope: ResourceAuthorityScope | None = None,
        fallback_source_ref: str | None = None,
        default_effective_from: datetime | None = None,
        freshness_sla: FreshnessSLA | None = None,
        dry_run: bool = False,
    ) -> IngestionBatchReport:
        """Process bounded NDJSON byte lines (each line hashed before parsing/normalization)."""
        verified_scope = self._validate_authority_scope(
            authority_scope=authority_scope,
            proposer_ctx=proposer_ctx,
            session=session,
            dry_run=dry_run,
        )
        started = time.monotonic()
        non_empty = [line for line in raw_lines if line.strip()]
        if not non_empty:
            outcome = self._quarantine(
                source_id=source_id[:32] if source_id else "invalid_source",
                transport=transport,
                raw_packet_sha256=compute_raw_sha256(b""),
                reason_code="empty_ndjson_stream",
                dry_run=dry_run,
            )
            self._observe_duration(transport, time.monotonic() - started)
            return self._summarize_outcomes(source_id or "invalid_source", transport, (outcome,))

        if len(non_empty) > self.max_batch_records:
            outcome = self._quarantine(
                source_id=source_id[:32] if source_id else "invalid_source",
                transport=transport,
                raw_packet_sha256=compute_raw_sha256(b"\n".join(non_empty[:8])),
                reason_code="batch_exceeds_max_records",
                diagnostics=(f"max_records:{self.max_batch_records}",),
                dry_run=dry_run,
            )
            self._observe_duration(transport, time.monotonic() - started)
            return self._summarize_outcomes(source_id or "invalid_source", transport, (outcome,))

        outcomes: list[IngestionItemOutcome] = []
        for idx, raw_line in enumerate(non_empty):
            # Strip trailing CR/LF framing delimiter while hashing exact record frame bytes
            framed_bytes = raw_line.rstrip(b"\r\n")
            ref = f"{fallback_source_ref}#line={idx + 1}" if fallback_source_ref else None
            outcomes.append(
                self.ingest_raw_packet(
                    framed_bytes,
                    source_id=source_id,
                    transport=transport,
                    proposer_ctx=proposer_ctx,
                    session=session,
                    authority_scope=verified_scope,
                    media_type="application/x-ndjson",
                    fallback_source_ref=ref,
                    default_effective_from=default_effective_from,
                    freshness_sla=freshness_sla,
                    dry_run=dry_run,
                )
            )

        self._observe_duration(transport, time.monotonic() - started)
        return self._summarize_outcomes(source_id, transport, outcomes)

    @staticmethod
    def _parse_csv_rows(csv_text: str, max_records: int) -> tuple[str | None, list[tuple[dict[str, Any], bytes]]]:
        """Parse CSV text into ``(error_reason, [(row_dict, raw_row_bytes), ...])``."""
        import csv
        import io

        reader = csv.DictReader(io.StringIO(csv_text, newline=""))
        try:
            fieldnames = reader.fieldnames
        except csv.Error:
            return "malformed_csv", []
        if not fieldnames:
            return "missing_csv_headers", []
        if len(set(fieldnames)) != len(fieldnames):
            return "duplicate_csv_headers", []

        raw_lines = io.StringIO(csv_text, newline="").readlines()
        previous_line = reader.line_num
        rows: list[tuple[dict[str, Any], bytes]] = []
        try:
            for row in reader:
                if None in row or any(v is None for k, v in row.items() if k is not None):
                    return "malformed_csv", []
                row_bytes = "".join(raw_lines[previous_line : reader.line_num]).encode("utf-8")
                previous_line = reader.line_num
                rows.append(({str(k): v for k, v in row.items() if k is not None}, row_bytes))
                if len(rows) > max_records:
                    break
        except csv.Error:
            return "malformed_csv", []
        if not rows:
            return "empty_batch_records", []
        return None, rows

    def ingest_csv_bytes(
        self,
        raw_csv_bytes: bytes,
        *,
        source_id: str,
        transport: str,
        proposer_ctx: AuthorityContext,
        session: Session | None,
        authority_scope: ResourceAuthorityScope | None = None,
        fallback_source_ref: str | None = None,
        default_effective_from: datetime | None = None,
        dry_run: bool = False,
    ) -> IngestionBatchReport:
        """Parse and ingest a messy CSV payload (hashing each raw CSV row line before normalization)."""
        verified_scope = self._validate_authority_scope(
            authority_scope=authority_scope,
            proposer_ctx=proposer_ctx,
            session=session,
            dry_run=dry_run,
        )
        started = time.monotonic()
        if not raw_csv_bytes or len(raw_csv_bytes) > self.max_batch_bytes:
            reason = "empty_batch" if not raw_csv_bytes else "batch_exceeds_max_bytes"
            outcome = self._quarantine(
                source_id=source_id[:32] if source_id else "invalid_source",
                transport=transport,
                raw_packet_sha256=compute_raw_sha256(raw_csv_bytes or b""),
                reason_code=reason,
                dry_run=dry_run,
            )
            self._observe_duration(transport, time.monotonic() - started)
            return self._summarize_outcomes(source_id or "invalid_source", transport, (outcome,))

        try:
            safe_source = validate_source_identifier(source_id)
            csv_text = decode_strict_utf8_no_nulls(raw_csv_bytes)
        except IngestionSecurityError as exc:
            outcome = self._quarantine(
                source_id=source_id[:32] if source_id else "invalid_source",
                transport=transport,
                raw_packet_sha256=compute_raw_sha256(raw_csv_bytes),
                reason_code=exc.reason_code,
                diagnostics=exc.diagnostics,
                dry_run=dry_run,
            )
            self._observe_duration(transport, time.monotonic() - started)
            return self._summarize_outcomes(source_id or "invalid_source", transport, (outcome,))

        csv_err, rows = self._parse_csv_rows(csv_text, self.max_batch_records)
        if csv_err is not None:
            outcome = self._quarantine(
                source_id=safe_source,
                transport=transport,
                raw_packet_sha256=compute_raw_sha256(raw_csv_bytes),
                reason_code=csv_err,
                dry_run=dry_run,
            )
            self._observe_duration(transport, time.monotonic() - started)
            return self._summarize_outcomes(safe_source, transport, (outcome,))
        if len(rows) > self.max_batch_records:
            outcome = self._quarantine(
                source_id=safe_source,
                transport=transport,
                raw_packet_sha256=compute_raw_sha256(raw_csv_bytes),
                reason_code="batch_exceeds_max_records",
                diagnostics=(f"max_records:{self.max_batch_records}",),
                dry_run=dry_run,
            )
            self._observe_duration(transport, time.monotonic() - started)
            return self._summarize_outcomes(safe_source, transport, (outcome,))

        outcomes: list[IngestionItemOutcome] = []
        for idx, (clean_row, row_bytes) in enumerate(rows):
            ref = f"{fallback_source_ref}#row={idx + 1}" if fallback_source_ref else None
            outcomes.append(
                self.ingest_structured_record(
                    clean_row,
                    raw_bytes=row_bytes,
                    source_id=safe_source,
                    transport=transport,
                    proposer_ctx=proposer_ctx,
                    session=session,
                    authority_scope=verified_scope,
                    media_type="text/csv",
                    fallback_source_ref=ref,
                    default_effective_from=default_effective_from,
                    dry_run=dry_run,
                )
            )

        self._observe_duration(transport, time.monotonic() - started)
        return self._summarize_outcomes(safe_source, transport, outcomes)

    @staticmethod
    def _summarize_outcomes(
        source_id: str,
        transport: str,
        outcomes: Sequence[IngestionItemOutcome],
    ) -> IngestionBatchReport:
        items = tuple(outcomes)
        proposed = sum(1 for item in items if item.outcome == "proposed")
        reused = sum(1 for item in items if item.outcome == "idempotent_reuse")
        dry_valid = sum(1 for item in items if item.outcome == "dry_run_valid")
        quarantined = sum(1 for item in items if item.outcome == "quarantined")
        return IngestionBatchReport(
            source_id=source_id,
            transport=transport,
            total_count=len(items),
            proposed_count=proposed,
            idempotent_reuse_count=reused,
            dry_run_valid_count=dry_valid,
            quarantined_count=quarantined,
            items=items,
        )
