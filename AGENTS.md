# AGENTS.md

This file is hosted and maintained by Dosu (dosu.dev). It provides guidance to AI coding agents when working with code in this repository.

## Start here

Before accepting a task or opening implementation files, follow the
[agent task entry route](docs/agent-task-entry.md). It defines the authority order, required task brief, scope and
stop conditions, and evidence needed to begin work without treating historical material as current instruction.

Repo-local agent skills live in `.agents/skills/` (`financial-asset-relationship-db` for repository conventions,
`governance-compliance` for exact-head PR contract review); `.openhands/microagents/` holds role microagents.

## IMPORTANT: Production Architecture Declaration

**Production:** FastAPI backend (api/) + Next.js frontend (frontend/)
**Non-Production:** Gradio UI (app.py) for demos and internal testing

See `.github/AUTOMATION_SCOPE_POLICY.md` and `docs/adr/0001-production-architecture.md` for full policy details.

**All development work should prioritize the production architecture unless explicitly directed otherwise.**

## Mandatory branch/ref verification

Before reviewing, editing, or summarizing repository state, always verify:

- the current branch
- the branch, commit, or PR referenced in the request
- whether that branch has an open PR
- whether it differs from `main`

Do not assume work is merged or complete based on a clean working tree.

If branch/ref identity is unclear, stop and verify before proceeding.

## Quick orientation

This repository contains a Python "asset relationship graph" core, exposed via two UIs:

- **FastAPI + Next.js (PRODUCTION)**: FastAPI backend in `api/` (default `http://localhost:8000`) with Next.js frontend in `frontend/` (default `http://localhost:3000`).
- **Gradio UI (NON-PRODUCTION)**: `app.py` (default `http://localhost:7860`) calls the graph/visualization code directly. For demos and testing only.

## Common commands

### Python setup

The primary CI matrix covers Python 3.10–3.12 (`requires-python = ">=3.10"`; CI matrix 3.10/3.11/3.12; black, ruff and mypy target
`py312`).

```pwsh
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Install dev tooling:

```pwsh
pip install -r requirements-dev.txt
```

The requirement files differ by target — pick the one that matches the work:

- `requirements.txt` — full local application/runtime set, including Gradio; development tooling remains separate.
- `requirements-api.txt` — production API image dependency manifest (`Dockerfile.api`).
- `api/requirements.txt` — Vercel serverless deployment dependency manifest.

(If you have GNU Make available, see “Makefile shortcuts” below.)

### Run the FastAPI backend (for the Next.js frontend - PRODUCTION)

Note: importing `api.main` imports `api.auth` and `api.database`, which **require env vars**.

Minimum env vars for startup (see `api/auth.py` and `api/database.py`):

- `DATABASE_URL` (SQLite URL; e.g. `sqlite:dev.db` or `sqlite:///:memory:` — see the SQLite path gotcha under
  "Cursor Cloud specific instructions", which applies everywhere)
- `SECRET_KEY` (JWT signing key) — now centralized via `src/config/settings.py`
- Either pre-populated user credentials in the DB, or seed via:
  - `ADMIN_USERNAME`
  - `ADMIN_PASSWORD`
  - optional: `ADMIN_EMAIL`, `ADMIN_FULL_NAME`, `ADMIN_DISABLED`

Auth settings (`SECRET_KEY`, `ADMIN_*`) are now centralized in `src/config/settings.py` (PR #1059).

Before starting a durable deployment, configure `ASSET_GRAPH_DATABASE_URL` and run
`python -m scripts.migrate_database` with the documented operator settings. PostgreSQL requires
the target-binding preflight and `FARDB_POSTGRES_TARGET_BINDINGS_FILE` described in
[database migration authority](docs/runbooks/database-migration-authority.md); `DOCKER.md` covers container invocation.
Graph publication also requires an approved cache or real-data source. Verified clean installations
can start degraded, with graph endpoints returning 503 until publication; other startup failures stop startup.

Start the API:

```pwsh
python -m uvicorn api.main:app --reload --host 127.0.0.1 --port 8000
```

### Run the Next.js frontend (PRODUCTION)

```pwsh
cd frontend
npm install
npm run dev
```

Frontend env vars:

- `NEXT_PUBLIC_API_URL` (defaults to `http://localhost:8000` in `frontend/app/lib/api.ts`; see `.env.example`)
- `NEXT_PUBLIC_MAX_NODES`, `NEXT_PUBLIC_MAX_EDGES` (optional limits; see `frontend/app/components/NetworkVisualization.tsx`)

### Run both API + frontend together (PRODUCTION)

- Windows: `run-dev.bat`
- macOS/Linux: `./run-dev.sh`

These scripts create/activate `.venv`, install Python deps, and start:

- FastAPI on `8000`
- Next.js on `3000`

They do **not** set `DATABASE_URL` / `SECRET_KEY` / admin credentials, so set those before running.

### Run the Gradio app (NON-PRODUCTION)

For demos and internal testing only. Prefer the FastAPI backend + Next.js frontend run flow above.

```pwsh
python app.py
```

### Tests

Python (pytest is configured in `pyproject.toml`):

```pwsh
pytest
```

Common single-target variants:

```pwsh
# single file
pytest tests/unit/test_api_main.py -v

# single class
pytest tests/unit/test_api_main.py::TestValidateOrigin -v

# name/substring match
pytest -k "test_assets" -v
```

`python run_tests.py [pytest args]` wraps pytest and sets `DATABASE_URL=sqlite:///:memory:`, a generated
`SECRET_KEY`, and `ADMIN_USERNAME` / `ADMIN_PASSWORD`, which avoids the missing-env-var failures that appear when
tests import `api.main`:

```pwsh
python run_tests.py tests/unit/test_asset_graph.py -q
```

Coverage:

```pwsh
pytest --cov=api --cov=src --cov-report=html
```

Frontend (Jest; see `frontend/package.json`):

```pwsh
cd frontend
npm test
```

Run a single test file:

```pwsh
cd frontend
npm test -- AssetList.test.tsx
```

Other useful frontend scripts:

```pwsh
cd frontend
npm run lint
npm run type-check
npm run test:watch
npm run test:coverage
npm run test:ci
npm run test:e2e        # Playwright; browsers must be installed first
npm run build
```

`frontend/package.json` requires Node `^22.13.0` and npm `>=8`.

### Lint / format / typecheck (Python)

Direct commands used by the `Makefile`:

```pwsh
flake8 src/ tests/
pylint src/
black src/ tests/ app.py
isort src/ tests/ app.py
mypy src/ --ignore-missing-imports
```

CI (`.github/workflows/ci.yml`) also runs, over the whole tree: `ruff check .` (CI uses `requirements-dev.txt`, currently Ruff `0.17.6`;
pre-commit currently uses `v0.17.5`, so their tool environments are not identical), `black --check --diff .`, `isort --check-only --diff .`, and
`pylint src/ --fail-under=7.0`.

### Makefile shortcuts (if `make` is available)

```sh
make install-dev
make test
make test-fast
make lint
make format
make format-check
make type-check
make check
make pre-commit         # install pre-commit hooks
make pre-commit-run     # run pre-commit hooks on all files
make run                # runs `python app.py` (Gradio - non-production)
make clean              # remove caches, coverage, build artifacts
```

Docker targets (Gradio image - non-production): `make docker-build`, `make docker-run`,
`make docker-stop`, `make docker-clean`, `make docker-compose-up`, `make docker-compose-down`,
`make docker-compose-logs`, `make docker-shell`, `make docker-dev`.

Run `make help` for the full target list with descriptions.

### Utility scripts (in `scripts/`)

- `scripts/check_hosted_readiness.py` — Smoke-check a hosted deployment's
  liveness/readiness endpoints. Usage:

  ```pwsh
  python scripts/check_hosted_readiness.py <base_url> [--timeout SECONDS]
  ```

- `scripts/validate_manifest.py` — Validate `.elastic-copilot/memory/systemManifest.md`
  for duplicate level-2 headings (markdownlint MD024).
- `scripts/deduplicate_manifest.py` — Intended to deduplicate level-2 manifest sections.
  Its CLI still stops after path validation; complete its read/deduplicate/write flow before relying on it.

### Docker (Production stack)

Production containers live in `docker-compose.production.yml`: `Dockerfile.api` builds the `runtime` stage for the
`api` service and the `migration` stage for the `migrate` service (behind the `operator` compose profile);
`Dockerfile.frontend` builds the Next.js image. See `DOCKER.md` for full production container commands.

### Docker (Gradio app - NON-PRODUCTION)

```sh
docker compose up --build
```

Note: Root `Dockerfile` and `docker-compose.yml` reference the Gradio demo (`app.py`) for demos and internal testing only per ADR 0001.

### Hosted readiness smoke check

`scripts/check_hosted_readiness.py` performs a bounded liveness/readiness probe against a hosted deployment. It is wired into the manual GitHub Actions workflow `.github/workflows/hosted-readiness.yml` (trigger via `workflow_dispatch`).

Inputs/env:

- `base_url` workflow input or `HOSTED_READINESS_BASE_URL` repository secret (the workflow skips when neither is set)
- `timeout` workflow input (seconds; defaults to `30`)

Run locally:

```pwsh
python scripts/check_hosted_readiness.py <base_url> --timeout 30
```

## High-level architecture

### Core domain model (Python)

- `src/models/financial_models.py`
  - Defines the canonical **domain dataclasses**: `Asset` and subclasses (`Equity`, `Bond`, `Commodity`, `Currency`), plus `RegulatoryEvent`.
  - Enums: `AssetClass`, `RegulatoryActivity`.
  - `__post_init__` performs lightweight validation (e.g., currency code format, impact score range).

### Reconciliation / rebuild control plane

- `src/logic/reconciliation_engine.py` — Purely functional engine that consumes
  Desired State + Observed State, computes drift, and generates execution-agnostic
  Reconciliation Plans (no side effects).
- `src/logic/rebuild_failure_detection.py` — Drift/inconsistency detection
  (orphaned-running, zombie executor, crash suspicion, stale ownership).
- `src/logic/rebuild_recovery.py` — Maps detected drift to deterministic recovery
  actions (RESUME, etc.).
- `src/logic/rebuild_drift_evaluator.py` — Evaluator adapter between drift
  detection and the reconciliation engine.
- `src/logic/recovery_gate.py` — Recovery gate hardening for rebuild flows.
- See `docs/reconciliation-discovery-map.md` for the mapping between the
  pre-existing implicit reconciliation primitives and the formal engine.

### Stage 5C Safety Constraints

When modifying or implementing rebuild jobs and processing loops, the following constraints must be strictly adhered to:

- **State Mutations:** Any state mutation on rebuild jobs must validate the current `execution_id` to ensure execution safety and avoid stale mutations.
- **Cancellation Check:** Any new or modified processing loop must periodically check the `cancel_event` (such as `threading.Event` or equivalent) and raise `RebuildCancelledError` if it is set.

### Relationship graph engine

- `src/logic/asset_graph.py`
  - Owns the in-memory state:
    - `assets: dict[str, Asset]`
    - `relationships: dict[str, list[tuple[target_id, rel_type, strength]]]` (outgoing adjacency lists)
    - `regulatory_events: list[RegulatoryEvent]`
  - `build_relationships()` clears and rebuilds relationships.
    - Adds **bidirectional** `same_sector` links.
    - Adds **directional** `corporate_link` edges from a `Bond` to its `issuer_id`.
    - Applies regulatory event impacts.
  - `calculate_metrics()` returns aggregate metrics and “top relationships” used by both UIs.

### Data sources / graph construction

- `src/data/sample_data.py`: `create_sample_database()` builds the canonical in-memory demo dataset.
- `src/data/real_data_fetcher.py`: `RealDataFetcher` can build a graph from Yahoo Finance (`yfinance`) and optionally cache to JSON.

FastAPI startup graph selection lives in `api/graph_lifecycle.py` (`initialize_graph_runtime`), with providers in
`api/graph_lifecycle_providers.py`. Precedence:

1. an explicit `set_graph_factory(...)` override (used by tests);
2. the persisted graph when `ASSET_GRAPH_DATABASE_URL` is configured. `DATABASE_URL` is a graph-store fallback only
   in hosted preview/staging. A verified clean installation remains degraded until initial publication;
3. otherwise, `GRAPH_CACHE_PATH` (a `RealDataFetcher` cache file), then `USE_REAL_DATA_FETCHER` (truthy string) with
   `REAL_DATA_CACHE_PATH`.

If no source yields a graph, graph availability fails closed with `AuthoritativeGraphUnavailableError` and graph endpoints return
HTTP 503 ("Graph not yet published; awaiting initial rebuild"). There is **no sample-data fallback** on this path —
the FastAPI runtime does not use `create_sample_database()` as a fallback. Publish a graph with
`POST /api/graph/rebuild` as an authorized operator/admin.

### Gradio UI (Non-Production)

- `app.py`
  - Builds/holds an `AssetRelationshipGraph` instance and renders tabs for visualization/metrics/schema/explorer.
  - Uses `src/visualizations/*` for Plotly figures and `src/reports/schema_report.py` for schema text.
  - **For demos and internal testing only. Not the production deployment path.**

### FastAPI backend

- `api/main.py` (thin entrypoint) + `api/app_factory.py` (app assembly, lifespan, middleware) + `api/routers/`
  - REST endpoints used by the Next.js app:
    - `GET /api/assets`, `GET /api/assets/{asset_id}`, `GET /api/relationships`, `GET /api/graph/metrics`, `GET /api/visualization`, `GET /api/health/detailed`, etc.
  - When `ENV=production`, `/docs`, `/redoc`, `/openapi.json`, `/api/metrics`, and `/api/slo/status` are locked down / auth-gated (H-P3-01).
  - CORS rules depend on `ENV` + `ALLOWED_ORIGINS` and include Vercel preview support.
  - Global and per-route rate limiting via `slowapi` (`api/rate_limit.py`, optional `RATE_LIMIT_STORAGE_URI`).
  - Rebuild/admin authorization uses `REBUILD_OPERATOR_USERNAMES` (comma-separated allowlist, always including the
    configured `ADMIN_USERNAME`).

Configuration + persistence:

- `src/config/settings.py` — Centralized typed runtime configuration including:
  - Environment mode (`ENV`)
  - CORS configuration (`ALLOWED_ORIGINS`)
  - Auth settings (`SECRET_KEY`, `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `ADMIN_EMAIL`, `ADMIN_FULL_NAME`, `ADMIN_DISABLED`)
  - Graph data source settings (`GRAPH_CACHE_PATH`, `REAL_DATA_CACHE_PATH`, `USE_REAL_DATA_FETCHER`)
  - Database URLs (`DATABASE_URL`, `ASSET_GRAPH_DATABASE_URL`)
- `api/database.py` — SQLite connection management driven by `DATABASE_URL`.
- `api/auth.py` — JWT auth and user seeding; reads config from `src/config/settings.py` via `load_settings()`.

### Next.js frontend

- `frontend/app/page.tsx`: top-level tabbed UI (Visualization / Metrics / Assets) that loads data from the API.
- `frontend/app/lib/api.ts`: Axios client; base URL comes from `NEXT_PUBLIC_API_URL`.
- `frontend/app/components/*`: presentation and Plotly rendering (client-side only for Plotly).

## Repo-specific conventions to keep in mind

- **Production architecture:** FastAPI + Next.js is the declared production stack. Prioritize work on this stack. See `.github/AUTOMATION_SCOPE_POLICY.md`.
- **Enterprise Readiness:** The system is transitioning to an enterprise-grade posture. Refer to `docs/enterprise-readiness-index.md` for the audit, roadmap, and PR plan. Ensure work aligns with these plans, particularly the rule that **durable persistence is the gating dependency** for restart, promotion, and DR. SQLite compatibility must be preserved.
- **PR scope guardrails:** Agent-authored PRs must complete the canonical contract in [docs/PR_SCOPE_GUARDRAILS.md](docs/PR_SCOPE_GUARDRAILS.md); the default implementation is [.github/pull_request_template.md](.github/pull_request_template.md).
- **High-risk work:** Apply the canonical [High-Risk Change Guardrails](docs/HIGH_RISK_CHANGE_GUARDRAILS.md) before implementation.
- **Runtime configuration:** use `src/config/settings.py` and `load_settings()` or `get_settings()` for
  centralized settings. Auth settings (`SECRET_KEY`, `ADMIN_*`), CORS settings, and database URL resolution are
  centralized through the settings layer. Some legacy/runtime seams may still use direct `os.getenv()` access where
  migration has been intentionally deferred; do not assume full migration away from environment reads.
- **Pre-commit hooks:** Run `pre-commit run --files <files>` before committing. Key checks: black (120 char lines), flake8-docstrings (D101/D102/D103), ruff, mypy.
- **Plotting/visualization:** Standardized on **Plotly** (see `AI_RULES.md`).
- When changing relationship semantics or graph-derived metrics, expect to update:
  - the graph engine (`src/logic/asset_graph.py`)
  - schema/metrics reporting (`src/reports/schema_report.py`)
  - API response shapes and active endpoint behavior in `api/main.py`
  - frontend types/components (`frontend/app/types/*`, `frontend/app/components/*`)

## CI reference

CircleCI (`.circleci/config.yml`) is a legacy secondary signal — GitHub Actions is the canonical gate and the
coverage source. Only `python-test` still does work (sharded `pytest` through `circleci testsuite`); `python-lint`,
`python-security`, `frontend-lint`, `frontend-build`, and `docker-build` are dummy no-op jobs kept for status
compatibility.

GitHub Actions (`.github/workflows/`) include, among others:

- `ci.yml` — primary Python CI: 3.10/3.11/3.12 matrix running ruff, flake8, black, isort, mypy, pylint, `pytest
--cov=src`, and the GRAC v1 conformance check (`tools/ci/check_relationship_assertion_contract.py`), plus a
  PostgreSQL 15/16 ledger-profile job.
- `frontend-ci.yml` — `npm ci`, `npm run lint`, `npm run test:coverage -- --ci`, `npm run build`.
- `hosted-readiness.yml` — manual (`workflow_dispatch`) hosted deployment smoke check (see "Hosted readiness smoke
  check" above)
- A range of security/scanner workflows (Bandit, Bearer, Semgrep, Snyk, Trivy, etc.)

## Cursor Cloud specific instructions

Environment is Linux with Python 3.12 and Node 22 (Cursor Cloud images may update over time). In Cursor Cloud,
dependencies (Python `.venv` + `frontend/node_modules`) are refreshed automatically by the platform-managed
startup/update process, so you normally only need to start services and run checks. Standard commands live in the
"Common commands" section above and in `run-dev.sh`; the notes below only cover non-obvious cloud gotchas.

- **`python` is not on PATH — only `python3`.** In Cursor Cloud, `run-dev.sh` and some docs invoke bare `python`, which fails unless your venv is activated (`source .venv/bin/activate` provides `python`). If `.venv` does not exist yet, create it first with `python3 -m venv .venv`; otherwise activate the venv or substitute `python3`.
- **SQLite `DATABASE_URL` gotcha (backend won't start otherwise):** this repository uses a **custom URL-to-path resolver** in `api/database.py` (`_resolve_file_path`), _not_ SQLAlchemy URL handling.
  - **Problem:** SQLAlchemy-style `sqlite:///./dev.db` resolves to `/dev.db` under this resolver and is usually unwritable (`sqlite3.OperationalError: unable to open database file`).
  - **Known-bad examples:** `sqlite:///./dev.db`, `sqlite:///./asset_graph.db`.
  - **Recommended values:** `sqlite:dev.db` (repository-relative), `sqlite:///:memory:`, or an explicit writable absolute path such as `sqlite:////absolute/path/dev.db`.
- **Backend startup env vars:** importing `api.main` needs `DATABASE_URL` and `SECRET_KEY`; if the auth DB is empty (typical for new SQLite files), also set `ADMIN_USERNAME` + `ADMIN_PASSWORD` to seed the first user (otherwise pre-populate the DB). Example working start:
  ```bash
  DATABASE_URL=sqlite:dev.db \
  SECRET_KEY="$(openssl rand -hex 32)" \
  ADMIN_USERNAME=admin \
  ADMIN_PASSWORD="$(openssl rand -base64 24)" \
  python3 -m uvicorn api.main:app --reload --host 127.0.0.1 --port 8000
  ```
  If `openssl` is unavailable, use Python to generate secrets instead:
  ```bash
  python3 - <<PY
  import secrets
  print("SECRET_KEY=" + secrets.token_hex(32))
  print("ADMIN_PASSWORD=" + secrets.token_urlsafe(24))
  PY
  ```
  Avoid pasting generated secrets into shared logs/history; prefer a local uncommitted `.env`.
- **Frontend → backend wiring:** start the frontend with `NEXT_PUBLIC_API_URL=http://localhost:8000` (defaults to that anyway). Public graph dashboards and assertion explanation/history reads follow their public route policies. User/operator APIs use JWTs obtained through `/token`; GNC audit reads instead require the dedicated `GNC_AUDIT_REVIEWER_TOKEN` bearer credential.
- **Graph endpoints need a published graph.** Configure `ASSET_GRAPH_DATABASE_URL` for durable graph storage;
  `DATABASE_URL` alone is a graph-store fallback only in hosted preview/staging. A verified clean installation can remain degraded
  (`AuthoritativeGraphUnavailableError`, HTTP 503 on graph endpoints) until a graph is published. Configure an approved complete `GRAPH_CACHE_PATH` or real-data source, then publish with
  `POST /api/graph/rebuild` as an operator/admin. With in-memory SQLite, startup can use a configured cache directly. Do not expect sample data from the FastAPI backend.
- **Venv package note:** this image uses Python 3.12 and normally has venv support preinstalled. If that changes or setup is skipped, install the versioned package (`python3.12-venv`) manually (for example: `sudo apt-get install python3.12-venv`).
- **CodeQL workflow:** `.github/workflows/codeql.yml` exists. If a workflow-YAML test fails, inspect the workflow,
  validator output, and recent changes before attributing the defect; do not rely on the former missing-workflow
  exception.
- **Frontend dependency baseline (do not bump past these majors without updating peers):** the frontend must stay on
  **TypeScript 5.9.x** and **ESLint 9.x**. `@typescript-eslint/*` / `typescript-eslint@8.x` (pulled in transitively by
  `eslint-config-next@16.x`) pin `typescript` to `>=4.8.4 <6.1.0`, so bumping `typescript` to 7.x (or `eslint` /
  `@eslint/js` to 10.x ahead of the ecosystem) breaks `npm ci`/`npm install` with an `ERESOLVE` peer-dependency
  conflict. If you regenerate `frontend/package-lock.json` via `npm install`, run `npm install` a second time before
  relying on `npm ci` — the first pass can leave the lockfile out of sync with the `overrides` block (`npm ci` then
  errors with `Missing: glob@... from lock file`).
