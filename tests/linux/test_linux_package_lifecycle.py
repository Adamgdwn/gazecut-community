from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="Linux package lifecycle contract needs a Linux shell"
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_ROOT = REPOSITORY_ROOT / "scripts"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _package(root: Path, version: str, commit_character: str) -> Path:
    package = root / f"package-{version}"
    package.mkdir()
    for source_name, destination_name in (
        ("linux-package-common.sh", "linux-package-common.sh"),
        ("install-linux-package.sh", "Install-GazeCut.sh"),
        ("uninstall-linux-package.sh", "Uninstall-GazeCut.sh"),
    ):
        shutil.copy2(SCRIPT_ROOT / source_name, package / destination_name)
    shutil.copy2(
        REPOSITORY_ROOT / "packaging" / "linux" / "io.github.adamgdwn.gazecut.desktop.in",
        package / "GazeCut.desktop.in",
    )
    executable = package / "GazeCut"
    executable.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "${1:-}" == "--self-test" && "${2:-}" == "--self-test-report" ]]; then\n'
        '    printf \'{"ready":true,'
        '"transcription_runtime_ready":true,'
        '"transcription_inference_ready":true}\\n\' > "$3"\n'
        "fi\n"
        "echo GazeCut fixture\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    assets = package / "assets"
    assets.mkdir()
    (assets / "gazecut-icon.png").write_bytes(b"fixture icon")
    (package / "BUILD_MANIFEST.json").write_text("{}\n", encoding="utf-8")
    (package / "PACKAGE_METADATA").write_text(
        "\n".join(
            (
                "GAZECUT_PACKAGE_SCHEMA=2",
                "GAZECUT_APPLICATION=GazeCut",
                f"GAZECUT_VERSION={version}",
                f"GAZECUT_SOURCE_COMMIT={commit_character * 40}",
                "GAZECUT_PLATFORM=linux-x86_64",  # pragma: allowlist secret
                "GAZECUT_TRANSCRIPTION_RUNTIME=verified",
                "GAZECUT_TRANSCRIPTION_INFERENCE=verified",
            )
        )
        + "\n",
        encoding="ascii",
    )
    hashed_files = sorted(
        path for path in package.rglob("*") if path.is_file() and path.name != "PACKAGE_HASHES.txt"
    )
    (package / "PACKAGE_HASHES.txt").write_text(
        "".join(f"{_sha256(path)}  {path.relative_to(package)}\n" for path in hashed_files),
        encoding="ascii",
    )
    return package


def _run(
    script: Path,
    environment: dict[str, str],
    *arguments: str,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(script), *arguments],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )


@pytest.fixture
def lifecycle_environment(tmp_path: Path) -> tuple[dict[str, str], tuple[str, ...]]:
    home = tmp_path / "home"
    data = home / ".local" / "share"
    desktop = home / "Desktop"
    home.mkdir()
    desktop.mkdir()
    environment = {
        **os.environ,
        "HOME": str(home),
        "XDG_DATA_HOME": str(data),
        "XDG_DESKTOP_DIR": str(desktop),
    }
    arguments = (
        "--applications-root",
        str(data / "gazecut"),
        "--desktop-entry-root",
        str(data / "applications"),
        "--desktop-directory",
        str(desktop),
    )
    return environment, arguments


def test_versioned_install_rollback_and_exact_uninstall_preserve_user_data(
    tmp_path: Path,
    lifecycle_environment: tuple[dict[str, str], tuple[str, ...]],
) -> None:
    environment, arguments = lifecycle_environment
    package_a = _package(tmp_path, "0.1.0b1", "a")
    package_b = _package(tmp_path, "0.1.0b2", "b")
    data_home = Path(environment["XDG_DATA_HOME"])
    applications = data_home / "gazecut"
    application_launcher = data_home / "applications" / "io.github.adamgdwn.gazecut.desktop"
    desktop_launcher = Path(environment["XDG_DESKTOP_DIR"]) / "GazeCut.desktop"
    settings_marker = Path(environment["HOME"]) / ".config" / "gazecut" / "settings.json"
    video_marker = Path(environment["HOME"]) / "Videos" / "GazeCut" / "keep.mp4"
    settings_marker.parent.mkdir(parents=True)
    video_marker.parent.mkdir(parents=True)
    settings_marker.write_text("preserve", encoding="utf-8")
    video_marker.write_text("preserve", encoding="utf-8")

    first = _run(package_a / "Install-GazeCut.sh", environment, *arguments)
    assert first.returncode == 0, first.stderr
    install_a = applications / f"0.1.0b1-{'a' * 12}"
    assert (install_a / "GazeCut").is_file()
    assert f"X-GazeCut-Install-Id=0.1.0b1-{'a' * 12}" in application_launcher.read_text()
    assert desktop_launcher.is_file()
    expected_launcher = (package_a / "GazeCut.desktop.in").read_text(encoding="utf-8")
    expected_launcher = expected_launcher.replace("Exec=@EXEC@", f'Exec="{install_a / "GazeCut"}"')
    expected_launcher = expected_launcher.replace(
        "TryExec=@TRY_EXEC@", f"TryExec={install_a / 'GazeCut'}"
    )
    expected_launcher = expected_launcher.replace("Path=@WORKING_DIRECTORY@", f"Path={install_a}")
    expected_launcher = expected_launcher.replace(
        "Icon=@ICON@",
        f"Icon={install_a / 'assets' / 'gazecut-icon.png'}",
    )
    expected_launcher = expected_launcher.replace(
        "@INSTALL_ID@", f"X-GazeCut-Install-Id=0.1.0b1-{'a' * 12}"
    )
    assert application_launcher.read_text(encoding="utf-8") == expected_launcher

    second = _run(package_b / "Install-GazeCut.sh", environment, *arguments)
    assert second.returncode == 0, second.stderr
    assert (applications / f"0.1.0b2-{'b' * 12}" / "GazeCut").is_file()
    assert f"X-GazeCut-Install-Id=0.1.0b2-{'b' * 12}" in application_launcher.read_text()

    rollback = _run(package_a / "Install-GazeCut.sh", environment, *arguments)
    assert rollback.returncode == 0, rollback.stderr
    assert f"X-GazeCut-Install-Id=0.1.0b1-{'a' * 12}" in application_launcher.read_text()

    uninstall_inactive = _run(package_b / "Uninstall-GazeCut.sh", environment, *arguments)
    assert uninstall_inactive.returncode == 0, uninstall_inactive.stderr
    assert not (applications / f"0.1.0b2-{'b' * 12}").exists()
    assert application_launcher.is_file()

    uninstall_active = _run(package_a / "Uninstall-GazeCut.sh", environment, *arguments)
    assert uninstall_active.returncode == 0, uninstall_active.stderr
    assert not (applications / f"0.1.0b1-{'a' * 12}").exists()
    assert not application_launcher.exists()
    assert not desktop_launcher.exists()
    assert settings_marker.read_text() == "preserve"
    assert video_marker.read_text() == "preserve"


def test_installer_what_if_makes_no_changes(
    tmp_path: Path,
    lifecycle_environment: tuple[dict[str, str], tuple[str, ...]],
) -> None:
    environment, arguments = lifecycle_environment
    package = _package(tmp_path, "0.1.0b1", "a")

    completed = _run(package / "Install-GazeCut.sh", environment, *arguments, "--what-if")

    assert completed.returncode == 0, completed.stderr
    assert "Would install" in completed.stdout
    assert not (Path(environment["XDG_DATA_HOME"]) / "gazecut").exists()


def test_installer_help_does_not_require_customer_runtime(
    tmp_path: Path,
    lifecycle_environment: tuple[dict[str, str], tuple[str, ...]],
) -> None:
    environment, _arguments = lifecycle_environment
    package = _package(tmp_path, "0.1.0b1", "a")
    command_root = tmp_path / "help-commands"
    command_root.mkdir()
    for command_name in (
        "bash",
        "dirname",
        "realpath",
        "sha256sum",
        "find",
        "mktemp",
        "grep",
    ):
        source = shutil.which(command_name)
        assert source is not None
        (command_root / command_name).symlink_to(source)
    environment["PATH"] = str(command_root)

    completed = subprocess.run(
        ["/bin/bash", str(package / "Install-GazeCut.sh"), "--help"],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )

    assert completed.returncode == 0, completed.stderr
    assert "Usage: Install-GazeCut.sh" in completed.stdout


def test_installer_refuses_foreign_launcher_and_tampered_package(
    tmp_path: Path,
    lifecycle_environment: tuple[dict[str, str], tuple[str, ...]],
) -> None:
    environment, arguments = lifecycle_environment
    package = _package(tmp_path, "0.1.0b1", "a")
    launcher = (
        Path(environment["XDG_DATA_HOME"]) / "applications" / "io.github.adamgdwn.gazecut.desktop"
    )
    launcher.parent.mkdir(parents=True)
    launcher.write_text("[Desktop Entry]\nName=Somebody Else\n", encoding="utf-8")

    foreign = _run(package / "Install-GazeCut.sh", environment, *arguments)
    assert foreign.returncode == 2
    assert "different launcher" in foreign.stderr
    assert "Somebody Else" in launcher.read_text()

    launcher.unlink()
    (package / "GazeCut").write_text("tampered", encoding="utf-8")
    tampered = _run(package / "Install-GazeCut.sh", environment, *arguments)
    assert tampered.returncode == 2
    assert "integrity check failed" in tampered.stderr.lower()


def test_installer_refuses_package_without_verified_transcription(
    tmp_path: Path,
    lifecycle_environment: tuple[dict[str, str], tuple[str, ...]],
) -> None:
    environment, arguments = lifecycle_environment
    package = _package(tmp_path, "0.1.0b1", "a")
    metadata = package / "PACKAGE_METADATA"
    metadata.write_text(
        metadata.read_text(encoding="ascii").replace(
            "GAZECUT_TRANSCRIPTION_RUNTIME=verified",
            "GAZECUT_TRANSCRIPTION_RUNTIME=missing",
        ),
        encoding="ascii",
    )

    completed = _run(package / "Install-GazeCut.sh", environment, *arguments)

    assert completed.returncode == 2
    assert "not verified with its local transcription runtime" in completed.stderr


def test_installer_refuses_package_without_verified_transcription_inference(
    tmp_path: Path,
    lifecycle_environment: tuple[dict[str, str], tuple[str, ...]],
) -> None:
    environment, arguments = lifecycle_environment
    package = _package(tmp_path, "0.1.0b1", "a")
    metadata = package / "PACKAGE_METADATA"
    metadata.write_text(
        metadata.read_text(encoding="ascii").replace(
            "GAZECUT_TRANSCRIPTION_INFERENCE=verified",
            "GAZECUT_TRANSCRIPTION_INFERENCE=missing",
        ),
        encoding="ascii",
    )

    completed = _run(package / "Install-GazeCut.sh", environment, *arguments)

    assert completed.returncode == 2
    assert "not verified with a local transcription inference" in completed.stderr


def test_installer_refuses_broad_or_linked_application_root(
    tmp_path: Path,
    lifecycle_environment: tuple[dict[str, str], tuple[str, ...]],
) -> None:
    environment, arguments = lifecycle_environment
    package = _package(tmp_path, "0.1.0b1", "a")

    broad = _run(
        package / "Install-GazeCut.sh",
        environment,
        "--applications-root",
        environment["HOME"],
        *arguments[2:],
    )
    assert broad.returncode == 2
    assert "too broad" in broad.stderr

    real_root = tmp_path / "real" / "gazecut"
    real_root.mkdir(parents=True)
    linked_root = tmp_path / "linked-gazecut"
    linked_root.symlink_to(real_root, target_is_directory=True)
    linked = _run(
        package / "Install-GazeCut.sh",
        environment,
        "--applications-root",
        str(linked_root),
        *arguments[2:],
    )
    assert linked.returncode == 2
    assert "cannot be a link" in linked.stderr
