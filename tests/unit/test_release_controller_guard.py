"""Focused unit tests for scripts/release_controller_guard.py."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.release_controller_guard import (
    TrustBoundaryError,
    build_qualification_manifest,
    normalize_canonical_origin,
    validate_approved_ref,
    validate_full_sha,
    validate_repository_slug,
    validate_run_id,
    validate_sha256_digest,
    verify_protected_target_url,
    verify_qualification_manifest,
)

pytestmark = pytest.mark.unit

_CANDIDATE_SHA = "a" * 40
_CONTROLLER_SHA = "b" * 40
_OTHER_SHA = "c" * 40
_REPO = "DashFin-FarDb/financial-asset-relationship-db"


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


def test_validate_full_sha_rejects_short_sha_branches_and_tags() -> None:
    """Only full 40-char hexadecimal SHAs pass."""
    assert validate_full_sha("A" * 40) == "a" * 40
    for bad_sha in ("", "abc1234", "a" * 39, "a" * 41, "g" * 40, "main", "v1.2.3", "HEAD"):
        with pytest.raises(TrustBoundaryError):
            validate_full_sha(bad_sha)


def test_validate_run_id_and_repository_slug() -> None:
    """Run IDs must be positive integers distinct from current run; repo slugs must be owner/repo."""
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


def test_validate_sha256_digest() -> None:
    """Digests must match canonical sha256:<64-hex>."""
    valid = "sha256:" + "0123456789abcdef" * 4
    assert validate_sha256_digest(valid) == valid
    for bad_digest in ("", "md5:" + "a" * 32, "sha256:" + "a" * 63, "sha256:" + "z" * 64):
        with pytest.raises(TrustBoundaryError):
            validate_sha256_digest(bad_digest)


def test_verify_protected_target_url_blocks_override_and_normalizes_origin() -> None:
    """Caller base_url may omit or canonically match the secret; any override fails closed."""
    assert (
        verify_protected_target_url("https://staging.example.test:443/", None, require_https=True)
        == "https://staging.example.test"
    )
    assert (
        verify_protected_target_url(
            "https://staging.example.test",
            "https://staging.example.test/",
            require_https=True,
        )
        == "https://staging.example.test"
    )
    with pytest.raises(TrustBoundaryError):
        verify_protected_target_url(
            "https://staging.example.test",
            "https://attacker.example.test",
            require_https=True,
        )
    with pytest.raises(TrustBoundaryError):
        verify_protected_target_url("", "https://attacker.example.test", require_https=True)
    assert normalize_canonical_origin("http://staging.example.test", require_https=True) is None
    assert normalize_canonical_origin("https://user:pass@staging.example.test") is None
    assert normalize_canonical_origin("https://staging.example.test/api") is None


def test_qualification_manifest_roundtrip_and_tamper_detection(tmp_path: Path) -> None:
    """Manifest verifies exact provenance and fails closed on tampering, replay, symlinks, or bad version."""
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()
    (evidence_dir / "docs-readiness.json").write_text('{"status":"passed"}\n', encoding="utf-8")
    (evidence_dir / "hardening-tier-output.json").write_text(
        '{"status":"passed","tier":"P0"}\n',
        encoding="utf-8",
    )

    manifest = build_qualification_manifest(
        candidate_sha=_CANDIDATE_SHA,
        controller_sha=_CONTROLLER_SHA,
        repository=_REPO,
        qualifying_run_id="424242",
        hardening_tier="P0",
        strict_rc_gate=True,
        gate_outcomes={"persistence": "success", "restart": "success"},
        evidence_dir=evidence_dir,
        evidence_files=["docs-readiness.json", "hardening-tier-output.json"],
    )
    manifest_path = evidence_dir / "candidate-qualification.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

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
    assert verified["strict_approval_eligible"] is True

    # Mismatch candidate SHA -> fail closed
    with pytest.raises(TrustBoundaryError, match="candidate_sha"):
        verify_qualification_manifest(
            manifest_path,
            evidence_dir=evidence_dir,
            expected_candidate_sha=_OTHER_SHA,
            expected_controller_sha=_CONTROLLER_SHA,
            expected_repository=_REPO,
            expected_run_id="424242",
            expected_digest=manifest["manifest_digest"],
            expected_hardening_tier="P0",
        )

    # Mismatch controller SHA -> fail closed
    with pytest.raises(TrustBoundaryError, match="controller_sha"):
        verify_qualification_manifest(
            manifest_path,
            evidence_dir=evidence_dir,
            expected_candidate_sha=_CANDIDATE_SHA,
            expected_controller_sha=_OTHER_SHA,
            expected_repository=_REPO,
            expected_run_id="424242",
            expected_digest=manifest["manifest_digest"],
            expected_hardening_tier="P0",
        )

    # Mismatch repository -> fail closed
    with pytest.raises(TrustBoundaryError, match="repository"):
        verify_qualification_manifest(
            manifest_path,
            evidence_dir=evidence_dir,
            expected_candidate_sha=_CANDIDATE_SHA,
            expected_controller_sha=_CONTROLLER_SHA,
            expected_repository="evil/fork",
            expected_run_id="424242",
            expected_digest=manifest["manifest_digest"],
            expected_hardening_tier="P0",
        )

    # Mismatch run ID -> fail closed
    with pytest.raises(TrustBoundaryError, match="qualifying_run_id"):
        verify_qualification_manifest(
            manifest_path,
            evidence_dir=evidence_dir,
            expected_candidate_sha=_CANDIDATE_SHA,
            expected_controller_sha=_CONTROLLER_SHA,
            expected_repository=_REPO,
            expected_run_id="999999",
            expected_digest=manifest["manifest_digest"],
            expected_hardening_tier="P0",
        )

    # Mismatch digest -> fail closed
    with pytest.raises(TrustBoundaryError, match="digest"):
        verify_qualification_manifest(
            manifest_path,
            evidence_dir=evidence_dir,
            expected_candidate_sha=_CANDIDATE_SHA,
            expected_controller_sha=_CONTROLLER_SHA,
            expected_repository=_REPO,
            expected_run_id="424242",
            expected_digest="sha256:" + "0" * 64,
            expected_hardening_tier="P0",
        )

    # Unsupported manifest version -> fail closed
    bad_ver = dict(manifest, manifest_version="99")
    bad_ver_path = evidence_dir / "bad-ver.json"
    bad_ver_path.write_text(json.dumps(bad_ver), encoding="utf-8")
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

    # Tampered underlying file -> fail closed even if manifest_digest matches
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

    # Symlinked evidence file -> fail closed
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    symlink_file = evidence_dir / "docs-readiness.json"
    symlink_file.unlink()
    symlink_file.symlink_to(outside)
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
