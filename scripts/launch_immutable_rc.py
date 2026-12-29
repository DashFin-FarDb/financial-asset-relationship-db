"""Fail-closed, manifest-authenticated launcher for the standalone immutable RC descriptor.

Authenticates exact release-manifest bytes (via pinned SHA-256 or Ed25519 signature) before
parsing, verifies compose descriptor SHA-256, binds each DB boundary to its approved target
and principal, rejects URL query-parameter authority overrides, validates actual rendered
services/images/environment/RO-mounts/profiles, and launches ONLY validated runtime services
(`api`, `frontend`) pinned to the inspected Docker context without re-interpolating secrets.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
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
from urllib.parse import parse_qsl, unquote, urlsplit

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
BOUNDARY_ENV_MAP = (
    ("auth", "DATABASE_URL", True),
    ("graph", "ASSET_GRAPH_DATABASE_URL", True),
    ("coordination", "COORDINATION_DATABASE_URL", True),
    ("tenant_auth", "FARDB_TENANT_AUTH_DATABASE_URL", True),
    ("migration_auth", "MIGRATION_DATABASE_URL", True),
    ("migration_graph", "MIGRATION_ASSET_GRAPH_DATABASE_URL", True),
    ("migration_coordination", "MIGRATION_COORDINATION_DATABASE_URL", True),
)
_RUNTIME_BOUNDARIES = frozenset({"auth", "graph", "coordination", "tenant_auth"})
_MIGRATION_BOUNDARIES = frozenset({"migration_auth", "migration_graph", "migration_coordination"})
_FORBIDDEN_QUERY_PARAMS = frozenset(
    {"host", "hostaddr", "port", "user", "dbname", "service", "passfile", "pgpassfile", "options"}
)
_BARE_DOCKER_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_POSTGRES_SCHEMES = frozenset({"postgresql", "postgres"})


class ImmutableLaunchError(RuntimeError):
    """Raised when any immutable release-candidate preflight invariant fails."""


def authenticate_manifest_bytes(
    manifest_bytes: bytes,
    *,
    expected_sha256: str | None = None,
    signature_path: Path | None = None,
    pubkey_path: Path | None = None,
    verify_ed25519: Callable[[bytes, Path, Path], bool] | None = None,
) -> dict[str, Any]:
    """Authenticate exact manifest bytes via trusted SHA-256 or pinned Ed25519 signer before parsing."""
    has_sha = bool((expected_sha256 or "").strip())
    has_sig = signature_path is not None and pubkey_path is not None
    if not has_sha and not has_sig:
        raise ImmutableLaunchError(
            "manifest authentication requires --manifest-sha256 or --manifest-sig + --manifest-pubkey"
        )
    if has_sha:
        expected = (expected_sha256 or "").strip().lower()
        if not _HEX64_RE.fullmatch(expected):
            raise ImmutableLaunchError("invalid --manifest-sha256 format")
        actual = hashlib.sha256(manifest_bytes).hexdigest()
        if not hmac.compare_digest(actual, expected):
            raise ImmutableLaunchError("release manifest SHA-256 authentication failed")
    if has_sig:
        verifier = verify_ed25519 or _openssl_verify_ed25519
        if not verifier(manifest_bytes, signature_path, pubkey_path):  # type: ignore[arg-type]
            raise ImmutableLaunchError("release manifest Ed25519 signature verification failed")
    try:
        parsed = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ImmutableLaunchError("malformed release manifest JSON") from exc
    if not isinstance(parsed, dict):
        raise ImmutableLaunchError("release manifest must be a JSON object")
    return parsed


def _openssl_verify_ed25519(payload: bytes, signature_path: Path, pubkey_path: Path) -> bool:
    """Verify an Ed25519 signature over exact manifest bytes via openssl."""
    if not signature_path.is_file() or not pubkey_path.is_file():
        return False
    with tempfile.NamedTemporaryFile("wb", delete=False) as tmp:
        tmp.write(payload)
        tmp_path = Path(tmp.name)
    try:
        proc = subprocess.run(
            [
                "openssl",
                "pkeyutl",
                "-verify",
                "-pubin",
                "-inkey",
                str(pubkey_path),
                "-rawin",
                "-in",
                str(tmp_path),
                "-sigfile",
                str(signature_path),
            ],
            capture_output=True,
            check=False,
        )
        return proc.returncode == 0
    finally:
        tmp_path.unlink(missing_ok=True)


def _parse_postgres_url(env_key: str, raw_value: str | None) -> tuple[str, str, int, str]:
    """Validate explicit PostgreSQL URL, reject authority-overriding query params, return (user, host, port, db)."""
    raw = (raw_value or "").strip()
    if not raw:
        raise ImmutableLaunchError(f"{env_key} is required and cannot be blank")
    parsed = urlsplit(raw)
    scheme = (parsed.scheme or "").lower().split("+", 1)[0]
    if scheme not in _POSTGRES_SCHEMES:
        raise ImmutableLaunchError(f"{env_key} must use an explicit PostgreSQL scheme")
    if not parsed.hostname or not parsed.username:
        raise ImmutableLaunchError(f"{env_key} must include explicit PostgreSQL host and username")
    database = parsed.path.lstrip("/")
    if not database:
        raise ImmutableLaunchError(f"{env_key} must include an explicit PostgreSQL database name")
    bad_params = sorted(
        {k.lower() for k, _ in parse_qsl(parsed.query, keep_blank_values=True)} & _FORBIDDEN_QUERY_PARAMS
    )
    if bad_params:
        raise ImmutableLaunchError(f"{env_key} contains forbidden authority-override query parameter(s): {bad_params}")
    return unquote(parsed.username), parsed.hostname.lower(), parsed.port or 5432, database


def _validate_boundary_binding(
    boundary: str,
    env_key: str,
    raw_value: str | None,
    manifest_boundaries: Mapping[str, Any],
) -> str:
    """Validate one DB boundary URL against its exact approved {host, port, database, principal}."""
    expected = manifest_boundaries.get(boundary)
    if not isinstance(expected, Mapping):
        raise ImmutableLaunchError(f"release manifest missing approved_db_boundaries entry for {boundary!r}")
    user, host, port, database = _parse_postgres_url(env_key, raw_value)
    exp_host = str(expected.get("host") or "").strip().lower()
    exp_port = int(expected.get("port") or 5432)
    exp_db = str(expected.get("database") or "").strip()
    exp_user = str(expected.get("principal") or "").strip()
    if (user, host, port, database) != (exp_user, exp_host, exp_port, exp_db):
        raise ImmutableLaunchError(f"{env_key} does not match approved boundary target/principal for {boundary!r}")
    return user


def _validate_images(
    env: Mapping[str, str],
    manifest: Mapping[str, Any],
    inspect_image: Callable[[str], str] | None,
) -> dict[str, str]:
    """Validate bare full Docker image IDs against manifest and locally loaded images."""
    pull_override = env.get("FARDB_IMAGE_PULL_POLICY", "").strip()
    if pull_override and pull_override != "never":
        raise ImmutableLaunchError("FARDB_IMAGE_PULL_POLICY override is forbidden in immutable mode")
    approved_images = manifest.get("images")
    if not isinstance(approved_images, Mapping):
        raise ImmutableLaunchError("release manifest must define images mapping")
    resolved: dict[str, str] = {}
    for svc, env_key in SERVICE_IMAGE_ENV.items():
        expected = str(approved_images.get(svc) or "").strip()
        requested = env.get(env_key, "").strip()
        if not _BARE_DOCKER_ID_RE.fullmatch(expected) or not _BARE_DOCKER_ID_RE.fullmatch(requested):
            raise ImmutableLaunchError(f"{env_key} must be a bare full Docker image ID (sha256:<64 hex>)")
        if requested != expected:
            raise ImmutableLaunchError(f"{env_key} does not match approved manifest image ID for {svc!r}")
        if inspect_image is not None and inspect_image(requested).strip() != expected:
            raise ImmutableLaunchError(f"loaded Docker image ID mismatch for {svc!r}")
        resolved[svc] = requested
    return resolved


def _validate_db_boundaries(env: Mapping[str, str], manifest: Mapping[str, Any]) -> None:
    """Validate all configured DB boundaries against per-boundary manifest entries and enforce role separation."""
    boundaries = manifest.get("approved_db_boundaries")
    if not isinstance(boundaries, Mapping):
        raise ImmutableLaunchError("release manifest must define approved_db_boundaries")
    runtime_users: set[str] = set()
    migration_users: set[str] = set()
    for boundary, env_key, required in BOUNDARY_ENV_MAP:
        raw = env.get(env_key, "").strip()
        if not raw and not required:
            continue
        user = _validate_boundary_binding(boundary, env_key, raw, boundaries)
        if boundary in _RUNTIME_BOUNDARIES:
            runtime_users.add(user)
        elif boundary in _MIGRATION_BOUNDARIES:
            migration_users.add(user)
    if runtime_users & migration_users:
        raise ImmutableLaunchError("migration and runtime database URLs must use separate PostgreSQL principals")


def _validate_target_bindings_file(env: Mapping[str, str]) -> Path:
    """Verify host target-bindings file exists, is readable, and has no group/other permissions."""
    bindings_raw = env.get("FARDB_POSTGRES_TARGET_BINDINGS_FILE", "").strip()
    if not bindings_raw:
        raise ImmutableLaunchError("FARDB_POSTGRES_TARGET_BINDINGS_FILE is required")
    path = Path(bindings_raw)
    if not path.is_file() or not os.access(path, os.R_OK):
        raise ImmutableLaunchError("FARDB_POSTGRES_TARGET_BINDINGS_FILE must exist and be readable")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ImmutableLaunchError("FARDB_POSTGRES_TARGET_BINDINGS_FILE must have no group/other permissions")
    return path


def validate_descriptor_identity(compose_file: Path, manifest: Mapping[str, Any]) -> None:
    """Verify compose descriptor SHA-256 matches the authenticated manifest."""
    expected_sha = str(manifest.get("descriptor_sha256") or "").strip().lower()
    if not _HEX64_RE.fullmatch(expected_sha):
        raise ImmutableLaunchError("release manifest missing valid 64-hex descriptor_sha256")
    actual_sha = hashlib.sha256(compose_file.read_bytes()).hexdigest()
    if not hmac.compare_digest(actual_sha, expected_sha):
        raise ImmutableLaunchError("compose descriptor SHA-256 does not match approved release manifest")


def _extract_env_map(svc_cfg: Mapping[str, Any]) -> dict[str, str]:
    """Normalize rendered compose environment (mapping or list) to a dict."""
    raw = svc_cfg.get("environment") or {}
    if isinstance(raw, Mapping):
        return {str(k): "" if v is None else str(v) for k, v in raw.items()}
    result: dict[str, str] = {}
    for item in raw:
        text = str(item)
        if "=" in text:
            k, v = text.split("=", 1)
            result[k] = v
    return result


def _has_ro_bindings_mount(migrate_cfg: Mapping[str, Any], expected_source: Path) -> bool:
    """Return True iff migrate mounts exact expected_source read-only at FIXED_BINDINGS_CONTAINER_PATH."""
    expected_resolved = str(expected_source.resolve())
    for vol in migrate_cfg.get("volumes") or []:
        if isinstance(vol, Mapping):
            src = str(vol.get("source") or "")
            if (
                vol.get("target") == FIXED_BINDINGS_CONTAINER_PATH
                and vol.get("read_only") is True
                and src
                and str(Path(src).resolve()) == expected_resolved
            ):
                return True
        elif isinstance(vol, str) and f":{FIXED_BINDINGS_CONTAINER_PATH}:ro" in vol:
            src = vol.split(":", 1)[0]
            if src and str(Path(src).resolve()) == expected_resolved:
                return True
    return False


def _validate_rendered_service_config(svc_name: str, svc_cfg: Any, expected_image: str) -> None:
    """Validate one rendered service's build absence, pull_policy, image digest, and profile gating."""
    if not isinstance(svc_cfg, Mapping):
        raise ImmutableLaunchError(f"invalid rendered service definition for {svc_name}")
    if "build" in svc_cfg and svc_cfg["build"] is not None:
        raise ImmutableLaunchError(f"service {svc_name!r} must not define a build block")
    if svc_cfg.get("pull_policy") != "never":
        raise ImmutableLaunchError(f"service {svc_name!r} must hard-code pull_policy: never")
    rendered_image = str(svc_cfg.get("image") or "").strip()
    if "${" in rendered_image or rendered_image != expected_image:
        raise ImmutableLaunchError(f"rendered image for {svc_name!r} does not match approved manifest digest")
    profiles = svc_cfg.get("profiles") or []
    if svc_name == "migrate":
        if set(str(p) for p in profiles) != ALLOWED_PROFILES:
            raise ImmutableLaunchError("migrate service must be gated exclusively under the operator profile")
    elif profiles:
        raise ImmutableLaunchError(f"runtime service {svc_name!r} must not declare profiles")


def _validate_rendered_api_env(api_cfg: Mapping[str, Any], env: Mapping[str, str]) -> None:
    """Validate rendered api DB/tenant-auth environment equality and absence of ADMIN_PASSWORD."""
    api_env = _extract_env_map(api_cfg)
    for key in (
        "DATABASE_URL",
        "ASSET_GRAPH_DATABASE_URL",
        "COORDINATION_DATABASE_URL",
        "FARDB_TENANT_AUTH_DATABASE_URL",
    ):
        expected = env.get(key, "").strip()
        if not expected or api_env.get(key) != expected:
            raise ImmutableLaunchError(f"rendered api environment mismatch for {key}")
    if api_env.get("ADMIN_PASSWORD"):
        raise ImmutableLaunchError("rendered api environment must not contain ADMIN_PASSWORD")


def _validate_rendered_migrate_env(
    migrate_cfg: Mapping[str, Any],
    env: Mapping[str, str],
    bindings_source: Path,
) -> None:
    """Validate rendered migrate DB URLs, fixed bindings path, and exact RO mount source."""
    migrate_env = _extract_env_map(migrate_cfg)
    for target_key, source_key in (
        ("DATABASE_URL", "MIGRATION_DATABASE_URL"),
        ("ASSET_GRAPH_DATABASE_URL", "MIGRATION_ASSET_GRAPH_DATABASE_URL"),
        ("COORDINATION_DATABASE_URL", "MIGRATION_COORDINATION_DATABASE_URL"),
    ):
        if migrate_env.get(target_key) != env.get(source_key):
            raise ImmutableLaunchError(f"rendered migrate environment mismatch for {target_key}")
    if migrate_env.get("FARDB_POSTGRES_TARGET_BINDINGS_FILE") != FIXED_BINDINGS_CONTAINER_PATH:
        raise ImmutableLaunchError("migrate must bind FARDB_POSTGRES_TARGET_BINDINGS_FILE to fixed container path")
    if not _has_ro_bindings_mount(migrate_cfg, bindings_source):
        raise ImmutableLaunchError("migrate must mount exact target-bindings source read-only at fixed container path")


def validate_rendered_descriptor(
    rendered_doc: Mapping[str, Any],
    approved_images: Mapping[str, str],
    env: Mapping[str, str],
    bindings_source: Path,
) -> None:
    """Validate rendered services, images, pull_policy, profiles, env bindings, and exact RO target-bindings mount."""
    services = rendered_doc.get("services")
    if not isinstance(services, Mapping) or set(services.keys()) != ALLOWED_SERVICES:
        raise ImmutableLaunchError("rendered compose services must match exact set {api, migrate, frontend}")
    for svc_name, svc_cfg in services.items():
        _validate_rendered_service_config(svc_name, svc_cfg, approved_images[svc_name])
    _validate_rendered_api_env(services["api"], env)
    _validate_rendered_migrate_env(services["migrate"], env, bindings_source)


def _docker_context_name(env: Mapping[str, str]) -> str:
    """Return the active Docker context name so inspection and launch share the exact same context."""
    proc = subprocess.run(["docker", "context", "show"], capture_output=True, text=True, env=dict(env), check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise ImmutableLaunchError("unable to determine active Docker context")
    return proc.stdout.strip()


def _docker_inspect_image_id(image_ref: str, context: str, env: Mapping[str, str]) -> str:
    """Inspect a locally loaded Docker image ID in the pinned Docker context without pulling."""
    proc = subprocess.run(
        ["docker", "--context", context, "image", "inspect", "--format", "{{.Id}}", image_ref],
        capture_output=True,
        text=True,
        env=dict(env),
        check=False,
    )
    if proc.returncode != 0:
        raise ImmutableLaunchError("requested immutable image is not loaded locally")
    return proc.stdout.strip()


def _docker_render_compose(compose_file: Path, project_name: str, context: str, env: Mapping[str, str]) -> str:
    """Render the standalone compose file via `docker --context <ctx> compose -p <proj> config`."""
    proc = subprocess.run(
        [
            "docker",
            "--context",
            context,
            "compose",
            "-p",
            project_name,
            "-f",
            str(compose_file),
            "--profile",
            "operator",
            "config",
        ],
        capture_output=True,
        text=True,
        env=dict(env),
        check=False,
    )
    if proc.returncode != 0:
        raise ImmutableLaunchError("docker compose config failed for immutable descriptor")
    return proc.stdout


def _docker_launch_validated(rendered_yaml: str, project_name: str, context: str) -> int:
    """Execute ONLY the validated rendered config via stdin (-f -) in the pinned Docker context (zero temp file)."""
    minimal_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "")}
    cmd = [
        "docker",
        "--context",
        context,
        "compose",
        "-p",
        project_name,
        "-f",
        "-",
        "up",
        "-d",
        "--no-build",
        *NORMAL_LAUNCH_SERVICES,
    ]
    return subprocess.run(cmd, input=rendered_yaml, text=True, env=minimal_env, check=False).returncode


def run_preflight_and_launch(
    compose_file: Path,
    manifest_bytes: bytes,
    env: Mapping[str, str],
    *,
    expected_manifest_sha256: str | None = None,
    manifest_sig_path: Path | None = None,
    manifest_pubkey_path: Path | None = None,
    preflight_only: bool = True,
    project_name: str = "fardb-immutable-rc",
    verify_ed25519: Callable[[bytes, Path, Path], bool] | None = None,
    get_context: Callable[[Mapping[str, str]], str] = _docker_context_name,
    inspect_image: Callable[[str], str] | None = None,
    render_compose: Callable[[Path, Mapping[str, str]], str] | None = None,
    launch_fn: Callable[[str, str, str], int] = _docker_launch_validated,
) -> dict[str, str]:
    """Authenticate manifest, validate descriptor/env/rendered config, and optionally launch runtime services."""
    manifest = authenticate_manifest_bytes(
        manifest_bytes,
        expected_sha256=expected_manifest_sha256,
        signature_path=manifest_sig_path,
        pubkey_path=manifest_pubkey_path,
        verify_ed25519=verify_ed25519,
    )
    validate_descriptor_identity(compose_file, manifest)
    context = get_context(env)
    inspector = inspect_image or (lambda ref: _docker_inspect_image_id(ref, context, env))
    renderer = render_compose or (lambda path, e: _docker_render_compose(path, project_name, context, e))

    approved_images = _validate_images(env, manifest, inspector)
    _validate_db_boundaries(env, manifest)
    bindings_source = _validate_target_bindings_file(env)

    rendered_text = renderer(compose_file, env)
    try:
        rendered_doc = yaml.safe_load(rendered_text)
    except yaml.YAMLError as exc:
        raise ImmutableLaunchError("malformed rendered compose YAML") from exc
    if not isinstance(rendered_doc, Mapping):
        raise ImmutableLaunchError("malformed rendered compose document")
    validate_rendered_descriptor(rendered_doc, approved_images, env, bindings_source)

    if not preflight_only:
        rc = launch_fn(rendered_text, project_name, context)
        if rc != 0:
            raise ImmutableLaunchError(f"immutable compose launch exited with code {rc}")
    return approved_images


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for manifest-authenticated immutable RC preflight and validated launch."""
    parser = argparse.ArgumentParser(description="Fail-closed manifest-authenticated immutable RC launcher")
    parser.add_argument("--compose-file", type=Path, default=Path("docker-compose.immutable-rc.yml"))
    parser.add_argument("--release-manifest", type=Path, required=True)
    parser.add_argument("--manifest-sha256", default=None, help="Separately trusted 64-hex SHA-256 of manifest bytes")
    parser.add_argument(
        "--manifest-sig", type=Path, default=None, help="Detached Ed25519 signature over manifest bytes"
    )
    parser.add_argument("--manifest-pubkey", type=Path, default=None, help="Pinned Ed25519 public key PEM")
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--project-name", default="fardb-immutable-rc")
    args = parser.parse_args(argv)

    try:
        manifest_bytes = args.release_manifest.read_bytes()
        run_preflight_and_launch(
            args.compose_file,
            manifest_bytes,
            os.environ,
            expected_manifest_sha256=args.manifest_sha256,
            manifest_sig_path=args.manifest_sig,
            manifest_pubkey_path=args.manifest_pubkey,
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
