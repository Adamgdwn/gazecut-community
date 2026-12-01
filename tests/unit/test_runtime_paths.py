from __future__ import annotations

import sys
from pathlib import Path

import pytest

from gazecut import runtime_paths


def test_runtime_root_uses_repository_during_editable_development() -> None:
    assert runtime_paths.runtime_root() == Path(__file__).resolve().parents[2]


def test_runtime_root_and_assets_use_frozen_bundle(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)

    assert runtime_paths.runtime_root() == tmp_path.resolve()
    assert (
        runtime_paths.face_landmarker_model_path()
        == tmp_path / "assets" / "models" / "face_landmarker.task"
    )


@pytest.mark.parametrize("unsafe", ["", "../secret", "/absolute", "a\\b", "a/./b"])
def test_bundled_path_rejects_untrusted_relative_paths(unsafe: str) -> None:
    with pytest.raises(ValueError, match="Bundled paths"):
        runtime_paths.bundled_path(unsafe)


def test_application_icon_selects_existing_platform_resource() -> None:
    linux_icon = runtime_paths.application_icon_path("linux")
    macos_icon = runtime_paths.application_icon_path("darwin")
    windows_icon = runtime_paths.application_icon_path("win32")

    assert linux_icon.name == "gazecut-icon.png"
    assert linux_icon.is_file()
    assert macos_icon.name == "gazecut.icns"
    assert macos_icon.is_file()
    assert windows_icon.name == "gazecut.ico"
    assert windows_icon.is_file()
