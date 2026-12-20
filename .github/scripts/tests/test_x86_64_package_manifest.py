"""Guard the x86-64 ("Local computer") package against installer drift.

The x86-64 archive is staged by an explicit ``cp`` list in
``.github/workflows/release.yml`` and installed by
``scripts/install_x86_64.sh``, which is the only thing that proves the packaged
requirement profile is actually installable on a 64-bit PC. These tests keep the
installer, the staging list and the release Python floor in sync without
third-party dependencies, mirroring
``.github/scripts/tests/test_pi_package_manifest.py`` for the Pi profile.
"""

import pathlib
import re
import tomllib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[3]
RELEASE_WORKFLOW = ROOT / ".github/workflows/release.yml"
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
PYPROJECT = ROOT / "pyproject.toml"
INSTALL_X86 = ROOT / "scripts/install_x86_64.sh"
REQUIREMENTS_X86 = ROOT / "requirements-x86_64.txt"

# Direct "${INSTALL_DIR}/scripts/name" style references (no variable expansion).
DIRECT_RE = re.compile(r"\$\{INSTALL_DIR\}/(scripts)/([A-Za-z0-9_.-]+)")
# Staged package paths inside the staging step, including "${X86_PKG}/scripts/name".
STAGED_RE = re.compile(r"(?:\$\{X86_PKG\}/|^)(scripts)/([A-Za-z0-9_.-]+)$")
# A packaged wrapper invokes its helpers as "${INSTALL_DIR}/scripts/name" or
# "-m scripts.module", so those files have to ship with the wrapper.
WRAPPER_CALL_RE = re.compile(r"\$\{?(?:INSTALL_DIR|ROOT_DIR)\}?/scripts/([A-Za-z0-9_.-]+)")
WRAPPER_MODULE_RE = re.compile(r"-m\s+scripts\.([A-Za-z0-9_]+)")
# A packaged script may import a sibling helper through the "scripts" namespace
# package; that helper has to ship too or the entry point fails at import time.
SIBLING_IMPORT_RE = re.compile(r"^from\s+scripts\.([A-Za-z0-9_]+)\s+import", re.MULTILINE)
FLOOR_RE = re.compile(r"^PYTHON_FLOOR_MINOR=(\d+)$", re.MULTILINE)


def _staging_step() -> str:
    """Return the shell body of the "Stage x86-64 runtime files" step."""
    text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    match = re.search(
        r'-\s+name:\s+Stage x86-64 runtime files\n(.*?)\n\s{6}-\s+name:',
        text,
        re.DOTALL,
    )
    if match is None:
        raise AssertionError('release.yml has no "Stage x86-64 runtime files" step')
    return match.group(1)


def _smoke_step(text: str) -> str:
    """Return the body of the ci.yml step that imports the packaged x86-64 tree."""
    match = re.search(
        r'-\s+name:\s+Smoke test the profile against the repository tree\n(.*?)\n\s{6}-\s+name:',
        text,
        re.DOTALL,
    )
    if match is None:
        raise AssertionError('ci.yml has no "Smoke test the profile against the repository tree" step')
    return match.group(1)


def staged_paths() -> set[str]:
    """Every scripts/ path the x86-64 staging step copies into the package."""
    found: set[str] = set()
    for line in _staging_step().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for token in re.split(r"\s+", stripped):
            token = token.strip('\\').strip('"').strip("'")
            match = STAGED_RE.match(token)
            if match:
                found.add(f"{match.group(1)}/{match.group(2)}")
    return found


def required_files() -> set[str]:
    """Repository-relative paths the staging step refuses to archive without."""
    block = re.search(r"x86_required_files=\((.*?)\n\s*\)", _staging_step(), re.DOTALL)
    if block is None:
        raise AssertionError("release.yml has no x86_required_files list")
    paths = set()
    for line in block.group(1).splitlines():
        token = line.strip().strip('"')
        if not token:
            continue
        paths.add(token.replace("${X86_PKG}/", ""))
    return paths


def installer_references(script: str) -> set[str]:
    """Every scripts/ path the x86-64 installer reads from the extracted package."""
    return {f"{m.group(1)}/{m.group(2)}" for m in DIRECT_RE.finditer(script)}


def _requires_python_minor() -> int:
    with PYPROJECT.open("rb") as handle:
        requires = tomllib.load(handle)["project"]["requires-python"]
    match = re.match(r">=\s*3\.(\d+)$", requires.strip())
    if match is None:
        raise AssertionError(f"unexpected requires-python specifier: {requires!r}")
    return int(match.group(1))


class X86PackageManifestTest(unittest.TestCase):
    def test_profile_artifacts_exist(self) -> None:
        self.assertTrue(REQUIREMENTS_X86.is_file(), "requirements-x86_64.txt is missing")
        self.assertTrue(INSTALL_X86.is_file(), "scripts/install_x86_64.sh is missing")

    def test_staging_step_ships_the_profile_entry_points(self) -> None:
        paths = staged_paths()
        self.assertIn("scripts/install_x86_64.sh", paths)
        self.assertIn("scripts/walk_forward_backtest.py", paths)
        self.assertIn("scripts/model_benchmark.py", paths)

    def test_staged_paths_exist_in_repository(self) -> None:
        missing = sorted(path for path in staged_paths() if not (ROOT / path).exists())
        self.assertEqual(missing, [], "release.yml stages files that are not in the repository")

    def test_installer_references_are_staged(self) -> None:
        staged = staged_paths()
        missing = installer_references(INSTALL_X86.read_text(encoding="utf-8")) - staged
        self.assertEqual(
            missing,
            set(),
            "the x86-64 installer reads package files that release.yml does not stage",
        )

    def test_required_files_are_staged_and_exist(self) -> None:
        staged = staged_paths()
        required = required_files()
        self.assertIn("scripts/install_x86_64.sh", required)
        self.assertIn("requirements-x86_64.txt", required)
        # version.txt is generated by the staging step itself, so it cannot exist
        # in the repository.
        generated = {"version.txt"}
        missing_repo = sorted(
            path for path in required - generated if not (ROOT / path).exists()
        )
        self.assertEqual(missing_repo, [], "required files are not in the repository")
        step = _staging_step()
        not_staged = set()
        for path in required - generated:
            if path.startswith(("scripts/", "deploy/")):
                if path not in staged:
                    not_staged.add(path)
            elif path.startswith(("src/", "docs/")):
                top = path.split("/", 1)[0]
                if f"cp -r {top}" not in step and f"cp -r {top}\n" not in step:
                    not_staged.add(path)
            elif path not in step:
                not_staged.add(path)
        self.assertEqual(not_staged, set(), "required files are not staged by cp")

    def test_staged_wrappers_invoke_staged_scripts(self) -> None:
        """A packaged shell wrapper must not call a helper the package omits."""
        staged = staged_paths()
        for path in sorted(staged):
            if not path.endswith(".sh"):
                continue
            text = (ROOT / path).read_text(encoding="utf-8")
            for script in WRAPPER_CALL_RE.findall(text):
                self.assertIn(
                    f"scripts/{script}",
                    staged,
                    f"{path} runs scripts/{script}, which is not staged",
                )
            for module in WRAPPER_MODULE_RE.findall(text):
                self.assertIn(
                    f"scripts/{module}.py",
                    staged,
                    f"{path} runs -m scripts.{module}, which is not staged",
                )

    def test_staged_scripts_import_staged_siblings(self) -> None:
        """A packaged entry point must not import a helper the package omits."""
        staged = staged_paths()
        missing = set()
        for path in sorted(staged):
            if not path.endswith(".py"):
                continue
            text = (ROOT / path).read_text(encoding="utf-8")
            for sibling in SIBLING_IMPORT_RE.findall(text):
                if f"scripts/{sibling}.py" not in staged:
                    missing.add(f"{path} imports scripts.{sibling}")
        self.assertEqual(missing, set(), "staged scripts import unstaged siblings")

    def test_installer_enforces_the_release_python_floor(self) -> None:
        floor = _requires_python_minor()
        for installer in (INSTALL_X86, ROOT / "scripts/install_pi.sh"):
            match = FLOOR_RE.search(installer.read_text(encoding="utf-8"))
            self.assertIsNotNone(
                match, f"{installer.name} does not declare PYTHON_FLOOR_MINOR"
            )
            self.assertEqual(
                int(match.group(1)),
                floor,
                f"{installer.name} provisions a different Python floor than "
                "requires-python in pyproject.toml",
            )

    def test_installer_provisions_python_with_uv(self) -> None:
        text = INSTALL_X86.read_text(encoding="utf-8")
        self.assertIn(f'--python "3.{_requires_python_minor()}"', text)
        self.assertIn('"${UV_BIN}" venv', text)
        self.assertIn('"${UV_BIN}" pip install', text)

    def test_ci_installs_the_packaged_requirement_profile(self) -> None:
        """The x86-64 profile must be resolved by CI, not only documented."""
        text = CI_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("x86-profile-install:", text)
        self.assertIn("-r requirements-x86_64.txt", text)

    def test_ci_smoke_imports_the_model_distribution_channel(self) -> None:
        """Staging a file is not enough - the profile has to be able to import it.

        The model release reader, bundle format and the publish/fetch/manage CLIs
        ship in this profile, so the profile smoke step in CI must load them.
        Otherwise a missing sibling import would only surface on a workstation
        that happens to install the whole development environment.
        """
        text = CI_WORKFLOW.read_text(encoding="utf-8")
        step = _smoke_step(text)
        for module in (
            "src.file_integrity",
            "src.model_release",
            "src.model_release_bundle",
            "scripts.pack_model_release",
            "scripts.fetch_model_release",
            "scripts.manage_model_release",
        ):
            with self.subTest(module=module):
                self.assertIn(f'"{module}"', step)
        self.assertIn("x86_profile_imports_ok", step)

    def test_requirement_profile_pins_are_exact(self) -> None:
        """A floating pin in a release profile is not reproducible."""
        floating = []
        for line in REQUIREMENTS_X86.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "==" not in line:
                floating.append(line)
        self.assertEqual(floating, [], "requirement pins in requirements-x86_64.txt must be exact")

    def test_staging_verifies_a_bundled_catboost_model(self) -> None:
        """The x86-64 research profile gates a staged model like the Pi package."""
        step = _staging_step()
        self.assertIn(
            'python -m src.model_provenance "${X86_PKG}/model/catboost_trading_model"',
            step,
        )
        self.assertIn('if [[ -d "model/catboost_trading_model" ]]; then', step)


if __name__ == "__main__":
    unittest.main()
