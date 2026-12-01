from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux foundation contract")


@pytest.mark.parametrize(
    "module_name",
    [
        "gazecut.capture_optimization",
        "gazecut.desktop",
    ],
)
def test_application_modules_import_without_windows_runtime(module_name: str) -> None:
    completed = subprocess.run(
        [sys.executable, "-c", f"import {module_name}"],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert completed.returncode == 0, completed.stderr


def test_application_directories_follow_explicit_xdg_roots(tmp_path: Path) -> None:
    from gazecut.application_directories import resolve_application_directories

    home = tmp_path / "home"
    videos = tmp_path / "videos"
    environment = {
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
    }

    directories = resolve_application_directories(
        environment=environment,
        home=home,
        videos_root=videos,
    )

    assert directories.config == tmp_path / "config" / "gazecut"
    assert directories.state == tmp_path / "state" / "gazecut"
    assert directories.cache == tmp_path / "cache" / "gazecut"
    assert directories.recordings == videos / "GazeCut"


def test_application_directories_use_xdg_fallbacks(tmp_path: Path) -> None:
    from gazecut.application_directories import resolve_application_directories

    home = tmp_path / "home"
    directories = resolve_application_directories(environment={}, home=home)

    assert directories.config == home / ".config" / "gazecut"
    assert directories.state == home / ".local" / "state" / "gazecut"
    assert directories.cache == home / ".cache" / "gazecut"
    assert directories.recordings == home / "Videos" / "GazeCut"
