# Delivery baseline for #2095

B01 records the 12 December 2026 observation. Resolve paths against the revision in their row.
Every capability row covers repository evidence only. Deployment is unverified for every row.
Under the [claims policy](../strategy/claims-and-truth-policy.md), Implemented means CURRENT
at the cited source revision. Observed means a provider or reviewer reported the result.
Neither status qualifies a release. Recheck heads and protections before integration.

## Revision index

| Ref   | Commit                                     | Status and scope                                                                                                                                             |
| ----- | ------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| main  | `1d94e7ef80f2ea889318da0ff71fb1a7f3c6b45d` | Implemented. #2099 landed the workspace and demonstration after #2100 at `f6b96d59177397d05b8328c0d420340e657616ae`. Use the merged workspace for follow-up. |
| #2096 | `104d643bc5d68f984f34f4ccea28dbd7c4ebfd2f` | Open, three behind and four ahead of main. Verify graph unavailability and timeout before relying on readiness labels.                                       |
| #2097 | `4e49029fe08e761c5c3f26e88f7bf0efc3942d4d` | Draft, three behind and 45 ahead. Includes evaluation, extraction and optional replay. Keep proposed outcomes separate from blind expectations.              |
| #2098 | Review issue                               | Open at observation. Independent assessment of #2097 is pending. Keep the draft and fixtures unfrozen.                                                       |
| #2094 | `d6e025128fdb75cc758885350f8723bfce24c24c` | Open dependency update. Keep separate from product work.                                                                                                     |

At main, [ADRs 0001–0016](../adr/) cover production and hosting (0001–0006), database
authority and governance (0007–0011), regions (0012), adapters, Airlock and overlay
(0013–0015), and the [public integration contract](../adr/0016-grac-public-integration-contract.md).
Reuse `src/grac_contract/agc.py` and `packages/fardb-grac-contract/pyproject.toml` from #2093.
A readiness summary does not attest an individual assertion. Keep private verifier internals out
of public CI. The [continuity ledger](../strategy/fardb-project-continuity.md) retains decision history.

## Ownership and evidence

#2095 tracks delivery. The issue has no assignee. The roles below indicate responsibility,
not accepted assignments. DAS-110 through DAS-116 were unassigned in the tracker.
DAS-117 and DAS-118 have a programme owner. A separate reviewer must record the DAS-118 decision.
Paths are relative to the repository root at main unless a PR is specified.

| Work    | Responsible role                  | Source and focused checks                                                                                                                                                        | Remaining evidence                                                                          |
| ------- | --------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| DAS-110 | Regulatory interpretation         | Draft #2097 `src/regulatory_audit/r1_routing.py` and `tests/unit/test_r1_routing.py`                                                                                             | Missing ratified catalogue, version dates and exclusions.                                   |
| DAS-111 | Contract and verifier maintainers | Implemented `src/onboarding/agc_boundary.py`, `tests/unit/test_grac_contract_public_api.py` and `tests/unit/onboarding/test_onboarding_core.py`                                  | Missing assertion-specific capability evidence and independent replay.                      |
| DAS-112 | Audit engineering                 | Draft #2097 `src/regulatory_audit/r1_extraction.py`, `tests/unit/test_r1_article_26_evidence.py` and `tests/unit/test_r1_agc_artifact.py`                                        | Require baseline acceptance and rejection for the intended mutation. A skip proves nothing. |
| DAS-113 | Graph and evidence maintainers    | Implemented `src/ingestion/outbox_emitter.py`, `tests/integration/test_grac_ingestion_end_to_end.py` and `tests/unit/api/test_tenant_isolation_ingestion_assertions.py`          | Missing independently replayable dossier and revision history qualification.                |
| DAS-114 | Client UI                         | Implemented `frontend/app/workspace/page.tsx`, `frontend/__tests__/app/workspace/page.test.tsx` and `frontend/e2e/r1-ui-walkthrough.spec.ts`                                     | Demonstration only. Show separate outcomes when just one notice passes.                     |
| DAS-115 | Maintainer UI                     | Implemented `frontend/__tests__/app/maintainer/page.test.tsx`. Open #2096 `frontend/app/components/OnboardingHub.tsx` and `frontend/__tests__/components/OnboardingHub.test.tsx` | Missing qualification of live verifier health and role isolation.                           |
| DAS-116 | Independent acceptance            | Draft #2097 `tests/unit/test_r1_product_assertions.py`                                                                                                                           | Missing blind key, error accounting and clean-machine repeat.                               |
| DAS-117 | Product owner                     | Implemented `frontend/e2e/r1-ui-walkthrough.spec.ts` exercises navigation                                                                                                        | Missing observed user completion, misunderstandings and time to reproduce.                  |
| DAS-118 | Non-author reviewer under #2098   | Draft #2097 `docs/governance/regulatory-audit-independent-review.md` and `tests/unit/test_r1_provider_logging.py`                                                                | Record P01–P09 before reading proposed answers. Author review cannot freeze S01–S08.        |

## Integration and rollback

GitHub listed main and agent/grac-v1-publication-atomic as protected. Main requires signed commits.
Its required checks for non-admins are Test Python 3.10, Test Python 3.11, Test Python 3.12,
Security checks and build-and-smoke-test. At the pinned main, GitHub reported billing locks on
the three Python jobs and smoke test. Security checks skipped. DeepSource coverage timed out.
Track actual execution and reporting under #1923. A merge exception supplies no release evidence.

Keep #2106 ordering for maintenance. Reconcile successors against updated main. For this index,
verify each path with `git cat-file -e <commit>:<path>` and compare draft divergence with
`git rev-list --left-right --count <main>...<head>`. Correct stale evidence with a dated update
or revert the documentation change. No runtime, schema or deployment change is required.
