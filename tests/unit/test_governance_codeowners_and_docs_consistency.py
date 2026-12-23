"""Audit Objective 14: CODEOWNERS, authority boundaries, obsolete CI workflows, and doc consistency."""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def test_codeowners_covers_authority_migration_and_promotion_boundaries() -> None:
    """CODEOWNERS exists and explicitly governs authority, migration, container, and promotion paths."""
    repo_root = Path(__file__).resolve().parents[2]
    codeowners = repo_root / ".github/CODEOWNERS"
    assert codeowners.is_file(), ".github/CODEOWNERS is required"
    entries: dict[str, list[str]] = {}
    for line in codeowners.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        assert len(parts) >= 2, f"CODEOWNERS rule missing owner: {stripped!r}"
        entries[parts[0]] = parts[1:]

    for required_path in (
        "/api/auth.py",
        "/api/resource_authority.py",
        "/src/data/resource_authority.py",
        "/supabase/migrations/",
        "/.github/workflows/staging-promotion.yml",
        "/.github/workflows/production-promotion.yml",
        "/Dockerfile.api",
        "/AGENTS.md",
    ):
        assert required_path in entries, f"Missing CODEOWNERS entry for {required_path}"
        assert (
            "@DashFin-FarDb/maintainers" in entries[required_path]
        ), f"CODEOWNERS entry for {required_path} must assign @DashFin-FarDb/maintainers"


def test_obsolete_unused_ecosystem_workflows_removed() -> None:
    """Obsolete Go and JFrog OIDC example template workflows are absent from .github/workflows/."""
    repo_root = Path(__file__).resolve().parents[2]
    for obsolete in (".github/workflows/go.yml", ".github/workflows/jfrog-github-oidc-example.yml"):
        assert not (repo_root / obsolete).exists(), f"Obsolete workflow still present: {obsolete}"


def test_production_architecture_docs_are_consistent() -> None:
    """AGENTS.md and enterprise-readiness docs consistently declare FastAPI + Next.js production architecture."""
    repo_root = Path(__file__).resolve().parents[2]
    agents = (repo_root / "AGENTS.md").read_text(encoding="utf-8")
    assert "FastAPI backend (api/) + Next.js frontend (frontend/)" in agents
    assert "Gradio UI (app.py)" in agents

    index_doc = (repo_root / "docs/enterprise-readiness-index.md").read_text(encoding="utf-8")
    assert "release-evidence-pack.md" in index_doc
    assert "governance/state-machine-and-operating-authority.md" in index_doc
