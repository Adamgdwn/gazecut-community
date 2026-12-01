from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest
from owner_only_modes import (
    assert_owner_only_directory_on_posix,
    assert_owner_only_file_on_posix,
)

from gazecut.application_directories import (
    ensure_private_application_directory,
    prepare_private_application_file,
    protect_private_application_file,
    resolve_application_directories,
)
from gazecut.application_log import close_application_logging, configure_application_logging
from gazecut.calibration_profiles import default_calibration_profile_store_path
from gazecut.capture_optimization import default_optimization_path
from gazecut.session import default_session_root
from gazecut.settings import default_settings_path, load_settings


def test_relative_xdg_roots_are_ignored(tmp_path: Path) -> None:
    home = tmp_path / "home"

    directories = resolve_application_directories(
        environment={
            "XDG_CONFIG_HOME": "relative/config",
            "XDG_STATE_HOME": "relative/state",
            "XDG_CACHE_HOME": "relative/cache",
        },
        home=home,
        platform_name="linux",
    )

    assert directories.config == home / ".config" / "gazecut"
    assert directories.state == home / ".local" / "state" / "gazecut"
    assert directories.cache == home / ".cache" / "gazecut"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux permission contract")
def test_linux_application_data_permissions_are_repaired_owner_only(tmp_path: Path) -> None:
    directory = tmp_path / "state" / "gazecut"
    directory.mkdir(parents=True, mode=0o775)
    directory.chmod(0o775)
    local_file = directory / "local.json"
    local_file.write_text("{}", encoding="utf-8")
    local_file.chmod(0o664)

    ensure_private_application_directory(directory, platform_name="linux")
    protect_private_application_file(local_file, platform_name="linux")

    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(local_file.stat().st_mode) == 0o600


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux permission contract")
def test_linux_private_file_is_created_owner_only_under_permissive_umask(tmp_path: Path) -> None:
    local_file = tmp_path / "source_grid.mkv"

    prepare_private_application_file(local_file, platform_name="linux")

    assert local_file.is_file()
    assert stat.S_IMODE(local_file.stat().st_mode) == 0o600


def test_xdg_user_videos_directory_is_read_without_shell_evaluation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config_home = tmp_path / "config"
    config_home.mkdir()
    (config_home / "user-dirs.dirs").write_text(
        'XDG_VIDEOS_DIR="$HOME/Media/Videos"\n',
        encoding="utf-8",
    )

    directories = resolve_application_directories(
        environment={"XDG_CONFIG_HOME": str(config_home)},
        home=home,
        platform_name="linux",
    )

    assert directories.recordings == home / "Media" / "Videos" / "GazeCut"


def test_windows_application_directories_preserve_existing_roots(tmp_path: Path) -> None:
    home = tmp_path / "home"
    roaming = tmp_path / "roaming"
    local = tmp_path / "local"

    directories = resolve_application_directories(
        environment={"APPDATA": str(roaming), "LOCALAPPDATA": str(local)},
        home=home,
        platform_name="win32",
    )

    assert directories.config == roaming / "GazeCut"
    assert directories.state == roaming / "GazeCut"
    assert directories.cache == local / "GazeCut" / "cache"
    assert directories.logs == local / "GazeCut" / "logs"
    assert directories.recordings == home / "Videos" / "GazeCut"


def test_macos_application_directories_follow_native_library_and_movies_roots(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"

    directories = resolve_application_directories(
        environment={},
        home=home,
        platform_name="darwin",
    )

    application_support = home / "Library" / "Application Support" / "GazeCut"
    assert directories.config == application_support
    assert directories.state == application_support
    assert directories.cache == home / "Library" / "Caches" / "GazeCut"
    assert directories.logs == home / "Library" / "Logs" / "GazeCut"
    assert directories.recordings == home / "Movies" / "GazeCut"


def test_macos_recordings_override_and_private_modes_are_owner_only(tmp_path: Path) -> None:
    home = tmp_path / "home"
    videos = tmp_path / "chosen"
    directory = tmp_path / "application-support"
    directory.mkdir(mode=0o775)
    directory.chmod(0o775)
    local_file = directory / "settings.json"
    local_file.write_text("{}", encoding="utf-8")
    local_file.chmod(0o664)

    directories = resolve_application_directories(
        environment={},
        home=home,
        videos_root=videos,
        platform_name="darwin",
    )
    ensure_private_application_directory(directory, platform_name="darwin")
    protect_private_application_file(local_file, platform_name="darwin")

    assert directories.recordings == videos / "GazeCut"
    assert_owner_only_directory_on_posix(directory)
    assert_owner_only_file_on_posix(local_file)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux XDG default contract")
def test_linux_defaults_route_every_local_store_through_xdg(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_home = tmp_path / "config"
    state_home = tmp_path / "state"
    cache_home = tmp_path / "cache"
    videos_home = tmp_path / "videos"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    monkeypatch.setenv("XDG_VIDEOS_DIR", str(videos_home))

    try:
        log_path = configure_application_logging()
        assert default_settings_path() == config_home / "gazecut" / "settings.json"
        assert default_calibration_profile_store_path() == (
            config_home / "gazecut" / "calibration-profiles.json"
        )
        assert default_optimization_path() == (state_home / "gazecut" / "capture-optimization.json")
        assert log_path == (state_home / "gazecut" / "logs" / "gazecut.log").resolve()
        assert stat.S_IMODE((state_home / "gazecut").stat().st_mode) == 0o700
        assert stat.S_IMODE(log_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
        assert default_session_root() == videos_home / "GazeCut"
        assert not (cache_home / "gazecut").exists()
    finally:
        close_application_logging()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux XDG default contract")
def test_corrupt_default_settings_are_quarantined_inside_xdg(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_home = tmp_path / "config"
    settings_path = config_home / "gazecut" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text("{not-json", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))

    result = load_settings()

    assert result.settings.recent_output_roots == ()
    assert result.quarantined_path is not None
    assert result.quarantined_path.parent == settings_path.parent
    assert result.quarantined_path.name.startswith("settings.json.corrupt.")
    assert result.quarantined_path.is_file()
    assert not settings_path.exists()
