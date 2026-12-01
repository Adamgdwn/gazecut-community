from __future__ import annotations

import subprocess
import sys

import pytest

pytestmark = [
    pytest.mark.skipif(sys.platform != "darwin", reason="macOS foundation contract"),
    pytest.mark.integration,
]


def test_application_modules_import_on_macos() -> None:
    for module_name in (
        "gazecut.capture_optimization",
        "gazecut.desktop",
        "gazecut.media.macos_media",
        "gazecut.macos_physical_spike",
    ):
        completed = subprocess.run(
            [sys.executable, "-c", f"import {module_name}"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert completed.returncode == 0, completed.stderr


def test_synthetic_desktop_smoke_is_isolated_and_leaves_no_ffmpeg_helper(monkeypatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    before_ffmpeg = _ffmpeg_process_ids()

    completed = subprocess.run(
        [sys.executable, "-m", "gazecut", "--smoke-test"],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    assert not (_ffmpeg_process_ids() - before_ffmpeg)


def _ffmpeg_process_ids() -> set[int]:
    completed = subprocess.run(
        ["pgrep", "-x", "ffmpeg"],
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    if completed.returncode not in {0, 1}:
        raise RuntimeError("Could not inspect FFmpeg process cleanup on macOS.")
    return {int(value) for value in completed.stdout.split()}
