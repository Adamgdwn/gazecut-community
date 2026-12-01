#!/usr/bin/env bash

set -euo pipefail

repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
environment_python="$repository_root/.venv/bin/python"
spec_path="$repository_root/packaging/GazeCut-macos.spec"
work_path="$repository_root/build/pyinstaller-macos"
dist_path="$repository_root/dist"
application_path="$dist_path/GazeCut.app"
dmg_root="$repository_root/build/macos-dmg-root"
development_self_test="$repository_root/build/macos-development-self-test.json"
packaged_self_test="$repository_root/build/macos-packaged-self-test.json"
inspection_report="$repository_root/build/macos-package-inspection.json"
build_manifest="$repository_root/build/macos-build-manifest.json"
skip_checks=false
unsigned_beta=false
developer_id=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --skip-checks) skip_checks=true; shift ;;
        --unsigned-beta) unsigned_beta=true; shift ;;
        --developer-id) developer_id=true; shift ;;
        --help)
            echo "Usage: build-macos-package.sh [--skip-checks] [--unsigned-beta | --developer-id]"
            echo "Builds a held Apple Silicon candidate. Developer ID requires GAZECUT_MACOS_SIGNING_IDENTITY."
            exit 0
            ;;
        *) echo "Unknown build option '$1'." >&2; exit 2 ;;
    esac
done

[[ "$unsigned_beta" != "true" || "$developer_id" != "true" ]] || {
    echo "Unsigned beta and Developer ID signing are mutually exclusive." >&2
    exit 2
}
release_candidate=false
signing_identity=""
if [[ "$unsigned_beta" == "true" || "$developer_id" == "true" ]]; then
    release_candidate=true
fi
if [[ "$developer_id" == "true" ]]; then
    signing_identity="${GAZECUT_MACOS_SIGNING_IDENTITY:-}"
    [[ -n "$signing_identity" ]] || {
        echo "Set GAZECUT_MACOS_SIGNING_IDENTITY to the full Developer ID Application name." >&2
        exit 2
    }
    dist_path="$repository_root/dist/macos-developer-id"
    application_path="$dist_path/GazeCut.app"
    work_path="$repository_root/build/pyinstaller-macos-developer-id"
    dmg_root="$repository_root/build/macos-developer-id-dmg-root"
    packaged_self_test="$repository_root/build/macos-developer-id-packaged-self-test.json"
    inspection_report="$repository_root/build/macos-developer-id-package-inspection.json"
    build_manifest="$repository_root/build/macos-developer-id-build-manifest.json"
    export PYINSTALLER_STRICT_BUNDLE_CODESIGN_ERROR=1
fi
# Signing is opt-in even if the parent shell has a signing environment configured.
export GAZECUT_MACOS_CODESIGN_IDENTITY="$signing_identity"

require_command() {
    command -v -- "$1" >/dev/null 2>&1 || {
        echo "Required macOS packaging command '$1' was not found." >&2
        exit 2
    }
}

for command_name in xcrun codesign ditto file ffmpeg ffprobe git hdiutil lipo otool shasum; do
    require_command "$command_name"
done

[[ "$(uname -s)" == "Darwin" && "$(uname -m)" == "arm64" ]] || {
    echo "GazeCut macOS packages must be built on Apple Silicon macOS." >&2
    exit 2
}
[[ -x "$environment_python" ]] || {
    echo "Run ./scripts/bootstrap-macos.sh before packaging." >&2
    exit 2
}
if [[ "$developer_id" == "true" ]]; then
    "$environment_python" "$repository_root/scripts/verify_macos_signatures.py" identity \
        --identity "$signing_identity"
fi

python_version="$("$environment_python" -c 'import platform; print(platform.python_version())')"
[[ "$python_version" == 3.12.* ]] || {
    echo "The reviewed package runtime is Python 3.12.x; found $python_version." >&2
    exit 2
}
pyinstaller_version="$("$environment_python" -c \
    'import importlib.metadata; print(importlib.metadata.version("pyinstaller"))')"
[[ "$pyinstaller_version" == "6.21.0" ]] || {
    echo "PyInstaller 6.21.0 is required; found $pyinstaller_version." >&2
    exit 2
}

project_owned_path() {
    "$environment_python" - "$repository_root" "$1" <<'PY'
import pathlib
import sys

root = pathlib.Path(sys.argv[1]).resolve()
candidate = pathlib.Path(sys.argv[2]).resolve(strict=False)
if candidate == root or root not in candidate.parents:
    raise SystemExit(f"Refusing to modify a path outside the GazeCut repository: {candidate}")
print(candidate)
PY
}

remove_project_owned_path() {
    local candidate
    candidate="$(project_owned_path "$1")"
    if [[ -e "$candidate" || -L "$candidate" ]]; then
        rm -rf -- "$candidate"
    fi
}

source_commit="$(git -C "$repository_root" rev-parse HEAD)"
source_worktree_dirty=false
if [[ -n "$(git -C "$repository_root" status --porcelain --untracked-files=normal)" ]]; then
    source_worktree_dirty=true
fi
application_version="$("$environment_python" -c 'import gazecut; print(gazecut.__version__)')"
runtime_contract_hash="$("$environment_python" -c \
    'from gazecut.runtime_contract import runtime_contract_sha256; print(runtime_contract_sha256())')"
application_executable_name="$("$environment_python" -c \
    'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["macos_bundle"]["executable_name"])' \
    "$repository_root/packaging/package-spec-contract.json")"
artifact_version="$("$environment_python" -c \
    'import sys; from gazecut.beta_release import artifact_label_for_application_version; print(artifact_label_for_application_version(sys.argv[1]))' \
    "$application_version")"
dmg_name="GazeCut-$artifact_version-macos-arm64-DEVELOPMENT-UNSIGNED.dmg"
if [[ "$release_candidate" == "true" ]]; then
    [[ "$source_worktree_dirty" == "false" ]] || {
        echo "Beta candidates require a clean committed source revision." >&2
        exit 2
    }
    [[ -f "$repository_root/build/macos-opencv-lgpl/PROVENANCE.json" ]] || {
        echo "Prepare isolated LGPL OpenCV before beta packaging." >&2
        exit 2
    }
    export PYTHONPATH="$repository_root/build/macos-opencv-lgpl:$repository_root/src"
    dmg_name="GazeCut-$artifact_version-macos-arm64-UNSIGNED-BETA.dmg"
fi
if [[ "$developer_id" == "true" ]]; then
    dmg_name="GazeCut-$artifact_version-macos-arm64-DEVELOPER-ID-CANDIDATE.dmg"
fi
dmg_path="$dist_path/$dmg_name"
checksum_path="$dmg_path.sha256"

if [[ "$skip_checks" == "false" ]]; then
    "$repository_root/scripts/check-macos.sh"
    mkdir -p -- "${development_self_test%/*}"
    "$environment_python" -m gazecut \
        --self-test --self-test-report "$development_self_test"
fi

remove_project_owned_path "$repository_root/build/macos-notices"
"$environment_python" "$repository_root/scripts/collect_package_notices.py" \
    --platform macos-arm64 --destination "$repository_root/build/macos-notices"
mkdir -p "$repository_root/build/macos-notices/ffmpeg"
cp "$HOME/.local/share/gazecut-macos-media/9.0.2-gazecut1/provenance/COPYING.LGPLv2.1" \
    "$repository_root/build/macos-notices/ffmpeg/"
cp "$repository_root/third_party/licenses/"*.txt "$repository_root/build/macos-notices/"
if [[ "$release_candidate" == "true" ]]; then
    [[ -f "$repository_root/build/macos-supplemental-notices/CPython-3.12.14-LICENSE.txt" ]] || {
        echo "Prepare reviewed supplemental Mac notices before beta packaging." >&2
        exit 2
    }
    cp "$repository_root/build/macos-supplemental-notices/"* "$repository_root/build/macos-notices/"
    cp "$repository_root/build/macos-opencv-lgpl/PROVENANCE.json" \
        "$repository_root/build/macos-notices/OpenCV-FFmpeg-modifications.json"
fi
if [[ "$developer_id" == "true" ]]; then
    cp "$repository_root/packaging/macos/README-developer-id.txt" \
        "$repository_root/build/macos-notices/Developer-ID-candidate.txt"
fi

remove_project_owned_path "$work_path"
remove_project_owned_path "$application_path"
remove_project_owned_path "$dmg_root"
remove_project_owned_path "$dmg_path"
remove_project_owned_path "$checksum_path"
remove_project_owned_path "$packaged_self_test"
remove_project_owned_path "$inspection_report"
remove_project_owned_path "$build_manifest"
mkdir -p -- "$dist_path" "$work_path"

GAZECUT_MACOS_FFMPEG="$(command -v ffmpeg)"
GAZECUT_MACOS_FFPROBE="$(command -v ffprobe)"
export GAZECUT_MACOS_FFMPEG
export GAZECUT_MACOS_FFPROBE
if ! "$GAZECUT_MACOS_FFMPEG" -hide_banner -devices 2>&1 | \
    awk '$1 ~ /D/ && $2 == "avfoundation" { found=1 } END { exit !found }'; then
    echo "The selected FFmpeg runtime does not include AVFoundation capture." >&2
    exit 2
fi
"$environment_python" -m PyInstaller \
    --noconfirm \
    --clean \
    --distpath "$dist_path" \
    --workpath "$work_path" \
    "$spec_path"

application_executable="$application_path/Contents/MacOS/$application_executable_name"
[[ -x "$application_executable" ]] || {
    echo "PyInstaller did not create the GazeCut application executable." >&2
    exit 2
}

if [[ "$developer_id" == "true" ]]; then
    # LLVM's legacy executable allocation needs an exception only in the interpreter.
    # Signing the outer bundle without --deep preserves stricter nested signatures.
    codesign --force --timestamp --options runtime \
        --entitlements "$repository_root/packaging/macos/interpreter-entitlements.plist" \
        --sign "$signing_identity" "$application_path"
    "$environment_python" "$repository_root/scripts/verify_macos_signatures.py" bundle \
        --identity "$signing_identity" --path "$application_path"
fi

env -u GAZECUT_FFMPEG_DIR -u GAZECUT_MACOS_FFMPEG -u GAZECUT_MACOS_FFPROBE \
    PATH=/usr/bin:/bin QT_QPA_PLATFORM=offscreen \
    "$application_executable" --self-test --self-test-report "$packaged_self_test"

"$environment_python" - \
    "$application_path" \
    "$repository_root/packaging/package-spec-contract.json" \
    "$packaged_self_test" \
    "$inspection_report" "$release_candidate" <<'PY'
import ctypes
import json
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

from gazecut.runtime_contract import runtime_contract_sha256

application = Path(sys.argv[1]).resolve(strict=True)
contract = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
self_test = json.loads(Path(sys.argv[3]).read_text(encoding="utf-8"))
output = Path(sys.argv[4])
release_candidate = sys.argv[5] == "true"
root = application.resolve()

metadata = plistlib.loads((application / "Contents" / "Info.plist").read_bytes())
bundle = contract["macos_bundle"]
required_metadata = {
    "CFBundleIdentifier": bundle["bundle_identifier"],
    "CFBundleExecutable": bundle["executable_name"],
    "LSMinimumSystemVersion": bundle["minimum_system_version"],
}
for key, expected in required_metadata.items():
    if metadata.get(key) != expected:
        raise SystemExit(f"The app bundle has an unexpected {key}: {metadata.get(key)!r}")
for key in ("NSCameraUsageDescription", "NSMicrophoneUsageDescription"):
    if not str(metadata.get(key, "")).strip():
        raise SystemExit(f"The app bundle is missing {key}.")

files = []
mach_o_files = []
external_dependencies = []
missing_arm64 = []
retained_media = []
minimum_macos_versions = []
for path in sorted(application.rglob("*")):
    if path.is_symlink():
        resolved = path.resolve(strict=True)
        if root != resolved and root not in resolved.parents:
            raise SystemExit(f"The app bundle contains an external symlink: {path}")
        continue
    if not path.is_file():
        continue
    relative = path.relative_to(application).as_posix()
    size = path.stat().st_size
    files.append((relative, size))
    if path.suffix.lower() in {".mkv", ".mp4", ".partial"}:
        retained_media.append(relative)
    kind = subprocess.run(
        ["file", "-b", str(path)],
        check=True,
        capture_output=True,
        errors="replace",
        text=True,
    ).stdout
    if "Mach-O" not in kind:
        continue
    mach_o_files.append(relative)
    version_output = subprocess.run(
        ["xcrun", "vtool", "-show-build", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    minimum_versions = re.findall(r"\bminos\s+(\d+(?:\.\d+)+)", version_output)
    minimum_versions += re.findall(
        r"LC_VERSION_MIN_MACOSX\s+cmdsize\s+\d+\s+version\s+(\d+(?:\.\d+)+)",
        version_output,
    )
    declared_minimum = tuple(map(int, bundle["minimum_system_version"].split(".")))
    for version in minimum_versions:
        native_minimum = tuple(map(int, version.split(".")))
        if native_minimum > declared_minimum:
            raise SystemExit(f"Native runtime {relative} requires macOS {version}, above the declared minimum")
        minimum_macos_versions.append(version)
    architectures = subprocess.run(
        ["lipo", "-archs", str(path)],
        check=True,
        capture_output=True,
        errors="replace",
        text=True,
    ).stdout.split()
    if "arm64" not in architectures:
        missing_arm64.append(relative)
    dependencies = subprocess.run(
        ["otool", "-L", str(path)],
        check=True,
        capture_output=True,
        errors="replace",
        text=True,
    ).stdout.splitlines()[1:]
    for dependency_line in dependencies:
        dependency = dependency_line.strip().split(" (", 1)[0]
        if dependency.startswith("/") and not dependency.startswith(
            ("/System/Library/", "/usr/lib/")
        ):
            external_dependencies.append({"file": relative, "dependency": dependency})

if retained_media:
    raise SystemExit(f"The app bundle contains retained user media: {retained_media}")
if not mach_o_files:
    raise SystemExit("The app bundle contains no Mach-O runtime files.")
if missing_arm64:
    raise SystemExit(f"The app bundle contains binaries without arm64 support: {missing_arm64}")
if external_dependencies:
    raise SystemExit(
        "The app bundle still depends on non-system files outside the bundle: "
        + json.dumps(external_dependencies, sort_keys=True)
    )
if not all(
    self_test.get(key) is True
    for key in (
        "ready",
        "vision_runtime_ready",
        "transcription_runtime_ready",
        "transcription_inference_ready",
        "capture_process_cleaned",
    )
):
    raise SystemExit("The packaged self-test did not prove its local runtime capabilities.")
if self_test.get("runtime_contract_sha256") != runtime_contract_sha256():
    raise SystemExit("The packaged runtime does not match the shared application contract.")

report = {
    "schema_version": 1,
    "application": "GazeCut",
    "platform": "macos-arm64",
    "bundle_identifier": metadata["CFBundleIdentifier"],
    "minimum_system_version": metadata["LSMinimumSystemVersion"],
    "maximum_native_minimum_macos": max(minimum_macos_versions, key=lambda value: tuple(map(int, value.split(".")))),
    "file_count": len(files),
    "unpacked_size_bytes": sum(size for _, size in files),
    "maximum_development_app_size_bytes": bundle[
        "maximum_development_app_size_bytes"
    ],
    "mach_o_file_count": len(mach_o_files),
    "all_mach_o_files_support_arm64": True,
    "external_non_system_dependencies": [],
    "retained_user_media": [],
    "packaged_self_test": True,
    "packaged_vision_runtime": True,
    "packaged_transcription_runtime": True,
    "packaged_transcription_inference": True,
    "packaged_runtime_contract": True,
    "selected_h264_encoder": self_test["encoder"],
}
if report["unpacked_size_bytes"] > report["maximum_development_app_size_bytes"]:
    raise SystemExit("The app bundle exceeds its reviewed development size ceiling.")
if release_candidate:
    forbidden = [relative for relative, _ in files if any(
        name in relative.casefold() for name in ("libx264", "libx265", "libvidstab", "librubberband", "qtvirtualkeyboard")
    )]
    if forbidden:
        raise SystemExit(f"Excluded GPL components remain: {forbidden}")
    runtime_paths = list((application / "Contents/Frameworks").rglob("libavutil.*.dylib"))
    if len(runtime_paths) != 1:
        raise SystemExit("Expected one OpenCV FFmpeg library")
    library = ctypes.CDLL(str(runtime_paths[0]))
    library.av_version_info.restype = ctypes.c_char_p
    library.avutil_license.restype = ctypes.c_char_p
    library.avutil_configuration.restype = ctypes.c_char_p
    version = library.av_version_info().decode()
    licence = library.avutil_license().decode()
    configuration = library.avutil_configuration().decode()
    if version != "7.1.1" or "LGPL" not in licence or any(
        flag in configuration.split() for flag in ("--enable-gpl", "--enable-nonfree")
    ):
        raise SystemExit("Packaged OpenCV FFmpeg licensing check failed")
    report["opencv_ffmpeg_version"] = version
    report["opencv_ffmpeg_licence"] = licence
    report["excluded_gpl_components_absent"] = True
    report["normal_launch_physical_dispatch"] = True
output.write_text(json.dumps(report, indent=2, sort_keys=True) + os.linesep, encoding="utf-8")
PY

codesign --verify --deep --strict --verbose=2 "$application_path"
if [[ "$developer_id" == "true" ]]; then
    "$environment_python" "$repository_root/scripts/verify_macos_signatures.py" bundle \
        --identity "$signing_identity" --path "$application_path"
fi

baseline_helpers="$(pgrep -x ffmpeg || true)"
env -u GAZECUT_FFMPEG_DIR -u GAZECUT_MACOS_FFMPEG -u GAZECUT_MACOS_FFPROBE \
    PATH=/usr/bin:/bin QT_QPA_PLATFORM=offscreen \
    "$application_executable" --smoke-test
current_helpers="$(pgrep -x ffmpeg || true)"
[[ "$current_helpers" == "$baseline_helpers" ]] || {
    echo "The packaged desktop smoke left an FFmpeg helper running." >&2
    exit 2
}

mkdir -p -- "$dmg_root"
ditto "$application_path" "$dmg_root/GazeCut.app"
ln -s /Applications "$dmg_root/Applications"
cp "$repository_root/packaging/macos/README.txt" "$dmg_root/Read me.txt"
if [[ "$developer_id" == "true" ]]; then
    cp "$repository_root/packaging/macos/README-developer-id.txt" "$dmg_root/Read me.txt"
fi
hdiutil create \
    -volname "GazeCut" \
    -srcfolder "$dmg_root" \
    -ov \
    -format UDZO \
    "$dmg_path"
hdiutil verify "$dmg_path"
if [[ "$developer_id" == "true" ]]; then
    codesign --force --timestamp --sign "$signing_identity" "$dmg_path"
    "$environment_python" "$repository_root/scripts/verify_macos_signatures.py" dmg \
        --identity "$signing_identity" --path "$dmg_path"
fi

dmg_size="$(stat -f '%z' "$dmg_path")"
maximum_dmg_size="$("$environment_python" -c \
    'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["macos_bundle"]["maximum_development_dmg_size_bytes"])' \
    "$repository_root/packaging/package-spec-contract.json")"
[[ "$dmg_size" -le "$maximum_dmg_size" ]] || {
    echo "The development DMG exceeds its reviewed size ceiling." >&2
    exit 2
}
(cd -- "$dist_path" && shasum -a 256 "$dmg_name" > "$dmg_name.sha256")

build_timestamp="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
"$environment_python" - \
    "$build_manifest" "$inspection_report" "$packaged_self_test" \
    "$application_version" "$source_commit" "$runtime_contract_hash" \
    "$build_timestamp" "$python_version" "$pyinstaller_version" \
    "$dmg_name" "$dmg_size" "$(cut -d' ' -f1 "$checksum_path")" \
    "$source_worktree_dirty" "$unsigned_beta" "$developer_id" <<'PY'
import json
import os
import sys

from gazecut.package_spec_contract import package_spec_contract_sha256
from gazecut.runtime_contract import APPLICATION_ENTRYPOINT

(
    output,
    inspection_path,
    self_test_path,
    application_version,
    source_commit,
    runtime_contract_sha256,
    timestamp_utc,
    python_version,
    pyinstaller_version,
    dmg_name,
    dmg_size,
    dmg_sha256,
    source_worktree_dirty,
    unsigned_beta,
    developer_id,
) = sys.argv[1:]
inspection = json.load(open(inspection_path, encoding="utf-8"))
self_test = json.load(open(self_test_path, encoding="utf-8"))
signing_identity = os.environ.get("GAZECUT_MACOS_CODESIGN_IDENTITY") or None
manifest = {
    "schema_version": 1,
    "application": {
        "name": "GazeCut",
        "version": application_version,
        "platform": "macos-arm64",
        "package_format": (
            "PyInstaller app bundle in Developer ID signed DMG"
            if developer_id == "true" else "PyInstaller app bundle in unsigned DMG"
        ),
        "distribution_status": (
            "Developer ID candidate; notarization and exact release review pending"
            if developer_id == "true"
            else "unsigned beta candidate; exact release review pending"
            if unsigned_beta == "true"
            else "development package; release held; do not distribute"
        ),
        "source_commit": source_commit,
        "entrypoint": APPLICATION_ENTRYPOINT,
        "runtime_contract_sha256": runtime_contract_sha256,
    },
    "build": {
        "timestamp_utc": timestamp_utc,
        "python_version": python_version,
        "pyinstaller_version": pyinstaller_version,
        "native_builder": True,
        "signed_with_developer_id": developer_id == "true",
        "hardened_runtime_verified": developer_id == "true",
        "secure_timestamps_verified": developer_id == "true",
        "signing_identity": signing_identity,
        "interpreter_executable_memory_exception": developer_id == "true",
        "nested_code_executable_memory_exception": False,
        "notarized": False,
        "redistribution_reviewed": False,
        "source_worktree_dirty": source_worktree_dirty == "true",
    },
    "assets": {"package_spec_contract_sha256": package_spec_contract_sha256()},
    "media": {
        "ffmpeg_version": self_test["ffmpeg_version"],
        "ffprobe_version": self_test["ffprobe_version"],
        "h264_encoder": self_test["encoder"],
    },
    "transcription": {
        "engine": self_test["transcription_engine"],
        "engine_version": self_test["transcription_engine_version"],
        "model": self_test["transcription_model"],
        "backend": self_test["transcription_backend"],
        "backend_version": self_test["transcription_backend_version"],
        "inference_verified": self_test["transcription_inference_ready"],
    },
    "artifact": {
        "name": dmg_name,
        "size_bytes": int(dmg_size),
        "sha256": dmg_sha256,
        "retained_by_ci": False,
    },
    "validation": inspection,
    "open_gates": [
        "real Mac camera and microphone permission acceptance",
        "fresh downloaded-package physical acceptance",
        "macOS screen capture physical and permission acceptance",
        "redistributable FFmpeg and FFprobe provenance",
        "Developer ID signing and hardened runtime",
        "Apple notarization and stapling",
        "fresh clean-Mac install, upgrade, rollback, and uninstall",
        "artifact transport and human publication approval",
    ],
}
if developer_id == "true":
    manifest["open_gates"].remove("Developer ID signing and hardened runtime")
with open(output, "w", encoding="utf-8") as stream:
    json.dump(manifest, stream, indent=2, sort_keys=True)
    stream.write(os.linesep)
PY

echo "Held macOS candidate built and verified."
echo "Application: $application_path"
echo "Disk image: $dmg_path"
echo "Checksum: $checksum_path"
echo "Manifest: $build_manifest"
echo "Evidence manifest:"
cat "$build_manifest"
if [[ "$developer_id" == "true" ]]; then
    echo "Developer ID signatures verified. Apple notarization and exact release review remain required."
else
    echo "This package is unsigned and unnotarized. Exact release review is still required."
fi
