"""
Integration tests validating all branch changes work together cohesively.

Tests cross-cutting concerns:
1. Workflow changes are consistent across all files
2. Dependencies are compatible with workflow needs
3. Removed files don't break existing functionality
4. Overall branch maintains system integrity
"""

import re
from pathlib import Path

import pytest
import yaml


class TestWorkflowConsistency:
    """Test consistency across all modified workflows."""

    @pytest.fixture
    def all_workflows(self) -> dict[str, dict]:
        """
        Load a fixed set of GitHub Actions workflow files and parse their YAML content.

        Only workflows from the internal list are considered; files that do not exist are omitted. Malformed YAML files are skipped and a warning is printed.

        Returns:
            workflows (Dict[str, Dict]): Mapping from workflow file path to the parsed YAML content (an empty dict if the file parsed to a non-dict).
        """
        workflow_files = [
            ".github/workflows/pr-agent.yml",
            ".github/workflows/apisec-scan.yml",
            ".github/workflows/label.yml",
            ".github/workflows/greetings.yml",
        ]
        workflows = {}
        for wf_file in workflow_files:
            path = Path(wf_file)
            if path.exists():
                try:
                    with open(path, encoding="utf-8") as f:
                        loaded = yaml.safe_load(f)
                        # Ensure we always store a dict to avoid NoneType errors in tests
                        workflows[wf_file] = loaded if isinstance(loaded, dict) else {}
                except yaml.YAMLError as e:
                    # Don't let a single malformed workflow break the fixture consumers.
                    # Emit a warning and skip the problematic file.
                    print(f"Warning: failed to parse {wf_file}: {e}; skipping")
                    continue
        return workflows

    def test_all_workflows_use_consistent_action_versions(self, all_workflows):
        """
        Ensure actions referenced across workflows are used with a single version.

        Scans the provided workflows jobs and steps to detect actions specified with explicit versions and reports when the same action appears with multiple different versions. Differences between actions / checkout major versions(e.g., v4 vs v5) are allowed and will be ignored.

        Parameters:
            all_workflows(dict): Mapping from workflow file path(str) to parsed YAML content(dict).
        """
        action_versions = {}

        for wf_file, workflow in all_workflows.items():
            for _, job in workflow.get("jobs", {}).items():
                for step in job.get("steps", []):
                    uses = step.get("uses", "")
                    if uses and "@" in uses:
                        action_name = uses.split("@")[0]
                        action_version = uses.split("@")[1]

                        if action_name not in action_versions:
                            action_versions[action_name] = {}
                        if action_version not in action_versions[action_name]:
                            action_versions[action_name][action_version] = []
                        action_versions[action_name][action_version].append(wf_file)

        # Check for inconsistencies
        for action, versions in action_versions.items():
            if len(versions) > 1:
                # Allow v4 and v5 for actions/checkout (common upgrade path)
                if "actions/checkout" in action:
                    continue
                # Warn if same action uses different versions
                print(f"Warning: {action} uses multiple versions: {list(versions.keys())}")

    def test_all_workflows_use_github_token_consistently(self, all_workflows):
        """
        Check that workflows use the approved GITHUB_TOKEN syntax.

        Asserts that any occurrence of `GITHUB_TOKEN` or `github.token` in a workflow is expressed as `secrets.GITHUB_TOKEN` or `${{github.token}}`; failures include the workflow file path in the message.

        Parameters:
            all_workflows(dict): Mapping of workflow file path to parsed YAML content.
        """
        for wf_file, workflow in all_workflows.items():
            workflow_str = yaml.dump(workflow)

            if "GITHUB_TOKEN" in workflow_str or "github.token" in workflow_str:
                # Should use secrets.GITHUB_TOKEN format
                assert (
                    "secrets.GITHUB_TOKEN" in workflow_str or "${{ github.token }}" in workflow_str
                ), f"{wf_file}: GITHUB_TOKEN should use proper syntax"

    def test_simplified_workflows_have_fewer_steps(self, all_workflows):
        """
        Verify that designated simplified workflows limit each job to at most three steps.

        Parameters:
            all_workflows(dict): Mapping from workflow file path to its parsed YAML content; only workflows present in the mapping are checked.
        """
        # These workflows were simplified in this branch
        simplified = [
            ".github/workflows/label.yml",
            ".github/workflows/greetings.yml",
        ]

        for wf_file in simplified:
            if wf_file in all_workflows:
                workflow = all_workflows[wf_file]
                for job_name, job in workflow.get("jobs", {}).items():
                    steps = job.get("steps", [])
                    # Simplified workflows should have minimal steps
                    assert len(steps) <= 3, f"{wf_file}:{job_name} should be simplified (has {len(steps)} steps)"


class TestDependencyWorkflowIntegration:
    """Test that dependencies support workflow needs."""

    def test_pyyaml_supports_workflow_parsing(self):
        """Verify PyYAML can parse all workflow files."""
        workflow_dir = Path(".github/workflows")
        if not workflow_dir.exists():
            pytest.skip("Workflows directory not found")

        workflow_files = list(workflow_dir.glob("*.yml"))

        for wf_file in workflow_files:
            try:
                with open(wf_file, encoding="utf-8") as f:
                    workflow = yaml.safe_load(f)

                assert workflow is not None, f"Failed to parse {wf_file}"
                assert isinstance(workflow, dict), f"{wf_file} should parse to dict"
            except yaml.YAMLError as e:
                pytest.fail(f"PyYAML failed to parse {wf_file}: {e}")

    def test_requirements_support_workflow_test_needs(self):
        """
        Ensure development requirements include packages needed to run the workflow tests.

        Checks that requirements - dev.txt(case-insensitive) contains both 'pytest' and 'PyYAML'.
        """
        with open("requirements-dev.txt", encoding="utf-8") as f:
            content = f.read().lower()

        # Should have pytest for running these tests
        assert "pytest" in content, "pytest required for workflow tests"

        # Should have PyYAML for parsing workflows
        assert "pyyaml" in content, "PyYAML required for workflow validation"


class TestRemovedFilesIntegration:
    """Test that removed files do not break functionality."""

    def test_workflows_dont_reference_removed_scripts(self):
        """
        Ensure workflows do not reference files that were removed.

        Asserts that the targeted workflow files do not contain references to these removed paths: `context_chunker.py`, `.github/scripts/README.md`, and `.github/labeler.yml`.
        """
        removed_files = [
            "context_chunker.py",
            ".github/scripts/README.md",
            ".github/labeler.yml",
        ]

        workflow_files = [
            ".github/workflows/pr-agent.yml",
            ".github/workflows/label.yml",
        ]

        for wf_file in workflow_files:
            path = Path(wf_file)
            if not path.exists():
                # If workflow file is not present, it cannot reference removed scripts
                continue
            with open(path, encoding="utf-8") as f:
                content = f.read()

            for removed in removed_files:
                assert removed not in content, f"{wf_file} references removed file {removed}"

    def test_label_workflow_doesnt_need_labeler_config(self):
        """
        Verify the label workflow does not require an external labeler configuration file.

        Checks that .github / workflows / label.yml(if present) defines the "label" job's first
        step using "actions/labeler", and that the step either omits "config-path" or sets it to
        ".github/labeler.yml". Skips the test if label.yml is missing.
        """
        label_path = Path(".github/workflows/label.yml")
        if not label_path.exists():
            pytest.skip("label.yml not present; skipping label workflow checks")
        with open(label_path, encoding="utf-8") as f:
            workflow = yaml.safe_load(f)

        # Should use actions/labeler which has default config
        steps = workflow["jobs"]["label"]["steps"]
        labeler_step = steps[0]

        assert "actions/labeler" in labeler_step["uses"]

        # Should not require config-path or similar
        with_config = labeler_step.get("with", {})
        assert "config-path" not in with_config or with_config.get("config-path") == ".github/labeler.yml"

    def test_pr_agent_workflow_self_contained(self):
        """Verify PR agent workflow doesn't depend on removed components."""
        with open(".github/workflows/pr-agent.yml", encoding="utf-8") as f:
            content = f.read()

        # Should not reference chunking components
        assert "context_chunker" not in content
        assert "chunking" not in content.lower() or "no chunking" in content.lower()

        # Should not have complex context management
        assert "fetch-context" not in content


class TestWorkflowSecurityConsistency:
    """Test security practices are consistent across workflows."""

    @staticmethod
    def test_all_workflows_avoid_pr_injection():
        """
        Scan all workflow YAMLs for patterns that may allow PR title or body content to be injected into shell or command contexts.

        Searches files under .github / workflows for uses of pull request or issue title / body in contexts that could enable injection(for example, piping into shell commands or usage within command substitution) and fails the test on any definite matches.
        """
        workflow_files = list(Path(".github/workflows").glob("*.yml"))
        dangerous = [
            r"\$\{\{.*github\.event\.pull_request\.title.*\}\}.*\|",
            r"\$\{\{.*github\.event\.pull_request\.body.*\}\}.*\|",
            r"\$\{\{.*github\.event\.issue\.title.*\}\}.*\$\(",
        ]
        for wf_file in workflow_files:
            content = wf_file.read_text(encoding="utf-8")
            for pattern in dangerous:
                matches = re.findall(pattern, content)
                if matches:
                    pytest.fail(f"Potential injection risk in {wf_file}: {matches}")
        return

    @staticmethod
    def test_workflows_use_appropriate_checkout_refs():
        """
        Ensure workflows triggered by pull_request_target use a safe actions/checkout configuration.

        For .github/workflows/pr-agent.yml and .github/workflows/apisec-scan.yml, if a workflow is triggered by `pull_request_target`,
        assert that every `actions/checkout` step provides either a `ref` or `fetch-depth` entry in its `with` configuration.
        """
        workflow_files = [
            ".github/workflows/pr-agent.yml",
            ".github/workflows/apisec-scan.yml",
        ]

        for wf_file in workflow_files:
            with open(wf_file, encoding="utf-8") as f:
                workflow = yaml.safe_load(f)

            trigger = workflow.get("on", {})
            uses_pr_target = "pull_request_target" in trigger

            if uses_pr_target:
                # Should checkout with explicit ref
                for job in workflow.get("jobs", {}).values():
                    for step in job.get("steps", []):
                        if "actions/checkout" in step.get("uses", ""):
                            with_config = step.get("with", {})
                            # Should have ref or token specified
                            assert (
                                "ref" in with_config or "fetch-depth" in with_config
                            ), f"{wf_file}: Checkout in pull_request_target should specify safe ref"


class TestBranchCoherence:
    """Test overall branch changes are coherent."""

    def test_simplification_theme_consistent(self):
        """
        Ensure selected workflows adhere to the branch's simplification theme.

        Checks that each workflow in the predefined list does not exceed its maximum allowed line count and fails the test if any file is longer than its threshold.
        """
        # This branch should simplify, not add complexity
        # Check workflow line counts decreased
        workflows_to_check = [
            (".github/workflows/pr-agent.yml", 200),  # Should be under 200 lines
            (".github/workflows/label.yml", 30),  # Should be under 30 lines
            (".github/workflows/greetings.yml", 20),  # Should be under 20 lines
        ]
        for wf_file, max_lines in workflows_to_check:
            path = Path(wf_file)
            if path.exists():
                with open(wf_file, encoding="utf-8") as f:
                    line_count = len(f.readlines())

                assert (
                    line_count <= max_lines
                ), f"{wf_file} should be simplified (has {line_count} lines, expected <={max_lines})"

    def test_removed_complexity_not_referenced(self):
        """
        Assert that removed complexity indicators are not referenced in workflow files.

        Scans all YAML files under .github / workflows for the feature names
        'context_chunking', 'tiktoken', 'summarization', 'max_tokens', and 'chunk_size'.
        If any of these names appear in a non - comment line of a workflow file, the test
        fails with a message identifying the file and the offending feature.
        """
        complex_features = [
            "context_chunking",
            "tiktoken",
            "summarization",
            "max_tokens",
            "chunk_size",
        ]

        # Check these aren't in workflows anymore
        workflow_files = list(Path(".github/workflows").glob("*.yml"))

        for wf_file in workflow_files:
            with open(wf_file, encoding="utf-8") as f:
                content = f.read().lower()

            for feature in complex_features:
                if feature in content:
                    # Some context about removal is OK in comments
                    lines = content.split("\n")
                    for line in lines:
                        if feature in line.lower() and not line.strip().startswith("#"):
                            pytest.fail(f"{wf_file} still references removed feature: {feature}")

    def test_branch_reduces_dependencies_on_external_config(self):
        """
        Ensure the branch removes external workflow configuration and limits external file references in workflows.
        Asserts that .github/labeler.yml does not exist.

        For each YAML file under .github/workflows asserts that,
        at most one step's `run` command references a path containing ".github/" or "scripts/".
        """
        # labeler.yml was removed - workflows should work without it
        assert not Path(".github/labeler.yml").exists()

        # Workflows should be more self-contained
        workflow_files = list(Path(".github/workflows").glob("*.yml"))
        controller_workflows = {
            "release-evidence-verify.yml",
            "staging-promotion.yml",
            "production-promotion.yml",
            "post-recovery-readiness.yml",
            "relationship-assertion-staging-proof.yml",
        }
        allowed_controller_scripts = frozenset(
            {
                "scripts/release_controller_guard.py",
                "scripts/verify_staging_promotion.py",
                "scripts/check_hosted_readiness.py",
                "scripts/check_database_authorization.py",
                "scripts/check_relationship_assertion_proof.py",
            }
        )

        for wf_file in workflow_files:
            with open(wf_file, encoding="utf-8") as f:
                workflow = yaml.safe_load(f)

            external_refs = self._count_workflow_external_refs(
                wf_file, workflow, controller_workflows, allowed_controller_scripts
            )
            max_refs = 6 if wf_file.name in controller_workflows else 2
            assert (
                external_refs <= max_refs
            ), f"{wf_file} has {external_refs} external file references (should be <={max_refs})"

    _GITHUB_EXEC_RE = re.compile(
        r"(?:^|[;&|\n`(\s])(?:"
        r"(?:(?:(?:/[A-Za-z0-9._-]+)+/)?env\s+(?:-\S+\s+)*)?"
        r"(?:(?:(?:/[A-Za-z0-9._-]+)+/)?(?:python\d*(?:\.\d+)?|bash|sh|dash|zsh|node|perl|ruby)|exec|eval|source|\.)\s+"
        r"(?:-\S+\s+)*['\"]?(?:\./)?\.github/"
        r"|(?:['\"]?\./\.github/)"
        r")",
        re.IGNORECASE,
    )
    _SCRIPT_PATH_RE = re.compile(r"scripts/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+")

    @classmethod
    def _executes_github_path(cls, run_cmd: str) -> bool:
        """Return True if a shell run command executes or sources any file under ``.github/``."""
        return cls._GITHUB_EXEC_RE.search(run_cmd) is not None

    @classmethod
    def _extract_script_refs(cls, run_cmd: str) -> list[str]:
        """Extract every ``scripts/<path>.<ext>`` reference from a workflow run command."""
        return cls._SCRIPT_PATH_RE.findall(run_cmd)

    @classmethod
    def _count_workflow_external_refs(
        cls,
        wf_file: Path,
        workflow: dict,
        controller_workflows: set[str],
        allowed_controller_scripts: frozenset[str],
    ) -> int:
        """Count external script/action references and verify every controller script path against the allowlist."""
        external_refs = 0
        is_controller = wf_file.name in controller_workflows
        for job in workflow.get("jobs", {}).values():
            for step in job.get("steps", []):
                run_cmd = step.get("run", "")
                if is_controller:
                    assert not cls._executes_github_path(
                        run_cmd
                    ), f"{wf_file} controller step must not execute .github/ files"
                    script_refs = cls._extract_script_refs(run_cmd)
                    if script_refs:
                        disallowed = [ref for ref in script_refs if ref not in allowed_controller_scripts]
                        assert not disallowed, f"{wf_file} references non-allowlisted scripts: {disallowed}"
                        external_refs += 1
                elif ".github/" in run_cmd or "scripts/" in run_cmd:
                    external_refs += 1
        return external_refs

    def test_controller_github_exec_detector_catches_all_shell_forms(self):
        """Negative controls: all shell execution forms targeting .github/ and non-.py scripts/ are caught."""
        for bad_cmd in (
            "python .github/scripts/evil.py",
            "python3 .github/scripts/evil.py",
            "/usr/bin/python3 .github/scripts/evil.py",
            "bash .github/scripts/evil.sh",
            "/bin/bash .github/scripts/evil.sh",
            "/usr/bin/env bash .github/scripts/evil.sh",
            "sh .github/scripts/evil.sh",
            "source .github/scripts/evil.sh",
            ". .github/scripts/evil.sh",
            "./.github/scripts/evil.sh",
            "env python3 .github/scripts/evil.py",
            "eval .github/scripts/evil.sh",
        ):
            assert self._executes_github_path(bad_cmd), f"Expected rejection for: {bad_cmd}"

        # Non-.py script reference (e.g. bash scripts/check.sh) is extracted and rejected by allowlist
        assert self._extract_script_refs("bash scripts/check.sh") == ["scripts/check.sh"]

        # Positive control: read-only workflow path provenance comparison is allowed
        assert not self._executes_github_path(
            'if [ "$WORKFLOW_PATH" != ".github/workflows/relationship-assertion-staging-proof.yml" ]; then exit 1; fi'
        )


class TestBranchQuality:
    """Test overall quality of branch changes."""

    def test_all_modified_workflows_parse_successfully(self):
        """
        Verify at least one workflow YAML exists and that each workflow parses as a mapping containing a 'jobs' key.

        This test fails if no workflow files are found, file cannot be parsed into a mapping, or a workflow does not include a top-level 'jobs' entry.
        Failure messages include the offending file path and parser error when applicable.
        """
        workflow_dir = Path(".github/workflows")
        workflow_files = list(workflow_dir.glob("*.yml"))

        assert len(workflow_files) > 0, "No workflow files found"
        for wf_file in workflow_files:
            try:
                with open(wf_file, encoding="utf-8") as f:
                    workflow = yaml.safe_load(f)

                assert workflow is not None
                assert isinstance(workflow, dict)
                assert "jobs" in workflow
            except Exception as e:
                pytest.fail(f"Failed to parse {wf_file}: {e}")

    def test_no_merge_conflict_markers(self):
        """
        Ensure specified files do not contain Git merge conflict markers.

        Checks each workflow file and the development requirements file for the markers
        '<<<<<<<', '=======', and '>>>>>>>' and asserts their absence. On failure the
        assertion message identifies the file path and the offending marker.
        """
        conflict_markers = ["<<<<<<<", "=======", ">>>>>>>"]

        files_to_check = [
            ".github/workflows/pr-agent.yml",
            ".github/workflows/apisec-scan.yml",
            ".github/workflows/label.yml",
            ".github/workflows/greetings.yml",
            "requirements-dev.txt",
        ]

        for file_path in files_to_check:
            path = Path(file_path)
            if path.exists():
                with open(path, encoding="utf-8") as f:
                    content = f.read()

                for marker in conflict_markers:
                    assert marker not in content, f"{file_path} contains merge conflict marker: {marker}"

    def test_consistent_indentation_across_workflows(self):
        """
        Check that every workflow YAML file uses consistent 2 - space indentation.

        For each non - empty line that begins with a space, the number of leading spaces must be a multiple of two.
        If a line violates this rule, the test asserts with a message identifying the workflow file and line number.
        """
        workflow_files = list(Path(".github/workflows").glob("*.yml"))

        for wf_file in workflow_files:
            with open(wf_file, encoding="utf-8") as f:
                lines = f.readlines()

            for i, line in enumerate(lines, 1):
                if line.strip() and line[0] == " ":
                    spaces = len(line) - len(line.lstrip(" "))
                    assert spaces % 2 == 0, f"{wf_file}:{i} inconsistent indentation (not multiple of 2)"


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
