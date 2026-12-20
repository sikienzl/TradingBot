"""Ratchet for the model distribution channel's dependency footprint.

The channel (``src/model_release.py``, ``src/model_release_bundle.py``,
``src/file_integrity.py``, ``src/scorecard_gate.py`` and the three CLIs in
``scripts/``) is the recovery path a node uses after a bad release. It has to be
runnable on a bare interpreter: a Raspberry Pi that fell back to ``rules_only``,
lost its CatBoost wheel, or has no Hailo stack at all must still be able to
validate, install and roll back a model release.

That property is invisible in a normal test run, because the development
environment installs numpy, pandas, catboost and ccxt anyway. This module pins
it in two directions:

* the channel modules may only import the standard library plus this repository,
* the tests that prove the channel may only import the standard library plus
  pytest, which is what the backend-free CI job provides.

If either list grows, the backend-free job in ``.github/workflows/ci.yml`` stops
being a proof and this test fails first.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Runtime code of the channel: reader, integrity helper, bundle format, the
# scorecard verdict it trusts, and the publish/fetch/manage CLIs.
CHANNEL_MODULES = (
    "src/file_integrity.py",
    "src/model_release.py",
    "src/model_release_bundle.py",
    "src/scorecard_gate.py",
    "scripts/pack_model_release.py",
    "scripts/fetch_model_release.py",
    "scripts/manage_model_release.py",
)

# Packages that exist in the full development environment but are deliberately
# absent from a node that has fallen back to rules-only operation. The channel
# may not import any of them.
BACKEND_PACKAGES = frozenset(
    {
        "catboost",
        "ccxt",
        "dotenv",
        "fastapi",
        "hailo_platform",
        "numpy",
        "pandas",
        "psycopg",
        "sklearn",
        "torch",
        "transformers",
    }
)

# The interpreter the backend-free CI job builds actually lacks these, so it can
# assert their absence instead of merely not importing them.
CI_BLOCKED_PACKAGES = (
    "hailo_platform",
    "catboost",
    "sklearn",
    "numpy",
    "pandas",
    "ccxt",
)

# Modules of this repository, importable as namespace/regular packages.
LOCAL_PACKAGES = ("src", "scripts", "tests")

CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def _top_level_imports(relative: str) -> set[str]:
    """Return the top-level module names imported by a repository file."""
    path = ROOT / relative
    assert path.is_file(), f"expected {relative} to exist"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative import inside this repository
                continue
            assert node.module is not None
            names.add(node.module.split(".")[0])
    return names


def _channel_tests(block: str) -> tuple[str, ...]:
    """Every repository test file the backend-free job hands to pytest."""
    lines = block.splitlines()
    try:
        start = next(
            index
            for index, line in enumerate(lines)
            if line.strip().startswith("uv run --no-project --with pytest pytest")
        )
    except StopIteration:  # pragma: no cover - fails loudly, never silently skips
        raise AssertionError("backend-free job has no bare-interpreter pytest invocation") from None
    found: list[str] = []
    index = start
    while True:
        line = lines[index]
        found.extend(re.findall(r"tests/[A-Za-z0-9_]+\.py", line))
        if not line.rstrip().endswith("\\"):
            break
        index += 1
    assert found, "backend-free job runs no test file"
    return tuple(dict.fromkeys(found))


def _job_block(name: str) -> str:
    """Return the text of the CI job with the given name."""
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    match = re.search(rf"(?m)^[ \t]{{2}}{re.escape(name)}:[ \t]*\n", text)
    assert match is not None, f"ci.yml has no {name} job"
    rest = text[match.end() :]
    following = re.search(r"(?m)^[ \t]{2}[a-zA-Z0-9_-]+:[ \t]*$", rest)
    return rest if following is None else rest[: following.start()]


@pytest.mark.parametrize("relative", CHANNEL_MODULES)
def test_channel_module_imports_only_the_standard_library(relative):
    allowed = set(sys.stdlib_module_names) | set(LOCAL_PACKAGES)
    offenders = sorted(_top_level_imports(relative) - allowed)
    assert not offenders, f"{relative} imports non-stdlib modules: {offenders}"


@pytest.mark.parametrize("relative", CHANNEL_MODULES)
def test_channel_module_never_names_a_backend_package(relative):
    offenders = sorted(_top_level_imports(relative) & BACKEND_PACKAGES)
    assert not offenders, f"{relative} depends on a backend package: {offenders}"


@pytest.mark.parametrize(
    "relative",
    _channel_tests(_job_block("inference-matrix")),
)
def test_channel_test_imports_only_stdlib_and_pytest(relative):
    allowed = set(sys.stdlib_module_names) | set(LOCAL_PACKAGES) | {"pytest"}
    offenders = sorted(_top_level_imports(relative) - allowed)
    assert not offenders, f"{relative} imports more than stdlib and pytest: {offenders}"


def test_channel_files_are_all_present():
    missing = [relative for relative in CHANNEL_MODULES if not (ROOT / relative).is_file()]
    assert not missing, f"model channel files disappeared: {missing}"


def test_backend_free_ci_job_runs_the_model_channel():
    """The backend-free job must keep covering the channel, not just inference."""
    block = _job_block("inference-matrix")
    run = _channel_tests(block)
    assert "tests/test_model_release.py" in run
    assert "tests/test_fetch_model_release.py" in run
    assert "model_channel_backend_free_ok" in block


def test_backend_free_job_still_proves_no_backend_package():
    block = _job_block("inference-matrix")
    missing = [package for package in CI_BLOCKED_PACKAGES if package not in block]
    assert not missing, f"backend-free assertion no longer blocks: {missing}"
