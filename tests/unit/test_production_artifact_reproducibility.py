"""Audit Objective 13: reproducible production artifacts, runtime imports/deps, SBOM, and provenance."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

# Map import module names to their PyPI distribution names in requirements-api.txt.
_IMPORT_TO_DIST: dict[str, str] = {
    "jwt": "pyjwt",
    "psycopg2": "psycopg2_binary",
    "yaml": "pyyaml",
    "markdown": "markdown",
    "sentry_sdk": "sentry_sdk",
    "botocore": "boto3",
    "certifi": "requests",
    "typing_extensions": "pydantic",
    # Optional telemetry import guarded by try/except in src/observability.
    "opentelemetry": "prometheus_client",
}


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


def test_runtime_third_party_imports_are_declared_in_requirements_api() -> None:
    """Every directly imported third-party runtime package in api/ and src/ is declared in requirements-api.txt."""
    repo_root = Path(__file__).resolve().parents[2]
    declared = _declared_api_distributions(repo_root)
    stdlib = sys.stdlib_module_names | {"api", "src", "scripts"}

    missing: set[str] = set()
    for folder in ("api", "src"):
        for py_file in (repo_root / folder).rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        mod = alias.name.split(".")[0]
                        if mod not in stdlib:
                            dist = _IMPORT_TO_DIST.get(mod, mod.lower().replace("-", "_"))
                            if dist not in declared:
                                missing.add(mod)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    mod = node.module.split(".")[0]
                    if mod not in stdlib:
                        dist = _IMPORT_TO_DIST.get(mod, mod.lower().replace("-", "_"))
                        if dist not in declared:
                            missing.add(mod)

    assert missing == set(), f"Undeclared runtime imports missing from requirements-api.txt: {sorted(missing)}"
    for required_pkg in ("anyio", "limits", "python_multipart", "cryptography", "redis", "fastapi", "pydantic"):
        assert required_pkg in declared


def test_production_dockerfile_and_workflow_emit_provenance_and_sbom() -> None:
    """Dockerfile.api and production-container.yml enforce non-root runtime, OCI provenance, and SPDX SBOM."""
    repo_root = Path(__file__).resolve().parents[2]
    dockerfile = (repo_root / "Dockerfile.api").read_text(encoding="utf-8")
    assert "USER appuser" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "org.opencontainers.image.revision" in dockerfile
    assert "org.opencontainers.image.source" in dockerfile
    assert "sha256sum -c -" in dockerfile

    workflow = (repo_root / ".github/workflows/production-container.yml").read_text(encoding="utf-8")
    assert "--build-arg VCS_REF=" in workflow
    assert "anchore/sbom-action@" in workflow
    assert "production-api-sbom-spdx" in workflow
    assert "spdx-json" in workflow
