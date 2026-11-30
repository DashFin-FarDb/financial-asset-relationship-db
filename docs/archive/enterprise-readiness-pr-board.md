# Enterprise Readiness PR Board

> Historical planning record. Use the [enterprise readiness index](../enterprise-readiness-index.md)
> for current status and issue closures. Use the [completion checklist](../roadmap/enterprise-readiness-completion-checklist.md)
> for gate criteria.


For the broader enterprise-readiness index, see [docs/enterprise-readiness-index.md](../enterprise-readiness-index.md).

**Date:** 2026-11-19
**Format:** Release evidence board
**Purpose:** Track enterprise-readiness PR outcomes and the remaining release-evidence gates after PR #1287-#1301

**Historical reconciliation checkpoint — 2026-11-20:** the named human ratifier selected the existing production FarDb
Supabase project as the single target for CQ-03D-02 read-only preflight. No separate project or branch is designated
as FarDb staging. The protected target binding and exact-SHA single-use permit are pending; no hosted preflight has run.
This target decision authorizes no DDL, DML, migration-history adoption, provider configuration change, credential
change, or deployment. The earlier routing reconciliation remains unchanged.

**Historical reconciliation checkpoint — 2026-11-19:** the 2026-09-01 reconciliation below remains the latest broad
`main` review; it is not a new whole-repository audit. As of 2026-11-19, CQ-03D-02 had no approved target or permit
and no hosted preflight had run. The accepted connection routes are a documented direct route or IPv4 port-5432 session
pooler with `sslmode=verify-full` and a protected trust root (the current project-specific Supabase CA obtained from
the Supabase Connect dialog); IPv6 is not required when using the IPv4 session pooler,
whereas a direct route requires network connectivity compatible with the endpoint's resolved address (IPv6 or the IPv4
add-on), and a generic support response is not a prerequisite when an accepted route is available. Target approval and the protected single-use permit remain required before the
read-only preflight, and a passing preflight does not authorize the separate later history-marker decision. Port 6543 transaction pooling remains prohibited.

**Historical reconciliation checkpoint — 2026-09-01:** `main@0984f6225cc0f42ff02a9f7eda7b314566d759d0` includes
the GNC Phase 2 implementation (PR #1740), the local observability launcher and earlier unenrolled-input proof
(PR #1742), the Windows SQLite CI repair (PR #1748), and the deterministic evidence-normalization repair (PR #1768).
The enrolled version-5 proof passed on PR #1770; the draft was closed unmerged and issue #1739 was closed as complete.
Phase 3 and enforcement remain explicitly unauthorised. At that historical checkpoint, CQ-03D-02 required a target
and an exact-SHA/target protected single-use permit. Its current routing condition is reconciled in the checkpoint
above. The earlier automated dependency cohort in
PRs #1741 and #1743-#1747 is closed and is no longer an active merge queue.

Status legend follows the [Release Evidence Pack](../release-evidence-pack.md): **Satisfied - automated**, **Satisfied - documented**, **Satisfied - manual evidence required**, **Partially satisfied**, and **Blocked**.

## Implemented / Evidence-Backed Baseline

These PRs are no longer open remediation items. They form the repository baseline for release-candidate evidence capture.

| PR   | Title                                             | Status                               | Exit Criteria / Remaining Release Evidence                                                                                                                                                                                                     | Dependencies                                                                                              |
| ---- | ------------------------------------------------- | ------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------- |
| PR 1 | Durable Graph Persistence Schema and Repositories | Satisfied - automated                | Durable graph persistence models and repositories exist; SQLite compatibility retained; persistence tests pass                                                                                                                                 | None, but it remains the base dependency for persistence, restart, promotion, validation, and DR evidence |
| PR 2 | Startup Load / Save Integration                   | Satisfied - automated                | Startup can load persisted graph state; rebuild path persists graph truth; restart behavior is observable and tested                                                                                                                           | PR 1                                                                                                      |
| PR 3 | Durable Promotion Gate Extension                  | Satisfied - manual evidence required | Hosted readiness supports durable graph proof; staging/prod still require attached `--require-persistence` smoke output                                                                                                                        | PR 1, PR 2, hosted target environment                                                                     |
| PR 4 | API Contract Cleanup                              | Satisfied - automated                | Density, asset pagination, visualization seams, and `RebuildJobListResponse` truncation semantics are aligned                                                                                                                                  | None                                                                                                      |
| PR 5 | Recovery-Plane Completion                         | Satisfied - automated                | RecoveryGate/reconciliation behavior is implemented and covered by focused recovery and lock tests                                                                                                                                             | PR 1, reconciliation/recovery code                                                                        |
| PR 6 | Distributed Hosting Semantics Spec                | Satisfied - documented               | Single-writer, split-brain, restart, and lock-loss semantics are documented and consolidated through the canonical state-machine authority                                                                                                     | PR 1, PR 2                                                                                                |
| PR 7 | Failure-Mode and Scale Validation                 | Satisfied - automated                | Restart, crash, stale-owner, lock-loss, strict stale-owner restart composition, and PostgreSQL 18.6 `SCALE10K` baseline evidence (`docs/evidence-records/production-scale-pg18-baseline-2026-11-27.md`) are recorded                                           | PR 1, PR 2, distributed coordination fixtures                                                             |
| PR 8 | Security and Governance Hardening                 | Satisfied - manual evidence required | Security/governance controls are documented and tested where covered; release still requires scanner summary, exception handling, and maintainer approval records                                                                              | Governance policy, security workflows, release evidence pack                                              |
| PR 9 | Backup, Restore, and DR Runbook                   | Satisfied - manual evidence required | Backup/restore strategy and runbook exist; release sign-off still requires actual restore rehearsal and post-restore smoke evidence                                                                                                            | Stable persistence layer, restore operator, scratch/staging restore target                                |
| PR C | Governance and State-Machine Hardening            | Satisfied - documented               | Canonical state-machine authority exists and must be updated when governed behavior changes                                                                                                                                                    | PR 6, PR 8, review discipline                                                                             |

## Remaining Dedicated Follow-ups

These are not stale roadmap items; they are bounded follow-up objectives.

| Follow-up                                  | Status                               | Exit Criteria                                                                                                                                                                                                          | Do not bundle with                  |
| ------------------------------------------ | ------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------- |
| RC1 release evidence capture               | Satisfied - manual evidence required | CI run, hosted durable smoke, redacted health/assets output, scanner summary, and operator sign-off are attached for the release commit                                                                                | API or runtime changes              |
| Staging deployment operating baseline      | Satisfied - manual evidence required | Target environment, database boundaries, Vercel config, and durable graph store evidence are recorded without secrets                                                                                                  | DR restore implementation           |
| `RebuildJobListResponse` truncation signal | Satisfied - automated                | Response exposes `total` and `hasMore`; tests cover default cap, explicit pagination, and status-filtered truncation semantics; no frontend consumer was found                                                         | Release evidence capture            |
| Strict stale-owner restart composition     | Satisfied - automated                | End-to-end restart pipeline proves stale-owner reset after lock expiry, restart load, and prevents stale owner mutation                                                                                                | Source-of-truth docs reconciliation |
| Production-scale validation                | Satisfied - automated                | PostgreSQL 18.6 `SCALE10K` (10k assets / 50k relationships) rebuild, lock refresh, memory, and persistence-load baseline recorded in `docs/evidence-records/production-scale-pg18-baseline-2026-11-27.md`               | Core release evidence PR            |
| Continuous operational drills              | Satisfied - manual evidence          | All 5 representative incident drills (failed graph load, lock loss, stale owner, degraded DB, failed durable smoke) have been executed and captured in the execution-record register                                   | Initial staging proof               |
| Objective 8                                | Partially satisfied                  | Release and Deployment Automation Layer: GitHub Actions is the canonical PR gate; heavyweight jobs shifted; production containers split; staging verification automated                                                | Stable CI platform, Docker          |

## Hardening backlog (P0–P3)

Canon IDs and automation mapping live in
[Release Evidence Pack — Hardening backlog](../release-evidence-pack.md#hardening-backlog-p0p3).
Do not reopen closed PR1–9 rows; track hardening here and in the evidence pack only.

| ID                | Status                               | Exit criteria (short)                                                                                                    | Do not bundle with                       |
| ----------------- | ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------- |
| H-P0-01           | Satisfied - documented               | Runbook/ADR table placement matches code (`rebuild_jobs` on Asset Graph; locks on coordination)                          | Runtime rebuild changes                  |
| H-P0-02           | Satisfied - documented               | Post-restore cleanup is table-scoped; job-boundary `running=0` before restart                                            | Schema migrations                        |
| H-P0-03           | Satisfied - automated                | `release-evidence-verify` with `hardening_tier=P0` fails on SKIPPED hosted readiness                                     | Soft rehearsal (`hardening_tier=none`)   |
| H-P0-04           | Satisfied - manual evidence          | Staging redacted PASS + restricted exit criteria + named sign-off (`db_authz: PASS` + `run-30002002715` / #1528 / #1525) | Publishing live role/topology details    |
| H-P0-05           | Satisfied - documented               | ADR 0002 / `.env.example` match runtime Postgres + recommended SQLite URL forms                                          | Hosted infra changes                     |
| H-P0-06           | Satisfied - manual evidence required | Fresh SHA-bound RC companion (RC1 not reused as CURRENT)                                                                 | Bundling unrelated product work          |
| H-P1-01           | Satisfied - automated                | `--require-persistence` auto-enables `--assets-smoke` in hosted readiness                                                | Empty persisted graphs fail promotion    |
| H-P1-02           | Satisfied - automated                | `production-promotion.yml` twin of staging (prod Environment + persistence/assets smoke)                                 | Mixing with Docker/compose P1 work       |
| H-P1-03           | Satisfied - automated                | `post-recovery-readiness.yml` mandatory re-smoke + context-named artifacts                                               | Reusing promotion artifact names         |
| H-P1-04           | Satisfied - automated                | Policy ↔ Mergify ↔ workflow job names reconciled; 5 required checks applied on `main` branch protection (2026-11-27)     | Hard-requiring path-filtered frontend-ci |
| H-P1-05           | Satisfied - automated                | Gradio Docker CI labeled non-prod; production-container rebuild→restart persistence+assets smoke                         | Mixing with hosted promotion evidence    |
| H-P1-06           | Satisfied - automated                | See evidence pack                                                                                                        | Mixing P1 Docker work with P0 docs       |
| H-P2-01 … H-P2-05 | Satisfied - automated                | Implemented, tested, and wired into `release-evidence-verify.yml` (`hardening_tier=P2`, PR #2010); see evidence pack     | P0 gate wiring                           |
| H-P3-01 … H-P3-05 | Satisfied - automated                | Implemented, tested, and wired into `release-evidence-verify.yml` (`hardening_tier=P3`, PR #2010); see evidence pack     | P0/P1 release gates                      |

## Board Notes

- PR 1 and PR 2 remain the foundation for promotion, failure-mode, and DR evidence.
- PR 3 is implemented, but staging/production promotion remains a manual-evidence gate until hosted output is attached.
- PR 4 is no longer “still missing”; the rebuild job-list truncation signal is now covered by the dedicated API contract follow-up.
- PR 6 and PR C are no longer missing specifications; they are documented authorities that require review enforcement when governed behavior changes.
- PR 8 and PR 9 are documentation/test/policy complete for their repository scope, but release sign-off still requires scanner/exception evidence and restore rehearsal evidence.
- Production-scale validation should remain separately tracked so it does not blur release evidence capture with new runtime scope.
- The operational drill pack is now the canonical documentation for representative incident drills; the execution-record register is the separate follow-up artifact for actual run evidence.
