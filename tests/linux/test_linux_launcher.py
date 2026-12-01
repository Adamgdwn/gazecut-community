from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from gazecut.linux_launcher import (
    DESKTOP_ENTRY_FILENAME,
    DESKTOP_SHORTCUT_FILENAME,
    LinuxLauncherError,
    editable_launcher_paths,
    render_editable_desktop_entry,
    resolve_user_data_home,
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux launcher contract")

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
INSTALLER = REPOSITORY_ROOT / "scripts" / "install-linux-launcher.sh"


def test_launcher_construction_uses_editable_checkout_and_existing_icon() -> None:
    paths = editable_launcher_paths(REPOSITORY_ROOT)
    rendered = render_editable_desktop_entry(paths)

    assert paths.python == REPOSITORY_ROOT / ".venv" / "bin" / "python"
    assert paths.icon == REPOSITORY_ROOT / "src" / "gazecut" / "resources" / "gazecut-icon.png"
    assert f'Exec="{paths.python}" -m gazecut' in rendered
    assert f"TryExec={paths.python}" in rendered
    assert f"Path={REPOSITORY_ROOT}" in rendered
    assert f"Icon={paths.icon}" in rendered
    assert "Terminal=false" in rendered
    assert "X-GazeCut-Managed=true" in rendered
    assert "Autostart" not in rendered


def test_launcher_installer_is_idempotent_and_uninstall_is_exact(tmp_path: Path) -> None:
    home = tmp_path / "home"
    data_home = tmp_path / "user data"
    config_home = tmp_path / "config"
    home.mkdir()
    environment = os.environ.copy()
    environment.update(
        {
            "HOME": str(home),
            "XDG_DATA_HOME": str(data_home),
            "XDG_CONFIG_HOME": str(config_home),
        }
    )

    first_install = _run_installer(environment)
    second_install = _run_installer(environment)
    installed_check = _run_installer(environment, "--check")

    desktop_entry = data_home / "applications" / DESKTOP_ENTRY_FILENAME
    desktop_shortcut = home / "Desktop" / DESKTOP_SHORTCUT_FILENAME
    assert first_install.returncode == 0, first_install.stderr
    assert second_install.returncode == 0, second_install.stderr
    assert installed_check.returncode == 0, installed_check.stderr
    assert desktop_entry.is_file()
    assert desktop_shortcut.is_file()
    assert desktop_entry.stat().st_mode & 0o777 == 0o644
    assert desktop_shortcut.stat().st_mode & 0o777 == 0o755
    assert desktop_shortcut.read_text(encoding="utf-8") == desktop_entry.read_text(encoding="utf-8")
    assert "installed" in first_install.stdout.lower()
    assert "already current" in second_install.stdout.lower()
    subprocess.run(
        ["desktop-file-validate", str(desktop_entry)],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )

    sentinel = desktop_entry.with_name("keep-this.desktop")
    sentinel.write_text("sentinel\n", encoding="utf-8")
    first_uninstall = _run_installer(environment, "--uninstall")
    second_uninstall = _run_installer(environment, "--uninstall")

    assert first_uninstall.returncode == 0, first_uninstall.stderr
    assert second_uninstall.returncode == 0, second_uninstall.stderr
    assert not desktop_entry.exists()
    assert not desktop_shortcut.exists()
    assert sentinel.read_text(encoding="utf-8") == "sentinel\n"
    assert not (config_home / "autostart").exists()
    assert not (data_home / "autostart").exists()


def test_launcher_installer_refuses_to_replace_or_remove_foreign_entry(tmp_path: Path) -> None:
    data_home = tmp_path / "data"
    applications = data_home / "applications"
    applications.mkdir(parents=True)
    desktop_entry = applications / DESKTOP_ENTRY_FILENAME
    foreign_entry = "[Desktop Entry]\nType=Application\nName=Other\nExec=/bin/true\n"
    desktop_entry.write_text(foreign_entry, encoding="utf-8")
    environment = os.environ.copy()
    environment["XDG_DATA_HOME"] = str(data_home)

    install = _run_installer(environment)
    uninstall = _run_installer(environment, "--uninstall")

    assert install.returncode != 0
    assert uninstall.returncode != 0
    assert desktop_entry.read_text(encoding="utf-8") == foreign_entry
    assert "refusing" in install.stderr.lower()
    assert "refusing" in uninstall.stderr.lower()


def test_launcher_installer_refuses_foreign_desktop_shortcut_before_changes(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    desktop = home / "Desktop"
    data_home = tmp_path / "data"
    desktop.mkdir(parents=True)
    desktop_shortcut = desktop / DESKTOP_SHORTCUT_FILENAME
    foreign_entry = "[Desktop Entry]\nType=Application\nName=Other\nExec=/bin/true\n"
    desktop_shortcut.write_text(foreign_entry, encoding="utf-8")
    environment = os.environ.copy()
    environment.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_DATA_HOME": str(data_home),
        }
    )

    install = _run_installer(environment)

    assert install.returncode != 0
    assert not (data_home / "applications" / DESKTOP_ENTRY_FILENAME).exists()
    assert desktop_shortcut.read_text(encoding="utf-8") == foreign_entry
    assert "refusing" in install.stderr.lower()


def test_user_data_home_requires_absolute_xdg_path(tmp_path: Path) -> None:
    with pytest.raises(LinuxLauncherError, match="absolute"):
        resolve_user_data_home(environment={"XDG_DATA_HOME": "relative"}, home=tmp_path)


def _run_installer(
    environment: dict[str, str], *arguments: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(INSTALLER), *arguments],
        check=False,
        capture_output=True,
        env=environment,
        text=True,
        timeout=20,
    )
