"""Tests for the portable model bundle format (``src.model_release_bundle``).

A bundle is the only supported way to move a paired model release from the x86-64
worker that promoted it to the Pi or cluster node that runs it, so the tests
below concentrate on the two properties that make that safe: a bundle can only be
built from a release that still validates, and an archive is fully rejected
before a single byte lands next to the ``active`` symlink.
"""

from __future__ import annotations

import gzip
import json
import os
import stat
import tarfile
from pathlib import Path

import pytest

from src.file_integrity import sha256_file
from src.model_release import (
    promote_release,
    read_active_release,
    rollback_release,
    validate_release,
)
from src.model_release_bundle import (
    BUNDLE_MEMBERS,
    MANIFEST_MEMBER,
    bundle_name,
    checksum_name,
    install_bundle,
    pack_release,
    read_bundle,
    read_bundle_checksum,
)
from tests.test_model_release import _inputs


@pytest.fixture()
def release_root(tmp_path: Path) -> Path:
    return tmp_path / "opt-trading-models"


@pytest.fixture()
def promoted(release_root: Path, tmp_path: Path) -> Path:
    return promote_release(release_root, "trading-2026-01", *_inputs(tmp_path / "art"))


def _members(archive: Path) -> list[tarfile.TarInfo]:
    with tarfile.open(archive, "r:gz") as tar:
        return list(tar.getmembers())


def _rewrite(archive: Path, members: list[tuple[str, bytes, int]]) -> Path:
    """Rebuild ``archive`` from explicit (name, payload, mode) members."""
    buffer = bytearray()
    with gzip.GzipFile(fileobj=_Writer(buffer), mode="wb", mtime=0) as gz, \
            tarfile.open(fileobj=gz, mode="w") as tar:
        for name, payload, mode in members:
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            info.mode = mode
            info.mtime = 0
            tar.addfile(info, _Reader(payload))
    damaged = archive.with_name(f"damaged-{archive.name}")
    damaged.write_bytes(bytes(buffer))
    return damaged


class _Writer:
    """Minimal write-only file object so gzip can write into a bytearray."""

    def __init__(self, buffer: bytearray) -> None:
        self._buffer = buffer
        self._pos = 0

    def write(self, data: bytes) -> int:
        self._buffer.extend(data)
        self._pos += len(data)
        return len(data)

    def tell(self) -> int:
        return self._pos


class _Reader:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = len(self._payload)
        chunk, self._payload = self._payload[:size], self._payload[size:]
        return chunk


# ---------------------------------------------------------------------------
# Packing
# ---------------------------------------------------------------------------


def test_pack_publishes_bundle_and_sidecar(promoted: Path, tmp_path: Path) -> None:
    out = tmp_path / "dist"
    archive = pack_release(promoted.parent.parent, "trading-2026-01", out)

    assert archive.name == "trading-model-trading-2026-01.tar.gz"
    sidecar = out / checksum_name("trading-2026-01")
    assert sidecar.read_text(encoding="ascii") == (
        f"{sha256_file(archive)}  {archive.name}\n"
    )
    names = {member.name for member in _members(archive)}
    assert names == {
        "trading-2026-01",
        *(f"trading-2026-01/{member}" for member in BUNDLE_MEMBERS),
    }


def test_bundle_is_deterministic(promoted: Path, tmp_path: Path) -> None:
    root = promoted.parent.parent
    first = pack_release(root, "trading-2026-01", tmp_path / "one")
    second = pack_release(root, "trading-2026-01", tmp_path / "two")
    assert first.read_bytes() == second.read_bytes()


def test_pack_refuses_a_tampered_release(promoted: Path, tmp_path: Path) -> None:
    (promoted / "cpu" / "catboost_model.cbm").write_bytes(b"swapped")
    with pytest.raises(ValueError, match="checksum mismatch"):
        pack_release(promoted.parent.parent, "trading-2026-01", tmp_path / "dist")
    assert not (tmp_path / "dist").exists()


def test_pack_refuses_a_missing_release(release_root: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not found"):
        pack_release(release_root, "never-promoted", tmp_path / "dist")


def test_pack_rejects_an_unsafe_release_id(release_root: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Invalid release ID"):
        pack_release(release_root, "../escape", tmp_path / "dist")


# ---------------------------------------------------------------------------
# Reading the envelope
# ---------------------------------------------------------------------------


def test_read_bundle_validates_without_writing(
    promoted: Path, tmp_path: Path
) -> None:
    archive = pack_release(promoted.parent.parent, "trading-2026-01", tmp_path / "dist")
    bundle = read_bundle(archive)
    assert bundle.release_id == "trading-2026-01"
    assert bundle.manifest["feature_contract"] == "hailo"
    assert set(bundle.members) == set(BUNDLE_MEMBERS)
    assert not (tmp_path / "installed").exists()


def test_read_bundle_checks_an_expected_checksum(
    promoted: Path, tmp_path: Path
) -> None:
    archive = pack_release(promoted.parent.parent, "trading-2026-01", tmp_path / "dist")
    with pytest.raises(ValueError, match="checksum mismatch"):
        read_bundle(archive, expected_sha256="0" * 64)


def test_sidecar_must_name_the_archive_it_sits_next_to(
    promoted: Path, tmp_path: Path
) -> None:
    archive = pack_release(promoted.parent.parent, "trading-2026-01", tmp_path / "dist")
    sidecar = tmp_path / "dist" / checksum_name("trading-2026-01")
    sidecar.write_text(f"{sha256_file(archive)}  other.tar.gz\n", encoding="ascii")
    with pytest.raises(ValueError, match="names a different archive"):
        read_bundle_checksum(archive, sidecar)


def test_sidecar_detects_a_truncated_download(promoted: Path, tmp_path: Path) -> None:
    archive = pack_release(promoted.parent.parent, "trading-2026-01", tmp_path / "dist")
    sidecar = tmp_path / "dist" / checksum_name("trading-2026-01")
    archive.write_bytes(archive.read_bytes()[:200])
    with pytest.raises(ValueError, match="checksum mismatch"):
        read_bundle_checksum(archive, sidecar)


def test_sidecar_must_be_a_sha256sum_line(promoted: Path, tmp_path: Path) -> None:
    archive = pack_release(promoted.parent.parent, "trading-2026-01", tmp_path / "dist")
    sidecar = tmp_path / "dist" / checksum_name("trading-2026-01")
    sidecar.write_text("not a checksum\n", encoding="ascii")
    with pytest.raises(ValueError, match="malformed"):
        read_bundle_checksum(archive, sidecar)


def test_bundle_rejects_unexpected_members(promoted: Path, tmp_path: Path) -> None:
    archive = pack_release(promoted.parent.parent, "trading-2026-01", tmp_path / "dist")
    members = [
        ("trading-2026-01/extra.txt", b"payload", 0o644),
        *[
            (member.name, _payload(archive, member), member.mode)
            for member in _members(archive)
            if member.isfile()
        ],
    ]
    damaged = _rewrite(archive, members)
    with pytest.raises(ValueError, match="Unexpected model bundle member"):
        read_bundle(damaged)


def _payload(archive: Path, member: tarfile.TarInfo) -> bytes:
    with tarfile.open(archive, "r:gz") as tar:
        extracted = tar.extractfile(member)
        assert extracted is not None
        return extracted.read()


def test_bundle_rejects_path_traversal(promoted: Path, tmp_path: Path) -> None:
    archive = pack_release(promoted.parent.parent, "trading-2026-01", tmp_path / "dist")
    members = [
        ("trading-2026-01/../escaped.cbm", b"payload", 0o644),
        *[
            (member.name, _payload(archive, member), member.mode)
            for member in _members(archive)
            if member.isfile()
        ],
    ]
    damaged = _rewrite(archive, members)
    with pytest.raises(ValueError, match="escapes the release directory"):
        read_bundle(damaged)


def test_bundle_rejects_a_nested_unsafe_path(promoted: Path, tmp_path: Path) -> None:
    archive = pack_release(promoted.parent.parent, "trading-2026-01", tmp_path / "dist")
    members = [
        ("trading-2026-01/cpu/./catboost_model.cbm", b"payload", 0o644),
        *[
            (member.name, _payload(archive, member), member.mode)
            for member in _members(archive)
            if member.isfile() and member.name != "trading-2026-01/cpu/catboost_model.cbm"
        ],
    ]
    damaged = _rewrite(archive, members)
    with pytest.raises(ValueError, match="unsafe path"):
        read_bundle(damaged)


def test_bundle_rejects_a_symlink_member(promoted: Path, tmp_path: Path) -> None:
    archive = pack_release(promoted.parent.parent, "trading-2026-01", tmp_path / "dist")
    with tarfile.open(archive, "r:gz") as tar:
        payload = {
            member.name: (_payload(archive, member) if member.isfile() else b"")
            for member in tar.getmembers()
        }
    buffer = bytearray()
    with gzip.GzipFile(fileobj=_Writer(buffer), mode="wb", mtime=0) as gz, \
            tarfile.open(fileobj=gz, mode="w") as tar:
        for name, data in payload.items():
            if name.endswith("model.hef"):
                info = tarfile.TarInfo(name)
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                info.mode = 0o777
                tar.addfile(info)
                continue
            info = tarfile.TarInfo(name)
            if name.endswith("/"):
                continue
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            tar.addfile(info, _Reader(data))
    damaged = archive.with_name("symlink.tar.gz")
    damaged.write_bytes(bytes(buffer))
    with pytest.raises(ValueError, match="not a regular file"):
        read_bundle(damaged)


def test_bundle_rejects_a_missing_member(promoted: Path, tmp_path: Path) -> None:
    archive = pack_release(promoted.parent.parent, "trading-2026-01", tmp_path / "dist")
    members = [
        (member.name, _payload(archive, member), member.mode)
        for member in _members(archive)
        if member.isfile() and member.name != "trading-2026-01/hailo/model.hef"
    ]
    damaged = _rewrite(archive, members)
    with pytest.raises(ValueError, match="Model bundle is missing"):
        read_bundle(damaged)


def test_bundle_rejects_a_manifest_that_is_not_a_release(
    promoted: Path, tmp_path: Path
) -> None:
    archive = pack_release(promoted.parent.parent, "trading-2026-01", tmp_path / "dist")
    members = []
    for member in _members(archive):
        if not member.isfile():
            continue
        payload = _payload(archive, member)
        if member.name == f"trading-2026-01/{MANIFEST_MEMBER}":
            payload = json.dumps({"release_id": "trading-2026-01"}).encode("utf-8")
        members.append((member.name, payload, member.mode))
    damaged = _rewrite(archive, members)
    with pytest.raises(ValueError, match="Model release manifest is missing"):
        read_bundle(damaged)


def test_bundle_rejects_a_manifest_id_that_disagrees(
    promoted: Path, tmp_path: Path
) -> None:
    archive = pack_release(promoted.parent.parent, "trading-2026-01", tmp_path / "dist")
    members = []
    for member in _members(archive):
        if not member.isfile():
            continue
        payload = _payload(archive, member)
        if member.name == f"trading-2026-01/{MANIFEST_MEMBER}":
            manifest = json.loads(payload)
            manifest["release_id"] = "other-release"
            payload = json.dumps(manifest).encode("utf-8")
        members.append((member.name, payload, member.mode))
    damaged = _rewrite(archive, members)
    with pytest.raises(ValueError, match="does not match"):
        read_bundle(damaged)


def test_bundle_rejects_an_unsafe_release_directory_name(
    promoted: Path, tmp_path: Path
) -> None:
    archive = pack_release(promoted.parent.parent, "trading-2026-01", tmp_path / "dist")
    members = [
        ("bad id/manifest.json", b"{}", 0o644),
    ]
    damaged = _rewrite(archive, members)
    with pytest.raises(ValueError, match="Invalid release ID"):
        read_bundle(damaged)


# ---------------------------------------------------------------------------
# Installing
# ---------------------------------------------------------------------------


def test_install_then_activate_matches_a_promoted_release(
    promoted: Path, tmp_path: Path
) -> None:
    root = promoted.parent.parent
    archive = pack_release(root, "trading-2026-01", tmp_path / "dist")
    target = tmp_path / "pi-deployment"

    bundle = read_bundle(archive)
    release = install_bundle(bundle, target)

    assert release == target / "releases" / "trading-2026-01"
    manifest = validate_release(release)
    assert manifest["artifacts"] == validate_release(promoted)["artifacts"]
    # Installing is not activating: the target has no active release yet.
    assert read_active_release(target) is None
    assert not (target / "active").exists()

    rollback_release(target, "trading-2026-01")
    active = read_active_release(target)
    assert active is not None
    assert active.artifacts_verified
    assert active.training_data_sha256 == manifest["training_data_sha256"]


def test_install_refuses_an_existing_release_id(
    promoted: Path, tmp_path: Path
) -> None:
    root = promoted.parent.parent
    archive = pack_release(root, "trading-2026-01", tmp_path / "dist")
    target = tmp_path / "pi-deployment"
    bundle = read_bundle(archive)
    install_bundle(bundle, target)
    with pytest.raises(FileExistsError, match="already exists"):
        install_bundle(bundle, target)


def test_install_leaves_nothing_behind_when_validation_fails(
    promoted: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = promoted.parent.parent
    archive = pack_release(root, "trading-2026-01", tmp_path / "dist")
    bundle = read_bundle(archive)
    target = tmp_path / "pi-deployment"

    import src.model_release_bundle as bundle_module

    def broken_validate(_release: Path) -> dict[str, object]:
        raise ValueError("artifact checksum mismatch")

    monkeypatch.setattr(bundle_module, "validate_release", broken_validate)
    with pytest.raises(ValueError, match="checksum mismatch"):
        install_bundle(bundle, target)

    releases = target / "releases"
    assert list(releases.iterdir()) == []
    assert not (target / "active").exists()


def test_install_never_moves_an_existing_active_release(
    promoted: Path, tmp_path: Path
) -> None:
    root = promoted.parent.parent
    target = tmp_path / "pi-deployment"
    pack_release(root, "trading-2026-01", tmp_path / "dist")
    first = read_bundle(tmp_path / "dist" / bundle_name("trading-2026-01"))
    install_bundle(first, target)
    rollback_release(target, "trading-2026-01")
    assert os.readlink(target / "active") == os.path.join("releases", "trading-2026-01")

    second_root = tmp_path / "other-worker"
    promote_release(second_root, "trading-2026-02", *_inputs(tmp_path / "art2"))
    pack_release(second_root, "trading-2026-02", tmp_path / "dist")
    second = read_bundle(tmp_path / "dist" / bundle_name("trading-2026-02"))
    install_bundle(second, target)
    assert os.readlink(target / "active") == os.path.join("releases", "trading-2026-01")


def test_installed_release_keeps_the_manifest_bytes(
    promoted: Path, tmp_path: Path
) -> None:
    root = promoted.parent.parent
    archive = pack_release(root, "trading-2026-01", tmp_path / "dist")
    release = install_bundle(read_bundle(archive), tmp_path / "pi")
    with tarfile.open(archive, "r:gz") as tar:
        extracted = tar.extractfile(f"trading-2026-01/{MANIFEST_MEMBER}")
        assert extracted is not None
        packed = extracted.read()
    assert (release / MANIFEST_MEMBER).read_bytes() == packed
    assert stat.S_IMODE((release / "cpu" / "catboost_model.cbm").stat().st_mode) == 0o644
