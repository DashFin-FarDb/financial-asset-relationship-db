# Tenant Identity Authority Cutover, Custody Provisioning, and Recovery Runbook

**Status:** Operational prerequisite for activating PR `#2142` (`C1–C7` / `T1–T4` + performance follow-up).
**Scope:** Ordered operator sequence for staging and production environments. Do **not** execute out of order or perform rolling mixed-version upgrades across the T1–T4 authority boundary.

---

## Preconditions & Invariants

1. **Non-rolling compatibility boundary:** Old application code rejects the new `user_credentials` trigger and five `tenant_identity_*` registry tables at startup authority verification, and new application code requires them. Mixed-version execution against the same Auth DB is unsupported and fails closed.
2. **Fail-closed authority:** Every protected HTTP, WebSocket, CLI, TCP/UDP, MCP, SLA, quota, assertion, staging, and direct repository operation requires an active grant verified against the Auth primary and the independently signed latest custody checkpoint. Empty or missing custody configuration fails closed (`TenantAuthorityUnavailableError`).
3. **Zero-trust historical staging:** Pre-existing `airlock_staging_items` rows without a matching immutable `airlock_staging_authority` receipt are denied fail-closed. Never backfill or infer historical ownership from string spelling, timestamps, or case normalization.
4. **Capacity note (recorded non-blocking observation):** Full-chain in-process Ed25519 custody verification meets the `p95 <= 250 ms` API SLO at 500 tenants / 100 checkpoints (`48.21 ms` mean, `94.28 ms` p95) and `144.12 ms` mean admission at 2,000 tenants / 500 checkpoints. Monitor custody journal growth and plan bounded checkpoint-compaction / anchor governance before exceeding ~500–1,000 checkpoints in high-throughput deployments.

---

## Ordered Operational Sequence

### Phase 1 — Hosted Custody Service & Key Provisioning

1. Provision an isolated Ed25519 custody signing keypair in KMS/HSM (private key restricted exclusively to the custody-signing operator/service; **never** accessible to `fardb_runtime_*` application containers or database roles).
2. Provision the append-only custody checkpoint store (object-locked/versioned or replicated immutable journal) and distribute the **public verification key** read-only to runtime containers (`FARDB_TENANT_CUSTODY_PUBLIC_KEY`).
3. Verify that runtime containers mount the custody journal directory read-only (`FARDB_TENANT_CUSTODY_JOURNAL_DIR`), have zero write permissions to the journal or signing key, and run as non-root `appuser` with `no-new-privileges:true` and read-only root filesystem.
4. Verify independent freshness checks: confirm runtime replicas read the latest custody head from the custody store rather than stale local cache or database-local state.

### Phase 2 — Pre-Activation Namespace Non-Collision Proof

1. Run a read-only audit against the target Auth, Graph, and Coordination databases **before** enabling tenant authority:
   - Inventory all existing `tenant_id` values across `airlock_staging_items`, `rebuild_jobs`, `assertion_resource_authority`, and `evidence_resource_authority`.
   - Verify no two distinct historical tenants share a normalized or colliding canonical identifier (`tid_<32-hex>`).
   - Record exact sanitized counts of any historical staging rows lacking `airlock_staging_authority` receipts; document them as permanently inaccessible unless separately proven and authorized.
2. Archive the signed audit report with target database fingerprint and timestamp before proceeding.

### Phase 3 — Legacy-Writer Exclusion & Credential Revocation

1. Inventory every database role, service account, API token, and scheduled worker with write privileges on Auth, Graph, or Coordination tables.
2. Revoke or delete all legacy writer credentials that bypass `fardb_runtime_auth`, `fardb_runtime_graph`, and `fardb_runtime_coordination` (including legacy `TENANT_USER_BINDINGS` environment-driven writers and any superuser/owner credentials previously used by app runtimes).
3. Verify via PostgreSQL catalog inspection (`pg_roles`, `pg_auth_members`, table/column ACLs) that:
   - `fardb_runtime_auth` has read-only access to `tenant_identity_*` registries and no DDL/trigger privileges.
   - `fardb_runtime_coordination` has `SELECT` on `airlock_staging_authority`, no direct `INSERT`/`UPDATE`/`DELETE`/`TRUNCATE` on `airlock_staging_authority`, and creates new staging items + receipts solely via the hardened `SECURITY DEFINER` function `create_airlock_staging_item_with_receipt`.
   - `fardb_runtime_graph` retains least-privilege scoped access without bypassing RLS or mutating sealed attestations.

### Phase 4 — Non-Rolling Staging/Production Maintenance-Window Cutover

1. **Quiesce traffic:** Place the application in a scheduled maintenance window and stop all existing API/worker replicas (confirm 0 active writers and 0 `running` `rebuild_jobs`).
2. **Pre-migration backup:** Capture a verified physical backup (`pg_basebackup` + WAL or provider PITR restore point) of Auth, Graph, and Coordination databases. Record database system identifiers and pre-migration digests.
3. **Bootstrap roles & apply migrations:** Run the qualified `Dockerfile.api` `migration` image (`python -m scripts.migrate_database`) with operator credentials against the target databases:
   - Apply the 12 pinned Supabase ledger migrations (`auth`: 2, `graph`: 8, `coordination`: 2; verify all SHA-256 digests match `supabase/ledger-profiles.json`).
   - Verify exact normalized catalog parity (`auth`, `graph`, `coordination`, or `combined`) and migration history parity.
4. **Seed initial registry & publish genesis/initial custody checkpoint:**
   - Register authorized canonical tenants, principals, and active grants in the Auth primary via operator-only tooling.
   - Publish and verify the signed custody checkpoint matching `state_digest(auth_db)`.
5. **Start new runtime image:** Deploy the qualified `Dockerfile.api` `runtime` image using the **three strictly separated approved restricted login principals** enforced by `src/data/runtime_role_membership.py` (never a combined cross-profile login, never an unapproved login name, no `ADMIN_PASSWORD`, no superuser, no custody private key):
   - `fardb_login_auth` (or `fardb_login_auth_prod`) → member of `fardb_runtime_auth` only (`DATABASE_URL`, `FARDB_TENANT_AUTH_DATABASE_URL`)
   - `fardb_login_graph` → member of `fardb_runtime_graph` only (`ASSET_GRAPH_DATABASE_URL`)
   - `fardb_login_coordination` → member of `fardb_runtime_coordination` only (`COORDINATION_DATABASE_URL`)
6. **Post-cutover smoke verification:**
   - Verify `/api/ready` returns `200 OK` on cold start and after a container restart.
   - Verify an authorized principal succeeds on protected reads/mutations.
   - Verify a foreign, revoked, or unauthenticated caller is denied fail-closed without durable mutation.
   - Verify a restricted runtime SQL attempt to insert directly into `airlock_staging_authority` or mutate `tenant_identity_registry` is rejected by PostgreSQL.

### Phase 5 — Provider Backup / PITR & Disaster Recovery Rehearsal

1. **Authorized restore path (Physical / Provider PITR):**
   - Use provider-managed PITR or `pg_basebackup` + WAL verified with matching-version `pg_verifybackup` (see `docs/runbooks/backup-restore-dr.md`, *Disposable physical restore qualification*).
   - Physical restore is the **only qualified exact-catalog restore path** across PostgreSQL 15 and 16.
2. **Logical portable restore (`pg_dump` / `pg_restore`) — Explicitly Unqualified Disposition:**
   - `--no-owner --no-acl` strips required runtime `GRANT`s and fails strict catalog verification on all profiles.
   - Owner/ACL-preserving `pg_dump` / `pg_restore` passes `coordination`, but **fails exact catalog parity on `graph` and `combined`** due to two verified PostgreSQL round-trip canonicalization discrepancies:
     1. Eight `CHECK` constraint definitions round-trip through `pg_dump` with altered `pg_get_constraintdef()` formatting.
     2. `user_credentials_id_seq` receives an explicit owner ACL in `pg_dump` output vs. empty default catalog ACL on fresh migration.
   - Do **not** rely on logical `pg_dump`/`pg_restore` for exact-catalog recovery of `graph` or `combined` unless a separately ratified canonicalizer or restore contract is approved.
3. **Stale-restore protection & custody reconciliation:**
   - Restoring an older Auth database snapshot without an explicitly authorized forward-recovery custody decision will fail closed (`state_digest` mismatch against the latest custody head).
   - Never roll back or truncate the custody journal to match a stale database backup.
4. **Post-restore, pre-restart cleanup:** Execute table-scoped cleanup of `distributed_locks` (coordination) and in-flight `rebuild_jobs` (graph) per `docs/runbooks/backup-restore-dr.md` §3 before starting runtime replicas.

### Phase 6 — Rollback / Forward-Recovery Contract

- **Before Phase 4 step 5 (no post-cutover writes):** Roll back by restoring the Phase 4 step 2 physical backup/PITR snapshot and restarting the previous application image. Do **not** run the old application image against the migrated schema.
- **After Phase 4 step 5 (live post-cutover traffic):** Forward-fix only, or execute a full coordinated maintenance-window rollback to the pre-cutover physical backup with documented data-loss sign-off.
