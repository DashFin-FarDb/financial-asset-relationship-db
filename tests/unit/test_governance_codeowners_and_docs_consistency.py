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
        "/supabase/ledgers/",
        "/supabase/ledger-profiles.json",
        "/.github/workflows/staging-promotion.yml",
        "/.github/workflows/production-promotion.yml",
        "/Dockerfile.api",
        "/AGENTS.md",
    ):
        assert required_path in entries, f"Missing CODEOWNERS entry for {required_path}"
        assert (
            "@DashFin-FarDb/fardb" in entries[required_path]
        ), f"CODEOWNERS entry for {required_path} must assign verified admin team @DashFin-FarDb/fardb"
        target_path = repo_root / required_path.lstrip("/")
        assert target_path.exists(), f"CODEOWNERS target path does not exist: {required_path}"


def test_obsolete_unused_ecosystem_workflows_removed() -> None:
    """Obsolete Go and JFrog OIDC example template workflows are absent from .github/workflows/."""
    repo_root = Path(__file__).resolve().parents[2]
    for obsolete in (".github/workflows/go.yml", ".github/workflows/jfrog-github-oidc-example.yml"):
        assert not (repo_root / obsolete).exists(), f"Obsolete workflow still present: {obsolete}"


def test_production_architecture_docs_are_consistent() -> None:
    """AGENTS.md, ADR 0001, and enterprise-readiness index semantically agree on production architecture and links."""
    repo_root = Path(__file__).resolve().parents[2]
    agents = (repo_root / "AGENTS.md").read_text(encoding="utf-8")
    assert "**Production:** FastAPI backend (api/) + Next.js frontend (frontend/)" in agents
    assert "**Non-Production:** Gradio UI (app.py)" in agents

    adr_0001 = (repo_root / "docs/adr/0001-production-architecture.md").read_text(encoding="utf-8")
    assert "FastAPI backend + Next.js frontend as the production architecture" in adr_0001
    assert "demoted to non-production status" in adr_0001

    index_doc = (repo_root / "docs/enterprise-readiness-index.md").read_text(encoding="utf-8")
    assert "[release evidence pack](release-evidence-pack.md)" in index_doc
    assert "[State machine and operating authority](governance/state-machine-and-operating-authority.md)" in index_doc
    assert (repo_root / "docs/release-evidence-pack.md").is_file()
    assert (repo_root / "docs/governance/state-machine-and-operating-authority.md").is_file()
