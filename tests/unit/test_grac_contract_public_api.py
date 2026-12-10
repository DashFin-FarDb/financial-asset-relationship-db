"""Contract, boundary, packaging, and disclosure tests for ADR 0016 (src/grac_contract)."""

from __future__ import annotations

import importlib
import subprocess
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import src.grac_contract as grac_contract
import src.grac_contract.agc as grac_agc
import src.grac_contract.ports as grac_ports
import src.grac_contract.testkit as grac_testkit

REPO_ROOT = Path(__file__).resolve().parents[2]
STANDALONE_PKG_ROOT = REPO_ROOT / "packages" / "fardb-grac-contract"
UTC = timezone.utc


class TestGracContractPublicSurface:
    """Verify explicit public API, versioning, and zero private ORM/app leakage."""

    @staticmethod
    def test_explicit_public_exports_and_versions() -> None:
        """src.grac_contract exposes only the documented smallest sufficient pure contract."""
        assert grac_contract.CONTRACT_API_VERSION == "1.0.0"
        assert grac_contract.GRAC_SCHEMA_VERSION == "grac.v1"
        assert grac_contract.ATTESTATION_VERSION == "v2"
        expected = {
            "ATTESTATION_VERSION",
            "Assertion",
            "AssertionEvent",
            "AssertionProposal",
            "AuthorityContext",
            "CONTRACT_API_VERSION",
            "EvidenceLink",
            "EvidenceRecord",
            "GRAC_SCHEMA_VERSION",
            "LifecycleState",
            "PredicateSpec",
            "ProjectRequest",
            "ProjectionSpec",
            "SUPPORTED_IMPORT_PATHS",
            "project",
            "resolve_state",
        }
        assert set(grac_contract.__all__) == expected
        for name in expected:
            assert hasattr(grac_contract, name)

        # Ensure private ORM/DB symbols are NOT exported on the root contract.
        forbidden = {
            "Base",
            "db_models",
            "relationship_assertion_db_models",
            "configure_sqlite_engine",
            "create_session_factory",
            "init_db",
            "ensure_relationship_assertion_schema",
            "verify_relationship_assertion_schema",
        }
        assert forbidden.isdisjoint(set(grac_contract.__all__))

    @staticmethod
    def test_import_has_no_implicit_db_or_fastapi_side_effects() -> None:
        """Importing src.grac_contract in a fresh interpreter loads neither SQLAlchemy ORM nor FastAPI."""
        script = (
            "import sys; import src.grac_contract as gc; "
            "assert gc.CONTRACT_API_VERSION == '1.0.0'; "
            "loaded = set(sys.modules); "
            "assert 'fastapi' not in loaded, 'fastapi must not be imported'; "
            "assert 'sqlalchemy' not in loaded, 'sqlalchemy must not be imported'; "
            "assert 'src.data.db_models' not in loaded, 'private ORM must not be imported'; "
            "assert 'api.main' not in loaded, 'api.main must not be imported'; "
            "print('CLEAN_IMPORT_OK')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        assert "CLEAN_IMPORT_OK" in proc.stdout

    @staticmethod
    def test_standalone_distribution_has_zero_mandatory_dependencies() -> None:
        """packages/fardb-grac-contract/pyproject.toml must remain lightweight with zero mandatory deps."""
        pyproject_path = STANDALONE_PKG_ROOT / "pyproject.toml"
        assert pyproject_path.is_file()
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        project_cfg = data["project"]
        assert project_cfg["name"] == "fardb-grac-contract"
        assert project_cfg["version"] == grac_contract.CONTRACT_API_VERSION
        assert project_cfg["dependencies"] == []
        assert "store" in project_cfg["optional-dependencies"]
        assert "postgres" in project_cfg["optional-dependencies"]


class TestGracContractTestkitAndPorts:
    """Verify Tier 3 port conformance and Tier 4 encapsulated store lifecycle."""

    @staticmethod
    def test_open_grac_test_store_sqlite_roundtrip(tmp_path: Path) -> None:
        """open_grac_test_store initializes SQLite GRAC v1 cleanly and satisfies GracAssertionPort."""
        db_url = f"sqlite:///{(tmp_path / 'grac_contract.db').as_posix()}"
        now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

        with grac_testkit.open_grac_test_store(db_url) as store:
            assert store.dialect == "sqlite"
            assert store.schema_verified is True
            with store.session() as (sess, repo):
                assert isinstance(repo, grac_ports.GracAssertionPort)
                proposal = grac_contract.AssertionProposal(
                    assertion_id="01950000-0000-8000-8000-000000000001",
                    predicate_id="financial.bond.issuer_reference@1",
                    subject_id="BOND_CONTRACT_1",
                    object_id="EQ_ISSUER_1",
                    method_id="contract_test@1",
                    proposition="BOND_CONTRACT_1 is issued by EQ_ISSUER_1",
                    effective_from=now,
                )
                ctx = grac_contract.AuthorityContext(
                    actor_id="proposer_contract",
                    roles=frozenset({"proposer"}),
                    policy_version="grac.v1",
                )
                assertion, event = repo.propose(proposal, ctx)
                sess.commit()
                assert assertion.assertion_id == proposal.assertion_id
                assert event.to_state == "Proposed"

                reloaded = repo.get_as_of(proposal.assertion_id, known_at=datetime(2099, 1, 1, tzinfo=UTC))
                assert reloaded is not None
                assert reloaded.state == "Proposed"

    @staticmethod
    def test_open_grac_test_store_postgresql_never_runs_ddl(monkeypatch: pytest.MonkeyPatch) -> None:
        """PostgreSQL stores are strictly verify-only and never invoke init_db or ensure_* DDL."""
        ddl_called = False
        verify_called = False
        disposed = False

        def _forbid_ddl(_engine: object) -> None:
            nonlocal ddl_called
            ddl_called = True

        def _record_verify(_engine: object) -> None:
            nonlocal verify_called
            verify_called = True

        def _record_dispose() -> None:
            nonlocal disposed
            disposed = True

        fake_engine = SimpleNamespace(dispose=_record_dispose)
        monkeypatch.setattr(grac_testkit, "create_engine_from_url", lambda _url: fake_engine)
        monkeypatch.setattr(grac_testkit, "init_db", _forbid_ddl)
        monkeypatch.setattr(grac_testkit, "ensure_relationship_assertion_schema", _forbid_ddl)
        monkeypatch.setattr(grac_testkit, "verify_relationship_assertion_schema", _record_verify)
        monkeypatch.setattr(grac_testkit, "create_session_factory", lambda _engine: lambda: None)

        with grac_testkit.open_grac_test_store("postgresql+psycopg2://user@localhost:5432/graph") as store:
            assert store.dialect == "postgresql"
            assert store.schema_verified is True

        assert ddl_called is False
        assert verify_called is True
        assert disposed is True


class TestGracContractDisclosureAndStandaloneParity:
    """Verify protected-disclosure validator and standalone fardb_grac_contract parity."""

    @staticmethod
    def test_disclosure_validator_accepts_redacted_and_rejects_leaks() -> None:
        """Positive and negative protected-disclosure tests for AGCCertificationSummary."""
        safe = grac_agc.AGCCertificationSummary(
            verifier_id="agc.plugin.test.v1",
            mode="external_agc_plugin",
            attestation_version=grac_contract.ATTESTATION_VERSION,
            contract_version=grac_contract.GRAC_SCHEMA_VERSION,
            deterministic_canonicalization_ready=True,
            certificate_status="plugin_verified",
            proprietary_details_redacted=True,
            disclosure_policy_ref=grac_agc.DISCLOSURE_POLICY_REF,
            diagnostics=("External AGC verifier passed with proprietary details redacted.",),
        )
        assert grac_agc.validate_disclosure_safe_summary(safe) is safe

        leaky_digest = grac_agc.AGCCertificationSummary(
            verifier_id="agc.plugin.test.v1",
            mode="external_agc_plugin",
            attestation_version="v2",
            contract_version="grac.v1",
            deterministic_canonicalization_ready=True,
            certificate_status="plugin_verified",
            proprietary_details_redacted=True,
            disclosure_policy_ref=grac_agc.DISCLOSURE_POLICY_REF,
            diagnostics=(f"raw digest {'a' * 64} leaked",),
        )
        with pytest.raises(ValueError, match="protected-disclosure policy"):
            grac_agc.validate_disclosure_safe_summary(leaky_digest)

        leaky_ip = grac_agc.AGCCertificationSummary(
            verifier_id="agc.plugin.test.v1",
            mode="external_agc_plugin",
            attestation_version="v2",
            contract_version="grac.v1",
            deterministic_canonicalization_ready=True,
            certificate_status="plugin_verified",
            proprietary_details_redacted=True,
            disclosure_policy_ref=grac_agc.DISCLOSURE_POLICY_REF,
            diagnostics=("Internal semiring monomial expansion details",),
        )
        with pytest.raises(ValueError, match="protected-disclosure policy"):
            grac_agc.validate_disclosure_safe_summary(leaky_ip)

    @staticmethod
    def test_standalone_package_parity_and_runtime_loader(monkeypatch: pytest.MonkeyPatch) -> None:
        """Standalone fardb_grac_contract matches src.grac_contract versions and loads runtime cleanly."""
        monkeypatch.syspath_prepend(str(STANDALONE_PKG_ROOT))
        standalone = importlib.import_module("fardb_grac_contract")
        assert standalone.CONTRACT_API_VERSION == grac_contract.CONTRACT_API_VERSION
        assert standalone.GRAC_SCHEMA_VERSION == grac_contract.GRAC_SCHEMA_VERSION
        assert standalone.ATTESTATION_VERSION == grac_contract.ATTESTATION_VERSION
        assert standalone.DISCLOSURE_POLICY_REF == grac_agc.DISCLOSURE_POLICY_REF

        bundle = standalone.load_fardb_contract(
            fardb_root=REPO_ROOT,
            include_ports=True,
            include_testkit=True,
            include_agc=True,
        )
        assert bundle.api_version == "1.0.0"
        assert bundle.contract is grac_contract
        assert bundle.ports is grac_ports
        assert bundle.testkit is grac_testkit
        assert bundle.agc is grac_agc
