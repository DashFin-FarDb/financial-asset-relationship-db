"""Pure, deterministic ADR 0014 two-step outbox state machine and delivery verifier.

This module is strictly algorithmic and I/O-free (no ``os``, ``subprocess``, or
``socket`` imports). It owns:

- The ADR 0014 airlock staging lifecycle vocabulary and legal transition matrix.
- Canonical, domain-separated SHA-256 envelope digest computation.
- Deterministic tenant-scoped assertion ID derivation for idempotent GRAC v1 handoff.
- Proposer-vs-reviewer separation-of-duty validation.
- Two-step outbox emission planning (``APPROVED_PENDING_EMIT -> EMITTED``) and
  conflicting-replay detection.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

AirlockStagingState = Literal[
    "PROPOSED",
    "ESCALATED",
    "APPROVED_PENDING_EMIT",
    "EMITTED",
    "REJECTED",
    "SUPERSEDED_STAGING",
    "REVOKED_STAGING",
]

AIRLOCK_STAGING_STATES: tuple[AirlockStagingState, ...] = (
    "PROPOSED",
    "ESCALATED",
    "APPROVED_PENDING_EMIT",
    "EMITTED",
    "REJECTED",
    "SUPERSEDED_STAGING",
    "REVOKED_STAGING",
)

INITIAL_STAGING_STATES: frozenset[AirlockStagingState] = frozenset({"PROPOSED", "ESCALATED"})

TERMINAL_STAGING_STATES: frozenset[AirlockStagingState] = frozenset(
    {"EMITTED", "REJECTED", "SUPERSEDED_STAGING", "REVOKED_STAGING"}
)

ALLOWED_STAGING_TRANSITIONS: Mapping[AirlockStagingState, frozenset[AirlockStagingState]] = {
    "PROPOSED": frozenset(
        {
            "ESCALATED",
            "APPROVED_PENDING_EMIT",
            "REJECTED",
            "SUPERSEDED_STAGING",
            "REVOKED_STAGING",
        }
    ),
    "ESCALATED": frozenset(
        {
            "APPROVED_PENDING_EMIT",
            "REJECTED",
            "SUPERSEDED_STAGING",
            "REVOKED_STAGING",
        }
    ),
    "APPROVED_PENDING_EMIT": frozenset(
        {
            "EMITTED",
            "REVOKED_STAGING",
            "SUPERSEDED_STAGING",
        }
    ),
    "EMITTED": frozenset(),
    "REJECTED": frozenset(),
    "SUPERSEDED_STAGING": frozenset(),
    "REVOKED_STAGING": frozenset(),
}

ENVELOPE_DIGEST_DOMAIN = "fardb.airlock.envelope.v1"
ASSERTION_ID_DOMAIN = "fardb.airlock.grac.assertion_id.v1"

_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")

OutboxPlanAction = Literal["emit", "idempotent_ack", "already_emitted"]

__all__ = [
    "AIRLOCK_STAGING_STATES",
    "ALLOWED_STAGING_TRANSITIONS",
    "ASSERTION_ID_DOMAIN",
    "ENVELOPE_DIGEST_DOMAIN",
    "INITIAL_STAGING_STATES",
    "TERMINAL_STAGING_STATES",
    "AirlockStagingState",
    "OutboxAuthorityError",
    "OutboxConflictError",
    "OutboxEmissionPlan",
    "OutboxEmitterError",
    "OutboxEnvelope",
    "OutboxPlanAction",
    "OutboxTransitionError",
    "OutboxValidationError",
    "compute_envelope_digest",
    "derive_deterministic_assertion_id",
    "plan_two_step_emission",
    "validate_reviewer_separation",
    "validate_sha256_hex",
    "validate_staging_transition",
    "verify_idempotent_delivery",
]


class OutboxEmitterError(Exception):
    """Base error for ADR 0014 airlock outbox state-machine failures."""


class OutboxValidationError(OutboxEmitterError):
    """Raised when envelope fields or digests violate structural invariants."""


class OutboxTransitionError(OutboxEmitterError):
    """Raised when a staging state transition is outside the ADR 0014 matrix."""


class OutboxAuthorityError(OutboxEmitterError):
    """Raised when proposer/reviewer separation or actor binding fails."""


class OutboxConflictError(OutboxEmitterError):
    """Raised when a delivery key is replayed with a mismatched digest or actor."""


@dataclass(frozen=True, slots=True)
class OutboxEnvelope:
    """Immutable snapshot of a staged item evaluated by the outbox state machine."""

    tenant_id: str
    delivery_key: str
    envelope_digest_sha256: str
    raw_packet_sha256: str
    source_id: str
    actor_id: str
    state: AirlockStagingState
    reviewer_id: str | None = None
    emitted_assertion_id: str | None = None


@dataclass(frozen=True, slots=True)
class OutboxEmissionPlan:
    """Deterministic two-step outbox emission decision."""

    action: OutboxPlanAction
    tenant_id: str
    delivery_key: str
    envelope_digest_sha256: str
    target_assertion_id: str
    from_state: AirlockStagingState
    to_state: AirlockStagingState
    proposer_actor_id: str
    reviewer_actor_id: str


def validate_sha256_hex(value: str, field_name: str) -> str:
    """Validate that ``value`` is a lowercase 64-character SHA-256 hex string."""
    if not isinstance(value, str) or len(value) != 64 or any(ch not in _HEX_CHARS for ch in value):
        raise OutboxValidationError(f"{field_name} must be a 64-character lowercase hex SHA-256 digest")
    return value


def _require_non_empty(value: str, field_name: str) -> str:
    """Validate and return a stripped non-empty string field."""
    if not isinstance(value, str) or not value.strip():
        raise OutboxValidationError(f"{field_name} must be a non-empty string")
    return value.strip()


def compute_envelope_digest(
    *,
    tenant_id: str,
    delivery_key: str,
    raw_packet_sha256: str,
    source_id: str,
    actor_id: str,
    payload_metadata_json: str,
) -> str:
    """Compute a deterministic domain-separated SHA-256 digest for a staging envelope."""
    canonical_payload = {
        "actor_id": _require_non_empty(actor_id, "actor_id"),
        "delivery_key": _require_non_empty(delivery_key, "delivery_key"),
        "domain": ENVELOPE_DIGEST_DOMAIN,
        "payload_metadata_json": payload_metadata_json,
        "raw_packet_sha256": validate_sha256_hex(raw_packet_sha256, "raw_packet_sha256"),
        "source_id": _require_non_empty(source_id, "source_id"),
        "tenant_id": _require_non_empty(tenant_id, "tenant_id"),
    }
    encoded = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def derive_deterministic_assertion_id(tenant_id: str, delivery_key: str) -> str:
    """Derive a stable 36-char RFC 9562 UUIDv8 assertion ID from ``(tenant_id, delivery_key)``."""
    clean_tenant = _require_non_empty(tenant_id, "tenant_id")
    clean_key = _require_non_empty(delivery_key, "delivery_key")
    payload = json.dumps(
        {
            "delivery_key": clean_key,
            "domain": ASSERTION_ID_DOMAIN,
            "tenant_id": clean_tenant,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    digest = bytearray(hashlib.sha256(payload).digest()[:16])
    # Set RFC 9562 version 8 (custom SHA-256 hash) and variant 1 bits for canonical UUID formatting.
    digest[6] = (digest[6] & 0x0F) | 0x80
    digest[8] = (digest[8] & 0x3F) | 0x80
    hex_str = bytes(digest).hex()
    return f"{hex_str[0:8]}-{hex_str[8:12]}-{hex_str[12:16]}-{hex_str[16:20]}-{hex_str[20:32]}"


def validate_staging_transition(from_state: AirlockStagingState, to_state: AirlockStagingState) -> None:
    """Validate that ``from_state -> to_state`` is allowed by the ADR 0014 matrix."""
    if from_state not in ALLOWED_STAGING_TRANSITIONS:
        raise OutboxTransitionError(f"unknown staging state: {from_state!r}")
    if to_state not in ALLOWED_STAGING_TRANSITIONS:
        raise OutboxTransitionError(f"unknown target staging state: {to_state!r}")
    if to_state not in ALLOWED_STAGING_TRANSITIONS[from_state]:
        raise OutboxTransitionError(f"illegal airlock staging transition: {from_state} -> {to_state}")


def validate_reviewer_separation(proposer_id: str, reviewer_id: str) -> None:
    """Enforce ADR 0014 separation of duty: reviewer must be distinct from proposer."""
    clean_proposer = _require_non_empty(proposer_id, "proposer_id")
    if not isinstance(reviewer_id, str) or not reviewer_id.strip():
        raise OutboxAuthorityError("reviewer_id must be a non-empty principal distinct from proposer_id")
    clean_reviewer = reviewer_id.strip()
    if clean_reviewer == clean_proposer:
        raise OutboxAuthorityError(
            f"reviewer_id ({clean_reviewer!r}) must be distinct from proposer_id ({clean_proposer!r})"
        )


def verify_idempotent_delivery(
    existing: OutboxEnvelope,
    *,
    tenant_id: str,
    delivery_key: str,
    envelope_digest_sha256: str,
    raw_packet_sha256: str,
    actor_id: str,
) -> Literal["idempotent_match"]:
    """Verify an existing delivery matches digest, raw packet hash, and actor bindings.

    Raises ``OutboxConflictError`` on any conflicting replay.
    """
    validate_sha256_hex(envelope_digest_sha256, "envelope_digest_sha256")
    validate_sha256_hex(raw_packet_sha256, "raw_packet_sha256")
    if existing.tenant_id != tenant_id or existing.delivery_key != delivery_key:
        raise OutboxConflictError("delivery key lookup mismatch across tenant or key boundary")
    if existing.envelope_digest_sha256 != envelope_digest_sha256:
        raise OutboxConflictError(
            f"conflicting replay for delivery_key={delivery_key!r}: envelope digest mismatch "
            f"(stored={existing.envelope_digest_sha256}, incoming={envelope_digest_sha256})"
        )
    if existing.raw_packet_sha256 != raw_packet_sha256:
        raise OutboxConflictError(f"conflicting replay for delivery_key={delivery_key!r}: raw_packet_sha256 mismatch")
    if existing.actor_id != actor_id:
        raise OutboxConflictError(
            f"conflicting replay for delivery_key={delivery_key!r}: actor_id mismatch "
            f"(stored={existing.actor_id!r}, incoming={actor_id!r})"
        )
    return "idempotent_match"


def plan_two_step_emission(
    envelope: OutboxEnvelope,
    *,
    expected_digest_sha256: str | None = None,
    existing_graph_assertion_id: str | None = None,
) -> OutboxEmissionPlan:
    """Compute the deterministic two-step emission plan for an airlock envelope."""
    validate_sha256_hex(envelope.envelope_digest_sha256, "envelope_digest_sha256")
    validate_sha256_hex(envelope.raw_packet_sha256, "raw_packet_sha256")

    if expected_digest_sha256 is not None:
        validate_sha256_hex(expected_digest_sha256, "expected_digest_sha256")
        if expected_digest_sha256 != envelope.envelope_digest_sha256:
            raise OutboxConflictError(
                f"envelope digest mismatch for delivery_key={envelope.delivery_key!r}: "
                f"expected={expected_digest_sha256}, stored={envelope.envelope_digest_sha256}"
            )

    if envelope.state != "EMITTED":
        validate_staging_transition(envelope.state, "EMITTED")

    if envelope.reviewer_id is None:
        raise OutboxAuthorityError("emission requires an authorized reviewer_id distinct from proposer")
    validate_reviewer_separation(envelope.actor_id, envelope.reviewer_id)

    deterministic_id = derive_deterministic_assertion_id(envelope.tenant_id, envelope.delivery_key)

    if envelope.state == "EMITTED":
        if not envelope.emitted_assertion_id:
            raise OutboxConflictError("EMITTED staging item is missing emitted_assertion_id")
        if envelope.emitted_assertion_id != deterministic_id:
            raise OutboxConflictError(
                f"EMITTED staging item emitted_assertion_id {envelope.emitted_assertion_id!r} "
                f"conflicts with deterministic delivery target {deterministic_id!r}"
            )
        if existing_graph_assertion_id is not None and existing_graph_assertion_id != envelope.emitted_assertion_id:
            raise OutboxConflictError(
                f"graph assertion_id {existing_graph_assertion_id!r} conflicts with "
                f"emitted_assertion_id {envelope.emitted_assertion_id!r}"
            )
        return OutboxEmissionPlan(
            action="already_emitted",
            tenant_id=envelope.tenant_id,
            delivery_key=envelope.delivery_key,
            envelope_digest_sha256=envelope.envelope_digest_sha256,
            target_assertion_id=envelope.emitted_assertion_id,
            from_state="EMITTED",
            to_state="EMITTED",
            proposer_actor_id=envelope.actor_id,
            reviewer_actor_id=envelope.reviewer_id,
        )

    if existing_graph_assertion_id is not None:
        if existing_graph_assertion_id != deterministic_id:
            raise OutboxConflictError(
                f"existing graph assertion_id {existing_graph_assertion_id!r} conflicts with "
                f"deterministic delivery target {deterministic_id!r}"
            )
        return OutboxEmissionPlan(
            action="idempotent_ack",
            tenant_id=envelope.tenant_id,
            delivery_key=envelope.delivery_key,
            envelope_digest_sha256=envelope.envelope_digest_sha256,
            target_assertion_id=existing_graph_assertion_id,
            from_state=envelope.state,
            to_state="EMITTED",
            proposer_actor_id=envelope.actor_id,
            reviewer_actor_id=envelope.reviewer_id,
        )

    return OutboxEmissionPlan(
        action="emit",
        tenant_id=envelope.tenant_id,
        delivery_key=envelope.delivery_key,
        envelope_digest_sha256=envelope.envelope_digest_sha256,
        target_assertion_id=deterministic_id,
        from_state=envelope.state,
        to_state="EMITTED",
        proposer_actor_id=envelope.actor_id,
        reviewer_actor_id=envelope.reviewer_id,
    )
