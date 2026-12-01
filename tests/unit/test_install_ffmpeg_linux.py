from __future__ import annotations

import hashlib
import io
import runpy
import subprocess
import tarfile
from pathlib import Path

import pytest

INSTALLER = runpy.run_path(
    str(Path(__file__).resolve().parents[2] / "scripts/install-ffmpeg-linux.py")
)


def _bundle(tmp_path, monkeypatch, *, symlink=False):
    archive = tmp_path / "pinned.tar.xz"
    executables = {name: f"fixture {name}".encode() for name in ("ffmpeg", "ffprobe")}
    with tarfile.open(archive, "w:xz") as bundle:
        for name, content in executables.items():
            member = tarfile.TarInfo(f"pinned/bin/{name}")
            if symlink and name == "ffmpeg":
                member.type = tarfile.SYMTYPE
                member.linkname = "/outside/ffmpeg"
                bundle.addfile(member)
            else:
                member.size = len(content)
                bundle.addfile(member, io.BytesIO(content))
    manifest = {
        "archive_name": archive.name,
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "source_revision": "fixture-version",
        "executable_sha256": {
            name: hashlib.sha256(content).hexdigest() for name, content in executables.items()
        },
    }
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "ffmpeg fixture-version\n", ""),
    )
    return archive, manifest, executables


def test_installer_verifies_pair_and_can_be_repeated(tmp_path, monkeypatch):
    archive, manifest, executables = _bundle(tmp_path, monkeypatch)
    destination = tmp_path / "bin"
    INSTALLER["install"](archive, destination, manifest)
    INSTALLER["install"](archive, destination, manifest)
    assert {path.name: path.read_bytes() for path in destination.iterdir()} == executables


def test_installer_rejects_tampered_archive_before_running_or_writing(tmp_path, monkeypatch):
    archive, manifest, _ = _bundle(tmp_path, monkeypatch)
    archive.write_bytes(b"tampered")

    def must_not_run(*args, **kwargs):
        pytest.fail("Unverified executables must never run")

    monkeypatch.setattr(subprocess, "run", must_not_run)
    destination = tmp_path / "bin"
    with pytest.raises(ValueError, match="archive checksum"):
        INSTALLER["install"](archive, destination, manifest)
    assert not destination.exists()


def test_installer_preserves_existing_partial_pair(tmp_path, monkeypatch):
    archive, manifest, _ = _bundle(tmp_path, monkeypatch)
    destination = tmp_path / "bin"
    destination.mkdir()
    (destination / "ffmpeg").write_bytes(b"owner tool")
    with pytest.raises(ValueError, match="already contains"):
        INSTALLER["install"](archive, destination, manifest)
    assert (destination / "ffmpeg").read_bytes() == b"owner tool"
    assert not (destination / "ffprobe").exists()


def test_installer_rejects_archive_symlinks(tmp_path, monkeypatch):
    archive, manifest, _ = _bundle(tmp_path, monkeypatch, symlink=True)
    destination = tmp_path / "bin"
    with pytest.raises(ValueError, match="regular file"):
        INSTALLER["install"](archive, destination, manifest)
    assert not destination.exists()
