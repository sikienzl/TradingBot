#!/usr/bin/env python3
"""Download and install a published model bundle on this machine.

``scripts/pack_model_release.py`` publishes ``trading-model-<release-id>.tar.gz``
plus a SHA-256 sidecar; this script is the other end. It fetches the pair over
HTTPS, verifies the archive against its sidecar (or an explicit
``--expected-sha256``), validates the paired release contract *before* writing
anything, and installs it as ``releases/<release-id>`` under the release root.

The install deliberately does not switch the running model. Activation stays a
separate, explicit step (``--activate`` here, or
``scripts/manage_model_release.py rollback``, which is the same
validate-then-activate primitive) because promotion is the scorecard-gated
action in this repository.

Every failure path leaves the release root exactly as it was: a corrupt
download, a checksum mismatch, a manifest that does not describe a paired
release or an archive with unexpected members aborts before the ``active``
symlink is read, let alone changed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# The script runs from the repository root (systemd sets PYTHONPATH and the Pi
# package ships src/ next to scripts/), but make the import work when the
# script is invoked directly as well.
_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.model_release import (
    RELEASE_ROOT_ENV,
    resolve_release_root,
    rollback_release,
)
from src.model_release_bundle import (
    ModelBundle,
    bundle_name,
    install_bundle,
    read_bundle,
    read_bundle_checksum,
)

DEFAULT_TIMEOUT_SECONDS = 60.0
USER_AGENT = "TradingBot/1.0 (fetch_model_release)"
GITHUB_API = "https://api.github.com"
REPO_ENV = "TRADING_GITHUB_REPO"
#: GitHub release tag model bundles are published under when the operator does
#: not name one. Bundles are extra assets of the normal bot release, not a
#: separate tag namespace: a ``model-*`` tag would change how hatch-vcs derives
#: the bot version, and the release workflow only triggers on ``v*``.
BUNDLE_TAG_ENV = "TRADING_MODEL_BUNDLE_TAG"


def download_file(url: str, destination: Path, timeout: float) -> None:
    """Stream ``url`` to ``destination`` without buffering it in memory.

    Model bundles are tens of megabytes and a Pi has little RAM, so the download
    is copied in blocks rather than read into one bytes object.
    """
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response, \
            destination.open("wb") as handle:  # nosec B310
        for block in iter(lambda: response.read(1024 * 256), b""):
            handle.write(block)


def resolve_repo(explicit: str) -> str:
    """Repository slug used for GitHub asset lookups."""
    repo = (explicit or os.getenv(REPO_ENV, "")).strip()
    if not repo:
        raise ValueError(f"GitHub downloads need --repo (owner/name) or {REPO_ENV}")
    return repo


def asset_url(repo: str, tag: str, asset: str, timeout: float) -> str:
    """Resolve the browser download URL of one asset of a public GitHub release.

    Only the public API is used and no credential is sent, so this works on a
    stock Pi with no GitHub token.
    """
    url = f"{GITHUB_API}/repos/{repo}/releases/tags/{tag}"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310
        payload = json.loads(response.read())
    for entry in payload.get("assets", []):
        if not isinstance(entry, dict):
            continue
        download_url = entry.get("browser_download_url")
        if entry.get("name") == asset and isinstance(download_url, str) and download_url:
            return download_url
    raise ValueError(f"Release {repo}@{tag} has no asset named {asset}")


def describe(
    bundle: ModelBundle,
    release: Path,
    *,
    release_root: Path,
    activate: bool,
) -> None:
    """Report what was installed and how to make it live."""
    manifest = bundle.manifest
    print(
        f"Installed model release {bundle.release_id}: "
        f"contract={manifest['feature_contract']} "
        f"features={len(manifest['features'])} "
        f"training_data_sha256={manifest['training_data_sha256']} "
        f"bundle_sha256={bundle.sha256}"
    )
    if activate:
        rollback_release(release_root, bundle.release_id)
        print(f"Active model release: {release}")
        return
    print(
        "Not activated. Activate with: scripts/manage_model_release.py rollback "
        f"--release-root {release_root} --release-id {bundle.release_id}"
    )


def install_local(
    archive: Path, release_root: Path, expected_sha256: str, activate: bool
) -> int:
    """Verify and install a bundle that is already on disk."""
    expected = expected_sha256
    if not expected:
        sidecar = archive.with_name(archive.name + ".sha256")
        if not sidecar.is_file():
            print(
                f"Missing checksum sidecar {sidecar}; pass --expected-sha256 to "
                "verify without it.",
                file=sys.stderr,
            )
            return 2
        expected = read_bundle_checksum(archive, sidecar)
    bundle = read_bundle(archive, expected)
    release = install_bundle(bundle, release_root)
    describe(bundle, release, release_root=release_root, activate=activate)
    return 0


def _asset_name(url: str) -> str:
    """File name a download URL points at.

    The checksum sidecar is a ``sha256sum`` style line that names the published
    asset, so the download has to keep that name for the sidecar to apply to it.
    """
    name = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
    if not name:
        raise ValueError(f"Download URL has no file name: {url}")
    return name


def install_remote(
    bundle_url: str,
    release_root: Path,
    expected_sha256: str,
    timeout: float,
    activate: bool,
) -> int:
    """Download, verify and install one bundle, keeping the download in a temp dir."""
    name = _asset_name(bundle_url)
    with tempfile.TemporaryDirectory(prefix="model-bundle-") as tmp:
        archive = Path(tmp) / name
        download_file(bundle_url, archive, timeout)
        expected = expected_sha256
        if not expected:
            sidecar = Path(tmp) / f"{name}.sha256"
            download_file(f"{bundle_url}.sha256", sidecar, timeout)
            expected = read_bundle_checksum(archive, sidecar)
        bundle = read_bundle(archive, expected)
        release = install_bundle(bundle, release_root)
        describe(bundle, release, release_root=release_root, activate=activate)
    return 0


def resolve_bundle_url(args: argparse.Namespace) -> str:
    """Figure out which archive URL the operator asked for."""
    if args.url:
        return args.url
    if args.tag:
        if not args.release_id:
            raise ValueError("--tag also needs --release-id")
        return asset_url(
            resolve_repo(args.repo),
            args.tag,
            bundle_name(args.release_id),
            args.timeout_seconds,
        )
    raise ValueError("Pass --file, --url or --tag with --release-id")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--release-root",
        type=Path,
        default=None,
        help=f"Release root to install into (default: ${RELEASE_ROOT_ENV})",
    )
    source = parser.add_argument_group("bundle source")
    source.add_argument(
        "--file",
        type=Path,
        help="Local bundle archive instead of a download",
    )
    source.add_argument(
        "--url",
        help="Direct HTTPS URL of the trading-model-<id>.tar.gz asset",
    )
    source.add_argument(
        "--tag",
        default=os.getenv(BUNDLE_TAG_ENV, "").strip(),
        help="GitHub release tag the bundle is an extra asset of (e.g. v1.0.38)",
    )
    source.add_argument(
        "--release-id",
        help="Release ID of the asset to resolve with --tag",
    )
    source.add_argument(
        "--repo",
        default="",
        help=f"GitHub repository slug owner/name (default: ${REPO_ENV})",
    )
    parser.add_argument(
        "--expected-sha256",
        default="",
        help="Verify the archive against this checksum instead of the sidecar",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="Network timeout for the download",
    )
    parser.add_argument(
        "--activate",
        action="store_true",
        help="Also point the active symlink at the installed release, which runs "
        "the same validate-then-activate primitive as a rollback",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()

    release_root = args.release_root
    if release_root is None:
        configured = resolve_release_root()
        if not configured:
            print(
                f"No release root: pass --release-root or set {RELEASE_ROOT_ENV}.",
                file=sys.stderr,
            )
            return 2
        release_root = Path(configured)

    try:
        if args.file is not None:
            return install_local(
                args.file, release_root, args.expected_sha256, args.activate
            )
        bundle_url = resolve_bundle_url(args)
        return install_remote(
            bundle_url,
            release_root,
            args.expected_sha256,
            args.timeout_seconds,
            args.activate,
        )
    except (OSError, TypeError, ValueError, urllib.error.URLError) as exc:
        # Fail closed and loudly: an operator who cannot verify a model must not
        # end up with a partially installed release they might activate.
        print(f"Model release was not installed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
