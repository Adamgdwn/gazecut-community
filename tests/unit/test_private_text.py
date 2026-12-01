from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys

import pytest

from gazecut import application_directories as storage
from gazecut.settings import ApplicationSettings, _atomic_write_json, load_settings


@pytest.mark.parametrize("existing", [False, True])
def test_unicode_text_is_complete_and_private_without_changing_parent(tmp_path, existing):
    path = tmp_path / "Séance 東京 🎬.txt"
    if existing:
        path.write_bytes(b"Earlier text")
        path.chmod(0o666)
    parent_mode = stat.S_IMODE(tmp_path.stat().st_mode)
    old_umask = os.umask(0)
    try:
        storage.write_private_application_text(path, "Café 東京 🎬\nSecond line\n")
    finally:
        os.umask(old_umask)
    assert path.read_bytes() == "Café 東京 🎬\nSecond line\n".encode()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(tmp_path.stat().st_mode) == parent_mode
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize(
    "stage", ["create", "protect", "write", "flush", "sync", "replace", "interrupt"]
)
def test_failed_write_never_promotes_partial_text(monkeypatch, tmp_path, existing, stage):
    path = tmp_path / "reviewed.txt"
    previous = b"Earlier reviewed text\n"
    if existing:
        path.write_bytes(previous)

    def fail(*args, **kwargs):
        if stage == "interrupt":
            raise KeyboardInterrupt
        raise OSError(errno.ENOSPC, "synthetic disk failure")

    if stage in ("write", "flush", "interrupt"):
        original = storage.tempfile.NamedTemporaryFile

        def interrupted_stream(**kwargs):
            stream = original(**kwargs)
            write = stream.write

            def partial_write(text):
                write(text[:4])
                stream.flush()
                fail()

            if stage == "flush":
                stream.flush = fail
            else:
                stream.write = partial_write
            return stream

        monkeypatch.setattr(storage.tempfile, "NamedTemporaryFile", interrupted_stream)
    elif stage == "create":
        monkeypatch.setattr(storage.tempfile, "NamedTemporaryFile", fail)
    elif stage == "protect":
        monkeypatch.setattr(storage, "protect_private_application_file", fail)
    else:
        monkeypatch.setattr(storage.os, "fsync" if stage == "sync" else "replace", fail)

    with pytest.raises(KeyboardInterrupt if stage == "interrupt" else OSError):
        storage.write_private_application_text(path, "Replacement private text\n")
    if existing:
        assert path.read_bytes() == previous
    else:
        assert not path.exists()
    assert set(tmp_path.iterdir()) == ({path} if existing else set())


def test_missing_sidecar_parent_is_not_created(tmp_path):
    path = tmp_path / "missing" / "text.txt"
    with pytest.raises(FileNotFoundError):
        storage.write_private_application_text(path, "text")
    assert not path.parent.exists()


@pytest.mark.skipif(os.name != "posix", reason="Native Windows access belongs to N1b")
def test_denied_parent_preserves_old_file_and_permissions(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root bypasses ordinary directory permission checks")
    path = tmp_path / "text.txt"
    path.write_bytes(b"Earlier text")
    tmp_path.chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            storage.write_private_application_text(path, "New text")
        assert path.read_bytes() == b"Earlier text"
        assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o500
        assert list(tmp_path.iterdir()) == [path]
    finally:
        tmp_path.chmod(0o700)


@pytest.mark.skipif(os.name != "posix", reason="POSIX link behavior; Windows native gate retained")
@pytest.mark.parametrize("link_kind", ["symlink", "hardlink"])
def test_replacement_leaves_link_target_intact(tmp_path, link_kind):
    target = tmp_path / "original.txt"
    target.write_bytes(b"Original bytes")
    path = tmp_path / "sidecar.txt"
    if link_kind == "symlink":
        path.symlink_to(target)
    else:
        path.hardlink_to(target)
    storage.write_private_application_text(path, "New text")
    assert target.read_bytes() == b"Original bytes"
    assert path.read_text() == "New text"
    assert not path.is_symlink()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_hard_process_stop_leaves_only_unpromoted_temporary_text(tmp_path):
    path = tmp_path / "reviewed.txt"
    path.write_bytes(b"Earlier reviewed text")
    script = """
import os
import sys
from pathlib import Path
from gazecut import application_directories as storage
original = storage.tempfile.NamedTemporaryFile
def interrupted_stream(**kwargs):
    stream = original(**kwargs)
    write = stream.write
    def partial_write(text):
        write(text[:4])
        stream.flush()
        os._exit(73)
    stream.write = partial_write
    return stream
storage.tempfile.NamedTemporaryFile = interrupted_stream
storage.write_private_application_text(Path(sys.argv[1]), "New private text")
"""
    completed = subprocess.run(
        [sys.executable, "-c", script, str(path)], capture_output=True, timeout=5, check=False
    )
    assert completed.returncode == 73
    assert not completed.stdout and not completed.stderr
    assert path.read_bytes() == b"Earlier reviewed text"
    leftovers = list(tmp_path.glob(".gazecut-*.tmp"))
    assert len(leftovers) == 1
    assert leftovers[0].read_bytes() == b"New "
    if os.name == "posix":
        assert stat.S_IMODE(leftovers[0].stat().st_mode) == 0o600
    storage.write_private_application_text(path, "Complete retry")
    assert path.read_text() == "Complete retry"
    assert leftovers[0].read_bytes() == b"New "  # No unsafe sweep of another writer's files.


def test_settings_share_writer_and_keep_previous_settings_on_sync_failure(monkeypatch, tmp_path):
    path = tmp_path / "config" / "settings.json"
    _atomic_write_json(path, {"schema_version": 4, "llm_preset": "none"})
    assert load_settings(path).settings == ApplicationSettings(llm_preset="none")
    old = path.read_bytes()

    def denied(*args):
        raise OSError(errno.ENOSPC, "synthetic disk failure")

    monkeypatch.setattr(storage.os, "fsync", denied)
    with pytest.raises(OSError):
        _atomic_write_json(path, {"schema_version": 4, "llm_preset": "ollama"})
    assert path.read_bytes() == old
    assert list(path.parent.iterdir()) == [path]
