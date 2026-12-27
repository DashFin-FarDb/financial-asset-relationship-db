"""Fail-closed unit and no-startup negative-control tests for scripts/launch_immutable_rc.py."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from scripts.launch_immutable_rc import (
    FIXED_BINDINGS_CONTAINER_PATH,
    ImmutableLaunchError,
    NORMAL_LAUNCH_SERVICES,
    run_preflight_and_launch,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
IMMUTABLE_COMPOSE = REPO_ROOT / "docker-compose.immutable-rc.yml"

APPROVED_IMAGES = {
    "api": "sha256:" + "1" * 64,
    "migrate": "sha256:" + "2" * 64,
    "frontend": "sha256:" + "3" * 64,
}


def _manifest() -> dict[str, object]:
    return {
        "descriptor_sha256": hashlib.sha256(IMMUTABLE_COMPOSE.read_bytes()).hexdigest(),
        "images": dict(APPROVED_IMAGES),
        "approved_db_targets": [
            {"host": "db.internal", "port": 5432, "database": "fardb_auth"},
            {"host": "db.internal", "port": 5432, "database": "fardb_graph"},
            {"host": "db.internal", "port": 5432, "database": "fardb_coord"},
        ],
    }


def _make_bindings_file(tmp_path: Path, mode: int = 0o600) -> Path:
    p = tmp_path / "target-bindings.json"
    p.write_text("{}", encoding="utf-8")
    os.chmod(p, mode)
    return p


def _base_env(bindings_file: Path) -> dict[str, str]:
    return {
        "FARDB_API_IMAGE": APPROVED_IMAGES["api"],
        "FARDB_MIGRATION_IMAGE": APPROVED_IMAGES["migrate"],
        "FARDB_FRONTEND_IMAGE": APPROVED_IMAGES["frontend"],
        "DATABASE_URL": "postgresql://fardb_login_auth:secret@db.internal:5432/fardb_auth",
        "ASSET_GRAPH_DATABASE_URL": "postgresql://fardb_login_graph:secret@db.internal:5432/fardb_graph",
        "COORDINATION_DATABASE_URL": "postgresql://fardb_login_coordination:secret@db.internal:5432/fardb_coord",
        "FARDB_TENANT_AUTH_DATABASE_URL": "postgresql://fardb_login_auth:secret@db.internal:5432/fardb_auth",
        "MIGRATION_DATABASE_URL": "postgresql://migration_owner:secret@db.internal:5432/fardb_auth",
        "MIGRATION_ASSET_GRAPH_DATABASE_URL": "postgresql://migration_owner:secret@db.internal:5432/fardb_graph",
        "MIGRATION_COORDINATION_DATABASE_URL": "postgresql://migration_owner:secret@db.internal:5432/fardb_coord",
        "FARDB_POSTGRES_TARGET_BINDINGS_FILE": str(bindings_file),
    }


def _render_valid_yaml(_compose: Path, _env: dict[str, str]) -> str:
    doc = {
        "services": {
            "api": {"image": APPROVED_IMAGES["api"], "pull_policy": "never"},
            "migrate": {
                "image": APPROVED_IMAGES["migrate"],
                "pull_policy": "never",
                "profiles": ["operator"],
                "environment": {"FARDB_POSTGRES_TARGET_BINDINGS_FILE": FIXED_BINDINGS_CONTAINER_PATH},
            },
            "frontend": {"image": APPROVED_IMAGES["frontend"], "pull_policy": "never"},
        }
    }
    return yaml.safe_dump(doc)


def test_valid_manifest_and_rendered_config_launches_only_runtime_services(tmp_path: Path) -> None:
    """Positive control: validated config passes and normal launch targets only (api, frontend)."""
    bindings = _make_bindings_file(tmp_path)
    launch_mock = MagicMock(return_value=0)
    resolved = run_preflight_and_launch(
        IMMUTABLE_COMPOSE,
        _manifest(),
        _base_env(bindings),
        preflight_only=False,
        inspect_image=lambda ref: ref,
        render_compose=_render_valid_yaml,
        launch_fn=launch_mock,
    )
    assert resolved == APPROVED_IMAGES
    assert NORMAL_LAUNCH_SERVICES == ("api", "frontend")
    launch_mock.assert_called_once()


def test_no_startup_on_descriptor_sha_mismatch_or_malformed_render(tmp_path: Path) -> None:
    """Negative controls: tampered descriptor SHA or malformed rendered YAML must block launch."""
    bindings = _make_bindings_file(tmp_path)
    launch_mock = MagicMock(return_value=0)

    bad_manifest = _manifest()
    bad_manifest["descriptor_sha256"] = "0" * 64
    with pytest.raises(ImmutableLaunchError, match="descriptor SHA-256"):
        run_preflight_and_launch(
            IMMUTABLE_COMPOSE,
            bad_manifest,
            _base_env(bindings),
            preflight_only=False,
            inspect_image=lambda ref: ref,
            render_compose=_render_valid_yaml,
            launch_fn=launch_mock,
        )

    with pytest.raises(ImmutableLaunchError, match="malformed rendered compose"):
        run_preflight_and_launch(
            IMMUTABLE_COMPOSE,
            _manifest(),
            _base_env(bindings),
            preflight_only=False,
            inspect_image=lambda ref: ref,
            render_compose=lambda _c, _e: "services: [unclosed",
            launch_fn=launch_mock,
        )
    launch_mock.assert_not_called()


def test_no_startup_on_non_bare_or_unapproved_digest_or_pull_override(tmp_path: Path) -> None:
    """Negative controls: OCI tag/registry ref, wrong digest, loaded ID mismatch, or pull override block launch."""
    bindings = _make_bindings_file(tmp_path)
    launch_mock = MagicMock(return_value=0)

    for mutator, expected_msg in (
        (lambda e: e.__setitem__("FARDB_API_IMAGE", "fardb-api:rc2-build1"), "bare full Docker image ID"),
        (lambda e: e.__setitem__("FARDB_API_IMAGE", "sha256:" + "f" * 64), "does not match approved"),
        (lambda e: e.__setitem__("FARDB_IMAGE_PULL_POLICY", "always"), "override is forbidden"),
    ):
        env = _base_env(bindings)
        mutator(env)
        with pytest.raises(ImmutableLaunchError, match=expected_msg):
            run_preflight_and_launch(
                IMMUTABLE_COMPOSE,
                _manifest(),
                env,
                preflight_only=False,
                inspect_image=lambda ref: ref,
                render_compose=_render_valid_yaml,
                launch_fn=launch_mock,
            )
    launch_mock.assert_not_called()


def test_no_startup_on_unapproved_db_target_tenant_auth_or_encoded_principal_overlap(tmp_path: Path) -> None:
    """Negative controls: alternate DB host, SQLite tenant-auth URL, or URL-encoded shared principal block launch."""
    bindings = _make_bindings_file(tmp_path)
    launch_mock = MagicMock(return_value=0)

    env_alt = _base_env(bindings)
    env_alt["DATABASE_URL"] = "postgresql://fardb_login_auth:secret@prod-db.internal:5432/fardb_auth"
    with pytest.raises(ImmutableLaunchError, match="unapproved PostgreSQL target"):
        run_preflight_and_launch(
            IMMUTABLE_COMPOSE,
            _manifest(),
            env_alt,
            preflight_only=False,
            inspect_image=lambda ref: ref,
            render_compose=_render_valid_yaml,
            launch_fn=launch_mock,
        )

    env_tenant_sqlite = _base_env(bindings)
    env_tenant_sqlite["FARDB_TENANT_AUTH_DATABASE_URL"] = "sqlite:////data/fardb.db"
    with pytest.raises(ImmutableLaunchError, match="explicit PostgreSQL scheme"):
        run_preflight_and_launch(
            IMMUTABLE_COMPOSE,
            _manifest(),
            env_tenant_sqlite,
            preflight_only=False,
            inspect_image=lambda ref: ref,
            render_compose=_render_valid_yaml,
            launch_fn=launch_mock,
        )

    env_encoded = _base_env(bindings)
    env_encoded["MIGRATION_DATABASE_URL"] = "postgresql://fardb_login_%61uth:secret@db.internal:5432/fardb_auth"
    with pytest.raises(ImmutableLaunchError, match="separate PostgreSQL principals"):
        run_preflight_and_launch(
            IMMUTABLE_COMPOSE,
            _manifest(),
            env_encoded,
            preflight_only=False,
            inspect_image=lambda ref: ref,
            render_compose=_render_valid_yaml,
            launch_fn=launch_mock,
        )
    launch_mock.assert_not_called()


def test_no_startup_on_extra_tlpt_service_missing_operator_profile_or_uninterpolated_image(tmp_path: Path) -> None:
    """Negative controls: extra TLPT service, migrate without operator profile, or uninterpolated image block launch."""
    bindings = _make_bindings_file(tmp_path)
    launch_mock = MagicMock(return_value=0)

    def render_tlpt(_c: Path, _e: dict[str, str]) -> str:
        d = yaml.safe_load(_render_valid_yaml(_c, _e))
        d["services"]["tlpt-api"] = {"image": APPROVED_IMAGES["api"], "pull_policy": "never"}
        return yaml.safe_dump(d)

    def render_migrate_no_profile(_c: Path, _e: dict[str, str]) -> str:
        d = yaml.safe_load(_render_valid_yaml(_c, _e))
        d["services"]["migrate"].pop("profiles")
        return yaml.safe_dump(d)

    def render_uninterpolated(_c: Path, _e: dict[str, str]) -> str:
        d = yaml.safe_load(_render_valid_yaml(_c, _e))
        d["services"]["api"]["image"] = "${FARDB_API_IMAGE}"
        return yaml.safe_dump(d)

    for renderer, expected_msg in (
        (render_tlpt, "exact set"),
        (render_migrate_no_profile, "operator profile"),
        (render_uninterpolated, "does not match approved manifest digest"),
    ):
        with pytest.raises(ImmutableLaunchError, match=expected_msg):
            run_preflight_and_launch(
                IMMUTABLE_COMPOSE,
                _manifest(),
                _base_env(bindings),
                preflight_only=False,
                inspect_image=lambda ref: ref,
                render_compose=renderer,
                launch_fn=launch_mock,
            )
    launch_mock.assert_not_called()
