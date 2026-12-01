from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

DESKTOP_ID = "io.github.adamgdwn.gazecut"
DESKTOP_ENTRY_FILENAME = f"{DESKTOP_ID}.desktop"
DESKTOP_SHORTCUT_FILENAME = "GazeCut.desktop"
MANAGED_MARKER = "X-GazeCut-Managed=true"
_MAX_DESKTOP_ENTRY_BYTES = 64 * 1024
_TOOL_TIMEOUT_SECONDS = 10.0
_APPLICATION_ENTRY_MODE = 0o644
_DESKTOP_SHORTCUT_MODE = 0o755


class LinuxLauncherError(RuntimeError):
    """Raised when the editable Linux launcher cannot be changed safely."""


@dataclass(frozen=True, slots=True)
class EditableLauncherPaths:
    repository: Path
    python: Path
    icon: Path
    template: Path


def editable_launcher_paths(repository_root: Path) -> EditableLauncherPaths:
    repository = repository_root.resolve()
    return EditableLauncherPaths(
        repository=repository,
        python=repository / ".venv" / "bin" / "python",
        icon=repository / "src" / "gazecut" / "resources" / "gazecut-icon.png",
        template=(repository / "packaging" / "linux" / "io.github.adamgdwn.gazecut.desktop.in"),
    )


def resolve_user_data_home(
    *,
    environment: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    environment = os.environ if environment is None else environment
    configured = environment.get("XDG_DATA_HOME", "")
    if configured:
        data_home = Path(configured)
        if not data_home.is_absolute():
            raise LinuxLauncherError("XDG_DATA_HOME must be an absolute path.")
        return data_home

    home = Path.home() if home is None else home
    if not home.is_absolute():
        raise LinuxLauncherError("The user home directory must be an absolute path.")
    return home / ".local" / "share"


def desktop_entry_path(
    *,
    environment: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    return (
        resolve_user_data_home(environment=environment, home=home)
        / "applications"
        / DESKTOP_ENTRY_FILENAME
    )


def desktop_shortcut_path(
    *,
    environment: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    environment = os.environ if environment is None else environment
    home = Path.home() if home is None else home
    if not home.is_absolute():
        raise LinuxLauncherError("The user home directory must be an absolute path.")

    command_environment = os.environ.copy()
    command_environment.update(environment)
    command_environment["HOME"] = str(home)
    completed = _run_tool(
        [str(_require_tool("xdg-user-dir")), "DESKTOP"],
        environment=command_environment,
    )
    output_lines = completed.stdout.splitlines()
    if len(output_lines) != 1 or not output_lines[0].strip():
        raise LinuxLauncherError("xdg-user-dir returned an invalid Desktop directory.")
    desktop_directory = Path(output_lines[0].strip())
    if not desktop_directory.is_absolute():
        raise LinuxLauncherError("The Desktop directory must be an absolute path.")
    if desktop_directory == home:
        raise LinuxLauncherError(
            "The Desktop directory is disabled; refusing to place a launcher in the home root."
        )
    return desktop_directory / DESKTOP_SHORTCUT_FILENAME


def render_editable_desktop_entry(paths: EditableLauncherPaths) -> str:
    _validate_checkout(paths)
    template = _read_bounded_text(paths.template)
    replacements = {
        "@EXEC@": f"{_quote_exec_argument(paths.python)} -m gazecut",
        "@TRY_EXEC@": _escape_string_value(paths.python),
        "@WORKING_DIRECTORY@": _escape_string_value(paths.repository),
        "@ICON@": _escape_string_value(paths.icon),
        "@INSTALL_ID@": "",
    }
    for placeholder, replacement in replacements.items():
        if template.count(placeholder) != 1:
            raise LinuxLauncherError(
                f"Launcher template must contain exactly one {placeholder} placeholder."
            )
        template = template.replace(placeholder, replacement)
    if not template.endswith("\n"):
        template += "\n"
    return template


def install_editable_launcher(
    repository_root: Path,
    *,
    environment: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    paths = editable_launcher_paths(repository_root)
    rendered = render_editable_desktop_entry(paths)
    application_target = desktop_entry_path(environment=environment, home=home)
    shortcut_target = desktop_shortcut_path(environment=environment, home=home)
    targets = (
        (application_target, _APPLICATION_ENTRY_MODE),
        (shortcut_target, _DESKTOP_SHORTCUT_MODE),
    )
    existing_entries = {target: _read_existing_entry(target) for target, _mode in targets}
    for target, _mode in targets:
        existing = existing_entries[target]
        if existing is not None and not _is_managed_entry(existing):
            raise LinuxLauncherError(f"Refusing to replace an unmanaged desktop entry: {target}")

    _require_tool("desktop-file-validate")
    _require_tool("update-desktop-database")
    _require_tool("xdg-user-dir")
    already_current = all(
        existing_entries[target] == rendered and target.stat().st_mode & 0o777 == mode
        for target, mode in targets
    )
    for target, mode in targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        if existing_entries[target] != rendered:
            temporary_path = _write_temporary_entry(target.parent, rendered, mode=mode)
            try:
                _validate_desktop_entry(temporary_path)
                os.replace(temporary_path, target)
            finally:
                temporary_path.unlink(missing_ok=True)
        target.chmod(mode)
        _validate_desktop_entry(target)
    _mark_desktop_shortcut_trusted(shortcut_target)
    _refresh_desktop_database(application_target.parent)
    if already_current:
        print(
            "GazeCut desktop launchers are already current: "
            f"{application_target} and {shortcut_target}"
        )
    else:
        print(f"GazeCut desktop launchers installed: {application_target} and {shortcut_target}")
    return application_target


def uninstall_editable_launcher(
    *,
    environment: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    application_target = desktop_entry_path(environment=environment, home=home)
    shortcut_target = desktop_shortcut_path(environment=environment, home=home)
    targets = (application_target, shortcut_target)
    existing_entries = {target: _read_existing_entry(target) for target in targets}
    for target, existing in existing_entries.items():
        if existing is not None and not _is_managed_entry(existing):
            raise LinuxLauncherError(f"Refusing to remove an unmanaged desktop entry: {target}")

    _require_tool("update-desktop-database")
    if not any(existing is not None for existing in existing_entries.values()):
        print(
            "GazeCut desktop launchers are not installed: "
            f"{application_target} and {shortcut_target}"
        )
        return application_target
    for target, existing in existing_entries.items():
        if existing is not None:
            target.unlink()
    _refresh_desktop_database(application_target.parent)
    print(f"GazeCut desktop launchers uninstalled: {application_target} and {shortcut_target}")
    return application_target


def check_editable_launcher(
    repository_root: Path,
    *,
    environment: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    application_target = desktop_entry_path(environment=environment, home=home)
    shortcut_target = desktop_shortcut_path(environment=environment, home=home)
    targets = (
        (application_target, _APPLICATION_ENTRY_MODE),
        (shortcut_target, _DESKTOP_SHORTCUT_MODE),
    )
    expected = render_editable_desktop_entry(editable_launcher_paths(repository_root))
    _require_tool("desktop-file-validate")
    for target, mode in targets:
        existing = _read_existing_entry(target)
        if existing is None:
            raise LinuxLauncherError(f"GazeCut desktop launcher is not installed: {target}")
        if existing != expected:
            raise LinuxLauncherError(
                "The installed GazeCut desktop launcher does not match this checkout. "
                "Run ./scripts/install-linux-launcher.sh to refresh it."
            )
        if target.stat().st_mode & 0o777 != mode:
            raise LinuxLauncherError(
                f"GazeCut desktop launcher has unsafe or unusable permissions: {target}"
            )
        _validate_desktop_entry(target)
    print(f"GazeCut desktop launcher validation passed: {application_target} and {shortcut_target}")
    return application_target


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install-linux-launcher.sh",
        description="Install or remove GazeCut's user-scoped editable Linux launcher.",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--uninstall",
        action="store_true",
        help="remove only GazeCut's managed user desktop entry",
    )
    action.add_argument(
        "--check",
        action="store_true",
        help="validate the installed entry against this checkout",
    )
    parser.add_argument(
        "--repository-root",
        type=Path,
        required=True,
        help=argparse.SUPPRESS,
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    try:
        if arguments.uninstall:
            uninstall_editable_launcher()
        elif arguments.check:
            check_editable_launcher(arguments.repository_root)
        else:
            install_editable_launcher(arguments.repository_root)
    except (LinuxLauncherError, OSError) as exc:
        print(f"GazeCut launcher error: {exc}", file=sys.stderr)
        return 2
    return 0


def _validate_checkout(paths: EditableLauncherPaths) -> None:
    if not paths.python.is_file() or not os.access(paths.python, os.X_OK):
        raise LinuxLauncherError(
            "GazeCut is not bootstrapped. Run ./scripts/bootstrap-linux.sh first."
        )
    if not paths.icon.is_file():
        raise LinuxLauncherError(f"The GazeCut PNG icon is missing: {paths.icon}")
    if not paths.template.is_file():
        raise LinuxLauncherError(f"The Linux launcher template is missing: {paths.template}")


def _read_bounded_text(path: Path) -> str:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise LinuxLauncherError(f"Could not inspect desktop entry: {path}") from exc
    if size > _MAX_DESKTOP_ENTRY_BYTES:
        raise LinuxLauncherError(f"Desktop entry is unexpectedly large: {path}")
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise LinuxLauncherError(f"Could not read desktop entry: {path}") from exc


def _read_existing_entry(path: Path) -> str | None:
    if not path.exists():
        return None
    if not path.is_file():
        raise LinuxLauncherError(f"Desktop entry target is not a regular file: {path}")
    return _read_bounded_text(path)


def _is_managed_entry(contents: str) -> bool:
    return MANAGED_MARKER in contents.splitlines()


def _reject_unsupported_path_characters(value: str) -> None:
    if any(character in value for character in ("\x00", "\n", "\r")):
        raise LinuxLauncherError("Launcher paths cannot contain control characters.")


def _escape_string_value(path: Path) -> str:
    value = str(path)
    _reject_unsupported_path_characters(value)
    return value.replace("\\", "\\\\").replace("\t", "\\t")


def _quote_exec_argument(path: Path) -> str:
    value = str(path)
    _reject_unsupported_path_characters(value)
    escaped = (
        value.replace("\\", "\\\\\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
        .replace("%", "%%")
    )
    return f'"{escaped}"'


def _require_tool(name: str) -> Path:
    resolved = shutil.which(name)
    if resolved is None:
        raise LinuxLauncherError(f"{name} is required for Linux launcher integration.")
    return Path(resolved)


def _validate_desktop_entry(path: Path) -> None:
    _run_tool([str(_require_tool("desktop-file-validate")), str(path)])


def _refresh_desktop_database(applications_directory: Path) -> None:
    _run_tool([str(_require_tool("update-desktop-database")), str(applications_directory)])


def _run_tool(
    arguments: list[str],
    *,
    environment: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        completed = subprocess.run(
            arguments,
            check=False,
            capture_output=True,
            env=environment,
            shell=False,
            text=True,
            timeout=_TOOL_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LinuxLauncherError(f"Launcher utility failed: {Path(arguments[0]).name}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        suffix = f": {detail}" if detail else ""
        raise LinuxLauncherError(f"Launcher utility failed ({Path(arguments[0]).name}){suffix}")
    return completed


def _write_temporary_entry(
    applications_directory: Path,
    contents: str,
    *,
    mode: int,
) -> Path:
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=applications_directory,
            prefix=".gazecut-",
            suffix=".desktop",
            delete=False,
        ) as temporary_file:
            temporary_file.write(contents)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
            temporary_path = Path(temporary_file.name)
        temporary_path.chmod(mode)
        return temporary_path
    except OSError as exc:
        raise LinuxLauncherError("Could not write the user desktop entry.") from exc


def _mark_desktop_shortcut_trusted(path: Path) -> None:
    gio = shutil.which("gio")
    if gio is None:
        return
    try:
        completed = subprocess.run(
            [gio, "set", str(path), "metadata::trusted", "true"],
            check=False,
            capture_output=True,
            shell=False,
            text=True,
            timeout=_TOOL_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return
    if completed.returncode != 0:
        print(
            "GazeCut launcher warning: the Desktop shortcut could not be marked "
            "trusted automatically; the desktop may ask once before launching.",
            file=sys.stderr,
        )


if __name__ == "__main__":
    raise SystemExit(main())
