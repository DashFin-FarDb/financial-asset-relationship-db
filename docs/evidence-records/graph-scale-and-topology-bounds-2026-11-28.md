# Graph Scale, Topology Bounds & Operating Envelope

**Evidence ID:** `FARDB-SCALE-TOPOLOGY-2026-12-02-01`
**Date:** 2026-12-02 (updated from 2026-11-28 capture)
**Exact Base Commit SHA:** `a65470e81` (`main`) + PR `#2023` (`max_sector_peers` bounded sector-peer mode)
**Captured (UTC):** `2026-12-02T15:43:29Z`
**Classification:** Advisory deterministic operating bounds and topology complexity reference (isolated local SQLite + FastAPI `TestClient` + PostgreSQL 18.6 cross-reference; not a production hardware SLO)
**Dataset & Harness Provenance:**

- Deterministic `5,578`-equity universe reproducing the 11-sector US market distribution (`Financial: 1,098`, `Healthcare: 1,054`, `Technology: 800` incl. `AAPL`, `Industrials: 715`, `Consumer Cyclical: 520`, `Basic Materials: 298`, `Communication Services: 252`, `Energy: 252`, `Real Estate: 244`, `Consumer Defensive: 240`, `Utilities: 105`).
- Evaluated via `AssetRelationshipGraph.build_relationships()`, `AssetGraphRepository.save_graph()` / `load_graph()` on file-backed SQLite, and `fastapi.testclient.TestClient(api.main.app)` (`1` warm-up + `10` sequential requests per route).

## 1. Graph Minimums, Maximums & Topology Formulas

Let $N$ be total assets, $S$ be meaningful sectors (`sector != "Unknown"`), $n_s$ be assets in sector $s$, $B$ be bonds with a valid stored `issuer_id`, and $K$ be `max_sector_peers`.

| Dimension                           | Minimum                                                       | Unbounded Default (`max_sector_peers=None`)                        | Bounded Sector-Hub (`max_sector_peers=K`)                                                   | Notes                                                                                                                                                                                 |
| ----------------------------------- | ------------------------------------------------------------- | ------------------------------------------------------------------ | ------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Nodes ($N$)**                     | `0` (empty graph returns 1 placeholder node in 3D layout)     | Practically bounded to **$\le 500$ assets** per dense sector       | Tested up to **$5,578$ equities** (and **$10,000$–$50,000$** synthetic nodes)               | `AssetRelationshipGraph` accepts any finite non-negative count                                                                                                                        |
| **`same_sector` directed edges**    | `0` (when $n_s \le 1$ or `sector == "Unknown"`)               | $\sum_{s} n_s(n_s - 1)$ — **$O(N^2)$ clique**                      | $\sum_{s} n_s \cdot \min\!\big(K, \max(0, n_s - 1)\big) \le N \cdot K$ — **$O(N \cdot K)$** | Across the 11-sector `5,578`-equity distribution: **4,076,540** unbounded vs **55,780** at $K=10$ (**73× reduction**)                                                                 |
| **`corporate_link` directed edges** | `0`                                                           | $\le B$ (`1` per bond with valid stored `issuer_id`)               | $\le B$ ($O(N)$ pass)                                                                       | Unidirectional `bond -> issuer`                                                                                                                                                       |
| **Relationship strength**           | `-1.0` (configured defaults)                                  | `[-1.0, 1.0]` enforced for configured constructor strengths        | `[-1.0, 1.0]` enforced for configured constructor strengths                                 | `same_sector_strength` default `0.7`; `corporate_bond_strength` default `0.9` (`add_relationship()` accepts arbitrary floats)                                                         |
| **`max_sector_peers` ($K$)**        | `1` (`0`, negative, `bool`, or non-`int` raises `ValueError`) | `None` (all-pairs bidirectional)                                   | Integer $\ge 1$ (`MAX_SECTOR_PEERS` env var)                                                | Ranks top $K+1$ sector leaders and links each asset to up to $K$ non-self leaders; recommended $K \in [5, 25]$ for $N > 500$                                                          |
| **API `/api/assets` page size**     | `page=1&per_page=1`                                           | Paginated (`page >= 1`, `1 <= per_page <= 1000`, default `50`)     | Paginated (`page >= 1`, `1 <= per_page <= 1000`, default `50`)                              | Sub-4 ms p50 at $N = 5,578$                                                                                                                                                           |
| **Frontend rendering thresholds**   | `1`                                                           | `NEXT_PUBLIC_MAX_NODES` (`500`) / `NEXT_PUBLIC_MAX_EDGES` (`2000`) | `NEXT_PUBLIC_MAX_NODES` (`500`) / `NEXT_PUBLIC_MAX_EDGES` (`2000`)                          | Client-side oversize guard (refuses to render oversized payloads rather than truncating); `/api/visualization` currently returns the full graph without server-side filtering or caps |

## 2. Measured Scaling Curves (`5,578`-Equity 11-Sector Universe)

Measured on Linux x86_64, Python 3.14.4, file-backed SQLite (`AssetGraphRepository.save_graph()` / `load_graph()`), using deterministic interleaved prefixes of the 11-sector universe above:

| Tier                     | Topology                    | Assets ($N$) | Directed Edges ($E$) | Build Edges | SQLite Save | SQLite Load |  Metrics | Peak `tracemalloc` | Exact Round-Trip |
| ------------------------ | --------------------------- | -----------: | -------------------: | ----------: | ----------: | ----------: | -------: | -----------------: | :--------------: |
| `SYNTH-250-CANONICAL`    | All-pairs ($K=\text{None}$) |        `250` |              `5,434` |    `0.025s` |    `0.245s` |    `0.150s` | `0.008s` |         `11.0 MiB` |       Yes        |
| `SYNTH-500-CANONICAL`    | All-pairs ($K=\text{None}$) |        `500` |             `22,230` |    `0.114s` |    `0.622s` |    `0.596s` | `0.031s` |         `39.0 MiB` |       Yes        |
| `SYNTH-1000-BOUNDED-K10` | Sector-hub ($K=10$)         |      `1,000` |             `10,000` |    `0.008s` |    `0.400s` |    `0.268s` | `0.016s` |         `17.9 MiB` |       Yes        |
| `SYNTH-5578-BOUNDED-K10` | Sector-hub ($K=10$)         |      `5,578` |             `55,780` |    `0.048s` |    `2.338s` |    `1.782s` | `0.085s` |        `100.4 MiB` |       Yes        |

### Empirical Scaling as a Function of $N$ and $E$

- **Unbounded all-pairs ($K=\text{None}$):** Edge count scales quadratically with sector size
  ($E = \sum_s n_s(n_s - 1) \approx \frac{N^2}{S}$). Doubling $N$ from `250 -> 500` increased $E$ by **4.09×**
  (`5,434 -> 22,230`) and peak memory by **3.55×** (`11.0 -> 39.0 MiB`). Across all `5,578` equities,
  $E = 4,076,540$, exceeding interactive memory and JSON payload budgets.
- **Bounded sector-hub ($K=10$):** Leader selection uses `heapq.nsmallest(K + 1, ...)` in $O(n_s \log(K + 1))$ per
  sector, so sector relationship construction work is $O(N \log(K + 1) + N \cdot K) = O(N \cdot K)$ for all $K \ge 1$. Edge count,
  construction latency, persistence latency, and memory scale linearly with $E = N \cdot K$ (when every sector satisfies $n_s > K$):
  - `build_s` $\approx 0.86\ \mu\text{s/edge}$ (`0.048s` for `55,780` edges via direct non-scanning adjacency construction)
  - `save_s` $\approx 42\ \mu\text{s/edge}$ (`2.34s` for `55,780` edges)
  - `load_s` $\approx 32\ \mu\text{s/edge}$ (`1.78s` for `55,780` edges)
  - `peak_tracemalloc` $\approx 1.8\ \text{KiB/edge}$ (`100.4 MiB` for `55,780` edges)

## 3. Measured FastAPI Endpoint Envelope at $N = 5,578, E = 55,780$

Measured over `10` sequential requests per route (after `1` warm-up request) against the in-memory runtime graph (`api.main.set_graph(full_graph)` + `TestClient(api.main.app)`):

| Endpoint                                                | HTTP  |         Payload |         p50 |         p95 |         max | Operating Guidance                                                                                                                                        |
| ------------------------------------------------------- | :---: | --------------: | ----------: | ----------: | ----------: | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /api/assets?page=1&per_page=50`                    | `200` |      `8.89 KiB` |   `3.33 ms` |   `4.62 ms` |   `4.62 ms` | Measured at $N = 5,578$ (`50` serialized items)                                                                                                             |
| `GET /api/assets?sector=Technology&page=1&per_page=100` | `200` |     `17.73 KiB` |   `2.62 ms` |   `3.30 ms` |   `3.30 ms` | Measured at $N = 5,578$ (`100` filtered items)                                                                                                              |
| `GET /api/assets/AAPL`                                  | `200` |      `0.17 KiB` |   `1.68 ms` |   `2.13 ms` |   `2.13 ms` | $O(1)$ dictionary lookup                                                                                                                                  |
| `GET /api/graph/metrics`                                | `200` |      `0.15 KiB` |  `19.27 ms` |  `22.00 ms` |  `22.00 ms` | Aggregates `MetricsResponse` across `55,780` edges within ~20 ms                                                                                          |
| `GET /api/relationships`                                | `200` |  `5,064.38 KiB` | `155.49 ms` | `172.45 ms` | `172.45 ms` | **Caution:** unpaginated route returns full edge list (~5.0 MB at 55.8k edges); add pagination before $E > 100\text{k}$                                   |
| `GET /api/visualization`                                | `200` | `10,109.52 KiB` | `599.71 ms` | `915.27 ms` | `915.27 ms` | **Caution:** ~9.9 MB JSON at 5.6k nodes / 55.8k edges; exceeds default Next.js `500`-node / `2,000`-edge oversize guard unless the client guard is raised |

## 4. Recommended Operating Guardrails

1. **Set `MAX_SECTOR_PEERS` (e.g., `10`–`20`) when $N > 500$** so sector relationship construction remains
   $O(N \log(K + 1) + N \cdot K) = O(N \cdot K)$ instead of $O(N^2)$. Because `AssetGraphRepository.load_graph()`
   preserves exact persisted snapshot round-trip fidelity, operators enabling `MAX_SECTOR_PEERS` on a pre-existing
   unbounded database must also invalidate any previously built graph cache before the rebuild
   (`POST /api/graph/rebuild`). Verify the resulting same-sector degree bound before treating the snapshot as bounded.
2. **Keep single-snapshot edge counts $E \le 100,000$** for interactive FastAPI + SQLite/single-node PostgreSQL
   responsiveness until `/api/relationships` and `/api/visualization` add server-side pagination or subgraph filtering.
3. **Reference baselines:**
   - Local dense-hub & lock contention (`scripts/benchmark_capacity_envelope.py`): [capacity-envelope-baseline-2026-11-27.md](capacity-envelope-baseline-2026-11-27.md)
   - PostgreSQL 18.6 `10k`/`50k` baseline: [production-scale-pg18-baseline-2026-11-27.md](production-scale-pg18-baseline-2026-11-27.md)

The whole graph build also applies event impacts. Its work includes the event-impact pass,
which is additional to the sector relationship bound above.
