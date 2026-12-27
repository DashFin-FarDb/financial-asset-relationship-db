"""Fail-closed manifest-bound launcher for the standalone immutable RC compose descriptor.

Independently binds the approved release manifest and compose descriptor SHA-256,
renders and verifies per-service images, environment, profiles, RO target-bindings mount,
bare full Docker image IDs, explicit PostgreSQL schemes, URL-decoded effective principals,
and approved DB target identities before executing ONLY the validated configuration for
runtime services (`api`, `frontend`) — never implicitly migrating under normal launch.
Never logs credentials or raw database URLs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import yaml

ALLOWED_SERVICES = frozenset({"api", "migrate", "frontend"})
NORMAL_LAUNCH_SERVICES = ("api", "frontend")
ALLOWED_PROFILES = frozenset({"operator"})
FIXED_BINDINGS_CONTAINER_PATH = "/run/fardb/target-bindings.json"
SERVICE_IMAGE_ENV = {
    "api": "FARDB_API_IMAGE",
    "migrate": "FARDB_MIGRATION_IMAGE",
    "frontend": "FARDB_FRONTEND_IMAGE",
}
RUNTIME_DB_ENV_KEYS = ("DATABASE_URL", "ASSET_GRAPH_DATABASE_URL", "COORDINATION_DATABASE_URL")
MIGRATION_DB_ENV_KEYS = (
    "MIGRATION_DATABASE_URL",
    "MIGRATION_ASSET_GRAPH_DATABASE_URL",
    "MIGRATION_COORDINATION_DATABASE_URL",
)
_BARE_DOCKER_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_POSTGRES_SCHEMES = frozenset({"postgresql", "postgres"})


class ImmutableLaunchError(RuntimeError):
    """Raised when any immutable release-candidate preflight invariant fails."""


def _parse_postgres_target(name: str, value: str | None) -> tuple[str, str, int, str]:
    """Validate an explicit PostgreSQL URL and return (decoded_user, host, port, database)."""
    raw = (value or "").strip()
    if not raw:
        raise ImmutableLaunchError(f"{name} is required and cannot be blank")
    parsed = urlsplit(raw)
    scheme = (parsed.scheme or "").lower().split("+", 1)[0]
    if scheme not in _POSTGRES_SCHEMES:
        raise ImmutableLaunchError(f"{name} must use an explicit PostgreSQL scheme (got scheme={scheme!r})")
    if not parsed.hostname or not parsed.username:
        raise ImmutableLaunchError(f"{name} must include explicit PostgreSQL host and username")
    database = parsed.path.lstrip("/")
    if not database:
        raise ImmutableLaunchError(f"{name} must include an explicit PostgreSQL database name")
    return unquote(parsed.username), parsed.hostname.lower(), parsed.port or 5432, database


def _validate_db_target_membership(
    name: str,
    target: tuple[str, str, int, str],
    approved_targets: set[tuple[str, int, str]],
) -> str:
    """Verify (host, port, database) is in the approved manifest targets and return decoded user."""
    user, host, port, database = target
    if (host, port, database) not in approved_targets:
        raise ImmutableLaunchError(f"{name} points to an unapproved PostgreSQL target identity")
    return user


def _load_approved_db_targets(manifest: Mapping[str, Any]) -> set[tuple[str, int, str]]:
    """Extract approved (host, port, database) tuples from the release manifest."""
    raw_targets = manifest.get("approved_db_targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise ImmutableLaunchError("release manifest must declare non-empty approved_db_targets")
    targets: set[tuple[str, int, str]] = set()
    for item in raw_targets:
        if not isinstance(item, Mapping):
            raise ImmutableLaunchError("invalid approved_db_targets entry in release manifest")
        host = str(item.get("host") or "").strip().lower()
        database = str(item.get("database") or "").strip()
        port = int(item.get("port") or 5432)
        if not host or not database:
            raise ImmutableLaunchError("approved_db_targets entry requires host and database")
        targets.add((host, port, database))
    return targets


def validate_descriptor_identity(compose_file: Path, manifest: Mapping[str, Any]) -> None:
    """Verify the compose descriptor SHA-256 matches the independently bound manifest."""
    expected_sha = str(manifest.get("descriptor_sha256") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
        raise ImmutableLaunchError("release manifest missing valid 64-hex descriptor_sha256")
    actual_sha = hashlib.sha256(compose_file.read_bytes()).hexdigest()
    if actual_sha != expected_sha:
        raise ImmutableLaunchError("compose descriptor SHA-256 does not match approved release manifest")


def validate_rendered_descriptor(
    rendered_doc: Mapping[str, Any],
    approved_images: Mapping[str, str],
) -> None:
    """Verify rendered compose services, images, pull_policy, profiles, RO bindings mount, and no build."""
    services = rendered_doc.get("services")
    if not isinstance(services, Mapping) or set(services.keys()) != ALLOWED_SERVICES:
        raise ImmutableLaunchError("rendered compose services must match exact set {api, migrate, frontend}")
    for svc_name, svc_cfg in services.items():
        if not isinstance(svc_cfg, Mapping):
            raise ImmutableLaunchError(f"invalid rendered service definition for {svc_name}")
        if "build" in svc_cfg and svc_cfg["build"] is not None:
            raise ImmutableLaunchError(f"service {svc_name!r} must not define a build block")
        if svc_cfg.get("pull_policy") != "never":
            raise ImmutableLaunchError(f"service {svc_name!r} must hard-code pull_policy: never")
        rendered_image = str(svc_cfg.get("image") or "").strip()
        if "${" in rendered_image or rendered_image != approved_images[svc_name]:
            raise ImmutableLaunchError(f"rendered image for {svc_name!r} does not match approved manifest digest")
        profiles = svc_cfg.get("profiles") or []
        if svc_name == "migrate":
            if set(str(p) for p in profiles) != ALLOWED_PROFILES:
                raise ImmutableLaunchError("migrate service must be gated exclusively under the operator profile")
        elif profiles:
            raise ImmutableLaunchError(f"runtime service {svc_name!r} must not declare profiles")

    migrate_env = services["migrate"].get("environment") or {}
    if isinstance(migrate_env, Mapping):
        bindings_target = migrate_env.get("FARDB_POSTGRES_TARGET_BINDINGS_FILE")
    else:
        bindings_target = next(
            (str(e).split("=", 1)[1] for e in migrate_env if str(e).startswith("FARDB_POSTGRES_TARGET_BINDINGS_FILE=")),
            None,
        )
    if bindings_target != FIXED_BINDINGS_CONTAINER_PATH:
        raise ImmutableLaunchError("migrate must bind FARDB_POSTGRES_TARGET_BINDINGS_FILE to fixed container path")


def validate_environment_and_manifest(
    env: Mapping[str, str],
    manifest: Mapping[str, Any],
    *,
    inspect_image: Callable[[str], str] | None = None,
) -> dict[str, str]:
    """Validate bare full Docker IDs, loaded IDs, PG URLs, decoded principals, tenant-auth URL, and RO bindings."""
    pull_override = env.get("FARDB_IMAGE_PULL_POLICY", "").strip()
    if pull_override and pull_override != "never":
        raise ImmutableLaunchError("FARDB_IMAGE_PULL_POLICY override is forbidden in immutable mode")

    approved_images = manifest.get("images")
    if not isinstance(approved_images, Mapping):
        raise ImmutableLaunchError("release manifest must define images mapping")

    resolved_images: dict[str, str] = {}
    for svc, env_key in SERVICE_IMAGE_ENV.items():
        expected = str(approved_images.get(svc) or "").strip()
        requested = env.get(env_key, "").strip()
        if not _BARE_DOCKER_ID_RE.fullmatch(expected) or not _BARE_DOCKER_ID_RE.fullmatch(requested):
            raise ImmutableLaunchError(f"{env_key} must be a bare full Docker image ID (sha256:<64 hex>)")
        if requested != expected:
            raise ImmutableLaunchError(f"{env_key} does not match approved release manifest image ID for {svc!r}")
        if inspect_image is not None and inspect_image(requested).strip() != expected:
            raise ImmutableLaunchError(f"loaded Docker image ID mismatch for {svc!r}")
        resolved_images[svc] = requested

    approved_targets = _load_approved_db_targets(manifest)
    runtime_users = {
        _validate_db_target_membership(k, _parse_postgres_target(k, env.get(k)), approved_targets)
        for k in RUNTIME_DB_ENV_KEYS
    }
    tenant_auth_raw = env.get("FARDB_TENANT_AUTH_DATABASE_URL", "").strip()
    if tenant_auth_raw:
        runtime_users.add(
            _validate_db_target_membership(
                "FARDB_TENANT_AUTH_DATABASE_URL",
                _parse_postgres_target("FARDB_TENANT_AUTH_DATABASE_URL", tenant_auth_raw),
                approved_targets,
            )
        )
    migration_users = {
        _validate_db_target_membership(k, _parse_postgres_target(k, env.get(k)), approved_targets)
        for k in MIGRATION_DB_ENV_KEYS
    }
    if runtime_users & migration_users:
        raise ImmutableLaunchError("migration and runtime database URLs must use separate PostgreSQL principals")

    bindings_raw = env.get("FARDB_POSTGRES_TARGET_BINDINGS_FILE", "").strip()
    if not bindings_raw:
        raise ImmutableLaunchError("FARDB_POSTGRES_TARGET_BINDINGS_FILE is required")
    bindings_path = Path(bindings_raw)
    if not bindings_path.is_file() or not os.access(bindings_path, os.R_OK):
        raise ImmutableLaunchError("FARDB_POSTGRES_TARGET_BINDINGS_FILE must exist and be readable")
    if stat.S_IMODE(bindings_path.stat().st_mode) & 0o077:
        raise ImmutableLaunchError("FARDB_POSTGRES_TARGET_BINDINGS_FILE must have no group/other permissions")

    return resolved_images


def _docker_inspect_image_id(image_ref: str) -> str:
    """Inspect a locally loaded Docker image ID without pulling."""
    proc = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image_ref],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ImmutableLaunchError("requested immutable image is not loaded locally")
    return proc.stdout.strip()


def _docker_render_compose(compose_file: Path, env: Mapping[str, str]) -> str:
    """Render the standalone compose file via `docker compose config`."""
    proc = subprocess.run(
        ["docker", "compose", "-f", str(compose_file), "--profile", "operator", "config"],
        capture_output=True,
        text=True,
        env=dict(env),
        check=False,
    )
    if proc.returncode != 0:
        raise ImmutableLaunchError("docker compose config failed for immutable descriptor")
    return proc.stdout


def _docker_launch_validated(rendered_yaml: str, project_name: str, env: Mapping[str, str]) -> int:
    """Execute ONLY the validated rendered configuration for runtime services (api, frontend)."""
    with tempfile.NamedTemporaryFile("w", suffix=".yml", encoding="utf-8", delete=False) as tmp:
        tmp.write(rendered_yaml)
        tmp_path = Path(tmp.name)
    try:
        cmd = [
            "docker",
            "compose",
            "-p",
            project_name,
            "-f",
            str(tmp_path),
            "up",
            "-d",
            "--no-build",
            *NORMAL_LAUNCH_SERVICES,
        ]
        return subprocess.run(cmd, env=dict(env), check=False).returncode
    finally:
        tmp_path.unlink(missing_ok=True)


def run_preflight_and_launch(
    compose_file: Path,
    manifest: Mapping[str, Any],
    env: Mapping[str, str],
    *,
    preflight_only: bool = True,
    project_name: str = "fardb-immutable-rc",
    inspect_image: Callable[[str], str] | None = _docker_inspect_image_id,
    render_compose: Callable[[Path, Mapping[str, str]], str] = _docker_render_compose,
    launch_fn: Callable[[str, str, Mapping[str, str]], int] = _docker_launch_validated,
) -> dict[str, str]:
    """Validate descriptor identity, manifest, env, and rendered compose; optionally launch validated config."""
    validate_descriptor_identity(compose_file, manifest)
    approved_images = validate_environment_and_manifest(env, manifest, inspect_image=inspect_image)
    rendered_text = render_compose(compose_file, env)
    try:
        rendered_doc = yaml.safe_load(rendered_text)
    except yaml.YAMLError as exc:
        raise ImmutableLaunchError("malformed rendered compose YAML") from exc
    if not isinstance(rendered_doc, Mapping):
        raise ImmutableLaunchError("malformed rendered compose document")
    validate_rendered_descriptor(rendered_doc, approved_images)
    if not preflight_only:
        rc = launch_fn(rendered_text, project_name, env)
        if rc != 0:
            raise ImmutableLaunchError(f"immutable compose launch exited with code {rc}")
    return approved_images


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for manifest-bound immutable RC preflight and validated launch."""
    parser = argparse.ArgumentParser(description="Fail-closed manifest-bound immutable RC launcher")
    parser.add_argument("--compose-file", type=Path, default=Path("docker-compose.immutable-rc.yml"))
    parser.add_argument("--release-manifest", type=Path, required=True)
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--project-name", default="fardb-immutable-rc")
    args = parser.parse_args(argv)

    try:
        manifest = json.loads(args.release_manifest.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ImmutableLaunchError("release manifest must be a JSON object")
        run_preflight_and_launch(
            args.compose_file,
            manifest,
            os.environ,
            preflight_only=args.preflight_only,
            project_name=args.project_name,
        )
    except (OSError, ValueError, ImmutableLaunchError) as exc:
        print(f"IMMUTABLE_RC_PREFLIGHT_FAILED: {exc}", file=sys.stderr)
        return 1

    print("IMMUTABLE_RC_PREFLIGHT_PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
