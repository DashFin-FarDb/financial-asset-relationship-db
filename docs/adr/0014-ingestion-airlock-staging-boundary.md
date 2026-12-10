# ADR 0014: Ingestion Airlock Staging Boundary

## Status

Accepted

## Date

2026-12-01

## Context

The FarDb Governed Relationship Assertion Contract
([`grac.v1`](../governance/governed-relationship-assertion-contract-v1.md), ratified in
[ADR 0008](./0008-governed-relationship-assertion-contract.md)) defines a frozen seven-table schema (`relationship_*`
in the `graph` ledger) for evidence-bound, bitemporal relationship history and deterministic graph projection.

Ingesting high-volume structured webhooks alongside unstructured or probabilistic inputs (such as HR transcripts or MCP
tool outputs) introduces three boundary tensions if pushed directly into `grac.v1`:

1. **Core Ledger Isolation:** Modifying `grac.v1` to carry ingestion-queue states (`ESCALATED`), fuzzy entity
   candidates, or raw payload bytes would cross the narrow core boundary. Invariant #5 excludes evidence bodies.
2. **Retention and erasure:** Accounting records and employee data require distinct retention schedules,
   access controls and erasure procedures. Each deployment assigns the schedule for its record class.
3. **Server-Side Approval Forgery:** Allowing the FastAPI runtime's ambient IAM role to invoke `kms:Sign` for
   human-in-the-loop (HITL) approvals would allow a compromised application process to forge a human reviewer's
   cryptographic sign-off without human interaction.

## Decision

FarDb adopts a standalone **Ingestion Airlock** upstream of `grac.v1` (epic `AR-STAGE7`, continuity commitment
`FPC-2026-12-01-AIRLOCK`) governed by four architectural constraints:

1. **Frozen `grac.v1` Boundary, Outbox Delivery & Two-Step Emission:**
   - The airlock owns all staging tables (`airlock_*`), triage routing, and HITL escalation states (`PROPOSED`,
     `ESCALATED`, `APPROVED_PENDING_EMIT`, `EMITTED`, `REJECTED`, `SUPERSEDED_STAGING`, `REVOKED_STAGING`).
   - Because `COORDINATION_DATABASE_URL` (`coordination` ledger) and `ASSET_GRAPH_DATABASE_URL` (`graph` ledger) may
     resolve to separate PostgreSQL databases, `airlock_*` tables hold no foreign keys into `relationship_*` and
     promote approved items via an idempotent two-step outbox handoff (`APPROVED_PENDING_EMIT -> EMITTED`).
   - Persist a stable tenant-scoped delivery key and immutable envelope digest before emission. On retry,
     look up the prior graph-side effect by the same key, verify digest and actor bindings, and acknowledge
     the staging outbox only after graph commit. A conflicting replay requires review.
   - Construct the existing EvidenceRecord with evidence_id, opaque source_ref, content_sha256, media_type,
     visibility, custody_id and recorded_at, plus applicable observation, licensing and reuse metadata.
     Submit the proposal under its authenticated upstream principal. Acceptance requires separately
     authorized reviewer determination by a principal distinct from the proposer. A system triage
     signature alone confers no determination authority.
   - Publish through the GRAC rebuild transaction that commits SUCCEEDED together with the unique
     revision publication row and its matching non-null execution identity.
2. **No-Alembic Dialect Parity (`postgresql` + `sqlite`):**
   - Hosted PostgreSQL DDL (`FORCE ROW LEVEL SECURITY`, `btree_gist` deferrable overlap exclusion, `pg_trgm` GIN
     indexes, append-only triggers, and least-privilege grants to `fardb_runtime_coordination`) is provisioned
     exclusively through immutable timestamped migrations under `supabase/ledgers/coordination/migrations/` and tracked
     in `supabase/ledger-profiles.json` per [ADR 0009](./0009-postgresql-migration-ledger-and-drift-contract.md) and
     [ADR 0010](./0010-historical-receipt-evidence-and-target-ledger-profiles.md). FastAPI runtime startup remains
     verify-only.
   - Local SQLite execution enforces equivalent invariants in Python, using `BEGIN IMMEDIATE` write serialization prior
     to half-open `[)` overlap checks, mandatory `tenant_id` predicates aligned with `api/tenant_context.py`,
     proposition-immutability guards, and a zero-dependency padded 3-gram Jaccard function matching `pg_trgm`.
3. **Airlock-Owned Evidence Vault & Domain Retention Partitioning:**
   - The airlock computes SHA-256 over raw wire bytes prior to parsing and writes payloads to an airlock-owned
     content-addressed vault. Namespace deduplication by tenant, retention class and erasure key scope.
     Use opaque references without subject identifiers. Assess linkability of retained references and digests.
   - For accounting records assigned the seven-year policy, compute the retain-until date in calendar
     years, accounting for leap years. Apply the approved class-specific schedule before locking bytes.
   - HR payloads use GOVERNANCE retention and tenant/subject-scoped encryption keys. Erasure procedures
     cover object versions, replicas, backups, derived data and retained metadata under applicable holds.
4. **Hybrid Signing Key Custody (`Ed25519`):**
   - High-throughput deterministic auto-commits sign canonical float-free payloads using a bounded-TTL cached
     `Ed25519` private key loaded from AWS Secrets Manager (`kid = sys-*`).
   - Low-throughput HITL approvals sign canonical payloads (`<= 4096` bytes) via remote AWS KMS
     `ECC_NIST_EDWARDS25519` (`ED25519_SHA_512`, `MessageType='RAW'`) using short-lived STS credentials obtained via
     `AssumeRoleWithWebIdentity` from the reviewer's hardware-MFA/WebAuthn OIDC token
     (`aws:PrincipalTag/reviewer_id` and `tenant_id`). The FastAPI ambient runtime role holds no `kms:Sign` grant on
     reviewer keys. A reviewer-controlled client exchanges its token directly and signs the exact tenant-bound
     decision, including a single-use challenge and expiry. The API receives the signed decision only,
     verifies its bindings, and atomically consumes the challenge.

### Claim discipline

| Artefact                                                                                                                                                                                                                               | Claim class after PRs `#2084`, `#2086`, `#2087`, `#2090` & `#2091`                       |
| :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :--------------------------------------------------------------------------------------- |
| ADR 0014 architecture decision                                                                                                                                                                                                         | **Accepted** (decision ratified)                                                         |
| Fail-closed Ingestion Airlock pipeline, versioned tenant-scoped hash-chained quarantine ledger, connectors, and REST/WS API (`src/ingestion/*`, `api/routers/ingestion.py`)                                                            | **`CURRENT`** (PR `#2084` `df525afaa`; tenant-isolated in PR `#2086` `4d10589e5` & PR `#2091` `a7f90426a`) |
| Standalone `airlock_staging_items` ORM (`AirlockBase`), pure I/O-free `outbox_emitter.py` (UUIDv8), SQLite/PostgreSQL `AirlockStagingRepository`, and FastAPI `/api/ingestion/staging*` routes (`src/ingestion/staging_*.py`, `outbox_emitter.py`, `api/routers/ingestion.py`) | **`CURRENT`** (PR `#2087` `8796d0179`; HTTP staging/decision/emit routes wired in PR `#2090` `717568c46`) |
| Hosted Supabase `coordination` ledger DDL migration, airlock-owned evidence vault, and AWS KMS/STS reviewer signing custody                                                                                                            | **`NEXT`** until implemented in bounded PR slices with exact-SHA CI and staging evidence |

## Consequences

### Positive

- `grac.v1` remains frozen, devoid of raw payload bytes, and insulated from probabilistic triage queues and webhook
  bursts.
- The coordination ledger separates staging schema ownership from graph schema ownership. Physical write isolation
  depends on separately provisioned database resources.
- Domain-partitioned vault retention allows distinct accounting retention and personal-data erasure procedures.
- Reviewer-scoped STS + KMS signing prevents server-initiated forgery of human approvals and records principal-tagged
  CloudTrail audit evidence.

### Negative

- Cross-boundary promotion (`coordination` -> `graph`) requires idempotent outbox retry semantics rather than a
  single-database transaction.
- Updating the `coordination` ledger requires regenerating normalized catalog digests in
  `supabase/ledger-profiles.json` and verifying `fardb_runtime_coordination` grants.
- Introducing `boto3` and direct `cryptography` pins requires an isolated dependency-alignment PR prior to AWS adapter
  slices.
- Reviewers resolving `ESCALATED` assertions must authenticate through a hardware-MFA/WebAuthn IdP configured for STS
  session-tag propagation.

## Non-goals

- Modifying any `grac.v1` table, lifecycle state, or `docs/governance/governed-relationship-assertion-contract-v1.md`
  in this ADR or downstream airlock slices.
- Claiming `CURRENT` runtime capability before implementation and exact-SHA verification.
- Registering new domain predicates in the `grac.v1` projector registry (requires its own bounded PR).
- Introducing runtime DDL or Alembic migrations.

## References

- [ADR 0007: Database authorization boundary](./0007-database-authorization-boundary.md)
- [ADR 0008: Governed Relationship Assertion Contract](./0008-governed-relationship-assertion-contract.md)
- [ADR 0009: PostgreSQL migration ledger and drift contract](./0009-postgresql-migration-ledger-and-drift-contract.md)
- [ADR 0010: Historical receipt evidence and target-ledger profiles](./0010-historical-receipt-evidence-and-target-ledger-profiles.md)
- [Governed Relationship Assertion Contract v1](../governance/governed-relationship-assertion-contract-v1.md)
- [Claims and truth policy](../strategy/claims-and-truth-policy.md)
