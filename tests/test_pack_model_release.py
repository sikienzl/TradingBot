"""Tests for scripts/pack_model_release.py (the publishing side of a model bundle)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.file_integrity import sha256_file
from src.model_release import promote_release
from tests.test_model_release import _inputs

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "pack_model_release.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("pack_model_release", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def worker_root(tmp_path: Path) -> Path:
    root = tmp_path / "worker-models"
    promote_release(root, "trading-2026-01", *_inputs(tmp_path / "art"))
    return root


def test_main_publishes_bundle_and_sidecar(
    worker_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_module()
    out = tmp_path / "dist"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pack_model_release.py",
            "--release-root", str(worker_root),
            "--release-id", "trading-2026-01",
            "--output-dir", str(out),
        ],
    )
    assert module.main() == 0

    archive = out / "trading-model-trading-2026-01.tar.gz"
    sidecar = out / "trading-model-trading-2026-01.tar.gz.sha256"
    assert archive.is_file()
    assert sidecar.read_text(encoding="ascii").startswith(sha256_file(archive))
    printed = capsys.readouterr().out
    assert str(archive) in printed
    assert str(sidecar) in printed


def test_main_refuses_a_release_that_does_not_validate(
    worker_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (worker_root / "releases" / "trading-2026-01" / "hailo" / "model.hef").write_bytes(
        b"converted elsewhere"
    )
    module = _load_module()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pack_model_release.py",
            "--release-root", str(worker_root),
            "--release-id", "trading-2026-01",
            "--output-dir", str(tmp_path / "dist"),
        ],
    )
    assert module.main() == 1
    assert "cannot be published" in capsys.readouterr().err
    assert not (tmp_path / "dist").exists()


def test_script_is_executable_and_has_a_shebang() -> None:
    assert os.access(SCRIPT, os.X_OK)
    assert SCRIPT.read_text(encoding="utf-8").startswith("#!")


def test_script_runs_as_a_subprocess(worker_root: Path, tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--release-root", str(worker_root),
         "--release-id", "trading-2026-01", "--output-dir", str(tmp_path / "dist")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "dist" / "trading-model-trading-2026-01.tar.gz").is_file()
