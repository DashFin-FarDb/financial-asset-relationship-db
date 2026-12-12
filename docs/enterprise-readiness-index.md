# Enterprise Readiness Index

**Publication date:** 2026-07-15
**Last reconciled:** 2026-12-10 against GitHub main at `717568c46` (PRs `#2084`–`#2091`) and the linked issue records.
**Purpose:** Single entry point for enterprise-readiness audit, roadmap, PR plan, release criteria, and release evidence

## Where to start

| Task                                                                                 | Document                                                                                                                                                              |
| ------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Check completion criteria for a tracked item                                         | [Enterprise readiness checklist](roadmap/enterprise-readiness-completion-checklist.md)                                                                                |
| Locate the #2095 source revisions, owners and evidence gaps                          | [Delivery baseline](roadmap/production-delivery-matrix.md)                                                                                                            |
| Qualify a release or collect its evidence                                            | [Release checklist](release-checklist.md) and [release evidence pack](release-evidence-pack.md)                                                                       |
| Understand promotion, rollback, and recovery                                         | [Deployment operating model](enterprise-deployment-operating-model.md) and [backup and restore runbook](runbooks/backup-restore-dr.md)                                |
| Change a rebuild or recovery path                                                    | [State machine and operating authority](governance/state-machine-and-operating-authority.md)                                                                          |
| Verify database authorization                                                        | [ADR 0007](adr/0007-database-authorization-boundary.md) and [database authorization runbook](runbooks/database-authorization-closure.md)                              |
| Capture evidence or run an operational drill                                         | [Evidence capture framework](operations/operational-evidence-capture-framework.md) and [drill and scale pack](testing/operational-drill-and-scale-validation-pack.md) |
| Onboard tenants, domains, agents, or inspect the Ingestion Airlock & ADR 0014 Outbox | [FarDb-GRAC-AGC Onboarding, Airlock & Outbox Guide](fardb-grac-agc-onboarding-and-airlock-guide.md)                                                                   |

## Executive Summary

The repository has moved from enterprise-readiness remediation into release-evidence execution.
The merged PR #1287-#1301 sequence means the durable persistence path, startup/reload integration,
durable promotion checker, API contract cleanup, recovery/governance hardening, failure-mode
validation, security/governance documentation, DR documentation, and release evidence pack are now
part of the repository baseline.

Boundary hardening follow-ups are tracked as stable IDs **H-P0-\*** … **H-P3-\*** in
[Release Evidence Pack — Hardening backlog](release-evidence-pack.md#hardening-backlog-p0p3)
and mirrored on the [enterprise-readiness PR board](archive/enterprise-readiness-pr-board.md#hardening-backlog-p0p3).
RC dispatch defaults to `hardening_tier=P0` (strict hosted readiness). Soft rehearsal uses `hardening_tier=none`.
Cumulative tiers `P1`, `P2`, and `P3` are wired in `.github/workflows/release-evidence-verify.yml` (PR #2010) and validated by `tests/unit/test_hardening_tier_workflow.py`.

Staging H-P0-04 is Satisfied by the SHA-bound record `db_authz: PASS|run-30002002715`, and strict stale-owner
restart composition is Satisfied - automated. Neither result is inherited by a later hosted target or release SHA.

The remaining work is no longer primarily architectural. It is concentrated in live release evidence and bounded follow-up hardening:

- fresh SHA-bound database authorization evidence when a production artefact is selected for promotion;
- hosted promotion evidence showing durable graph truth in the target environment (coordinated via
  `.github/workflows/release-evidence-verify.yml` and attached target-environment outputs);
- DR restore rehearsal evidence against the documented backup/restore process;
- release-commit security scanner review and named operator sign-off (captured/reviewed via
  `.github/workflows/release-evidence-verify.yml` plus scanner workflows);
- deployment-specific scale or drill evidence when the release profile requires it. The November PG18 baseline
  and five completed scratch drills remain the evidence for their recorded scopes (#1983 and #1982).

The DR documentation gap is closed at the strategy and runbook level through [ADR 0005](adr/0005-backup-restore-dr-strategy.md) and the [backup/restore/DR runbook](runbooks/backup-restore-dr.md). Final enterprise release readiness still requires operators to rehearse restore at least once and record the evidence in the release process.

### Dated evidence update — 2026-11-19

PR [#1925](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/1925) (merged 2026-11-19, `966133f97`) adds
advisory local
scale and functionality observations plus an operator-reported host-attested PostgreSQL 16.14 disposable ledger-profile
proof. These results improve coverage of the project’s persistence and analysis behavior but do not establish a
production-scale asset-graph workload or hosted staging. The PostgreSQL run’s exact source SHA and manifest SHA were
not captured. See the
[production-scale checklist item](roadmap/enterprise-readiness-completion-checklist.md#12-production-scale-validation)
for the evidence boundary and remaining criteria.

### Dated evidence update — 2026-11-27

Between PRs #1965 and #1990 (through `main@de676fc64`), the following non-Actions readiness milestones landed:

- **H-P1–H-P3 hardening backlog (PRs #1965–#1975):** All 11 hardening IDs implemented and merged (`H-P1-04`,
  `H-P2-01`–`H-P2-05`, `H-P3-01`–`H-P3-05`), and the `H-P2-03` single-running-job partial unique index was
  applied live to hosted Supabase with SHA-bound verification
  (`docs/evidence-records/hp203-single-running-index-migration-48a36108.md`, PR #1976). The cumulative
  `hardening_tier` P1–P3 workflow wiring subsequently merged in PR #2010 and #1917 closed.
- **Operational drills (PR #1982, closing #1919):** All 5 representative operational drills executed and passed (`docs/testing/operational-drill-execution-records.md`).
- **Production-scale validation (PR #1983, closing #1918):** Deterministic `SCALE10K` (10,000 assets / 50,000 directed relationships) PostgreSQL 18.6 baseline recorded (`docs/evidence-records/production-scale-pg18-baseline-2026-11-27.md`).
- **Multi-region / advanced hosting strategy (PR #1984, closing #1920):** Accepted Active-Passive single-writer topology in `docs/adr/0012-multi-region-and-advanced-hosting-strategy.md`.
- **Operator sign-off (PR #1985, closing #1914):** SHA-bound operator sign-off recorded in `docs/evidence-records/operator-signoff-bf624469-2026-11-27.md`.
- **Documentation hygiene (PRs #1986–#1992):** Archived 118 historical root/`docs/` files locally with SHA-256 manifests and refreshed core developer, readiness, strategy, and agent docs.
- **Security, resilience, concurrency & performance (PRs #1993–#2000, #2008, #2011):** Added JWT key rotation (`JWT_KEY_ID`, `JWT_PREVIOUS_SECRET_KEYS`) and `jti` revocation (`POST /api/auth/logout`), shared rate-limit store precedence and fail-closed guard (`RATE_LIMIT_STORAGE_URI`, `REQUIRE_SHARED_RATE_LIMIT_STORE`), Playwright E2E smoke suite (`npm run test:e2e`), resilient ingestion adapter (`src/data/ingestion_resilience.py`), atomic monotonic fencing CAS, rebuild `Idempotency-Key` support, PostgreSQL chunked bulk upsert fast path, 0-alert Dependabot remediation (`filelock==4.2.1`, `minimatch==11.0.9`), and application RBAC role hierarchy (`resolve_user_roles`, `require_roles`, JWT `roles` claim, assertion proposer guard).
- **Full-stack observability, readiness & release automation (PRs #1995, #2001–#2007, #2009–#2010):** Wired Grafana dashboard auto-provisioning (`api-overview.json`, `rebuild-operations.json`, `slo-compliance.json`, `graph-postgres-bridge.json`), Prometheus/Alertmanager routing, Grafana datasource plugins (`vercel`, `netlify`, `sentry`), Graph↔DB boundary metrics (`fardb_graph_persistence_configured`, `graph_projection_last_published_timestamp_seconds`, `graph_db_persistence_duration_seconds`), optional OTLP tracing (`src/observability/tracing.py`) and JSON log file output (`LOG_FILE_PATH`), strict `GET /api/ready` readiness probe, security/resilience Prometheus metrics, production Docker `/api/ready` healthcheck and env passthroughs (`Dockerfile.api`, `docker-compose.production.yml`), and cumulative `hardening_tier` P1–P3 workflow wiring (`#1917`).

### Dated evidence update — 2026-12-10

Between PRs `#2084` and `#2091` (through `main@717568c46`), seven Enterprise Readiness code slices (plus documentation sync `#2089`) landed in dependency order while keeping the frozen `grac.v1` schema and SQLite + PostgreSQL parity intact (see [FarDb-GRAC-AGC Onboarding, Airlock & Outbox Guide](fardb-grac-agc-onboarding-and-airlock-guide.md) for the complete file/dependency map and verification runbook):

- **GRAC Dirty-Data Ingestion Airlock (PR `#2084`, `df525afaa`):** Fail-closed security gate, bounded packet listener, float-free normalizer, deterministic entity resolver, SHA-256 hash-chained quarantine ledger, API/MCP connectors, `api/routers/ingestion.py`, and `scripts/ingest_grac_data.py`.
- **ADR 0015 Shared-Edge Legacy Overlay Guard (PR `#2085`, `b3da4ee32`):** Fail-closed ambiguity guard in `src/logic/relationship_projection.py`.
- **Tenant Isolation Parity (PR `#2086`, `4d10589e5`):** Enforced `TenantContext` across authenticated Ingestion Airlock and GRAC assertion command routes, single-pass `_decode_token_claims` with fail-closed blank JWT `tenant_id` validation in `api/auth.py`, tenant-scoped `ingestion_idempotency_store`, and `tenant_boundary` denial metrics.
- **ADR 0014 Durable `airlock_*` Staging Tables & Two-Step Outbox (PR `#2087`, `8796d0179`):** Standalone `AirlockBase` ORM (`airlock_staging_items`, composite PK `(tenant_id, staging_id)`, zero FKs into `relationship_*`), pure I/O-free `src/ingestion/outbox_emitter.py` (RFC 9562 UUIDv8), fail-closed canonical metadata allowlist (`allow_nan=False`), `AuthorityContext` separation (`proposer != reviewer`), and crash-safe `AirlockStagingRepository.emit_approved_to_grac()` with mandatory `commit_graph()` and proposition-equivalence verification on `idempotent_ack`.
- **FarDb-GRAC-AGC Unified Onboarding Stack (PR `#2088`, `46c942535`):** 4-plane onboarding core (`src/onboarding/`), `/api/onboarding/*` routes (fail-closed on `AuthoritativeGraphUnavailableError` with disclosure-safe AGC and Ingestion Airlock readiness), `X-Tenant-ID` CORS support, Next.js `OnboardingHub.tsx`, and `scripts/fardb_onboard.py`.
- **Row-Level `tenant_id` Ownership on Rebuild Jobs & Quarantine Ledger (PR `#2091`, `a7f90426a`):** Added indexed `rebuild_jobs.tenant_id` (SQLite additive migration + forward-only PG18 graph-ledger migration `20261210150000_add_rebuild_job_tenant_id.sql` with exact `catalog_sha256` digests in `supabase/ledger-profiles.json`), declarative `Depends(get_tenant_context)` across `api/routers/graph_admin.py` preserving Stage 5C guards, and versioned `v1`/`v2` `QuarantineEntry` `tenant_id` ownership wired end-to-end through `GET /api/ingestion/quarantine`.
- **ADR 0014 Airlock Staging & Outbox HTTP Routes (PR `#2090`, `717568c46`):** Wired `POST/GET /api/ingestion/staging`, `GET /api/ingestion/staging/{staging_id}`, `POST /api/ingestion/staging/{staging_id}/decision`, and `POST /api/ingestion/staging/{delivery_key}/emit` to `AirlockStagingRepository`, enforcing immutable staging metadata verification, atomic `idempotent_replay` reporting, and fail-closed `503` on explicit SQLite staging/graph file collisions.

### Current issue and evidence status

| Work                        | Status and scope                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| CQ-03D-02 preflight         | [#1907 closed](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1907#issuecomment-7201350568) on 26 November with a bounded hosted read-only PASS on `24917b6fb911ea75af41228279c3d0bb871c8d74`.                                                                                                                                                                                                                                                                                                                                                                                  |
| CQ-03D history marker       | [#1908 closed](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1908#issuecomment-7201440599) with a separately ratified history-only action and post-action PASS on the same SHA. The closure records an unchanged catalog digest. A future action requires its own authorization.                                                                                                                                                                                                                                                                                               |
| Completed readiness items   | #1910 staging baseline, #1911 hosted durable smoke, #1914 operator sign-off, #1916 observability, #1917 hardening and workflow wiring, #1918 local PG18 scale baseline, #1919 scratch drills, and #1920 topology decision are closed in their recorded scopes.                                                                                                                                                                                                                                                                                                                                           |
| Release and hosted evidence | [#1909](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1909), [#1912](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1912), [#1913](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1913), [#1915](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1915), and [#1923](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1923) remain open. GitHub Actions billing restoration enables dispatch. Closure still requires applicable exact-candidate checks, evidence and sign-off. |
| Scratch drill records       | #1977–#1981 remain open as evidence records for passed scratch drills under closed parent #1919.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |

The [release evidence pack](release-evidence-pack.md) defines the release proof. The
[completion checklist](roadmap/enterprise-readiness-completion-checklist.md) applies those criteria to each tracked item.
[PR #2044](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2044) landed the CircleCI repair for developer
tracing dependencies and auth/rebuild regression coverage. Rebuild-job and quarantine-ledger row-level tenant ownership subsequently landed in [PR #2091](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2091) (`a7f90426a`).

## Roadmap Status Snapshot

Status legend follows the [Release Evidence Pack](release-evidence-pack.md): **Satisfied - automated**, **Satisfied - documented**, **Satisfied - manual evidence required**, **Partially satisfied**, and **Blocked**.

| Status                               | Current items                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| ------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Satisfied - automated                | PR 1 durable graph persistence; PR 2 startup load/save integration; PR 4 core density, asset pagination, and frontend/backend contract seams; PR 5 RecoveryGate/reconciliation control-plane path; PR 7 CI-bounded failure-mode and representative-scale validation; strict stale-owner restart composition; H-P1–H-P3 hardening implementations (#1965–#1975) and cumulative `hardening_tier` P1–P3 workflow wiring (#2010); full observability/readiness/RBAC/Dependabot hardening (#1993–#2011) |
| Satisfied - documented               | PR 6 distributed hosting semantics; PR C governance/state-machine authority; production architecture, deployment operating model, and ADR 0012 multi-region strategy; all 5 operational drills (#1982); PG18 `SCALE10K` baseline (#1983); SHA-bound operator sign-off (#1985)                                                                                                                                                                                                                      |
| Satisfied - manual evidence required | PR 3 hosted durable promotion proof for the target environment; fresh SHA-bound production database authorization evidence when that target is promoted; PR 8 security scanner summary, exception review, and release sign-off; PR 9 restore rehearsal and post-restore smoke evidence                                                                                                                                                                                                             |
| Partially satisfied                  | Hosted platform rollout of optional production controls (shared Redis rate-limit store, Grafana Cloud alerting rule upload, and GitHub Environment reviewer/branch-protection settings under `H-P1-04` / `H-P3-05`; repository code and `hardening_tier` P1–P3 workflow wiring are complete)                                                                                                                                                                                                       |
| Blocked                              | Remaining live workflow evidence dispatches (`#1909`, `#1912`, `#1913`, `#1915`, `#1923`) — including hosted promotion evidence, target-specific database authorization evidence where applicable, release-commit security scanner review, and DR restore rehearsal via `.github/workflows/release-evidence-verify.yml` and `post-recovery-readiness.yml` — are blocked on GitHub Actions billing restoration.                                                                                     |

## Historical records

The [readiness audit](audits/enterprise-readiness-audit.md) and [original roadmap](archive/enterprise-readiness-roadmap.md)
explain the delivery sequence. The [PR plan](archive/enterprise-readiness-pr-plan.md),
[PR board](archive/enterprise-readiness-pr-board.md), and [strategy snapshot](archive/current-state.md)
retain earlier checkpoints. The [continuity ledger](strategy/fardb-project-continuity.md) traces decisions to their evidence.

## Operational Rule

If a change touches production behavior, deployment, security, persistence, recovery, or release promotion, it should be mapped back to the release evidence pack and the canonical state-machine authority before implementation begins.

Repository tests and documentation may satisfy implementation evidence, but staging and production promotion require target-environment evidence. A bounded health response alone must not be treated as durable graph truth.
