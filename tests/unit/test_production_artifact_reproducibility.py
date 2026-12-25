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

# Imports explicitly provided as direct dependencies of pinned runtime SDKs or optional try/except integrations:
# - botocore: core runtime dependency of pinned boto3==1.44.15
# - certifi: core TLS trust store dependency of requests
# - typing_extensions: core typing backport dependency of pydantic/fastapi
# - opentelemetry: optional OTLP tracing guarded by try/except in src/observability/tracing.py
_ALLOWED_OPTIONAL_OR_SDK_IMPORTS: frozenset[str] = frozenset(
    {"botocore", "certifi", "typing_extensions", "opentelemetry"}
)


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
    for required_pkg in ("anyio", "limits", "python_multipart", "cryptography", "redis", "fastapi", "pydantic"):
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
        "cryptography",
        "fastapi",
        "limits",
        "pydantic",
        "python_multipart",
        "redis",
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
