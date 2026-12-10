# FarDb-GRAC-AGC Onboarding, Ingestion Airlock, Tenant Isolation & ADR 0014 Outbox Guide

**Last reconciled:** 2026-12-10 against `origin/main` at `717568c46` (PRs `#2084`–`#2091`).
**Audience:** Operators, backend/frontend engineers, domain-adapter authors, and AI coding agents.
**Authority:** Subordinate to merged source code, tests, accepted ADRs ([ADR 0001](adr/0001-production-architecture.md), [ADR 0007](adr/0007-database-authorization-boundary.md), [ADR 0008](adr/0008-governed-relationship-assertion-contract.md), [ADR 0013](adr/0013-domain-adapter-sdk-contract.md), [ADR 0014](adr/0014-ingestion-airlock-staging-boundary.md), [ADR 0015](adr/0015-shared-edge-legacy-overlay.md)), and the [Claims and Truth Policy](strategy/claims-and-truth-policy.md).

---

## 1. Executive Summary & Merged Change Accounting

Seven consecutive Enterprise Readiness code pull requests landed on `main` in strict dependency order (plus documentation sync `#2089`), preserving the **frozen `grac.v1` 7-table schema** and **SQLite + PostgreSQL dialect parity**:

| Order |                                         PR                                          | Squash Commit | Scope                                                                                                                                                      | Primary Architectural Contract                                                                                                                                           |
| :---: | :---------------------------------------------------------------------------------: | :-----------: | :--------------------------------------------------------------------------------------------------------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
|   1   | [#2084](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2084) |  `df525afaa`  | Fail-closed GRAC dirty-data Ingestion Airlock, hash-chained quarantine ledger, REST/WebSocket API, API/MCP connectors, and CLI                             | Upstream ingestion sanitization, zero raw evidence bodies in `grac.v1`, tamper-evident quarantine                                                                        |
|   2   | [#2085](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2085) |  `b3da4ee32`  | Fail-closed shared-edge legacy overlay guard                                                                                                               | [ADR 0015](adr/0015-shared-edge-legacy-overlay.md) — reject ambiguous shared legacy edge scopes                                                                          |
|   3   | [#2086](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2086) |  `4d10589e5`  | Request-level `TenantContext` parity across Ingestion Airlock & GRAC assertion commands                                                                    | Fail-closed multi-tenant boundary, single-pass JWT verification, tenant-scoped idempotency                                                                               |
|   4   | [#2087](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2087) |  `8796d0179`  | ADR 0014 durable `airlock_staging_items` ORM, pure I/O-free outbox planner, and SQLite/PostgreSQL two-step outbox repository                               | [ADR 0014](adr/0014-ingestion-airlock-staging-boundary.md) — `AirlockBase` isolation, RFC 9562 UUIDv8 deterministic IDs, `proposer != reviewer`, durable commit ordering |
|   5   | [#2088](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2088) |  `46c942535`  | Unified 4-plane FarDb-GRAC-AGC Onboarding stack (core, `/api/onboarding/*`, Next.js `OnboardingHub`, `fardb_onboard.py` CLI) + Ingestion Airlock readiness | [Claims & Truth Policy](strategy/claims-and-truth-policy.md) — disclosure-safe AGC & Airlock readiness, fail-closed graph availability, RBAC + `X-Tenant-ID` CORS        |
|   6   | [#2091](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2091) |  `a7f90426a`  | Row-level `tenant_id` ownership on Rebuild Jobs (ORM, SQLite migration, PG18 graph-ledger migration + catalog digests, `graph_admin.py`) and Quarantine Ledger (`v1`/`v2` hash chain + pipeline/router scoping) | End-to-end multi-tenant row ownership while preserving Stage 5C `execution_id` and `cancel_event` invariants |
|   7   | [#2090](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2090) |  `717568c46`  | FastAPI ADR 0014 airlock staging, reviewer decision, and two-step outbox emission routes (`/api/ingestion/staging*`) | Live tenant-isolated staging-to-GRAC HTTP boundary, immutable metadata enforcement, fail-closed `503` on explicit SQLite staging/graph file collisions |

---

## 2. End-to-End Architecture & Control/Data Flow

```mermaid
flowchart TD
    subgraph Sources["Upstream Sources & Clients"]
        CLI_ING["scripts/ingest_grac_data.py"]
        CONN["src/ingestion/connectors/*<br/>(API & MCP Connectors)"]
        MCP["mcp_server.py"]
        UI["frontend/app/components/OnboardingHub.tsx"]
        CLI_ONB["scripts/fardb_onboard.py"]
    end

    subgraph API["FastAPI Production Plane (api/)"]
        FACTORY["api/app_factory.py + api/cors_policy.py"]
        AUTH["api/auth.py + api/tenant_context.py + api/metrics.py"]
        ING_R["api/routers/ingestion.py"]
        ASS_R["api/routers/assertions.py"]
        ONB_R["api/routers/onboarding.py"]
    end

    subgraph Airlock["Ingestion Airlock & ADR 0014 Outbox (src/ingestion/)"]
        SEC["security.py (Fail-Closed Gate)"]
        LIST["packet_listener.py (NDJSON/Stream)"]
        NORM["normalizer.py + entity_resolver.py"]
        PIPE["pipeline.py"]
        QUAR["quarantine.py (SHA-256 Hash Chain)"]
        STAGE["staging_models.py + staging_repository.py<br/>(AirlockBase: airlock_staging_items)"]
        OUTBOX["outbox_emitter.py<br/>(Pure I/O-Free UUIDv8 Planner)"]
    end

    subgraph Core["Frozen GRAC v1 & Projection Core"]
        GRAC["src/data/relationship_assertion_repository.py<br/>(grac.v1 — 7 frozen tables)"]
        PROJ["src/logic/relationship_projection.py<br/>(ADR 0015 Shared-Edge Guard)"]
    end

    subgraph Onboarding["4-Plane Onboarding Core (src/onboarding/)"]
        BOOT["bootstrap.py"]
        DOM["domain_onboarding.py"]
        AGC["agc_boundary.py<br/>(Disclosure-Safe JCS v2)"]
        AGENT["agent_preflight.py"]
    end

    CLI_ING --> PIPE
    CONN --> PIPE
    MCP --> PIPE
    UI --> ONB_R
    CLI_ONB --> BOOT
    CLI_ONB --> DOM
    CLI_ONB --> AGENT

    FACTORY --> ING_R
    FACTORY --> ASS_R
    FACTORY --> ONB_R
    AUTH --> ING_R
    AUTH --> ASS_R
    AUTH --> ONB_R

    ING_R --> PIPE
    ING_R --> QUAR
    PIPE --> SEC --> LIST --> NORM --> QUAR
    PIPE --> STAGE
    STAGE --> OUTBOX
    OUTBOX -. "Two-Step Outbox<br/>APPROVED_PENDING_EMIT -> EMITTED" .-> GRAC
    ASS_R --> GRAC
    GRAC --> PROJ

    ONB_R --> BOOT
    ONB_R --> DOM
    ONB_R --> AGC
    ONB_R -. "Chain Validity & Seq Only<br/>(Redacted)" .-> QUAR
```

---

## 3. Complete Dependency & Dependent File Matrix

Every file introduced or modified across PRs `#2084`–`#2091` is catalogued below with its **upstream dependencies** (what it imports or relies on) and **downstream dependents** (what consumes or is affected by it).

### 3.1 Configuration, Auth, CORS & Telemetry Seams

| File                     |        PR        | Upstream Dependencies                                                         | Downstream Dependents                                                                                          | Implied Impact & Key Invariants                                                                                                                                                           |
| :----------------------- | :--------------: | :---------------------------------------------------------------------------- | :------------------------------------------------------------------------------------------------------------- | :---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `src/config/settings.py` |     `#2084`      | `pydantic-settings`, environment variables                                    | `api/routers/ingestion.py`, `api/routers/onboarding.py`, `src/onboarding/bootstrap.py`, `api/auth.py`          | Centralizes `GRAC_INGESTION_*` settings (including `grac_ingestion_quarantine_spool_path`, size/rate/concurrency bounds).                                                                 |
| `api/auth.py`            |     `#2086`      | `src/config/settings.py`, `api/database.py`, `PyJWT`                          | `api/routers/assertions.py`, `api/routers/ingestion.py`, `api/routers/onboarding.py`, all authenticated routes | Adds single-pass `_decode_token_claims()` to eliminate redundant JWT decodes and enforces **fail-closed 401** when a JWT contains a blank or non-string `tenant_id` claim.                |
| `api/metrics.py`         | `#2084`, `#2086` | `prometheus_client`                                                           | `api/routers/ingestion.py`, `api/routers/assertions.py`, `api/tenant_context.py`                               | Adds ingestion airlock counters/histograms and feeds `record_auth_access_denied("tenant_boundary")` for supersession proposer denials.                                                    |
| `api/cors_policy.py`     |     `#2088`      | `src/config/settings.py`                                                      | `api/app_factory.py`, Next.js browser clients                                                                  | Adds `X-Tenant-ID` to CORS `allow_headers` so cross-origin Next.js requests to tenant-isolated `/api/onboarding/*`, `/api/ingestion/*`, and `/api/assertions/*` endpoints pass preflight. |
| `api/app_factory.py`     | `#2084`, `#2088` | `api/routers/ingestion.py`, `api/routers/onboarding.py`, `api/cors_policy.py` | `api/main.py`, ASGI servers (`uvicorn`)                                                                        | Mounts the ingestion airlock and onboarding routers into the production FastAPI application factory.                                                                                      |

### 3.2 Ingestion Airlock & ADR 0014 Staging Outbox (`src/ingestion/`)

| File                                        |        PR        | Upstream Dependencies                                                                                                                               | Downstream Dependents                                                                                    | Implied Impact & Key Invariants                                                                                                                                                                                                                                                                                                                                                              |
| :------------------------------------------ | :--------------: | :-------------------------------------------------------------------------------------------------------------------------------------------------- | :------------------------------------------------------------------------------------------------------- | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `src/ingestion/__init__.py`                 | `#2084`, `#2087` | All `src/ingestion/*` modules                                                                                                                       | `api/routers/ingestion.py`, `scripts/ingest_grac_data.py`, `mcp_server.py`, tests                        | Public package facade exporting pipeline, quarantine, staging models, outbox planner, and repository.                                                                                                                                                                                                                                                                                        |
| `src/ingestion/security.py`                 |     `#2084`      | Stdlib (`hashlib`, `hmac`, `unicodedata`, `re`)                                                                                                     | `src/ingestion/pipeline.py`, `api/routers/ingestion.py`                                                  | Fail-closed input security gate: payload byte limits, control-character/prompt-injection checks, signature/digest verification.                                                                                                                                                                                                                                                              |
| `src/ingestion/packet_listener.py`          |     `#2084`      | `src/ingestion/security.py`                                                                                                                         | `src/ingestion/pipeline.py`, `api/routers/ingestion.py`                                                  | Bounded NDJSON/batch packet framing with strict line/record limits.                                                                                                                                                                                                                                                                                                                          |
| `src/ingestion/normalizer.py`               |     `#2084`      | Stdlib (`decimal`, `datetime`), `src/governance/`                                                                                                   | `src/ingestion/pipeline.py`                                                                              | Canonicalizes messy external payloads into deterministic, float-free structured candidate records.                                                                                                                                                                                                                                                                                           |
| `src/ingestion/entity_resolver.py`          |     `#2084`      | Stdlib                                                                                                                                              | `src/ingestion/pipeline.py`                                                                              | Deterministic entity identifier resolution and candidate scoring before staging.                                                                                                                                                                                                                                                                                                             |
| `src/ingestion/quarantine.py`               | `#2084`, `#2091` | Stdlib (`hashlib`, `json`, `threading`, `pathlib`)                                                                                                  | `src/ingestion/pipeline.py`, `api/routers/ingestion.py`, `api/routers/onboarding.py`                     | Append-only SHA-256 hash-chained quarantine ledger (`total_sequence`, `head_sha256`, `verify_chain()`); versioned receipt schema (`v1` legacy compat + `v2` explicit `tenant_id` in hash chain with fail-closed noncanonical rejection) and tenant-filtered queries. |
| `src/ingestion/pipeline.py`                 | `#2084`, `#2091` | `security.py`, `packet_listener.py`, `normalizer.py`, `entity_resolver.py`, `quarantine.py`                                                         | `api/routers/ingestion.py`, `scripts/ingest_grac_data.py`, `src/ingestion/connectors/*`, `mcp_server.py` | Orchestrates fail-closed ingestion from raw packets to validated proposals or tenant-stamped quarantined receipts. |
| `src/ingestion/connectors/api_connector.py` |     `#2084`      | `src/ingestion/pipeline.py`, `httpx`                                                                                                                | `scripts/ingest_grac_data.py`                                                                            | Pull/push HTTP connector feeding external REST payloads through the airlock pipeline.                                                                                                                                                                                                                                                                                                        |
| `src/ingestion/connectors/mcp_connector.py` |     `#2084`      | `src/ingestion/pipeline.py`                                                                                                                         | `mcp_server.py`, `scripts/ingest_grac_data.py`                                                           | MCP tool connector routing agent/tool-supplied assertions through the airlock gate.                                                                                                                                                                                                                                                                                                          |
| `src/ingestion/staging_models.py`           |     `#2087`      | `sqlalchemy`, `src/ingestion/outbox_emitter.py`                                                                                                     | `src/ingestion/staging_repository.py`, `src/ingestion/__init__.py`                                       | Dedicated `AirlockBase` ORM for `airlock_staging_items` with composite PK `(tenant_id, staging_id)`, zero FKs into `relationship_*`, `EMITTED_ASSERTION_CHECK`, fail-closed `ALLOWED_PAYLOAD_METADATA_KEYS` canonical key allowlist, `allow_nan=False`, and exact JSON byte-budget enforcement.                                                                                              |
| `src/ingestion/outbox_emitter.py`           |     `#2087`      | Stdlib only (`dataclasses`, `hashlib`, `json`, `uuid`) — **zero I/O**                                                                               | `src/ingestion/staging_models.py`, `src/ingestion/staging_repository.py`                                 | Pure functional two-step outbox state machine: RFC 9562 UUIDv8 deterministic assertion ID derivation (`derive_deterministic_assertion_id`), SHA-256 envelope digest (`compute_envelope_digest`), `validate_reviewer_separation`, and `plan_two_step_emission`. Passes the Silent AST Purity Gate.                                                                                            |
| `src/ingestion/staging_repository.py`       | `#2087`, `#2090` | `sqlalchemy`, `staging_models.py`, `outbox_emitter.py`, `src/data/relationship_assertion_repository.py`, `src/governance/relationship_assertion.py` | `api/routers/ingestion.py`, outbox workers, tests                                                        | Dialect-aware SQLite + PostgreSQL repository: SQLite `BEGIN IMMEDIATE` + immutability triggers, PostgreSQL verify-only, mandatory `tenant_id` predicates, `AuthorityContext` role checks, `IntegrityError` race recovery, and `emit_approved_to_grac()` / `emit_approved_to_grac_with_outcome()` with mandatory `commit_graph()` and proposition-equivalence verification on `idempotent_ack` and `already_emitted` replays. |

### 3.3 Core Projection Guard & FastAPI Routers

| File                                   |        PR        | Upstream Dependencies                                                                                                                                                     | Downstream Dependents                                                                                     | Implied Impact & Key Invariants                                                                                                                                                                                                                                                                                                             |
| :------------------------------------- | :--------------: | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | :-------------------------------------------------------------------------------------------------------- | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `src/logic/relationship_projection.py` |     `#2085`      | `src/governance/relationship_assertion.py`                                                                                                                                | Graph rebuild & publication projection paths, `tests/unit/test_relationship_projection.py`                | Implements [ADR 0015](adr/0015-shared-edge-legacy-overlay.md): fails closed when legacy overlay edges collide with ambiguous shared scopes instead of silently picking an arbitrary edge.                                                                                                                                                   |
| `api/ingestion_models.py`              | `#2084`, `#2090` | `pydantic`                                                                                                                                                                | `api/routers/ingestion.py`                                                                                | Strict request/response schemas (`extra="forbid"`) for ingestion batches, quarantine queries, WebSocket events, and ADR 0014 staging (`AirlockStageItemRequest`/`Response`, `AirlockStagingDecisionRequest`, `AirlockStagingEmitRequest`/`Response`, `AirlockStagingListResponse`). |
| `api/routers/ingestion.py`             | `#2084`, `#2086`, `#2090`, `#2091` | `src/ingestion/*`, `api/auth.py`, `api/tenant_context.py`, `api/metrics.py`, `api/ingestion_models.py`, `api/routers/assertions.py`                                      | `api/app_factory.py`, `api/routers/onboarding.py` (via `get_shared_quarantine_ledger()`), HTTP/WS clients | Exposes `/api/ingestion/batches`, `/api/ingestion/stream`, `/api/ingestion/quarantine` (tenant-filtered), WebSocket stream, and ADR 0014 `/api/ingestion/staging*` (stage, list, get, decision, emit); enforces `TenantContext`, RBAC, immutable staging metadata binding, Python 3.10 UTC `Z` parsing, and fail-closed `503` on explicit SQLite staging/graph file collisions. |
| `api/routers/graph_admin.py`           | `#2091` | `api/auth.py`, `api/tenant_context.py`, `src/data/repository.py` | `api/app_factory.py`, rebuild admin clients | Enforces declarative `Depends(get_tenant_context)` and row-level `tenant_id` ownership across rebuild trigger, status, list, and cancel endpoints with tenant-scoped `Idempotency-Key` actors. |
| `src/data/db_models.py`, `src/data/migrations.py`, `src/data/protocols.py`, `src/data/repository.py` | `#2091` | `sqlalchemy`, `api/tenant_context.py` | `api/routers/graph_admin.py`, rebuild executor | Adds indexed `rebuild_jobs.tenant_id` (SQLite additive backfill + Stage 5C `expected_execution_id` cancellation guard) while keeping PostgreSQL runtime verify-only. |
| `supabase/ledgers/graph/migrations/20261210150000_add_rebuild_job_tenant_id.sql` & `supabase/ledger-profiles.json` | `#2091` | ADR 0009/0010 migration ledger | Hosted Supabase `graph` / `combined` deployments | Forward-only PostgreSQL migration adding `rebuild_jobs.tenant_id` with exact disposable PG18 `catalog_sha256` digests. |
| `api/routers/assertions.py`            |     `#2086`      | `api/auth.py`, `api/tenant_context.py`, `api/metrics.py`, `src/data/relationship_assertion_repository.py`                                                                 | `api/app_factory.py`, GRAC proposal/decision/supersession clients                                         | Enforces `TenantContext` parity on `propose`, `decisions`, and `supersessions`; uses single-pass `_decode_token_claims`, rejects blank/missing JWT `tenant_id` fail-closed when isolation is enforced, and records `record_auth_access_denied("tenant_boundary")`.                                                                          |
| `api/onboarding_models.py`             |     `#2088`      | `pydantic`                                                                                                                                                                | `api/routers/onboarding.py`, mirrored by `frontend/app/types/api.ts`                                      | Strict (`extra="forbid"`) response/request models including `AGCCertificationSummaryResponse` (`proprietary_details_redacted: Literal[True]`) and `IngestionAirlockReadinessResponse` (`payloads_and_digests_redacted: Literal[True]`).                                                                                                     |
| `api/routers/onboarding.py`            |     `#2088`      | `src/onboarding/*`, `api/auth.py`, `api/tenant_context.py`, `api/graph_lifecycle.py`, `api/graph_lifecycle_providers.py`, `api/routers/ingestion.py`, `api/rate_limit.py` | `api/app_factory.py`, `frontend/app/lib/api.ts`                                                           | Exposes `GET /api/onboarding/blueprint` (public, `no-store`/`nosniff`), `GET /api/onboarding/status` (tenant-isolated, fingerprint-keyed TTL cache for airlock chain verification, fail-closed on `AuthoritativeGraphUnavailableError`), `POST /api/onboarding/domains/{domain_id}/verify`, and `POST /api/onboarding/proposals/preflight`. |

### 3.4 Onboarding Core, Frontend, CLI & MCP Surface

| File                                        |   PR    | Upstream Dependencies                                                                                      | Downstream Dependents                                                           | Implied Impact & Key Invariants                                                                                                                                                                                                                                                                                          |
| :------------------------------------------ | :-----: | :--------------------------------------------------------------------------------------------------------- | :------------------------------------------------------------------------------ | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `src/onboarding/__init__.py`                | `#2088` | `bootstrap.py`, `domain_onboarding.py`, `agc_boundary.py`, `agent_preflight.py`                            | `api/routers/onboarding.py`, `scripts/fardb_onboard.py`, tests                  | Public onboarding facade.                                                                                                                                                                                                                                                                                                |
| `src/onboarding/bootstrap.py`               | `#2088` | `api/database.py` (`initialize_schema`), `src/config/settings.py`                                          | `api/routers/onboarding.py`, `scripts/fardb_onboard.py`                         | Inspects runtime env without leaking secrets; rejects `sqlite:///./...` pitfall and malformed `postgresql:`/`postgres:` URLs; enforces `POSTGRES_URL` fallback, `TENANT_ISOLATION_ENFORCED` posture, staging/production bootstrap gate (`allow_production_bootstrap`), and distinct proposer/reviewer principal seeding. |
| `src/onboarding/domain_onboarding.py`       | `#2088` | `src/governance/relationship_assertion_contract.py`, `src/domain_sdk/`                                     | `api/routers/onboarding.py`, `scripts/fardb_onboard.py`                         | Domain adapter registration/verification (`financial`, `human_resources`, etc.) and dry-run GRAC proposal preflight with strict UTC timestamp, integer confidence, and `proposer != reviewer` validation (redacted contract errors).                                                                                     |
| `src/onboarding/agc_boundary.py`            | `#2088` | `src/logic/snapshot_attestation.py` (RFC 8785 JCS v2), `src/governance/relationship_assertion_contract.py` | `api/routers/onboarding.py`                                                     | Protected-disclosure AGC readiness boundary (`JCSAttestationEnvelopeVerifier` + optional plugin seam); strictly enforces `proprietary_details_redacted=True` per [Claims and Truth Policy](strategy/claims-and-truth-policy.md).                                                                                         |
| `src/onboarding/agent_preflight.py`         | `#2088` | Stdlib (`subprocess`, `pathlib`, `json`)                                                                   | `scripts/fardb_onboard.py`                                                      | Generates structured agent task-entry briefs aligned with [docs/agent-task-entry.md](agent-task-entry.md) (branch/SHA, git porcelain status, contract IDs, authority checklist).                                                                                                                                         |
| `frontend/app/types/api.ts`                 | `#2088` | Mirrors `api/onboarding_models.py`                                                                         | `frontend/app/lib/api.ts`, `frontend/app/components/OnboardingHub.tsx`          | TypeScript wire contracts for Onboarding Blueprint, Tenant Status, AGC Readiness, Airlock Readiness, Domain Verification, and Proposal Preflight.                                                                                                                                                                        |
| `frontend/app/lib/api.ts`                   | `#2088` | `axios`, `frontend/app/types/api.ts`                                                                       | `frontend/app/components/OnboardingHub.tsx`                                     | Typed client helpers (`fetchOnboardingBlueprint`, `fetchOnboardingStatus`, `verifyOnboardingDomain`, `preflightOnboardingProposal`) sending `Authorization` + `X-Tenant-ID`.                                                                                                                                             |
| `frontend/app/components/OnboardingHub.tsx` | `#2088` | `frontend/app/lib/api.ts`, `frontend/app/types/api.ts`                                                     | `frontend/app/page.tsx`, `frontend/__tests__/components/OnboardingHub.test.tsx` | Interactive 4-stage Onboarding Hub UI with RBAC-aware controls (viewer role disabling), session-keyed remounting, orphaned-token revocation, stale-result clearing, 256-char detail caps, and disclosure-safe AGC + Ingestion Airlock status cards.                                                                      |
| `frontend/app/page.tsx`                     | `#2088` | `frontend/app/components/OnboardingHub.tsx`                                                                | Next.js production UI                                                           | Adds the `Onboarding` tab alongside `Visualization`, `Metrics`, and `Assets`.                                                                                                                                                                                                                                            |
| `scripts/ingest_grac_data.py`               | `#2084` | `src/ingestion/*`                                                                                          | Operators, batch ingestion jobs                                                 | CLI runner for ingesting local NDJSON/JSON files or API feeds through the Ingestion Airlock.                                                                                                                                                                                                                             |
| `scripts/fardb_onboard.py`                  | `#2088` | `src/onboarding/*`                                                                                         | Developers, operators, AI agents                                                | Unified onboarding CLI: `--inspect`, `--seed-principals` (with readiness gate, 64-char principal limit guard, and printed env exports), `--verify-domain`, and `--agent-preflight`.                                                                                                                                      |
| `mcp_server.py`                             | `#2084` | `src/ingestion/connectors/mcp_connector.py`, `src/ingestion/pipeline.py`                                   | MCP clients / AI agents                                                         | Exposes airlock-gated ingestion tools over MCP without bypassing security or quarantine invariants.                                                                                                                                                                                                                      |

### 3.5 Test Suites Covering These Changes

| Test File                                                                                                        |   PR    | Coverage Scope                                                                                                                                                                                                       |
| :--------------------------------------------------------------------------------------------------------------- | :-----: | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `tests/unit/ingestion/test_security_gate.py`                                                                     | `#2084` | Fail-closed security gate, payload limits, injection/control-char rejection                                                                                                                                          |
| `tests/unit/ingestion/test_packet_listener.py`                                                                   | `#2084` | Bounded NDJSON/batch framing                                                                                                                                                                                         |
| `tests/unit/ingestion/test_normalizer.py`                                                                        | `#2084` | Float-free canonical normalization                                                                                                                                                                                   |
| `tests/unit/ingestion/test_entity_resolver.py`                                                                   | `#2084` | Deterministic entity resolution                                                                                                                                                                                      |
| `tests/unit/ingestion/test_quarantine_ledger.py`                                                                 | `#2084` | SHA-256 hash chain integrity, tamper detection, spool reload                                                                                                                                                         |
| `tests/unit/ingestion/test_connectors_and_mcp.py`                                                                | `#2084` | API connector, MCP connector, and `mcp_server.py` airlock integration                                                                                                                                                |
| `tests/integration/test_grac_ingestion_end_to_end.py`                                                            | `#2084` | End-to-end dirty-data ingestion airlock flow                                                                                                                                                                         |
| `tests/unit/test_relationship_projection.py` & `tests/integration/test_financial_relationship_vertical_slice.py` | `#2085` | ADR 0015 ambiguous shared-edge guard and financial vertical slice                                                                                                                                                    |
| `tests/unit/api/test_tenant_isolation_ingestion_assertions.py`                                                   | `#2086` | Cross-tenant denial (HTTP, WebSocket, supersession), blank JWT `tenant_id` rejection, tenant-scoped idempotency, disabled-mode parity                                                                                |
| `tests/unit/ingestion/test_airlock_staging_outbox.py`                                                            | `#2087` | `airlock_staging_items` DDL/constraints, pure outbox planner, SQLite `BEGIN IMMEDIATE` triggers, `AuthorityContext` separation, canonical metadata allowlist, `idempotent_ack` crash recovery + proposition matching |
| `tests/unit/onboarding/test_onboarding_core.py`                                                                  | `#2088` | Bootstrap inspection, URL scheme validation, principal seeding, domain verification, AGC redaction, agent preflight                                                                                                  |
| `tests/unit/api/test_onboarding_router.py`                                                                       | `#2088` | `/api/onboarding/*` RBAC, `TenantContext`, fail-closed `AuthoritativeGraphUnavailableError`, airlock cache & sanitized logging                                                                                       |
| `tests/unit/api/test_ingestion_staging_outbox_routes.py` | `#2090` | `/api/ingestion/staging*` lifecycle, RBAC, separation of duties, immutable metadata binding, SQLite URL isolation & PostgreSQL verify-only path |
| `tests/unit/api/test_rebuild_and_quarantine_tenant_ownership.py` & `tests/integration/test_rebuild_job_list_contract.py` | `#2091` | Rebuild job & quarantine row-level `tenant_id` ownership, Stage 5C guards, `v1`/`v2` hash-chain compat, PG18 ledger/migration parity |
| `frontend/__tests__/components/OnboardingHub.test.tsx` & `frontend/__tests__/app/page.test.tsx`                  | `#2088` | Onboarding Hub rendering, RBAC disabling, airlock readiness badge, tab navigation                                                                                                                                    |

---

## 4. Subsystem Walkthroughs & Design Contracts

### 4.1 GRAC Dirty-Data Ingestion Airlock (`#2084`)

- **Core Principle:** Untrusted external payloads (webhooks, scraped filings, MCP tool outputs, batch NDJSON) **never** write raw bytes or unvalidated records directly into `grac.v1`.
- **Pipeline Stages:** `security.py` (byte/control-char/signature checks) → `packet_listener.py` (bounded framing) → `normalizer.py` (canonical, float-free fields) → `entity_resolver.py` (deterministic entity mapping) → `quarantine.py` (SHA-256 hash-chained ledger for rejected/escalated items).
- **Quarantine Ledger:** Every quarantined item is chained to the previous entry's `head_sha256` with a monotonic `total_sequence`. `verify_chain()` recomputes the full chain and fails closed if tampered.

### 4.2 Shared-Edge Legacy Overlay Guard (`#2085`, ADR 0015)

- **Core Principle:** In `src/logic/relationship_projection.py`, when projecting governed assertions alongside legacy overlay edges, any ambiguous shared-edge scope raises a fail-closed error instead of silently overwriting or picking a non-deterministic edge.
- **Dependent Docs:** [ADR 0015](adr/0015-shared-edge-legacy-overlay.md) and [GRAC v1 Contract](governance/governed-relationship-assertion-contract-v1.md).

### 4.3 Tenant Isolation Parity (`#2086`)

- **Request-Level Enforcement:** Every authenticated route in `api/routers/ingestion.py` (batches, NDJSON stream, quarantine, WebSocket) and `api/routers/assertions.py` (propose, decisions, supersessions) requires `TenantContext` via `get_tenant_context` and verifies cross-tenant access via `require_tenant_access`.
- **Single-Pass JWT Claim Validation:** `api/auth.py` now decodes and validates JWTs once via `_decode_token_claims`. If a token carries a `tenant_id` claim that is blank or non-string, HTTP (`get_current_user`), WebSocket, and supersession proposal-token auth all reject it fail-closed with `401`. When `TENANT_ISOLATION_ENFORCED=true`, missing tenant context on supersession proposer tokens returns `403` and increments `record_auth_access_denied("tenant_boundary")`.
- **Idempotency Scoping:** `ingestion_idempotency_store` keys actor idempotency records by `(tenant_id, username)` so identical keys from different tenants cannot collide or leak responses.

### 4.4 ADR 0014 Durable `airlock_*` Staging Tables & Two-Step Outbox (`#2087`)

- **Zero Coupling to `grac.v1`:** `AirlockStagingItemORM` binds to a dedicated `AirlockBase` metadata registry (`airlock_staging_items`, composite PK `(tenant_id, staging_id)`) with **zero foreign keys** into `relationship_*` tables.
- **Metadata-Only Enforcement:** `serialize_payload_metadata()` enforces a strict fail-closed allowlist (`ALLOWED_PAYLOAD_METADATA_KEYS`), requires keys to already be canonical (no whitespace/case drift), rejects binary bytes and non-finite floats (`allow_nan=False`), bounds string length and nesting depth (≤4), and enforces an exact compact JSON byte budget.
- **Pure I/O-Free Outbox Planner (`outbox_emitter.py`):**
  - `derive_deterministic_assertion_id(tenant_id, delivery_key)` derives an RFC 9562 UUIDv8 assertion ID deterministically from `(tenant_id, delivery_key)`.
  - `validate_reviewer_separation(proposer_actor_id, reviewer_actor_id)` enforces `proposer != reviewer`.
  - `plan_two_step_emission(...)` returns one of `"emit_and_ack"`, `"idempotent_ack"`, or `"already_emitted"`.
- **Crash-Safe Two-Step Emission (`staging_repository.py`):**
  - Holds the staging row write lock (`BEGIN IMMEDIATE` on SQLite / `FOR UPDATE` on PostgreSQL) across Step 1 (`graph_repo.propose(...)` + mandatory durable `commit_graph()`) and Step 2 (updating staging row to `EMITTED`).
  - On crash recovery (`plan.action == "idempotent_ack"`), verifies both actor binding **and full proposition equivalence** against the existing graph assertion (`_verify_proposition_match`), and invokes `commit_graph()` before acknowledging staging as `EMITTED`.
- **Dialect Parity:** SQLite installs local immutability triggers automatically; PostgreSQL rejects runtime DDL fail-closed (hosted DDL remains governed by `supabase/ledgers/coordination/migrations/` per ADR 0009/0010).

### 4.5 FarDb-GRAC-AGC Unified Onboarding Stack (`#2088`)

- **4-Plane Architecture:**
  1. **Environment & Principal Bootstrap (`src/onboarding/bootstrap.py`):** Validates `DATABASE_URL` / `ASSET_GRAPH_DATABASE_URL` / `POSTGRES_URL` (rejecting the `sqlite:///./...` pitfall and malformed `postgresql:`/`postgres:` schemes), `SECRET_KEY`, and `TENANT_ISOLATION_ENFORCED`; gates principal seeding in staging/production behind `--allow-production-bootstrap` and enforces `proposer != reviewer`.
  2. **Domain & Proposal Preflight (`src/onboarding/domain_onboarding.py`):** Verifies registered domain adapters (`financial`, `human_resources`) and runs dry-run GRAC proposal validation (strict UTC timestamps, integer confidence, separation of duties) without mutating the ledger.
  3. **Protected-Disclosure AGC Boundary (`src/onboarding/agc_boundary.py`):** Evaluates public RFC 8785 JCS v2 canonicalization readiness via `JCSAttestationEnvelopeVerifier` with `proprietary_details_redacted=True`. In `api/routers/onboarding.py`, if `get_graph()` raises `AuthoritativeGraphUnavailableError`, the endpoint **fails closed** (`certificate_status="failed"`, `deterministic_canonicalization_ready=False`) and never substitutes sample data.
  4. **Agent Preflight (`src/onboarding/agent_preflight.py`):** Emits a machine-readable JSON task-entry brief matching [docs/agent-task-entry.md](agent-task-entry.md).
- **Disclosure-Safe Ingestion Airlock Readiness:** `GET /api/onboarding/status` checks `get_shared_quarantine_ledger()` through a fingerprint-keyed TTL cache and exposes **only** `chain_valid`, `total_sequence`, and `payloads_and_digests_redacted: true` (omitting all raw payloads, receipts, and digests).
- **Frontend (`OnboardingHub.tsx`):** Rendered under the `Onboarding` tab in `frontend/app/page.tsx`. Sends `Authorization` + `X-Tenant-ID` (enabled in `api/cors_policy.py`), disables mutating controls for `viewer`-only sessions, revokes orphaned tokens on tenant/user switches, and clears stale preflight results.

---

## 5. Operator, Developer & AI Agent Runbook

### 5.1 Environment Inspection & Local Bootstrap (CLI)

> **SQLite URL Pitfall:** Never use `sqlite:///./dev.db` — `api/database.py` resolves that to `/dev.db`. Use `sqlite:dev.db`, `sqlite:///:memory:`, or `sqlite:////abs/path/dev.db`.

```bash
export DATABASE_URL="sqlite:dev.db"
export SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
export TENANT_ISOLATION_ENFORCED="true"

# 1. Inspect environment readiness (prints zero secret values)
python3 scripts/fardb_onboard.py --inspect

# 2. Seed distinct proposer & reviewer principals for a tenant
export ONBOARD_PROPOSER_PASSWORD="<strong-proposer-password>"
export ONBOARD_REVIEWER_PASSWORD="<strong-reviewer-password>"
python3 scripts/fardb_onboard.py --inspect --seed-principals --tenant-id tenant_alpha
unset ONBOARD_PROPOSER_PASSWORD ONBOARD_REVIEWER_PASSWORD

# 3. Verify a domain adapter contract
python3 scripts/fardb_onboard.py --verify-domain financial

# 4. Generate an AI agent task-entry preflight brief (JSON)
python3 scripts/fardb_onboard.py --agent-preflight --task-summary "Implement feature X" --json
```

### 5.2 API Endpoints Quick Reference

| Endpoint                                                     | Auth & Tenant Scope                                        | Purpose                                                                                         |
| :----------------------------------------------------------- | :--------------------------------------------------------- | :---------------------------------------------------------------------------------------------- |
| `GET /api/onboarding/blueprint`                              | Public (`no-store`, `nosniff`)                             | Static 4-stage onboarding blueprint, contract versions (`grac.v1`, `v2`), role separation guide |
| `GET /api/onboarding/status`                                 | JWT + `X-Tenant-ID`                                        | Live tenant readiness, RBAC capabilities, disclosure-safe AGC & Ingestion Airlock summaries     |
| `POST /api/onboarding/domains/{domain_id}/verify`            | JWT (`analyst`/`admin`/`rebuild_operator`) + `X-Tenant-ID` | Verify registered domain adapter contract readiness                                             |
| `POST /api/onboarding/proposals/preflight`                   | JWT (`analyst`/`admin`/`rebuild_operator`) + `X-Tenant-ID` | Dry-run validate a GRAC proposal payload without mutating `grac.v1`                             |
| `POST /api/ingestion/batches` / `POST /api/ingestion/stream` | JWT + `X-Tenant-ID`                                        | Submit structured/NDJSON payloads through the fail-closed Ingestion Airlock                     |
| `GET /api/ingestion/quarantine`                              | JWT + `X-Tenant-ID`                                        | Inspect strictly tenant-scoped quarantine ledger metadata & chain status                        |
| `POST /api/ingestion/staging` / `GET /api/ingestion/staging` / `GET /api/ingestion/staging/{staging_id}` | JWT (proposer RBAC) + `X-Tenant-ID` | Stage and inspect tenant-scoped ADR 0014 `airlock_staging_items` |
| `POST /api/ingestion/staging/{staging_id}/decision` | JWT (operator/acceptor/retractor RBAC) + `X-Tenant-ID` | Apply `approve`, `reject`, `revoke`, or `supersede` enforcing `proposer != reviewer` |
| `POST /api/ingestion/staging/{delivery_key}/emit` | JWT (proposer RBAC) + `X-Tenant-ID` | Execute idempotent two-step outbox handoff into `grac.v1` `Proposed` with immutable metadata verification |
| `POST /api/graph/rebuild` / `GET /api/graph/rebuild/jobs` / `POST /api/graph/rebuild/jobs/{job_id}/cancel` | JWT (operator RBAC) + `X-Tenant-ID` | Trigger, inspect, list, and cancel tenant-owned rebuild jobs |

### 5.3 Focused Verification Test Commands

```bash
# 1. Ingestion Airlock & ADR 0014 Staging Outbox
pytest tests/unit/ingestion/ tests/integration/test_grac_ingestion_end_to_end.py -v

# 2. ADR 0015 Shared-Edge Legacy Overlay Guard
pytest tests/unit/test_relationship_projection.py tests/integration/test_financial_relationship_vertical_slice.py -v

# 3. Tenant Isolation Parity, Airlock Staging Routes & Row-Level Tenant Ownership
pytest tests/unit/api/test_tenant_isolation_ingestion_assertions.py \
       tests/unit/api/test_ingestion_staging_outbox_routes.py \
       tests/unit/api/test_rebuild_and_quarantine_tenant_ownership.py \
       tests/integration/test_rebuild_job_list_contract.py -v

# 4. FarDb-GRAC-AGC Onboarding (Backend + Frontend)
pytest tests/unit/onboarding/test_onboarding_core.py tests/unit/api/test_onboarding_router.py -v
cd frontend && npm test -- OnboardingHub.test.tsx page.test.tsx
```

---

## 6. Related Authoritative Documents

- [Enterprise Readiness Index](enterprise-readiness-index.md)
- [Agent Task Entry Route](agent-task-entry.md)
- [ADR 0008: Governed Relationship Assertion Contract](adr/0008-governed-relationship-assertion-contract.md)
- [ADR 0013: Domain Adapter SDK Contract](adr/0013-domain-adapter-sdk-contract.md)
- [ADR 0014: Ingestion Airlock Staging Boundary](adr/0014-ingestion-airlock-staging-boundary.md)
- [ADR 0015: Shared-Edge Legacy Overlay](adr/0015-shared-edge-legacy-overlay.md)
- [Claims and Truth Policy](strategy/claims-and-truth-policy.md)
