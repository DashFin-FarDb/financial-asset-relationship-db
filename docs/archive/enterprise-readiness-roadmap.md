# Enterprise Readiness Remediation Roadmap

> Historical planning record. Use the [enterprise readiness index](../enterprise-readiness-index.md)
> for current status and issue closures. Use the [completion checklist](../roadmap/enterprise-readiness-completion-checklist.md)
> for gate criteria.


For the broader enterprise-readiness index, see [docs/enterprise-readiness-index.md](../enterprise-readiness-index.md).
For per-item completion criteria and non-negotiable boundaries, see the
[Enterprise Readiness Completion Checklist](../roadmap/enterprise-readiness-completion-checklist.md).

**Publication date:** 2026-06-25
**Last updated:** 2026-11-21
**Format:** Release evidence / Target-environment proof / Follow-up hardening
**Purpose:** Sequence the remaining work after the PR #1287-#1301 enterprise-readiness reconciliation point

Status legend follows the [Release Evidence Pack](../release-evidence-pack.md): **Satisfied - automated**, **Satisfied - documented**, **Satisfied - manual evidence required**, **Partially satisfied**, and **Blocked**.

## Summary

The repository is no longer in the early enterprise-readiness remediation phase. Observability, rebuild coordination, operator authorization, durable persistence, startup/reload integration, durable promotion checks, API contract cleanup, distributed hosting semantics, governance authority, security/governance documentation, and DR documentation now exist in the repository baseline.
The release evidence pack also exists and governs release-proof capture.

The remaining roadmap is about release execution: attaching target-environment evidence, rehearsing restore, and closing bounded follow-up seams without reopening the architecture.

## Historical execution checkpoint — 2026-11-21

The named human ratifier selected the existing production FarDb Supabase project as the single CQ-03D-02 target on
2026-11-20 and approved a separate bounded read-only evidence-collection stage on 2026-11-21. No separate project or
branch is designated as FarDb staging. The collection-only invocation is not yet available and validated, so the
production connection remains on hold. No collection, permit-bound preflight, or history-marker action has run. DDL,
DML, provider configuration changes, credential changes, deployment, and the history-marker action remain outside
this authorization. The accepted routing contract and separate history-marker decision remain as stated below.

## Historical execution checkpoint — 2026-11-19

The 2026-09-01 checkpoint below is retained as a historical snapshot. As of 2026-11-19, the database lane remained CQ-03D-02:
no target or permit has been approved and no hosted preflight has run. The accepted routing contract supports a
documented direct Supabase route or IPv4 port-5432 session-pooler route with `sslmode=verify-full` and a protected
trust root (the current project-specific Supabase CA obtained from the Supabase Connect dialog); IPv6 is not required when using the IPv4 session pooler, whereas a direct route requires network
connectivity compatible with the endpoint's resolved address (IPv6 or the IPv4 add-on), and a generic support response
is not a prerequisite when a supported route is available.
Transaction-pooler port 6543 remains prohibited. Target approval and the protected single-use permit are still
required, and a passing read-only preflight would not authorize the later history marker.

## Historical execution checkpoint — 2026-09-01

Current `main@0984f6225cc0f42ff02a9f7eda7b314566d759d0` includes GNC Phase 2's deterministic non-blocking
advisory implementation (PR #1740), the safe local WSL observability launcher and earlier unenrolled-input proof
(PR #1742), native-Windows-safe SQLite CI paths (PR #1748), and the deterministic evidence-normalization repair
(PR #1768). The enrolled version-5 controlled proof passed on PR #1770; that draft was closed unmerged and issue #1739
was closed as complete. GNC Phase 3 and enforcement are not authorised.

At this historical checkpoint, the critical database lane remained CQ-03D-02. Its routing requirements are reconciled
above against ADR 0010 and the migration-authority runbook; the selected target and exact-SHA/target protected
single-use permit are still required before a read-only hosted preflight. The later history marker remains separate.

While that external gate remains, dependency work must continue through live overlap and drift assessment rather
than immediate merging. The earlier Depfu PRs #1741, #1743, and #1744 and Dependabot PRs #1745, #1746, and #1747
were reconciled and closed unmerged; they are not an active merge queue.

## Current critical-path programme — CQ-03 PostgreSQL ledger adoption

CQ-03A, CQ-03B-R1/R2, CQ-03C, CQ-03D-00, and CQ-03D-01 are complete at repository scope through merged PRs #1634,
with PRs #1640, #1641, #1643, #1644, and #1646 completing the remaining units. The repository can build the explicit
auth, graph, coordination, and combined profiles on supported PostgreSQL versions and can run a target-bound,
permit-bound, read-only hosted preflight. One production target and a separate read-only evidence-collection procedure
are approved; the reviewed collection-only invocation, results, permit, and hosted preflight are pending.

| Item                                     | Status                                                                                                                                           | Next evidence required                                                                                                                                                           | Non-negotiable boundary                                                                                                                                                                                                                         |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| CQ-03D hosted migration-history adoption | Partially satisfied — D-01 merged; one production target approved; staged evidence collection ratified but not run; permit and preflight pending | D-02: validate the protected collection-only invocation, collect and review passing read-only evidence, issue the exact-SHA permit, then obtain a passing permit-bound preflight | Evidence collection is read-only and one-use; no history marker until separately authorized; no DML beyond one separately authorized permit-bound history marker; no DDL, grant, role, credential, deployment, or provider-configuration change |

The CQ-03D-01 target adapter contract was human-ratified on 2026-08-18 and merged through PR #1646 at verified squash
`790274c1b0dbdb43d4bbbbf35c4565dae36c9fe3`. On 2026-11-21 the ratifier approved a distinct one-use,
read-only evidence-collection stage for the selected target, bound to the exact reviewed SHA, manifest digest,
protected target fingerprint, `combined` / `hosted-legacy-v1`, and proposed marker `20260817153547`. The stage
verifies live identity before evaluating complete history, normalized catalog digest, runtime compatibility, and
runtime authority. The current CQ-03D-01 command still requires a permit, so a reviewed collection-only invocation
must be available and validated before any production connection; the stage has not run. Passing results must be
reviewed before permit issuance. A permit-bound preflight does not authorize the later single migration-history
marker, which remains a separate decision under issue #1908. See the
[Stage 1 runbook](../runbooks/database-migration-authority.md#stage-1--bounded-read-only-evidence-collection).

## Release Evidence Now

These items must be completed or explicitly attached before treating a staging or production release as enterprise-ready.

| Item                                                | Status                               | Why now                                                                                                                   | Dependencies                                                                                                                |
| --------------------------------------------------- | ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| Source-of-truth reconciliation after PR #1287-#1301 | Satisfied - documented               | Canonical docs must reflect the merged implementation and evidence state before the next release objective starts         | Release evidence pack, release checklist, audit, PR board                                                                   |
| Hosted durable promotion evidence                   | Satisfied - manual evidence required | Staging/production promotion requires proof that the hosted runtime loaded durable graph truth, not only bounded health   | `scripts/check_hosted_readiness.py --require-persistence`, target hosted environment, configured `ASSET_GRAPH_DATABASE_URL` |
| Release evidence capture for the release commit     | Satisfied - manual evidence required | The release evidence pack requires CI run links, smoke output, scanner summaries, and named operator sign-off             | Release evidence pack, GitHub Actions, hosted staging/prod target                                                           |
| DR restore rehearsal evidence                       | Satisfied - manual evidence required | DR strategy and runbook exist, but final enterprise release sign-off requires one rehearsed restore artefact              | ADR 0005, backup/restore/DR runbook, staging or scratch restore target                                                      |
| Security scanner and exception summary              | Satisfied - manual evidence required | Security automation exists, but release governance requires scanner output and approved exceptions for the release commit | Security workflows, governance policy, release approver                                                                     |

## Target-Environment Proof Next

These items turn repository-level readiness into operational confidence.

| Item                                     | Status                               | Why next                                                                                                                         | Dependencies                                                                                   |
| ---------------------------------------- | ------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| Staging deployment operating baseline    | Partially satisfied                  | The operating model defines the topology, but staging needs explicit provider, database-boundary, secret, and promotion evidence | Vercel project/environment mapping, durable app DB, durable graph DB, optional coordination DB |
| Durable graph smoke procedure execution  | Satisfied - manual evidence required | The procedure is documented; the next step is attaching redacted hosted output for the target environment                        | Rebuild or approved persisted baseline, backend restart/redeploy, readiness checker            |
| Restore rehearsal and post-restore smoke | Satisfied - manual evidence required | The DR gate remains open until restore is executed and verified at least once                                                    | Selected restore point, scratch target, post-restore readiness smoke                           |
| Operator ownership sign-off              | Satisfied - manual evidence required | Deploy, promotion, rollback, restore, and persistence-verification owners must be named for release                              | Enterprise deployment operating model, release evidence pack                                   |

## Follow-up Hardening Later

These items are valid but should not be bundled into the release-evidence reconciliation PR.

| Item                                        | Status                 | Why later                                                                                                                                                                                                                                                                                                                              | Dependencies                                                                                                                                             |
| ------------------------------------------- | ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `RebuildJobListResponse` truncation signal  | Satisfied - automated  | Rebuild job-list responses expose `total` and `hasMore`; tests cover default cap, explicit pagination, and status-filtered truncation semantics                                                                                                                                                                                        | None                                                                                                                                                     |
| Strict stale-owner restart composition test | Satisfied - automated  | The dedicated restart/recovery integration test now covers owner death, lock expiry, RecoveryGate reset, persisted restart load, and stale-owner fencing                                                                                                                                                                               | Existing restart/recovery helpers, distributed lock test fixtures                                                                                        |
| Production-scale validation                 | Satisfied - automated       | PostgreSQL 18.6 `SCALE10K` (10,000 assets / 50,000 relationships) baseline recorded in `docs/evidence-records/production-scale-pg18-baseline-2026-11-27.md` (`save: 21.881s`, `load: 1.614s`, `25/25` lock refreshes median `3.986ms`, peak RSS `429.7 MiB`)                                                                     | Stable dataset, agreed budget, observability dashboards, PostgreSQL workload                                                                             |
| Continuous operational drills               | Satisfied - manual evidence | All 5 representative incident drills (failed graph load, lock loss, stale owner, degraded DB, failed durable smoke) have been executed against safe targets and captured in the execution-record register                                                                                                                        | Observability stack, runbooks, named operators                                                                                                           |
| Multi-region / advanced hosting strategy    | Satisfied - documented      | Accepted `ADR 0012` (`docs/adr/0012-multi-region-and-advanced-hosting-strategy.md`) defines single-writer topology, RPO/RTO implications, and provider cost/HA model; implementation remains deferred until single-region hosted proof is complete                                                                               | Release evidence, DR evidence, cost and provider model                                                                                                   |

## Key Dependencies

- The durable graph persistence, startup integration, and promotion gate path is implemented; hosted release proof still requires target-environment evidence.
- The release evidence pack is now the controlling release-proof document for the nine gates.
- Contract cleanup now includes `RebuildJobListResponse` truncation semantics through `total` and `has_more`.
- Failure-mode validation should continue, but production-scale evidence should not block this docs-only reconciliation unless the release scope explicitly makes it mandatory.
- The operational drill pack now documents the representative incident matrix; the execution-record register captures live drill evidence as a separate follow-up artifact rather than a new CI surface.
- Governance changes must keep `docs/governance/state-machine-and-operating-authority.md` aligned as the current authority.

## Risks

- If hosted promotion evidence is not attached, repository tests may be mistaken for target-environment durable graph proof.
- If restore rehearsal slips, the DR gate remains manual-documentation complete but operationally unproven.
- If stale status language remains in canonical docs, future PRs will plan against obsolete roadmap assumptions.
- If follow-up contract or scale work is bundled into release evidence capture, the repository may reintroduce broad, multi-decision PRs.

## Proposed Delivery Order

1. Validate the protected collection-only invocation; collect and review passing read-only evidence; issue the
   selected target's exact-SHA single-use permit; then run the CQ-03D-02 hosted read-only preflight to `PASS`.
2. If separately ratified, exactly one permit-bound migration-history marker and its post-action evidence.
3. RC1 release evidence capture issue.
4. Staging deployment operating baseline.
5. Hosted durable promotion smoke with `--require-persistence`.
6. DR restore rehearsal and post-restore smoke evidence.
7. Production-scale validation and operational drill execution.
8. Multi-region / advanced hosting strategy.
