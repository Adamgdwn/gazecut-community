from __future__ import annotations

import sys
from pathlib import Path, PurePosixPath


def runtime_root() -> Path:
    """Return the immutable application root in development or a frozen bundle."""
    frozen_root = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and frozen_root:
        return Path(frozen_root).resolve()
    return Path(__file__).resolve().parents[2]


def bundled_path(relative_path: str) -> Path:
    """Resolve one trusted application-owned path without accepting traversal."""
    candidate = PurePosixPath(relative_path)
    if (
        not relative_path
        or "\\" in relative_path
        or candidate.is_absolute()
        or any(part in {"", ".", ".."} for part in relative_path.split("/"))
    ):
        raise ValueError("Bundled paths must be non-empty forward-slash relative paths.")
    return runtime_root().joinpath(*candidate.parts)


def face_landmarker_model_path() -> Path:
    return bundled_path("assets/models/face_landmarker.task")


def whisper_base_model_path() -> Path:
    return bundled_path("assets/models/whisper-base.pt")


def whisper_base_model_manifest_path() -> Path:
    return bundled_path("third_party/openai-whisper/base-model.json")


def application_icon_path(platform_name: str | None = None) -> Path:
    platform_name = sys.platform if platform_name is None else platform_name
    if platform_name.startswith("linux"):
        icon_name = "gazecut-icon.png"
    elif platform_name == "darwin":
        icon_name = "gazecut.icns"
    else:
        icon_name = "gazecut.ico"
    packaged_icon = bundled_path(f"assets/{icon_name}")
    if packaged_icon.is_file():
        return packaged_icon
    return Path(__file__).with_name("resources") / icon_name
