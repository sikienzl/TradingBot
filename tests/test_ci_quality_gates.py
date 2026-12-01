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
    marker = f"- name: {step_name}"
    start = text.index(marker)
    block = text[start:]
    end = block.index("- name:", len(marker))
    return block[:end]


def _pytest_run_block() -> str:
    """Return the shell block of the "Run tests" step in the CI workflow."""
    block = _step_block("Run tests")
    assert "pytest tests/" in block, "CI test step no longer runs tests/"
    return block


def test_ci_workflow_enforces_coverage_floor() -> None:
    block = _pytest_run_block()
    assert "pytest tests/" in block, "CI test step no longer runs tests/"
    assert "--cov=src" in block, "CI coverage no longer measures src"
    assert "--cov=scripts" in block, "CI coverage no longer measures scripts"
    assert "--cov-branch" in block, "CI coverage no longer measures branches"

    match = re.search(r"--cov-fail-under=(\d+(?:\.\d+)?)", block)
    assert match is not None, (
        "the CI test step lost its --cov-fail-under gate; a coverage "
        "regression would no longer fail the build"
    )
    assert float(match.group(1)) >= MIN_COVERAGE_FLOOR, (
        f"CI coverage floor {match.group(1)} is below the ratcheted minimum "
        f"{MIN_COVERAGE_FLOOR}"
    )


def test_coverage_floor_matches_pyproject() -> None:
    config = _pyproject()
    fail_under = config["tool"]["coverage"]["report"]["fail_under"]
    assert float(fail_under) >= MIN_COVERAGE_FLOOR, (
        f"[tool.coverage.report] fail_under={fail_under} is below the "
        f"ratcheted minimum {MIN_COVERAGE_FLOOR}"
    )

    match = re.search(r"--cov-fail-under=(\d+(?:\.\d+)?)", _pytest_run_block())
    assert match is not None
    assert float(match.group(1)) == float(fail_under), (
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
    step = _step_block("Run mypy")
    calls = [
        line.strip()
        for line in step.splitlines()
        if re.match(r"^mypy(\s|$)", line.strip())
    ]
    assert calls, "the mypy job no longer invokes mypy"
    for call in calls:
        # Only the part before a pipe is the mypy invocation itself.
        mypy_part = call.split("|", 1)[0]
        args = [arg for arg in mypy_part.split()[1:] if not arg.startswith("-")]
        assert not args, (
            f"the mypy job hard-codes {args}; the checked set belongs in "
            "[tool.mypy] files so scripts/ cannot be dropped silently"
        )
