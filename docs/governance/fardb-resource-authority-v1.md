# FarDb resource authority v1

**Decision status:** Maintainer-ratified, 2026-12-15; repository review and merge pending.
**Capability status:** NEXT. No runtime enforcement, migration, promotion, or deployment is certified by this decision.
**Decision scope:** Production hardening PR 2/14, Stage C1.

## 1. Authority and purpose

This is the normative specification for FarDb resource access and disclosure once merged.
It complements [ADR 0007](../adr/0007-database-authorization-boundary.md),
[ADR 0008](../adr/0008-governed-relationship-assertion-contract.md),
[ADR 0014](../adr/0014-ingestion-airlock-staging-boundary.md), the
[frozen GRAC v1 contract](governed-relationship-assertion-contract-v1.md), and the
[canonical operating authority](state-machine-and-operating-authority.md).
It does not amend those contracts. If implementation requires a conflicting decision, stop for formal review.

FarDb determines who may access a resource. GRAC determines whether a lifecycle determination is valid.
AGC verifies a scoped evidence claim. Passing one layer does not imply passing another.
FastAPI remains the production ingress, Next.js the client, and Gradio non-production.
No client receives direct database authority.

The need is established by PR [#2142](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2142).
At main `bb2a8c11bd7c49d72ba187e6f971edbbe5d1b6bb`, the source lacks resource ownership checks.
At Stage B head `ae3cb48ce5a0f7a9715bb1bd5501676eaee42c3d`, an independent reviewer recorded
10 passed and 3 intentionally failed tests: correctly authenticated foreign-tenant acceptance, retraction,
and dual-principal supersession each returned HTTP 200 and changed durable state.
All same-tenant controls and existing tests passed. These results are historical reproduction evidence,
not evidence of remediation.

## 2. Fixed decisions

| ID     | Decision                                                                                     |
| ------ | -------------------------------------------------------------------------------------------- |
| C1-D01 | Add a FarDb-owned assertion resource authority registry in the graph ledger.                 |
| C1-D02 | Absence of a registry row represents unresolved ownership, never shared or default tenant.   |
| C1-D03 | Direct reads and approved published explanations obey distinct disclosure policies.          |
| C1-D04 | Add a separate immutable evidence resource authority registry.                               |
| C1-D05 | Couple resource binding to creation in one graph transaction; preserve frozen GRAC tables.   |
| C1-D06 | Supersession inherits the predecessor's exact ownership and class.                           |
| C1-D07 | Production integration uses an authority-enforced FarDb adapter.                             |
| C1-D08 | New registry permissions are limited to necessary SELECT and INSERT.                         |
| C1-D09 | Qualify existing publications before continued shared serving; preserve attestation history. |
| C1-D10 | Scope new ingestion identities and verify resource authority on replay.                      |
| C1-D11 | Seal exact publication-time asset eligibility atomically in an immutable FarDb registry.     |

## 3. Resource classification and principal authority

A resource has exactly one of three classifications:

- Shared: explicitly governed by platform authority; no tenant owner.
- Tenant-private: exactly one explicit, canonical, nonempty tenant owner.
- Unresolved: no registry row; not readable, mutable, reusable or eligible for shared projection.

Ordinary authenticated tenant proposals MUST be private. Shared proposals MUST require explicit
shared intent and a separate server-controlled platform-governance binding. An application admin,
operator or analyst role, client header, predicate, default tenant or arbitrary JWT claim MUST NOT
confer platform authority. Missing, stale, or ambiguous principal authority MUST fail closed,
including when tenant-isolation compatibility flags are disabled. Resolve membership against trusted
server configuration; verify active identity and applicable RBAC as well as resource authority and
GRAC lifecycle, expected sequence and separation-of-duties requirements.

New resources MUST be classified at creation. An unresolved historical resource MAY receive exactly
one independently approved and auditable classification insert; classification MUST NOT be inferred
from actor name, predicate, visibility, a historic publication, or tenant defaults. No ownership transfer,
class change, update, delete, or implicit reclassification is permitted. The classification workflow and
custodian/ratifier separation MUST be independently reviewed before execution; no generic public
classification route or normal runtime helper for historical classification is authorized.

## 4. Additive persistence and least privilege

Introduce two FarDb-owned tables in the same graph database as the GRAC resources:

| Column                | Assertion registry                                     | Evidence registry                               |
| --------------------- | ------------------------------------------------------ | ----------------------------------------------- |
| Resource ID           | assertion_id, PK/FK to relationship_assertions(id)     | evidence_id, PK/FK to relationship_evidence(id) |
| resource_class        | shared or tenant_private                               | shared or tenant_private                        |
| owner_tenant_id       | NULL iff shared; canonical nonempty tenant iff private | Same                                            |
| created_at            | Server-recorded immutable timestamp                    | Same                                            |
| classified_by         | Authorized principal                                   | Same                                            |
| classification_source | Bounded auditable evidence reference                   | Same                                            |

Both foreign keys MUST restrict deletion. Both registries MUST enforce class/owner consistency,
immutability, and denial of update/delete at persistence boundaries. New resource, registry row, initial
event or evidence link MUST commit in the same graph transaction/savepoint as applicable.
Preserve all seven GRAC tables, existing triggers, domain objects, lifecycle matrix and semantic contracts.
Do not add a deferred trigger to a frozen table without an explicit reviewed amendment.

PostgreSQL registry runtime privileges MUST be SELECT and INSERT only, with forced RLS.
Runtime privileges MUST NOT include untrusted provider access, UPDATE (including column grants), DELETE or TRUNCATE.
Keep existing GRAC grants and lock policies unchanged. Extend the exact runtime capability verifier
for the new tables without adding them to GRAC_TABLE_NAMES. Hosted startup remains verify-only.
SQLite must enforce corresponding local persistence invariants. Migration must be forward-only through
the graph ledger; regenerate reviewed graph and combined catalog digests with the canonical tooling.
No live migration or grant is authorized by this specification.

**Trust boundary:** a shared runtime SELECT/INSERT role does not independently distinguish initial
resource creation from classification of historical resources. Atomicity is guaranteed only for approved
repository/service paths, not arbitrary privileged direct SQL. Guard all serving, ingestion and integration
entry points; architecture tests MUST reject raw repository write bypasses. Unbound rows fail closed;
qualification MUST reconcile orphans without silent repair. Stronger database-enforced zero-orphan or
classification-role separation requires a separately reviewed decision, not ad hoc grants.

The separate FarDb registry `publication_asset_membership` records one immutable row per
publication. It conveys neither ownership nor authorization. Its only foreign key references the
publication, never mutable asset rows. Only the graph capability may SELECT and INSERT. PostgreSQL
requires forced RLS, mutation guards and a restricted invoker trigger with a fixed pg_catalog
search path. A fixed snapshot (REPEATABLE READ or SERIALIZABLE) is mandatory at insertion and
deferred verification. The parent must be absent on insert and visible with the complete matching
binding at the deferred check under that same snapshot. No transaction ID is a durable identity.
SQLite requires foreign keys, serialized writes and insert, replacement, update and delete guards.

The trusted writer seals the complete projection input, including isolated vertices, after comparing
it with the staged graph and V2 attestation in the existing fenced transaction. Encode unique
nonempty Unicode IDs in unsigned UTF-8 order as compact JSON with no normalization, ASCII escaping
of non-ASCII text or trailing newline. SHA-256 covers ASCII `FarDb/publication-asset-membership/v1`,
one NUL byte and the UTF-8 JSON array `[1,publication_id,revision_id,rebuild_job_id,execution_id,
snapshot_attestation_version,snapshot_sha256,purpose,asset_count,asset_ids]`. The digest detects
inconsistency. Original inclusion depends on trusted atomic publication and immutable storage.
Historical attestation bytes and the seven GRAC tables remain frozen.

## 5. Read and mutation disclosure

| Resource / principal                           | Direct assertion and history GET           | Published edge explanation GET      |
| ---------------------------------------------- | ------------------------------------------ | ----------------------------------- |
| Shared, authorized platform principal          | 200 if present at requested bounds         | 200 for approved shared publication |
| Shared, anonymous or ordinary tenant principal | 404                                        | 200 for approved shared publication |
| Private, authorized owning tenant              | 200 if present and within requested bounds | 404                                 |
| Private, foreign or anonymous                  | 404                                        | 404                                 |
| Unresolved or nonexistent                      | 404                                        | 404                                 |

The direct endpoints are GET /api/assertions/{assertion_id} and its /history variant.
The published endpoint is GET /api/publications/{publication_id}/edges/{projection_edge_id}/explanation.
Public explanations MUST be bound to the approved shared publication and its recorded bitemporal bounds;
retain existing evidence redaction and never expose unapproved private/unresolved metadata.

Invalid supplied credentials MUST NOT be downgraded to anonymous. Preserve matching-header validation,
bounded authentication errors and no-store/cache separation for private and authenticated responses.
A valid foreign mutation MUST return generic HTTP 403 and leave durable state unchanged; do not expose
foreign state, owner or proposition. Uniform denial of absent versus inaccessible mutation targets is a
compatibility-review requirement before finalizing the response mapping. Use 503 only for genuine
service/integrity failure without revealing hidden-resource existence. Frontend/API compatibility for
the deliberate restriction of direct shared reads MUST be established before qualification.

## 6. Repository and evidence enforcement

The production FarDb facade MUST carry a verified authority scope; no unrestricted optional scope or
ambient default. The raw GRAC repository is a trusted internal mechanism, not a public serving capability.
Authorize before loading or exposing state and before mutation, including these paths:

- propose: existing-row lookup, insert, and IntegrityError race-winner reuse;
- transition: resource authority under the existing locks, before event planning;
- register_evidence: assertion and evidence authority before upsert/link, including race-winner reuse;
- supersede_atomic: predecessor authorization and successor collision under the existing locks/savepoint;
- get_as_of, current_state, max_sequence, projection inputs and publication reads/writes.

A successor MUST inherit the exact predecessor class and owner. Independently authorized distinct
proposer and determiner principals MUST satisfy both resource and GRAC requirements.
Do not modify the existing lifecycle matrix, optimistic sequence checks or supersession lock order.

Evidence visibility is not ownership. Evidence and assertion bindings MUST be compatible.
No cross-scope deduplication, reuse or linking, even when metadata or content digest is identical.
Same-scope reuse requires both authority and identity equivalence, including on a concurrent insert race.
Foreign/unresolved collisions MUST produce bounded denials without disclosing metadata or existence details.
Historical evidence classification and link compatibility require explicit verification, not inference from
visibility or the first linking assertion. Private new ingestion identifiers MUST be tenant-namespaced,
including assertion IDs for direct ingestion and evidence IDs. Version the derivation, preserve historical
IDs and define retry compatibility before implementation; no silent rewrite or duplicate of old retries.

## 7. Ingestion and outbox

Direct ingestion and staged emission MUST bind trusted tenant ownership within the graph transaction.
For already_emitted, idempotent_ack and any existing graph effect, verify resource class and owner as well
as actor, proposition and delivery identity before acknowledgment. No acknowledgment on ambiguity.
Preserve the two-step graph-commit-before-staging-ack protocol and existing recovery ordering.
Webhook sources without a trusted tenant mapping MUST fail closed for assertion creation until PR 8
establishes that mapping; do not substitute the default tenant.

## 8. Shared projection and historical serving

Scope assertions, events, evidence and evidence links coherently in one deterministic snapshot before
invoking the pure projector. Include all lifecycle states of authorized shared assertions, not accepted-only.
Private and unresolved assertions MUST NOT enter shared projections. Shared evidence dependencies MUST
be authorized and compatible; fail closed rather than silently omit incompatible or unresolved provenance.

Keep the GRAC algorithm, established governed scopes, no-retirement rule, execution ownership, atomic
RUNNING-to-SUCCEEDED publication and snapshot attestation unchanged. Never filter edges after attestation
or reuse an old digest for a changed graph. Historical publication rows and V2 digests remain immutable.
PR 1's single governed runtime publication invariant is a prerequisite to final security qualification.

Before continued shared serving in a nonempty deployment, verify the current publication and its
assertion/evidence dependencies, persisted and runtime graph, relationship index, caches and historical
explanation paths. If authorization cannot be established, block shared serving until a safely rebuilt
and attested authorized snapshot is available. No silent reassignment, legacy-edge resurrection or
historical hash rewrite. Rehearse restart, replica and cache behavior before release.

This is an additional disclosure gate, not an alternative rebuild/recovery state machine.
It changes neither operating roles, lease/fencing, cancellation, job transitions, rollback, restore,
nor publication transaction authority. If implementing it requires a change to canonical operational
semantics, update the canonical operating-authority document in the reviewed implementation PR.

Require a valid `sealed_v1` inventory for each new target, including affirmative empty `[]`.
Reject absent, substituted, malformed or inconsistent evidence before replay. Only the forward
upgrade may classify existing publications as `legacy_marker`, with no inventory. A marked payload
requires a verified original snapshot or the complete current snapshot matching the original
attestation in one coherent read. Otherwise withhold it. Never infer eligibility from edges,
current IDs or checkpoints. Independent historical scope witnesses still count in their chronological
prefix. Missing payload evidence never permits scope retirement or retrospective justification.

## 9. AGC and cross-repository boundary

Production AGC integration MUST use a dedicated scope-bound FarDb adapter, not raw repository access
or caller-supplied authority labels. Independent verification receives only authorized disclosure-safe
evidence and needs no mutation authority. Preserve frozen GRAC semantics and AGC certificate format.
Inventory private agc-grac consumers and frozen vendor snapshots before any signature changes.

Existing drift to resolve explicitly in the adapter contract and cross-repository tests:
GracAssertionPort.propose accepts rationale while the repository accepts event_id;
GracAssertionPort.load_projection_source_snapshot accepts known_at while the repository accepts cancel_check.
Do not silently substitute arguments, ignore a time bound, rewrite historical evidence or change public
protocol signatures without reviewed compatibility evidence. Write-capable harnesses are not verifier authority.

## 10. Bounded implementation sequence and release gate

Gate release on clean and nonempty upgrade parity, tamper rejection, two restricted concurrent
writers on PostgreSQL 15 and 16, verified recovery with unavailable historical payloads, and one
qualified runtime publication. Require exact graph and combined catalog validation and independent
review before release.

| Stage | Required output                                                                    |
| ----- | ---------------------------------------------------------------------------------- |
| C1    | Ratified specification, reviewed and merged before C2 implementation.              |
| C2    | Additive registries, migration/capability contracts, SQLite and PostgreSQL parity. |
| C3    | Scoped repository and command enforcement; Stage B cases green unchanged.          |
| C4    | Direct/history/evidence disclosure and cache isolation.                            |
| C5    | Ingestion ownership, collision and replay/acknowledgment safety.                   |
| C6    | Shared projection isolation and qualified historical serving.                      |
| C7    | Exact-head end-to-end, PostgreSQL and cross-repository qualification.              |

Before each implementation stage, fix exact allowed/forbidden files, symbols, decisions, tests, commands
and stop conditions under the [high-risk guardrails](../HIGH_RISK_CHANGE_GUARDRAILS.md).
Fix the migration timestamp, catalog generation procedure, role inventory, historical classification
workflow, nonempty cutover plan and private consumer compatibility before the corresponding work.
Do not deploy incomplete stages. No production mutation, CI waiver, database grant, or merge approval
is implied by ratification.

Mandatory qualification includes:

- All six Stage B cases in `tests/unit/api/test_tenant_isolation_ingestion_assertions.py`
  (`TestAssertionResourceAuthority`: same- and foreign-tenant acceptance, retraction and supersession) pass;
  denial leaves all durable rows unchanged.
- Classification, private and shared authority, unresolved and missing resources, direct and indirect disclosure.
- PostgreSQL concurrent insertion, evidence and assertion collision/reuse, ownership inheritance, role denial
  and append-only invariants; SQLite compatibility; fresh and upgraded ledger/catalog verification.
- Ingestion/outbox recovery across retry and restart; no foreign acknowledgment.
- Shared projection scope, historical serving/cutover, persisted/runtime/attested agreement, caches and restart.
- Scoped AGC compatibility and independent verification evidence, no unreviewed changes to frozen snapshots.
- Required checks executed on exact final head and target; no stale, skipped or unavailable evidence represented
  as passing. Any exception is explicit, scoped and maintainer-approved under existing governance.

The implementation remains NEXT until the complete boundary is demonstrated and released through the
existing promotion authority. Ratification of a policy is not certification that the product enforces it.
