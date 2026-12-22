# Database migration authority

**Applies to:** current FarDB graph, coordination, GRAC, and API credential schemas.
**Commands:** superuser role bootstrap, ledger validation, `python -m scripts.migrate_database`, and the separately
approved `python -m scripts.postgresql_preflight`
**Authority:** static cluster-role bootstrap plus one profile-scoped repository SQL ledger.

## Contract

FastAPI runtime startup is a read-only compatibility boundary. It checks required tables, columns, named constraints,
indices, GRAC immutability triggers, PostgreSQL RLS/grant posture, and the API credential schema. It fails closed when
the configured databases are absent or incompatible and never attempts repair.

For PostgreSQL, the only schema authority is the exact SQL under
`supabase/ledgers/<component>/migrations/`, composed by `supabase/ledger-profiles.json`. The operator validates those
bytes, validates a protected target-binding document, builds a disposable Supabase CLI projection, and applies one of
four explicit profiles: `auth`, `graph`, `coordination`, or `combined`. The committed repository never contains a flat
`supabase/migrations/` directory, provider link state, or generated projection.

Each disposable projection contains only the selected, digest-rechecked migration bytes plus a fixed mode-`0600`
`supabase/config.toml` with the non-secret local project ID required by the pinned CLI. That generated config carries
no provider reference, target selection, schema definition, seed setting, or executable authority and is deleted with
the projection.

The custom imperative path remains only for SQLite compatibility. PostgreSQL calls to `init_db`, auth schema setup,
GRAC repair, rebuild compatibility repair, or runtime grant provisioning fail closed. PostgreSQL credential seeding is
the sole post-ledger DML performed by the operator command; it runs only after read-only schema and capability-catalog
verification succeeds.

The static superuser bootstrap creates the three cluster-level capability roles before profile execution. Neither the
ledger runner nor any runtime process creates roles, login identities, passwords, connection strings, memberships, or
provider configuration. Runtime login creation, credential custody, role membership, and URL replacement remain a
separate human-controlled provider operation.

## Superuser capability-role bootstrap

Run the identity-checked bootstrap orchestrator once on every distinct PostgreSQL cluster that hosts a FarDB auth,
graph, or coordination database, before using the normal migration owner. Do not execute the SQL block directly for
multi-target acceptance; the SQL artifact is the coordinator transaction body used by this entrypoint:

```bash
export FARDB_BOOTSTRAP_DATABASE_URL="postgresql://superuser:PASSWORD@HOST:PORT/COORDINATOR_DB"
python3 -m scripts.bootstrap_database_capability_roles \
  --targets-json '{"fardb_runtime_auth":["auth_db"],"fardb_runtime_graph":["graph_db"],"fardb_runtime_coordination":["coordination_db"]}'
unset FARDB_BOOTSTRAP_DATABASE_URL
```

Replace every database name with the reviewed physical target on this cluster. For a combined database, repeat its
name for the capabilities it hosts. Each list may contain multiple targets. The complete three-key mapping is required;
missing keys, empty lists, unknown databases and malformed input fail before mutation. Resolve target ownership from
`pg_database`; this interface does not accept arbitrary exempt role names.

The connection must be the reviewed superuser bootstrap connection. Never publish its credentials. The orchestrator
checks the coordinator's cluster identity and the OID/name of every mapped database, then opens and retains a
target-local connection for each distinct database. Each target session must prove the same cluster identifier and
its expected database OID/name. Identity uncertainty, connection failure, lock timeout, or privilege failure aborts
before acceptance.

The coordinator acquires `SHARE ROW EXCLUSIVE` locks on `pg_authid`, `pg_auth_members`, and `pg_database` in that
fixed order. These locks block conflicting role, membership, and database catalog writes while allowing the same
transaction's bootstrap writes. Target sessions acquire `SHARE` on their local `pg_namespace`, in database OID/name
order, to block concurrent schema ACL changes. Each lock wait is bounded. The mapping setting and SQL bootstrap run
in the coordinator's one transaction. Target sessions retain catalog locks through commit; they perform reads only.
Any known pre-commit failure rolls back the coordinator transaction and releases all locks.

Target sessions cannot see coordinator's uncommitted role creation or revocation. Existing committed capability roles
are checked by OID with `has_schema_privilege` in each target. A role absent from target snapshots is checked against
the target's actual schema ACL for `PUBLIC CREATE`; the bootstrap SQL independently validates final role attributes,
database privileges, local schema privileges, memberships, and restricted revocations in the coordinator transaction.
No post-bootstrap target query assumes visibility of uncommitted roles. If the coordinator connection fails during
commit, the outcome is indeterminate: do not retry until an operator verifies the cluster state.

The artifact creates only fixed restricted `NOLOGIN` roles. It preserves incoming memberships of the mapped target
owners, including grantor and the membership options supported by the server. Other delegable memberships are revoked
with `RESTRICT`; dependent grants cause failure rather than cascading removal. Operators must investigate that failure
separately. Bootstrap neither grants runtime memberships nor configures schema objects.

The orchestrator checks database `CREATE` for every mapped database and schema `CREATE` inside each mapped database's
own identity-proved session before accepting the cluster bootstrap. These are separate database-local reads held under
target namespace locks; the coordinator never queries a remote `pg_namespace` catalog. The coordinator transaction
remains atomic for role and membership mutations. PostgreSQL does not provide one ordinary transaction spanning
catalog writes in multiple databases, so the orchestrator does not claim distributed write atomicity. Target checks
are read-only and remain protected until the coordinator transaction commits.

Do not replace this step with a `SECURITY DEFINER` function, privileged application endpoint or superuser runtime
credentials. Runtime login provisioning and credential custody remain separate operator responsibilities.

### Runtime physical topology proof

Startup and preflight read `pg_catalog.pg_control_system().system_identifier` and the connected database's OID/name
through the same retained runtime connection used for catalog and authority checks. Equal project references, database
names, URLs or OIDs alone do not prove combined topology. Identity must be readable by the actual non-superuser runtime
credentials. An unavailable or changing identity fails closed; no automatic grants, superuser fallback or endpoint
assumptions are used. The system identifier identifies PostgreSQL cluster lineage, including its physical replicas;
cloned lineages must remain governed by the existing provider routing boundary.

### Private validation state and scanner evidence

The disposable harness creates an exclusive mode-0700 parent under `/run` in its exact verified container. It records
owner, device and inode, then uses container-side `mktemp -d` to create random child state. Malformed output is never
adopted for transfer or cleanup. Cleanup revalidates ownership and identity, removes only the adopted child and removes
the parent only when empty. Logs retain the real paths. Unrelated privileged Docker clients remain outside this boundary.

The completion patch replaces cache/allocation globals with explicit state holders, extracts container-validation and
cleanup helpers, and adapts psycopg's `vars=` keyword without shadowing the built-in. Earlier finding deferrals do not
constitute scanner passes. Any residual finding requires its exact rule, location and evidence-based disposition;
there are no new suppressions or scanner-configuration changes.

## PostgreSQL runtime capability contract

| Capability role              | Intended login boundary     | Effective data authority                                                                                  |
| ---------------------------- | --------------------------- | --------------------------------------------------------------------------------------------------------- |
| `fardb_runtime_auth`         | `DATABASE_URL` / auth       | `SELECT` on `user_credentials`; no credential writes                                                      |
| `fardb_runtime_graph`        | `ASSET_GRAPH_DATABASE_URL`  | graph-domain DML required by repositories; rebuild-job `SELECT`/`INSERT`/`UPDATE`; GRAC `SELECT`/`INSERT` |
| `fardb_runtime_coordination` | `COORDINATION_DATABASE_URL` | `SELECT`/`INSERT`/`UPDATE`/`DELETE` on `distributed_locks`                                                |

GRAC remains physically immutable. PostgreSQL requires UPDATE authority and an UPDATE policy for
`SELECT ... FOR UPDATE`, so the graph capability receives UPDATE only on each GRAC primary-key `id` column and an
exact `fardb_graph_lock_v1` policy with `WITH CHECK (false)`. This supports lifecycle row locking but cannot perform
an update; immutable triggers continue to reject UPDATE, DELETE, and TRUNCATE as defense in depth.

Every runtime login must be `NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS`, own no protected FarDB object, have no
database/schema `CREATE`, and be a member of exactly the capability roles its URL needs. Do not grant runtime logins
direct table privileges. An explicitly combined physical target still uses scoped logins: the graph/reconciliation
runtime URL needs graph and coordination memberships, while the auth login needs only auth membership. Separated
graph and coordination URLs need one membership each. Startup rejects missing, extra, elevated, or drifted authority,
including direct or inherited access to another component's tables, columns, sequences, or ledger-owned routines on
a `combined` target.

### PostgreSQL request statement timeout

- **Configuration:** Ordinary PostgreSQL API request connections apply a server-side `statement_timeout`, configured
  by `POSTGRES_REQUEST_STATEMENT_TIMEOUT_MILLISECONDS` and defaulting to `120000` (120 seconds).
- **Validation:** The value must be an integer from `1` through PostgreSQL's `2147483647` millisecond maximum. Zero,
  negative, over-limit, empty, and non-integer explicit values fail settings validation.
- **Operational trade-off:** Lower values release locks and connections sooner but may cancel legitimate long-running
  graph or administrative statements. Higher values allow more work but retain blocked resources longer.
- **Startup override:** The read-only startup verifier keeps its independent 15-second bound and overrides the request
  setting while its operation guard is active.
- **Error boundary:** A PostgreSQL query-cancellation exception propagates through the existing DB-API boundary and the
  connection is closed. This setting adds no new HTTP status or protected diagnostic contract.
- **Database-specific exceptions:** SQLite and explicit migration connections retain their existing behavior.

CQ-03C evaluates `fresh-v1` targets through the read-only
`fardb-pg-catalog-v2+fardb-pg-scope-v2` gate. It compares exact ordered migration identities, the selected profile's
normalized catalog digest, and an explicit runtime-compatibility callback. The evaluator forces a read-only database
transaction, rolls it back after catalog access, and exposes only bounded counts, digests, status, category, and
reason codes. It never repairs schema or migration history.

Scope v2 defines the expected identities for eight legacy tables, eight composite types, 29 indexes, and the
restricted `public.is_requester_admin()` helper. Tables require forced RLS, zero policies, no column ACL entries,
and the reviewed table ACL. Each legacy identity must match its parent and owner. The helper requires an
approved definition digest and exact `proconfig`, including `search_path`. Each index requires its own approved
definition digest, validity, readiness, and applicable NULL uniqueness semantics. The helper and 29 legacy index baselines are ratified in `scripts/postgresql_drift.py`
from bounded diagnostic evidence (`cq03d-legacy-catalog-diagnostic-v1`). A partial or changed legacy
set remains `OUTSIDE_MANAGED_SCOPE`. The public report gives separate legacy and helper counts.

The exact table ACL follows the connected server version: PostgreSQL 15 and 16 use the seven reviewed table
privileges; PostgreSQL 17 also includes `MAINTAIN`.

Hosted legacy requires all eleven extensions with exact name, schema, and owner. The attested loopback fresh-v1 test
harness may use owner `test` or `postgres` for `plpgsql` alone when neither legacy inventory nor the helper is present.

The public result is `PASS`, `DRIFT_DETECTED`, or `EVALUATION_INCOMPLETE`. A detected primary category follows this
fixed precedence: `LEDGER_HISTORY_MISMATCH`, `PROVIDER_SCHEMA_DRIFT`, then `RUNTIME_COMPATIBILITY_MISMATCH`. An
unavailable check at the same or higher precedence, an unknown `public` object, an unknown profile, or an unadopted
lineage produces `EVALUATION_INCOMPLETE` with a null primary category. Treat either non-pass result as a deployment
blocker; do not broaden scope, infer ownership, or mutate the target to make the gate pass.

The profile digests in `supabase/ledger-profiles.json` are calibrated from identical clean results on disposable
PostgreSQL 15 and 16 builds. Changing a managed migration, catalog normalization, scope classifier, or profile
composition requires a reviewed manifest and digest update. CQ-03D remains a separately approved, permit-bound
hosted-history adoption workflow and never applies DDL.

## Profile manifest and protected target binding

Validate the immutable repository inputs before any execution:

```bash
python -m scripts.postgresql_ledger validate
```

Every configured PostgreSQL logical target must have one entry in a mode-`0600` JSON document named by
`FARDB_POSTGRES_TARGET_BINDINGS_FILE`. The document binds the exact manifest digest, algorithm
`fardb-target-fingerprint-v1`, logical target, profile, lineage, execution class, and three operator-attested immutable
identity inputs. Raw identity inputs are protected evidence: they are not a DSN, hostname, port, mutable project name,
or database name and must never be committed or printed.

Distinct physical targets use their matching single-component profile. Three aliases to one approved shared physical
target must all select `combined` and carry identical immutable identity inputs. Partial sharing, conflicting profiles,
different fingerprints for the same URL, one fingerprint for distinct protected inputs, missing values, control
characters, and a manifest-digest mismatch all stop with `TARGET_IDENTITY_INDETERMINATE` or a bounded profile-conflict
error before an engine, connection, or subprocess starts.

CQ-03B-R2 executes only `fresh-v1` targets classified `disposable` or `loopback`. It rejects `hosted-legacy-v1`, a
hosted execution class, known hosted Supabase endpoints, and a non-loopback hostname labelled as loopback. Every DSN
alias retained for a `combined` target passes that barrier independently before the first execution. Before CQ-03D it
also forbids `supabase link`, `db pull`, `migration repair`, either linked/URL reset variant, linked/project selection,
password flags, dry-run substitution, and any command other than the fixed projected `db push` with an explicit
operator URL. This means the R2 command is not authority to apply or adopt a hosted target.

## First setup or schema-relevant deployment

1. Stop traffic to an unprepared target, or run before deploying application instances that require the new schema.
2. Run the superuser capability-role bootstrap above once for each distinct PostgreSQL cluster. Record only bounded
   pass/fail evidence; never record the bootstrap URL.
3. Configure the existing database URL variables with migration-owner credentials for the intended graph,
   coordination, and auth boundaries. Existing URL precedence is unchanged.
4. For every PostgreSQL URL, prepare the protected target-binding document described above, set mode `0600`, and set
   `FARDB_POSTGRES_TARGET_BINDINGS_FILE` to its absolute path. Complete this only for an approved `fresh-v1`
   disposable or loopback target in R2.
5. Require the reviewed Supabase CLI version `2.114.0`. The migration container installs an exact checksum-pinned
   Linux AMD64 binary; a direct operator environment must provide the same version.
6. Configure `SECRET_KEY`. For initial credential provisioning, also configure `ADMIN_USERNAME`, `ADMIN_PASSWORD`, and
   optional `ADMIN_EMAIL`, `ADMIN_FULL_NAME`, or `ADMIN_DISABLED`.
7. Run:

   ```bash
   python -m scripts.migrate_database
   ```

8. Require exit status 0 and record only the emitted component names (`graph`, `coordination`, `auth`). Never record
   raw database URLs or secrets.
9. In the protected operator surface, create or select the three restricted login identities and grant
   only the applicable capability membership. For example, the reviewed equivalent of
   `GRANT fardb_runtime_graph TO <graph_login>` belongs on the graph boundary; use both graph and coordination
   memberships only when those boundaries deliberately share one URL. Do not paste login names or commands with
   credentials into public evidence.
10. Replace migration-owner URLs with the corresponding restricted-login URLs. Remove `ADMIN_PASSWORD` from the
    runtime environment, but keep `ADMIN_USERNAME` in production runtime configuration.
11. Start FastAPI. A compatibility failure is a deployment blocker: return to this procedure rather than broadening
    the app role.
12. Prove cold start and restart, exercise graph/coordination/auth runtime operations, and run the hosted readiness and
    database-authorization evidence required by the target environment.

### Production Compose operator path

The production Compose runtime never runs migrations during API startup and its `runtime` image contains neither the
Supabase CLI nor ledger sources. The separate `migration` image contains the checksum-pinned CLI and exact ledger. For
SQLite, routine schema migrations after an enabled administrator credential has been provisioned leave
`ADMIN_PASSWORD` unset, so the migration verifies the existing credential without replacing it:

```bash
# Obtain SECRET_KEY from the approved operator secret surface.
: "${SECRET_KEY:?SECRET_KEY must be set}"
: "${ADMIN_USERNAME:?ADMIN_USERNAME must remain set for migration}"
unset ADMIN_PASSWORD
docker compose -f docker-compose.production.yml --profile operator run --rm --build migrate
docker compose -f docker-compose.production.yml up -d api frontend
```

Use the password-bearing path only for initial credential provisioning:

```bash
# Obtain SECRET_KEY from the approved operator secret surface.
: "${SECRET_KEY:?SECRET_KEY must be set}"
export ADMIN_USERNAME=replace-with-the-initial-admin
read -r -s -p "Initial admin password: " ADMIN_PASSWORD
printf '\n'
export ADMIN_PASSWORD
docker compose -f docker-compose.production.yml --profile operator run --rm --build migrate
unset ADMIN_PASSWORD
docker compose -f docker-compose.production.yml up -d api frontend
```

The `migrate` service has no ports, is read-only apart from `/data` and `/tmp`, and does not remain running. It receives
`ADMIN_PASSWORD` only for the initial credential-provisioning invocation; routine migrations must leave that variable
unset, and the `api` service never receives it. For a permitted disposable/loopback PostgreSQL rehearsal, complete the
capability-role bootstrap, mount the mode-`0600` binding document without baking it into the image, set
`FARDB_POSTGRES_TARGET_BINDINGS_FILE` to the in-container path, and supply migration-owner URLs. Hosted execution and
history adoption remain blocked until CQ-03D.

The PostgreSQL rehearsal mount is intentionally supplied at invocation time so the protected document is never a
default Compose volume. Use an absolute host path outside the repository:

```bash
: "${FARDB_POSTGRES_TARGET_BINDINGS_HOST_FILE:?set an absolute path to the protected binding document}"
case "$FARDB_POSTGRES_TARGET_BINDINGS_HOST_FILE" in
  /*) ;;
  *) echo "binding document path must be absolute" >&2; exit 1 ;;
esac
chmod 0600 "$FARDB_POSTGRES_TARGET_BINDINGS_HOST_FILE"
docker compose -f docker-compose.production.yml --profile operator run --rm --build \
  --volume "$FARDB_POSTGRES_TARGET_BINDINGS_HOST_FILE:/run/secrets/fardb-postgres-target-bindings.json:ro" \
  --env FARDB_POSTGRES_TARGET_BINDINGS_FILE=/run/secrets/fardb-postgres-target-bindings.json \
  migrate
```

For an isolated PostgreSQL rehearsal, the opt-in integration contract accepts restricted DSNs only through
`FARDB_GRAPH_RUNTIME_DATABASE_URL`, `FARDB_COORDINATION_RUNTIME_DATABASE_URL`, and
`FARDB_AUTH_RUNTIME_DATABASE_URL`, with `RUN_POSTGRES_TESTS=1`. These values are secrets: run the test from an
approved operator environment and retain only bounded pass/fail evidence. The test does not create logins, grant
memberships, or change provider configuration.

When PostgreSQL graph and coordination are distinct, each receives only its component profile. Sharing is permitted
only when auth, graph, and coordination are all explicitly bound to one physical target with `combined`; the runner
never infers that choice. SQLite retains its historical shared local schema behavior. When no durable graph or
coordination URL is configured for a local demo, the command initializes only the auth database.

## Local SQLite initial-provisioning example

Store the local signing key once in the gitignored `.env.local` secret surface and reuse it unchanged for every later
run. If `.env.local` already exists, add a persistent `SECRET_KEY` entry through the approved local secret workflow;
do not regenerate the key.

```bash
umask 077
test -e .env.local || python -c 'import secrets; print("SECRET_KEY=" + secrets.token_urlsafe(32))' > .env.local
set -a
. ./.env.local
set +a
: "${SECRET_KEY:?SECRET_KEY must be set}"
export DATABASE_URL=sqlite:dev.db
export ADMIN_USERNAME=admin
read -r -s -p "Initial admin password: " ADMIN_PASSWORD
printf '\n'
export ADMIN_PASSWORD
python -m scripts.migrate_database
unset ADMIN_PASSWORD
python -m uvicorn api.main:app --reload --host 127.0.0.1 --port 8000
```

For later routine local migrations, preserve the existing administrator credential by leaving the bootstrap password
unset:

```bash
set -a
. ./.env.local
set +a
: "${SECRET_KEY:?SECRET_KEY must be set}"
export DATABASE_URL=sqlite:dev.db
unset ADMIN_PASSWORD
python -m scripts.migrate_database
python -m uvicorn api.main:app --reload --host 127.0.0.1 --port 8000
```

Set `ASSET_GRAPH_DATABASE_URL` and, when separated, `COORDINATION_DATABASE_URL` before the command when local work
requires durable graph/reconciliation persistence.

## CQ-03D approval pack and read-only preflight

The [readiness index](../enterprise-readiness-index.md#current-issue-and-evidence-status) links the completed
preflight and the separate history-marker record. This runbook describes the procedure for a newly authorized action.

CQ-03D is not an extension of the normal PostgreSQL migration command. It is a separate, manual, history-only
workflow for one selected hosted target after read-only evidence proves that its schema already equals the reviewed
repository ledger. This section prepares that decision; it does not authorize a connected target operation.

### Stage 1 — bounded read-only evidence collection

The evidence needed to decide whether to issue a preflight permit must be collected before that permit exists. This is
a separate, one-use authorization from the permit and authorizes only the read-only evidence collection described
here. It does not authorize a migration-history action, DDL, DML, or any provider configuration change.

Before any production connection, the named ratifier must approve and the operator must preserve a protected,
single-use collection authorization binding all of the following:

- exact reviewed repository SHA and `fardb-ledger-profiles-v1` manifest SHA-256;
- selected `combined` build profile and `hosted-legacy-v1` lineage;
- the approved target's opaque fingerprint and the proposed next canonical marker;
- the named operator, approval time, expiry, and initial `unused` state; and
- an explicit read-only evidence-collection scope with no history-marker action.

The collection authorization, target binding, connection inputs, and bounded result remain in protected operator
storage. Never put them or raw provider output in the repository, an issue, or a workflow log. The approval applies to
this SHA, manifest, target, profile, lineage, marker, operator, and validity window only. Any mismatch or expiry
requires fresh approval. The authorization is a strict JSON object with exactly these keys: `version`, `state`,
`repository_sha`, `manifest_sha256`, `profile`, `lineage`, `target_fingerprint_algorithm`, `target_fingerprint`,
`migration_timestamp`, `expected_catalog_digest`, `operator`, `ratifier`, `approved_at`, `expires_at`, and `scope`.
Use the version `fardb-cq03d-collection-authorization-v1`, initial state `unused`, and scope
`read-only-evidence-collection`. Use an absolute owner-only regular file with mode `0600`; symlinks and duplicate or
unknown fields are rejected. Before use, the ratifier may revoke it by changing only its state to `revoked` while it
remains in protected operator storage and no collection invocation is running. Immediately before the first
connection, the invocation locks the persistent sibling file `.<authorization-filename>.lock`, validates the
authorization again, writes a complete `consumed` JSON record to a protected temporary file, flushes it, and
atomically replaces the authorization. The shared sibling lock
allows only one concurrent consumer; it stays in protected storage and must not be deleted because all consumers
must coordinate on the same lock inode. A crash before replacement leaves the authorization unused and no connection
has occurred; after replacement it is consumed. This avoids exposing a partially truncated JSON document. `consumed`
and `revoked`
are final states. The invocation rejects expired, consumed, or revoked records. The attempt consumes the authorization
even if connection, identity proof, or a later check fails. Any retry requires a new ratifier approval and
authorization.

After approval, the operator must:

1. Reconfirm the exact clean SHA, validate the manifest offline, confirm its digest against the authorization, and
   verify the protected target binding, profile, lineage, and proposed marker. Stop on any mismatch.
2. Verify offline that only the documented direct or port-5432 Supabase session-pooler routes with
   `sslmode=verify-full`, the current
   project-specific Supabase CA obtained from the Supabase Connect dialog as the protected trust root, and the
   selected target's restricted runtime credentials are configured. For `combined`, require
   `FARDB_AUTH_RUNTIME_DATABASE_URL`, `FARDB_GRAPH_RUNTIME_DATABASE_URL`, and
   `FARDB_COORDINATION_RUNTIME_DATABASE_URL`; also require `FARDB_POSTGRES_TARGET_BINDINGS_FILE` and
   `FARDB_CQ03D_INSPECTION_DATABASE_URL`. Confirm each variable is non-empty before invoking the runner. Reject
   transaction pooling and any route or trust-root mismatch before proceeding.
3. Immediately before connecting, atomically consume the unused collection authorization as described above, then
   recheck the exact clean repository SHA. Stop if consumption fails or the SHA changed; the consumed authorization
   is not reusable. Recheck the approval window immediately before every new Stage 1 database connection. If the
   window expires during collection, stop before opening another connection; the consumed authorization remains
   spent and a retry requires fresh approval.
4. Prove live target identity for the inspection and required runtime routes before reading migration history or
   catalog state. Stop on an identity mismatch or indeterminate identity.
5. In read-only transactions, evaluate complete migration history against the six `hosted-legacy-v1` receipts and
   already-adopted canonical markers strictly before the proposed marker, the normalized catalog digest, and runtime
   compatibility through the restricted runtime routes. These are returned as one drift result; runtime compatibility
   may be evaluated even when history or catalog has a non-pass result. Only when the drift result is `PASS`, run
   runtime authority through the restricted runtime routes. The proposed marker must be the next canonical marker. Do
   not write or repair migration history.
6. Stop immediately after identity mismatch or indeterminate identity. If drift is non-pass, do not run runtime
   authority. Stop if any required result is unavailable or incomplete, if history is not the exact expected prefix,
   or if the actual catalog digest differs from the manifest's expected digest. Preserve only the bounded result and
   timestamp count in protected storage; discard raw provider output.

Run Stage 1 with the separate authorization file:

```sh
: "${FARDB_POSTGRES_TARGET_BINDINGS_FILE:?protected target-binding path required}"
: "${FARDB_CQ03D_INSPECTION_DATABASE_URL:?protected inspection DSN required}"
: "${FARDB_AUTH_RUNTIME_DATABASE_URL:?protected auth runtime DSN required}"
: "${FARDB_GRAPH_RUNTIME_DATABASE_URL:?protected graph runtime DSN required}"
: "${FARDB_COORDINATION_RUNTIME_DATABASE_URL:?protected coordination runtime DSN required}"
: "${FARDB_CQ03D_COLLECTION_AUTHORIZATION_FILE:?protected collection authorization path required}"
python -m scripts.postgresql_preflight --collection-authorization-file "$FARDB_CQ03D_COLLECTION_AUTHORIZATION_FILE"
```

The CLI accepts `FARDB_CQ03D_COLLECTION_AUTHORIZATION_FILE` or `FARDB_CQ03D_PERMIT_FILE` when the corresponding
argument is omitted. An explicit `--collection-authorization-file` selects Stage 1 and ignores a permit-file
environment default; an explicit `--permit-file` selects the permit-bound stage and ignores a collection-file
environment default. Supplying both explicit arguments, or setting both environment defaults without an explicit
selector, is rejected. The CQ-03D-01
`python -m scripts.postgresql_preflight --permit-file ...` command remains permit-bound and cannot run this first
stage. Do not create a provisional permit or substitute placeholder evidence to bypass that guard. Before any
production use, validate the exact invocation against disposable PostgreSQL, including concurrent consumption,
consumption on failed connection, and stopping after identity mismatch before history/catalog/runtime evidence
queries. Until that reviewed validation is available, keep the collection authorization unused and the hosted
connection on hold.

After a passing collection result, the ratifier reviews the result and the exact-head CQ-03B/C repository evidence.
Only then may the ratifier separately issue the exact-SHA, single-use preflight permit below, with references to the
protected passing results. The later migration-history marker remains a separate decision under issue #1908.

### Approval pack

After Stage 1 passes and is reviewed, the ratifier may issue a protected, single-use permit that binds exactly one
proposed history marker. Keep the
permit and its raw target evidence outside the repository and do not place its values in a pull request, issue,
workflow log, or this runbook.

The permit must contain all of the following:

- exact reviewed repository SHA;
- `fardb-ledger-profiles-v1` manifest SHA-256 and selected build-profile ID;
- selected lineage-profile ID and opaque `fardb-target-fingerprint-v1` target fingerprint;
- exactly one allowlisted canonical migration timestamp;
- the passing CQ-03B/C exact-head evidence references and expected/actual normalized catalog digest;
- passing history, runtime-compatibility, and runtime-authority evidence references;
- named ratifier, approval time, expiry, and an unambiguous consumed/revoked state; and
- an explicit declaration that the proposed action is history-only and must not apply DDL.

Do not issue a permit from an incomplete, stale, or substituted artifact. A changed SHA, manifest, profile, lineage,
target fingerprint, timestamp, expected or actual catalog digest, runtime authority, approval expiry, or evidence
status invalidates it before any command is considered.

### Permit-bound read-only preflight sequence

1. Confirm the checked-out SHA equals the permit SHA and the worktree contains no unreviewed migration, manifest, or
   normalizer change. Run the repository-only integrity check:

   ```bash
   python -m scripts.postgresql_ledger validate
   ```

   The emitted manifest SHA-256 must exactly equal the permit. Any other result stops the workflow.

2. In the protected operator surface, prepare the mode-`0600` target-binding and permit documents. The selected
   bindings use adapter ID `supabase-postgresql-routing-v1`, the protected Supabase project reference as
   `authority_namespace_id`, and the live positive `pg_database.oid` as `database_id`. The permit uses version
   `fardb-cq03d-preflight-permit-v1`, state `approved`, `history_only: true`, and `ddl_authorized: false`; it contains
   exactly the bindings listed in the approval pack plus non-empty `cq03b`, `cq03c`, `history`,
   `runtime_compatibility`, and `runtime_authority` evidence references.
3. Load the inspection and required restricted-runtime DSNs from the approved secret surface. Each must be a
   documented Supabase direct or port-5432 session-pooler route with `sslmode=verify-full` and an explicit trust-root
   file whose file and parent directory are not group/other-writable. The command rejects transaction pooling,
   unknown routing, caller PostgreSQL options, weak TLS, and replaceable trust roots. Set only the variables required
   by the selected profile:

   ```bash
   : "${FARDB_POSTGRES_TARGET_BINDINGS_FILE:?protected binding path required}"
   : "${FARDB_CQ03D_INSPECTION_DATABASE_URL:?protected inspection DSN required}"
   : "${FARDB_CQ03D_PERMIT_FILE:?protected permit path required}"
   # Set FARDB_AUTH_RUNTIME_DATABASE_URL, FARDB_GRAPH_RUNTIME_DATABASE_URL,
   # and/or FARDB_COORDINATION_RUNTIME_DATABASE_URL for the permit profile.
   python -m scripts.postgresql_preflight --permit-file "$FARDB_CQ03D_PERMIT_FILE"
   ```

4. The command proves every DSN's protected project reference and live database OID against the same target
   fingerprint in a read-only transaction, then rolls back. It internally runs the profile's history,
   normalized-catalog, and ADR 0007 runtime-authority checks with forced read-only helper connections, and runs each
   component's compatibility checks through that component's restricted runtime DSN. Missing, unavailable, or
   mismatched identity proof is `TARGET_IDENTITY_INDETERMINATE`; a caller cannot substitute a connector, runtime
   check, target, or subprocess runner. Failure to read or verify the identity of a retained runtime session
   aborts the run during either drift evaluation or runtime authority. The CLI exits with status 1 and emits
   only the bounded identity diagnostic on stderr, including a fixed reason and route label when available.
   It emits no JSON report, even if drift evaluation already finished, and migration parity does not run.
5. For `hosted-legacy-v1`, the actual history must be the six reviewed receipts plus already adopted canonical
   markers strictly before the permit timestamp. The permit timestamp must be the next canonical marker. Only after
   all earlier checks pass, pinned Supabase CLI `2.114.0` runs read-only `migration list` against a disposable
   projection containing that one marker and an explicit permit-bound `--db-url`. The allowlist rejects `--linked`,
   `--project-ref`, `--local`, password flags, dry-run, repair, push, reset, pull, and retained link or branch state.
6. Require overall `PASS`, equal required/evaluated counts, separate `PASSED` results for identity, history, catalog,
   runtime compatibility, runtime authority, and migration parity, plus matching expected/actual catalog digests.
   Record only the bounded JSON result and timestamp count; discard raw provider output. Any non-pass result stops.
7. Recheck the permit bindings immediately before any later history action. A target or evidence change after the
   earlier read-only checks is not a warning: revoke the permit and begin again with fresh evidence.

The CQ-03D-01 operator command is a reviewed repository capability only after its implementing change merges and
passes exact-head gates. Its contract ratification is not a target approval: no database-connected invocation is
authorized until a separate protected permit and target decision exist. It stops after evidence collection and does
not perform the later history action.

### Prohibited actions and future execution boundary

Until a separate permit is ratified and every read-only preflight result is `PASS`, do not run `supabase db pull`,
`supabase db push`, `supabase db push --dry-run`, `supabase migration repair`, `supabase db reset`, provider SQL,
dashboard SQL, direct DDL/DML, grants, role changes, credential changes, provider-link operations, or deployment
actions against the hosted target.

The later CQ-03D execution workspace may perform only a fixed argument-array equivalent of
`supabase migration repair <timestamp> --status applied --db-url <permit-bound-dsn>` after it rechecks every binding.
The operator interface must obtain that DSN from the protected binding whose immutable identity matches the permit;
it must reject an operator-supplied target override, `--linked`, `--project-ref`, `--local`, and retained CLI link or
branch state before the subprocess starts. It must immediately repeat migration-list parity, normalized drift, runtime
compatibility, runtime authority, and the no-unexpected-pending
`supabase db push --dry-run --db-url <permit-bound-dsn>` verification against that same enforced target. It stops on
any non-`PASS` result and never applies DDL. The permit is then marked consumed outside the repository; it cannot
authorize another timestamp or retry.

### Bounded evidence record

Record the exact SHA, manifest SHA-256, profile ID, lineage ID, opaque target fingerprint, one timestamp, ratifier and
permit lifecycle, public drift status/category/reason codes/counts/digests, bounded parity result, and pass/fail
outcomes. Exclude raw database URLs, hostnames, project references, credentials, role identities, live object names,
raw SQL, provider output, and restricted diagnostics.

## Failure and rollback

- A missing-schema or incompatible-schema startup error is evidence that the operator step did not complete against
  the runtime target. Do not retry by granting CREATE, ALTER, TRIGGER, ownership, or grant-management authority to the
  application role.
- A missing PostgreSQL capability role causes the forward migration to fail without creating it. Run the static
  superuser bootstrap against the disposable/loopback cluster, remove the superuser connection from the environment,
  and rerun only after all target bindings are revalidated.
- `TARGET_IDENTITY_INDETERMINATE` means identity evidence, file protection, manifest binding, or alias resolution is
  incomplete. Do not infer an identity or broaden a profile.
- A hosted-write-barrier failure is expected for hosted or legacy targets in CQ-03B-R2. Do not bypass it with direct
  CLI, provider SQL, link state, another credential, or migration-history repair; CQ-03D requires separate approval.
- If the command fails, retain the target for diagnosis when safe, use the backup/restore procedure for destructive or
  partial migration concerns, and rerun only after the cause is understood.
- Code rollback may restore the prior application version, but database rollback follows the schema change's reviewed
  rollback/restore plan. Restoring the old startup mutation path is not an operational recovery procedure.
- Stop for human review when a new migration tool, dependency, credential channel, destructive provider action, or
  schema-history decision is required.

## T1 inactive tenant identity foundation

The forward auth-ledger migration adds the tenant registry, immutable principals,
membership grants, retirement records and revocations. It does not classify
existing accounts or resources. The graph and coordination ledgers remain
unchanged. Auth and combined catalog identities must be qualified together
against PostgreSQL 15 and 16.

### Non-rolling cutover and recovery contract

T1 is **not** rolling-upgrade compatible with pre-T1 application binaries because
runtime authority verification is bidirectionally incompatible across the
`20261222000100_add_tenant_identity_registry.sql` boundary:

- **Pre-T1 code against T1 schema:** pre-T1 `verify_runtime_access_catalog()`
  rejects any non-internal trigger on `public.user_credentials`, so the new
  `tenant_bound_account_immutable` trigger causes startup authority verification
  to fail closed with `SchemaCompatibilityError`.
- **T1 code against pre-T1 schema:** T1 `verify_runtime_access_catalog()`
  requires `tenant_bound_account_immutable` and all five `TENANT_IDENTITY_TABLES`
  with exact RLS, grants, policy, and triggers, so an unmigrated database fails
  closed with `SchemaCompatibilityError`.

Execute T1 deployment only within a **maintenance window**:

1. Take and verify a pre-migration database backup/snapshot.
2. Stop and drain all application replicas and workers running pre-T1 code.
3. Apply `20261222000100_add_tenant_identity_registry.sql` under the isolated
   migration owner and verify the applied profile and catalog digest.
4. Deploy and start T1 application code, confirming `verify_runtime_authority()`
   passes before restoring traffic.

**Recovery:** An ordinary application-code rollback after applying the T1
migration is **not safe** and will fail startup authority verification. If
recovery is required after migration, either:

- forward-fix on T1 application code, or
- stop all application processes and restore the verified pre-migration database
  backup into a clean target before starting pre-T1 application code. Do not
  drop triggers or registry tables in place on a live database to force a code
  rollback.

Use the existing isolated migration owner only for authorized disposable
rehearsals. Runtime auth receives SELECT on the new tables and no write
privileges. Production provisioning privileges require a separate
least-privilege review and approval. Do not supply migration-owner credentials
to application processes.

The disposable SQLite rehearsal is available through
`python -m scripts.provision_tenant_identity --disposable-rehearsal`.
SQLite installation requires an explicit transaction and enabled foreign keys.
No automatic installation or identity activation occurs at startup.
