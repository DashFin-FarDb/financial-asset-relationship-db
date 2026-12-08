---
title: "Enterprise Readiness Completion Checklist"
---

# Enterprise Readiness Completion Checklist

For the broader enterprise-readiness index, see [docs/enterprise-readiness-index.md](../enterprise-readiness-index.md).

**Publication date:** 2026-11-16
**Status reconciliation:** 2026-11-29
**Purpose:** Completion criteria and boundaries for tracked enterprise-readiness items
**Scope:** Navigation and completion tracking only. This page does not change gate status, authorize any hosted
operation, or replace the evidence authorities it summarizes.

## How To Use This Checklist

Each item below lists:

- **Status** — recorded outcome or evidence still required. See the [current issue status](../enterprise-readiness-index.md#current-issue-and-evidence-status) for closure links.
- **Completion criteria** — every applicable unchecked requirement on an open item must be met before closure.
  A closed issue records an outcome within the scope of its linked evidence. Closure may record an accepted decision,
  documentation, or a verified execution. For an execution claim, use the linked run evidence for the exact target and
  candidate. Apply any relevant unchecked criteria again when qualifying a later target or candidate.
- **Non-negotiable boundary** — what the item must never do, even when convenient.
- **PR mapping** — each item maps to a single-decision PR (or, where stated, one PR per sub-item) under the
  repository's one-decision-per-PR rule in [PR Scope Guardrails](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/PR_SCOPE_GUARDRAILS.md). Evidence-only items close
  through an evidence record and its tracking issue; any repository change they need is still one decision per PR.

Sources for gate criteria and historical context:

- [Enterprise Readiness Remediation Roadmap](../archive/enterprise-readiness-roadmap.md)
- [Enterprise Readiness Index](../enterprise-readiness-index.md)
- [Enterprise Deployment Operating Model](../enterprise-deployment-operating-model.md)
- [Enterprise Release Checklist](../release-checklist.md)
- [Roadmap Status](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/ROADMAP_STATUS.md) (historical snapshot; used only for the Phase 1.4 item list)

Supporting detail is linked from each item. When this checklist and a source authority disagree, the source authority
wins and this checklist must be corrected in its own PR. Checking a box here is not evidence; the linked evidence record
or tracking issue is.

General rules that apply to every item:

- Repository CI success and `GET /api/health/detailed` alone are never hosted durable graph proof.
- No secrets, raw connection strings, role inventories, full graph dumps, or unredacted logs in any PR, issue, or
  evidence record.
- Evidence is SHA-bound. Approval for one release SHA or target is not inherited by a later SHA or target.
- A PR that changes governed rebuild/recovery/persistence behaviour must update
  [State Machine and Operating Authority](../governance/state-machine-and-operating-authority.md) or prove the canonical
  interpretation is unchanged.

## Summary

| #   | Item                                     | Status                                 | Depends on | Tracking                                                                              |
| --- | ---------------------------------------- | -------------------------------------- | ---------- | ------------------------------------------------------------------------------------- |
| 1   | CQ-03D-02 hosted read-only preflight     | Closed — bounded hosted preflight PASS | —          | [#1907](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1907) |
| 2   | CQ-03D migration-history marker          | Closed — history-only marker PASS      | 1          | [#1908](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1908) |
| 3   | RC1 release evidence capture             | Open — exact-candidate evidence        | 4, 5, 6, 8 | [#1909](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1909) |
| 4   | Staging deployment operating baseline    | Closed — recorded staging baseline     | —          | [#1910](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1910) |
| 5   | Hosted durable promotion smoke           | Closed — recorded hosted smoke         | 4          | [#1911](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1911) |
| 6   | SHA-bound `db_authz` evidence            | Open — production SHA-bound evidence   | 4          | [#1912](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1912) |
| 7   | DR restore rehearsal                     | Open — target restore evidence         | 4          | [#1913](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1913) |
| 8   | Operator sign-off                        | Closed — recorded candidate sign-off   | —          | [#1914](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1914) |
| 9   | Post-rollback drill                      | Open — target execution evidence       | 4, 5       | [#1915](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1915) |
| 10  | Phase 1.4 observability metrics (a–d)    | Closed — observability implementation  | —          | [#1916](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1916) |
| 11  | H-P1–H-P3 hardening backlog              | Closed — hardening and tier wiring     | —          | [#1917](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1917) |
| 12  | Production-scale validation              | Closed — advisory local PG18 baseline  | 4          | [#1918](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1918) |
| 13  | Operational drills execution             | Closed — five scratch drills passed    | 4, 8       | [#1919](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1919) |
| 14  | Multi-region / advanced hosting strategy | Closed — ADR 0012 strategy decision    | 3, 7, 12   | [#1920](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1920) |

The [roadmap](../archive/enterprise-readiness-roadmap.md#proposed-delivery-order) records the original delivery order.

## 1. CQ-03D-02 hosted read-only preflight

**Status:** Closed with a hosted read-only PASS in [#1907](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1907#issuecomment-7201350568) on `24917b6fb911ea75af41228279c3d0bb871c8d74`. The
[database migration authority runbook](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/runbooks/database-migration-authority.md#cq-03d-approval-pack-and-read-only-preflight)
owns the procedure for any newly authorized target.

**Sources:** [Roadmap — CQ-03 programme](../archive/enterprise-readiness-roadmap.md#current-critical-path-programme--cq-03-postgresql-ledger-adoption),
[Database migration authority runbook — CQ-03D](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/runbooks/database-migration-authority.md#cq-03d-approval-pack-and-read-only-preflight),
[Operating model — PostgreSQL migration authority](../enterprise-deployment-operating-model.md#postgresql-migration-authority).

### Completion criteria

The issue closure records the evidence for this execution. Use the runbook and a fresh authorization to assess a future execution.

### Non-negotiable boundary

Read-only evidence collection only. No DDL, no DML, no grant, role, credential, deployment, or provider-configuration
change; no `supabase db pull`, `db push` (including `--dry-run`), `migration repair`, `db reset`, provider/dashboard SQL,
or link operations. A passing preflight does **not** authorize the migration-history marker (item 2). Permit and raw
target evidence never enter the repository, an issue, or a workflow log.

**PR mapping:** No repository change is expected. Any recorded outcome or status reconciliation is one docs-only
single-decision PR.

## 2. CQ-03D migration-history marker

**Status:** Closed with a separately ratified history-only marker and post-action PASS in
[#1908](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1908#issuecomment-7201440599)
on the same SHA. The closure records an unchanged catalog digest.

**Sources:** [Roadmap — CQ-03 programme](../archive/enterprise-readiness-roadmap.md#current-critical-path-programme--cq-03-postgresql-ledger-adoption),
[Database migration authority runbook — CQ-03D](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/runbooks/database-migration-authority.md#cq-03d-approval-pack-and-read-only-preflight).

### Completion criteria

The closure records separate approval, marker presence, and post-action verification for the named SHA and target.

### Non-negotiable boundary

History-only reconciliation: no DDL; no DML beyond one permit-bound history marker; no grant, role, credential,
deployment, or provider-configuration change.

**PR mapping:** One single-decision PR (or evidence record) for the marker outcome; never bundled with item 1 or any
schema change.

## 3. RC1 release evidence capture

**Status:** Open for current release evidence. RC1 is approved for its June 2026 SHA only; a later
candidate needs its own record (H-P0-06).

**Sources:** [Roadmap — Release Evidence Now](../archive/enterprise-readiness-roadmap.md#release-evidence-now),
[Release checklist — Release Gates](../release-checklist.md#release-gates),
[Release Evidence Pack — Attachment Checklist](../release-evidence-pack.md#release-evidence-attachment-checklist),
[PR board — Remaining Dedicated Follow-ups](../archive/enterprise-readiness-pr-board.md#remaining-dedicated-follow-ups).

### Completion criteria

- [ ] An immutable release-candidate SHA is selected and an RC evidence issue is opened from
      `.github/ISSUE_TEMPLATE/release_candidate_evidence.md`.
- [ ] CI run for the release commit is linked.
- [ ] `.github/workflows/release-evidence-verify.yml` is dispatched with `hardening_tier=P0` and hosted readiness does
      not SKIP.
- [ ] Hosted readiness with `--require-persistence` is attached (item 5).
- [ ] Redacted `/api/health/detailed` and `/api/assets?per_page=1` (or approved sentinel) output is attached.
- [ ] Security scanner summary and approved exception records, if any, are attached.
- [ ] Named operator sign-off is attached (item 8).
- [ ] DR restore rehearsal and post-restore smoke evidence are attached (item 7), or explicitly marked pending when the
      release is not final enterprise sign-off.
- [ ] A live RC evidence record under `docs/evidence-records/` collates the artifacts, the current gate state, and the
      required hardening markers; RC1 is not reused as CURRENT for a later SHA.

### Non-negotiable boundary

Evidence capture only: no API or runtime change is bundled. Release-checklist gates are not marked complete from
repository tests alone.

**PR mapping:** One single-decision docs PR adding the RC evidence record for the selected SHA.

## 4. Staging deployment operating baseline

**Status:** Closed in [#1910](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1910).
The [staging baseline evidence record](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/evidence-records/staging-operating-baseline-2026-11-26.md)
captures the target mapping, named operators and report for that baseline.

**Sources:** [Roadmap — Target-Environment Proof Next](../archive/enterprise-readiness-roadmap.md#target-environment-proof-next),
[Staging Deployment Operating Baseline](../staging-deployment-operating-baseline.md#staging-promotion-checklist),
[Operating model — Environment Separation](../enterprise-deployment-operating-model.md#environment-separation).

### Completion criteria

- [ ] Staging Vercel project/deployment mapping for frontend and backend/API traffic is recorded.
- [ ] Staging database provider is recorded and redacted app/auth, graph, and coordination boundary labels are attached.
- [ ] `DATABASE_URL` and `ASSET_GRAPH_DATABASE_URL` presence is confirmed, and `ASSET_GRAPH_DATABASE_URL` is distinct
      from `DATABASE_URL` or an approved exception is recorded.
- [ ] `COORDINATION_DATABASE_URL` presence is confirmed when coordination is separated, or the documented fallback is
      recorded.
- [ ] The staging GitHub Environment holds the asset-graph, auth/app (or postgres fallback), and coordination secrets
      required by the H-P0-04 authz gate.
- [ ] Every preview used as evidence is labelled `durable` or `non-durable`.
- [ ] No item in the staging Promotion Decision Rule is blocking.

### Non-negotiable boundary

No secrets or raw connection strings are recorded. Non-durable preview evidence never substitutes for staging durable
graph evidence. Not bundled with DR restore implementation.

**PR mapping:** One single-decision docs PR updating the staging provider record/evidence.

## 5. Hosted durable promotion smoke

**Status:** Closed in [#1911](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1911)
for the recorded hosted smoke. Apply these criteria again for a later promotion.

**Sources:** [Operating model — Verification and Smoke Testing](../enterprise-deployment-operating-model.md#verification-and-smoke-testing),
[Operating model — Promotion Gates](../enterprise-deployment-operating-model.md#promotion-gates),
[Release checklist — Promotion Gate](../release-checklist.md#4-promotion-gate).

### Completion criteria

- [ ] `ASSET_GRAPH_DATABASE_URL` is confirmed set in the target environment.
- [ ] Graph truth is written through authenticated `POST /api/graph/rebuild`, or an approved persisted baseline is used.
- [ ] The backend is restarted or redeployed after persistence is written.
- [ ] `python scripts/check_hosted_readiness.py <base_url> --require-persistence` exits 0, showing `status: "healthy"`,
      `graph.persistence_loaded == true`, `graph.startup_source == "persisted"`, graph counts matching the expected
      baseline, and auth/application database reachability.
- [ ] Where an approved sentinel baseline exists, sentinel assets (`GET /api/assets`) and directed relationship
      strengths (`GET /api/relationships`) are confirmed.
- [ ] Redacted, bounded output is attached to the RC evidence issue.

### Non-negotiable boundary

`GET /api/health/detailed` alone and repository tests are never accepted as durable graph proof. No secrets, raw
connection strings, full graph dumps, or raw exception text in evidence.

**PR mapping:** Evidence-only; any recording or doc reconciliation is one single-decision docs PR.

## 6. SHA-bound `db_authz` evidence

**Status:** Open for production. The recorded staging result is `db_authz: PASS|run-30002002715`. Production requires its own SHA-bound
PASS when an artefact is promoted.

**Sources:** [Index — Executive Summary](../enterprise-readiness-index.md#executive-summary),
[ADR 0007](../adr/0007-database-authorization-boundary.md),
[Database authorization closure runbook](../runbooks/database-authorization-closure.md),
[Release Evidence Pack — Hardening evidence markers](../release-evidence-pack.md#hardening-evidence-markers).

### Completion criteria

- [ ] The production GitHub Environment holds asset-graph, auth/app (or postgres fallback), and coordination secrets so
      the authz step cannot pass on a partial URL set.
- [ ] `scripts/check_database_authorization.py` runs through the release-evidence or production-promotion workflow with
      `hardening_tier=P0` and does not SKIP.
- [ ] A public marker `db_authz: PASS|<opaque-ref>` with an allowed opaque-ref shape is recorded in the SHA-bound
      evidence file for the exact artefact under promotion.
- [ ] Restricted exit criteria, fixed-search-path review, credential/rollback review, and named operator sign-off are
      complete per the closure runbook.

### Non-negotiable boundary

The staging PASS is not inherited by any later target or SHA. No live role inventories, topology details, or connection
strings are published. The ADR 0007 authorization boundary is not changed by this item.

**PR mapping:** One single-decision docs PR adding the production SHA-bound evidence record.

## 7. DR restore rehearsal

**Status:** Open for target-specific restore evidence.

**Sources:** [Release checklist — Disaster Recovery Gate](../release-checklist.md#9-disaster-recovery-gate),
[Operating model — Disaster Recovery](../enterprise-deployment-operating-model.md#disaster-recovery),
[Backup/restore/DR runbook — Completion Criteria](../runbooks/backup-restore-dr.md#completion-criteria),
[ADR 0005](../adr/0005-backup-restore-dr-strategy.md).

### Completion criteria

- [ ] A restore point and scratch or staging restore target are selected and documented.
- [ ] Effective database-boundary topology (Auth DB, Coordination DB, Asset Graph DB) is recorded.
- [ ] Table-scoped post-restore cleanup is done: stale locks on the coordination boundary and in-flight jobs on the
      Asset Graph boundary, with `running=0` before restart (H-P0-02).
- [ ] Schema verification and graph integrity checks pass.
- [ ] The application restarts, `/api/health/detailed` is healthy, and lifecycle state reaches `READY`.
- [ ] Graph functional smoke passes and hosted readiness with `--require-persistence` passes.
- [ ] `post-recovery-readiness.yml` is dispatched with `recovery_context=post-restore` and the artifact is attached
      (H-P1-03).
- [ ] RPO/RTO targets and observations are recorded; any miss is classified blocking or non-blocking with a follow-up
      issue.
- [ ] The restore rehearsal evidence record is attached to the RC evidence issue and closure is accepted by the
      Incident Commander or promotion approver.

### Non-negotiable boundary

Deployment rollback is not data restore. Rehearsal runs only against a scratch or staging target. No secrets, raw
database URLs, dump contents, or unredacted logs in evidence. The DR gate is not marked complete until an actual
rehearsal artefact is attached.

**PR mapping:** One single-decision docs PR adding the restore rehearsal evidence record.

## 8. Operator sign-off

**Status:** Closed in [#1914](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1914)
with the [operator sign-off at `bf624469`](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/evidence-records/operator-signoff-bf624469-2026-11-27.md).

**Sources:** [Operating model — Operator Responsibilities](../enterprise-deployment-operating-model.md#operator-responsibilities),
[Release checklist — Governance Gate](../release-checklist.md#8-governance-gate),
[Roadmap — Target-Environment Proof Next](../archive/enterprise-readiness-roadmap.md#target-environment-proof-next).

### Completion criteria

- [x] Named owners are recorded for deploy operator, promotion approver, rollback executor, Backup Operator, Restore
      Operator, secret/config maintainer, persistence-verification operator, and Incident Commander (`docs/evidence-records/operator-signoff-bf624469-2026-11-27.md`).
- [x] Where one person holds several roles, each responsibility is still listed explicitly (`mohavro`, with explicit `sod_waiver`).
- [x] Sign-off is recorded against the exact release SHA (`bf6244691`) in the RC evidence issue (#1909).
- [x] The promotion approver links the RC evidence issue from the promotion record.

### Non-negotiable boundary

Sign-off is SHA-bound and is not inherited by a later candidate. Sign-off does not waive any manual-evidence gate.

**PR mapping:** Recorded in the RC evidence record (item 3); any repository change is one single-decision docs PR.

## 9. Post-rollback drill

**Status:** Open for target execution. The automated mechanism is available (`post-recovery-readiness.yml`, H-P1-03); no
post-rollback drill evidence is recorded in the source authorities.

**Sources:** [Operating model — Post-Rollback Verification](../enterprise-deployment-operating-model.md#post-rollback-verification),
[Hosted readiness evidence guide — Post-Rollback / Post-Restore Re-Smoke](../operations/hosted-readiness-evidence-guide.md).

### Completion criteria

- [ ] A Vercel rollback/promotion to a previous known-good deployment is executed against a safe (staging) target.
- [ ] Frontend and backend reachability are verified.
- [ ] `GET /api/health/detailed` reports `status: "healthy"`.
- [ ] The durable graph-persistence smoke procedure (item 5) is rerun.
- [ ] `.github/workflows/post-recovery-readiness.yml` is dispatched with `recovery_context=post-rollback` and the
      affected `target_environment`, and the `post-rollback-readiness` artifact is attached.

### Non-negotiable boundary

Rollback affects deployed code and configuration only; it is never treated as data restore. No production data is
mutated to stage the drill.

**PR mapping:** Evidence-only; recording it is one single-decision docs PR.

## 10. Phase 1.4 observability metrics (a–d)

**Status:** Implementation closed in [#1916](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1916).
The dated implementation and audit notes below preserve the delivery history.

**Sources:** [ROADMAP_STATUS.md — Phase 1.4](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/ROADMAP_STATUS.md#phase-14---observability-enhancements-to-be-done),
[Release checklist — Recovery / Rebuild Gate](../release-checklist.md#6-recovery--rebuild-gate).

### Completion criteria

- [x] 1.4.a — Rebuild admission metrics are exposed and emitted at the existing fail-fast admission seam, distinguishing
      accepted requests from rejected-busy requests, with tests (PR #1929). Concurrent rebuilds are intentionally rejected rather
      than queued; adding a queue would change rebuild semantics and is outside this observability item.
- [x] 1.4.b — State transition counters are emitted for every rebuild job transition, including RecoveryGate orphan-reset
      transitions, with tests asserting the lifecycle emission seams (PR #1930).
- [x] 1.4.c — Lock acquisition metrics are emitted for acquired, timeout, error, lost, and invalid outcomes, with
      tests asserting one increment per outcome and bounded status labels (PR #1931).
- [x] 1.4.d — Startup metrics are exposed and emitted for startup duration and success/failure, with tests asserting
      duration observation on both successful and failed startup paths (PR #1932).
- [x] Each sub-item's status is reconciled in the current roadmap or release evidence pack (not by editing the frozen
      `ROADMAP_STATUS.md` snapshot) with its merged PR reference (local Grafana Cloud scrape/ingestion verified under
      `job="fardb_fastapi"` and `monitoring/dashboards/graph-postgres-bridge.json` added in PR #2005; hosted-target
      scrape remains tied to hosted promotion evidence).

### Implementation merge status — 2026-11-20

The PRs below closed the implementation work. Hosted scrape and alert evidence belongs to the target release record.

| Sub-item | Implementation PR                                                                                 | Scope in PR                                                     | Local validation                                     |
| -------- | ------------------------------------------------------------------------------------------------- | --------------------------------------------------------------- | ---------------------------------------------------- |
| 1.4.a    | [#1929](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/1929) (`e3df86683`) | Fail-fast admission counter and corrected criterion             | 2 focused tests passed; Ruff and diff checks passed  |
| 1.4.b    | [#1930](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/1930) (`634cd54cb`) | Lifecycle transition assertions and RecoveryGate reset emission | 19 focused tests passed; Ruff and diff checks passed |
| 1.4.c    | [#1931](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/1931) (`d929086ee`) | Lock acquisition outcome assertions                             | 6 focused tests passed; Ruff and diff checks passed  |
| 1.4.d    | [#1932](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/1932) (`780281f56`) | Startup success, failure, duration assertions                   | 5 focused tests passed; Ruff and diff checks passed  |

### Audit observations — 2026-11-19

At the November 19 audit, all five PRs were open with merge state **BLOCKED**. On PR #1929, the inspected GitHub Actions
Python matrix and coverage checks failed before any step started (job step list and output were empty). GitHub Actions
jobs on PRs #1930–#1933 were not inspected for this snapshot; no implementation-test conclusion is drawn for those
PRs. The Snyk code check on PR #1929 reports `Code test limit reached`. CircleCI's Python test job passes on PR #1929.
Hosted checks are not green; recheck their exact-head status after the CI usage/billing lock is addressed. The inspected
GitHub jobs on PR #1929 did not execute their steps, so they do not identify a failing implementation test.

The separate Grafana deliverable is **FarDB Control Plane — Observability, SLOs & Lifecycle** (dashboard UID
`mogdpxw`, 54 panels). Its description identifies it as anticipatory and says panels may show no data until service
instrumentation is present. The current repo and dashboard mappings are not aligned for Phase 1.4: the startup panel
queries `fardb_startup_success_total` and `fardb_startup_total` rather than the repo's `application_startup_*` metrics;
the transition panel queries `fardb_rebuild_jobs_total{status=...}` rather than
`graph_rebuild_state_transition_total{from_state,to_state}`; the queue panel uses future Celery metric
`fardb_queue_depth`; and no panel query was found for `graph_rebuild_admission_total` or
`rebuild_lock_acquisition_total`.

A live Prometheus query on 2026-11-19 returned `up{job="fardb_fastapi"} = 0` for target `localhost:8000`, which is
consistent with the local launcher configuration and does not establish a production target. Queries for the existing
state-transition, lock-acquisition, and startup-duration families returned no series. Thus the separate dashboard
artifact exists, but hosted scrape and metric ingestion have not been evidenced. Do not treat its presence as runtime
validation. Reconcile
the panel queries and record a successful target/series observation before claiming the Grafana side operationally
verified. Metrics endpoint lockdown H-P3-01 remains separate.

### Non-negotiable boundary

Observability only: rebuild, lock, heartbeat, and startup semantics are unchanged. Label cardinality stays bounded and no
secrets or identifiers that leak topology appear in labels. Not bundled with metrics/SLO endpoint lockdown (H-P3-01).

**PR mapping:** One single-decision PR per sub-item (1.4.a, 1.4.b, 1.4.c, 1.4.d).

## 11. H-P1–H-P3 hardening backlog

**Status:** Implementations and cumulative release workflow wiring are merged. [#1917](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1917)
is closed. The [CI policy](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/ci-required-checks-policy.md) describes the supported tiers.

**Sources:** [Index — Executive Summary](../enterprise-readiness-index.md#executive-summary),
[Release Evidence Pack — Hardening backlog](../release-evidence-pack.md#hardening-backlog-p0p3),
[PR board — Hardening backlog](../archive/enterprise-readiness-pr-board.md#hardening-backlog-p0p3).

### Completion criteria

- [x] H-P1-04: maintainer has applied the reconciled required-check names in GitHub branch protection (`Test Python 3.10`, `Test Python 3.11`, `Test Python 3.12`, `Security checks`, `build-and-smoke-test` applied on `main`, 2026-11-27).
- [x] H-P2-01: active executor is derived from heartbeat + lock.
- [x] H-P2-02: fencing token is checked on graph/job writes.
- [x] H-P2-03: partial unique index enforces at most one `RUNNING` rebuild job on PostgreSQL.
- [x] H-P2-04: startup and periodic auto-recovery are unified for stale-only orphans under lock.
- [x] H-P2-05: cross-boundary restore skew check (Graph vs Coordination) exists.
- [x] H-P3-01: metrics/SLO/OpenAPI are locked down or ACL'd in production.
- [x] H-P3-02: global rate limits with proxy-aware IP and a shared store.
- [x] H-P3-03: rebuild RBAC exists and silent admin upsert on every boot is removed.
- [x] H-P3-04: Vercel API dependencies are slimmed and connection pooling is in place.
- [x] H-P3-05: separation of duties and evidence expiry are enforced on RC packets.
- [x] Each ID moves to `Satisfied - automated` only when enforced in the release-evidence Assert path, a promotion
      workflow, merge-required CI, or `ci-gate-spec.yaml`; the evidence pack and PR board rows are updated together.
- [x] `hardening_tier` gains P1–P3 values only when tier-specific checks are wired (`.github/workflows/release-evidence-verify.yml`, PR #2010).

### Non-negotiable boundary

Closed PR 1–9 rows are not reopened. P2/P3 work is not bundled with P0 gate wiring. Fencing, heartbeat, lock, and
authorization changes update the canonical state-machine authority. SQLite compatibility is preserved.

**PR mapping:** One single-decision PR per hardening ID.

## 12. Production-scale validation

**Status:** [#1918](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1918)
closed with the [local PostgreSQL 18 SCALE10K baseline](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/evidence-records/production-scale-pg18-baseline-2026-11-27.md).
The advisory budget and timings apply to the recorded disposable environment.

**Sources:** [Roadmap — Follow-up Hardening Later](../archive/enterprise-readiness-roadmap.md#follow-up-hardening-later),
[Index — Roadmap Status Snapshot](../enterprise-readiness-index.md#roadmap-status-snapshot),
[Operational drill and scale-validation pack — Scale-Validation Guidance](../testing/operational-drill-and-scale-validation-pack.md#scale-validation-guidance).

### Completion criteria

- [x] A deterministic local dataset and advisory performance budget are recorded (`SCALE10K`: 10,000 assets / 50,000 relationships; advisory budget recorded in `docs/evidence-records/production-scale-pg18-baseline-2026-11-27.md`).
- [x] Production-scale rebuild, lock refresh, memory, and persistence-load evidence is captured outside normal CI
      (manual, scheduled, or nightly) — PostgreSQL 18.6 baseline on commit `4f59a28ed` (`save: 21.881s`, `load: 1.614s`, `25/25` lock refreshes median `3.986ms`, peak RSS `429.7 MiB`).
- [x] Each run records environment, graph size, elapsed time, and whether the result is advisory or release-blocking.
- [x] Data is deterministic and results are attached to an evidence record.
- [x] PR 7 and roadmap status rows are reconciled to the recorded evidence.

### Non-negotiable boundary

Not added to normal CI. Timing numbers are regression baselines, not SLOs. Runs only against a safe target; no
production data mutation.

**PR mapping:** One single-decision PR for any scheduled harness, and a separate docs PR for recorded evidence.

## 13. Operational drills execution

**Status:** [#1919](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1919)
closed after all five scratch drills passed. See the [execution records](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/testing/operational-drill-execution-records.md).

**Sources:** [Roadmap — Follow-up Hardening Later](../archive/enterprise-readiness-roadmap.md#follow-up-hardening-later),
[Operational drill and scale-validation pack](../testing/operational-drill-and-scale-validation-pack.md),
[Operational evidence-capture framework](../operations/operational-evidence-capture-framework.md).

### Completion criteria

- [x] Each drill is executed against a safe target: failed graph load, lock loss, stale owner, degraded DB, and failed
      durable smoke.
- [x] Each execution has an evidence-matrix row with metrics, logs/events, dashboard/alert, and runbook response
      observed, using an allowed result value.
- [x] Execution records use `.github/ISSUE_TEMPLATE/operational_drill_evidence.md` and are captured in the
      execution-record register.
- [x] Named operators are recorded for each run.
- [x] Every observability or runbook gap found is opened as a separate follow-up item.

### Non-negotiable boundary

Drills run only against safe targets. They do not add a new CI surface. Gaps are not fixed inside the drill record.

**PR mapping:** One single-decision docs PR per drill evidence batch; fixes are separate PRs.

## 14. Multi-region / advanced hosting strategy

**Status:** [#1920](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1920)
closed with the accepted [active-passive, single-writer strategy](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/adr/0012-multi-region-and-advanced-hosting-strategy.md).
Release and restore evidence remain tracked under items 3 and 7.

**Sources:** [Roadmap — Follow-up Hardening Later](../archive/enterprise-readiness-roadmap.md#follow-up-hardening-later),
[Operating model — Distributed Hosting Semantics](../enterprise-deployment-operating-model.md#distributed-hosting-semantics),
[ADR 0004](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/adr/0004-distributed-hosting-semantics.md).

### Completion criteria

- [x] ADR 0012 defines the single-region release and restore prerequisites for multi-region rollout.
- [x] A cost and provider model, including provider-specific HA decisions, is documented (`docs/adr/0012-multi-region-and-advanced-hosting-strategy.md`).
- [x] A proposed ADR defines the multi-region topology, RPO/RTO implications, and how single-writer rebuild semantics
      hold per graph persistence boundary across regions (`ADR 0012`).
- [x] The ADR is accepted and the roadmap, index, and operating model are reconciled to it.

### Non-negotiable boundary

No multi-region support claim is made before the ADR is accepted and evidence exists. One rebuild writer per graph
persistence boundary is preserved. Strategy and documentation only; no infrastructure change.

**PR mapping:** One single-decision ADR PR; any implementation is separate later work.
