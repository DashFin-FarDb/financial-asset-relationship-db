"""Audit Objective 13: reproducible production artifacts, runtime imports/deps, SBOM, and provenance."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

# Map import module names to their exact PyPI distribution names in requirements-api.txt.
_IMPORT_TO_DIST: dict[str, str] = {
    "jwt": "pyjwt",
    "psycopg2": "psycopg2_binary",
    "yaml": "pyyaml",
    "markdown": "markdown",
    "sentry_sdk": "sentry_sdk",
}

# Imports explicitly provided as optional try/except integrations:
# - opentelemetry: optional OTLP tracing guarded by try/except in src/observability/tracing.py
# botocore, certifi, and typing_extensions are declared directly in requirements-api.txt (P2-NEW-003).
_ALLOWED_OPTIONAL_OR_SDK_IMPORTS: frozenset[str] = frozenset({"opentelemetry"})


def _declared_distributions(req_path: Path) -> set[str]:
    dists: set[str] = set()
    for line in req_path.read_text(encoding="utf-8").splitlines():
        cleaned = line.split("#")[0].strip()
        if not cleaned:
            continue
        pkg = re.split(r"[=<>!~\[]", cleaned)[0].strip().lower().replace("-", "_")
        if pkg:
            dists.add(pkg)
    return dists


def _declared_specifiers(req_path: Path) -> dict[str, str]:
    specs: dict[str, str] = {}
    for line in req_path.read_text(encoding="utf-8").splitlines():
        cleaned = line.split("#")[0].strip()
        if not cleaned:
            continue
        match = re.match(r"([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?(.*)", cleaned)
        if match:
            pkg = match.group(1).strip().lower().replace("-", "_")
            specs[pkg] = match.group(2).strip()
    return specs


def _declared_api_distributions(repo_root: Path) -> set[str]:
    return _declared_distributions(repo_root / "requirements-api.txt")


def _resolve_local_module(repo_root: Path, mod_name: str) -> Path | None:
    parts = mod_name.split(".")
    cand_file = repo_root.joinpath(*parts).with_suffix(".py")
    if cand_file.is_file():
        return cand_file
    cand_pkg = repo_root.joinpath(*parts, "__init__.py")
    if cand_pkg.is_file():
        return cand_pkg
    return None


def _relative_import_targets(py_file: Path, node: ast.ImportFrom) -> list[Path]:
    """Return local file paths referenced by a relative ``from ... import ...`` node."""
    base = py_file.parent
    for _ in range(node.level - 1):
        base = base.parent
    targets: list[Path] = []
    if node.module:
        rel_parts = node.module.split(".")
        targets.extend([base.joinpath(*rel_parts).with_suffix(".py"), base.joinpath(*rel_parts, "__init__.py")])
    for alias in node.names:
        targets.extend([base.joinpath(alias.name).with_suffix(".py"), base.joinpath(alias.name, "__init__.py")])
    return [cand for cand in targets if cand.is_file()]


def _extract_file_imports(repo_root: Path, py_file: Path, stdlib: frozenset[str]) -> tuple[list[Path], set[str]]:
    """Return ``(local_targets, third_party_roots)`` imported by ``py_file``."""
    local_targets: list[Path] = []
    third_party: set[str] = set()
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in ("api", "src"):
                    target = _resolve_local_module(repo_root, alias.name)
                    if target:
                        local_targets.append(target)
                elif top not in stdlib:
                    third_party.add(top)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                local_targets.extend(_relative_import_targets(py_file, node))
            elif node.module:
                top = node.module.split(".")[0]
                if top in ("api", "src"):
                    target = _resolve_local_module(repo_root, node.module)
                    if target:
                        local_targets.append(target)
                    for alias in node.names:
                        sub = _resolve_local_module(repo_root, f"{node.module}.{alias.name}")
                        if sub:
                            local_targets.append(sub)
                elif top not in stdlib:
                    third_party.add(top)
    return local_targets, third_party


def _collect_reachable_api_third_party_imports(repo_root: Path, stdlib: frozenset[str]) -> set[str]:
    """Collect third-party top-level module names imported by api/ and all local modules reachable from api/."""
    visited: set[Path] = set()
    queue: list[Path] = sorted((repo_root / "api").rglob("*.py"))
    found: set[str] = set()

    while queue:
        py_file = queue.pop(0)
        if py_file in visited:
            continue
        visited.add(py_file)
        local_targets, third_party = _extract_file_imports(repo_root, py_file, stdlib)
        found.update(third_party)
        queue.extend(t for t in local_targets if t not in visited)
    return found


def _collect_third_party_imports(repo_root: Path, stdlib: frozenset[str]) -> set[str]:
    """Collect all non-stdlib top-level module names imported under api/ and src/."""
    found: set[str] = set()
    for folder in ("api", "src"):
        for py_file in (repo_root / folder).rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        mod = alias.name.split(".")[0]
                        if mod not in stdlib:
                            found.add(mod)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    mod = node.module.split(".")[0]
                    if mod not in stdlib:
                        found.add(mod)
    return found


def test_runtime_third_party_imports_are_declared_in_requirements_api() -> None:
    """Every directly imported third-party runtime package in api/ and src/ is declared in requirements-api.txt."""
    repo_root = Path(__file__).resolve().parents[2]
    declared = _declared_api_distributions(repo_root)
    stdlib = frozenset(sys.stdlib_module_names | {"api", "src", "scripts"})

    missing = {
        mod
        for mod in _collect_third_party_imports(repo_root, stdlib)
        if mod not in _ALLOWED_OPTIONAL_OR_SDK_IMPORTS
        and _IMPORT_TO_DIST.get(mod, mod.lower().replace("-", "_")) not in declared
    }

    assert missing == set(), f"Undeclared runtime imports missing from requirements-api.txt: {sorted(missing)}"
    for required_pkg in (
        "anyio",
        "botocore",
        "certifi",
        "limits",
        "python_multipart",
        "cryptography",
        "redis",
        "fastapi",
        "pydantic",
        "typing_extensions",
    ):
        assert required_pkg in declared


def test_slim_api_requirements_covers_reachable_runtime_imports() -> None:
    """Every third-party runtime package reachable from api/ is declared in api/requirements.txt (NEW-007)."""
    repo_root = Path(__file__).resolve().parents[2]
    slim_req = repo_root / "api" / "requirements.txt"
    full_req = repo_root / "requirements-api.txt"

    declared_slim = _declared_distributions(slim_req)
    stdlib = frozenset(sys.stdlib_module_names | {"api", "src", "scripts"})
    # yfinance is lazily imported only when USE_REAL_DATA_FETCHER=true and intentionally excluded from slim Vercel deps.
    slim_allowed_optional = _ALLOWED_OPTIONAL_OR_SDK_IMPORTS | {"yfinance"}

    missing = {
        mod
        for mod in _collect_reachable_api_third_party_imports(repo_root, stdlib)
        if mod not in slim_allowed_optional
        and _IMPORT_TO_DIST.get(mod, mod.lower().replace("-", "_")) not in declared_slim
    }
    assert missing == set(), f"Undeclared slim runtime imports missing from api/requirements.txt: {sorted(missing)}"
    for required_pkg in (
        "anyio",
        "boto3",
        "botocore",
        "cryptography",
        "fastapi",
        "limits",
        "pydantic",
        "python_multipart",
        "redis",
        "typing_extensions",
    ):
        assert required_pkg in declared_slim

    # Version constraints for every package declared in api/requirements.txt must match requirements-api.txt.
    slim_specs = _declared_specifiers(slim_req)
    full_specs = _declared_specifiers(full_req)
    mismatched = {
        pkg: (slim_specs[pkg], full_specs[pkg])
        for pkg in slim_specs
        if pkg in full_specs and slim_specs[pkg] != full_specs[pkg]
    }
    assert (
        mismatched == {}
    ), f"Version specifier mismatch between api/requirements.txt and requirements-api.txt: {mismatched}"


def test_production_dockerfile_and_workflow_emit_provenance_and_sbom() -> None:
    """Dockerfile.api runtime stage and production-container.yml enforce non-root, OCI provenance, and SPDX SBOM."""
    repo_root = Path(__file__).resolve().parents[2]
    dockerfile = (repo_root / "Dockerfile.api").read_text(encoding="utf-8")
    assert "sha256sum -c -" in dockerfile
    # Scope non-root, healthcheck, and provenance checks strictly to the final runtime stage.
    stages = re.split(r"(?m)^FROM\s+", dockerfile)
    runtime_stage = stages[-1]
    assert re.search(r"(?m)^USER\s+appuser\b", runtime_stage), "Final runtime stage must run as appuser"
    assert re.search(r"(?m)^HEALTHCHECK\b", runtime_stage), "Final runtime stage must define HEALTHCHECK"
    assert 'org.opencontainers.image.revision="${VCS_REF}"' in runtime_stage
    assert "org.opencontainers.image.source=" in runtime_stage

    workflow = (repo_root / ".github/workflows/production-container.yml").read_text(encoding="utf-8")
    assert "--build-arg VCS_REF=" in workflow
    assert "anchore/sbom-action@" in workflow
    assert "production-api-sbom-spdx" in workflow
    assert "spdx-json" in workflow


def test_production_dockerfiles_and_lockfile_pin_build_inputs() -> None:
    """Production Dockerfiles digest-pin base images, avoid floating apt-get, and hash-lock Python deps."""
    repo_root = Path(__file__).resolve().parents[2]
    api_dockerfile = (repo_root / "Dockerfile.api").read_text(encoding="utf-8")
    frontend_dockerfile = (repo_root / "Dockerfile.frontend").read_text(encoding="utf-8")
    lockfile = repo_root / "requirements-api.lock"

    assert re.search(r"(?m)^FROM\s+python:3\.12-slim@sha256:[0-9a-f]{64}\s+AS\s+base\b", api_dockerfile)
    assert "apt-get" not in api_dockerfile
    assert "pip install --no-cache-dir --require-hashes --no-deps -r requirements-api.lock" in api_dockerfile
    assert re.search(r"(?m)^FROM\s+node:22-trixie-slim@sha256:[0-9a-f]{64}\s+AS\s+builder\b", frontend_dockerfile)
    assert re.search(r"(?m)^FROM\s+node:22-trixie-slim@sha256:[0-9a-f]{64}\s+AS\s+runner\b", frontend_dockerfile)
    assert "rm -rf /usr/local/lib/node_modules/npm" in frontend_dockerfile
    assert 'CMD ["./node_modules/.bin/next", "start"]' in frontend_dockerfile
    assert 'org.opencontainers.image.revision="${VCS_REF}"' in frontend_dockerfile

    assert lockfile.is_file(), "requirements-api.lock must exist"
    locked_pkgs = _validate_hash_locked_requirements(lockfile.read_text(encoding="utf-8"))
    declared_api = {re.sub(r"[-_.]+", "_", pkg.lower()) for pkg in _declared_api_distributions(repo_root)}
    missing_from_lock = sorted(declared_api - locked_pkgs)
    assert (
        missing_from_lock == []
    ), f"requirements-api.txt packages missing from requirements-api.lock: {missing_from_lock}"


_FULL_SHA256_HASH_LINE = re.compile(r"^--hash=sha256:[0-9a-f]{64}(?:\s*\\)?$")


def _record_lockfile_hash(raw: str, stripped: str, current_pkg: str | None, has_hash: dict[str, bool]) -> None:
    """Validate and record one --hash=sha256 line against the active locked package."""
    if current_pkg is None:
        raise AssertionError(f"Orphaned hash line without package in lockfile: {raw}")
    if not _FULL_SHA256_HASH_LINE.fullmatch(stripped):
        raise AssertionError(f"Malformed --hash=sha256 digest in lockfile: {raw}")
    has_hash[current_pkg] = True


def _parse_locked_package_name(raw: str, stripped: str) -> str:
    """Parse and normalize one pinned requirement line from requirements-api.lock."""
    match = re.match(r"^([A-Za-z0-9_.-]+)==([^\\\s]+)", stripped)
    if match is None:
        raise AssertionError(f"Unpinned line in requirements-api.lock: {raw}")
    return re.sub(r"[-_.]+", "_", match.group(1).lower())


def _validate_hash_locked_requirements(lock_text: str) -> set[str]:
    """Validate that every locked requirement carries at least one full 64-hex SHA-256 hash."""
    current_pkg: str | None = None
    has_hash: dict[str, bool] = {}
    for raw in lock_text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("--hash="):
            _record_lockfile_hash(raw, stripped, current_pkg, has_hash)
            continue
        current_pkg = _parse_locked_package_name(raw, stripped)
        has_hash.setdefault(current_pkg, False)

    if not has_hash:
        raise AssertionError("requirements-api.lock must declare locked packages")
    missing_hashes = sorted(pkg for pkg, ok in has_hash.items() if not ok)
    if missing_hashes:
        raise AssertionError(f"Packages missing valid --hash=sha256 in requirements-api.lock: {missing_hashes}")
    return set(has_hash)


def test_lockfile_validator_rejects_malformed_and_missing_hashes() -> None:
    """Negative controls: malformed, truncated, non-hex, or missing SHA-256 hashes must fail."""
    valid_digest = "a" * 64
    assert _validate_hash_locked_requirements(f"fastapi==0.135.1 \\\n    --hash=sha256:{valid_digest}\n") == {
        "fastapi"
    }

    for bad_lock, expected_msg in (
        ("fastapi==0.135.1 \\\n    --hash=sha256:short\n", "Malformed --hash=sha256"),
        (f"fastapi==0.135.1 \\\n    --hash=sha256:{"A" * 64}\n", "Malformed --hash=sha256"),
        (f"fastapi==0.135.1 \\\n    --hash=sha512:{valid_digest}\n", "Malformed --hash=sha256"),
        ("fastapi==0.135.1\n", "missing valid --hash=sha256"),
        (f"--hash=sha256:{valid_digest}\n", "Orphaned hash line"),
    ):
        try:
            _validate_hash_locked_requirements(bad_lock)
        except AssertionError as exc:
            assert expected_msg in str(exc), f"Unexpected error {exc!r} for {bad_lock!r}"
        else:
            raise AssertionError(f"Expected validation failure for {bad_lock!r}")
