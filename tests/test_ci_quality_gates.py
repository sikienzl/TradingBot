"""Ratchet for the CI quality gates that are configured outside of Python.

The coverage floor and the mypy target set live in two places that can drift
apart: the ``pytest`` invocation in ``.github/workflows/ci.yml`` and the tool
sections in ``pyproject.toml``. Neither file is imported by the test suite, so
without a guard here a regression is only noticed when a CI job turns red - or,
worse, when a quietly removed ``--cov-fail-under`` stops failing anything.

Rules enforced:

1. The CI test job measures ``src`` and ``scripts`` with branch coverage and
   enforces a total floor.
2. That floor equals ``[tool.coverage.report] fail_under`` in pyproject.toml and
   is not lowered below the value the repository currently achieves.
3. The blocking mypy job runs without file arguments, so the checked set comes
   from ``[tool.mypy] files`` - and that set must keep covering ``src`` and
   ``scripts``.
4. ``[tool.mypy] explicit_package_bases`` stays enabled: ``scripts`` is a
   namespace package and mypy aborts with "Source file found twice under
   different module names" without it.

Like ``tests/test_complexity.py``, this parses the configuration with the
standard library only (``tomllib`` plus plain text scanning), because the CI
test job installs neither ruff, mypy, PyYAML nor coverage.py.
"""

from __future__ import annotations

import re
import shlex
import textwrap
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CI_WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
PYPROJECT = REPO / "pyproject.toml"

# Lowest floor the repository tolerates. Measured total on main is 79.18% in
# both matrix jobs (15284 statements + 4654 branch outcomes, 2953 statements +
# 545 partial branches missed), so 77 keeps the floor a whole point below the
# observed value while still leaving rounding headroom between the py3.12 and
# py3.13 jobs. Raise this together
# with [tool.coverage.report] fail_under when coverage grows; never lower it to
# absorb a regression.
MIN_COVERAGE_FLOOR = 77


def _pyproject() -> dict:
    with PYPROJECT.open("rb") as handle:
        return tomllib.load(handle)


def _step_block(step_name: str) -> str:
    """Return the text of one CI step, from its name up to the next step."""
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    markers = list(
        re.finditer(r"(?m)^[ \t]*-[ \t]+name:[ \t]*([^\r\n]*?)[ \t]*$", text)
    )
    for index, marker in enumerate(markers):
        if marker.group(1) == step_name:
            end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
            return text[marker.start() : end]
    raise AssertionError(f"CI workflow has no step named {step_name!r}")


def _job_block(job_name: str) -> str:
    """Return the text of one CI job, from its key up to the next job key."""
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    match = re.search(rf"(?m)^[ \t]{{2}}{re.escape(job_name)}:[ \t]*$", text)
    if match is None:
        raise AssertionError(f"CI workflow has no job named {job_name!r}")
    following = re.search(r"(?m)^[ \t]{2}[A-Za-z0-9_-]+:[ \t]*$", text[match.end() :])
    end = match.end() + following.start() if following else len(text)
    return text[match.start() : end]


def _run_script(step_name: str) -> str:
    """Return the literal shell script from a multiline CI run block."""
    block = _step_block(step_name)
    lines = block.splitlines()
    run_index = next(
        (
            index
            for index, line in enumerate(lines)
            if re.match(r"^[ \t]*run:[ \t]*\|[ \t]*$", line)
        ),
        None,
    )
    assert run_index is not None, f"CI step {step_name!r} has no multiline run block"
    run_indent = len(lines[run_index]) - len(lines[run_index].lstrip())
    script_lines = []
    for line in lines[run_index + 1 :]:
        indent = len(line) - len(line.lstrip())
        if line.strip() and indent <= run_indent:
            break
        script_lines.append(line)

    script = textwrap.dedent("\n".join(script_lines))
    assert script.strip(), f"CI step {step_name!r} has an empty run block"
    return script


def _shell_invocations(script: str, executable: str) -> list[list[str]]:
    """Return direct invocations of an executable from a shell script."""
    script = re.sub(r"\\[ \t]*\n[ \t]*", " ", script)
    invocations = []
    for line in script.splitlines():
        try:
            tokens = shlex.split(line, comments=True)
        except ValueError as error:
            raise AssertionError(f"could not parse shell command {line!r}") from error
        if not tokens:
            continue
        if tokens[0] == "uv":
            try:
                executable_index = tokens.index(executable, 1)
            except ValueError:
                continue
            tokens = [executable, *tokens[executable_index + 1 :]]
        elif tokens[0] != executable:
            continue
        if "|" in tokens:
            tokens = tokens[: tokens.index("|")]
        invocations.append(tokens)
    return invocations


def _pytest_arguments() -> list[str]:
    calls = _shell_invocations(_run_script("Run tests"), "pytest")
    assert len(calls) == 1, (
        f"expected one direct pytest invocation in CI, found {len(calls)}"
    )
    assert calls[0][1:2] == ["tests/"], "CI test step no longer runs pytest tests/"
    return calls[0][1:]


def _option_value(arguments: list[str], option: str) -> str | None:
    for index, argument in enumerate(arguments):
        if argument == option:
            return arguments[index + 1] if index + 1 < len(arguments) else None
        if argument.startswith(f"{option}="):
            return argument.partition("=")[2]
    return None


def _mypy_target_arguments(arguments: list[str]) -> list[str]:
    """Find positional targets while allowing values for common mypy options."""
    option_value_counts = {
        "--always-false": 1,
        "--always-true": 1,
        "--config-file": 1,
        "--custom-typeshed-dir": 1,
        "--disable-error-code": 1,
        "--enable-error-code": 1,
        "--exclude": 1,
        "--follow-imports": 1,
        "--mypy-path": 1,
        "--platform": 1,
        "--python-executable": 1,
        "--python-version": 1,
        "--shadow-file": 2,
    }
    target_options = {"--module", "--package", "-m", "-p"}
    positional = []
    skip_values = 0
    for argument in arguments:
        if skip_values:
            skip_values -= 1
        elif argument in option_value_counts:
            skip_values = option_value_counts[argument]
        elif argument in target_options or any(
            argument.startswith(f"{option}=") for option in target_options
        ):
            positional.append(argument)
        elif argument.startswith("-"):
            continue
        else:
            positional.append(argument)
    return positional


def _has_exit_code_failure_gate(script: str, step_id: str) -> bool:
    output = re.escape(f"steps.{step_id}.outputs.{step_id}_exit_code")
    gate = re.search(
        rf'if\s+\[\[.*?{output}.*?!=\s*"0".*?\]\];\s*then(?P<body>.*?)\bfi\b',
        script,
        flags=re.DOTALL,
    )
    return gate is not None and re.search(r"\bexit\s+1\b", gate.group("body")) is not None


def _assert_exit_code_is_enforced(step_name: str, step_id: str) -> None:
    assert _has_exit_code_failure_gate(_run_script(step_name), step_id), (
        f"CI step {step_name!r} must exit 1 when {step_id}_exit_code is not 0"
    )


def test_ci_workflow_enforces_coverage_floor() -> None:
    arguments = _pytest_arguments()
    assert "--cov=src" in arguments, "CI coverage no longer measures src"
    assert "--cov=scripts" in arguments, "CI coverage no longer measures scripts"
    assert "--cov-branch" in arguments, "CI coverage no longer measures branches"

    fail_under = _option_value(arguments, "--cov-fail-under")
    assert fail_under is not None, (
        "the CI test step lost its --cov-fail-under gate; a coverage "
        "regression would no longer fail the build"
    )
    assert float(fail_under) >= MIN_COVERAGE_FLOOR, (
        f"CI coverage floor {fail_under} is below the ratcheted minimum "
        f"{MIN_COVERAGE_FLOOR}"
    )


def test_coverage_floor_matches_pyproject() -> None:
    config = _pyproject()
    fail_under = config["tool"]["coverage"]["report"]["fail_under"]
    assert float(fail_under) >= MIN_COVERAGE_FLOOR, (
        f"[tool.coverage.report] fail_under={fail_under} is below the "
        f"ratcheted minimum {MIN_COVERAGE_FLOOR}"
    )

    ci_fail_under = _option_value(_pytest_arguments(), "--cov-fail-under")
    assert ci_fail_under is not None
    assert float(ci_fail_under) == float(fail_under), (
        "the CI --cov-fail-under value and [tool.coverage.report] fail_under "
        "drifted apart; keep them identical so local runs and CI agree"
    )


def test_mypy_checks_src_and_scripts() -> None:
    config = _pyproject()
    mypy = config["tool"]["mypy"]
    files = list(mypy["files"])
    assert "src" in files, "mypy no longer type-checks src"
    assert "scripts" in files, (
        "mypy no longer type-checks scripts: the operational entry points ship "
        "in the release archives and a typing regression there is a production "
        "regression"
    )
    assert mypy.get("explicit_package_bases") is True, (
        "[tool.mypy] explicit_package_bases must stay enabled: scripts is a "
        "namespace package and mypy aborts with 'Source file found twice under "
        "different module names' without it"
    )


def test_mypy_job_runs_configured_file_set() -> None:
    """The blocking mypy job must not pass file arguments.

    Passing paths on the command line would override ``[tool.mypy] files`` and
    let the two definitions of the checked set drift apart.
    """
    calls = _shell_invocations(_run_script("Run mypy"), "mypy")
    assert len(calls) == 1, (
        f"expected one direct mypy invocation in CI, found {len(calls)}"
    )
    # Only the part before a pipe is the mypy invocation itself.
    arguments = calls[0][1:]
    targets = _mypy_target_arguments(arguments)
    assert not targets, (
        f"the mypy job hard-codes {targets}; the checked set belongs in "
        "[tool.mypy] files so scripts/ cannot be dropped silently"
    )


def test_shell_invocations_ignore_comments_and_join_continuations() -> None:
    script = (
        "# pytest tests/ --cov-fail-under=1\n"
        "echo 'pytest tests/ --cov-fail-under=1'\n"
        "pytest tests/ \\\n"
        "  --cov=src\n"
    )
    assert _shell_invocations(script, "pytest") == [
        ["pytest", "tests/", "--cov=src"]
    ]


def test_mypy_target_argument_detection_handles_option_values() -> None:
    assert _mypy_target_arguments(["--config-file", "pyproject.toml"]) == []
    assert _mypy_target_arguments(["--config-file=pyproject.toml", "src"]) == [
        "src"
    ]
    assert _mypy_target_arguments(["--module=src"]) == ["--module=src"]


def test_exit_code_gate_rejects_missing_or_weakened_failure_handling() -> None:
    step_id = "pytest"
    output = "${{ steps.pytest.outputs.pytest_exit_code }}"
    valid_gate = f'if [[ "{output}" != "0" ]]; then exit 1; fi'
    no_exit = f'if [[ "{output}" != "0" ]]; then echo failed; fi'
    wrong_exit = f'if [[ "{output}" != "0" ]]; then exit 0; fi'
    wrong_condition = f'if [[ "{output}" == "0" ]]; then exit 1; fi'

    assert _has_exit_code_failure_gate(valid_gate, step_id)
    assert not _has_exit_code_failure_gate(no_exit, step_id)
    assert not _has_exit_code_failure_gate(wrong_exit, step_id)
    assert not _has_exit_code_failure_gate(wrong_condition, step_id)


def test_ruff_job_runs_repository_lint() -> None:
    calls = _shell_invocations(_run_script("Lint check (ruff)"), "ruff")
    assert len(calls) == 1, (
        f"expected one direct ruff invocation in CI, found {len(calls)}"
    )
    assert calls[0][1:3] == ["check", "."], "CI no longer lints the repository"
    assert "--output-format=github" in calls[0], (
        "CI Ruff output no longer uses GitHub annotations"
    )


def test_ci_jobs_fail_when_tests_mypy_or_ruff_fail() -> None:
    _assert_exit_code_is_enforced("Enforce test gate", "pytest")
    _assert_exit_code_is_enforced("Enforce type check gate", "mypy")
    _assert_exit_code_is_enforced("Enforce lint gate", "ruff")


def test_dependency_versions_remain_pinned_and_audited() -> None:
    config = _pyproject()
    dependencies = config["project"]["dependencies"]
    assert "ccxt==4.5.30" in dependencies, (
        "ccxt must stay pinned to 4.5.30 until orjson-free release facts change"
    )
    dev = config["dependency-groups"]["dev"]
    assert any(dependency.startswith("pip-audit") for dependency in dev), (
        "pip-audit must remain in the locked development environment"
    )

    audit_step = _step_block("Audit locked dependencies")
    assert "pip-audit" in audit_step
    # The audit stays blocking: the only permitted exception is the single
    # pillow CVE that has no fixed release, so a new finding still fails.
    assert "--ignore-vuln CVE-2026-137940" in audit_step, (
        "the pillow audit exception must stay scoped to its one CVE id"
    )
    assert audit_step.count("--ignore-vuln") == 1, (
        "only the documented pillow CVE may be ignored by the audit gate"
    )


def test_ci_checks_commit_messages_and_pull_request_text() -> None:
    """A published repository must not gain a node address through prose.

    ``check_deployment_config.py`` scans tracked files, but a commit message or
    a pull request description is never a tracked file, so the workflow has to
    hand it both. Without this step the address rule only covers the tree and a
    leak can still reach the public repository history.
    """
    step = _step_block("Check commit message and pull request text")
    script = _run_script("Check commit message and pull request text")

    calls = _shell_invocations(script, "python")
    checker_calls = [
        call for call in calls if call[1:2] == ["scripts/check_deployment_config.py"]
    ]
    assert checker_calls, (
        "the commit message gate no longer runs scripts/check_deployment_config.py"
    )
    assert "--message-file" in script, (
        "the CI gate no longer checks the pull request description"
    )
    assert "--commit-range" in script, (
        "the CI gate no longer checks the commit messages of the change"
    )
    assert "--pr-title" in script, (
        "the CI gate no longer checks the pull request title, which becomes the "
        "subject of the merge commit on main"
    )
    assert "--branch-name" in script, (
        "the CI gate no longer checks the head branch name, which is public"
    )

    assert "github.event.pull_request.body" in step, (
        "the CI gate no longer reads the pull request body from the event payload"
    )
    assert "github.event.pull_request.title" in step, (
        "the CI gate no longer reads the pull request title from the event payload"
    )
    assert "github.event.pull_request.head.ref" in step, (
        "the CI gate no longer reads the head branch name from the event payload"
    )
    assert re.search(r"fetch-depth:\s*0", _job_block("quality")), (
        "the quality job must fetch full history so --commit-range can see the "
        "commits of a pull request"
    )