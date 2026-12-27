"""Fail-closed launcher and preflight validator for the standalone immutable RC compose descriptor.

Validates exact approved image digests, loaded Docker image identities, no-pull/no-build
enforcement, explicit PostgreSQL schemes, mode-0600 target bindings, separate migration/runtime
DB authority, and strict service/profile allow-listing (rejecting TLPT) before startup.
Never logs credentials or raw database URLs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

ALLOWED_SERVICES = frozenset({"api", "migrate", "frontend"})
ALLOWED_PROFILES = frozenset({"operator"})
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
_EXACT_DIGEST_RE = re.compile(r"^(?:[a-z0-9._/-]+@)?sha256:[0-9a-f]{64}$")
_POSTGRES_SCHEMES = frozenset({"postgresql", "postgres"})


class ImmutableLaunchError(RuntimeError):
    """Raised when any immutable release-candidate preflight invariant fails."""


def _validate_postgres_url(name: str, value: str | None) -> str:
    """Validate that an env var holds a non-empty PostgreSQL URL and return its username."""
    raw = (value or "").strip()
    if not raw:
        raise ImmutableLaunchError(f"{name} is required and cannot be blank")
    parsed = urlsplit(raw)
    scheme = (parsed.scheme or "").lower().split("+", 1)[0]
    if scheme not in _POSTGRES_SCHEMES:
        raise ImmutableLaunchError(f"{name} must use an explicit PostgreSQL scheme (got scheme={scheme!r})")
    if not parsed.hostname or not parsed.username:
        raise ImmutableLaunchError(f"{name} must include explicit PostgreSQL host and username")
    return parsed.username


def validate_descriptor_structure(compose_doc: Mapping[str, Any]) -> None:
    """Validate parsed/rendered compose structure: allowed services/profiles, no build, pull_policy=never."""
    services = compose_doc.get("services")
    if not isinstance(services, Mapping) or not services:
        raise ImmutableLaunchError("compose descriptor must define services")
    unexpected_services = sorted(set(services.keys()) - ALLOWED_SERVICES)
    if unexpected_services:
        raise ImmutableLaunchError(f"unexpected service(s) in immutable descriptor: {unexpected_services}")
    for svc_name, svc_cfg in services.items():
        if not isinstance(svc_cfg, Mapping):
            raise ImmutableLaunchError(f"invalid service definition for {svc_name}")
        if "build" in svc_cfg and svc_cfg["build"] is not None:
            raise ImmutableLaunchError(f"service {svc_name!r} must not define a build block")
        if svc_cfg.get("pull_policy") != "never":
            raise ImmutableLaunchError(f"service {svc_name!r} must hard-code pull_policy: never")
        profiles = svc_cfg.get("profiles") or []
        unexpected_profiles = sorted(set(str(p) for p in profiles) - ALLOWED_PROFILES)
        if unexpected_profiles:
            raise ImmutableLaunchError(
                f"service {svc_name!r} defines disallowed profile(s): {unexpected_profiles}"
            )


def validate_environment_and_digests(
    env: Mapping[str, str],
    approved_digests: Mapping[str, str],
    *,
    inspect_image: Callable[[str], str] | None = None,
    require_target_bindings_file: bool = True,
) -> dict[str, str]:
    """Validate approved image digests, loaded Docker IDs, PG URLs, bindings, and role separation."""
    pull_override = env.get("FARDB_IMAGE_PULL_POLICY", "").strip()
    if pull_override and pull_override != "never":
        raise ImmutableLaunchError("FARDB_IMAGE_PULL_POLICY override is forbidden in immutable mode")

    resolved_images: dict[str, str] = {}
    for svc, env_key in SERVICE_IMAGE_ENV.items():
        if svc not in approved_digests:
            raise ImmutableLaunchError(f"approved_digests missing entry for service {svc!r}")
        expected = approved_digests[svc].strip()
        requested = env.get(env_key, "").strip()
        if not _EXACT_DIGEST_RE.fullmatch(requested):
            raise ImmutableLaunchError(f"{env_key} must be an exact sha256 image ID or @sha256 digest")
        if requested != expected:
            raise ImmutableLaunchError(f"{env_key} does not match approved digest for {svc!r}")
        if inspect_image is not None:
            loaded_id = inspect_image(requested).strip()
            expected_id = expected.split("@", 1)[-1]
            if loaded_id != expected_id:
                raise ImmutableLaunchError(f"loaded Docker image ID mismatch for {svc!r}")
        resolved_images[svc] = requested

    runtime_users = {_validate_postgres_url(k, env.get(k)) for k in RUNTIME_DB_ENV_KEYS}
    migration_users = {_validate_postgres_url(k, env.get(k)) for k in MIGRATION_DB_ENV_KEYS}
    overlap = sorted(runtime_users & migration_users)
    if overlap:
        raise ImmutableLaunchError("migration and runtime database URLs must use separate PostgreSQL principals")

    if require_target_bindings_file:
        bindings_raw = env.get("FARDB_POSTGRES_TARGET_BINDINGS_FILE", "").strip()
        if not bindings_raw:
            raise ImmutableLaunchError("FARDB_POSTGRES_TARGET_BINDINGS_FILE is required")
        bindings_path = Path(bindings_raw)
        if not bindings_path.is_file():
            raise ImmutableLaunchError("FARDB_POSTGRES_TARGET_BINDINGS_FILE does not exist")
        mode = stat.S_IMODE(bindings_path.stat().st_mode)
        if mode & 0o077:
            raise ImmutableLaunchError("FARDB_POSTGRES_TARGET_BINDINGS_FILE must be mode 0600 (no group/other bits)")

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


def run_preflight(
    compose_file: Path,
    approved_digests: Mapping[str, str],
    env: Mapping[str, str],
    *,
    inspect_image: Callable[[str], str] | None = _docker_inspect_image_id,
    require_target_bindings_file: bool = True,
) -> dict[str, str]:
    """Execute full fail-closed preflight checks on the standalone immutable compose descriptor."""
    doc = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
    if not isinstance(doc, Mapping):
        raise ImmutableLaunchError("invalid compose YAML document")
    validate_descriptor_structure(doc)
    return validate_environment_and_digests(
        env,
        approved_digests,
        inspect_image=inspect_image,
        require_target_bindings_file=require_target_bindings_file,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for fail-closed immutable RC preflight and optional compose launch."""
    parser = argparse.ArgumentParser(description="Fail-closed immutable RC compose preflight launcher")
    parser.add_argument(
        "--compose-file",
        type=Path,
        default=Path("docker-compose.immutable-rc.yml"),
        help="Path to standalone immutable compose descriptor",
    )
    parser.add_argument(
        "--approved-digests",
        type=Path,
        required=True,
        help="Path to JSON file mapping {api, migrate, frontend} -> exact sha256 image ID or @sha256 digest",
    )
    parser.add_argument(
        "--preflight-only",
        action="store_true",
        help="Run all fail-closed validations and exit without launching containers",
    )
    parser.add_argument("--project-name", default="fardb-immutable-rc", help="Docker Compose project name")
    args = parser.parse_args(argv)

    try:
        approved = json.loads(args.approved_digests.read_text(encoding="utf-8"))
        if not isinstance(approved, dict):
            raise ImmutableLaunchError("approved-digests file must be a JSON object")
        run_preflight(args.compose_file, approved, os.environ)
    except (OSError, ValueError, ImmutableLaunchError) as exc:
        print(f"IMMUTABLE_RC_PREFLIGHT_FAILED: {exc}", file=sys.stderr)
        return 1

    print("IMMUTABLE_RC_PREFLIGHT_PASSED")
    if args.preflight_only:
        return 0
    cmd = ["docker", "compose", "-p", args.project_name, "-f", str(args.compose_file), "up", "-d", "--no-build"]
    return subprocess.run(cmd, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
