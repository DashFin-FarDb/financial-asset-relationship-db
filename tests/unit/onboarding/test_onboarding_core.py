"""Unit tests for the pure FarDb-GRAC-AGC onboarding core and CLI."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

import scripts.fardb_onboard as fardb_onboard_cli
from src.data.sample_data import create_sample_database
from src.domain_sdk.financial_adapter import FinancialDomainAdapter
from src.domain_sdk.human_resources_adapter import HumanResourcesDomainAdapter
from src.onboarding import (
    DEFAULT_VERIFIER_ID,
    DISCLOSURE_POLICY_REF,
    REQUIRED_PR_TRIAGE_FIELDS,
    REQUIRED_TASK_BRIEF_FIELDS,
    AGCCertificationSummary,
    JCSAttestationEnvelopeVerifier,
    ProposalPreflightInput,
    evaluate_agent_onboarding,
    get_active_agc_verifier,
    inspect_runtime_environment,
    preflight_assertion_proposal,
    register_agc_verifier,
    reset_agc_verifier,
    seed_separation_of_duties_principals,
    validate_task_brief_text,
    verify_domain_onboarding,
    verify_gnc_contract_file,
)

_HEX64_RE = re.compile(r"[0-9a-f]{64}")
_WORKTREE_ROOT = Path(__file__).resolve().parents[3]


class _FakeExternalAGCVerifier:
    """Test double satisfying AlgebraicCertificateVerifier without proprietary internals."""

    @property
    def verifier_id(self) -> str:
        return "acme.agc_external_plugin.v1"

    def evaluate_graph_readiness(self, graph: Any) -> AGCCertificationSummary:
        has_assets = bool(getattr(graph, "assets", {}))
        return AGCCertificationSummary(
            verifier_id=self.verifier_id,
            mode="external_agc_plugin",
            attestation_version="v2",
            contract_version="grac-v1",
            deterministic_canonicalization_ready=has_assets,
            certificate_status="plugin_verified" if has_assets else "failed",
            proprietary_details_redacted=True,
            disclosure_policy_ref=DISCLOSURE_POLICY_REF,
            diagnostics=("External AGC plug-in readiness verified (redacted).",),
        )


def test_agc_envelope_verifier_passes_and_never_leaks_raw_digests() -> None:
    """Default JCS envelope verifier confirms determinism without exposing 64-hex digests."""
    graph = create_sample_database()
    verifier = JCSAttestationEnvelopeVerifier()
    summary = verifier.evaluate_graph_readiness(graph)

    assert summary.verifier_id == DEFAULT_VERIFIER_ID
    assert summary.deterministic_canonicalization_ready is True
    assert summary.certificate_status == "envelope_verified"
    assert summary.proprietary_details_redacted is True
    for diag in summary.diagnostics:
        assert _HEX64_RE.search(diag) is None


def test_agc_summary_enforces_redaction_invariant_and_plugin_lifecycle() -> None:
    """AGCCertificationSummary rejects proprietary_details_redacted=False and supports plugins."""
    with pytest.raises(ValueError, match="proprietary_details_redacted"):
        AGCCertificationSummary(
            verifier_id="bad",
            mode="jcs_provenance_envelope",
            attestation_version="v2",
            contract_version="grac-v1",
            deterministic_canonicalization_ready=True,
            certificate_status="envelope_verified",
            proprietary_details_redacted=False,  # type: ignore[arg-type]
            disclosure_policy_ref=DISCLOSURE_POLICY_REF,
        )

    plugin = _FakeExternalAGCVerifier()
    try:
        register_agc_verifier(plugin)
        assert get_active_agc_verifier().verifier_id == "acme.agc_external_plugin.v1"
        summary = get_active_agc_verifier().evaluate_graph_readiness(create_sample_database())
        assert summary.mode == "external_agc_plugin"
        assert summary.certificate_status == "plugin_verified"
    finally:
        reset_agc_verifier()
    assert get_active_agc_verifier().verifier_id == DEFAULT_VERIFIER_ID


def test_domain_onboarding_verifies_financial_and_human_resources_adapters() -> None:
    """Both built-in DomainAdapters pass conformance and AGC JCS canonicalization prechecks."""
    fin_receipt = verify_domain_onboarding(FinancialDomainAdapter())
    assert fin_receipt.passed is True
    assert fin_receipt.agc_precheck_status == "digest_verified"
    assert "financial.bond.issuer_reference@1" in fin_receipt.grac_governed_predicates

    hr_receipt = verify_domain_onboarding(HumanResourcesDomainAdapter())
    assert hr_receipt.passed is True
    assert hr_receipt.agc_precheck_status == "digest_verified"
    assert hr_receipt.claim_class == "RESEARCH"
    assert "employee" in hr_receipt.entity_types


def test_preflight_assertion_proposal_enforces_grac_v1_invariants() -> None:
    """Proposal preflight validates registered predicates, confidence rules, and separation of duties."""
    valid_res = preflight_assertion_proposal(
        ProposalPreflightInput(
            assertion_id="grac-v1-test-01",
            predicate_id="financial.bond.issuer_reference@1",
            subject_id="AAPL_BOND_2030",
            object_id="AAPL",
            method_id="bond.issuer_id.resolution@1",
            proposition="AAPL_BOND_2030 issued by AAPL",
            effective_from=datetime(2026, 8, 1, tzinfo=timezone.utc),
            confidence_status="not_assessed",
            proposer_id="analyst_alice",
            intended_acceptor_id="reviewer_bob",
        )
    )
    assert valid_res.valid is True
    assert valid_res.separation_of_duties_ready is True
    assert valid_res.projection_purpose == "financial_graph_current_view"

    # Invariant #12: proposer == acceptor fails closed
    same_principal = preflight_assertion_proposal(
        ProposalPreflightInput(
            assertion_id="grac-v1-test-02",
            predicate_id="financial.bond.issuer_reference@1",
            subject_id="AAPL_BOND_2030",
            object_id="AAPL",
            method_id="bond.issuer_id.resolution@1",
            proposition="Self review attempt",
            effective_from=datetime(2026, 8, 1, tzinfo=timezone.utc),
            proposer_id="analyst_alice",
            intended_acceptor_id="analyst_alice",
        )
    )
    assert same_principal.valid is False
    assert same_principal.separation_of_duties_ready is False
    assert any("Invariant #12" in err for err in same_principal.errors)

    # Invariant #4: stray confidence_bp when confidence_status == 'not_assessed'
    bad_conf = preflight_assertion_proposal(
        ProposalPreflightInput(
            assertion_id="grac-v1-test-03",
            predicate_id="financial.bond.issuer_reference@1",
            subject_id="AAPL_BOND_2030",
            object_id="AAPL",
            method_id="bond.issuer_id.resolution@1",
            proposition="Invalid confidence",
            effective_from=datetime(2026, 8, 1, tzinfo=timezone.utc),
            confidence_status="not_assessed",
            confidence_bp=8000,
        )
    )
    assert bad_conf.valid is False
    assert any("confidence_bp" in err for err in bad_conf.errors)


def test_bootstrap_environment_inspection_and_dual_principal_seeding() -> None:
    """Bootstrap catches the sqlite:///./ pitfall and enforces distinct proposer/reviewer seeding."""
    bad_env = {
        "DATABASE_URL": "sqlite:///./dev.db",
        "SECRET_KEY": "short",
        "ADMIN_USERNAME": "admin",
    }
    bad_report = inspect_runtime_environment(bad_env)
    assert bad_report.ready is False
    assert bad_report.separation_of_duties_configured is False
    assert any(
        item.check_id == "database_url_sqlite_resolver" and item.severity == "fail" for item in bad_report.checks
    )

    good_env = {
        "DATABASE_URL": "sqlite:dev.db",
        "ASSET_GRAPH_DATABASE_URL": "sqlite:asset_graph.db",
        "SECRET_KEY": "s" * 64,
        "ANALYST_USERNAMES": "alice_proposer",
        "REBUILD_OPERATOR_USERNAMES": "bob_reviewer",
        "ENFORCE_TENANT_ISOLATION": "true",
    }
    good_report = inspect_runtime_environment(good_env)
    assert good_report.ready is True
    assert good_report.separation_of_duties_configured is True
    assert good_report.tenant_isolation_enforced is True

    upserted: list[tuple[str, str]] = []

    def fake_hash(pw: str) -> str:
        return f"hashed:{len(pw)}"

    def fake_upsert(*, username: str, hashed_password: str, user_profile: dict[str, Any]) -> None:
        _ = user_profile
        upserted.append((username, hashed_password))

    with pytest.raises(PermissionError, match="ENV=production"):
        seed_separation_of_duties_principals(
            tenant_id="inst_a",
            proposer_username="alice",
            proposer_password="strong-password-123",
            reviewer_username="bob",
            reviewer_password="strong-password-456",
            environment_mode="production",
            hash_password_fn=fake_hash,
            upsert_user_fn=fake_upsert,
        )

    with pytest.raises(ValueError, match="Invariant #12"):
        seed_separation_of_duties_principals(
            tenant_id="inst_a",
            proposer_username="same_user",
            proposer_password="strong-password-123",
            reviewer_username="same_user",
            reviewer_password="strong-password-456",
            hash_password_fn=fake_hash,
            upsert_user_fn=fake_upsert,
        )

    seeded = seed_separation_of_duties_principals(
        tenant_id="inst_a",
        proposer_username="alice_proposer",
        proposer_password="strong-password-123",
        reviewer_username="bob_reviewer",
        reviewer_password="strong-password-456",
        hash_password_fn=fake_hash,
        upsert_user_fn=fake_upsert,
    )
    assert seeded.separation_of_duties_verified is True
    assert seeded.recommended_env_exports == {
        "ANALYST_USERNAMES": "alice_proposer",
        "REBUILD_OPERATOR_USERNAMES": "bob_reviewer",
    }
    assert "TENANT_USER_BINDINGS" not in seeded.recommended_env_exports
    assert len(upserted) == 2


def test_agent_preflight_validates_task_brief_gnc_contract_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Agent preflight validates GNC Phase 2 contract, 11+3 brief fields, and CLI JSON output."""
    gnc_ok, contract_id, err = verify_gnc_contract_file(_WORKTREE_ROOT)
    assert gnc_ok is True, err
    assert contract_id == "gnc.phase2-deterministic-advisory"

    brief_payload = {field: f"Concrete specification for {field}" for field in REQUIRED_TASK_BRIEF_FIELDS}
    for triage_field in REQUIRED_PR_TRIAGE_FIELDS:
        brief_payload[triage_field] = f"Bounded concrete triage analysis for {triage_field}"

    brief_file = tmp_path / "valid_brief.json"
    brief_file.write_text(json.dumps(brief_payload), encoding="utf-8")

    valid_brief = validate_task_brief_text(brief_file.read_text(encoding="utf-8"))
    assert valid_brief.valid is True

    vague_payload = dict(brief_payload)
    vague_payload["Upstream Source"] = "Refactored code"
    vague_res = validate_task_brief_text(json.dumps(vague_payload))
    assert vague_res.valid is False
    assert "Upstream Source" in vague_res.vague_fields

    report = evaluate_agent_onboarding(_WORKTREE_ROOT, brief_path=brief_file)
    assert report.passed is True
    assert report.git_status is not None

    rc = fardb_onboard_cli.main(["domain-check", "--domain", "financial", "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    parsed = json.loads(captured.out)
    assert parsed["passed"] is True


def test_seed_dual_principals_guards_hasher_and_upserter_independently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Providing upsert_user_fn without hash_password_fn must not invoke initialize_schema()."""
    import api.auth
    import api.database

    schema_called = False

    def _fail_initialize_schema() -> None:
        nonlocal schema_called
        schema_called = True
        raise AssertionError("initialize_schema should not be called when upsert_user_fn is provided")

    monkeypatch.setattr(api.database, "initialize_schema", _fail_initialize_schema)
    monkeypatch.setattr(api.auth, "get_password_hash", lambda pw: f"hashed:{pw}")

    recorded: list[str] = []
    result = seed_separation_of_duties_principals(
        tenant_id="tenant_isolated",
        proposer_username="alice_proposer",
        proposer_password="StrongProposerPassword!1",
        reviewer_username="bob_reviewer",
        reviewer_password="StrongReviewerPassword!2",
        environment_mode="development",
        hash_password_fn=None,
        upsert_user_fn=lambda *, username, hashed_password, user_profile: recorded.append(username),
    )
    assert schema_called is False
    assert recorded == ["alice_proposer", "bob_reviewer"]
    assert result.separation_of_duties_verified is True


def test_verify_gnc_contract_file_reports_distinct_import_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing scripts.gnc.schema surfaces a distinct validator-unavailable diagnostic."""
    import builtins

    real_import = builtins.__import__

    def _blocked_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "scripts.gnc.schema":
            raise ImportError("simulated missing gnc schema")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)
    ok, contract_id, err = verify_gnc_contract_file(_WORKTREE_ROOT)
    assert ok is False
    assert contract_id is None
    assert err is not None
    assert err.startswith("GNC contract validator unavailable:")


def test_bootstrap_and_preflight_hardening_invariants() -> None:
    """Verify unsupported DB schemes, POSTGRES_URL fallback, TENANT_ISOLATION_ENFORCED, and strict preflight checks."""
    # Unsupported DB scheme fails readiness
    bad_scheme = inspect_runtime_environment(
        {
            "ENV": "production",
            "DATABASE_URL": "mysql://user:pw@host/db",
            "ASSET_GRAPH_DATABASE_URL": "sqlite:graph.db",
            "SECRET_KEY": "short",
            "TENANT_ISOLATION_ENFORCED": "true",
        }
    )
    assert bad_scheme.ready is False
    check_ids = {item.check_id: item.severity for item in bad_scheme.checks}
    assert check_ids["database_url_unsupported_scheme"] == "fail"
    assert check_ids["secret_key_length"] == "fail"
    assert check_ids["tenant_isolation_posture"] == "pass"

    # POSTGRES_URL fallback is accepted
    pg_fallback = inspect_runtime_environment(
        {
            "ENV": "development",
            "POSTGRES_URL": "postgresql://user:pw@localhost/fardb",
            "ASSET_GRAPH_DATABASE_URL": "sqlite:graph.db",
            "SECRET_KEY": "a" * 32,
        }
    )
    assert pg_fallback.ready is True

    # Non-UTC effective_from, float confidence_bp, and missing acceptor are rejected
    bad_proposal = ProposalPreflightInput(
        assertion_id="grac-v1-bad-01",
        predicate_id="financial.bond.issuer_reference@1",
        subject_id="AAPL_BOND",
        object_id="AAPL",
        method_id="bond.issuer_id.resolution@1",
        proposition="Bond references issuer",
        effective_from=datetime(2026, 8, 1, 0, 0, 0),  # naive non-UTC
        confidence_status="assessed",
        confidence_bp=9000.5,  # type: ignore[arg-type]
        confidence_type="calibrated_probability",
        confidence_method="manual",
        proposer_id="alice",
        intended_acceptor_id=None,
    )
    preflight = preflight_assertion_proposal(bad_proposal)
    assert preflight.valid is False
    assert preflight.separation_of_duties_ready is False
    assert any("UTC" in err for err in preflight.errors)
    assert any("integer" in err for err in preflight.errors)

    # Non-string JSON brief values are rejected
    with pytest.raises(ValueError, match="must be a string"):
        validate_task_brief_text(json.dumps({"Goal": []}))
