"""Tests for scripts/fetch_model_release.py (the install side of a model bundle).

The Pi/cluster node is where these tests matter: a node that cannot verify a
model must end up with no new release at all, and installing must never change
which model is active by itself.
"""

from __future__ import annotations

import http.server
import importlib.util
import io
import json
import socket
import sys
import threading
from pathlib import Path

import pytest

from src.model_release import (
    RELEASE_ROOT_ENV,
    promote_release,
    read_active_release,
)
from src.model_release_bundle import bundle_name, pack_release
from tests.test_model_release import _inputs

SCRIPT = Path(__file__).resolve().parent / ".." / "scripts" / "fetch_model_release.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("fetch_model_release", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def published(tmp_path: Path) -> tuple[Path, Path]:
    """A worker release root plus the bundle directory published from it."""
    worker = tmp_path / "worker-models"
    promote_release(worker, "trading-2026-01", *_inputs(tmp_path / "art"))
    dist = tmp_path / "dist"
    pack_release(worker, "trading-2026-01", dist)
    return worker, dist


def _run(module, monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["fetch_model_release.py", *argv])
    return module.main()


# ---------------------------------------------------------------------------
# Local install
# ---------------------------------------------------------------------------


def test_local_install_verifies_the_sidecar(
    published: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_module()
    _, dist = published
    target = tmp_path / "pi-models"
    rc = _run(
        module, monkeypatch,
        "--release-root", str(target),
        "--file", str(dist / bundle_name("trading-2026-01")),
    )
    assert rc == 0
    assert (target / "releases" / "trading-2026-01" / "manifest.json").is_file()
    assert read_active_release(target) is None
    out = capsys.readouterr().out
    assert "Installed model release trading-2026-01" in out
    assert "Not activated." in out
    assert "manage_model_release.py rollback" in out


def test_local_install_without_sidecar_needs_an_explicit_checksum(
    published: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_module()
    _, dist = published
    (dist / f"{bundle_name('trading-2026-01')}.sha256").unlink()
    rc = _run(
        module, monkeypatch,
        "--release-root", str(tmp_path / "pi-models"),
        "--file", str(dist / bundle_name("trading-2026-01")),
    )
    assert rc == 2
    assert "Missing checksum sidecar" in capsys.readouterr().err
    assert not (tmp_path / "pi-models").exists()


def test_local_install_accepts_an_expected_checksum(
    published: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_module()
    _, dist = published
    archive = dist / bundle_name("trading-2026-01")
    expected = (dist / f"{archive.name}.sha256").read_text(encoding="ascii").split()[0]
    (dist / f"{archive.name}.sha256").unlink()
    target = tmp_path / "pi-models"
    rc = _run(
        module, monkeypatch,
        "--release-root", str(target),
        "--file", str(archive),
        "--expected-sha256", expected,
    )
    assert rc == 0
    assert (target / "releases" / "trading-2026-01").is_dir()


def test_local_install_rejects_a_wrong_expected_checksum(
    published: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_module()
    _, dist = published
    target = tmp_path / "pi-models"
    rc = _run(
        module, monkeypatch,
        "--release-root", str(target),
        "--file", str(dist / bundle_name("trading-2026-01")),
        "--expected-sha256", "0" * 64,
    )
    assert rc == 1
    assert "was not installed" in capsys.readouterr().err
    assert not target.exists()


def test_activate_switches_the_active_release(
    published: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_module()
    _, dist = published
    target = tmp_path / "pi-models"
    rc = _run(
        module, monkeypatch,
        "--release-root", str(target),
        "--file", str(dist / bundle_name("trading-2026-01")),
        "--activate",
    )
    assert rc == 0
    active = read_active_release(target)
    assert active is not None
    assert active.release_id == "trading-2026-01"
    assert active.artifacts_verified
    assert "Active model release" in capsys.readouterr().out


def test_release_root_comes_from_the_environment(
    published: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_module()
    _, dist = published
    target = tmp_path / "pi-models"
    monkeypatch.setenv(RELEASE_ROOT_ENV, str(target))
    rc = _run(module, monkeypatch, "--file", str(dist / bundle_name("trading-2026-01")))
    assert rc == 0
    assert (target / "releases" / "trading-2026-01").is_dir()

    monkeypatch.delenv(RELEASE_ROOT_ENV, raising=False)
    rc = _run(module, monkeypatch, "--file", str(dist / bundle_name("trading-2026-01")))
    assert rc == 2
    assert "No release root" in capsys.readouterr().err


def test_no_source_is_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_module()
    rc = _run(module, monkeypatch, "--release-root", str(tmp_path / "pi-models"))
    assert rc == 1
    assert "--file, --url or --tag" in capsys.readouterr().err


def test_tag_without_release_id_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_module()
    monkeypatch.setenv("TRADING_GITHUB_REPO", "sikienzl/TradingBot")
    rc = _run(
        module, monkeypatch,
        "--release-root", str(tmp_path / "pi-models"),
        "--tag", "v1.0.38",
    )
    assert rc == 1
    assert "--tag also needs --release-id" in capsys.readouterr().err


def test_repo_is_required_for_github_lookups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_module()
    monkeypatch.delenv("TRADING_GITHUB_REPO", raising=False)
    rc = _run(
        module, monkeypatch,
        "--release-root", str(tmp_path / "pi-models"),
        "--tag", "v1.0.38",
        "--release-id", "trading-2026-01",
    )
    assert rc == 1
    assert "TRADING_GITHUB_REPO" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Remote install over HTTP
# ---------------------------------------------------------------------------


class _Handler(http.server.BaseHTTPRequestHandler):
    root: Path

    def do_GET(self) -> None:
        name = self.path.lstrip("/")
        payload = (self.root / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture()
def server(published: tuple[Path, Path]):
    _, dist = published
    handler = type("Handler", (_Handler,), {"root": dist})
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.server_close()


def test_url_install_downloads_and_verifies_the_sidecar(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_module()
    target = tmp_path / "pi-models"
    rc = _run(
        module, monkeypatch,
        "--release-root", str(target),
        "--url", f"{server}/{bundle_name('trading-2026-01')}",
    )
    assert rc == 0
    assert (target / "releases" / "trading-2026-01").is_dir()
    assert read_active_release(target) is None
    assert "Installed model release trading-2026-01" in capsys.readouterr().out


def test_url_install_detects_a_corrupt_asset(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_module()
    target = tmp_path / "pi-models"
    rc = _run(
        module, monkeypatch,
        "--release-root", str(target),
        "--url", f"{server}/{bundle_name('trading-2026-01')}",
        "--expected-sha256", "1" * 64,
    )
    assert rc == 1
    assert "was not installed" in capsys.readouterr().err
    assert not target.exists()


def test_asset_url_resolves_a_release_asset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_module()
    payload = json.dumps(
        {
            "assets": [
                {"name": "trading-bot-pi-v1.0.38.tar.gz",
                 "browser_download_url": "https://example.invalid/bot.tar.gz"},
                {"name": bundle_name("trading-2026-01"),
                 "browser_download_url": "https://example.invalid/model.tar.gz"},
            ]
        }
    ).encode("utf-8")

    seen: list[str] = []

    def fake_urlopen(request, timeout: float):  # type: ignore[no-untyped-def]
        seen.append(request.full_url)
        assert request.headers["User-agent"] == module.USER_AGENT
        assert timeout > 0
        return io.BytesIO(payload)

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)
    url = module.asset_url("sikienzl/TradingBot", "v1.0.38",
                           bundle_name("trading-2026-01"), 10.0)
    assert url == "https://example.invalid/model.tar.gz"
    assert seen == ["https://api.github.com/repos/sikienzl/TradingBot/releases/tags/v1.0.38"]


def test_asset_url_reports_a_missing_asset(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_module()

    monkeypatch.setattr(module.urllib.request, "urlopen",
                        lambda request, timeout: io.BytesIO(b'{"assets": []}'))
    with pytest.raises(ValueError, match="has no asset named"):
        module.asset_url("sikienzl/TradingBot", "v1.0.38",
                         bundle_name("trading-2026-01"), 10.0)


def test_tag_lookup_installs_the_published_bundle(
    published: tuple[Path, Path], server: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_module()
    monkeypatch.setattr(
        module,
        "asset_url",
        lambda repo, tag, asset, timeout: f"{server}/{asset}",
    )
    monkeypatch.setenv("TRADING_GITHUB_REPO", "sikienzl/TradingBot")
    target = tmp_path / "pi-models"
    rc = _run(
        module, monkeypatch,
        "--release-root", str(target),
        "--tag", "v1.0.38",
        "--release-id", "trading-2026-01",
    )
    assert rc == 0
    assert (target / "releases" / "trading-2026-01").is_dir()


def test_download_file_streams_to_disk(
    published: tuple[Path, Path], server: str, tmp_path: Path
) -> None:
    module = _load_module()
    _, dist = published
    source = dist / bundle_name("trading-2026-01")
    destination = tmp_path / "downloaded.tar.gz"
    module.download_file(f"{server}/{source.name}", destination, 10.0)
    assert destination.read_bytes() == source.read_bytes()


def test_activate_switches_an_existing_active_release(
    published: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_module()
    worker, dist = published
    promote_release(worker, "trading-2026-02", *_inputs(tmp_path / "art2"))
    pack_release(worker, "trading-2026-02", dist)
    target = tmp_path / "pi-models"
    assert _run(
        module, monkeypatch,
        "--release-root", str(target),
        "--file", str(dist / bundle_name("trading-2026-01")),
        "--activate",
    ) == 0
    assert read_active_release(target).release_id == "trading-2026-01"  # type: ignore[union-attr]
    assert _run(
        module, monkeypatch,
        "--release-root", str(target),
        "--file", str(dist / bundle_name("trading-2026-02")),
        "--activate",
    ) == 0
    active = read_active_release(target)
    assert active is not None and active.release_id == "trading-2026-02"
    assert (target / "releases" / "trading-2026-01").is_dir()
