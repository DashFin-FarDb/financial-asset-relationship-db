"""
Comprehensive tests specifically for pr-agent.yml workflow.
Tests the duplicate key fix and PR Agent-specific functionality.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml


class TestPRAgentWorkflowDuplicateKeyRegression:
    """Regression tests for the duplicate Setup Python key fix."""

    @pytest.fixture
    def workflow_file(self) -> Path:
        """
        Get the path to the GitHub Actions workflow file for the PR agent.

        Returns:
            Path: Path to .github/workflows/pr-agent.yml
        """
        return Path(".github/workflows/pr-agent.yml")

    @pytest.fixture
    def workflow_content(self, workflow_file: Path) -> dict[str, Any]:
        """
        Parse the GitHub Actions workflow YAML file into a Python mapping.

        Parameters:
            workflow_file (Path): Path to the workflow YAML file.

        Returns:
            Dict[str, Any]: Parsed YAML content as a dictionary.
        """
        with open(workflow_file, encoding="utf-8") as f:
            return yaml.safe_load(f)

    @pytest.fixture
    def workflow_raw(self, workflow_file: Path) -> str:
        """
        Get the raw text of the workflow file for text-based validation.

        Returns:
            The file contents decoded as UTF-8.
        """
        with open(workflow_file, encoding="utf-8") as f:
            return f.read()

    def test_no_duplicate_step_name_setup_python(self, workflow_content: dict[str, Any]):
        """Test that there's no duplicate 'Setup Python' step name."""
        for job_name, job_config in workflow_content.get("jobs", {}).items():
            steps = job_config.get("steps", [])
            setup_python_count = sum(1 for step in steps if step.get("name") == "Setup Python")

            assert (
                setup_python_count <= 1
            ), f"Job '{job_name}' has {setup_python_count} 'Setup Python' steps, expected at most 1"

    def test_no_duplicate_with_blocks_in_setup_python(self, workflow_raw: str):
        """Test that Setup Python step doesn't have duplicate 'with:' blocks."""
        # Split into lines and check for pattern of duplicate 'with:' after Setup Python
        lines = workflow_raw.split("\n")

        for i, line in enumerate(lines):
            if "name: Setup Python" in line:
                # Check next 10 lines for duplicate 'with:' keywords
                with_count = 0
                for j in range(i + 1, min(i + 11, len(lines))):
                    if re.match(r"^\s+with:\s*$", lines[j]):
                        with_count += 1
                    # Stop at next step
                    if re.match(r"^\s+- name:", lines[j]) and j != i:
                        break

                assert with_count <= 1, f"Setup Python step at line {i + 1} has {with_count} 'with:' blocks, expected 1"

    def test_setup_python_single_python_version_definition(self, workflow_raw: str):
        """Test that python-version is defined only once per Setup Python step."""
        lines = workflow_raw.split("\n")

        for i, line in enumerate(lines):
            if "name: Setup Python" in line:
                # Count python-version definitions in next lines until next step
                version_count = 0
                for j in range(i + 1, min(i + 15, len(lines))):
                    if "python-version" in lines[j]:
                        version_count += 1
                    # Stop at next step
                    if re.match(r"^\s+- name:", lines[j]):
                        break

                assert (
                    version_count == 1
                ), f"Setup Python at line {i + 1} has {version_count} python-version definitions, expected 1"


class TestPRAgentWorkflowStructureValidation:
    """Validate the overall structure of pr-agent.yml."""

    @pytest.fixture
    def workflow_content(self) -> dict[str, Any]:
        """
        Load and parse the repository's pr-agent GitHub Actions workflow YAML.

        Returns:
            dict: The workflow content parsed from .github/workflows/pr-agent.yml
            as a mapping of YAML keys to Python objects.
        """
        with open(".github/workflows/pr-agent.yml", encoding="utf-8") as f:
            return yaml.safe_load(f)

    def test_has_pr_agent_trigger_job(self, workflow_content: dict[str, Any]):
        """
        Verify the workflow defines a top-level job named "pr-agent-action".

        Parameters:
            workflow_content (Dict[str, Any]): Parsed YAML content of the workflow file.
        """
        assert "jobs" in workflow_content
        assert "pr-agent-action" in workflow_content["jobs"], "Workflow should have 'pr-agent-action' job"

    def test_has_auto_merge_check_job(self, workflow_content: dict[str, Any]):
        """Test that workflow has the auto-merge-check job."""
        assert "auto-merge-check" in workflow_content.get("jobs", {}), "Workflow should have 'auto-merge-check' job"

    def test_has_dependency_update_job(self, workflow_content: dict[str, Any]):
        """Test that workflow has the dependency-update job."""
        assert "dependency-update" in workflow_content.get("jobs", {}), "Workflow should have 'dependency-update' job"

    def test_does_not_trigger_on_pr_events(self, workflow_content: dict[str, Any]):
        """The retired automatic agent must not fan out on every PR update."""
        triggers = workflow_content.get("on", {})
        assert set(triggers) == {"issue_comment"}
        assert triggers["issue_comment"]["types"] == ["created"]

    def test_does_not_trigger_on_pr_review(self, workflow_content: dict[str, Any]):
        """Review activity must not start duplicated CI or post acknowledgements."""
        triggers = workflow_content.get("on", {})
        assert "pull_request_review" not in triggers

    def test_trigger_on_issue_comment(self, workflow_content: dict[str, Any]):
        """
        Check that the workflow includes an `issue_comment` trigger (used for @copilot mentions).

        Parameters:
            workflow_content (Dict[str, Any]): Parsed workflow YAML as a dictionary.
        """
        triggers = workflow_content.get("on", {})
        assert "issue_comment" in triggers, "Workflow should trigger on issue_comment events for @copilot mentions"

    def test_active_job_requires_trusted_pr_commenter(self, workflow_content: dict[str, Any]):
        """Only trusted repository roles may invoke the explicit PR command."""
        job = workflow_content["jobs"]["pr-agent-action"]
        condition = job["if"]

        assert "github.event.issue.pull_request" in condition
        assert "contains(github.event.comment.body, '@copilot')" in condition

        association_gate = re.search(
            r"contains\(fromJSON\('([^']+)'\),\s*github\.event\.comment\.author_association\)",
            condition,
        )
        assert association_gate is not None, "PR Agent must gate commands by author association"
        assert set(json.loads(association_gate.group(1))) == {
            "OWNER",
            "MEMBER",
            "COLLABORATOR",
        }

    def test_active_job_keeps_minimum_permissions(self, workflow_content: dict[str, Any]):
        """The trusted-commenter gate must not expand the active job's authority."""
        assert workflow_content["jobs"]["pr-agent-action"]["permissions"] == {
            "contents": "read",
            "pull-requests": "read",
            "issues": "write",
        }


class TestPRAgentWorkflowSetupSteps:
    """Test the setup steps in pr-agent workflow."""

    @pytest.fixture
    def pr_agent_job(self) -> dict[str, Any]:
        """
        Return the configuration for the 'pr-agent-action' job from the workflow file.

        Returns:
            job (Dict[str, Any]): Mapping of the 'pr-agent-action' job as defined in .github/workflows/pr-agent.yml
        """
        with open(".github/workflows/pr-agent.yml", encoding="utf-8") as f:
            workflow = yaml.safe_load(f)
        return workflow["jobs"]["pr-agent-action"]

    def test_checkout_step_exists(self, pr_agent_job: dict[str, Any]):
        """
        Assert the job contains at least one checkout step that uses actions/checkout.

        Parameters:
            pr_agent_job (Dict[str, Any]): Parsed job dictionary from the workflow YAML; inspected for a `steps` list.
        """
        steps = pr_agent_job.get("steps", [])
        checkout_steps = [step for step in steps if step.get("uses", "").startswith("actions/checkout")]
        assert len(checkout_steps) >= 1, "Job should have checkout step"

    def test_setup_python_exists(self, pr_agent_job: dict[str, Any]):
        """
        Assert the job contains exactly one step named "Setup Python".

        Parameters:
            pr_agent_job (Dict[str, Any]): Parsed job configuration from the
            workflow YAML; expected to include a 'steps' list.
        """
        steps = pr_agent_job.get("steps", [])
        python_steps = [step for step in steps if step.get("name") == "Setup Python"]
        assert len(python_steps) == 1, "Job should have exactly one Setup Python step"

    def test_setup_nodejs_exists(self, pr_agent_job: dict[str, Any]):
        """Assert that the job includes at least one step named "Setup Node.js"."""
        steps = pr_agent_job.get("steps", [])
        node_steps = [step for step in steps if step.get("name") == "Setup Node.js"]
        assert len(node_steps) >= 1, "Job should have Setup Node.js step"

    def test_python_version_is_311(self, pr_agent_job: dict[str, Any]):
        """Test that Python 3.11 is specified."""
        steps = pr_agent_job.get("steps", [])
        for step in steps:
            if step.get("name") == "Setup Python":
                version = step.get("with", {}).get("python-version")
                assert version == "3.11", f"Expected Python version '3.11', got '{version}'"

    def test_nodejs_version_is_22(self, pr_agent_job: dict[str, Any]):
        """Test that the supported Node.js 22 baseline is specified."""
        steps = pr_agent_job.get("steps", [])
        for step in steps:
            if step.get("name") == "Setup Node.js":
                version = step.get("with", {}).get("node-version")
                assert version == "22", f"Expected Node.js version '22', got '{version}'"

    def test_setup_order_correct(self, pr_agent_job: dict[str, Any]):
        """
        Ensure the pr-agent-action job's setup steps are ordered: checkout, Setup Python, then Setup Node.js.

        Parameters:
            pr_agent_job (Dict[str, Any]): Parsed job dictionary for the pr-agent-action job from the workflow YAML.
        """
        steps = pr_agent_job.get("steps", [])

        checkout_idx = None
        python_idx = None
        node_idx = None

        for i, step in enumerate(steps):
            if step.get("uses", "").startswith("actions/checkout"):
                checkout_idx = i
            elif step.get("name") == "Setup Python":
                python_idx = i
            elif step.get("name") == "Setup Node.js":
                node_idx = i

        if checkout_idx is not None and python_idx is not None:
            assert checkout_idx < python_idx, "Checkout should come before Setup Python"

        if python_idx is not None and node_idx is not None:
            assert python_idx < node_idx, "Setup Python should come before Setup Node.js"
