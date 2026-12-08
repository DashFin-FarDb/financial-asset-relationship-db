---
title: "FarDB Project Continuity Ledger"
---

# FarDB Project Continuity Ledger

**Repository:** `DashFin-FarDb/financial-asset-relationship-db`
**Established:** 2026-07-21
**Repository evidence cutoff:** `main` at `0984f6225cc0f42ff02a9f7eda7b314566d759d0`
**Ratified setup baseline:** CQ-03B-R1 ratified on 2026-08-17 at `main@76f1194f1f9b83cb9ed8f0bb0083824ededbe0ae`
**CQ-03C merge baseline:** `784d092f1204b59e612efd4ff3949f3e3fed12cf`
**Continuity status:**

- **CQ-03:** CQ-03B-R1, CQ-03B-R2, CQ-03C, CQ-03D-00, and CQ-03D-01 are merged.
- **GNC:** Phases 1 and 2 are complete; Phase 3 remains unauthorised.
- **Historical hosted preflight checkpoint (2026-11-21):** the named human ratifier selected the existing production FarDb Supabase project for CQ-03D-02
  on 2026-11-20 and approved a separate bounded read-only evidence-collection stage on 2026-11-21. No separate project
  or branch is designated as FarDb staging. The reviewed collection-only invocation is not available, so no production
  connection is authorized; collection results, the single-use permit, and hosted preflight remain pending.
  At that checkpoint no hosted preflight had been executed.
- **Current status:** See the [enterprise readiness index](../enterprise-readiness-index.md#current-issue-and-evidence-status)
  for the later CQ-03D closures and open release gates. The ledger below preserves dated decisions and their evidence.

**Cutoff scope:** The 2026-09-01 broad repository review and its source list describe `main` at
`0984f6225cc0f42ff02a9f7eda7b314566d759d0`. Later dated entries are PR-specific post-cutoff addenda; they do
not imply a new whole-repository audit. The handoff records a separately verified later `main` SHA.

This ledger preserves durable project decisions, plans, milestones, and handoffs across ChatGPT, Codex, and
repository work. It is an index of authoritative evidence, not a replacement for detailed specifications, issues,
pull requests, ADRs, runbooks, or release evidence packs.

## Reading guide

- **Verified** means supported by current repository evidence at the stated cutoff.
- **Implemented** means delivery is evidenced but its full completion criteria or live operating proof are not yet
  independently confirmed.
- **Satisfied** means the commitment's stated completion test is met by current cited evidence for its declared scope;
  provider rollout or production qualification remains separate unless the entry explicitly includes it.
- **Agreed** and **Planned** describe intent, not delivered code.
- Live release, provider, security, and deployment observations expire; recapture them for the exact artefact being
  promoted.
- When this ledger conflicts with current verified evidence, current evidence wins and this ledger must be corrected.

## Current project state

FarDB has progressed from an October 2025 financial relationship-graph prototype into a platform with durable graph
persistence, bounded FastAPI and Next.js product interfaces, a database-backed rebuild and recovery control plane,
and evidence-led release mechanisms.

The production architecture is FastAPI plus Next.js. Gradio remains a non-production research and demonstration
surface. SQLite is retained for local development and tests; hosted durable graph truth uses PostgreSQL. Product,
graph, and coordination state are logically separated, while shared hosted boundaries require explicit evidence and
approval.

Repository-level enterprise-readiness implementation is substantially complete, and RC1 has an approved evidence
record for its identified June 2026 release commit. That evidence does not automatically approve later commits. The
current release posture remains artefact-specific and requires fresh hosted, security, operator, authorization, and
recovery evidence.

At the evidence cutoff:

- GNC Phase 1 is complete through issue
  [#1558](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1558) and merged PR
  [#1673](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/1673).
- GNC Phase 2 implementation is merged through PR
  [#1740](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/1740). PR #1768 then merged the
  deterministic evidence-normalization repair as `857cdcf1ae6b39a18c84ddec3e3bf84f2e9e4831`. The ratified version-5
  controlled proof passed on draft PR #1770 at exact head `c8f0a9d5d3ec940f0fcd5d1451234c88d4213cd5`, base/policy
  `539fb33f27d40110699105ff29dcf341b2b7f34e`, and contract hash
  `e4fd4afdcced98a5857f9b9a9add3b7356e0835a6c8ada2df956120dcb4efe24`. PR #1770 was closed unmerged and issue
  [#1739](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1739) was closed as complete.
- Phase 1 authority and completion evidence are recorded by
  [ADR 0011](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/adr/0011-governance-and-compliance-agent.md). Phase 2 implementation and completion evidence are
  recorded by [FPC-2026-08-27-01](#fpc-2026-08-27-01--govern-gnc-after-phase-2-completion) and
  [the dedicated Phase 2 governance document](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/governance/gnc-phase-2-deterministic-advisory.md).
- Capability boundary: Phase 2 adds a trusted-target, deterministic, non-blocking exact-head advisory. It adds no
  semantic model call, required check, ruleset, provider mutation, PR-code execution, auto-action, or merge
  enforcement. Phase 3 and every later phase require a new child contract and explicit ratification under
  [#1557](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1557).
- Governance-document consolidation remains separate under [#1692](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1692); this continuity reconciliation does not authorise that refactor or change policy semantics.
- PR [#1608](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/1608) merged from final reviewed
  head `743ce9254ca0fdb20805a789e4082c2891053109` as GitHub-verified squash
  `1a49cee56255ec4f50495fa9bdd80ddd3f8f6763` on `main`.
- The final exact-head CI run passed PostgreSQL 16 GRAC/authority, PostgreSQL 15 compatibility, Python 3.10–3.12,
  and security jobs. The PostgreSQL 16 job executed the membership and authority regressions rather than skipping
  them.
- PR #1598 records named human sign-off and exact-SHA staging evidence for candidate
  `16d0a69c5d6f9bae94b9251991466bacbf15d3f0`.
- GRAC runtime capability is `CURRENT` only for the evidenced staging slice
  `financial.bond.issuer_reference@1::financial_graph_current_view`. Production certification, capacity, and
  broader generality remain `NEXT`.
- CQ-01/CQ-02 are closed at repository and exact-head CI scope.
- QH-01 is closed at repository/configuration scope through merged PR #1632 and verified squash
  `5b2685c5ff0635cfd586798cbe2df33a33145216`. Later generated knowledge-branch pushes were canceled at Vercel's
  verified-commit gate, so they do not independently prove that `ignoreCommand` executed. A signed or otherwise
  eligible controlled probe remains an operational evidence item, not a repository blocker.
- The non-authoritative DeepSource timeout/configuration contexts were explicitly accepted as non-blocking; #1631
  closed as not planned without source repair or threshold weakening.
- CQ-03A completed through merged PR #1634 and accepted ADR 0009 under GitHub #1633 and Linear DAS-62. The later
  CQ-03B receipt/dependency conflict was ratified as CQ-03B-R1 on 2026-08-17 and is recorded by ADR 0010: exact
  provider statements remain immutable evidence, clean builds use new forward-dated component baselines, targets
  select explicit auth, graph, coordination, or combined profiles, and hosted-history adoption remains blocked until
  CQ-03D. The controlling commitment is FPC-2026-08-13-01. Provider rollout, production
  promotion and recovery evidence remain artefact-specific; production scale, repeated immutable promotion, and
  domain-neutral reuse remain unproven.
- CQ-03B-R1 merged through PR #1640: reviewed head `363b4a880011b969e026f31b41bf1296c5ba95c0`, authoritative
  merge commit `3e0d54cee0baaae34cf5e99ed76e9ef25e2e4763`. R2 then merged through PR #1641 from that
  exact base: reviewed head `9d1cdd77d24ecdfefb2c86633342d98c7c9f262e`, authoritative merge commit
  `ca61a2694c384344ae4a73a4145cd0ff1c8751d4`. Exact-head PostgreSQL 15/16 profile rebuilds, the Docker
  runtime/migration boundary, Sonar, CodeRabbit, and Cubic passed. Greptile's exact-head output was reviewed and
  triaged, and GitHub recorded zero unresolved review threads at merge.
  The provider was not mutated.
- CQ-03C was human-ratified from `main@1b180001b15473953d89a1b8d59a6127ab568095` and merged through PR #1643 as
  `784d092f1204b59e612efd4ff3949f3e3fed12cf` on 2026-08-18. Its read-only evaluator binds profile-specific
  normalized catalog digests, enforces ADR 0009 precedence, distinguishes mismatch from unavailable evaluation, and
  adds disposable PostgreSQL 15/16 deliberate-drift and no-history-mutation fixtures. The authoritative exact-head
  PostgreSQL 15/16 and Python evidence passed. DevSkim, Semgrep, Snyk, CodeQL, Pyre/Pysa, Bandit, and Bearer passed;
  Aikido returned no result after three bounded waits and was not claimed as passing. Required unavailable-check
  fixtures, including an unavailable higher-priority evaluation, return `EVALUATION_INCOMPLETE`; startup and
  readiness prove they cannot mutate schema or migration history; and restricted-runtime tests retain the
  credential-bootstrap authority boundary. Review closure was completed before merge. No hosted target was queried
  or mutated.
- CQ-03D-00 merged through PR #1644 as GitHub-verified squash
  `f199c273068fd44df76c6c7b9efac16c3e33c732` on 2026-08-18. It adds the approval pack, exact read-only preflight
  contract, protected target-binding requirements, history-only execution boundary, and structural documentation
  gates. It does not add the target-bound operator command, approve a target or permit, execute a hosted preflight, or
  adopt provider history.

Primary authorities:

- [Enterprise Readiness Index](../enterprise-readiness-index.md)
- [Agent Task Entry Route](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/agent-task-entry.md)
- [Historical Current State of FarDB](../archive/current-state.md)
- [Claims and Truth Policy](./claims-and-truth-policy.md)
- [Release Evidence Pack](../release-evidence-pack.md)
- [State Machine and Operating Authority](../governance/state-machine-and-operating-authority.md)
- [PostgreSQL migration ledger and drift contract](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/adr/0009-postgresql-migration-ledger-and-drift-contract.md)
- [Historical receipt evidence and target-ledger profiles](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/adr/0010-historical-receipt-evidence-and-target-ledger-profiles.md)
- [Governance and Compliance agent](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/adr/0011-governance-and-compliance-agent.md)
- [Governed Relationship Assertion Contract v1](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/governance/governed-relationship-assertion-contract-v1.md)
- [GRAC v1 exact-SHA staging evidence and sign-off](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/governance/grac-v1-exact-sha-evidence-signoff.md)
- [The Big Read](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/strategy/the-big-read.md)

## Commitments at their recorded checkpoints

The statuses in this section describe each entry’s update date. The
[enterprise readiness index](../enterprise-readiness-index.md#current-issue-and-evidence-status) records later closures.

### FPC-2026-12-01-AIRLOCK — Implement standalone ingestion staging

- **Status:** NEXT. [ADR 0014](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/adr/0014-ingestion-airlock-staging-boundary.md) defines the architecture.
- **Owner:** FarDb maintainer.
- **Completion evidence:** Implementation refs and staging results for schema parity, vault custody,
  reviewer-bound signing and replay-safe outbox delivery into the frozen GRAC v1 contract.

### FPC-2026-11-21-01 — Ratify staged CQ-03D-02 evidence collection

- **Type:** Read-only production evidence-collection procedure and status reconciliation
- **Status:** The bounded collection procedure is ratified; no production connection or collection run is authorized
  until its collection-only invocation is reviewed and validated. Permit and hosted preflight remain pending.
- **Decision or objective:** The named human ratifier approved one use of a read-only evidence-collection stage before
  permit issuance. The approval must be bound at execution to the exact reviewed SHA, the
  `fardb-ledger-profiles-v1` manifest SHA-256, protected target fingerprint, `combined` / `hosted-legacy-v1`, and proposed marker `20260817153547`.
- **Rationale and constraints:** The existing CQ-03D-01 command requires the permit whose production evidence it would
  need to produce. The separate collection stage resolves that sequencing gap while retaining live identity checks,
  complete history, normalized catalog, runtime compatibility, and runtime authority as prerequisites for permit
  review. It is one-use and read-only; failures or incomplete checks stop collection. Keep the authorization, target
  binding, connection inputs, bounded result, and timestamp count in protected operator storage. Discard raw provider
  output. Do not write migration history or perform DDL, DML, grants, role changes,
  credential changes, provider configuration changes, or deployment.
- **Dependencies or blockers:** A reviewed and validated collection-only invocation is required before connecting.
  The existing permit-bound invocation cannot be used for this stage, and no provisional permit or placeholder evidence
  may bypass that guard. After a passing collection, the ratifier must review the results and exact-head CQ-03B/C
  references before separately issuing the exact-SHA permit. Issue #1908 remains the separate history-marker decision.
- **Next action and completion test:** Provide and validate the collection-only invocation against the approved
  procedure; then collect and review all required evidence without exposing raw provider output. Issue the permit only
  after every required result passes and actual/expected catalog digests match. Keep CQ-03D-02 on hold until then.
- **Evidence:** [Database migration authority runbook](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/runbooks/database-migration-authority.md#stage-1--bounded-read-only-evidence-collection),
  [completion checklist item 1](../roadmap/enterprise-readiness-completion-checklist.md#1-cq-03d-02-hosted-read-only-preflight),
  and [issue #1907](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1907).
- **Last updated:** 2026-11-21

### FPC-2026-11-20-01 — Record the CQ-03D-02 production target decision

- **Type:** Hosted preflight target-selection and status reconciliation
- **Status:** One production target is approved for read-only preflight only; protected target binding and single-use
  permit are pending; no hosted preflight has run.
- **Decision or objective:** The named human ratifier selected the existing FarDb production Supabase project as the
  single CQ-03D-02 target on 2026-11-20. This is not a staging target. Approval is limited to the
  repository's permit-bound, read-only preflight; it does not authorize DDL, DML, migration-history adoption, provider
  configuration changes, credential changes, or deployment.
- **Rationale and constraints:** The connected Supabase inventory confirms the selected project's production
  designation and only its `main` branch. No other project or branch is designated as a FarDb staging target. Keep
  project references, database URLs, live OIDs, target bindings, permit
  contents, and raw provider evidence outside the repository. The issue's route and target checkboxes do not replace
  the protected permit required by ADR 0010 and the migration-authority runbook.
- **Dependencies or blockers:** Freeze the reviewed post-merge repository SHA; validate the ledger manifest on that
  exact SHA; establish target identity, build profile, lineage, and required evidence in the protected operator
  surface; then issue the exact-SHA, single-use history-only permit. No connected preflight is authorized until that
  permit is valid. A passing preflight does not authorize the later history marker.
- **Next action and completion test:** Prepare the protected target binding and permit for the selected production
  target, then run the documented read-only preflight from the exact reviewed SHA. Record only the bounded JSON result
  and timestamp count. Stop on any missing evidence or non-PASS outcome.
- **Last updated:** 2026-11-20

### FPC-2026-11-19-01 — Reconcile the CQ-03D-02 Supabase routing prerequisite

- **Type:** PostgreSQL hosted-preflight documentation reconciliation
- **Status:** Repository routing documentation reconciled; no target or permit approved and no hosted preflight executed.
- **Decision or objective:** A documented Supabase direct route or IPv4 port-5432 session-pooler route is acceptable
  to the CQ-03D-01 adapter when `sslmode=verify-full` and an explicit protected trust root (the current
  project-specific Supabase CA obtained from the Supabase Connect dialog) are used. IPv6 is not
  required when using the IPv4 session pooler, whereas a direct route requires network connectivity compatible with
  the endpoint's resolved address (IPv6 or the IPv4 add-on); a generic support response is not a prerequisite when an
  accepted route is available. Port-6543 transaction pooling remains prohibited.
- **Rationale and constraints:** ADR 0010, the database-migration-authority runbook, preflight implementation, and
  unit tests already encode this route policy. The enterprise-readiness roadmap, PR board, checklist, and issue #1907
  had retained older IPv6/support-response wording. This reconciliation changes only that prerequisite; it does not
  select or authorize a hosted target, issue a permit, or authorize the later migration-history marker.
- **Next action and completion test:** Separately select and approve one target, prepare the protected exact-SHA
  single-use permit, then run the bounded read-only preflight. Do not treat the IPv4 route clarification as target
  approval or preflight evidence.
- **Last updated:** 2026-11-19

### FPC-2026-11-05-01 — Record the one-time CI-policy exception for PR #1885

- **Type:** CI evidence exception / release qualification
- **Status:** The one-time exception was exercised for merged PR #1885 at its exact head only. This is a post-cutoff addendum; commercial deployment remains gated.
- **Decision or objective:** Accept owner-approved local substitutes for billing-blocked GitHub Actions jobs at exact head `042df88d9d4b7f778260b7e118762af8a0540d53`. PR [#1885](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/1885) was squash-merged as `ac2ecd0ccbff9f3f7671ddd94ca1109a035abd46`. The exception changes no repository-wide protection and applies only to this PR and head.
- **Evidence and provenance:** GitHub Actions could not start the following billing-blocked checks:
  - `Test Python 3.10`
  - `Test Python 3.11`
  - `Test Python 3.12`
  - `build-and-smoke-test`
  - `Codacy Security Scan`
  - `pysa`

  `Security checks` was skipped because its Python matrix dependencies did not run. Exact-head local validation covered Python 3.10/3.11/3.12, Safety and Bandit security checks, and a production-container build/smoke; it did not run Codacy or Pysa analysis. CircleCI `python-test` and Sonar passed. CircleCI `python-lint`, `python-security`, `frontend-lint`, `frontend-build` and `docker-build` are compatibility-only dummy jobs, per [CI policy](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/ci-required-checks-policy.md#platform-deduplication). DeepSource retained 12 baseline findings and lacked a coverage submission; Aikido SAST/IaC analysis was incomplete. The public PR records the exception and check history. Owner-held sanitized evidence is at `~/.local/share/fardb/evidence/pr1885-042df88`; `validation-summary.md` SHA-256 is `6bc940008265fa0205ed9912f8b2c22505016f0882311a4f3188ed231c13f892` and `logs.sha256` SHA-256 is `fbf80ef1bc0849658797cb0bd6a8bea093fc09c34deefe407db35458de4c6726`.

- **Dependencies or blockers:** Before commercial deployment, run applicable hosted checks and obtain current analyzer and coverage evidence tied to the exact promoted commit and immutable artifact digest. Local substitutes are not passing GitHub Actions statuses. No hosted database operation or deployment was part of the exception.
- **Last updated:** 2026-11-05

### FPC-2026-11-05-02 — Record DB-ADV-01 PR #1672 integration

- **Type:** PostgreSQL ledger performance / exact-head CI exception
- **Status:** Repository change merged; hosted application remains subject to separate gates. This is a post-cutoff addendum.
- **Decision or objective:** Integrate the three-index graph foreign-key migration and ordered migration-identity tests. PR [#1672](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/1672) candidate `9afaa0706a9c19fd5d8fef2ba3c5df3a5970eeb4`, parent `95728000834ffb4523d3089269ec517ad39b3729`, was squash-merged as `231aafa06107bcdf9cdb4ad79ae33894312703b4`; its merge tree `87676a5b09309d1db606a2868b278683ea3af201` matches the candidate tree. Migration SHA-256: `43f59301fa01ade5449d76375b8778d8257063248f87c28de3937004ca8f338e`.
- **Evidence and provenance:** Candidate `9afaa0706a9c19fd5d8fef2ba3c5df3a5970eeb4` passed 83 focused ledger/drift tests and file-scoped pre-commit; Aikido reported zero issues in the changed test file. Broader Python 3.10/3.11/3.12, security, production-container and disposable PostgreSQL 15/16 results belong to parent `95728000834ffb4523d3089269ec517ad39b3729`. The later commit changed test assertions only; those results remain parent-SHA evidence. The owner-approved required-check exception covers the candidate SHA and repository integration only; blocked checks were not reported as passing.
- **Dependencies or blockers:** PostgreSQL 17 evidence, hosted authority/support resolution, target-bound protected preflight, history-adoption approval and an approved maintenance window remain outstanding before hosted application. Before commercial deployment, obtain applicable hosted checks and analyzer/coverage evidence for the exact promoted source and artifact. Merging the migration does not establish resolution of the hosted adviser finding.
- **Last updated:** 2026-11-05

### FPC-2026-11-19-02 — Record valuation and scale-validation evidence limits

- **Type:** Product persistence evidence / production-scale qualification
- **Status:** PR #1925 merged on 2026-11-19 as `966133f97`; its evidence adds useful functionality and
  database-profile coverage but does not close production-scale qualification.
- **Decision or objective:** Persist optional equity valuation and forecast-growth fields and use a one-time real-data
  graph probe to exercise database, API, attestation, and analysis behavior alongside deterministic synthetic scale
  testing.
- **Evidence and provenance:** PR [#1925](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/1925)
  records a 10,000-asset / 50,000-edge SQLite run; a 148-asset / 14,520-edge functionality probe; and an
  operator-reported host-attested PostgreSQL 16.14 disposable four-profile pass. The host report did not capture the
  exact Git SHA or manifest SHA used at execution; the evidence record states that limitation rather than claiming
  exact-SHA CI evidence.
- **Dependencies or blockers:** Stable retained data, an agreed performance budget, PostgreSQL asset-graph workload
  measurements, hosted staging, sustained load, production hardware, and exact-source evidence for the host run remain
  outstanding. The June 2026 RC1 staging smoke applies only to its recorded candidate and must not be inherited by this
  branch.
- **Last updated:** 2026-11-25

### FPC-2026-08-27-01 — Govern GNC after Phase 2 completion

- **Type:** Repository governance / exact-head evidence
- **Status:** Phases 1 and 2 satisfied; Phase 3 not authorised
- **Decision or objective:** Preserve the landed offline replay contract and the deterministic, trusted-target, non-blocking exact-head advisory; require every later phase to proceed through a separately approved exact-base child issue and one bounded PR.
- **Rationale and constraints:** Phase 2 evidence collectively establishes bounded deterministic fail-safe and passing
  output, actual head-changing stale-run cancellation, same-head replay idempotence, and exact binding of the approved
  contract, approval, refs, paths, and evidence. It does not justify semantic/model review, a required check, ruleset
  change, provider action, PR-code execution, auto-resolution, or merge enforcement.
- **Repository scope:** ADR 0011, parent issue #1557, completed Phase 1 issue #1558, closed Phase 2 issue #1739, merged PRs #1673, #1740, and #1768, earlier fail-safe evidence through PR #1742, controlled proof PR #1770 closed unmerged, and any future separately approved child contract.
- **Dependencies or blockers:** Phase 2 has no remaining completion blocker. Phase 3 requires a new exact-base child contract, explicit ratification, a bounded shadow-mode corpus and measurement plan, exact allowed and forbidden files, rollback, merge criteria, stop conditions, and named human review.
- **Evidence and provenance:**
  - **Phase 1:** PR #1673 approved head `dde4427ebfc6807519a9fedf01e182ca43ee70d9`, merge commit
    `bca812c83bd8def01587dc2c050f8c8bc37ad1fc`, 107 resolved review threads, and 90 passing focused tests.
  - **Phase 2 implementation:** PR #1740 approved head `272eb82ccadf2542bc67ffb93202db9ca18c3a7a`, merge commit
    `755814d7d226808051d16f9d17f80342326e6a2a`, and 156 focused tests.
  - **Phase 2 repair:** PR #1768 approved head `47e0522a5e072c070db44c9ae7de97c3d82e9043`, merge commit
    `857cdcf1ae6b39a18c84ddec3e3bf84f2e9e4831`.
  - **Stale-head behavior:** PR #1742 run `33141475497` was cancelled at head
    `2276538275abc9783ace4e8abc36072277d9fae9`; successor run `33141528367` passed after the head advanced to
    `b5bbe70a4a1c69b3ea78a4e70159834c91cc5ef0`.
  - **Controlled proof:** version-5 PR #1770 exact head `c8f0a9d5d3ec940f0fcd5d1451234c88d4213cd5`, contract hash
    `e4fd4afdcced98a5857f9b9a9add3b7356e0835a6c8ada2df956120dcb4efe24`, three byte-identical approval-bound
    passing artifacts, same-head superseded-run cancellation, closure unmerged, and closed issue #1739.
- **Next action and completion test:** Keep Phase 2 advisory-only. Do not begin Phase 3 unless a later precision, appeal/override, recurrence, and stale-head measurement contract is separately ratified under a new exact-base child issue.
- **Last updated:** 2026-09-01

### FPC-2026-08-13-01 — Establish one profile-scoped PostgreSQL migration authority and drift gate

- **Type:** Database architecture / production qualification blocker
- **Status:** In progress — historical status as of 2026-08-18 is superseded for target selection by
  FPC-2026-11-20-01. One production target is now approved for read-only preflight only; the protected permit and
  hosted preflight remain pending.
- **Decision or objective:** Keep one repository-owned PostgreSQL schema authority while composing immutable auth,
  graph, and coordination component ledgers through one target-profile manifest. Preserve exact provider
  `statements[]` as lineage evidence, build clean targets from new forward-dated baselines, and retain ADR 0009's
  fail-closed drift and verify-only runtime contracts.
- **Rationale and constraints:** Read-only evidence confirms six provider receipt identities, but later receipts
  depend on objects not created by the earlier recorded chain. Reusing historical timestamps for reviewed SQL would
  manufacture provenance; replaying the recorded chain would not build clean state. Distinct database capabilities
  also must not receive a universal schema. No hosted schema, migration history, credential, provider link state, or
  production target may change in CQ-03B/C.
- **Repository scope:** ADR 0009 as amended by ADR 0010, GitHub #1633, Linear DAS-62, and the Notion work programme.
  Canonical SQL belongs under `supabase/ledgers/<component>/migrations/`; `supabase/ledger-profiles.json` is the sole
  composition authority. `fresh-v1` and non-executable `hosted-legacy-v1` lineage records explain truthful target
  history without creating a second schema authority.
- **Dependencies or blockers:** CQ-03B-R1/R2, CQ-03C, CQ-03D-00, and CQ-03D-01 merge gates are satisfied. CQ-03D-02
  requires the protected target binding and single-use permit before a hosted preflight. It retains a
  single-use permit bound to exact SHA, profile, target fingerprint, digest, and one timestamp before any hosted
  preflight. A passing preflight does not authorize the later migration-history marker.
- **Evidence and provenance:** merged CQ-03A PR #1634 and squash
  `2dd9f64136eb653284b0f5330a16ee99f6b0b491`; merged clarification PR #1636; merged R1 PR #1640, reviewed head
  `363b4a880011b969e026f31b41bf1296c5ba95c0`, and merge
  `3e0d54cee0baaae34cf5e99ed76e9ef25e2e4763`; bounded read-only provider receipt recheck on 2026-08-17; current
  Supabase CLI documentation and pinned version review; explicit human ratification; GitHub #1633; Linear DAS-62;
  R2 PR #1641, reviewed head `9d1cdd77d24ecdfefb2c86633342d98c7c9f262e`, merge
  `ca61a2694c384344ae4a73a4145cd0ff1c8751d4`, exact-head PostgreSQL 15/16 and Docker-boundary CI, passing
  independent reviews, and zero unresolved review threads; CQ-03C PR #1643 merge
  `784d092f1204b59e612efd4ff3949f3e3fed12cf` with its exact-head PostgreSQL 15/16, Python, security, and review
  evidence; CQ-03D-00 PR #1644, reviewed head `cd976126ffe448aa2748df060128fb227b3b13d5`, merge
  `f199c273068fd44df76c6c7b9efac16c3e33c732`, passing PostgreSQL 15/16 and container-boundary gates, and zero
  unresolved review threads; merged progress reconciliation PR #1645 at
  `c7db82f58ff5335b644328897e8891559330de7f`; human ratification of the CQ-03D-01 production adapter contract on
  2026-08-18; and CQ-03D-01 PR #1646, reviewed head `31229b2455b8e9962030d71a9a7dcf477c0e5f55`, verified squash
  `790274c1b0dbdb43d4bbbbf35c4565dae36c9fe3`, passing exact-head Python 3.10-3.12, PostgreSQL 15/16,
  container-boundary, security, Sonar, and independent-review gates, and zero unresolved review threads.
- **Next action and completion test:** Complete the selected target's protected binding and exact-SHA single-use
  permit; only then run the target-bound hosted preflight from the reviewed repository SHA. Every required
  identity, history, catalog, compatibility, authorization, and parity check must report `PASS`, with bounded redacted
  evidence attached. This step stops after read-only evidence collection and does not authorize the later history
  action. Any single migration-history marker remains a future, separate decision with no DDL, DML beyond exactly
  that permit-bound marker, role, grant, credential, deployment, or provider-configuration change.
- **Last updated:** 2026-08-18

### FPC-2026-08-09-01 — Separate migration and runtime database authority

- **Type:** Security / production qualification blocker
- **Status:** Satisfied — repository implementation and exact-head PostgreSQL 15/16 evidence; provider rollout and
  production qualification remain separate
- **Decision or objective:** Make database mutation and credential bootstrap an explicit operator action, then require
  verify-only startup under restricted runtime credentials that exclude `ADMIN_PASSWORD` and schema-migration
  authority.
- **Rationale and constraints:** ADR 0007 requires distinct application and migration authority. Preserve the custom
  synchronous migration path and SQLite compatibility; do not introduce Alembic, provider-led schema authority,
  dependency changes, or implicit startup repair.
- **Repository scope:** `scripts/migrate_database.py`, startup and database compatibility verification, runtime
  settings, production/container gates, launchers, focused tests, migration-authority runbooks, and the canonical
  operating-authority record merged through PR #1608.
- **Dependencies or blockers:** Repository closure is no longer blocked. Any target-environment rollout still requires
  the documented superuser-owned capability-role bootstrap, explicit operator migration, restricted login binding,
  and fresh target-specific startup, authorization, promotion, rollback, and recovery evidence. Repository code does
  not create provider credentials or mutate provider configuration.
- **Evidence and provenance:** User ratification on 2026-08-09; merged
  [PR #1608](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/1608), final reviewed head
  `743ce9254ca0fdb20805a789e4082c2891053109`, and GitHub-verified squash
  [`1a49cee56255ec4f50495fa9bdd80ddd3f8f6763`](https://github.com/DashFin-FarDb/financial-asset-relationship-db/commit/1a49cee56255ec4f50495fa9bdd80ddd3f8f6763).
  [Final CI](https://github.com/DashFin-FarDb/financial-asset-relationship-db/actions/runs/31684943008) passed the
  PostgreSQL 16 GRAC/authority and PostgreSQL 15 compatibility jobs, Python 3.10–3.12, and security jobs. The merged
  implementation supplies explicit operator migration, superuser-owned capability bootstrap, password-free
  verify-only runtime startup, restricted capability roles, exact privilege/ownership checks, and production Compose
  migration packaging.
- **Post-merge review reference:** Detailed scanner and review-thread dispositions remain in
  [PR #1608](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/1608)'s review record. Issue
  [#1623](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1623) tracks the only durable
  follow-up: a bounded P2 server-side statement-timeout improvement for normal PostgreSQL request connections.
- **Next action and completion test:** Treat CQ-01/CQ-02 as satisfied and follow FPC-2026-08-13-01: begin CQ-03B
  within accepted ADR 0009. Preserve CQ-03D's separate human approval before provider history mutation. Qualify
  provider rollout and production
  promotion
  separately against the exact artefact being deployed. Issue #1623 may proceed as one small P2 PR without displacing
  the CQ-03 programme.
- **Last updated:** 2026-08-13

### FPC-2026-07-21-01 — Close the hosted database authorization gate

- **Type:** Security / release blocker
- **Status:** Satisfied — staging (`db_authz: PASS|run-30002002715`; #1525 / #1528)
- **Decision or objective:** Enforce and prove the deny-by-default hosted PostgreSQL authorization boundary defined
  by ADR 0007.
- **Rationale and constraints:** Database reachability, durability, and application authentication do not prove
  least-privilege database authorization. Changes must be staged, rollback-tested, and kept out of public evidence at
  object-level detail.
- **Repository scope:** `docs/adr/0007-database-authorization-boundary.md`,
  `scripts/check_database_authorization.py`, provider configuration, restricted closure evidence, release record.
  Workflow wiring exists in `release-evidence-verify.yml`, `staging-promotion.yml`, and `production-promotion.yml`
  (H-P0-04 Satisfied for staging). Assert-path `hardening_tier=P0` fails closed when DB authz is skipped; staging,
  production, and release-evidence authz steps fail closed when any required boundary secret is missing
  (asset-graph, auth/app or postgres fallback, and coordination). Operator setup path:
  `docs/runbooks/database-authorization-closure.md`,
  `docs/evidence-records/templates/db-authz-*.md`,
  `.github/ISSUE_TEMPLATE/database_authorization_closure.md`.
- **Dependencies or blockers:** Production twin still needs its own SHA-bound authz PASS when that artefact is
  promoted. Restricted worksheet remains offline.
- **Evidence and provenance:** ADR 0007 is accepted and the bounded checker was merged through PR #1482. Fail-closed
  Assert-path wiring landed through PR #1506. The operator closure setup path (runbook, worksheets, issue template,
  per-boundary schema secrets) landed through PR #1520 (`e121b54d` on `main`). Deny-by-default migrations landed
  through PR #1526 (`8f95fad1` on `main`). Staging closure tracker [#1525](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1525)
  captured a P0 `release-evidence-verify` pass at `29991d03` with public marker
  `db_authz: PASS|run-30002002715` ([run 30002002715](https://github.com/DashFin-FarDb/financial-asset-relationship-db/actions/runs/30002002715));
  committed redacted record in PR #1528 (`docs/evidence-records/hp004-db-authz-pass-29991d03.md`). Restricted exit
  criteria, fixed-search-path review, credential/rollback review, and named sign-off completed 2026-07-24.
- **Next action and completion test:** Treat staging H-P0-04 / FPC-2026-07-21-01 as Satisfied. For production, repeat
  the SHA-bound `db_authz: PASS|<opaque-ref>` attachment against the production Environment before claiming that
  target closed.
- **Last updated:** 2026-07-24

### FPC-2026-07-21-02 — Prove release repeatability for the exact artefact

- **Type:** Release / operations
- **Status:** Planned
- **Decision or objective:** Bind hosted promotion, scanner, operator, rollback, and restore evidence to the exact
  immutable release artefact under consideration.
- **Rationale and constraints:** RC1 proves an identified earlier candidate, not every later commit. Repository CI and
  bounded health do not prove hosted durable graph truth.
- **Repository scope:** `docs/release-evidence-pack.md`, `docs/release-checklist.md`,
  `.github/workflows/release-evidence-verify.yml`, hosted-readiness tooling and evidence records;
  `staging-promotion.yml` / `production-promotion.yml` (H-P1-02); post-recovery re-smoke (H-P1-03 / PR #1510).
- **Dependencies or blockers:** Selected release SHA; target environment; database authorization closure; named
  operators; fresh hosted and restore outputs.
- **Evidence and provenance:** The current-state strategy and enterprise-readiness index both preserve fresh-evidence
  requirements for later releases. Hardening automation through H-P1-02 and H-P1-03 (PR #1510) is on `main`.
- **Next action and completion test:** Promote the same immutable artefact through the governed path and obtain a
  complete evidence ledger with durable persisted startup, scanner review, operator sign-off, rollback, and restore
  proof.
- **Last updated:** 2026-07-21

### FPC-2026-07-21-03 — Establish a measured capacity and resilience envelope

- **Type:** Roadmap
- **Status:** Planned
- **Decision or objective:** Define the workload, failure, latency, memory, connection, rebuild, lock, and cost envelope
  FarDB can support before making production-scale claims.
- **Rationale and constraints:** Representative CI fixtures exist, but the repository does not prove million-node or
  million-edge operation, sustained production load, dense-view limits, or realistic concurrency and cost.
- **Repository scope:** `docs/testing/operational-drill-and-scale-validation-pack.md`, observability assets, staging
  datasets, benchmark and fault harnesses.
- **Dependencies or blockers:** Stable staging dataset; performance budget; observability dashboards; named operators;
  release-safe test boundaries.
- **Evidence and provenance:** Verified as an open proof in the current-state strategy, enterprise roadmap, validation
  audit, and Big Read.
- **Next action and completion test:** Approve representative workload tiers, run bounded production-shaped tests
  outside normal CI, and record reproducible p50/p95/p99, rebuild, persistence, lock, memory, connection, and cost
  results with explicit limits.
- **Last updated:** 2026-07-21

### FPC-2026-07-21-04 — Ratify the governed relationship-assertion contract

- **Type:** Product architecture
- **Status:** Verified — bounded exact-SHA staging slice `CURRENT`; broader capability remains `NEXT`
- **Decision or objective:** Decide and document the lifecycle that distinguishes propositions, evidence, assertions,
  determinations, projections, corrections, supersession, authority, purpose, and time.
- **Rationale and constraints:** This is the differentiating semantic core. It may be represented as current only
  inside a verified evidence boundary; plausible foundations do not justify transferring or broadening that claim.
- **Repository scope:** ADR 0008, frozen contract v1, conformance, schema, lifecycle, projection, publication, APIs,
  UI, staging proof, exact-SHA evidence, and continuity/strategy links delivered through #1532–#1540 and PR #1598.
- **Dependencies or blockers:** The bounded staging slice is proved. Production certification, capacity, a second
  predicate, and broader-domain generality remain separate gates.
- **Evidence and provenance:** User decision 2026-07-25; original contract baseline `5e457537`; reviewed implementation
  baseline `0a72dfee`; ADR 0008 Accepted; the #1532–#1540 delivery sequence completed; PR #1598 records exact-SHA
  staging evidence and sign-off for `financial.bond.issuer_reference@1::financial_graph_current_view` at
  `16d0a69c5d6f9bae94b9251991466bacbf15d3f0`.
- **Next action and completion test:** Preserve the bounded staging claim while closing the runtime/migration-authority
  boundary and later qualifying a new exact production candidate. Do not transfer the staging approval to another
  SHA, predicate, environment, or broader capability.
- **Last updated:** 2026-08-08

### FPC-2026-07-21-05 — Prove domain generality without weakening the core

- **Type:** Product roadmap
- **Status:** Deferred
- **Decision or objective:** Demonstrate a second expert-led domain through a versioned adapter or domain pack without
  changing the canonical core for domain-specific convenience.
- **Rationale and constraints:** Medical research, supply chains, patents, workforce, benefits, banking liabilities,
  and generic relationship analysis are potential applications, not current product claims.
- **Dependencies or blockers:** Governed assertion contract; domain-admission test; conformance fixtures; privacy and
  authorization model; design partner and expert review.
- **Evidence and provenance:** Strategy documents classify cross-domain reuse as a future proof and explicitly reject
  current claims of a complete multi-domain suite or industry standard.
- **Next action and completion test:** After the assertion contract is ratified, select one bounded reference domain and
  show measurable expert workflow value with no unplanned canonical-core changes.
- **Last updated:** 2026-07-21

## Decision and delivery record

### FARDB-GRAC-V1 — Governed Relationship Assertion Contract v1

- **Type:** Architecture and product milestone
- **Status:** Verified — bounded staging slice
- **Decision:** Make append-only governed assertions the authoritative source
  for relationship provenance, evidence, authority, time, confidence,
  lifecycle and supersession; retain the graph as a deterministic projection.
- **First proof:** `financial.bond.issuer_reference@1` complete financial
  vertical slice.
- **Constraints:** Main repository only; FastAPI + Next.js production path;
  SQLite/PostgreSQL parity; existing rebuild control plane owns publication;
  no raw evidence blobs, multi-domain expansion or graph-database migration.
- **Evidence:** User decision dated 2026-07-25; original contract baseline
  `5e45753705c10c2c4f50e0e9bc4d07b823d752ab`; reviewed implementation baseline
  `0a72dfee67aae4ef7cc44041347474a6a6e234cd`; tracker epic #1530 / children #1531–#1540; completed delivery
  sequence and exact-SHA sign-off in PR #1598; ADR 0008 Accepted; frozen contract
  [governed-relationship-assertion-contract-v1.md](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/governance/governed-relationship-assertion-contract-v1.md).
- **Evidence boundary:** The
  [exact-SHA sign-off record](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/governance/grac-v1-exact-sha-evidence-signoff.md) proves only
  `financial.bond.issuer_reference@1::financial_graph_current_view` in the recorded staging scope at `16d0a69c`.
- **Next action:** Close runtime/migration authority before a new exact production qualification candidate is selected.
- **Completion test:** A new candidate preserves the evidenced GRAC invariants while satisfying the separate
  production authority, recovery, dependency, quality, and promotion gates.
- **Last updated:** 2026-08-08

### FPC-2025-10-26-01 — Financial relationship prototype becomes a versioned project

- **Type:** Milestone
- **Status:** Verified
- **Decision or objective:** Establish the financial asset relationship database as a repository-backed engineering
  project following the October 2025 working prototype.
- **Evidence and provenance:** Repository history and the milestone chronology in `docs/strategy/the-big-read.md` record
  the initial commit on 2025-10-26, followed by 2D/3D visualization and formulaic-analysis work and early Vercel,
  Next.js, and FastAPI integration.
- **Last updated:** 2026-07-21

### FPC-2026-04-17-01 — FastAPI and Next.js declared the production architecture

- **Type:** Architecture decision
- **Status:** Verified
- **Decision or objective:** Treat FastAPI plus Next.js as the production product path and Gradio as non-production.
- **Rationale and constraints:** Prevent prototype and demonstration surfaces from acquiring production authority or
  diverting enterprise-readiness work.
- **Evidence and provenance:** [ADR 0001](../adr/0001-production-architecture.md), accepted 2026-04-17; reinforced by
  `AGENTS.md` and repository automation policy.
- **Last updated:** 2026-07-21

### FPC-2026-04-30-01 — PostgreSQL selected for hosted durability

- **Type:** Architecture decision
- **Status:** Verified
- **Decision or objective:** Use PostgreSQL for hosted durable state while preserving SQLite compatibility for local
  development and tests.
- **Rationale and constraints:** Hosted graph truth cannot depend on process memory or an ephemeral filesystem.
- **Evidence and provenance:** [ADR 0002](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/adr/0002-hosted-deployment-and-persistence.md), adopted 2026-04-30.
- **Last updated:** 2026-07-21

### FPC-2026-05-01-01 — Hosted readiness and durable graph round-trip foundations

- **Type:** Milestone
- **Status:** Verified
- **Decision or objective:** Separate liveness from readiness, add hosted smoke checking, support PostgreSQL URL
  handling, and prove graph save/load fidelity including stale-row removal and legacy relationship expansion.
- **Repository scope:** PRs #1096, #1100, #1103, #1107, #1108, #1114, and #1119.
- **Evidence and provenance:** [Enterprise Readiness Index](../enterprise-readiness-index.md),
  [roadmap](../archive/enterprise-readiness-roadmap.md),
  [audit](../audits/enterprise-readiness-audit.md), repository tests, and merged history.
- **Last updated:** 2026-07-21

### FPC-2026-05-15-01 — Rebuild and recovery control plane made explicit

- **Type:** Architecture / milestone
- **Status:** Verified
- **Decision or objective:** Move rebuild operations behind authenticated operator authority, persisted job state,
  structured audit events, metrics, failure detection, recovery gating, and deterministic reconciliation plans.
- **Repository scope:** PRs #1141, #1144, #1155, #1157, #1161, #1167, #1169, and #1193.
- **Rationale and constraints:** Ambiguous mutation and recovery authority must fail closed; stale workers cannot retain
  write authority.
- **Evidence and provenance:** Current code and tests, the state-machine authority, enterprise audit, and Big Read
  chronology.
- **Last updated:** 2026-07-21

### FPC-2026-06-15-01 — Distributed cancellation and stale-writer integrity hardened

- **Type:** Milestone
- **Status:** Verified
- **Decision or objective:** Require `execution_id` ownership for rebuild mutations, cancellation checks in processing
  loops, lock-loss fencing, heartbeats, and fail-closed recovery behavior.
- **Repository scope:** Stage 5C work through PR #1255 and supporting integration tests.
- **Evidence and provenance:** `AGENTS.md`, state-machine authority, current implementation and validation audit.
- **Last updated:** 2026-07-21

### FPC-2026-06-25-01 — Enterprise-readiness remediation sequence reconciled

- **Type:** Audit / milestone
- **Status:** Verified
- **Decision or objective:** Close the highest-value repository implementation gaps without reopening architecture:
  persistence, startup/reload, promotion proof, API contracts, recovery, distributed hosting, failure-mode validation,
  security/governance documentation, DR documentation, and release evidence.
- **Repository scope:** PRs #1287 through #1301 and their canonical audit, roadmap, board, checklist, and evidence pack.
- **Rationale and constraints:** Durable persistence gates restart, promotion, and DR; one PR equals one decision.
- **Evidence and provenance:** [Enterprise Readiness Index](../enterprise-readiness-index.md),
  [audit](../audits/enterprise-readiness-audit.md),
  [roadmap](../archive/enterprise-readiness-roadmap.md),
  [PR board](../archive/enterprise-readiness-pr-board.md), and merged implementation.
- **Last updated:** 2026-07-21

### FPC-2026-06-27-01 — Release evidence became a canonical operating discipline

- **Type:** Governance / milestone
- **Status:** Verified
- **Decision or objective:** Map each release gate to exact automated evidence, target-environment proof, manual
  artifacts, redaction rules, operator ownership, and blocker semantics.
- **Repository scope:** Issues and follow-ups #1302 through #1318; operational evidence framework; hosted-readiness
  guide; release-candidate and drill templates; DR and scale-validation packs.
- **Evidence and provenance:** Committed documents and evidence templates linked from the enterprise-readiness index.
- **Last updated:** 2026-07-21

### FPC-2026-06-29-01 — Hosted startup fallback and degraded boot behavior corrected

- **Type:** Architecture / incident follow-up
- **Status:** Verified
- **Decision or objective:** Resolve hosted graph persistence consistently, allow narrowly scoped degraded boot for the
  hosted fallback boundary, and preserve strict fail-fast behavior for local or explicitly dedicated persistence.
- **Rationale and constraints:** Liveness recovery must not be mistaken for persisted graph truth; the strict promotion
  gate remains separate.
- **Repository scope:** PR #1337 for hosted graph URL resolution and PR #1339 for hosted degraded startup behavior.
- **Evidence and provenance:** Merged PR descriptions, implementation, and regression tests.
- **Last updated:** 2026-07-21

### FPC-2026-06-29-02 — RC1 durable release evidence approved

- **Type:** Release milestone
- **Status:** Verified
- **Decision or objective:** Capture an auditable release record for RC1 / Objective 2 follow-up.
- **Evidence and provenance:** [RC1 evidence record](../evidence-records/rc1-objective-2-follow-up.md) identifies release
  commit `c54323552e44032c79f99d377b0881a1ddaf6368`, reports CI success, persisted hosted startup with 19 assets and
  73 relationships, scanner review, named operators, and a passed restore rehearsal. The record marks the candidate
  approved.
- **Constraints:** This is candidate-specific evidence, not approval of later commits or a production-scale
  certificate.
- **Last updated:** 2026-07-21

### FPC-2026-07-15-01 — Claim taxonomy adopted

- **Type:** Governance / strategy decision
- **Status:** Verified
- **Decision or objective:** Classify material claims as `CURRENT`, `NEXT`, `RESEARCH`, `ASPIRATION`, or `EXCLUDED`,
  and tie current claims to dated evidence.
- **Rationale and constraints:** Prevent strategy, research, or future domain potential from being represented as
  implemented capability.
- **Evidence and provenance:** PR #1477 merged on 2026-07-15; `docs/strategy/claims-and-truth-policy.md`, current-state
  strategy, and Big Read use the taxonomy.
- **Last updated:** 2026-07-21

### FPC-2026-07-19-01 — Hosted database authorization contract accepted

- **Type:** Security architecture decision
- **Status:** Implemented
- **Decision or objective:** Make FastAPI the only product ingress to canonical database state; revoke unintended
  untrusted provider-role authority; separate application, migration, recovery, and administrative authority; and
  verify the boundary with bounded tooling and restricted evidence.
- **Evidence and provenance:** [ADR 0007](../adr/0007-database-authorization-boundary.md) and
  `scripts/check_database_authorization.py`, merged through PR #1482 on 2026-07-19.
- **Constraints:** The contract and checker are implemented, but live target-environment closure is not verified by the
  public repository evidence reviewed for this ledger.
- **Next action and completion test:** See FPC-2026-07-21-01.
- **Last updated:** 2026-07-21

### FPC-2026-07-20-01 — Dependency and CI guardrails repaired after automated updates

- **Type:** Maintenance milestone
- **Status:** Verified
- **Decision or objective:** Preserve reproducible frontend installs and CI validation after automated dependency
  updates.
- **Evidence and provenance:** Main includes PRs #1492, #1493, #1497, #1499, #1504, and #1505, covering workflow lint
  and pin guards, the TypeScript 5.9 / ESLint 9 compatibility baseline, Super-Linter Checkov/actionlint handling,
  follow-up lifecycle documentation, native libc lockfile filters, and post-restore constraint verification.
- **Constraints:** These repairs preserve the baseline; they do not change the strategic release gates.
- **Last updated:** 2026-07-21

### FPC-2026-07-21-06 — Hardening P0 foundation and P1 promotion automation landed

- **Type:** Milestone
- **Status:** Verified
- **Decision or objective:** Automate hardening backlog P0 foundation gates and the first P1 promotion proofs without
  claiming live authorization or DR rehearsal closure.
- **Repository scope:**
  - PR #1506 — P0 foundation gates (`cabb8222` lineage on `main`)
  - PR #1508 — H-P1-01 `--assets-smoke` with `--require-persistence` (`5c507f6c`)
  - PR #1509 — H-P1-02 `production-promotion.yml` twin (`74c5451a`)
  - PR #1510 — H-P1-03 post-recovery readiness re-smoke (`21f54a42`)
- **Evidence and provenance:** Merged history on `main`; evidence pack / board rows for H-P1-01 and H-P1-02 marked
  Satisfied - automated. H-P1-03 merged via PR #1510. H-P0-04 is Satisfied for staging: redacted PASS, restricted exit
  criteria, and named sign-off recorded (#1525 / PR #1528 / PR #1529; `db_authz: PASS|run-30002002715`).
- **Last updated:** 2026-07-25

## Deferred work

| Item                                       | Status   | Reactivation condition                                                                  |
| ------------------------------------------ | -------- | --------------------------------------------------------------------------------------- |
| Multi-region or advanced hosting topology  | Deferred | Single-region durable release and restore behavior is repeatable, measured, and costed. |
| Specialist graph engine                    | Deferred | A measured workload crosses an agreed PostgreSQL or in-memory projection threshold.     |
| Multi-tenancy and jurisdictional isolation | Deferred | A bounded product/domain requirement and authorization model are approved.              |
| Federated evidence verification            | Deferred | Assertion contract, evidence custody, and partner requirements are proven.              |
| Offline or crisis operational profile      | Deferred | Separate safety case, product need, and certification envelope exist.                   |
| Formal standards claim                     | Deferred | At least two domains and an external conformance implementation demonstrate adoption.   |
| Residual frontend mock typing cleanup      | Deferred | Convert opportunistically when the affected tests are next edited.                      |

## Open questions and conflicts

1. **Database authorization closure:** Staging H-P0-04 / FPC-2026-07-21-01 is Satisfied
   (`db_authz: PASS|run-30002002715` / #1525 / #1528). Production still needs its own SHA-bound authz PASS when that
   artefact is under promotion.
2. **Current-release identity:** RC1 is approved for its June 2026 SHA. No later SHA inherits that approval. Select the
   next immutable candidate before claiming a current enterprise release.
3. **Documentation freshness:** The [Enterprise Readiness Index](../enterprise-readiness-index.md) dated 2026-07-15
   predates PR #1482 and the 2026-07-20 through 2026-07-21 hardening sequence. Reconcile its implementation inventory
   when the next release record is prepared.
4. **Tracker vs ledger:** Active commitments in this ledger may outlive or precede open GitHub issues/PRs. Empty or
   sparse trackers are not evidence that release gates are satisfied.
5. **GRAC claim boundary:** ADR 0008 and the frozen contract define semantics. The
   [exact-SHA sign-off](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/governance/grac-v1-exact-sha-evidence-signoff.md) supersedes earlier all-`NEXT` wording only
   for `financial.bond.issuer_reference@1::financial_graph_current_view` in the recorded staging scope. Production,
   capacity, second-predicate, and broader-domain claims remain `NEXT`.

## Agent-ready handoff

Start with the [current issue and evidence status](../enterprise-readiness-index.md#current-issue-and-evidence-status).
The cutoff material below preserves the historical handoff.

### Verified state at the historical cutoff

- Production path: FastAPI plus Next.js; Gradio non-production.
- Hosted durability: PostgreSQL; SQLite retained locally.
- Durable graph load, startup provenance, promotion checking, recovery control plane, API contracts, governance, DR
  documentation, and release-evidence mechanisms exist in the repository.
- RC1 has candidate-specific approved hosted and restore evidence.
- `main` is `0984f6225cc0f42ff02a9f7eda7b314566d759d0` at this cutoff.
- `main` was separately verified at `231aafa06107bcdf9cdb4ad79ae33894312703b4` on 2026-11-05 for the PR #1885 and #1672 addenda; the broader historical review was not refreshed.
- CQ-01/CQ-02 are closed through merged PR #1608 with exact PostgreSQL 15/16 authority evidence. QH-01 is closed
  through merged PR #1632. Provider rollout and production qualification remain separate evidence obligations.
- CQ-03 is the active critical-path programme. CQ-03A is complete through accepted ADR 0009 and merged PR #1634;
  CQ-03B-R1 is human-ratified, recorded by ADR 0010, and merged through PR #1640. R2 is verified and merged through
  PR #1641. CQ-03C is verified and merged through PR #1643. CQ-03D-00 is verified and merged through PR #1644.
  CQ-03D-01 is ratified, verified, and merged through PR #1646. No CQ-03D-02 target or permit is approved; the hosted
  preflight and any later provider history adoption remain pending separate authorization under CQ-03D.
- GRAC v1 is `CURRENT` only for the exact-SHA staging slice recorded by PR #1598; broader claims remain `NEXT`.
- GNC Phase 1 is complete through PR #1673. Phase 2 is complete through implementation PR #1740, repair PR #1768,
  and the enrolled version-5 controlled proof on PR #1770, which was closed unmerged before issue #1739 closed.
  Phase 2 is a deterministic, non-blocking, trusted-target advisory
  only. Phase 3, live enforcement, semantic-model review, ruleset/provider integration, and any increase in write or
  merge authority remain unauthorised and unimplemented.
- PR #1742 added the safe local WSL observability launcher and supplied partial unenrolled-input Phase 2 evidence. PR #1748
  fixed native-Windows SQLite path resolution and passed the exact-head Windows Python 3.10/3.12 dependency matrix.

### Governing constraints

- One PR equals one decision.
- Verify branch, ref, PR, and merge state before reviewing or changing work.
- Durable persistence gates restart, promotion, and DR.
- Bounded health is not durable graph truth.
- Ambiguous mutation and recovery authority fails closed.
- Current claims require dated evidence; future strategy must remain labelled.
- Never expose credentials, live topology, raw provider findings, or restricted authorization evidence.

### Current navigation

Use the [agent task entry route](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/agent-task-entry.md) to select work and the
[enterprise readiness index](../enterprise-readiness-index.md#current-issue-and-evidence-status)
to identify outstanding evidence. Use the [database migration authority runbook](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/runbooks/database-migration-authority.md)
for the bounded procedure if a future target-specific action is separately authorized.

### Completion test

One declared PostgreSQL authority can build fresh auth, graph, coordination, and explicitly combined profiles from
new forward migrations, explain approved legacy history without replaying it, and detect profile-specific unrecorded
drift. CI and readiness fail clearly on drift or an unknown profile/lineage while the restricted application role
remains verify-only and cannot acquire migration, ownership, grant-management, history-adoption, or implicit
credential-bootstrap authority.

### Dated post-cutoff addendum — 2026-11-27 (`main@de676fc64`)

- **Hardening backlog (PRs #1965–#1975):** Implemented and merged all 11 `H-P1`–`H-P3` hardening items (`H-P1-04`, `H-P2-01`–`H-P2-05`, `H-P3-01`–`H-P3-05`), including fencing tokens, single-running-job partial unique index, unified orphan auto-recovery, restore-boundary skew check, global `slowapi` rate limiting, `REBUILD_OPERATOR_USERNAMES` RBAC allowlist, slim Vercel `api/requirements.txt` + `psycopg2` pooling, production observability/docs lockdown, and SoD/expiry verification flags.
- **Hosted `H-P2-03` migration (PR #1976):** Applied `20261127030000_enforce_single_running_rebuild_job.sql` to hosted Supabase with SHA-bound verification (`docs/evidence-records/hp203-single-running-index-migration-48a36108.md`).
- **Operational drills, scale validation, ADR 0012, and operator sign-off (PRs #1982–#1985):** Closed `#1919` (all 5 operational drills passed), `#1918` (PostgreSQL 18.6 `SCALE10K` 10,000-asset / 50,000-relationship baseline), `#1920` (`docs/adr/0012-multi-region-and-advanced-hosting-strategy.md`), and `#1914` (`docs/evidence-records/operator-signoff-bf624469-2026-11-27.md`).
- **Repository documentation cleanup (PRs #1986–#1990):** Archived 118 historical root and `docs/` files locally with SHA-256 manifests and refreshed core developer docs (`TESTING.md`, `DATABASE.md`, `QUICK_START.md`, `DOCKER.md`, `DEPLOYMENT.md`, `ARCHITECTURE.md`, `README.md`).
- **Release evidence:** See the [current issue and evidence status](../enterprise-readiness-index.md#current-issue-and-evidence-status).

## Backfill coverage and gaps

### Sources reviewed

- Repository `main` through `0984f6225cc0f42ff02a9f7eda7b314566d759d0` on 2026-09-01.
- Repository agent instructions and production-architecture declaration.
- Enterprise-readiness index, audit, roadmap, PR board, validation-gap audit, release checklist, release evidence pack,
  hosted staging baseline, operational evidence framework, drill and scale-validation documents, and risk register.
- ADRs and governance authorities referenced by those indices, including ADRs 0001, 0002, 0005, 0006, and 0007.
- RC1 committed evidence record and its repository companion issue record.
- Current-state strategy, claims taxonomy, and Big Read chronology.
- Merged hardening PRs #1506, #1508, #1509, and #1510 (H-P1-03).
- Merged GRAC foundation PRs #1541, #1542, #1549, #1550, and #1552.
- Merged CQ-01/CQ-02 PR #1608, its final exact-head CI, and post-merge review-thread disposition.
- Merged QH-01 PR #1632 and Linear DAS-63; closed external-quality record #1631; active CQ-03 programme record #1633,
  merged CQ-03A PR #1634, accepted ADR 0009, merged clarification PR #1636, ratified ADR 0010, merged CQ-03D-01 PR
  #1646, and Linear DAS-62.
- GNC programme issue #1557, completed Phase 1 issue #1558, closed Phase 2 issue #1739, accepted ADR 0011, merged
  PRs #1673, #1740, and #1768, and controlled proof PR #1770 closed unmerged after its version-5 completion evidence.
- Read-only Supabase aggregate inventory and migration history captured on 2026-08-13 and revalidated at bounded
  identity/status scope on 2026-08-17; current Supabase CLI workflow documentation reviewed; no provider mutation.
- Available ChatGPT continuity context covering the enterprise-readiness program, PR #1096 onward, RC1 evidence work,
  hosted startup incidents, audit completion, and agreed future-work discussions.

### Confidence limits

- Earlier conversation context was used to locate and organize decisions, not to prove implementation.
- The ledger does not reproduce every PR, issue, review comment, CI run, or conversation.
- Supabase schema and migration history were inspected read-only at aggregate scope; no schema, history, role,
  credential, project, deployment, Vercel, scanner, or authorization mutation was performed.
- Restricted provider payload content was used only for bounded classification and adjudication; it was not copied
  into this public ledger. Exact protected evidence remains outside the repository.
- RC1 evidence is accepted as a committed candidate-specific record; its live artifacts were not recaptured.
- Dates for grouped implementation phases are representative ledger anchors; individual PR merge dates remain
  authoritative in GitHub.

### Maintenance rule

Update this ledger whenever a FarDB discussion produces an agreed plan, architecture or governance decision, audit
conclusion, roadmap change, material blocker, milestone, handoff, or completion claim. Reconcile existing entries
instead of appending duplicates, and require repository or target-environment evidence before advancing an item to
`Implemented` or `Verified`.
