"""Fail-closed unit and no-startup negative-control tests for scripts/launch_immutable_rc.py."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from scripts.launch_immutable_rc import (
    FIXED_BINDINGS_CONTAINER_PATH,
    NORMAL_LAUNCH_SERVICES,
    ImmutableLaunchError,
    run_preflight_and_launch,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
IMMUTABLE_COMPOSE = REPO_ROOT / "docker-compose.immutable-rc.yml"

APPROVED_IMAGES = {
    "api": "sha256:" + "1" * 64,
    "migrate": "sha256:" + "2" * 64,
    "frontend": "sha256:" + "3" * 64,
}


def _manifest_dict() -> dict[str, object]:
    return {
        "descriptor_sha256": hashlib.sha256(IMMUTABLE_COMPOSE.read_bytes()).hexdigest(),
        "images": dict(APPROVED_IMAGES),
        "approved_db_boundaries": {
            "auth": {"host": "db.internal", "port": 5432, "database": "fardb_auth", "principal": "fardb_login_auth"},
            "graph": {"host": "db.internal", "port": 5432, "database": "fardb_graph", "principal": "fardb_login_graph"},
            "coordination": {
                "host": "db.internal",
                "port": 5432,
                "database": "fardb_coord",
                "principal": "fardb_login_coordination",
            },
            "tenant_auth": {
                "host": "db.internal",
                "port": 5432,
                "database": "fardb_auth",
                "principal": "fardb_login_auth",
            },
            "migration_auth": {
                "host": "db.internal",
                "port": 5432,
                "database": "fardb_auth",
                "principal": "migration_owner",
            },
            "migration_graph": {
                "host": "db.internal",
                "port": 5432,
                "database": "fardb_graph",
                "principal": "migration_owner",
            },
            "migration_coordination": {
                "host": "db.internal",
                "port": 5432,
                "database": "fardb_coord",
                "principal": "migration_owner",
            },
        },
    }


def _manifest_bytes_and_sha() -> tuple[bytes, str]:
    raw = json.dumps(_manifest_dict(), sort_keys=True).encode("utf-8")
    return raw, hashlib.sha256(raw).hexdigest()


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


def _render_valid_yaml(_compose: Path, env: dict[str, str]) -> str:
    doc = {
        "services": {
            "api": {
                "image": APPROVED_IMAGES["api"],
                "pull_policy": "never",
                "environment": {
                    "DATABASE_URL": env["DATABASE_URL"],
                    "ASSET_GRAPH_DATABASE_URL": env["ASSET_GRAPH_DATABASE_URL"],
                    "COORDINATION_DATABASE_URL": env["COORDINATION_DATABASE_URL"],
                    "FARDB_TENANT_AUTH_DATABASE_URL": env["FARDB_TENANT_AUTH_DATABASE_URL"],
                },
            },
            "migrate": {
                "image": APPROVED_IMAGES["migrate"],
                "pull_policy": "never",
                "profiles": ["operator"],
                "volumes": [f"{env['FARDB_POSTGRES_TARGET_BINDINGS_FILE']}:{FIXED_BINDINGS_CONTAINER_PATH}:ro"],
                "environment": {
                    "DATABASE_URL": env["MIGRATION_DATABASE_URL"],
                    "ASSET_GRAPH_DATABASE_URL": env["MIGRATION_ASSET_GRAPH_DATABASE_URL"],
                    "COORDINATION_DATABASE_URL": env["MIGRATION_COORDINATION_DATABASE_URL"],
                    "FARDB_POSTGRES_TARGET_BINDINGS_FILE": FIXED_BINDINGS_CONTAINER_PATH,
                },
            },
            "frontend": {"image": APPROVED_IMAGES["frontend"], "pull_policy": "never"},
        }
    }
    return yaml.safe_dump(doc)


def test_authenticated_manifest_launches_with_pinned_context(tmp_path: Path) -> None:
    """Positive control: authenticated manifest + validated rendered config launches with pinned context."""
    bindings = _make_bindings_file(tmp_path)
    raw, sha = _manifest_bytes_and_sha()
    launch_mock = MagicMock(return_value=0)
    resolved = run_preflight_and_launch(
        IMMUTABLE_COMPOSE,
        raw,
        _base_env(bindings),
        expected_manifest_sha256=sha,
        preflight_only=False,
        get_context=lambda _e: "staging-ctx",
        inspect_image=lambda ref: ref,
        render_compose=_render_valid_yaml,
        launch_fn=launch_mock,
    )
    assert resolved == APPROVED_IMAGES
    assert NORMAL_LAUNCH_SERVICES == ("api", "frontend")
    launch_mock.assert_called_once()
    assert launch_mock.call_args[0][2] == "staging-ctx"


def test_no_startup_on_unsigned_or_tampered_manifest(tmp_path: Path) -> None:
    """Negative controls: missing auth, tampered SHA-256, or bad Ed25519 signature must block launch."""
    bindings = _make_bindings_file(tmp_path)
    raw, sha = _manifest_bytes_and_sha()
    launch_mock = MagicMock(return_value=0)

    with pytest.raises(ImmutableLaunchError, match="manifest authentication requires"):
        run_preflight_and_launch(
            IMMUTABLE_COMPOSE,
            raw,
            _base_env(bindings),
            preflight_only=False,
            get_context=lambda _e: "default",
            inspect_image=lambda ref: ref,
            render_compose=_render_valid_yaml,
            launch_fn=launch_mock,
        )

    with pytest.raises(ImmutableLaunchError, match="SHA-256 authentication failed"):
        run_preflight_and_launch(
            IMMUTABLE_COMPOSE,
            raw + b" ",
            _base_env(bindings),
            expected_manifest_sha256=sha,
            preflight_only=False,
            get_context=lambda _e: "default",
            inspect_image=lambda ref: ref,
            render_compose=_render_valid_yaml,
            launch_fn=launch_mock,
        )

    with pytest.raises(ImmutableLaunchError, match="Ed25519 signature verification failed"):
        run_preflight_and_launch(
            IMMUTABLE_COMPOSE,
            raw,
            _base_env(bindings),
            manifest_sig_path=tmp_path / "m.sig",
            manifest_pubkey_path=tmp_path / "m.pub",
            verify_ed25519=lambda _b, _s, _p: False,
            preflight_only=False,
            get_context=lambda _e: "default",
            inspect_image=lambda ref: ref,
            render_compose=_render_valid_yaml,
            launch_fn=launch_mock,
        )
    launch_mock.assert_not_called()


def test_no_startup_on_boundary_target_substitution_or_query_override(tmp_path: Path) -> None:
    """Negative controls: cross-boundary DB substitution or URL query authority override must block launch."""
    bindings = _make_bindings_file(tmp_path)
    raw, sha = _manifest_bytes_and_sha()
    launch_mock = MagicMock(return_value=0)

    env_swap = _base_env(bindings)
    env_swap["ASSET_GRAPH_DATABASE_URL"] = "postgresql://fardb_login_graph:secret@db.internal:5432/fardb_auth"
    with pytest.raises(ImmutableLaunchError, match="does not match approved boundary"):
        run_preflight_and_launch(
            IMMUTABLE_COMPOSE,
            raw,
            env_swap,
            expected_manifest_sha256=sha,
            preflight_only=False,
            get_context=lambda _e: "default",
            inspect_image=lambda ref: ref,
            render_compose=_render_valid_yaml,
            launch_fn=launch_mock,
        )

    for bad_q in ("?host=evil.internal", "?user=postgres", "?service=prod"):
        env_q = _base_env(bindings)
        env_q["DATABASE_URL"] = f"postgresql://fardb_login_auth:secret@db.internal:5432/fardb_auth{bad_q}"
        with pytest.raises(ImmutableLaunchError, match="forbidden authority-override query parameter"):
            run_preflight_and_launch(
                IMMUTABLE_COMPOSE,
                raw,
                env_q,
                expected_manifest_sha256=sha,
                preflight_only=False,
                get_context=lambda _e: "default",
                inspect_image=lambda ref: ref,
                render_compose=_render_valid_yaml,
                launch_fn=launch_mock,
            )
    launch_mock.assert_not_called()


def test_no_startup_on_missing_ro_mount_or_rendered_env_tamper(tmp_path: Path) -> None:
    """Negative controls: missing RO bindings mount or tampered rendered api env must block launch."""
    bindings = _make_bindings_file(tmp_path)
    raw, sha = _manifest_bytes_and_sha()
    launch_mock = MagicMock(return_value=0)

    def render_no_ro(_c: Path, env: dict[str, str]) -> str:
        d = yaml.safe_load(_render_valid_yaml(_c, env))
        d["services"]["migrate"]["volumes"] = [
            f"{env['FARDB_POSTGRES_TARGET_BINDINGS_FILE']}:{FIXED_BINDINGS_CONTAINER_PATH}:rw"
        ]
        return yaml.safe_dump(d)

    def render_bad_api_env(_c: Path, env: dict[str, str]) -> str:
        d = yaml.safe_load(_render_valid_yaml(_c, env))
        d["services"]["api"]["environment"]["DATABASE_URL"] = "sqlite:////data/fardb.db"
        return yaml.safe_dump(d)

    for renderer, expected_msg in (
        (render_no_ro, "read-only"),
        (render_bad_api_env, "rendered api environment mismatch"),
    ):
        with pytest.raises(ImmutableLaunchError, match=expected_msg):
            run_preflight_and_launch(
                IMMUTABLE_COMPOSE,
                raw,
                _base_env(bindings),
                expected_manifest_sha256=sha,
                preflight_only=False,
                get_context=lambda _e: "default",
                inspect_image=lambda ref: ref,
                render_compose=renderer,
                launch_fn=launch_mock,
            )

    env_blank_tenant = _base_env(bindings)
    env_blank_tenant["FARDB_TENANT_AUTH_DATABASE_URL"] = "   "
    with pytest.raises(ImmutableLaunchError, match="FARDB_TENANT_AUTH_DATABASE_URL is required"):
        run_preflight_and_launch(
            IMMUTABLE_COMPOSE,
            raw,
            env_blank_tenant,
            expected_manifest_sha256=sha,
            preflight_only=False,
            get_context=lambda _e: "default",
            inspect_image=lambda ref: ref,
            render_compose=_render_valid_yaml,
            launch_fn=launch_mock,
        )

    def render_bad_tenant_auth(_c: Path, env: dict[str, str]) -> str:
        d = yaml.safe_load(_render_valid_yaml(_c, env))
        d["services"]["api"]["environment"][
            "FARDB_TENANT_AUTH_DATABASE_URL"
        ] = "postgresql://fardb_login_auth:secret@other.internal:5432/fardb_auth"
        return yaml.safe_dump(d)

    with pytest.raises(
        ImmutableLaunchError, match="rendered api environment mismatch for FARDB_TENANT_AUTH_DATABASE_URL"
    ):
        run_preflight_and_launch(
            IMMUTABLE_COMPOSE,
            raw,
            _base_env(bindings),
            expected_manifest_sha256=sha,
            preflight_only=False,
            get_context=lambda _e: "default",
            inspect_image=lambda ref: ref,
            render_compose=render_bad_tenant_auth,
            launch_fn=launch_mock,
        )
    launch_mock.assert_not_called()
