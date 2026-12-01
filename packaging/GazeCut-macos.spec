# ruff: noqa: F821, I001

import json
import os
import plistlib
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, copy_metadata


project_root = Path(SPECPATH).resolve().parent
source_root = project_root / "src"
contract = json.loads(
    (project_root / "packaging" / "package-spec-contract.json").read_text(encoding="utf-8")
)
common_datas = [
    (str(project_root / source), destination) for source, destination in contract["common_data"]
]
platform_datas = [
    (str(project_root / source), destination)
    for source, destination in contract["platform_data"]["macos-arm64"]
]
mediapipe_datas = collect_data_files("mediapipe")
whisper_datas = collect_data_files("whisper")
credential_metadata = [
    entry
    for name in ["keyring", "jaraco.classes", "jaraco-context", "jaraco-functools", "cryptography"]
    for entry in copy_metadata(name)
]
ffmpeg_path = Path(os.environ["GAZECUT_MACOS_FFMPEG"]).resolve(strict=True)
ffprobe_path = Path(os.environ["GAZECUT_MACOS_FFPROBE"]).resolve(strict=True)
info_plist = plistlib.loads((project_root / "packaging" / "macos" / "Info.plist").read_bytes())
codesign_identity = os.environ.get("GAZECUT_MACOS_CODESIGN_IDENTITY") or None
entitlements_file = (
    str(project_root / "packaging" / "macos" / "entitlements.plist") if codesign_identity else None
)
readme_path = project_root / "packaging" / "macos" / (
    "README-developer-id.txt" if codesign_identity else "README.txt"
)

analysis = Analysis(
    [str(project_root / contract["entry_script"])],
    pathex=[str(project_root / "build" / "macos-opencv-lgpl"), str(source_root)],
    binaries=[
        (str(ffmpeg_path), "bin"),
        (str(ffprobe_path), "bin"),
    ],
    datas=[
        *mediapipe_datas,
        *whisper_datas,
        *credential_metadata,
        *common_datas,
        *platform_datas,
        (str(project_root / "build" / "macos-notices"), "licenses/native"),
        (str(readme_path), "."),
    ],
    hiddenimports=["keyring.backends.macOS", "mediapipe", "whisper"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=contract["excludes"],
    noarchive=False,
    optimize=contract["optimize"],
)

python_archive = PYZ(analysis.pure)

executable = EXE(
    python_archive,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name=contract["macos_bundle"]["executable_name"],
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch="arm64",
    codesign_identity=codesign_identity,
    entitlements_file=entitlements_file,
    contents_directory=".",
)

collected = COLLECT(
    executable,
    analysis.binaries,
    analysis.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="GazeCut",
)

application = BUNDLE(
    collected,
    name="GazeCut.app",
    icon=str(source_root / "gazecut" / "resources" / "gazecut.icns"),
    bundle_identifier=contract["macos_bundle"]["bundle_identifier"],
    info_plist=info_plist,
    target_arch="arm64",
    codesign_identity=codesign_identity,
    entitlements_file=entitlements_file,
)
