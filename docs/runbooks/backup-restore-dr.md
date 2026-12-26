# Backup, Restore, and Disaster Recovery Runbook

For strategy, recovery objectives, and data classification, see [ADR 0005: Backup, Restore, and Disaster Recovery Strategy](../adr/0005-backup-restore-dr-strategy.md).

## Preamble

This runbook defines operator procedures for backing up, restoring, and verifying FarDb staging and production databases.

Use this runbook when:

- verifying provider-managed backup/PITR health;
- taking an ad-hoc backup before a risky migration, deployment, or destructive operation;
- restoring the Auth DB, Coordination DB, Asset Graph DB, or any combined database boundary;
- recovering from data loss, accidental destructive writes, failed migrations, or database-provider incidents;
- proving that restore procedures remain executable for enterprise release readiness.

The intended audience is operators with database, hosting, and deployment authority. It is not an end user support document.

This runbook distinguishes application rollback from data restore. Vercel rollback/promotion restores application code and configuration only; it does not restore database state.

## Prerequisites

Operators must have the following access before starting backup or restore work:

- Database administrator credentials or equivalent connection strings for each affected database.
- Vercel dashboard access for environment variables, deployment restart/redeployment, and rollback/promotion operations.
- Provider console access for the hosted PostgreSQL provider, such as Supabase, Neon, or Vercel Postgres.
- Permission to read and update `DATABASE_URL`, `POSTGRES_URL`, `COORDINATION_DATABASE_URL`, `ASSET_GRAPH_DATABASE_URL`, and any provider-specific database settings.
- Secure storage for portable dump files when using `pg_dump`.
- Access to deployment logs and `GET /api/health/detailed` for post-restore verification.

Do not paste database credentials, full connection strings, backup contents, or raw exception traces into public issues, PR comments, or support channels.

## Backup Procedures

### 1. Identify database boundaries

FarDb can use up to three logical PostgreSQL database boundaries, although a deployment may map more than one boundary to the same physical database:

- Auth DB: `DATABASE_URL`, with `POSTGRES_URL` as a provider fallback where configured.
- Coordination DB: `COORDINATION_DATABASE_URL`, falling back to `DATABASE_URL` and then `POSTGRES_URL` when unset.
- Asset Graph DB: `ASSET_GRAPH_DATABASE_URL`.

**Landed table placement (verify against `api/routers/graph_admin.py` before restore):**

- `rebuild_jobs` (including heartbeats/checkpoints) are written on the **domain / Asset Graph** session (`ASSET_GRAPH_DATABASE_URL`).
- `distributed_locks` are written on the **coordination** session (`COORDINATION_DATABASE_URL`, falling back through `DATABASE_URL` then `POSTGRES_URL` in `src/config/settings.py`).
- Evidence marker for staging packets: `topology: jobs=asset_graph; locks=coordination`.

Omitting either physical boundary from backup or restore can lose checkpoint state or resurrect stale lock/job state after a DR event. Do not assume jobs live on the Coordination DB merely because that URL is set.

For each environment, resolve and record the effective connection strings before backup:

```bash
# Auth DB
export AUTH_DATABASE_URL="${DATABASE_URL:-$POSTGRES_URL}"

# Coordination DB; falls back through the same order as the settings layer
export COORD_DATABASE_URL="${COORDINATION_DATABASE_URL:-$AUTH_DATABASE_URL}"

# Asset Graph DB
export GRAPH_DATABASE_URL="$ASSET_GRAPH_DATABASE_URL"
```

Back up every distinct effective connection string. If two or more logical boundaries resolve to the same physical database, one full database backup may cover those boundaries, but the operator must record that topology in the incident or release evidence.

### 2. Provider-managed backup verification

Provider-managed PITR is the primary mechanism for hosted PostgreSQL.

For each affected environment and every distinct database boundary:

1. Open the provider console for the database instance.
2. Confirm backups or PITR are enabled for the database or branch/project.
3. Confirm the available restore window meets the retention policy in ADR 0005.
4. Identify the latest available restore point and the earliest available restore point.
5. Confirm whether restore creates a new database/branch/project or overwrites the existing instance.
6. Record provider, environment, database boundary, restore window, and timestamp of verification.

Provider-specific expectations:

- **Supabase**: verify point-in-time recovery or scheduled backups in the project database backup settings. Confirm the project tier retention window.
- **Neon**: verify history/restore capability for the relevant branch and identify the timestamp range available for branch restore.
- **Vercel Postgres**: verify backup/restore capability in the storage dashboard and confirm the plan-specific retention behavior.

If provider-managed restore is unavailable or does not meet the target window, take a portable backup with `pg_dump`.

### 3. Portable `pg_dump` backup procedure

Resolve the connection strings from the target environment as shown in the boundary-identification step.

**Pre-backup evidence capture (before taking the dump, during a quiescent window or coherent `REPEATABLE READ` snapshot aligned with the backup):**

1. Compute and retain the pre-backup canonical catalog digest (`logical_restore_catalog_digest`) for the target profile (`graph` or `combined`).
2. Capture and retain the independent pre-backup data evidence manifest JSON (latest publication `snapshot_attestation_sha256`, exact profile table counts, all `assertion_ids`, and exact `evidence_digests` mapping) from the same quiescent/repeatable-read snapshot as the dump.
3. Retain the original GRAC evidence artifact files, the original pre-backup Gate 3 AGC certificate workspace (`gate3.lock.json`, `certificate-manifest.json`, `input.snapshot.json`, and pinned `verifier/`), and their independently recorded SHA-256 digests (`PRE_BACKUP_AGC_LOCK_SHA256`, `PRE_BACKUP_AGC_CERT_SHA256`, `PINNED_AGC_VERIFIER_SHA256`) in separate backup custody.

Then create timestamped dump files for every distinct database boundary.

For a deployment where all three logical boundaries are separate (omitting `--no-acl` so restricted capability-role grants are preserved for GRAC catalog parity; use `--no-acl` only for cross-provider transfers followed by explicit capability-role grant re-application):

```bash
export BACKUP_TS="$(date -u +%Y%m%dT%H%M%SZ)"

pg_dump "$AUTH_DATABASE_URL" \
  --format=custom \
  --no-owner \
  --file="fardb-auth-${BACKUP_TS}.dump"

pg_dump "$COORD_DATABASE_URL" \
  --format=custom \
  --no-owner \
  --file="fardb-coordination-${BACKUP_TS}.dump"

pg_dump "$GRAPH_DATABASE_URL" \
  --format=custom \
  --no-owner \
  --file="fardb-graph-${BACKUP_TS}.dump"
```

If multiple logical boundaries point to the same database, run one dump for that physical database and label it clearly:

```bash
pg_dump "$DATABASE_URL" \
  --format=custom \
  --no-owner \
  --file="fardb-combined-${BACKUP_TS}.dump"
```

Do not create duplicate dumps of the same physical database unless required by the deploying organization's custody process. Store dumps in the approved backup location for the deploying organization. Do not commit dump files to the repository.

### 4. Backup verification

A backup is not considered valid until it has been restored to a scratch database and inspected.

Prepare a scratch database, then restore:

```bash
createdb fardb_restore_scratch

pg_restore \
  --dbname="postgresql://USER:PASSWORD@HOST:PORT/fardb_restore_scratch" \
  --no-owner \
  --single-transaction \
  "fardb-graph-${BACKUP_TS}.dump"
```

Run key table sanity checks on any scratch restore containing graph or coordination tables:

```sql
SELECT COUNT(*) AS assets_count FROM assets;
SELECT COUNT(*) AS relationships_count FROM asset_relationships;
SELECT COUNT(*) AS regulatory_events_count FROM regulatory_events;
SELECT COUNT(*) AS rebuild_jobs_count FROM rebuild_jobs;
SELECT COUNT(*) AS distributed_locks_count FROM distributed_locks;
```

For the Auth DB, run equivalent checks for application/auth tables present in that boundary. If user credentials are stored, verify the credentials table exists and has expected row counts without exposing hashes or secrets.

Verify `distributed_locks` on the restored coordination boundary and `rebuild_jobs` on the restored Asset Graph (domain) boundary. When both URLs resolve to one physical database, one restore covers both tables — still record that shared-boundary topology in the evidence.

### 5. Backup schedule recommendation

ADR 0005 defines the retention policy:

- daily full backups with 7-day rolling retention;
- weekly snapshots retained for 30 days.

Operators should align provider PITR retention and portable `pg_dump` snapshots to that policy. Take an ad-hoc `pg_dump` before major migrations, destructive maintenance, or production restore rehearsal.

## Pre-Restore Quiescence Procedure

The goal of quiescence is to prevent new writes or rebuild synchronization while restore is being prepared.

### 1. Stop application graph mutation

Call `begin_shutdown()` from the application lifecycle boundary to transition the graph lifecycle state to `SHUTTING_DOWN` and then `STOPPED`. This prevents `synchronize_runtime_graph()` from accepting new runtime graph data while the restore is in progress.

For hosted deployments, this is usually performed by stopping traffic, disabling the affected deployment, or entering the administrative shutdown path that invokes `begin_shutdown()` before database restore. Where direct invocation is not available in the hosted environment, use deployment controls to prevent requests from reaching the backend during restore.

### 2. Verify no active rebuild is in progress

Use `/api/health/detailed` if the application is still reachable and safe to query. If the application is offline, query **`rebuild_jobs` on the Asset Graph (domain) boundary** (`ASSET_GRAPH_DATABASE_URL`), not the Coordination DB:

```sql
SELECT job_id, status, active_worker_id, last_heartbeat_at, updated_at
FROM rebuild_jobs
WHERE status IN ('running', 'cancel_requested')
ORDER BY updated_at DESC;
```

If any active rebuild exists, prefer to wait for it to complete or fail before restore unless the restore is required because the rebuild itself corrupted state.

### 3. Handle live distributed locks before restore

Inspect the rebuild lock on the **coordination** boundary (`COORDINATION_DATABASE_URL`, else `DATABASE_URL` / `POSTGRES_URL` fallback):

```sql
SELECT lock_name, holder_id, expires_at, updated_at
FROM distributed_locks
WHERE lock_name = 'graph_rebuild';
```

If the current live database contains a `distributed_locks` row with a future `expires_at`, either:

1. wait for TTL expiry; the operational maximum assumption is 300 seconds; or
2. manually delete the row after confirming no live rebuild writer from the current environment is active.

Manual deletion:

```sql
DELETE FROM distributed_locks
WHERE lock_name = 'graph_rebuild';
```

This live-database quiescence step does not clean the restored database. PITR or `pg_restore` can reintroduce historical `distributed_locks` and `rebuild_jobs` rows, so the post-restore, pre-restart cleanup step below must still be executed **table-scoped** (locks on the coordination boundary; jobs on the Asset Graph boundary).

### 4. Record in-flight rebuild state for incident evidence

Before restoring, record any in-flight `rebuild_jobs` rows and the selected restore timestamp in the incident or rehearsal evidence. Do not rely on pre-restore updates to `rebuild_jobs` for cleanup: the restore operation overwrites the current database state with the selected historical state.

RecoveryGate false-orphan prevention must be performed after restore and before application restart, against the restored boundaries that actually hold locks and jobs (see table placement above).

## Restore Execution Procedure

### 1. Provider-managed PITR restore

Use provider-managed PITR when available.

General procedure:

1. Identify the target restore timestamp in UTC.
2. Confirm the timestamp is inside the provider restore window.
3. Prefer restore-to-new database, branch, or project when the provider supports it.
4. Initiate restore in the provider console.
5. Record the original database identifier, restored database identifier, restore timestamp, operator, and provider job status.
6. Restore every distinct affected boundary: Auth DB, Coordination DB, Asset Graph DB, or the combined database if they share one physical database.
7. Update the target environment connection string only after scratch verification passes.

Provider notes:

- **Supabase**: initiate restore from the project backup/PITR surface. Prefer restore to a new project or safe restore target where available, then verify before switching application configuration.
- **Neon**: restore by creating a new branch at the chosen timestamp or using the provider's restore flow. Verify the branch before promoting it.
- **Vercel Postgres**: use the storage dashboard restore flow available for the attached database. Confirm whether restore is in-place or creates a separate restored instance before proceeding.

### 2. Portable `pg_restore` procedure

Prefer restoring into an empty target database. This keeps restore execution atomic with `--single-transaction` and avoids destructive cleanup of an existing database. When restoring onto a fresh PostgreSQL cluster that has not yet been bootstrapped for FarDb, first provision the three cluster-level NOLOGIN capability roles (`fardb_runtime_auth`, `fardb_runtime_graph`, `fardb_runtime_coordination`) via `scripts/bootstrap_database_capability_roles.py` (which executes `scripts/bootstrap_database_capability_roles.sql`), because database-scoped `pg_dump` archives do not carry cluster-global roles:

> **ACL preservation requirement for GRAC catalog parity:** For matching-role restores (such as disposable qualification or same-cluster/same-role recovery where capability roles `fardb_runtime_auth`, `fardb_runtime_graph`, and `fardb_runtime_coordination` are pre-bootstrapped), **omit `--no-acl`** during both `pg_dump` and `pg_restore` so restricted-role grants are preserved verbatim for `scripts/postgresql_drift.py` parity verification. If a cross-provider restore requires `--no-acl`, you MUST re-apply the profile capability-role grants before running catalog parity and authorization verification.

```bash
createdb fardb_restore_target

# ACL-preserving portable restore (required for exact GRAC catalog parity on matching-role targets):
pg_restore \
  --dbname="$TARGET_DATABASE_URL" \
  --no-owner \
  --single-transaction \
  "fardb-graph-${BACKUP_TS}.dump"
```

Use `--clean` only when the operator has confirmed the target database can be overwritten. Do not combine `--clean` with `--single-transaction` unless the target schema is known to match the dump exactly; a failed `DROP` can abort the active transaction and roll back the entire restore. For overwrite restores, use `--if-exists` and run without `--single-transaction`:

```bash
pg_restore \
  --dbname="$TARGET_DATABASE_URL" \
  --no-owner \
  --clean \
  --if-exists \
  "fardb-graph-${BACKUP_TS}.dump"
```

If Auth DB, Coordination DB, and Asset Graph DB are separate, restore each dump to its corresponding target database. Do not restore the graph dump over the auth or coordination database, or the auth/coordination dump over the graph database.

#### Disposable physical restore qualification

The physical restore rehearsal on PostgreSQL 15 and 16 verified exact managed-catalog and migration-history parity for the graph, coordination, and combined profiles. It also verified the restricted runtime principals and reloaded the sealed graph snapshots. This evidence applies to independently attested, disposable Docker targets.

1. Use the same PostgreSQL image and server version on source and scratch. Capture a physical backup with its manifest and all required WAL. Record the source container, volume, published endpoint, and database identities.
2. Verify the backup and WAL with matching-version `pg_verifybackup` in an isolated verifier before copying the verified files into the empty scratch volume. Record the archive and manifest checksums.
3. Start scratch as a standalone instance with its own container, volume, and loopback endpoint. The physical cluster system identifier is expected to match the source. Attest the scratch resources and endpoint independently, and reject the source endpoint under that attestation. Confirm no standby configuration, WAL receiver, upstream connection, or restore command is active.
4. Before application startup, verify exact catalog and migration-history parity and exercise both permitted and denied operations with the existing restricted runtime roles. Verify preserved sealed snapshots and record cleanup for the scratch container, volume, and verification resources separately from the source.

Local disposable logical restore (`pg_dump`/`pg_restore`) catalog parity, GRAC assertion/projection/outbox recovery, and preserved pre-backup AGC certificate replay are qualified on PostgreSQL 15 and 16 via `scripts/postgresql_drift.py::verify_logical_restore_parity`, `scripts/check_restore_boundary_skew.py --require-grac-recovery`, and `tests/integration/test_dr_logical_restore_and_grac_agc_recovery.py`. Hosted-provider recovery qualification remains an open Stage 2 operational gate, and hosted activation remains on HOLD. Use the existing approval and evidence gates for any hosted restore.

### 3. Post-restore, pre-restart table-scoped cleanup

Run this step after PITR/`pg_restore` has completed and before any application process is allowed to start against the restored database. Cleanup is **table-scoped**, not URL-label-scoped:

0. **Capture raw boundary timestamp-skew evidence before cleanup:** Because reconciling `rebuild_jobs` updates `updated_at = CURRENT_TIMESTAMP`, record the restored `MAX(updated_at)` from `rebuild_jobs` (restored Asset Graph boundary) and `distributed_locks` (restored Coordination boundary) — or run an initial pre-cleanup skew measurement — **before** executing the cleanup `UPDATE` statements below. Do **not** dilute `--max-skew-seconds` to mask cleanup-induced timestamp drift.
1. Clear or expire `distributed_locks` on the **coordination** boundary (`RESTORED_COORD_DATABASE_URL`).
2. Reconcile in-flight `rebuild_jobs` on the **Asset Graph / domain** boundary (`RESTORED_GRAPH_DATABASE_URL`) in accordance with the ratified rebuild lifecycle (`docs/governance/state-machine-and-operating-authority.md`):
   - Mark stale `running` jobs as `failed`.
   - Mark stale `cancel_requested` jobs as `cancelled` (never `failed`, preserving `CANCEL_REQUESTED -> CANCELLED`).
3. Confirm `running_rebuild_jobs_count = 0` and `cancel_requested_rebuild_jobs_count = 0` on the **job** boundary before restart.

Inspect restored locks (coordination boundary):

```sql
SELECT lock_name, holder_id, expires_at, updated_at
FROM distributed_locks
WHERE lock_name = 'graph_rebuild';
```

If a restored `distributed_locks` row has a future `expires_at`, either wait for TTL expiry or delete the row after confirming the old holder cannot still be running against the restored environment:

```sql
DELETE FROM distributed_locks
WHERE lock_name = 'graph_rebuild';
```

A restored lock row with a mismatched `holder_id` can block new lock acquisition until it expires or is cleared.

Clean up restored in-flight rebuild jobs on the **Asset Graph** boundary so RecoveryGate does not classify historical state as a live orphaned rebuild, while preserving the ratified cancellation lifecycle (`CANCEL_REQUESTED -> CANCELLED`, never `CANCEL_REQUESTED -> FAILED`). For schemas using the current `sanitized_failure_category` and `sanitized_failure_message` columns:

```sql
-- 1. Stale RUNNING jobs transition to FAILED (pre_restore_cleanup)
UPDATE rebuild_jobs
SET status = 'failed',
    active_worker_id = NULL,
    sanitized_failure_category = 'pre_restore_cleanup',
    sanitized_failure_message = 'Marked failed after restore and before restart to ensure clean RecoveryGate evaluation.',
    completed_at = CURRENT_TIMESTAMP,
    updated_at = CURRENT_TIMESTAMP
WHERE status = 'running';

-- 2. Stale CANCEL_REQUESTED jobs transition to CANCELLED (ratified cancellation lifecycle)
UPDATE rebuild_jobs
SET status = 'cancelled',
    active_worker_id = NULL,
    completed_at = CURRENT_TIMESTAMP,
    updated_at = CURRENT_TIMESTAMP
WHERE status = 'cancel_requested';
```

If a future schema renames `sanitized_failure_category` to `failure_category`, use the equivalent field name in that environment. The operator intent must remain `pre_restore_cleanup`.

### 4. Post-restore schema verification

For hosted PostgreSQL restores, the restored schema should come from PITR or the `pg_restore` dump. Do not run `migrations/001_initial.sql` through `psql`; the repository SQL migration files are SQLite-oriented, and a full PostgreSQL restore already contains schema and data.

If the restore point predates repository compatibility migrations, first point `DATABASE_URL`,
`ASSET_GRAPH_DATABASE_URL`, and `COORDINATION_DATABASE_URL` at their intended restored Auth, Asset Graph, and
Coordination targets. Verify each target identity using the provider project/reference and database name without
printing credentials. Only then run the explicit database migration command, before restarting live traffic.

Current operator migration behavior (evidence: `scripts/migrate_database.py`, `scripts/postgresql_ledger.py`,
`src/data/database.py` `init_db`, `src/data/migrations.py`, and `src/data/db_models.py`
`ck_rebuild_jobs_status`):

- **Landed:** For SQLite targets, `Base.metadata.create_all(engine)` creates any missing ORM tables
  (`src/data/database.py`).
- **Landed:** On SQLite file databases, `apply_migrations(db_path)` runs repository migration steps `001` through `004` (including execution/checkpoint/cancellation columns) (`src/data/migrations.py`).
- **Landed:** On PostgreSQL, the selected profile-scoped Supabase ledger owns `rebuild_jobs` and all other schema
  mutation (`scripts/postgresql_ledger.py`). The retained `apply_postgresql_heartbeat_migration(engine)` entry point
  rejects the retired imperative path instead of applying DDL (`src/data/migrations.py`). The graph ledger includes:
  - `active_worker_id`
  - `last_heartbeat_at`
  - `execution_id`
  - `checkpoint_data`
  - `cancellation_requested_at`
  - the status constraint values `('pending', 'running', 'succeeded', 'failed', 'cancel_requested', 'cancelled')`
    (also declared on the ORM model in `src/data/db_models.py`)

For local SQLite validation only (**landed**), use `src.data.migrations.apply_migrations(db_path)` (`src/data/migrations.py`).

FastAPI startup calls the read-only compatibility verifier and fails closed; it does not run any of the migration
steps above. Follow [the database migration authority runbook](database-migration-authority.md) and run:

```bash
python -m scripts.migrate_database
```

Inspect the expected core, GRAC, and (for `combined` profile) airlock staging tables:

```sql
SELECT table_name
FROM information_schema.tables
WHERE table_schema = 'public'
  AND table_name IN (
    'assets',
    'asset_relationships',
    'regulatory_events',
    'regulatory_event_assets',
    'rebuild_jobs',
    'distributed_locks',
    'relationship_assertions',
    'relationship_assertion_events',
    'relationship_evidence',
    'relationship_assertion_evidence',
    'relationship_projection_revisions',
    'relationship_projection_edges',
    'relationship_projection_publications',
    'publication_asset_membership',
    'airlock_staging_items',
    'airlock_staging_authority'
  )
ORDER BY table_name;
```

On PostgreSQL restores, also verify rebuild compatibility columns:

```sql
SELECT column_name
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name = 'rebuild_jobs'
  AND column_name IN (
    'active_worker_id',
    'last_heartbeat_at',
    'execution_id',
    'checkpoint_data',
    'cancellation_requested_at'
  )
ORDER BY column_name;
```

Also verify the expanded status check constraint (required for `cancel_requested` / `cancelled`):

```sql
SELECT constraint_name, check_clause
FROM information_schema.check_constraints
WHERE constraint_schema = 'public'
  AND constraint_name = 'ck_rebuild_jobs_status';
```

The result should contain both `cancel_requested` and `cancelled` in `check_clause`.

If any expected compatibility column is missing, or the status constraint is absent/outdated, run
`python -m scripts.migrate_database` with migration-owner credentials before declaring restore readiness. Do not grant
migration authority to the runtime application role as a workaround.

### 5. Rollback guidance for failed restore

If restore fails mid-way, do not attempt partial manual recovery inside the failed target database. Drop or abandon the failed target, create a new empty target, and re-run restore from the same backup or provider restore point.

If two restore attempts fail, escalate to the Incident Commander.

## Post-Restore Verification Procedure

### 1. Data integrity checks

Run row-count checks:

```sql
SELECT COUNT(*) AS assets_count FROM assets;
SELECT COUNT(*) AS relationships_count FROM asset_relationships;
SELECT COUNT(*) AS regulatory_events_count FROM regulatory_events;
SELECT COUNT(*) AS regulatory_event_assets_count FROM regulatory_event_assets;
SELECT COUNT(*) AS running_rebuild_jobs_count FROM rebuild_jobs WHERE status = 'running';
SELECT COUNT(*) AS cancel_requested_rebuild_jobs_count FROM rebuild_jobs WHERE status = 'cancel_requested';
```

### 1b. GRAC catalog, restricted-role RLS, assertion/projection/outbox, and pre-backup AGC certificate verification

Do **not** duplicate catalog or authorization queries manually or expand runtime role privileges. Reuse the existing repository verification tooling and fail closed on any missing or mismatched evidence:

1. **Exact GRAC catalog & restricted-role ACL parity (`scripts/postgresql_drift.py`):**
   - Compare the restored database against the pre-backup canonical digest via `logical_restore_catalog_digest` or `verify_logical_restore_parity` for the active profile (`graph` or `combined`).
2. **Restricted-role permissions & PostgreSQL RLS posture (`scripts/check_database_authorization.py`):**
   - Verify RLS is enabled on all exposed-schema tables and untrusted roles hold zero table/view/sequence/function privileges.
3. **Cross-boundary skew, pre-backup data evidence, GRAC assertion/projection/outbox integrity, and original pre-backup AGC certificate replay (`scripts/check_restore_boundary_skew.py`):**
   - Supply the **independently preserved pre-backup catalog digest** (`--expected-catalog-digest`), **independently preserved pre-backup data evidence manifest** (`--expected-data-evidence-file`, captured before backup with coherent snapshot timing and containing the pre-backup snapshot hash, exact profile table counts, assertion IDs, and evidence digests), and **expected pre-backup AGC lock, certificate, and pinned verifier SHA-256 digests** retained before backup.
   - Replay the **original preserved pre-backup Gate 3 AGC certificate** (`gate3.lock.json` + `certificate-manifest.json`, binding only the named `--agc-snapshot-evidence-id` slots) against the separately restored evidence artifact bytes whose SHA-256 must match `relationship_evidence.content_sha256`. `scripts/check_restore_boundary_skew.py` passes `--lock synthetic/gate3/baseline/gate3.lock.json` **internally** when invoking the pinned AGC verifier (operators do not pass `--lock` on the checker CLI). **Never reissue an AGC certificate during recovery.**
   - **Profile distinction (`combined` vs `graph`-only outbox proof):**
     - `--profile combined` verifies airlock outbox/staging authority, tenant-private assertion ownership, and matching initial-proposal actor links, yielding `verification_scope: "synthetic_grac_agc_recovery"` and `synthetic_recovery_qualified: true` on PASS.
     - `--profile graph` (split graph/coordination topology) does not verify airlock outbox/staging on the graph boundary and reports `outbox_staging_status: "unqualified_split_profile"`, `verification_scope: "synthetic_grac_graph_only_outbox_unqualified"`, and `synthetic_recovery_qualified: false`; outbox/staging recovery must be proven separately on the corresponding coordination/staging boundary.
   - Inspect the output's explicit scope fields: neither a legacy skew check (`verification_scope: "legacy_boundary_skew_only"`, `synthetic_recovery_qualified: false`) nor a split graph-only run (`synthetic_grac_graph_only_outbox_unqualified`) may be mistaken for complete GRAC–AGC recovery, and `hosted_recovery_qualified` remains `false` until hosted Stage 2 qualification passes.

   - **Stage 2 operational gates (not satisfied by local synthetic qualification):**
     - **Provider PITR evidence-point binding** (binding independently retained pre-backup evidence to the exact provider PITR restore point) and **separate split-boundary staging qualification** (verifying airlock outbox/staging on a dedicated coordination/staging boundary) are explicit Stage 2 operational gates.
     - Neither gate may qualify based on evidence generated retrospectively from a restored database.

```bash
# Always pass explicit restored-target URLs (never live source URLs).
# For a single restored combined database, pass --combined-target or identical restored URLs.
python -m scripts.check_restore_boundary_skew \
  --graph-url "$RESTORED_GRAPH_DATABASE_URL" \
  --coordination-url "$RESTORED_COORD_DATABASE_URL" \
  --require-published-graph \
  --require-grac-recovery \
  --profile combined \
  --expected-catalog-digest "$PRE_BACKUP_CATALOG_DIGEST" \
  --expected-data-evidence-file "$PRE_BACKUP_DATA_EVIDENCE_JSON" \
  --agc-root "$PRESERVED_AGC_CERT_DIR" \
  --agc-evidence-file "$RESTORED_EVIDENCE_FILE" \
  --agc-evidence-id "$EVIDENCE_RECORD_ID" \
  --agc-snapshot-evidence-id fin-evidence-001-a \
  --agc-snapshot-evidence-id fin-evidence-001-b \
  --expected-agc-lock-sha256 "$PRE_BACKUP_AGC_LOCK_SHA256" \
  --expected-agc-cert-sha256 "$PRE_BACKUP_AGC_CERT_SHA256" \
  --expected-agc-verifier-sha256 "$PINNED_AGC_VERIFIER_SHA256"
```

Missing catalog baselines, same-DB source aliases, conflicting baselines, RLS/privilege findings, missing/unreadable/malformed/mismatched pre-backup data evidence manifests, orphaned GRAC assertion/successor/projection/outbox records, missing or mismatched AGC lock/certificate/verifier hashes, unpinned native modules, or tampered evidence digests MUST fail closed (exit code `1`; CLI usage or target-binding errors return exit code `2` before opening any database connection).

Run foreign-key/orphan checks for graph relationships:

```sql
SELECT COUNT(*) AS orphaned_relationships
FROM asset_relationships ar
LEFT JOIN assets source_asset ON source_asset.id = ar.source_asset_id
LEFT JOIN assets target_asset ON target_asset.id = ar.target_asset_id
WHERE source_asset.id IS NULL OR target_asset.id IS NULL;
```

Run regulatory event orphan checks. The current schema has both a primary event asset on `regulatory_events.asset_id` and related assets through the `regulatory_event_assets` join table, so verify both relationships:

```sql
SELECT COUNT(*) AS orphaned_primary_regulatory_events
FROM regulatory_events re
LEFT JOIN assets primary_asset ON primary_asset.id = re.asset_id
WHERE primary_asset.id IS NULL;

SELECT COUNT(*) AS orphaned_regulatory_event_assets
FROM regulatory_event_assets rea
LEFT JOIN regulatory_events re ON re.id = rea.event_id
LEFT JOIN assets related_asset ON related_asset.id = rea.asset_id
WHERE re.id IS NULL OR related_asset.id IS NULL;
```

Expected results:

- `running_rebuild_jobs_count` is `0`.
- orphan counts are `0`.
- `assets_count` and `relationships_count` match the selected backup/scratch restore baseline or the approved restored source-data baseline.

### 2. Application restart and health verification

Restart the backend process or trigger a new Vercel deployment after updating database connection strings.

Verify health:

```bash
curl -fsS "$BASE_URL/api/health/detailed"
```

Expected result:

- `/api/health/detailed` returns a healthy status.
- In staging and production, startup evidence confirms the graph loaded from persisted durable graph truth, not fallback sample/cache generation.

Where the hosted readiness checker is available, run:

```bash
python scripts/check_hosted_readiness.py "$BASE_URL" --require-persistence
```

For mandatory hosted recovery evidence (H-P1-03), distinguish **protected hosted recovery proof** from **unprivileged
scratch rehearsals**:

- **Protected hosted recovery proof (qualifying):** dispatch `.github/workflows/post-recovery-readiness.yml` from
  `refs/heads/main` with `recovery_context=post-restore` (or `post-rollback`), `target_environment=staging` or
  `production`, and `scratch_rehearsal=false` (default). Leave `base_url` empty (or set it to the exact canonical
  HTTPS origin of the protected Environment secret — caller-supplied URLs cannot override protected targets). Both
  `staging` and `production` require `refs/heads/main` and an exact-SHA controller checkout. `recovery-metadata.json`
  records `evidence_class: "hosted_recovery_proof"` and `qualifying_hosted_evidence: true` **only** when both
  `Check Hosted Readiness` and `Assert Persistence Loaded` succeed (failed protected runs emit
  `evidence_class: "hosted_recovery_failed_diagnostic"` and `qualifying_hosted_evidence: false`). Attach the qualifying
  `<recovery_context>-readiness` artifact (`readiness-output.json` plus `recovery-metadata.json`) to the restore
  evidence record.
- **Scratch restore rehearsal (non-qualifying):** when verifying an arbitrary restored scratch URL that differs from
  the protected Environment secret, dispatch `.github/workflows/post-recovery-readiness.yml` from `refs/heads/main`
  with the required workflow inputs `recovery_context=post-restore` (or `post-rollback`), `target_environment=staging`
  (or `production`), `scratch_rehearsal=true`, and `base_url` set to the scratch `https://` origin (plus optional
  `timeout` and `base_url_label`). This runs in an independent secret-free job (`scratch-recovery-rehearsal`) and
  uploads `<recovery_context>-scratch-rehearsal` with `evidence_class: "scratch_rehearsal_non_qualifying"` and
  `qualifying_hosted_evidence: false`. Scratch rehearsal artifacts validate restore mechanics but **cannot** satisfy
  hosted recovery qualification or promotion gates.

### 3. Functional smoke test

Trigger an existing graph-read path and verify a valid response. The canonical lightweight read endpoint is the paginated assets endpoint:

```bash
curl -fsS "$BASE_URL/api/assets?per_page=1"
```

Expected result:

- The response is valid JSON.
- The response includes the paginated assets contract (`items`, `total`, `page`, `per_page`, `has_more`).
- `total` matches the restored baseline or the approved post-rebuild baseline.

Optional additional checks when an approved sentinel baseline exists:

```bash
curl -fsS "$BASE_URL/api/relationships"
curl -fsS "$BASE_URL/api/visualization"
```

Confirm expected sentinel assets and directed relationship strengths are present.

## Operator Ownership

The deploying organization must assign named owners for the following roles before treating staging or production as enterprise-ready.

| Role                   | Responsibility                                                                                                                                                 | Required access                                                                               |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- |
| **Backup Operator**    | Verifies provider-managed backup health, confirms retention windows, and executes ad-hoc backups before major changes.                                         | Provider console read access, database read/backup access, secure backup storage access.      |
| **Restore Operator**   | Executes restore procedures, runs post-restore/pre-restart cleanup, performs post-restore verification, and updates database connection strings when approved. | Database admin access, provider console restore access, Vercel environment/deployment access. |
| **Incident Commander** | Owns escalation, coordinates restore decisions, accepts residual risk, and decides whether RTO breach or data loss must be declared.                           | Incident-management authority and access to the responsible engineering/operator contacts.    |

One person may hold multiple roles, but the active role for each incident must be explicit in the incident record.

Escalate to the Incident Commander if:

- restore fails after two attempts;
- data integrity checks fail after restore;
- the 2-hour RTO threshold is at risk of being exceeded;
- the selected restore point implies data loss beyond the documented RPO;
- provider-managed PITR is unavailable when it was assumed available;
- restored coordination state suggests split-brain or unsafe rebuild ownership.

Contact and paging routing for the DashFin-FarDb deployment:

- Backup Operator contact: DashFin-FarDb Operations / designated backup owner.
- Restore Operator contact: DashFin-FarDb Operations / designated database restore owner.
- Incident Commander contact: DashFin-FarDb Operations / designated production incident lead.
- Paging/escalation channel: DashFin-FarDb production incident channel and provider emergency-support channel for the active hosted database provider.

Private personal contact details, phone numbers, and provider account identifiers must remain in the deploying organization's private incident-management system, not in this public repository.

## Completion Criteria

A restore incident or rehearsal is complete only when:

1. the selected database restore point is documented;
2. stale lock state has been resolved on the coordination boundary and in-flight rebuild jobs have been reconciled on the Asset Graph (job) boundary (`running -> failed`, `cancel_requested -> cancelled`);
3. schema, GRAC catalog parity (`scripts/postgresql_drift.py`), and restricted-role RLS/permission checks (`scripts/check_database_authorization.py`) pass;
4. graph, GRAC assertion history, projection, outbox/staging integrity, and original pre-backup AGC certificate replay (without reissuance) pass via `scripts/check_restore_boundary_skew.py --require-published-graph --require-grac-recovery`;
5. the application has restarted successfully;
6. `/api/health/detailed` is healthy;
7. lifecycle state reaches `READY`;
8. graph functional smoke testing passes;
9. hosted readiness with `--require-persistence` passes for staging/production restore rehearsal evidence;
10. RPO target, observed RPO, RTO target, and observed RTO are recorded;
11. any RPO/RTO target miss is classified as blocking or non-blocking with a follow-up issue;
12. the restore rehearsal evidence record is attached to the release-candidate evidence issue or incident record;
13. the Incident Commander or designated promotion approver accepts closure.

## Restore Rehearsal Evidence Record

Use this structure in the release-candidate evidence issue or incident record. Do not include secrets, raw database URLs,
database dump contents, bearer tokens, private keys, or unredacted logs.

```text
Restore rehearsal date:
Restore operator:
Source environment:
Restore point:
Restore target:
Backup/restore mechanism:
Effective database-boundary topology:
Auth DB boundary result:
Coordination DB boundary result:
Asset graph DB boundary result:
GRAC catalog parity & RLS result:
GRAC assertion/projection/outbox integrity result:
Original pre-backup AGC certificate replay result (no reissuance):
Scratch restore verification results:
Target miss classification (blocking/non-blocking):
Readiness requirement: hosted readiness run with --require-persistence
Post-restore readiness result:
Post-restore health evidence:
Post-restore assets/sentinel evidence:
Persisted graph startup source:
Persisted graph counts or sentinel baseline:
RPO target:
Observed RPO:
RTO target:
Observed RTO:
Decision: Passed / Failed / Blocked
Follow-up issues:
```

## T1 tenant identity custody and restoration

Tenant identity checkpoint freshness is independent of database backup
integrity. Retain the signed append-only checkpoint journal under a separate
custodian and storage authority. Protect the public-key pin and the journal
endpoint independently of the application configuration and database backup.
The latest retained head must not be rolled back with either.

The checkpoint covers registrations, principals, grants, revocations,
retirements and the security state of bound accounts. A valid signature on an
older checkpoint is insufficient. Every future protected admission must
verify the current independent head and matching database state. Missing or
unavailable custody denies admission. Do not cache a successful check across
admissions, replicas, workers or non-HTTP consumers.

For the initial maintenance-window model, stop protected admission and drain
all workers before changing identity state. Record a pending transition in
independent custody before the database transaction. Verify the resulting
state, sign and retain the next chained checkpoint, then resume only after
all replicas verify the current head. An interrupted update keeps admission
blocked until the custodian reconciles the exact transition. Do not roll back
the custody sequence.

Restore into an isolated target and verify the latest independently retained
head before permitting protected access. An older but internally consistent
database and configuration pair must remain blocked. Never infer ownership
from restored configuration or rewrite historical resource identities.

This procedure has an availability cost during maintenance. Emergency
revocation and production provisioning authority remain outstanding approval
gates. Synthetic custody rehearsals do not establish deployed custody,
replica coordination or hosted recovery readiness.
