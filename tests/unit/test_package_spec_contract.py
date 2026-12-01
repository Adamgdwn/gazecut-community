from __future__ import annotations

import json
import tomllib
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
CONTRACT_PATH = REPOSITORY_ROOT / "packaging" / "package-spec-contract.json"
SPECS = (
    REPOSITORY_ROOT / "packaging" / "GazeCut.spec",
    REPOSITORY_ROOT / "packaging" / "GazeCut-linux.spec",
    REPOSITORY_ROOT / "packaging" / "GazeCut-macos.spec",
)


def test_all_platform_specs_consume_one_shared_package_contract() -> None:
    contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))

    assert contract == {
        "schema_version": 2,
        "entry_script": "src/gazecut/__main__.py",
        "common_data": [
            ["src/gazecut/resources/licence-keys.json", "gazecut/resources"],
            ["assets/models/face_landmarker.task", "assets/models"],
            ["third_party/mediapipe/face-landmarker.json", "third_party/mediapipe"],
            ["assets/models/whisper-base.pt", "assets/models"],
            [
                "third_party/openai-whisper/base-model.json",
                "third_party/openai-whisper",
            ],
            ["packaging/package-spec-contract.json", "packaging"],
            [
                "src/gazecut/resources/creator-workflow-premium.png",
                "gazecut/resources",
            ],
            [
                "src/gazecut/resources/demo-camera-angles.png",
                "gazecut/resources",
            ],
            [
                "src/gazecut/resources/cutting-room-premium.png",
                "gazecut/resources",
            ],
            [
                "src/gazecut/resources/camera-prep-room-premium.png",
                "gazecut/resources",
            ],
            ["src/gazecut/resources/subscription-components.json", "gazecut/resources"],
        ],
        "platform_data": {
            "windows-x64": [["src/gazecut/resources/gazecut.ico", "assets"]],
            "linux-x86_64": [["src/gazecut/resources/gazecut-icon.png", "assets"]],
            "macos-arm64": [
                ["src/gazecut/resources/gazecut.icns", "assets"],
                ["packaging/macos/Info.plist", "packaging/macos"],
                ["THIRD_PARTY_NOTICES.md", "licenses"],
            ],
        },
        "macos_bundle": {
            "bundle_identifier": "io.github.adamgdwn.gazecut",
            "executable_name": "GazeCutLauncher",
            "minimum_system_version": "15.5",
            "maximum_development_app_size_bytes": 2_000_000_000,
            "maximum_development_dmg_size_bytes": 1_000_000_000,
        },
        "windows_package_policy": {
            "maximum_unpacked_size_bytes": 1_425_000_000,
            "maximum_archive_size_bytes": 650_000_000,
            "forbidden_top_level_entries": [
                ".git",
                ".github",
                "build",
                "docs",
                "examples",
                "src",
                "tests",
            ],
            "forbidden_top_level_file_names": [
                "AGENTS.md",
                "CARRY_FORWARD.md",
                "CLAUDE.md",
                "pyproject.toml",
                "README.md",
                "START_HERE.md",
            ],
            "forbidden_path_segments": ["__pycache__"],
            "allowed_python_source_top_level_entries": ["cv2", "torch"],
            "forbidden_file_extensions": [
                ".exp",
                ".lib",
                ".obj",
                ".pdb",
                ".py",
                ".pyc",
                ".pyo",
                ".tmp",
                ".whl",
            ],
        },
        "excludes": ["tkinter", "PyQt5", "PyQt6", "PySide2", "triton"],
        "optimize": 1,
    }
    for spec_path in SPECS:
        spec = spec_path.read_text(encoding="utf-8")
        assert '"package-spec-contract.json"' in spec
        assert '[str(project_root / contract["entry_script"])]' in spec
        assert "*common_datas" in spec
        assert "*platform_datas" in spec
        assert 'collect_data_files("gazecut")' not in spec
        assert 'collect_data_files("whisper")' in spec
        assert '"whisper"' in spec
        assert 'excludes=contract["excludes"]' in spec
        assert 'optimize=contract["optimize"]' in spec

    windows_spec = SPECS[0].read_text(encoding="utf-8")
    linux_spec = SPECS[1].read_text(encoding="utf-8")
    macos_spec = SPECS[2].read_text(encoding="utf-8")
    assert 'contract["platform_data"]["windows-x64"]' in windows_spec
    assert 'contract["platform_data"]["linux-x86_64"]' in linux_spec
    assert 'contract["platform_data"]["macos-arm64"]' in macos_spec
    assert 'contract["macos_bundle"]["bundle_identifier"]' in macos_spec
    assert 'name=contract["macos_bundle"]["executable_name"]' in macos_spec
    assert 'Path(os.environ["GAZECUT_MACOS_FFMPEG"])' in macos_spec
    assert 'Path(os.environ["GAZECUT_MACOS_FFPROBE"])' in macos_spec


def test_wayland_multimedia_dependency_and_hidden_import_stay_linux_only() -> None:
    pyproject = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = pyproject["project"]["dependencies"]
    windows_spec = (REPOSITORY_ROOT / "packaging" / "GazeCut.spec").read_text(encoding="utf-8")
    linux_spec = (REPOSITORY_ROOT / "packaging" / "GazeCut-linux.spec").read_text(encoding="utf-8")

    assert "PySide6-Addons==6.11.1; sys_platform == 'linux'" in dependencies
    assert "PySide6.QtMultimedia" not in windows_spec
    assert "PySide6.QtMultimedia" in linux_spec


def test_local_transcription_is_required_and_locked_for_every_platform() -> None:
    pyproject = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = pyproject["project"]["dependencies"]
    shared_lock = (REPOSITORY_ROOT / "requirements-whisper-lock.txt").read_text(encoding="utf-8")

    assert "openai-whisper==20250625" in dependencies
    assert "openai-whisper==20250625" in shared_lock
    assert "--hash=sha256:" in shared_lock

    platform_locks = {
        "windows": (REPOSITORY_ROOT / "requirements-lock.txt").read_text(encoding="utf-8"),
        "linux": (REPOSITORY_ROOT / "requirements-linux-lock.txt").read_text(encoding="utf-8"),
        "macos": (REPOSITORY_ROOT / "requirements-macos-lock.txt").read_text(encoding="utf-8"),
    }
    for platform, lock in platform_locks.items():
        assert "numba==0.67.0" in lock, platform
        assert "tiktoken==0.14.0" in lock, platform
        assert "torch==" in lock, platform

    for bootstrap in (
        "scripts/bootstrap.ps1",
        "scripts/bootstrap-linux.sh",
        "scripts/bootstrap-linux-package.sh",
        "scripts/bootstrap-macos.sh",
    ):
        bootstrap_text = (REPOSITORY_ROOT / bootstrap).read_text(encoding="utf-8")
        assert "requirements-whisper-lock.txt" in bootstrap_text
        assert "install-whisper-model.py" in bootstrap_text

    model_manifest = json.loads(
        (REPOSITORY_ROOT / "third_party" / "openai-whisper" / "base-model.json").read_text(
            encoding="utf-8"
        )
    )
    assert model_manifest["model"] == "base"
    assert model_manifest["install_path"] == "assets/models/whisper-base.pt"
    assert len(model_manifest["sha256"]) == 64
