# PostgreSQL 18 Deterministic Scale Validation Baseline — 2026-11-27

**Evidence ID:** `FARDB-SCALE-PG18-2026-11-27-01`
**Gate:** Enterprise readiness item 12 — production-scale validation (Issue #1918)
**Classification:** Advisory deterministic PostgreSQL 18 regression baseline (not an SLO; not added to normal CI)
**Exact Repository Commit SHA:** `4f59a28ed` (`main`)
**Captured (UTC):** `2026-11-27T04:25:00Z`
**Operator:** `mohavro`

## 1. Agreed Deterministic Dataset & Advisory Performance Budget

Per [Operational Drill and Scale-Validation Pack](../testing/operational-drill-and-scale-validation-pack.md#scale-validation-guidance),
this record establishes the deterministic PostgreSQL scale dataset and advisory regression budget outside normal CI:

- **Deterministic generator:** `tests.helpers.graph_scale_factory.build_scale_graph(asset_count=10_000, relationship_count=50_000, prefix="SCALE10K")`
- **Graph size:** `10,000` assets / `50,000` directed relationships (10x the repository's `1,000 / 5,000` upper-representative CI fixture)
- **Target database schema:** Full committed `combined` Supabase PostgreSQL ledger (`supabase/ledger-profiles.json`, including `20261127030000_enforce_single_running_rebuild_job.sql`)
- **Advisory Regression Budget (non-SLO, manual/scheduled runs only):**
  - Graph construction: `<= 5.0 s`
  - PostgreSQL snapshot persistence (`AssetGraphRepository.save_graph`): `<= 60.0 s`
  - PostgreSQL persistence load (`AssetGraphRepository.load_graph`): `<= 10.0 s`
  - Distributed lock refresh (`25` consecutive cycles): `25 / 25` succeeded, max latency `<= 250 ms`
  - Peak Python allocation (`tracemalloc`): `<= 512 MiB`
  - Process RSS (`ru_maxrss`): `<= 1,024 MiB`

## 2. Environment & Target

- **Environment:** Linux x86_64, Python 3.14.4, disposable isolated local `PostgreSQL 18.6 (Ubuntu 18.6-0ubuntu0.26.04.1)` loopback cluster (torn down immediately after capture; zero production mutation).
- **Result classification:** **Advisory — Passed** (all measurements well within the agreed advisory regression budget).

## 3. Observed Measurements

| Measurement                                       |                   Observed Result | Advisory Budget | Status        |
| ------------------------------------------------- | --------------------------------: | --------------: | ------------- |
| Graph construction (`SCALE10K`, 10k / 50k)        |                         `0.607 s` |      `<= 5.0 s` | Within budget |
| PostgreSQL 18 snapshot persistence (`save_graph`) |                        `21.881 s` |     `<= 60.0 s` | Within budget |
| PostgreSQL 18 persistence load (`load_graph`)     |                         `1.614 s` |     `<= 10.0 s` | Within budget |
| Loaded assets / directed relationships            |                 `10,000 / 50,000` |     Exact match | Exact match   |
| Distributed lock refreshes (`graph_rebuild`)      |               `25 / 25` succeeded |       `25 / 25` | Passed        |
| Lock refresh median / max latency                 |           `3.986 ms` / `6.924 ms` |     `<= 250 ms` | Within budget |
| PostgreSQL database size (`pg_database_size`)     |   `22,288,063 bytes` (`21.3 MiB`) |               — | Recorded      |
| Peak traced Python allocation (`tracemalloc`)     | `176,657,936 bytes` (`168.5 MiB`) |    `<= 512 MiB` | Within budget |
| Process max RSS (`ru_maxrss`)                     |       `439,964 KiB` (`429.7 MiB`) |  `<= 1,024 MiB` | Within budget |

## 4. Non-Negotiable Boundary & Limits

- Not added to normal PR CI.
- Timing figures are advisory regression baselines on disposable local PostgreSQL 18, not production hardware SLOs.
- Supersedes the un-bound SHA limitation from [`production-scale-local-baseline-2026-11-19.md`](production-scale-local-baseline-2026-11-19.md) by providing an exact-SHA (`4f59a28ed`) PostgreSQL 18 asset-graph + distributed-lock persistence baseline.

## 5. Retained evidence and commercial target profile

The original record at commit `2257993c700c80304c5a7d599e1e3b8076d94a9f` is sealed by
[`scale-baseline-2026-11-27.manifest.json`](scale-baseline-2026-11-27.manifest.json).
The manifest hashes the exact original document bytes, obtainable with `git show
<source_commit>:<path>`. This locks the retained report without rewriting its
measurements. Its measured code revision resolves to
`4f59a28edec200b9bb1e41ac4d8984571791915d`. A document digest establishes integrity
of the retained report; it does not manufacture a contemporaneous raw-run signature.
No rerun is needed to preserve these valid results.

### Proposed institutional SLA v1 (owner-approved targets, 2026-12-01)

| Term                                              | Target / calculation                                                                       |
| ------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| Availability                                      | At least 99.9% of eligible minutes in a UTC calendar month                                 |
| Calculation                                       | `(eligible_minutes - downtime_minutes) / eligible_minutes * 100`                           |
| Standard traversal and relationship-index latency | p95 < 250 ms and p99 < 500 ms, excluding 4xx and over-quota requests                       |
| Rate entitlement                                  | 50 requests/second per enrolled institutional tenant by default; explicit tenant overrides |
| Monthly availability [99.0%, 99.9%)               | 10% monthly fee credit                                                                     |
| Monthly availability [95.0%, 99.0%)               | 25% monthly fee credit                                                                     |
| Monthly availability < 95.0%                      | 50% monthly fee credit; proposed client termination right                                  |
| Monthly availability >= 99.9%                     | No availability credit                                                                     |

Excluded minutes require recorded scheduled maintenance with at least 48 hours
advance notice or an approved force-majeure event (including a provider regional
outage). Excluded minutes leave both numerator and denominator. Client 4xx and
over-quota 429 responses are excluded request observations, not proof of service
downtime. Coverage gaps remain unknown; zero observations never mean 100% uptime.
Use independent read and write probes to measure availability, rather than the
ratio of successful HTTP requests. Classify a minute with either observation missing as unknown.
When both observations exist, a failure of either probe counts as downtime.

During a month, report month-to-date results as provisional. Settlement requires
a closed month with complete coverage and at least one eligible minute. A window with zero eligible minutes
has undefined availability and cannot generate a credit. Latency breaches produce
alerts; the approved credit tiers apply to availability only. Credits are capped
at 50%, not added together, and are informational until a commercial agreement
adopts this profile. These targets do not change the advisory classification or
measured hardware scope of the retained PG18 baseline.

The Prometheus rules join monthly gauges on the identity labels `tenant`, `month`, and
`deployment`; additional exporter labels do not change that identity. A complete report
means coverage is complete through its observation cutoff, including month-to-date
reports. It does not mean the month is closed or credits can be settled. Latency alerts
therefore operate during a month when observed coverage is complete.
The enrollment inventory supplies an independent expected-report gauge for each active window.
Alert evaluation requires deployment of both the inventory and the report producer. Loki
can carry private operational evidence but is not an independent settlement
calculator; it must use the same report/window when routing an SLA notification.

The independent enrollment source also publishes
`fardb_sla_inventory_expected_reports{deployment}`: the number of enrolled report
windows expected for that deployment, including an explicit zero when none are
enrolled. Its absence raises `SLAInventoryUnavailable`; disagreement with the
number of `fardb_sla_report_expected == 1` series raises `SLAInventoryIncomplete`.
These detect a missing inventory or missing expected-window series rather than
silently interpreting them as no SLA obligations. Monitor the enrollment source's
scrape health per deployment as well; global absence alone cannot identify a
single missing deployment when other inventory sources remain available.
