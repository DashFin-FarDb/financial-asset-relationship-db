"""Contract tests for production-container.yml persistence smoke (H-P1-05)."""

from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "production-container.yml"
COMPOSE_PATH = REPO_ROOT / "docker-compose.production.yml"
MIGRATION_RUNBOOK_PATH = REPO_ROOT / "docs" / "runbooks" / "database-migration-authority.md"

GRADIO_WORKFLOWS = (
    REPO_ROOT / ".github" / "workflows" / "docker.yml",
    REPO_ROOT / ".github" / "workflows" / "docker-image.yml",
    REPO_ROOT / ".github" / "workflows" / "docker-publish.yml",
)


@pytest.fixture(name="production_container_raw")
def production_container_raw_fixture() -> str:
    """Return raw production-container.yml text."""
    return WORKFLOW_PATH.read_text(encoding="utf-8")


@pytest.fixture(name="production_container_workflow")
def production_container_workflow_fixture() -> dict:
    """Load production-container.yml with ``on`` normalised for PyYAML 1.1."""
    with open(WORKFLOW_PATH, encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    assert isinstance(data, dict), "production-container.yml must parse to a mapping"
    if True in data and "on" not in data:
        data["on"] = data.pop(True)
    return data


def test_production_container_workflow_exists() -> None:
    """H-P1-05 requires the production container CI workflow."""
    assert WORKFLOW_PATH.is_file()


def test_required_job_id_unchanged(production_container_workflow: dict) -> None:
    """H-P1-04 required check name must remain build-and-smoke-test."""
    assert "build-and-smoke-test" in production_container_workflow["jobs"]


def test_builds_production_dockerfiles(production_container_raw: str) -> None:
    """Production smoke must build API and frontend Dockerfiles, not Gradio."""
    assert "Dockerfile.api" in production_container_raw
    assert "Dockerfile.frontend" in production_container_raw
    assert "-f Dockerfile " not in production_container_raw
    assert "--file Dockerfile " not in production_container_raw


def test_persistence_smoke_uses_durable_volume(production_container_raw: str) -> None:
    """API persistence smoke must mount a durable volume under /data."""
    assert "COMPOSE_PROJECT_NAME: fardb-ci" in production_container_raw
    assert "${COMPOSE_PROJECT_NAME}_api-data" in production_container_raw
    assert "/data" in production_container_raw
    assert "ASSET_GRAPH_DATABASE_URL" in production_container_raw
    assert "sqlite:////data/fardb.db" in production_container_raw


def test_persistence_smoke_rebuilds_then_restarts(production_container_raw: str) -> None:
    """Prove rebuild+persist then container restart before persistence asserts."""
    assert "/api/graph/rebuild" in production_container_raw
    assert "/token" in production_container_raw
    assert "api_persist_seed" in production_container_raw
    assert "api_persist_reload" in production_container_raw


def test_persistence_fields_asserted_after_reload(production_container_raw: str) -> None:
    """Local curl/jq asserts must match hosted persistence gate fields."""
    for marker in (
        "graph_persistence_configured",
        "graph.persistence_enabled",
        "graph.persistence_loaded",
        "graph.startup_source",
        "persisted",
        "/api/assets?per_page=1",
    ):
        assert marker in production_container_raw, f"Missing persistence assert marker: {marker}"


def test_evidence_boundary_excludes_hosted_promotion(production_container_raw: str) -> None:
    """Workflow header must not claim hosted promotion evidence."""
    assert "DOES NOT PROVE" in production_container_raw
    assert "HOSTED_READINESS_BASE_URL" in production_container_raw
    assert "staging-promotion.yml" in production_container_raw
    assert "production-promotion.yml" in production_container_raw


def test_does_not_invoke_loopback_hosted_readiness_script(production_container_raw: str) -> None:
    """Hosted readiness script rejects loopback; CI must not invoke it as a step command."""
    assert "python scripts/check_hosted_readiness.py" not in production_container_raw
    assert "python3 scripts/check_hosted_readiness.py" not in production_container_raw
    # Comment may mention the script to explain why curl/jq is used instead.
    assert "rejects loopback" in production_container_raw


def test_validates_production_compose_config(production_container_raw: str) -> None:
    """CI must validate docker-compose.production.yml renders."""
    assert "docker-compose.production.yml" in production_container_raw
    assert "docker compose -f docker-compose.production.yml config" in production_container_raw


def test_production_compose_declares_persistence_defaults() -> None:
    """Production compose must default graph + auth DB URLs onto the data volume."""
    text = COMPOSE_PATH.read_text(encoding="utf-8")
    assert "api-data:/data" in text
    assert "ASSET_GRAPH_DATABASE_URL" in text
    assert "sqlite:////data/fardb.db" in text


def test_production_compose_declares_explicit_operator_migration() -> None:
    """Migration must use an isolated operator image while sharing the persistence volume."""
    compose = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
    api = compose["services"]["api"]
    migration = compose["services"]["migrate"]

    assert api["read_only"] is True
    assert "no-new-privileges:true" in api["security_opt"]
    assert "/tmp" in api["tmpfs"]
    assert migration["profiles"] == ["operator"]
    assert "no-new-privileges:true" in migration["security_opt"]
    assert migration["command"] == ["python", "-m", "scripts.migrate_database"]
    assert "api-data:/data" in migration["volumes"]
    assert api["image"] == "${FARDB_API_IMAGE:-fardb-api}"
    assert api["build"]["target"] == "runtime"
    assert migration["image"] == "${FARDB_MIGRATION_IMAGE:-fardb-migration}"
    assert migration["build"]["target"] == "migration"
    assert migration["build"]["context"] == api["build"]["context"]
    assert migration["build"]["dockerfile"] == api["build"]["dockerfile"]
    assert "command" not in api
    assert "ADMIN_PASSWORD" not in {str(value).split("=", 1)[0] for value in api["environment"]}
    for variable in (
        "COORDINATION_DATABASE_URL",
        "ADMIN_PASSWORD",
        "ADMIN_EMAIL",
        "ADMIN_FULL_NAME",
        "ADMIN_DISABLED",
    ):
        assert any(str(value).startswith(f"{variable}=") for value in migration["environment"])


def test_api_dockerfile_copies_operator_migration_artifacts() -> None:
    """Production API image must ship schema migrations and the operator command."""
    text = (REPO_ROOT / "Dockerfile.api").read_text(encoding="utf-8")
    assert "COPY migrations/ ./migrations/" in text
    assert "scripts/migrate_database.py" in text
    assert "scripts/bootstrap_database_capability_roles.sql" in text
    assert 'CMD ["sh", "-c", "uvicorn api.main:app' in text


def test_persistence_smoke_uses_packaged_compose_migration(production_container_raw: str) -> None:
    """CI must exercise the production operator profile without a scripts bind mount."""
    operator_command = "docker compose -f docker-compose.production.yml --profile operator run --rm --build migrate"
    migration_runbook = MIGRATION_RUNBOOK_PATH.read_text(encoding="utf-8")
    compact_runbook = " ".join(migration_runbook.split())
    assert operator_command in production_container_raw
    assert operator_command in migration_runbook
    assert "export SECRET_KEY=replace" not in migration_runbook
    assert "export ADMIN_PASSWORD=replace" not in migration_runbook
    assert ': "${SECRET_KEY:?SECRET_KEY must be set}"' in migration_runbook
    assert 'export SECRET_KEY="$(python -c' not in migration_runbook
    assert "test -e .env.local || python -c" in migration_runbook
    assert migration_runbook.count(". ./.env.local") == 2
    assert "do not regenerate the key" in migration_runbook
    assert 'read -r -s -p "Initial admin password: " ADMIN_PASSWORD' in migration_runbook
    routine_operator_command = (
        ': "${SECRET_KEY:?SECRET_KEY must be set}"\n'
        ': "${ADMIN_USERNAME:?ADMIN_USERNAME must remain set for migration}"\n'
        "unset ADMIN_PASSWORD\n"
        f"{operator_command}\n"
    )
    assert routine_operator_command in migration_runbook
    assert "routine migrations must leave that variable unset" in compact_runbook
    assert "scripts:/app/scripts" not in production_container_raw


def test_assets_smoke_requires_positive_integer_total(production_container_raw: str) -> None:
    """Assets persistence smoke must reject non-positive / non-numeric totals."""
    assert "=~ ^[1-9][0-9]*$" in production_container_raw


@pytest.mark.parametrize("workflow_path", GRADIO_WORKFLOWS, ids=lambda p: p.name)
def test_gradio_docker_workflows_labeled_non_production(workflow_path: Path) -> None:
    """Gradio Docker workflows must be explicitly labeled non-production."""
    assert workflow_path.is_file()
    text = workflow_path.read_text(encoding="utf-8")
    assert "non-production" in text.lower()
    assert "Gradio" in text
    assert "production-container.yml" in text


def test_gradio_dockerfile_marked_non_production() -> None:
    """Root Dockerfile must declare Gradio as non-production."""
    text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "NON-PRODUCTION" in text
    assert "Dockerfile.api" in text
    assert ".github/workflows/production-container.yml" in text


def test_gradio_dockerfile_is_multistage_without_runtime_compilers() -> None:
    """Gradio runtime stage must not ship compilers or curl (Snyk Container OS noise)."""
    text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "AS builder" in text
    assert "AS runtime" in text
    runtime = text.split("AS runtime", 1)[1]
    assert "gcc" not in runtime
    assert "g++" not in runtime
    assert "make" not in runtime
    assert "apt-get install" not in runtime
    assert "apt-get update" not in runtime
    assert "urllib.request" in runtime


def test_production_compose_avoids_curl_healthchecks_and_supports_immutable_override() -> None:
    """Production compose must not rely on removed curl binary and must support build-free digest override."""
    compose = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
    for svc_name in ("api", "tlpt-api"):
        hc_test = " ".join(str(x) for x in compose["services"][svc_name]["healthcheck"]["test"])
        assert "curl" not in hc_test, f"{svc_name} healthcheck must not depend on removed curl binary"
        assert "urllib.request" in hc_test
    assert compose["services"]["frontend"]["image"] == "${FARDB_FRONTEND_IMAGE:-fardb-frontend}"

    override_path = REPO_ROOT / "docker-compose.immutable-rc.yml"
    assert override_path.is_file()
    override_raw = override_path.read_text(encoding="utf-8")
    override_doc = yaml.safe_load(override_raw)
    assert set(override_doc["services"].keys()) == {"api", "migrate", "frontend"}
    for svc_name, svc_cfg in override_doc["services"].items():
        assert "build" not in svc_cfg, f"{svc_name} must not define a build block"
        assert svc_cfg.get("pull_policy") == "never", f"{svc_name} must hard-code pull_policy: never"
    for var in ("FARDB_API_IMAGE", "FARDB_MIGRATION_IMAGE", "FARDB_FRONTEND_IMAGE"):
        assert f"${{{var}:?" in override_raw
    for db_var in (
        "DATABASE_URL",
        "ASSET_GRAPH_DATABASE_URL",
        "COORDINATION_DATABASE_URL",
        "MIGRATION_DATABASE_URL",
        "MIGRATION_ASSET_GRAPH_DATABASE_URL",
        "MIGRATION_COORDINATION_DATABASE_URL",
    ):
        assert f"${{{db_var}:?" in override_raw
    assert "sqlite:////" not in override_raw
    assert "tlpt" not in override_doc["services"]
    assert "FARDB_IMAGE_PULL_POLICY" not in override_raw
