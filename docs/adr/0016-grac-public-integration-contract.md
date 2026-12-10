# ADR 0016: Public GRAC Integration Contract and Protected-Disclosure Boundary

## Status

Accepted

## Date

2026-12-10

## Context

Downstream verification and research tooling (including private `DashFin-FarDb/agc-grac` measurement harnesses) currently reaches into `DashFin-FarDb/financial-asset-relationship-db` through two ad-hoc mechanisms:

1. Sibling-directory `sys.path` injection (`measurement/_fardb_paths.py`) importing **46 AST touchpoints** (44 symbol imports + 2 ORM module imports) across `src.governance.*`, `src.logic.*`, and private `src.data.*` internals.
2. A frozen vendored snapshot (`control/vendor/fardb-d6bca276/`, 7 files pinned prior to [ADR 0015](./0015-shared-edge-legacy-overlay.md)) used by `control/adapter.py` for historical Gate 1–6 evidence.

In addition, the root `financial-asset-relationship-db/pyproject.toml` declares 30+ application dependencies (`gradio`, `boto3`, `plotly`, `pandas`, `yfinance`, `fastapi`, `mcp`, `redis`, `sentry-sdk`, etc.). Installing the root distribution merely to consume the GRAC v1 contract would pull heavyweight application dependencies into isolated verification environments.

## Decision

FarDb establishes a **minimal, explicitly versioned public integration contract** maintained within this repository without creating a third repository:

1. **Runtime Public Contract Surface (`src/grac_contract/`):**
   - `src.grac_contract` (`CONTRACT_API_VERSION = "1.0.0"`, `GRAC_SCHEMA_VERSION = "grac.v1"`): pure domain types (`Assertion`, `AssertionEvent`, `AssertionProposal`, `AuthorityContext`, `EvidenceLink`, `EvidenceRecord`, `LifecycleState`, `PredicateSpec`, `ProjectionSpec`, `resolve_state`) and pure projection entry points (`ProjectRequest`, `project`). Importing `src.grac_contract` performs **zero database connections**, **zero SQLAlchemy ORM imports**, and **zero FastAPI initialization**.
   - `src.grac_contract.ports`: typed `GracAssertionPort` protocol, `RelationshipAssertionRepository`, and request DTOs (`RegisterEvidenceRequest`, `RepositoryTransitionRequest`, `PersistProjectionRequest`).
   - `src.grac_contract.testkit`: `open_grac_test_store(database_url)` context manager encapsulating all internal SQLite/PostgreSQL engine, ORM, and schema-verification mechanics (SQLite local DDL only when enabled; PostgreSQL strictly verify-only per [ADR 0009](./0009-postgresql-migration-ledger-and-drift-contract.md) and [ADR 0010](./0010-historical-receipt-evidence-and-target-ledger-profiles.md)).
   - `src.grac_contract.agc`: disclosure-safe `AlgebraicCertificateVerifier` plugin protocol, `AGCCertificationSummary(proprietary_details_redacted=True)`, and `validate_disclosure_safe_summary()`.
2. **Separately Installable Lightweight Distribution (`packages/fardb-grac-contract/`):**
   - Maintained inside this repository as `fardb-grac-contract==1.0.0` with **`dependencies = []`** (zero mandatory third-party dependencies; optional `[store]` and `[postgres]` extras).
   - Supports editable installation for local development (`pip install -e packages/fardb-grac-contract`) and immutable commit-pinned installation for reproducible experiments (`pip install "fardb-grac-contract @ git+https://github.com/DashFin-FarDb/financial-asset-relationship-db.git@<COMMIT_SHA>#subdirectory=packages/fardb-grac-contract"`).
3. **Unidirectional Dependency & Protected-Disclosure Boundary:**
   - `financial-asset-relationship-db` **never** imports private AGC packages, algebraic certificate internals, or raw proof payloads ([Claims and Truth Policy](../strategy/claims-and-truth-policy.md)).
   - External AGC verifiers integrate unidirectionally by implementing `AlgebraicCertificateVerifier` and emitting only redacted `AGCCertificationSummary` objects (`proprietary_details_redacted=True`).
4. **Immutability of Historical Gate 1–6 Evidence:**
   - `agc-grac/control/vendor/fardb-d6bca276` remains **frozen and untouched** across all integration PRs so original Gate 1–6 experimental evidence stays independently reproducible.

## 46/46 Cross-Repo AST Touchpoint Traceability Matrix

Every cross-repo import identified in the Graphify combined workspace graph (`44` symbol imports + `2` ORM module imports across 4 `agc-grac/measurement/*.py` files) is explicitly accounted for below:

| Tier | Disposition | Unique Targets | Call Sites | Target Symbols / Modules | Public Contract Replacement |
| :--- | :--- | :---: | :---: | :--- | :--- |
| **Tier 1** | `PUBLIC_INTERFACE` | 10 | 26 | `Assertion`, `AssertionEvent`, `AssertionProposal`, `AuthorityContext`, `EvidenceLink`, `EvidenceRecord`, `LifecycleState`, `PredicateSpec`, `ProjectionSpec`, `resolve_state` | `src.grac_contract` (`__all__`) |
| **Tier 2** | `PUBLIC_INTERFACE` | 2 | 8 | `ProjectRequest`, `project` | `src.grac_contract` (`__all__`) |
| **Tier 3** | `PORT_ADAPTER` | 4 | 6 | `RelationshipAssertionRepository`, `RegisterEvidenceRequest`, `RepositoryTransitionRequest`, `PersistProjectionRequest` | `src.grac_contract.ports` (`GracAssertionPort` + DTOs) |
| **Tier 4** | `ENCAPSULATED_TESTKIT` / `ELIMINATED` | 8 | 6 | `src.data.base.Base`, `src.data.db_models`, `src.data.relationship_assertion_db_models`, `configure_sqlite_engine`, `create_session_factory`, `init_db`, `ensure_relationship_assertion_schema`, `verify_relationship_assertion_schema` | **Not exported.** Encapsulated inside `src.grac_contract.testkit.open_grac_test_store()` |

Breakdown by consumer file (46 total):
- `measurement/db_grac_agc_harness.py`: 21 touchpoints (7 Tier 1, 2 Tier 2, 4 Tier 3, 8 Tier 4 encapsulated)
- `measurement/multi_predicate_benchmark.py`: 8 touchpoints (6 Tier 1, 2 Tier 2)
- `measurement/pg18_live_corpus_proof.py`: 8 touchpoints (3 Tier 1, 2 Tier 2, 2 Tier 3, 1 Tier 4 encapsulated)
- `measurement/staged_agc_grac_benchmark.py`: 9 touchpoints (7 Tier 1, 2 Tier 2)

## Consequences

### Positive
- Smallest sufficient public contract: 12 pure symbols + 1 repository port + 1 testkit context manager + 1 disclosure-safe AGC verifier protocol (zero ORM/table leakage).
- Clean isolated installation in `<2s` with zero heavyweight dependencies.
- Eliminates all 44 unbound Python cross-repo imports in Graphify once the 4 harnesses migrate.

### Negative
- `packages/fardb-grac-contract/fardb_grac_contract/` and `src/grac_contract/` must keep version and AGC summary schema in lockstep; enforced automatically by `tests/unit/test_grac_contract_public_api.py`.

## References
- [ADR 0008: Governed Relationship Assertion Contract](./0008-governed-relationship-assertion-contract.md)
- [ADR 0009: PostgreSQL Migration Ledger and Drift Contract](./0009-postgresql-migration-ledger-and-drift-contract.md)
- [ADR 0010: Historical Receipt Evidence and Target Ledger Profiles](./0010-historical-receipt-evidence-and-target-ledger-profiles.md)
- [ADR 0015: Shared-Edge Legacy Overlay](./0015-shared-edge-legacy-overlay.md)
- [Claims and Truth Policy](../strategy/claims-and-truth-policy.md)
