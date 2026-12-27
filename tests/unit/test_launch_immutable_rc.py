"""Fail-closed unit and negative-control tests for scripts/launch_immutable_rc.py."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from scripts.launch_immutable_rc import (
    ImmutableLaunchError,
    run_preflight,
    validate_descriptor_structure,
    validate_environment_and_digests,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
IMMUTABLE_COMPOSE = REPO_ROOT / "docker-compose.immutable-rc.yml"

APPROVED = {
    "api": "sha256:" + "1" * 64,
    "migrate": "sha256:" + "2" * 64,
    "frontend": "sha256:" + "3" * 64,
}


def _base_env(bindings_file: Path) -> dict[str, str]:
    return {
        "FARDB_API_IMAGE": APPROVED["api"],
        "FARDB_MIGRATION_IMAGE": APPROVED["migrate"],
        "FARDB_FRONTEND_IMAGE": APPROVED["frontend"],
        "DATABASE_URL": "postgresql://fardb_login_auth:secret@db.internal:5432/fardb_auth",
        "ASSET_GRAPH_DATABASE_URL": "postgresql://fardb_login_graph:secret@db.internal:5432/fardb_graph",
        "COORDINATION_DATABASE_URL": "postgresql://fardb_login_coordination:secret@db.internal:5432/fardb_coord",
        "MIGRATION_DATABASE_URL": "postgresql://migration_owner:secret@db.internal:5432/fardb_auth",
        "MIGRATION_ASSET_GRAPH_DATABASE_URL": "postgresql://migration_owner:secret@db.internal:5432/fardb_graph",
        "MIGRATION_COORDINATION_DATABASE_URL": "postgresql://migration_owner:secret@db.internal:5432/fardb_coord",
        "FARDB_POSTGRES_TARGET_BINDINGS_FILE": str(bindings_file),
    }


def _make_bindings_file(tmp_path: Path, mode: int = 0o600) -> Path:
    p = tmp_path / "target-bindings.json"
    p.write_text("{}", encoding="utf-8")
    os.chmod(p, mode)
    return p


def test_standalone_immutable_descriptor_passes_preflight(tmp_path: Path) -> None:
    """Positive control: valid approved digests, PG URLs, mode-0600 bindings, and separate roles pass."""
    bindings = _make_bindings_file(tmp_path)
    env = _base_env(bindings)
    resolved = run_preflight(IMMUTABLE_COMPOSE, APPROVED, env, inspect_image=lambda ref: ref)
    assert resolved == APPROVED


def test_rejects_mutable_tag_and_unapproved_digest(tmp_path: Path) -> None:
    """Negative controls: mutable tag, valid-syntax unapproved digest, and loaded ID mismatch must fail."""
    bindings = _make_bindings_file(tmp_path)

    env_mutable = _base_env(bindings)
    env_mutable["FARDB_API_IMAGE"] = "fardb-api:rc2-build1"
    with pytest.raises(ImmutableLaunchError, match="exact sha256"):
        validate_environment_and_digests(env_mutable, APPROVED, inspect_image=lambda ref: ref)

    env_wrong = _base_env(bindings)
    env_wrong["FARDB_API_IMAGE"] = "sha256:" + "f" * 64
    with pytest.raises(ImmutableLaunchError, match="does not match approved digest"):
        validate_environment_and_digests(env_wrong, APPROVED, inspect_image=lambda ref: ref)

    env_ok = _base_env(bindings)
    with pytest.raises(ImmutableLaunchError, match="loaded Docker image ID mismatch"):
        validate_environment_and_digests(env_ok, APPROVED, inspect_image=lambda _ref: "sha256:" + "9" * 64)


def test_rejects_malicious_pull_override(tmp_path: Path) -> None:
    """Negative control: FARDB_IMAGE_PULL_POLICY override must fail closed."""
    bindings = _make_bindings_file(tmp_path)
    env = _base_env(bindings)
    env["FARDB_IMAGE_PULL_POLICY"] = "always"
    with pytest.raises(ImmutableLaunchError, match="pull_policy|PULL_POLICY"):
        validate_environment_and_digests(env, APPROVED, inspect_image=lambda ref: ref)


def test_rejects_omitted_or_sqlite_database_urls(tmp_path: Path) -> None:
    """Negative controls: omitted URL or SQLite URL must fail closed without logging secrets."""
    bindings = _make_bindings_file(tmp_path)

    env_missing = _base_env(bindings)
    env_missing.pop("DATABASE_URL")
    with pytest.raises(ImmutableLaunchError, match="DATABASE_URL is required"):
        validate_environment_and_digests(env_missing, APPROVED, inspect_image=lambda ref: ref)

    env_sqlite = _base_env(bindings)
    env_sqlite["ASSET_GRAPH_DATABASE_URL"] = "sqlite:////data/fardb.db"
    with pytest.raises(ImmutableLaunchError, match="explicit PostgreSQL scheme"):
        validate_environment_and_digests(env_sqlite, APPROVED, inspect_image=lambda ref: ref)


def test_rejects_shared_migration_and_runtime_principal_and_bad_bindings_mode(tmp_path: Path) -> None:
    """Negative controls: shared migration/runtime DB user and non-0600 target bindings must fail."""
    bindings = _make_bindings_file(tmp_path)
    env = _base_env(bindings)
    env["MIGRATION_DATABASE_URL"] = "postgresql://fardb_login_auth:secret@db.internal:5432/fardb_auth"
    with pytest.raises(ImmutableLaunchError, match="separate PostgreSQL principals"):
        validate_environment_and_digests(env, APPROVED, inspect_image=lambda ref: ref)

    bad_bindings = _make_bindings_file(tmp_path, mode=0o644)
    env2 = _base_env(bad_bindings)
    with pytest.raises(ImmutableLaunchError, match="mode 0600"):
        validate_environment_and_digests(env2, APPROVED, inspect_image=lambda ref: ref)


def test_rejects_tlpt_service_disallowed_profile_and_build_block() -> None:
    """Negative controls: unexpected TLPT service, disallowed profile, missing pull_policy=never, or build block."""
    doc = yaml.safe_load(IMMUTABLE_COMPOSE.read_text(encoding="utf-8"))
    validate_descriptor_structure(doc)

    doc_tlpt = yaml.safe_load(IMMUTABLE_COMPOSE.read_text(encoding="utf-8"))
    doc_tlpt["services"]["tlpt-api"] = {"image": APPROVED["api"], "pull_policy": "never"}
    with pytest.raises(ImmutableLaunchError, match="unexpected service"):
        validate_descriptor_structure(doc_tlpt)

    doc_prof = yaml.safe_load(IMMUTABLE_COMPOSE.read_text(encoding="utf-8"))
    doc_prof["services"]["api"]["profiles"] = ["tlpt"]
    with pytest.raises(ImmutableLaunchError, match="disallowed profile"):
        validate_descriptor_structure(doc_prof)

    doc_build = yaml.safe_load(IMMUTABLE_COMPOSE.read_text(encoding="utf-8"))
    doc_build["services"]["api"]["build"] = {"context": "."}
    with pytest.raises(ImmutableLaunchError, match="must not define a build block"):
        validate_descriptor_structure(doc_build)

    doc_pull = yaml.safe_load(IMMUTABLE_COMPOSE.read_text(encoding="utf-8"))
    doc_pull["services"]["api"]["pull_policy"] = "missing"
    with pytest.raises(ImmutableLaunchError, match="pull_policy: never"):
        validate_descriptor_structure(doc_pull)
