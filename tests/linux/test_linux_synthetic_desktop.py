from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_MALFORMED_SETTINGS = "{not-json"

pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="Linux desktop contract"),
    pytest.mark.integration,
]


def test_synthetic_desktop_smoke_is_isolated_and_leaves_no_ffmpeg_helper(
    tmp_path: Path, monkeypatch
) -> None:
    config_home = tmp_path / "config"
    state_home = tmp_path / "state"
    cache_home = tmp_path / "cache"
    videos_home = tmp_path / "videos"
    for directory in (config_home, state_home, cache_home, videos_home):
        directory.mkdir()
    settings_path = config_home / "gazecut" / "settings.json"
    settings_path.parent.mkdir()
    settings_path.write_text(_MALFORMED_SETTINGS, encoding="utf-8")

    for key, value in {
        "XDG_CONFIG_HOME": str(config_home),
        "XDG_STATE_HOME": str(state_home),
        "XDG_CACHE_HOME": str(cache_home),
        "XDG_VIDEOS_DIR": str(videos_home),
        "QT_QPA_PLATFORM": "offscreen",
    }.items():
        monkeypatch.setenv(key, value)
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
    log_path = state_home / "gazecut" / "logs" / "gazecut.log"
    assert not log_path.exists()
    quarantined = tuple(settings_path.parent.glob("settings.json.corrupt.*"))
    assert not quarantined
    assert settings_path.read_text(encoding="utf-8") == _MALFORMED_SETTINGS
    assert not (videos_home / "GazeCut").exists()


def _ffmpeg_process_ids() -> set[int]:
    process_ids: set[int] = set()
    for comm_path in Path("/proc").glob("[0-9]*/comm"):
        try:
            process_name = comm_path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if process_name == "ffmpeg":
            process_ids.add(int(comm_path.parent.name))
    return process_ids
