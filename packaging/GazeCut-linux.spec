import json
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
    for source, destination in contract["platform_data"]["linux-x86_64"]
]
mediapipe_datas = collect_data_files("mediapipe")
whisper_datas = collect_data_files("whisper")
credential_metadata = [
    entry
    for name in [
        "keyring",
        "jaraco.classes",
        "jaraco-context",
        "jaraco-functools",
        "jeepney",
        "secretstorage",
        "cryptography",
    ]
    for entry in copy_metadata(name)
]

analysis = Analysis(
    [str(project_root / contract["entry_script"])],
    pathex=[str(source_root)],
    binaries=[],
    datas=[
        *mediapipe_datas,
        *whisper_datas,
        *credential_metadata,
        *common_datas,
        *platform_datas,
        (
            str(project_root / "third_party" / "ffmpeg" / "linux-system.json"),
            "third_party/ffmpeg",
        ),
        (
            str(project_root / "third_party" / "mediapipe" / "linux-x86_64.json"),
            "third_party/mediapipe",
        ),
        (
            str(project_root / "third_party" / "pyinstaller" / "linux-x86_64.json"),
            "third_party/pyinstaller",
        ),
        (
            str(project_root / "third_party" / "pyside6" / "linux-x86_64.json"),
            "third_party/pyside6",
        ),
    ],
    hiddenimports=[
        "keyring.backends.SecretService",
        "mediapipe.tasks.c",
        "mediapipe.tasks.c.libmediapipe",
        "PySide6.QtMultimedia",
        "whisper",
    ],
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
    name="GazeCut",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    contents_directory=".",
)

bundle = COLLECT(
    executable,
    analysis.binaries,
    analysis.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="GazeCut",
)
