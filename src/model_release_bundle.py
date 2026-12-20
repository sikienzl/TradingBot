"""Portable bundles for immutable paired model releases.

``src.model_release`` already defines the unit of distribution: a release
directory with ``manifest.json``, ``cpu/`` and ``hailo/`` that validates against
the paired artifact contract. What is missing is a way to move that directory
between machines. A model is built and promoted on the x86 worker, but it has to
run on a single Raspberry Pi or on a cluster node, and copying four loose files
by hand is exactly how a half-paired model gets deployed.

This module turns one validated release directory into a single deterministic
archive plus a SHA-256 sidecar, and turns such an archive back into an installed
release. Both directions fail closed: packing refuses a release that does not
validate, and unpacking rejects an archive whose members, paths, manifest or
checksums do not match the paired release contract *before* anything is written
next to the ``active`` symlink.

Standard library only, like :mod:`src.model_release`, so the tooling ships in the
Pi and x86-64 archives without pulling in numpy or CatBoost.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import shutil
import stat
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.file_integrity import sha256_file
from src.model_release import (
    EXPECTED_ARTIFACTS,
    release_directory,
    validate_manifest,
    validate_release,
    validate_release_id,
)

#: Archive suffix of a model bundle and of its checksum sidecar.
BUNDLE_SUFFIX = ".tar.gz"
CHECKSUM_SUFFIX = ".sha256"

#: Manifest member inside the archive, next to the four paired artifacts.
MANIFEST_MEMBER = "manifest.json"

#: The complete member set a bundle may contain, below its release directory.
BUNDLE_MEMBERS: frozenset[str] = frozenset(
    {MANIFEST_MEMBER, *EXPECTED_ARTIFACTS.values()}
)


def bundle_name(release_id: str) -> str:
    """Archive name for one release, used for both the asset and its sidecar."""
    return f"trading-model-{validate_release_id(release_id)}{BUNDLE_SUFFIX}"


def checksum_name(release_id: str) -> str:
    """Name of the SHA-256 sidecar that belongs to :func:`bundle_name`."""
    return bundle_name(release_id) + CHECKSUM_SUFFIX


# ---------------------------------------------------------------------------
# Packing a release that already exists on this machine
# ---------------------------------------------------------------------------


def _release_payload(release: Path, manifest: dict[str, Any]) -> dict[str, bytes]:
    """Every bundle member of ``release`` as bytes, keyed by archive path."""
    payload = {MANIFEST_MEMBER: (release / MANIFEST_MEMBER).read_bytes()}
    for artifact in manifest["artifacts"].values():
        relative = str(artifact["path"])
        payload[relative] = (release / relative).read_bytes()
    return payload


def _build_archive(release_id: str, payload: dict[str, bytes]) -> bytes:
    """Deterministic tar.gz: sorted members, fixed metadata, no timestamps.

    Two builds of one release must produce one checksum, the same rule the
    cluster archive follows, so a published bundle can be re-downloaded and
    compared against the checksum an operator already has.
    """
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=9, mtime=0) as gz, \
            tarfile.open(fileobj=gz, mode="w") as tar:
        directory = tarfile.TarInfo(release_id)
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o755
        directory.mtime = 0
        directory.uid = directory.gid = 0
        directory.uname = directory.gname = ""
        tar.addfile(directory)
        for member in sorted(payload):
            info = tarfile.TarInfo(f"{release_id}/{member}")
            info.size = len(payload[member])
            info.mode = 0o644
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tar.addfile(info, io.BytesIO(payload[member]))
    return buffer.getvalue()


def _verify_archive(
    archive: Path, release_id: str, payload: dict[str, bytes]
) -> None:
    """Re-read the archive just written and require it to match the release."""
    with tarfile.open(archive, "r:gz") as tar:
        members = {member.name: member for member in tar.getmembers()}
        expected = {release_id} | {f"{release_id}/{name}" for name in payload}
        if set(members) != expected:
            raise ValueError("Model bundle members do not match the release directory")
        for name, member in members.items():
            if not member.isfile():
                continue
            extracted = tar.extractfile(member)
            if extracted is None:
                raise ValueError(f"Model bundle member is unreadable: {name}")
            if extracted.read() != payload[name[len(release_id) + 1:]]:
                raise ValueError(f"Model bundle content mismatch: {name}")


def pack_release(
    release_root: str | Path,
    release_id: str,
    output_dir: str | Path,
) -> Path:
    """Publish ``releases/<release_id>`` as a checksummed bundle in ``output_dir``.

    The release is validated first, so a bundle can never be published for a
    directory whose artifacts no longer match their manifest.
    """
    release = release_directory(release_root, release_id)
    manifest = validate_release(release)
    payload = _release_payload(release, manifest)

    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    archive = output / bundle_name(release_id)
    archive.write_bytes(_build_archive(release_id, payload))
    _verify_archive(archive, release_id, payload)

    checksum = sha256_file(archive)
    sidecar = output / (archive.name + CHECKSUM_SUFFIX)
    sidecar.write_text(f"{checksum}  {archive.name}\n", encoding="ascii")
    return archive


# ---------------------------------------------------------------------------
# Reading and installing a published bundle
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelBundle:
    """A model bundle that passed every envelope check, held in memory.

    Nothing is written to disk until :func:`install_bundle`, so a malformed or
    truncated archive can never leave a partial release next to ``active``.
    """

    release_id: str
    manifest: dict[str, Any]
    members: dict[str, bytes]
    sha256: str


def _safe_member(release_id: str, name: str) -> str | None:
    """Return the release-relative path of ``name``, or ``None`` for the directory."""
    prefix = f"{release_id}/"
    if name == release_id:
        return None
    if not name.startswith(prefix):
        raise ValueError(f"Model bundle member escapes the release directory: {name}")
    relative = name[len(prefix):]
    if not relative or relative != os.path.normpath(relative):
        raise ValueError(f"Model bundle member has an unsafe path: {name}")
    if ".." in relative.split("/"):
        raise ValueError(f"Model bundle member escapes the release directory: {name}")
    if relative not in BUNDLE_MEMBERS:
        raise ValueError(f"Unexpected model bundle member: {relative}")
    return relative


def _read_bundle(archive: Path) -> tuple[str, dict[str, bytes]]:
    """Parse the archive envelope: one release directory, known regular members."""
    release_id = ""
    members: dict[str, bytes] = {}
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            if not (member.isfile() or member.isdir()):
                raise ValueError(
                    f"Model bundle member is not a regular file: {member.name}"
                )
            if stat.S_IMODE(member.mode) & 0o022:
                raise ValueError(
                    f"Model bundle member has unsafe permissions: {member.name}"
                )
            if not release_id:
                release_id = validate_release_id(member.name.split("/", 1)[0])
            relative = _safe_member(release_id, member.name)
            if relative is None:
                continue
            extracted = tar.extractfile(member)
            if extracted is None:
                raise ValueError(f"Model bundle member is unreadable: {member.name}")
            members[relative] = extracted.read()
    if not release_id:
        raise ValueError("Model bundle is empty")
    missing = sorted(BUNDLE_MEMBERS - set(members))
    if missing:
        raise ValueError("Model bundle is missing: " + ", ".join(missing))
    return release_id, members


def read_bundle(archive: str | Path, expected_sha256: str = "") -> ModelBundle:
    """Load and fully validate a bundle archive without touching the release root.

    ``expected_sha256`` is checked when the caller already knows the published
    checksum, so a corrupt download is reported as a checksum problem rather
    than as a malformed archive.
    """
    path = Path(archive)
    checksum = sha256_file(path)
    if expected_sha256 and checksum != expected_sha256:
        raise ValueError(f"Model bundle checksum mismatch: {path.name}")
    release_id, members = _read_bundle(path)
    manifest = validate_manifest(
        json.loads(members[MANIFEST_MEMBER].decode("utf-8")), release_id
    )
    if manifest["release_id"] != release_id:
        raise ValueError("Model bundle manifest ID does not match its release directory")
    return ModelBundle(
        release_id=release_id,
        manifest=manifest,
        members=members,
        sha256=checksum,
    )


def read_bundle_checksum(archive: str | Path, sidecar: str | Path) -> str:
    """Verify ``archive`` against its ``<name>.sha256`` sidecar and return the digest.

    The sidecar format is the one ``sha256sum --check`` writes, because that is
    what an operator verifies by hand and what the release workflow publishes.
    """
    archive_path = Path(archive)
    text = Path(sidecar).read_text(encoding="ascii")
    fields = text.split("\n", 1)[0].split()
    if len(fields) != 2 or len(fields[0]) != 64:
        raise ValueError(f"Model bundle checksum file is malformed: {Path(sidecar).name}")
    if fields[1] != archive_path.name:
        raise ValueError(
            "Model bundle checksum file names a different archive: "
            f"{fields[1]} != {archive_path.name}"
        )
    if sha256_file(archive_path) != fields[0]:
        raise ValueError(f"Model bundle checksum mismatch: {archive_path.name}")
    return fields[0]


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def install_bundle(bundle: ModelBundle, release_root: str | Path) -> Path:
    """Install a validated bundle as ``releases/<id>`` without activating it.

    The artifacts are written to a staging directory inside ``releases/`` and
    only moved into place after ``validate_release`` has re-checked every
    checksum on disk, so a bundle that was tampered with in transit never
    becomes a rollback target. The ``active`` symlink is deliberately left
    alone: installing a model and switching to it are two separate operator
    actions, and switching is the scorecard-gated one.
    """
    root = Path(release_root).resolve()
    releases = root / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    final = releases / bundle.release_id
    if final.exists():
        raise FileExistsError(
            f"Model release already exists: {bundle.release_id}"
        )
    # The staging directory is named after the release, inside a unique parent,
    # because ``validate_release`` derives the expected manifest ID from the
    # directory name. The unique parent also keeps the archive on the same
    # filesystem as ``releases/<id>``, so the final move is atomic.
    staging_parent = Path(tempfile.mkdtemp(prefix=f".{bundle.release_id}-", dir=releases))
    staging = staging_parent / bundle.release_id
    staging.mkdir()
    try:
        for member, data in bundle.members.items():
            target = staging / member
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        validate_release(staging)
        _sync_directory(staging)
        os.replace(staging, final)
        _sync_directory(releases)
    except BaseException:
        shutil.rmtree(staging_parent, ignore_errors=True)
        raise
    shutil.rmtree(staging_parent, ignore_errors=True)
    return final
