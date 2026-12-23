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


def _declared_api_distributions(repo_root: Path) -> set[str]:
    dists: set[str] = set()
    for line in (repo_root / "requirements-api.txt").read_text(encoding="utf-8").splitlines():
        cleaned = line.split("#")[0].strip()
        if not cleaned:
            continue
        pkg = re.split(r"[=<>!~\[]", cleaned)[0].strip().lower().replace("-", "_")
        if pkg:
            dists.add(pkg)
    return dists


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
