"""Focused unit tests for scripts/release_controller_guard.py and its split modules."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.release_controller_guard import (
    TrustBoundaryError,
    build_hosted_release_manifest,
    build_qualification_manifest,
    compute_manifest_digest,
    normalize_canonical_origin,
    parse_strict_bool,
    validate_approved_ref,
    validate_candidate_evidence_filename,
    validate_full_sha,
    validate_path_within_root,
    validate_repository_slug,
    validate_run_id,
    validate_sha256_digest,
    verify_protected_target_url,
    verify_qualification_manifest,
    verify_seed_artifact_payload,
    verify_seed_run_metadata,
)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
GUARD_SCRIPT = REPO_ROOT / "scripts" / "release_controller_guard.py"

_CANDIDATE_SHA = "a" * 40
_CONTROLLER_SHA = "b" * 40
_OTHER_SHA = "c" * 40
_REPO = "DashFin-FarDb/financial-asset-relationship-db"
_PASSING_GATES = {
    "persistence": "success",
    "restart": "success",
    "recovery": "success",
    "api": "success",
    "security": "success",
    "docs": "success",
    "hardening_tier": "success",
}


def _create_evidence_fixture(tmp_path: Path) -> tuple[Path, Path, dict]:
    """Create a fresh passing candidate evidence directory and manifest on disk."""
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()
    (evidence_dir / "docs-readiness.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (evidence_dir / "hardening-tier-output.json").write_text(
        '{"status":"passed","tier":"P0"}\n',
        encoding="utf-8",
    )
    (evidence_dir / "results-persistence-1.xml").write_text(
        '<testsuite tests="1" failures="0" errors="0"/>\n',
        encoding="utf-8",
    )
    manifest = build_qualification_manifest(
        candidate_sha=_CANDIDATE_SHA,
        controller_sha=_CONTROLLER_SHA,
        repository=_REPO,
        qualifying_run_id="424242",
        hardening_tier="P0",
        strict_rc_gate=True,
        gate_outcomes=_PASSING_GATES,
        evidence_dir=evidence_dir,
        evidence_files=["docs-readiness.json", "hardening-tier-output.json", "results-persistence-1.xml"],
    )
    manifest_path = evidence_dir / "candidate-qualification.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return evidence_dir, manifest_path, manifest


def _create_hosted_workspace(tmp_path: Path) -> tuple[Path, Path, dict]:
    """Create a fresh hosted-verify workspace with valid candidate and hosted evidence files."""
    ws = tmp_path / "ws"
    cand_dir = ws / "candidate-evidence"
    cand_dir.mkdir(parents=True)
    (ws / "readiness-output.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (ws / "db-authz-output.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (cand_dir / "docs-readiness.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (cand_dir / "hardening-tier-output.json").write_text('{"status":"passed","tier":"P0"}\n', encoding="utf-8")
    (cand_dir / "results-persistence-1.xml").write_text('<testsuite tests="1" failures="0"/>\n', encoding="utf-8")

    cand_manifest = build_qualification_manifest(
        candidate_sha=_CANDIDATE_SHA,
        controller_sha=_CONTROLLER_SHA,
        repository=_REPO,
        qualifying_run_id="5001",
        hardening_tier="P0",
        strict_rc_gate=True,
        gate_outcomes=_PASSING_GATES,
        evidence_dir=cand_dir,
        evidence_files=["docs-readiness.json", "hardening-tier-output.json", "results-persistence-1.xml"],
    )
    (cand_dir / "candidate-qualification.json").write_text(json.dumps(cand_manifest), encoding="utf-8")
    return ws, cand_dir, cand_manifest


def test_validate_approved_ref_accepts_main_and_rejects_branches_tags_and_empty() -> None:
    """Only explicitly approved refs (default refs/heads/main) pass."""
    assert validate_approved_ref("refs/heads/main") == "refs/heads/main"
    for bad_ref in (
        "",
        "main",
        "refs/heads/feature",
        "refs/tags/v1.0.0",
        "refs/pull/123/merge",
        "refs/heads/main-evil",
    ):
        with pytest.raises(TrustBoundaryError):
            validate_approved_ref(bad_ref)


def test_cli_validate_ref_explicit_allowed_replaces_default() -> None:
    """Passing --allowed on CLI replaces refs/heads/main instead of appending to it."""
    rejected = subprocess.run(
        [sys.executable, str(GUARD_SCRIPT), "validate-ref", "--ref", "refs/heads/main", "--allowed", "refs/heads/rel"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rejected.returncode == 1
    accepted = subprocess.run(
        [sys.executable, str(GUARD_SCRIPT), "validate-ref", "--ref", "refs/heads/rel", "--allowed", "refs/heads/rel"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert accepted.returncode == 0


def test_validate_full_sha_run_id_repo_digest_and_bool() -> None:
    """Core scalar validators reject short SHAs, bad run IDs, bad slugs, bad digests, and non-boolean strings."""
    assert validate_full_sha("A" * 40) == "a" * 40
    for bad_sha in ("", "abc1234", "a" * 39, "a" * 41, "g" * 40, "main", "v1.2.3"):
        with pytest.raises(TrustBoundaryError):
            validate_full_sha(bad_sha)

    assert validate_run_id("123456", current_run_id="999999") == "123456"
    with pytest.raises(TrustBoundaryError):
        validate_run_id("123456", current_run_id="123456")
    for bad_run in ("", "0", "-1", "abc", "123abc"):
        with pytest.raises(TrustBoundaryError):
            validate_run_id(bad_run)

    assert validate_repository_slug(_REPO) == _REPO
    for bad_repo in ("", "no-slash", "a/b/c", "../evil"):
        with pytest.raises(TrustBoundaryError):
            validate_repository_slug(bad_repo)

    valid_digest = "sha256:" + "0123456789abcdef" * 4
    assert validate_sha256_digest(valid_digest) == valid_digest
    for bad_digest in ("", "md5:" + "a" * 32, "sha256:" + "a" * 63, "sha256:" + "z" * 64):
        with pytest.raises(TrustBoundaryError):
            validate_sha256_digest(bad_digest)

    assert parse_strict_bool("true") is True
    assert parse_strict_bool("FALSE") is False
    for bad_bool in ("", "yes", "1", "0", "tru"):
        with pytest.raises(TrustBoundaryError):
            parse_strict_bool(bad_bool)


def test_verify_protected_target_url_blocks_override_and_normalizes_origin() -> None:
    """Caller base_url may omit or canonically match the secret; any override fails closed."""
    assert (
        verify_protected_target_url("https://staging.example.test:443/", None, require_https=True)
        == "https://staging.example.test"
    )
    assert (
        verify_protected_target_url("https://staging.example.test", "https://staging.example.test/", require_https=True)
        == "https://staging.example.test"
    )
    with pytest.raises(TrustBoundaryError):
        verify_protected_target_url("https://staging.example.test", "https://attacker.example.test", require_https=True)
    with pytest.raises(TrustBoundaryError):
        verify_protected_target_url("", "https://attacker.example.test", require_https=True)
    assert normalize_canonical_origin("http://staging.example.test", require_https=True) is None
    assert normalize_canonical_origin("https://user:pass@staging.example.test") is None
    assert normalize_canonical_origin("https://staging.example.test/api") is None


def test_validate_candidate_evidence_filename_enforces_flat_allowed_inventory(tmp_path: Path) -> None:
    """Only flat mandatory JSON files and results-*.xml are permitted; separators, traversal, and other types fail."""
    assert validate_candidate_evidence_filename("docs-readiness.json") == "docs-readiness.json"
    assert validate_candidate_evidence_filename("hardening-tier-output.json") == "hardening-tier-output.json"
    assert validate_candidate_evidence_filename("results-persistence-1.xml") == "results-persistence-1.xml"

    for bad_name in (
        "",
        "sub/results-persistence-1.xml",
        r"sub\results-persistence-1.xml",
        "../docs-readiness.json",
        "evil.py",
        "notes.txt",
        "candidate-qualification.json",
    ):
        with pytest.raises(TrustBoundaryError):
            validate_candidate_evidence_filename(bad_name)

    # Omitting a mandatory candidate file (hardening-tier-output.json) fails build
    ev = tmp_path / "ev"
    ev.mkdir()
    (ev / "docs-readiness.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    with pytest.raises(TrustBoundaryError, match="Missing mandatory candidate evidence files"):
        build_qualification_manifest(
            candidate_sha=_CANDIDATE_SHA,
            controller_sha=_CONTROLLER_SHA,
            repository=_REPO,
            qualifying_run_id="424242",
            hardening_tier="P0",
            strict_rc_gate=True,
            gate_outcomes=_PASSING_GATES,
            evidence_dir=ev,
            evidence_files=["docs-readiness.json"],
        )


def test_qualification_manifest_roundtrip_never_claims_strict_eligibility(tmp_path: Path) -> None:
    """Candidate manifest verifies cleanly, stays preliminary, and never claims strict_approval_eligible=true."""
    evidence_dir, manifest_path, manifest = _create_evidence_fixture(tmp_path)
    verified = verify_qualification_manifest(
        manifest_path,
        evidence_dir=evidence_dir,
        expected_candidate_sha=_CANDIDATE_SHA,
        expected_controller_sha=_CONTROLLER_SHA,
        expected_repository=_REPO,
        expected_run_id="424242",
        expected_digest=manifest["manifest_digest"],
        expected_hardening_tier="P0",
    )
    assert verified["strict_approval_eligible"] is False
    assert verified["candidate_gates_passed"] is True
    assert verified["evidence_class"] == "preliminary_candidate_qualification"


@pytest.mark.parametrize(
    ("override_key", "override_val", "expected_match"),
    [
        ("expected_candidate_sha", _OTHER_SHA, "candidate_sha"),
        ("expected_controller_sha", _OTHER_SHA, "controller_sha"),
        ("expected_repository", "evil/fork", "repository"),
        ("expected_run_id", "999999", "qualifying_run_id"),
        ("expected_digest", "sha256:" + "0" * 64, "digest"),
    ],
)
def test_qualification_manifest_rejects_identity_mismatches(
    tmp_path: Path,
    override_key: str,
    override_val: str,
    expected_match: str,
) -> None:
    """Every identity axis in verify_qualification_manifest fails closed independently."""
    evidence_dir, manifest_path, manifest = _create_evidence_fixture(tmp_path)
    kwargs = {
        "evidence_dir": evidence_dir,
        "expected_candidate_sha": _CANDIDATE_SHA,
        "expected_controller_sha": _CONTROLLER_SHA,
        "expected_repository": _REPO,
        "expected_run_id": "424242",
        "expected_digest": manifest["manifest_digest"],
        "expected_hardening_tier": "P0",
        override_key: override_val,
    }
    with pytest.raises(TrustBoundaryError, match=expected_match):
        verify_qualification_manifest(manifest_path, **kwargs)


def test_qualification_manifest_rejects_unsupported_version(tmp_path: Path) -> None:
    """Unsupported manifest_version fails closed on a fresh fixture."""
    evidence_dir, _, manifest = _create_evidence_fixture(tmp_path)
    bad_ver_path = evidence_dir / "bad-ver.json"
    bad_ver_path.write_text(json.dumps(dict(manifest, manifest_version="99")), encoding="utf-8")
    with pytest.raises(TrustBoundaryError, match="manifest_version"):
        verify_qualification_manifest(
            bad_ver_path,
            evidence_dir=evidence_dir,
            expected_candidate_sha=_CANDIDATE_SHA,
            expected_controller_sha=_CONTROLLER_SHA,
            expected_repository=_REPO,
            expected_run_id="424242",
            expected_digest=manifest["manifest_digest"],
            expected_hardening_tier="P0",
        )


def test_qualification_manifest_rejects_tampered_file(tmp_path: Path) -> None:
    """Tampered underlying evidence file fails closed on a fresh fixture."""
    evidence_dir, manifest_path, manifest = _create_evidence_fixture(tmp_path)
    (evidence_dir / "docs-readiness.json").write_text('{"status":"passed","tampered":true}\n', encoding="utf-8")
    with pytest.raises(TrustBoundaryError, match="file digest mismatch"):
        verify_qualification_manifest(
            manifest_path,
            evidence_dir=evidence_dir,
            expected_candidate_sha=_CANDIDATE_SHA,
            expected_controller_sha=_CONTROLLER_SHA,
            expected_repository=_REPO,
            expected_run_id="424242",
            expected_digest=manifest["manifest_digest"],
            expected_hardening_tier="P0",
        )


def test_qualification_manifest_rejects_missing_file_with_bounded_error(tmp_path: Path) -> None:
    """Missing evidence file raises bounded TrustBoundaryError rather than raw FileNotFoundError."""
    evidence_dir, manifest_path, manifest = _create_evidence_fixture(tmp_path)
    (evidence_dir / "docs-readiness.json").unlink()
    with pytest.raises(TrustBoundaryError, match="missing"):
        verify_qualification_manifest(
            manifest_path,
            evidence_dir=evidence_dir,
            expected_candidate_sha=_CANDIDATE_SHA,
            expected_controller_sha=_CONTROLLER_SHA,
            expected_repository=_REPO,
            expected_run_id="424242",
            expected_digest=manifest["manifest_digest"],
            expected_hardening_tier="P0",
        )


def test_qualification_manifest_rejects_symlinked_evidence_file(tmp_path: Path) -> None:
    """Symlinked evidence file fails closed on a fresh fixture."""
    evidence_dir, manifest_path, manifest = _create_evidence_fixture(tmp_path)
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    target = evidence_dir / "docs-readiness.json"
    target.unlink()
    target.symlink_to(outside)
    with pytest.raises(TrustBoundaryError, match="Symlink"):
        verify_qualification_manifest(
            manifest_path,
            evidence_dir=evidence_dir,
            expected_candidate_sha=_CANDIDATE_SHA,
            expected_controller_sha=_CONTROLLER_SHA,
            expected_repository=_REPO,
            expected_run_id="424242",
            expected_digest=manifest["manifest_digest"],
            expected_hardening_tier="P0",
        )


@pytest.mark.parametrize("failed_gate", ["security", "docs"])
def test_qualification_manifest_records_failed_mandatory_gate_diagnostics_and_rejects_verify(
    tmp_path: Path,
    failed_gate: str,
) -> None:
    """Failed mandatory gates (including docs) emit failed diagnostics and fail strict verification."""
    evidence_dir = tmp_path / "ev"
    evidence_dir.mkdir()
    (evidence_dir / "docs-readiness.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (evidence_dir / "hardening-tier-output.json").write_text('{"status":"passed"}\n', encoding="utf-8")

    diag_manifest = build_qualification_manifest(
        candidate_sha=_CANDIDATE_SHA,
        controller_sha=_CONTROLLER_SHA,
        repository=_REPO,
        qualifying_run_id="424242",
        hardening_tier="P0",
        strict_rc_gate=True,
        gate_outcomes={**_PASSING_GATES, failed_gate: "failure"},
        evidence_dir=evidence_dir,
        evidence_files=["docs-readiness.json", "hardening-tier-output.json"],
    )
    assert diag_manifest["evidence_class"] == "failed_candidate_diagnostic"
    assert diag_manifest["candidate_gates_passed"] is False
    assert diag_manifest["strict_approval_eligible"] is False
    diag_path = evidence_dir / f"diag-{failed_gate}.json"
    diag_path.write_text(json.dumps(diag_manifest), encoding="utf-8")
    with pytest.raises(TrustBoundaryError, match="mandatory candidate gates"):
        verify_qualification_manifest(
            diag_path,
            evidence_dir=evidence_dir,
            expected_candidate_sha=_CANDIDATE_SHA,
            expected_controller_sha=_CONTROLLER_SHA,
            expected_repository=_REPO,
            expected_run_id="424242",
            expected_digest=diag_manifest["manifest_digest"],
            expected_hardening_tier="P0",
        )


def test_qualification_manifest_rejects_forged_strict_eligibility_even_with_matching_digest(tmp_path: Path) -> None:
    """Forging strict_approval_eligible=True with a recomputed digest fails closed."""
    evidence_dir, _, manifest = _create_evidence_fixture(tmp_path)
    forged = dict(manifest, strict_approval_eligible=True)
    forged["manifest_digest"] = compute_manifest_digest(forged)
    forged_path = evidence_dir / "forged-eligible.json"
    forged_path.write_text(json.dumps(forged), encoding="utf-8")
    with pytest.raises(TrustBoundaryError, match="strict_approval_eligible"):
        verify_qualification_manifest(
            forged_path,
            evidence_dir=evidence_dir,
            expected_candidate_sha=_CANDIDATE_SHA,
            expected_controller_sha=_CONTROLLER_SHA,
            expected_repository=_REPO,
            expected_run_id="424242",
            expected_digest=forged["manifest_digest"],
            expected_hardening_tier="P0",
        )


def test_cli_rejects_duplicate_gate_outcome_invalid_bool_and_root_escape(tmp_path: Path) -> None:
    """CLI rejects duplicate --gate-outcome keys, malformed booleans, and paths escaping --root."""
    ev_dir = tmp_path / "ev"
    ev_dir.mkdir()
    (ev_dir / "docs-readiness.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (ev_dir / "hardening-tier-output.json").write_text('{"status":"passed"}\n', encoding="utf-8")

    dup = subprocess.run(
        [
            sys.executable,
            str(GUARD_SCRIPT),
            "build-manifest",
            "--root",
            str(tmp_path),
            "--output",
            "ev/m.json",
            "--evidence-dir",
            "ev",
            "--candidate-sha",
            _CANDIDATE_SHA,
            "--controller-sha",
            _CONTROLLER_SHA,
            "--repository",
            _REPO,
            "--run-id",
            "100",
            "--hardening-tier",
            "P0",
            "--strict-rc-gate",
            "true",
            "--gate-outcome",
            "persistence=success",
            "--gate-outcome",
            "persistence=failure",
            "--file",
            "docs-readiness.json",
            "--file",
            "hardening-tier-output.json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dup.returncode == 1
    assert "Duplicate --gate-outcome" in dup.stderr

    bad_bool = subprocess.run(
        [
            sys.executable,
            str(GUARD_SCRIPT),
            "build-manifest",
            "--root",
            str(tmp_path),
            "--output",
            "ev/m.json",
            "--evidence-dir",
            "ev",
            "--candidate-sha",
            _CANDIDATE_SHA,
            "--controller-sha",
            _CONTROLLER_SHA,
            "--repository",
            _REPO,
            "--run-id",
            "100",
            "--hardening-tier",
            "P0",
            "--strict-rc-gate",
            "maybe",
            "--file",
            "docs-readiness.json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_bool.returncode == 1
    assert "explicitly 'true' or 'false'" in bad_bool.stderr

    with pytest.raises(TrustBoundaryError, match="escapes allowed root"):
        validate_path_within_root("/etc/passwd", root=tmp_path, label="manifest")


def test_hosted_release_manifest_passes_clean_inventory_and_stays_non_qualifying(tmp_path: Path) -> None:
    """Clean hosted workspace hashes JUnit XMLs and stays non-qualifying until external gate."""
    ws, _, cand_manifest = _create_hosted_workspace(tmp_path)
    bundle = build_hosted_release_manifest(
        workspace_dir=ws,
        candidate_sha=_CANDIDATE_SHA,
        controller_sha=_CONTROLLER_SHA,
        repository=_REPO,
        qualifying_run_id="5001",
        target_environment="release-evidence",
        candidate_qualification_digest=cand_manifest["manifest_digest"],
        hardening_tier="P0",
        all_gates_passed=True,
    )
    assert bundle["bundle_complete"] is True
    assert bundle["all_gates_passed"] is True
    assert bundle["strict_approval_eligible"] is False
    assert bundle["evidence_class"] == "hosted_verification_pending_external_gate"
    assert "candidate-evidence/results-persistence-1.xml" in bundle["hosted_bundle_files"]


@pytest.mark.parametrize(
    ("bad_digest", "expected_err"),
    [
        ("", "invalid_or_missing_candidate_qualification_digest"),
        ("not-a-digest", "invalid_or_missing_candidate_qualification_digest"),
        ("sha256:" + "0" * 64, "candidate_qualification_digest_mismatch"),
    ],
)
def test_hosted_release_manifest_rejects_missing_malformed_or_mismatched_candidate_digest(
    tmp_path: Path,
    bad_digest: str,
    expected_err: str,
) -> None:
    """Missing, malformed, or mismatched candidate_qualification_digest marks hosted bundle incomplete."""
    ws, _, _ = _create_hosted_workspace(tmp_path)
    bundle = build_hosted_release_manifest(
        workspace_dir=ws,
        candidate_sha=_CANDIDATE_SHA,
        controller_sha=_CONTROLLER_SHA,
        repository=_REPO,
        qualifying_run_id="5001",
        target_environment="release-evidence",
        candidate_qualification_digest=bad_digest,
        hardening_tier="P0",
        all_gates_passed=True,
    )
    assert bundle["bundle_complete"] is False
    assert bundle["all_gates_passed"] is False
    assert bundle["evidence_class"] == "failed_diagnostic_evidence"
    assert expected_err in bundle["inventory_errors"]


def test_hosted_release_manifest_detects_tampered_mandatory_candidate_file(tmp_path: Path) -> None:
    """Tampering an already-hashed mandatory file (docs-readiness.json) fails candidate cross-check."""
    ws, cand_dir, cand_manifest = _create_hosted_workspace(tmp_path)
    (cand_dir / "docs-readiness.json").write_text('{"status":"passed","tampered":true}\n', encoding="utf-8")
    bundle = build_hosted_release_manifest(
        workspace_dir=ws,
        candidate_sha=_CANDIDATE_SHA,
        controller_sha=_CONTROLLER_SHA,
        repository=_REPO,
        qualifying_run_id="5001",
        target_environment="release-evidence",
        candidate_qualification_digest=cand_manifest["manifest_digest"],
        hardening_tier="P0",
        all_gates_passed=True,
    )
    assert bundle["bundle_complete"] is False
    assert bundle["all_gates_passed"] is False
    assert "digest_mismatch:candidate-evidence/docs-readiness.json" in bundle["inventory_errors"]


def test_hosted_release_manifest_rejects_symlink_in_candidate_evidence(tmp_path: Path) -> None:
    """A symlink inside candidate-evidence/ marks hosted bundle incomplete on a fresh fixture."""
    ws, cand_dir, cand_manifest = _create_hosted_workspace(tmp_path)
    external_target = tmp_path / "outside.txt"
    external_target.write_text("outside", encoding="utf-8")
    (cand_dir / "rogue-link.xml").symlink_to(external_target)
    bundle = build_hosted_release_manifest(
        workspace_dir=ws,
        candidate_sha=_CANDIDATE_SHA,
        controller_sha=_CONTROLLER_SHA,
        repository=_REPO,
        qualifying_run_id="5001",
        target_environment="release-evidence",
        candidate_qualification_digest=cand_manifest["manifest_digest"],
        hardening_tier="P0",
        all_gates_passed=True,
    )
    assert bundle["bundle_complete"] is False
    assert bundle["all_gates_passed"] is False
    assert "symlink_in_candidate_evidence:rogue-link.xml" in bundle["inventory_errors"]


def test_hosted_release_manifest_rejects_unexpected_extra_file(tmp_path: Path) -> None:
    """An unlisted extra file inside candidate-evidence/ marks hosted bundle incomplete on a fresh fixture."""
    ws, cand_dir, cand_manifest = _create_hosted_workspace(tmp_path)
    (cand_dir / "rogue-extra.xml").write_text("<testsuite/>\n", encoding="utf-8")
    bundle = build_hosted_release_manifest(
        workspace_dir=ws,
        candidate_sha=_CANDIDATE_SHA,
        controller_sha=_CONTROLLER_SHA,
        repository=_REPO,
        qualifying_run_id="5001",
        target_environment="release-evidence",
        candidate_qualification_digest=cand_manifest["manifest_digest"],
        hardening_tier="P0",
        all_gates_passed=True,
    )
    assert bundle["bundle_complete"] is False
    assert bundle["all_gates_passed"] is False
    assert "unexpected_extra_file:candidate-evidence/rogue-extra.xml" in bundle["inventory_errors"]


def test_qualification_manifest_rejects_whitespace_duplicate_gate_keys_both_orders(tmp_path: Path) -> None:
    """Whitespace-variant duplicate gate keys fail closed in both insertion orders."""
    evidence_dir = tmp_path / "ev"
    evidence_dir.mkdir()
    (evidence_dir / "docs-readiness.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (evidence_dir / "hardening-tier-output.json").write_text('{"status":"passed"}\n', encoding="utf-8")

    for colliding_outcomes in (
        {**_PASSING_GATES, "security": "failure", "security ": "success"},
        {**_PASSING_GATES, "security ": "success", "security": "failure"},
    ):
        with pytest.raises(TrustBoundaryError, match="Duplicate normalized gate outcome key"):
            build_qualification_manifest(
                candidate_sha=_CANDIDATE_SHA,
                controller_sha=_CONTROLLER_SHA,
                repository=_REPO,
                qualifying_run_id="424242",
                hardening_tier="P0",
                strict_rc_gate=True,
                gate_outcomes=colliding_outcomes,
                evidence_dir=evidence_dir,
                evidence_files=["docs-readiness.json", "hardening-tier-output.json"],
            )


def test_verify_seed_run_metadata_and_artifact_payload() -> None:
    """Seed-run helper validates run ID, workflow path, conclusion, branch, controller SHA, revision, and scopes."""
    good_meta = {
        "id": 123456,
        "path": ".github/workflows/relationship-assertion-staging-proof.yml",
        "conclusion": "success",
        "head_branch": "main",
        "head_sha": _CONTROLLER_SHA,
    }
    assert verify_seed_run_metadata(good_meta, expected_run_id="123456") == _CONTROLLER_SHA

    # Missing or mismatched run ID in metadata must fail closed
    missing_id_meta = {k: v for k, v in good_meta.items() if k != "id"}
    with pytest.raises(TrustBoundaryError, match="id mismatch or missing"):
        verify_seed_run_metadata(missing_id_meta, expected_run_id="123456")
    with pytest.raises(TrustBoundaryError, match="id mismatch or missing"):
        verify_seed_run_metadata({**good_meta, "id": 999999}, expected_run_id="123456")

    for bad_key, bad_val in (
        ("path", ".github/workflows/other.yml"),
        ("conclusion", "failure"),
        ("head_branch", "feature"),
        ("head_sha", "short"),
    ):
        with pytest.raises(TrustBoundaryError):
            verify_seed_run_metadata({**good_meta, bad_key: bad_val}, expected_run_id="123456")

    good_artifact = {
        "status": "passed",
        "metadata": {
            "workflow": "relationship-assertion-staging-proof",
            "mode": "seed_and_publish",
            "controller_sha": _CONTROLLER_SHA,
            "deployed_sha": _CANDIDATE_SHA,
            "github_run_id": "123456",
        },
        "evidence": {
            "observed": {
                "revision_hash": "rev-abc123",
                "governed_scopes": ["scope-a"],
            }
        },
    }
    verify_seed_artifact_payload(
        good_artifact,
        expected_deployed_sha=_CANDIDATE_SHA,
        expected_run_id="123456",
        expected_controller_sha=_CONTROLLER_SHA,
    )

    # Empty string revision hash or empty governed scopes must fail closed
    empty_rev = json.loads(json.dumps(good_artifact))
    empty_rev["evidence"]["observed"]["revision_hash"] = ""
    with pytest.raises(TrustBoundaryError, match="revision evidence"):
        verify_seed_artifact_payload(
            empty_rev,
            expected_deployed_sha=_CANDIDATE_SHA,
            expected_run_id="123456",
            expected_controller_sha=_CONTROLLER_SHA,
        )

    empty_scopes = json.loads(json.dumps(good_artifact))
    empty_scopes["evidence"]["observed"]["governed_scopes"] = []
    with pytest.raises(TrustBoundaryError, match="governed-scope"):
        verify_seed_artifact_payload(
            empty_scopes,
            expected_deployed_sha=_CANDIDATE_SHA,
            expected_run_id="123456",
            expected_controller_sha=_CONTROLLER_SHA,
        )
