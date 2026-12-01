from __future__ import annotations

import os
import re
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

_LINUX_APPLICATION_DIRECTORY = "gazecut"
_WINDOWS_APPLICATION_DIRECTORY = "GazeCut"
_MACOS_APPLICATION_SUPPORT = "Library/Application Support"
_MACOS_CACHE = "Library/Caches"
_MACOS_LOGS = "Library/Logs"
_USER_DIRECTORY_LINE = re.compile(r'^XDG_VIDEOS_DIR=(?P<quote>["\']?)(?P<value>.*)(?P=quote)$')
_PRIVATE_DIRECTORY_MODE = 0o700
_PRIVATE_FILE_MODE = 0o600
_demonstration_directories: ApplicationDirectories | None = None


@dataclass(frozen=True)
class ApplicationDirectories:
    """Platform-owned roots for GazeCut's local data and recordings."""

    config: Path
    state: Path
    cache: Path
    recordings: Path
    logs: Path

    @property
    def settings(self) -> Path:
        return self.config / "settings.json"

    @property
    def calibration_profiles(self) -> Path:
        return self.config / "calibration-profiles.json"

    @property
    def capture_optimization(self) -> Path:
        return self.state / "capture-optimization.json"


def resolve_application_directories(
    *,
    environment: Mapping[str, str] | None = None,
    home: Path | None = None,
    videos_root: Path | None = None,
    platform_name: str | None = None,
) -> ApplicationDirectories:
    """Resolve paths from injected inputs without creating directories."""
    if _demonstration_directories is not None:
        return _demonstration_directories
    environment = os.environ if environment is None else environment
    home = Path.home() if home is None else home
    home = _require_absolute(home.expanduser(), "home")
    platform_name = sys.platform if platform_name is None else platform_name

    if platform_name.startswith("win"):
        return _windows_directories(environment, home, videos_root)
    if platform_name.startswith("linux"):
        return _linux_directories(environment, home, videos_root)
    if platform_name == "darwin":
        return _macos_directories(home, videos_root)
    raise RuntimeError(f"GazeCut does not support application directories on {platform_name}.")


@contextmanager
def temporary_demonstration_directories() -> Iterator[ApplicationDirectories]:
    """Isolate one dedicated demo process, including macOS paths, without changing HOME.

    Enter before constructing any desktop services. Never use this context inside
    a recording process: the desktop launcher starts demonstrations separately.
    """
    global _demonstration_directories
    if _demonstration_directories is not None:
        raise RuntimeError("A demonstration is already active in this process.")
    # A Windows media player can still hold a sample MP4 open at demo shutdown.
    # Do not crash or touch the player's process when that delays file cleanup.
    with tempfile.TemporaryDirectory(
        prefix="gazecut-demo-", ignore_cleanup_errors=True
    ) as temporary:
        root = Path(temporary)
        directories = ApplicationDirectories(
            config=root / "config",
            state=root / "state",
            cache=root / "cache",
            recordings=root / "recordings",
            logs=root / "logs",
        )
        _demonstration_directories = directories
        try:
            for path in (
                directories.config,
                directories.state,
                directories.cache,
                directories.recordings,
                directories.logs,
            ):
                ensure_private_application_directory(path)
            yield directories
        finally:
            _demonstration_directories = None


def require_demonstration_directories() -> ApplicationDirectories:
    """Reject construction of demo services outside their disposable storage context."""
    if _demonstration_directories is None:
        raise RuntimeError("Start the demonstration in its own isolated process.")
    return _demonstration_directories


def ensure_private_application_directory(
    path: Path,
    *,
    platform_name: str | None = None,
) -> None:
    """Create a GazeCut data directory and keep Unix access owner-only."""
    path.mkdir(mode=_PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
    selected_platform = sys.platform if platform_name is None else platform_name
    if _uses_posix_privacy_modes(selected_platform):
        path.chmod(_PRIVATE_DIRECTORY_MODE)


def protect_private_application_file(
    path: Path,
    *,
    platform_name: str | None = None,
) -> None:
    """Keep an existing GazeCut metadata or log file owner-only on Unix."""
    selected_platform = sys.platform if platform_name is None else platform_name
    if _uses_posix_privacy_modes(selected_platform):
        path.chmod(_PRIVATE_FILE_MODE)


def prepare_private_application_file(
    path: Path,
    *,
    platform_name: str | None = None,
) -> None:
    """Create or repair a GazeCut-owned file before a writer opens it."""
    descriptor = os.open(path, os.O_CREAT | os.O_WRONLY, _PRIVATE_FILE_MODE)
    os.close(descriptor)
    protect_private_application_file(path, platform_name=platform_name)


def write_private_application_text(path: Path, contents: str) -> None:
    """Replace complete UTF-8 text without changing the existing parent directory.

    Unix temporary/result files are owner-only; Windows inherits the parent's
    access rules. Callers own folder privacy and safe presentation of OSError.
    A hard process stop can leave a temporary file, never a partial destination.
    """
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix=".gazecut-",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            protect_private_application_file(temporary)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _linux_directories(
    environment: Mapping[str, str],
    home: Path,
    videos_root: Path | None,
) -> ApplicationDirectories:
    config_home = _xdg_root(environment, "XDG_CONFIG_HOME", home / ".config")
    state_home = _xdg_root(environment, "XDG_STATE_HOME", home / ".local" / "state")
    cache_home = _xdg_root(environment, "XDG_CACHE_HOME", home / ".cache")
    recordings_root = _linux_videos_root(
        environment,
        home=home,
        config_home=config_home,
        videos_root=videos_root,
    )
    state = state_home / _LINUX_APPLICATION_DIRECTORY
    return ApplicationDirectories(
        config=config_home / _LINUX_APPLICATION_DIRECTORY,
        state=state,
        cache=cache_home / _LINUX_APPLICATION_DIRECTORY,
        recordings=recordings_root / _WINDOWS_APPLICATION_DIRECTORY,
        logs=state / "logs",
    )


def _windows_directories(
    environment: Mapping[str, str],
    home: Path,
    videos_root: Path | None,
) -> ApplicationDirectories:
    roaming_home = _absolute_environment_path(environment, "APPDATA")
    if roaming_home is None:
        roaming_home = home / "AppData" / "Roaming"
    local_home = _absolute_environment_path(environment, "LOCALAPPDATA")
    if local_home is None:
        local_home = home / "AppData" / "Local"
    recordings_root = (
        _require_absolute(videos_root.expanduser(), "videos_root")
        if videos_root is not None
        else home / "Videos"
    )
    roaming = roaming_home / _WINDOWS_APPLICATION_DIRECTORY
    local = local_home / _WINDOWS_APPLICATION_DIRECTORY
    return ApplicationDirectories(
        config=roaming,
        state=roaming,
        cache=local / "cache",
        recordings=recordings_root / _WINDOWS_APPLICATION_DIRECTORY,
        logs=local / "logs",
    )


def _macos_directories(home: Path, videos_root: Path | None) -> ApplicationDirectories:
    application_support = home / _MACOS_APPLICATION_SUPPORT / _WINDOWS_APPLICATION_DIRECTORY
    recordings_root = (
        _require_absolute(videos_root.expanduser(), "videos_root")
        if videos_root is not None
        else home / "Movies"
    )
    return ApplicationDirectories(
        config=application_support,
        state=application_support,
        cache=home / _MACOS_CACHE / _WINDOWS_APPLICATION_DIRECTORY,
        recordings=recordings_root / _WINDOWS_APPLICATION_DIRECTORY,
        logs=home / _MACOS_LOGS / _WINDOWS_APPLICATION_DIRECTORY,
    )


def _xdg_root(environment: Mapping[str, str], variable: str, fallback: Path) -> Path:
    return _absolute_environment_path(environment, variable) or fallback


def _absolute_environment_path(
    environment: Mapping[str, str],
    variable: str,
) -> Path | None:
    raw_value = environment.get(variable)
    if not raw_value:
        return None
    candidate = Path(raw_value)
    return candidate if candidate.is_absolute() else None


def _linux_videos_root(
    environment: Mapping[str, str],
    *,
    home: Path,
    config_home: Path,
    videos_root: Path | None,
) -> Path:
    if videos_root is not None:
        return _require_absolute(videos_root.expanduser(), "videos_root")
    configured = _absolute_environment_path(environment, "XDG_VIDEOS_DIR")
    if configured is not None:
        return configured
    user_directory = _read_xdg_videos_directory(config_home / "user-dirs.dirs", home)
    return user_directory or home / "Videos"


def _read_xdg_videos_directory(path: Path, home: Path) -> Path | None:
    try:
        contents = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if len(contents) > 64 * 1024:
        return None
    for raw_line in contents.splitlines():
        line = raw_line.strip()
        match = _USER_DIRECTORY_LINE.fullmatch(line)
        if match is None:
            continue
        value = match.group("value")
        value = value.replace("${HOME}", str(home)).replace("$HOME", str(home))
        if "$" in value or "`" in value:
            return None
        candidate = Path(value)
        return candidate if candidate.is_absolute() else None
    return None


def _require_absolute(path: Path, label: str) -> Path:
    if not path.is_absolute():
        raise ValueError(f"Application directory {label} must be absolute.")
    return path


def _uses_posix_privacy_modes(platform_name: str) -> bool:
    return platform_name.startswith("linux") or platform_name == "darwin"
