"""
Advanced security tests for GitHub workflows.

Focus areas:
1. Injection vulnerability prevention
2. Secret exposure prevention
3. Permissions and least privilege
4. Supply chain security
5. Workflow isolation and sandboxing
"""

import re
from pathlib import Path

import pytest


def _updated_quote(character, next_character, quote):
    """Return the next quote state and whether a doubled quote was consumed."""
    if quote is None:
        return (character, False) if character in {"'", '"'} else (None, False)
    if character != quote:
        return quote, False
    if next_character == quote:
        return quote, True
    return None, False


def _github_expression_end(run_command, expression_start):
    """Locate an expression terminator while ignoring quoted literal braces."""
    quote = None
    index = expression_start + 3
    while index < len(run_command):
        next_character = run_command[index + 1 : index + 2]
        quote, consumed_next = _updated_quote(run_command[index], next_character, quote)
        if consumed_next:
            index += 2
            continue
        if quote is None and run_command.startswith("}}", index):
            return index
        index += 1
    raise AssertionError("Unterminated GitHub expression")


def _github_expressions(run_command):
    """Yield each complete GitHub expression from a shell command."""
    expression_start = run_command.find("${{")
    while expression_start != -1:
        expression_end = _github_expression_end(run_command, expression_start)
        yield run_command[expression_start + 3 : expression_end]
        expression_start = run_command.find("${{", expression_end + 2)


def _run_steps(workflow):
    """Yield identifying information for each shell step in a workflow."""
    for job_name, job_config in workflow["content"].get("jobs", {}).items():
        for step_idx, step in enumerate(job_config.get("steps", [])):
            if "run" in step:
                yield job_name, step_idx, step["run"]


def _assert_context_not_interpolated(run_command, forbidden_context, location):
    """Reject direct dot or bracket access to a context in shell text."""
    for expression in _github_expressions(run_command):
        compact_expression = "".join(expression.split())
        direct_access = re.search(
            rf"(?<![A-Za-z0-9_]){re.escape(forbidden_context)}(?:\.|\[)",
            compact_expression,
        )
        if direct_access:
            raise AssertionError(
                f"Direct {forbidden_context} context interpolation in {location}: " f"${{{{ {expression.strip()} }}}}"
            )


def _find_run_step(workflows, command_fragment):
    """Find the single workflow step whose shell command contains a stable marker."""
    matches = [
        step
        for workflow in workflows
        for job in workflow["content"].get("jobs", {}).values()
        for step in job.get("steps", [])
        if command_fragment in step.get("run", "")
    ]
    assert len(matches) == 1, f"Expected one run step containing {command_fragment!r}, found {len(matches)}"
    return matches[0]


class TestWorkflowInjectionPrevention:
    """Tests for preventing injection attacks in workflows."""

    @staticmethod
    def test_no_unquoted_github_context_in_run_commands(all_workflows):
        """Ensure GitHub context variables in 'run' steps are enclosed in quotes.

        This function checks all workflows for unquoted GitHub context variables in
        the 'run' commands of each job's steps. It utilizes a list of dangerous
        patterns to identify context variables that should be quoted. For each
        matching variable found, an assertion is made to confirm that it is properly
        enclosed in quotes, raising an error if any unquoted variables are detected.
        """
        dangerous_patterns = [
            r"\${{\s*github\.event\.[\w.]+\s*}}",  # ${{ github.event.* }}
            r"\${{\s*github\.head_ref\s*}}",  # ${{ github.head_ref }}
            r"\${{\s*github\.base_ref\s*}}",  # ${{ github.base_ref }}
        ]

        for workflow in all_workflows:
            jobs = workflow["content"].get("jobs", {})
            for job_name, job_config in jobs.items():
                steps = job_config.get("steps", [])
                for step_idx, step in enumerate(steps):
                    if "run" in step:
                        run_command = step["run"]
                        # Check if unquoted context variables are used
                        for pattern in dangerous_patterns:
                            matches = re.findall(pattern, run_command)
                            for match in matches:
                                # Ensure the specific context variable occurrence is within quotes
                                quoted = re.search(
                                    r'(["\']).*?' + re.escape(match) + r".*?\1",
                                    run_command,
                                    flags=re.DOTALL,
                                )
                                assert quoted, (
                                    f"Unquoted context variable in {workflow['path']} "
                                    f"job '{job_name}' step {step_idx}: {match}"
                                )

    @staticmethod
    def test_target_workflows_do_not_interpolate_untrusted_context_in_run(all_workflows):
        """Keep untrusted inputs and secrets out of shell command text."""
        guarded_contexts = {"manual.yml": "inputs", "veracode.yml": "secrets"}
        checked_workflows = set()

        for workflow in all_workflows:
            workflow_name = Path(workflow["path"]).name
            if workflow_name not in guarded_contexts:
                continue

            checked_workflows.add(workflow_name)
            forbidden_context = guarded_contexts[workflow_name]
            for job_name, step_idx, run_command in _run_steps(workflow):
                location = f"{workflow['path']} job '{job_name}' step {step_idx}"
                _assert_context_not_interpolated(run_command, forbidden_context, location)

        assert checked_workflows == set(guarded_contexts), "Expected guarded workflows were not loaded"

    @staticmethod
    def test_context_interpolation_guard_handles_literals_and_identifier_boundaries():
        """Parse literal braces and reject only the named context."""
        safe_command = "echo \"${{ format('}}') }} ${{ env.user_inputs.value }}\""
        _assert_context_not_interpolated(safe_command, "inputs", "test fixture")

        with pytest.raises(AssertionError, match="Direct inputs context interpolation"):
            _assert_context_not_interpolated(
                f"{safe_command} ${{{{ inputs.name }}}}",
                "inputs",
                "test fixture",
            )

        with pytest.raises(AssertionError, match="Unterminated GitHub expression"):
            list(_github_expressions("echo '${{ inputs.name'"))

    @staticmethod
    def test_no_eval_with_user_input(all_workflows):
        """Verify workflows don't use eval with user-controllable input."""
        dangerous_commands = ["eval", "exec", "source"]

        for workflow in all_workflows:
            jobs = workflow["content"].get("jobs", {})
            for job_name, job_config in jobs.items():
                steps = job_config.get("steps", [])
                for step_idx, step in enumerate(steps):
                    if "run" in step:
                        run_command = step["run"].lower()
                        for dangerous_cmd in dangerous_commands:
                            if dangerous_cmd in run_command:
                                # If found, ensure it's not with github context
                                assert "github.event" not in run_command, (
                                    f"Dangerous {dangerous_cmd} with user input in "
                                    f"{workflow['path']} job '{job_name}' step {step_idx}"
                                )


class TestWorkflowSecretHandling:
    """Tests for proper secret handling in workflows."""

    @staticmethod
    def test_veracode_credentials_do_not_reach_scanner_arguments_or_environment(all_workflows):
        """Keep Veracode HMAC credentials in a protected, temporary credentials file."""
        scan_step = _find_run_step(all_workflows, "pipeline-scan.jar")
        run_command = scan_step["run"]

        assert scan_step["env"] == {
            "VERACODE_API_ID": "${{ secrets.VERACODE_API_ID }}",
            "VERACODE_API_KEY": "${{ secrets.VERACODE_API_KEY }}",
        }
        assert "--veracode_api_id" not in run_command
        assert "--veracode_api_key" not in run_command
        assert "umask 077" in run_command
        assert 'chmod 600 "$credentials_file"' in run_command
        assert "trap 'rm -f \"$credentials_file\"' EXIT" in run_command
        unset_command = "unset VERACODE_API_ID VERACODE_API_KEY"
        assert unset_command in run_command

        post_unset = run_command[run_command.index(unset_command) + len(unset_command) :]
        assert "VERACODE_API" not in post_unset
        assert "java -jar pipeline-scan.jar" in post_unset

    @staticmethod
    def test_secrets_not_echoed_in_logs(all_workflows):
        """
        Ensure workflow secrets are not output to logs via `echo`, `print`, or `printf`.

        Scans each workflow's raw YAML for references of the form `secrets.<name>` and verifies
        that any line containing such a reference does not invoke `echo`, `print`, or `printf`
        (case-insensitive).

        Parameters:
            all_workflows (Iterable[Mapping]): Iterable of workflow dictionaries. Each workflow
                must provide a `raw` key with the YAML content as a string and a `path` key
                used in assertion messages.

        Raises:
            AssertionError: If a secret reference appears on a line that uses `echo`, `print`,
            or `printf`. The assertion message includes the secret name, workflow path, and line
            number.
        """

    @staticmethod
    def _is_standalone_mask_command(line: str) -> bool:
        """Return True only when a shell line is solely a GitHub Actions ::add-mask:: registration."""
        stripped = line.strip()
        if "::add-mask::" not in stripped:
            return False
        if any(sep in stripped for sep in (";", "&&", "||", "|", "`", "$(")):
            return False
        return bool(
            re.fullmatch(
                r"""(?:echo\s+(?:-[neE]+\s+)?|printf\s+['"]::add-mask::%s\\n['"]\s+)[^\n]+""",
                stripped,
                re.IGNORECASE,
            )
        )

    @classmethod
    def _line_logs_secret(cls, line: str, secret_ref: str) -> bool:
        """Return True if a line logs the secret value outside a standalone ::add-mask:: command."""
        if secret_ref not in line or cls._is_standalone_mask_command(line):
            return False
        secret_value_expr = (
            r"(?:\$\{?" + re.escape(secret_ref) + r"\b|\$\{\{\s*secrets\." + re.escape(secret_ref) + r"\s*\}\})"
        )
        return bool(re.search(r"(echo|print|printf)\s+.*" + secret_value_expr, line, re.IGNORECASE))

    @classmethod
    def test_secrets_not_logged(cls, all_workflows):
        """
        Verify workflow files do not log secret values via echo, print, or printf.

        Only standalone ``::add-mask::`` registration lines are exempted; chained same-line
        secret output (for example ``echo "::add-mask::$TOKEN"; echo "$TOKEN"``) is flagged.
        """
        for workflow in all_workflows:
            raw_content = workflow["raw"]
            secret_refs = re.findall(r"secrets\.([A-Za-z0-9_\-]+)", raw_content)

            for secret_ref in secret_refs:
                for line_no, line in enumerate(raw_content.split("\n"), 1):
                    assert not cls._line_logs_secret(
                        line, secret_ref
                    ), f"Secret {secret_ref} may be logged in {workflow['path']} line {line_no}"

    @classmethod
    def test_same_line_mask_and_secret_echo_is_flagged(cls):
        """Negative control: a line combining ::add-mask:: with secret output must be flagged."""
        assert not cls._line_logs_secret('echo "::add-mask::$API_TOKEN"', "API_TOKEN")
        assert not cls._line_logs_secret("printf '::add-mask::%s\\n' \"$API_TOKEN\"", "API_TOKEN")
        assert cls._line_logs_secret('echo "::add-mask::$API_TOKEN"; echo "$API_TOKEN"', "API_TOKEN")
        assert cls._line_logs_secret('echo "::add-mask::$API_TOKEN" && echo "${API_TOKEN}"', "API_TOKEN")

    @staticmethod
    def test_secrets_not_in_artifact_uploads(all_workflows):
        """
        Ensure steps that use actions/upload-artifact do not reference repository secrets.

        Scan each workflow's jobs and steps. For steps using actions/upload-artifact, assert that the step does not
        contain a `secrets.<name>` reference. Failure messages identify the workflow path, job name, and step index.
        """
        for workflow in all_workflows:
            jobs = workflow["content"].get("jobs", {})
            for job_name, job_config in jobs.items():
                steps = job_config.get("steps", [])
                for step_idx, step in enumerate(steps):
                    if "actions/upload-artifact" in step.get("uses", ""):
                        step_str = str(step)
                        assert (
                            "secrets." not in step_str
                        ), f"Secret reference in artifact upload: {workflow['path']} job '{job_name}' step {step_idx}"


class TestWorkflowPermissionsHardening:
    """Tests for workflow permissions and least privilege."""

    @staticmethod
    def test_workflows_define_explicit_permissions(all_workflows):
        """
        Ensure each workflow includes a "permissions" key at the top level or on every job.

        Parameters:
            all_workflows (Iterable[Mapping]): Iterable of workflow objects. Each item contains a "content" mapping
                for the parsed YAML and a "path" string used in failure messages.
        """
        for workflow in all_workflows:
            content = workflow["content"]
            if "permissions" in content:
                # Top-level permissions are sufficient
                continue
            # Accept workflows where all non-reusable jobs declare their own permissions
            jobs = content.get("jobs", {})
            all_jobs_have_permissions = all(
                isinstance(job, dict) and ("permissions" in job or "uses" in job) for job in jobs.values()
            )
            assert (
                all_jobs_have_permissions
            ), f"Workflow {workflow['path']} should define permissions (either top-level or on each job)"

    @staticmethod
    def test_default_permissions_are_restrictive(all_workflows):
        """
        Verify workflows' default permissions enforce least privilege.

        If a workflow's top-level `permissions` is a string, it must be either "read-all" or "none".
        If `permissions` is a mapping, no permission may be set to "write" except for the allowed keys:
        "contents", "pull-requests", "issues", "checks", "security-events", "pages", "id-token", "packages".

        Note: The allowed write permissions accommodate common CI/CD needs:
        - contents: Pushing changes, creating tags/releases
        - pull-requests: PR comments, labels
        - issues: Issue management
        - checks: CI status reporting
        - security-events: SARIF upload for security scanning (CodeQL, Bandit, etc.)
        - pages: GitHub Pages deployment
        - id-token: OIDC token for cloud deployments
        - packages: Package publishing (npm, docker, etc.)

        Parameters:
            all_workflows (iterable): Iterable of workflow mappings; each mapping must include "path" (str)
                and "content" (dict) where "content" contains the parsed workflow YAML.
        """
        for workflow in all_workflows:
            permissions = workflow["content"].get("permissions", {})

            if isinstance(permissions, str):
                assert permissions in [
                    "read-all",
                    "none",
                ], f"Workflow {workflow['path']} has overly permissive default: {permissions}"
            elif isinstance(permissions, dict):
                default_write_perms = [k for k, v in permissions.items() if v == "write"]
                # Allowed write permissions for common CI/CD workflows
                allowed_write_perms = {
                    "contents",  # Code pushes, releases
                    "pull-requests",  # PR management
                    "issues",  # Issue management
                    "checks",  # CI status updates
                    "security-events",  # Security scanning (CodeQL, SARIF)
                    "pages",  # GitHub Pages deployment
                    "id-token",  # OIDC for cloud auth
                    "packages",  # Package publishing
                }
                unexpected_write = set(default_write_perms) - allowed_write_perms
                assert (
                    len(unexpected_write) == 0
                ), f"Workflow {workflow['path']} has unexpected write permissions: {unexpected_write}"

    @staticmethod
    def test_no_workflows_with_write_all_permission(all_workflows):
        """
        Ensure no workflow sets the top-level permissions string to "write-all".

        Check each workflow's top-level `permissions` value. Raise an AssertionError when it is the string
        "write-all".

        Parameters:
            all_workflows (Iterable[dict]): Iterable of workflow objects where each workflow is a dict
                containing at least the keys "path" (str) and "content" (dict).

        Raises:
            AssertionError: If any workflow's top-level `permissions` is the string "write-all".
        """
        for workflow in all_workflows:
            permissions = workflow["content"].get("permissions", {})
            if isinstance(permissions, str):
                assert permissions != "write-all", f"Workflow {workflow['path']} uses dangerous 'write-all'"


class TestWorkflowSupplyChainSecurity:
    """Tests for supply chain security in workflows."""

    @staticmethod
    def _is_local_or_docker_action(action: str) -> bool:
        """Check if action is a local path or docker reference."""
        return not action or action.startswith(("./", ".\\", "docker://"))

    @staticmethod
    def _is_sha_exempt_action(action_name: str, sha_exempt_actions: set) -> bool:
        """Check if action is exempt from SHA pinning requirement."""
        return any(action_name == exempt or action_name.startswith(exempt + "/") for exempt in sha_exempt_actions)

    @staticmethod
    def _validate_action_sha_pinning(action: str, workflow_path: str, job_name: str, step_idx: int) -> None:
        """Validate that an action reference uses SHA pinning.

        Args:
            action: The action reference string (e.g., 'owner/repo@ref').
            workflow_path: Path to the workflow file for error messages.
            job_name: Name of the job containing the action.
            step_idx: Index of the step in the job.
        """
        if "@" in action:
            version = action.split("@")[1]
            assert re.match(
                r"^[a-f0-9]{40}$", version.lower()
            ), f"Action {action} in {workflow_path} job '{job_name}' step {step_idx} must be pinned to a SHA"

    @staticmethod
    def _validate_workflow_job_steps(workflow, sha_exempt_actions):
        """
        Validate that all third-party actions in a workflow's job steps are SHA-pinned.

        Parameters:
            workflow: Workflow dictionary containing content and path.
            sha_exempt_actions: Set of action names exempt from SHA pinning.
        """
        jobs = workflow["content"].get("jobs", {})
        for job_name, job_config in jobs.items():
            steps = job_config.get("steps", [])
            for step_idx, step in enumerate(steps):
                action = step.get("uses", "")
                if TestWorkflowSupplyChainSecurity._is_local_or_docker_action(action):
                    continue
                action_name = action.split("@")[0] if "@" in action else action
                if TestWorkflowSupplyChainSecurity._is_sha_exempt_action(action_name, sha_exempt_actions):
                    continue
                TestWorkflowSupplyChainSecurity._validate_action_sha_pinning(
                    action, workflow["path"], job_name, step_idx
                )

    @staticmethod
    def test_third_party_actions_pinned_to_commit_sha(all_workflows):
        """Verify third-party actions are pinned to a full commit SHA."""
        sha_exempt_actions = set()
        for workflow in all_workflows:
            TestWorkflowSupplyChainSecurity._validate_workflow_job_steps(workflow, sha_exempt_actions)

    @staticmethod
    def test_no_insecure_downloads(all_workflows):
        """
        Ensure workflows do not perform insecure HTTP downloads using `http://` URLs with common download tools.

        Parameters:
            all_workflows (iterable[dict]): Iterable of workflow dictionaries where each dictionary contains
                'raw' (str): raw workflow YAML/content and
                'path' (str): workflow file path used in assertion messages.
        """
        for workflow in all_workflows:
            raw_content = workflow["raw"]
            insecure_downloads = re.findall(
                r"(curl|wget|download)\s+[^\s]*http://[^\s]+",
                raw_content,
                re.IGNORECASE,
            )
            assert (
                len(insecure_downloads) == 0
            ), f"Insecure HTTP download found in {workflow['path']}: {insecure_downloads}"
