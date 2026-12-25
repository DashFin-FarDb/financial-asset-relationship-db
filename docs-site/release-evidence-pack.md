---
title: Release Evidence Pack
---

# Release Evidence Pack

**Status:** Active
**Issue:** #1300
**Scope:** Enterprise release evidence mapping for the FastAPI + Next.js production stack.

## Purpose

This evidence pack maps each enterprise release gate to concrete automated evidence, CI or smoke commands, manual
operator artifacts, and remaining work. It is the auditable companion to the
[Enterprise Release Checklist](./release-checklist.md).

For the evidence formatting and review rules that keep artifacts from overstating or understating their claim, see
[Operational Evidence Capture Framework](./operations/operational-evidence-capture-framework.md).

The manual **Release Evidence Verify** workflow run (`.github/workflows/release-evidence-verify.yml`) is the single
reproducible mechanism for generating the JUnit/readiness artifacts and gate summary used by this pack's evidence
status model.

The document distinguishes:

- **implemented:** runtime or operational capability exists;
- **tested:** targeted tests prove the capability;
- **CI-enforced:** a workflow or required check runs the proof automatically;
- **operator-rehearsed:** an operator has attached hosted logs, workflow runs, or sign-off artefacts.

Do not attach secrets, raw database connection strings, full graph dumps, bearer tokens, private keys, or raw exception
traces to release evidence.

## Evidence Status Legend

- `Satisfied - automated`: covered by committed tests or CI jobs.
- `Satisfied - documented`: covered by authoritative docs or runbooks.
- `Satisfied - manual evidence required`: implementation/docs exist, but release sign-off requires attached operator
  evidence.
- `Partially satisfied`: meaningful evidence exists, with a documented non-blocking gap.
- `Blocked`: release cannot proceed until the listed evidence or remediation is complete.

## Evidence Matrix

| Gate                | Status                               | Automated evidence                                                                                                                                                       | Manual evidence                                                                                                                                             | Release blocker?                                                                   | Remaining work                                                                                                                                                                                       |
| ------------------- | ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Architecture        | Satisfied - documented               | PR review confirms production code paths remain FastAPI backend and Next.js frontend.                                                                                    | Confirm release artefact and deployment procedure do not depend on `app.py` or Gradio.                                                                      | Yes, if production artefacts depend on Gradio.                                     | None for this gate when release artefacts target `api/` and `frontend/`.                                                                                                                             |
| Durable Persistence | Satisfied - automated                | Repository persistence, lifecycle persistence, hosted startup readiness, and field-fidelity tests.                                                                       | Confirm hosted `ASSET_GRAPH_DATABASE_URL` points to the intended durable graph database boundary.                                                           | Yes, for staging/production promotion.                                             | Attach hosted database configuration evidence without exposing secrets.                                                                                                                              |
| Restart / Reload    | Partially satisfied                  | Lifecycle persisted-startup tests and clean restart-recovery integration test.                                                                                           | Attach restart/redeploy evidence showing persisted startup source after graph persistence.                                                                  | Yes, if restart proof is absent for staging/production.                            | Strict stale-owner restart composition is now covered by the dedicated restart/recovery integration test; attach restart/redeploy evidence showing persisted startup source after graph persistence. |
| Promotion           | Satisfied - manual evidence required | Hosted readiness script and workflow support `--require-persistence`; readiness endpoint exposes persisted startup evidence.                                             | Attach staging/prod smoke output from `scripts/check_hosted_readiness.py <base_url> --require-persistence`, plus bounded `/api/assets?per_page=1` evidence. | Yes.                                                                               | Hosted promotion proof remains manual until actual target-environment logs are attached.                                                                                                             |
| API Contract        | Satisfied - automated                | Density formula/parity tests, pagination `hasMore` tests, `AssetPageResponse` alias tests, rebuild job-list `total` / `hasMore` tests, frontend API contract seam tests. | Confirm frontend build or CI run used for release includes the contract tests.                                                                              | No.                                                                                | None for this gate when the listed contract tests run for the release commit.                                                                                                                        |
| Recovery / Rebuild  | Satisfied - automated                | Distributed lock runtime tests, RecoveryGate unit/integration tests, stale-owner tests, lock refresh flow tests.                                                         | Operator confirms no active rebuild job and valid/expired-safe `graph_rebuild` lock state before promotion.                                                 | Yes, if active rebuild or unsafe lock state exists.                                | None for automated proof; attach operator pre-promotion check.                                                                                                                                       |
| Security            | Satisfied - manual evidence required | Auth/router audit logging tests, security-event tests, protected rebuild endpoint tests, dependency/code/workflow scanner jobs.                                          | Record non-blocking scanner failures with reason, owner, and follow-up issue; confirm no active critical security gate is bypassed.                         | Yes, for unapproved critical/high security failures or undocumented gate bypasses. | Attach security scan summary and exception records where applicable.                                                                                                                                 |
| Governance          | Satisfied - documented               | Governance policy, state-machine authority, release checklist, ADRs, and PR scope guardrails.                                                                            | Named operator ownership for deploy, rollback, restore, and persistence verification.                                                                       | Yes, if owner/sign-off is missing for enterprise release.                          | Attach named release operator and approver sign-off.                                                                                                                                                 |
| Disaster Recovery   | Satisfied - manual evidence required | Backup/restore/DR runbook, ADR 0005, and deployment operating model.                                                                                                     | Restore rehearsal log, selected restore point, database-boundary topology, and post-restore smoke evidence.                                                 | Yes, before final enterprise release sign-off.                                     | DR restore rehearsal remains manual evidence until an actual rehearsal artefact is attached.                                                                                                         |

Current RC1 / Objective 2 follow-up live record:
[issue #1330](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1330).
The committed companion record is
[docs/evidence-records/rc1-objective-2-follow-up.md](./evidence-records/rc1-objective-2-follow-up.md).
The live record has been fully verified, executed, and approved for its objective-scope items;
several release gates (DR, Promotion, Security) still require manual evidence per their respective
blocking rules.

## Gate Evidence Details

### 1. Architecture Gate

Required proof:

- Production scope remains FastAPI backend in `api/` and Next.js frontend in `frontend/`.
- Gradio `app.py` remains demo/internal testing only and is not part of production release artefacts.

Evidence sources:

- [ADR 0001: Production Architecture](./adr/0001-production-architecture.md)
- [Automation Scope Policy](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/.github/AUTOMATION_SCOPE_POLICY.md)
- [Enterprise Deployment Operating Model](./enterprise-deployment-operating-model.md)

Manual release attachment:

- Release artefact or deployment manifest summary showing the production entrypoints.
- Reviewer note confirming no production dependency on `app.py`.

### 2. Durable Persistence Gate

Required proof:

- Durable graph truth can be persisted and reloaded through repository abstractions.
- Startup can load persisted graph state.
- Persistence preserves required asset, relationship, and event fields.
- SQLite compatibility remains intact for local/test execution.

Targeted commands:

```bash
pytest tests/unit/test_repository_graph_persistence.py -q
pytest tests/unit/test_graph_lifecycle_persistence.py -q
pytest tests/unit/test_repository_graph_persistence_fields.py -q
pytest tests/unit/test_graph_lifecycle_persistence_fields.py -q
pytest tests/integration/test_hosted_graph_startup_readiness.py -q
```

Manual release attachment:

- Confirmation that `ASSET_GRAPH_DATABASE_URL` is configured for the target environment.
- Redacted provider/database boundary evidence proving the graph persistence store is durable.

Workflow evidence:

- `.github/workflows/release-evidence-verify.yml` (`Run Gate Tests (Durable Persistence)` step and `release-evidence`
  artifact).

### 3. Restart / Reload Gate

Required proof:

- Restart after persistence does not silently fall back to an unverified graph state.
- Startup evidence identifies persisted, cache, sample, or rebuild source.
- Clean restart/recovery composition is exercised with the real lifecycle and persistence seams.

Targeted commands:

```bash
pytest tests/unit/test_graph_lifecycle_persistence.py -q
pytest tests/integration/test_restart_recovery_clean_path.py -q
pytest tests/integration/test_distributed_hosting_failure_modes.py -q
```

Caveat:

- The exact strict stale-owner restart/recovery composition now has deterministic CI coverage; hosted restart/redeploy
  evidence remains a separate release artifact.

Manual release attachment:

- Restart/redeploy log or smoke output showing `graph.persistence_loaded == true` and
  `graph.startup_source == "persisted"` after persistence is written.

Workflow evidence:

- `.github/workflows/release-evidence-verify.yml` (`Run Gate Tests (Restart/Reload)` step and `release-evidence`
  artifact).

### 4. Promotion Gate

Required proof:

- Hosted readiness proves durable graph evidence, not only bounded health.
- Promotion includes an explicit durable graph-persistence smoke procedure.

Targeted commands:

```bash
python scripts/check_hosted_readiness.py <base_url> --require-persistence
curl -fsS "<base_url>/api/health/detailed"
curl -fsS "<base_url>/api/assets?per_page=1"
```

Workflow evidence:

- `.github/workflows/release-evidence-verify.yml` (`Check Hosted Readiness` step with `--json` and optional
  `--require-persistence`, plus gate summary output).
- `.github/workflows/hosted-readiness.yml` run for the target environment when configured.

Manual release attachment:

- Staging/prod smoke output with secrets redacted.
- Expected persisted graph counts or approved sentinel baseline evidence.
- See the [Hosted Readiness Evidence Guide](./operations/hosted-readiness-evidence-guide.md) for the canonical capture,
  classification, and redaction rules.
- For staging, attach the provider, boundary, Vercel mapping, and preview durability evidence required by the
  [Staging Deployment Operating Baseline](./staging-deployment-operating-baseline.md).

Blocking rule:

- Hosted promotion proof remains manual evidence. Do not mark this gate complete from repository tests alone.

### 5. API Contract Gate

Required proof:

- Density semantics are consistent across backend and frontend.
- Asset pagination reports `hasMore` correctly.
- Backend response aliases match frontend contract expectations.

Targeted commands:

```bash
pytest tests/unit/test_api_density_contract.py -q
pytest tests/unit/test_api_asset_pagination_values.py -q
pytest tests/integration/test_api_pagination_contract.py -q
pytest tests/unit/test_asset_page_response_alias.py -q
cd frontend && npm test -- api-contract-seams.test.ts
```

Rebuild job-list contract:

- `RebuildJobListResponse.count` is the number of jobs returned in the current page.
- `RebuildJobListResponse.total` is the number of jobs matching the active `status` filter before `limit` / `offset`.
- `RebuildJobListResponse.has_more` is true when another page exists after the current response.
- The endpoint keeps the default cap of 100 jobs and supports bounded `limit`, `offset`, and `status` query parameters.

Manual release attachment:

- CI run or local validation summary showing backend and frontend API contract checks executed for the release commit.

Workflow evidence:

- `.github/workflows/release-evidence-verify.yml` (`Run Gate Tests (API Contract)` step and `release-evidence`
  artifact).

### 6. Recovery / Rebuild Gate

Required proof:

- Distributed lock loss, stale-owner handling, and RecoveryGate decisions fail closed.
- Rebuild cancellation, lock-loss, and reset/block paths are tested.
- No stale owner can mutate rebuild state after restart or lock loss.

Targeted commands:

```bash
pytest tests/unit/test_distributed_lock_runtime.py -q
pytest tests/unit/test_recovery_gate.py -q
pytest tests/unit/test_recovery_gate_startup.py -q
pytest tests/integration/test_recovery_gate_integration.py -q
pytest tests/integration/test_lock_refresh_flow.py -q
```

Note:

- `tests/integration/test_distributed_hosting_failure_modes.py` is exercised in the Restart / Reload gate to avoid
  duplicate runtime and duplicate failure signaling across gates.

Workflow evidence:

- `.github/workflows/release-evidence-verify.yml` (`Run Gate Tests (Recovery/Rebuild)` step and `release-evidence`
  artifact).
- `.github/workflows/ci-gate-spec.yaml` coordination safety gate run, where enabled.

Manual release attachment:

- Operator note confirming no in-flight rebuild job, no unsafe active lock holder, and no suspected split-brain before
  promotion.

### 7. Security Gate

Required proof:

- Authentication success/failure and authorization denials emit bounded structured audit events.
- Destructive rebuild endpoints remain operator-protected.
- Dependency, code, container, and workflow scan jobs are reviewed.

Targeted commands:

```bash
pytest tests/unit/test_auth_router_audit_logging.py -q
pytest tests/unit/test_auth_security_events.py -q
pytest tests/integration/test_graph_admin_router.py -q
```

Workflow evidence:

- `.github/workflows/release-evidence-verify.yml` (`Run Gate Tests (Security)` step and `release-evidence`
  artifact).
- Relevant GitHub security workflows, including CodeQL, Bandit, Bearer, Semgrep, Snyk, Trivy, dependency review, and
  workflow scanners where configured for the release branch.

Manual release attachment:

- Scanner summary with non-blocking failures documented by reason, owner, and follow-up issue.
- Any CI/security exception request and explicit maintainer approval, per [Governance Policy](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/GOVERNANCE.md).

### 8. Governance Gate

Required proof:

- Current operational authority, release checklist, and governance rules are documented.
- Exception handling and operator authority are explicit.
- Release-bound PRs follow scope guardrails.

Evidence sources:

- [State Machine and Operating Authority](./governance/state-machine-and-operating-authority.md)
- [Governance Policy](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/docs/GOVERNANCE.md)
- [Enterprise Release Checklist](./release-checklist.md)
- [Enterprise Deployment Operating Model](./enterprise-deployment-operating-model.md)
- [Automation Scope Policy](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/.github/AUTOMATION_SCOPE_POLICY.md)

Manual release attachment:

- Named deploy operator, promotion approver, rollback owner, restore operator, and persistence-verification owner.
- Any exception request with affected gate, risk, expiry/follow-up, and maintainer approval.

### 9. Disaster Recovery Gate

Required proof:

- Backup/restore procedure exists.
- RPO/RTO are defined.
- Rollback is distinguished from data restore.
- Restore has been rehearsed at least once before final enterprise release sign-off.

Evidence sources:

- [Backup, Restore, and DR Runbook](./runbooks/backup-restore-dr.md)
- [ADR 0005: Backup, Restore, and Disaster Recovery Strategy](./adr/0005-backup-restore-dr-strategy.md)
- [Enterprise Deployment Operating Model](./enterprise-deployment-operating-model.md#disaster-recovery)

Manual release attachment:

- Restore rehearsal log.
- Selected restore point.
- Effective database-boundary topology: Auth DB, Coordination DB, Asset Graph DB.
- Scratch restore verification results.
- Post-restore hosted readiness smoke output.
- RPO/RTO observations and decision recorded using the
  [restore rehearsal evidence record](./runbooks/backup-restore-dr.md#restore-rehearsal-evidence-record).

Blocking rule:

- DR restore rehearsal remains manual evidence. Do not mark this gate complete until an actual rehearsal artefact is
  attached.

## Hardening backlog (P0–P3)

Stable IDs for boundary hardening follow-ups. Status legend matches this pack. An item may move to
`Satisfied - automated` only when it is enforced in `release-evidence-verify.yml` (Assert path),
`staging-promotion.yml`, `production-promotion.yml`, merge-required CI, or `ci-gate-spec.yaml`. Manual
items require the machine-checkable evidence markers listed under
[Hardening evidence markers](#hardening-evidence-markers).

Current hardening status is tracked in the [enterprise readiness index](./enterprise-readiness-index.md).

| ID      | Priority | Work                                                                                                                 | Mapped gate                        | Automation                                       | Status                                                             |
| ------- | -------- | -------------------------------------------------------------------------------------------------------------------- | ---------------------------------- | ------------------------------------------------ | ------------------------------------------------------------------ |
| H-P0-01 | P0       | Align DR docs with code table placement: `rebuild_jobs` on Asset Graph (domain); `distributed_locks` on coordination | Disaster Recovery / Governance     | Docs + staging verifier topology marker          | Satisfied - documented                                             |
| H-P0-02 | P0       | Table-scoped post-restore cleanup (locks where locks live; jobs where jobs live) + `running=0` on job boundary       | Disaster Recovery                  | Docs + restore template + verifier markers       | Satisfied - documented                                             |
| H-P0-03 | P0       | RC path forces strict hosted readiness (`hardening_tier=P0` → fail on SKIPPED)                                       | Promotion                          | `release-evidence-verify.yml`                    | Satisfied - automated                                              |
| H-P0-04 | P0       | Wire `scripts/check_database_authorization.py` into release-evidence + staging-promotion (redacted pass/fail)        | Security (ADR 0007)                | Dispatch workflows + verifier `db_authz:` marker | Satisfied - manual evidence (`db_authz: PASS` + `run-30002002715`) |
| H-P0-05 | P0       | Refresh ADR 0002 / `.env.example` to runtime truth (Postgres supported; recommended SQLite URL forms)                | Architecture / Durable Persistence | Docs                                             | Satisfied - documented                                             |
| H-P0-06 | P0       | Fresh RC companion record for current `main` SHA (do not reuse RC1 as CURRENT)                                       | All manual gates                   | Issue template + evidence-records                | Satisfied - manual evidence required                               |
| H-P1-01 | P1       | `--assets-smoke` on hosted readiness when persistence required                                                       | Promotion                          | Script + workflows                               | Satisfied - automated                                              |
| H-P1-02 | P1       | Production promotion twin of `staging-promotion.yml`                                                                 | Promotion                          | `production-promotion.yml`                       | Satisfied - automated                                              |
| H-P1-03 | P1       | Post-rollback / post-restore mandatory re-smoke artifact                                                             | DR / Promotion                     | `post-recovery-readiness.yml`                    | Satisfied - automated                                              |
| H-P1-04 | P1       | Reconcile required check names (policy ↔ Mergify ↔ branch protection)                                                | Governance / CI                    | Docs + Mergify + `main` branch protection        | Satisfied - automated                                              |
| H-P1-05 | P1       | Docker/Compose: Gradio non-prod in CI; production images smoke with persistence                                      | Architecture                       | CI + compose                                     | Satisfied - automated                                              |
| H-P1-06 | P1       | RC / restore / drill templates require hardening ID checkboxes                                                       | All manual                         | Templates + verifier                             | Satisfied - automated                                              |
| H-P2-01 | P2       | Active executor from heartbeat+lock (stop always-false local bool)                                                   | Recovery                           | Code + ci-gate-spec / pytest                     | Satisfied - automated                                              |
| H-P2-02 | P2       | Fencing token checked on graph/job writes                                                                            | Recovery                           | Code + tests                                     | Satisfied - automated                                              |
| H-P2-03 | P2       | Partial unique index: ≤1 `RUNNING` rebuild job (Postgres)                                                            | Durable Persistence                | Migration + integration test                     | Satisfied - automated                                              |
| H-P2-04 | P2       | Unify startup vs periodic auto-recovery for stale-only orphans under lock                                            | Recovery / Restart                 | Code + restart tests                             | Satisfied - automated                                              |
| H-P2-05 | P2       | Cross-boundary restore skew check (Graph vs Coordination)                                                            | Disaster Recovery                  | Script / readiness extension                     | Satisfied - automated                                              |
| H-P3-01 | P3       | Lock down or ACL metrics/SLO/OpenAPI in production                                                                   | Security                           | Settings + tests                                 | Satisfied - automated                                              |
| H-P3-02 | P3       | Global rate limits + proxy-aware IP + shared store                                                                   | Security                           | Code + tests                                     | Satisfied - automated                                              |
| H-P3-03 | P3       | Rebuild RBAC; stop silent admin upsert every boot                                                                    | Security / Governance              | Auth + audit tests                               | Satisfied - automated                                              |
| H-P3-04 | P3       | Slim Vercel API deps; connection pooling                                                                             | Durable Persistence                | Deploy config + ADR Phase 4                      | Satisfied - automated                                              |
| H-P3-05 | P3       | SoD + evidence expiry enforcement on RC packets                                                                      | Governance                         | Template + verifier                              | Satisfied - automated                                              |

### Hardening evidence markers

Staging promotion evidence files must include these markers (case-insensitive) for the P0 foundation:

```text
hardening_ids: H-P0-01, H-P0-02, H-P0-03, H-P0-04, H-P0-06
topology: jobs=asset_graph; locks=coordination
db_authz: PASS|<opaque-workflow-run-or-artifact-id>
```

`db_authz` **requires** `PASS|<opaque-ref>` (bare `PASS` is rejected). The opaque ref must match an
allowed run/artifact shape: `run-<digits>`, `artifact-<digits>`, `<prefix>-run-<digits>`, or a numeric
workflow run ID (at least 6 digits). Placeholders such as `TBD`, `TODO`, or angle-bracket templates are
rejected. Staging and production promotion fail closed when any required boundary secret is missing
(asset-graph, auth/app or postgres fallback, and coordination) so H-P0-04 cannot pass on a partial
URL set or a copied template alone. On the release-evidence Assert path, `hardening_tier=P0`
(default) also fails closed when database authorization is skipped or failed, and the authz step
applies the same per-boundary prechecks before the checker runs; use `hardening_tier=none` only for
soft rehearsal. Do not embed connection strings, role inventories, or topology details from the
authorization checker.

**H-P0-04 Satisfied (staging):** public marker `db_authz: PASS|run-30002002715` is recorded in
[`docs/evidence-records/hp004-db-authz-pass-29991d03.md`](./evidence-records/hp004-db-authz-pass-29991d03.md)
(tracker [#1525](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/1525), PRs #1528 / this
closure). Restricted exit criteria, fixed-search-path review, credential/rollback review, and named operator
sign-off are complete for staging per the
[database authorization closure runbook](./runbooks/database-authorization-closure.md)
(ADR 0007 / FPC-2026-07-21-01). Production promotion still requires its own SHA-bound
`db_authz: PASS|<opaque-ref>` when that artefact is cut.

Release-evidence dispatch: set `hardening_tier=P0` (default) so hosted readiness cannot SKIP under the Assert path, or
select cumulative `P1`, `P2`, or `P3` (wired in PR #2010) to enforce the corresponding hardening gate suites in
`.github/workflows/release-evidence-verify.yml`. Use `hardening_tier=none` only for soft rehearsal runs that must not be
treated as RC proof.

## Release-Controller Trust Boundary (NEW-001)

Release verification and recovery workflows separate **untrusted candidate qualification** from **privileged hosted
verification** across independent runners and jobs so that candidate-controlled code, dependencies, caches, or
executable artifacts never execute with Environment or repository secrets.

### Affected surfaces

- **`.github/workflows/release-evidence-verify.yml`**: splits verification into three independent jobs:
  1. `validate-controller` (secret-free preflight): requires dispatch from `refs/heads/main`, a full 40-character hex
     `release_sha`, and ancestry against the pinned controller commit (`github.sha`), pinning `controller_sha` and
     `effective_strict` even if `main` advances after dispatch.
  2. `qualify-candidate` (secret-free runner): checks out `candidate_sha`, installs candidate Python/Node dependencies,
     runs candidate unit/integration/hardening-tier tests with zero secrets, and emits pure data artifacts plus a
     preliminary `candidate-qualification.json` manifest (`strict_approval_eligible: false` always) and its canonical
     `qualification_digest`.
  3. `hosted-verify` (privileged runner): starts only when `!cancelled()` and `validate-controller` succeeded; checks
     out ONLY the pinned `controller_sha`, installs only the minimal binary-only `psycopg2-binary` driver, verifies
     `candidate-qualification.json` and every file digest as untrusted data via `scripts/release_controller_guard.py`,
     and gates `Check Hosted Readiness` (requiring HTTPS and recording rejected target origins as `status: "failed"`)
     and `Check Database Authorization` strictly on `steps.verify_candidate_manifest.outcome == 'success'`. After
     `Assert All Gates Passed`, `build-hosted-bundle` computes `hosted_bundle_digest` over the exact verified evidence
     inventory (including all verified `candidate-evidence/results-*.xml` files) and fails closed on missing, extra, or
     symlinked files.
- **`.github/workflows/post-recovery-readiness.yml`**: requires `refs/heads/main` and an exact-SHA controller checkout
  for **both** `staging` and `production`, forbids caller-supplied `base_url` from overriding protected Environment
  secrets, derives `qualifying_hosted_evidence` strictly from both `readiness` and `assert_persistence` succeeding
  (failed runs emit `hosted_recovery_failed_diagnostic` with `qualifying_hosted_evidence: false`), and routes scratch
  rehearsals to an independent secret-free `scratch-recovery-rehearsal` job that emits a non-qualifying
  `<context>-scratch-rehearsal` artifact.
- **`.github/workflows/hosted-readiness.yml`**: separates unprivileged arbitrary-target smoke checks
  (`smoke-unprivileged`, zero secrets) from trusted hosted verification (`validate-trusted-controller` ->
  `hosted-readiness`, requiring `refs/heads/main`, exact-SHA controller checkout, step-scoped secret access, and
  failing closed when `secrets.HOSTED_READINESS_BASE_URL` is unset).
- **`.github/workflows/relationship-assertion-staging-proof.yml`**: gates `staging-manual-gate` behind a secret-free
  `validate-controller` job requiring `refs/heads/main` and exact-SHA `deployed_sha` lineage, checks out the immutable
  pinned `controller_sha` instead of floating `main`, authenticates `seed_run_id` provenance against the approved
  workflow path/conclusion/branch/controller-SHA lineage before downloading artifacts, and requires non-empty string
  revision evidence while preserving GRAC proof semantics.
- **`.github/workflows/staging-promotion.yml` & `.github/workflows/production-promotion.yml`**: enforce the full
  producer-to-consumer contract on both promotion consumers. Dispatch inputs (`candidate_sha`,
  `qualifying_controller_sha`, `evidence_record_sha`, `hosted_bundle_digest`, `evidence_run_id`) are treated as
  assertions to verify, not proof of approval. Preflight (`validate-candidate` / `require-main`) distinguishes the
  qualifying controller (`qualifying_controller_sha`) from the subsequent promotion controller (`GITHUB_SHA`), verifies
  ancestry of all three SHAs against `HEAD` and `candidate_sha` against `evidence_record_sha`, and verifies the exact
  `evidence_file` bytes at its pinned Git revision (`git show "${EVIDENCE_RECORD_SHA}:${EVIDENCE_FILE}"`) without
  requiring a self-referential SHA inside the file. Privileged `promotion-gate` passes all seven mandatory controller
  expectations (`--expected-commit`, `--expected-controller-sha`, `--expected-hosted-bundle-digest`,
  `--expected-environment`, `--expected-base-url`, `--expected-repository`, `--expected-run-id`) plus
  `--expected-evidence-record-sha` (rejecting conflicting declared markers without requiring self-referential embedding)
  with `--require-target-identity` to `scripts/verify_staging_promotion.py`.

### Required evidence records, digests, and provenance

The trust boundary separates three distinct evidence records; their digests are **not interchangeable**:

1. **Candidate qualification manifest (`candidate-qualification.json`)** — emitted by `qualify-candidate` (secret-free
   candidate runner; preliminary untrusted data only):
   - **Mandatory fields:** `manifest_version`, `evidence_class` (`preliminary_candidate_qualification` or
     `failed_candidate_diagnostic`), `candidate_provenance` (`candidate_runner_preliminary_untrusted`),
     `candidate_sha`, `controller_sha`, `repository`, `qualifying_run_id`, `hardening_tier`, `strict_rc_gate`,
     `effective_strict`, `candidate_gates_passed`, `strict_approval_eligible` (always `false`), `gate_outcomes` (all
     mandatory candidate gates `persistence`, `restart`, `recovery`, `api`, `security`, plus `docs` and
     `hardening_tier`), `file_digests`, and `manifest_digest`.
   - **Digest algorithm (`candidate_qualification_digest` / `manifest_digest`):** `sha256:<64-hex>` computed over
     canonicalized manifest JSON (`sort_keys=True, separators=(",", ":")`) **excluding** the `manifest_digest` key
     itself (not raw file bytes).
   - **File coverage (`file_digests`):** `docs-readiness.json`, `hardening-tier-output.json`, and all emitted
     `results-*.xml` JUnit files.

2. **Hosted release-evidence manifest (`release-evidence-manifest.json`)** — emitted by `hosted-verify` (privileged
   controller runner) after `Assert All Gates Passed` completes on **every** run (including failed diagnostic runs,
   which record `evidence_class: "failed_diagnostic_evidence"` and `all_gates_passed: false` so diagnostics are
   preserved):
   - **Mandatory fields:** `evidence_version`, `evidence_class` (`hosted_verification_pending_external_gate`,
     `failed_diagnostic_evidence`, or `soft_rehearsal_non_qualifying`), `candidate_sha`, `controller_sha`,
     `repository`, `qualifying_run_id`, `target_environment`, `candidate_qualification_digest`,
     `hosted_bundle_digest`, `hosted_bundle_files`, `bundle_complete`, `inventory_errors`, `hardening_tier`,
     `all_gates_passed`, `strict_approval_eligible`, `candidate_gate_provenance`, and `hosted_provenance_status`.
   - **Digest algorithm (`hosted_bundle_digest`):** `sha256:<64-hex>` computed over the canonicalized
     `hosted_bundle_files` JSON map (`sort_keys=True, separators=(",", ":")`), where each entry maps a relative path to
     its file-content SHA-256 digest.
   - **File coverage (`hosted_bundle_files`):** `readiness-output.json`, `db-authz-output.json`,
     `candidate-evidence/candidate-qualification.json`, `candidate-evidence/docs-readiness.json`,
     `candidate-evidence/hardening-tier-output.json`, and every verified `candidate-evidence/results-*.xml` file in
     sorted order. Missing, extra, or symlinked files set `bundle_complete: false` and `all_gates_passed: false`.
   - **Eligibility semantics:** Because `qualify-candidate` shares a writable runner with candidate code and live
     GitHub Actions OIDC/artifact provenance is not yet verified locally, `release-evidence-verify.yml` marks
     `strict_approval_eligible: false` (`hosted_provenance_status: non_qualifying_pending_independent_qualification_and_live_github_provenance`)
     until an independent external qualification gate is established.

3. **Promotion evidence record (committed Markdown RC packet)** — verified by `staging-promotion.yml` and
   `production-promotion.yml` via `scripts/verify_staging_promotion.py --require-target-identity`:
   - **Mandatory markers:** `evidence_version` (supported version), `target_commit_sha`, `controller_commit_sha`,
     `hosted_bundle_digest` (enter the verified `hosted_bundle_digest` from `release-evidence-manifest.json`, **not**
     `candidate_qualification_digest` and **not** a legacy `artifact_digest` alias), `target_environment`,
     `target_base_url` (canonical HTTPS origin matching the protected Environment secret), `qualifying_run_url`,
     `strict_approval_eligible: true`, `all_gates_passed: true`, and persistence proof JSON containing `commit_sha`,
     `controller_sha`, `hosted_bundle_digest`, `environment`, and `base_url`.
   - **Git revision binding (`evidence_record_sha`):** Enforced by pinned Git byte comparison
     (`git show "${EVIDENCE_RECORD_SHA}:${EVIDENCE_FILE}"`) rather than requiring a self-referential
     `evidence_record_sha` field inside the Markdown packet; if an `evidence_record_sha` marker is declared inside the
     packet and conflicts with the dispatched `evidence_record_sha`, verification fails closed.

> **Outstanding release qualification gate (not closed by local hashing):** Marking candidate and hosted manifests
> non-qualifying contains the risk of premature approval, but does **not** establish independent qualification proof.
> Matching `hosted_bundle_digest` in a promotion packet against the dispatched input is **not** independent
> verification of the actual hosted bundle bytes. Independent external candidate qualification (outside the
> candidate-controlled runner), live hosted bundle byte/OIDC provenance verification, GitHub Environment branch
> restrictions, and authenticated reviewer approvals remain **open release qualification gates**; promotion remains
> blocked (**HOLD**) until those gates are satisfied live.

### Fail-closed conditions

Verification and promotion fail closed whenever any of the following occurs:

- Dispatch ref is not `refs/heads/main`, or a branch, tag, abbreviated SHA, or non-ancestor commit is supplied.
- Any required identity field (`candidate_sha`, `controller_sha`, `repository`, `target_environment`, `target_base_url`,
  `qualifying_run_id`, `hosted_bundle_digest`, `evidence_version`) is missing, duplicated, malformed, contradictory,
  aliased via legacy `artifact_digest`, or mismatched; or a declared `evidence_record_sha` conflicts with the pinned
  Git commit SHA.
- A symlink, path traversal, duplicate JSON key (including in eligibility JSON blocks), extra/missing bundle file, or
  unsupported evidence version is detected.
- Caller-supplied `base_url` differs from the protected HTTPS Environment `HOSTED_READINESS_BASE_URL` secret (or the
  protected secret is unset during a trusted `hosted-readiness.yml` or strict verification run).
- In strict runs (`hardening_tier` in `P0..P3` or `strict_rc_gate=true`), candidate evidence reports `PASS` while
  hosted readiness, database authorization (including any missing DB boundary), or mandatory cumulative P0–P3 gates
  fail, skip, or are missing. (Soft rehearsals with `hardening_tier=none` intentionally permit skipped hosted/DB gates
  for diagnostic rehearsal only, emit `strict_approval_eligible: false`, and cannot satisfy strict promotion gates.)
- Scratch recovery rehearsals (`scratch_rehearsal=true` in `post-recovery-readiness.yml`) emit
  `qualifying_hosted_evidence: false` and cannot satisfy hosted recovery qualification or promotion gates.

## Release Evidence Attachment Checklist

Open one release-candidate evidence issue per release candidate using the
[Release candidate evidence capture template](https://github.com/DashFin-FarDb/financial-asset-relationship-db/blob/main/.github/ISSUE_TEMPLATE/release_candidate_evidence.md). The issue is
the operational record for hosted evidence, scanner review, operator sign-off, and DR rehearsal proof. For capture and
classification details, operators should use the [Hosted Readiness Evidence Guide](./operations/hosted-readiness-evidence-guide.md).

Before enterprise release sign-off, attach or link:

- CI run for the release commit.
- Hosted readiness run with `--require-persistence`.
- `/api/health/detailed` output with secrets redacted.
- `/api/assets?per_page=1` smoke output or approved sentinel evidence.
- Security scanner summary and approved exception records, if any.
- Operator sign-off for deploy, promotion, rollback, restore, and persistence verification.
- DR restore rehearsal log and post-restore smoke evidence.
- Live RC evidence record that collates the attached artifacts and the current gate state.
