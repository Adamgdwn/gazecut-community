#!/usr/bin/env bash

set -euo pipefail

repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
environment_python="$repository_root/.venv-package/bin/python"
spec_path="$repository_root/packaging/GazeCut-linux.spec"
work_path="$repository_root/build/pyinstaller-linux"
dist_path="$repository_root/dist"
package_root="$dist_path/GazeCut"
development_self_test="$repository_root/build/linux-development-self-test.json"
packaged_self_test="$repository_root/build/linux-packaged-self-test.json"
candidate_build=false
skip_checks=false
skip_desktop_smoke=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --candidate) candidate_build=true; shift ;;
        --skip-checks) skip_checks=true; shift ;;
        --skip-desktop-smoke) skip_desktop_smoke=true; shift ;;
        --help)
            echo "Usage: build-linux-package.sh [--candidate] [--skip-checks] [--skip-desktop-smoke]"
            echo "--candidate requires a clean tracked checkout and emits the signable filename."
            exit 0
            ;;
        *) echo "Unknown build option '$1'." >&2; exit 2 ;;
    esac
done

project_owned_path() {
    local candidate
    candidate="$(realpath -m -- "$1")"
    [[ "$candidate" == "$repository_root/"* && "$candidate" != "$repository_root" ]] || {
        echo "Refusing to modify a path outside the GazeCut repository: $candidate" >&2
        exit 2
    }
    printf '%s\n' "$candidate"
}

remove_project_owned_path() {
    local candidate
    candidate="$(project_owned_path "$1")"
    if [[ -e "$candidate" || -L "$candidate" ]]; then
        rm -rf --one-file-system -- "$candidate"
    fi
}

require_command() {
    command -v -- "$1" >/dev/null 2>&1 || {
        echo "Required packaging command '$1' was not found." >&2
        exit 2
    }
}

require_command git
require_command ffmpeg
require_command ffprobe
require_command pactl
require_command sha256sum
require_command tar

[[ "$(uname -s)" == "Linux" && "$(uname -m)" == "x86_64" ]] || {
    echo "GazeCut Linux packages must be built on x86_64 Linux." >&2
    exit 2
}
[[ -x "$environment_python" ]] || {
    echo "Run ./scripts/bootstrap-linux-package.sh before packaging." >&2
    exit 2
}

python_version="$($environment_python -c 'import platform; print(platform.python_version())')"
[[ "$python_version" == 3.12.* ]] || {
    echo "The reviewed package runtime is Python 3.12.x; found $python_version." >&2
    exit 2
}
pyinstaller_version="$($environment_python -c \
    'import importlib.metadata; print(importlib.metadata.version("pyinstaller"))')"
[[ "$pyinstaller_version" == "6.21.0" ]] || {
    echo "PyInstaller 6.21.0 is required; found $pyinstaller_version." >&2
    exit 2
}

source_commit="$(git -C "$repository_root" rev-parse HEAD)"
tracked_changes="$({
    git -C "$repository_root" diff --name-only
    git -C "$repository_root" diff --cached --name-only
} | sed '/^$/d' | sort -u)"
if [[ "$candidate_build" == "true" && -n "$tracked_changes" ]]; then
    echo "A candidate build requires a clean tracked checkout." >&2
    exit 2
fi

application_version="$($environment_python -c 'import gazecut; print(gazecut.__version__)')"
runtime_contract_hash="$($environment_python -c \
    'from gazecut.runtime_contract import runtime_contract_sha256; print(runtime_contract_sha256())')"
artifact_version="$($environment_python -c \
    'import sys; from gazecut.beta_release import artifact_label_for_application_version; print(artifact_label_for_application_version(sys.argv[1]))' \
    "$application_version")"
if [[ "$candidate_build" == "true" ]]; then
    archive_name="GazeCut-$artifact_version-linux-x86_64.tar.gz"
    distribution_status="package candidate; release held"
else
    archive_name="GazeCut-$artifact_version-linux-x86_64-LOCAL-UNSIGNED.tar.gz"
    distribution_status="local development package; release held"
    echo "Building a held local package. It is not eligible for Sigstore signing."
fi
archive_path="$dist_path/$archive_name"
checksum_path="$archive_path.sha256"

model_manifest="$repository_root/third_party/mediapipe/face-landmarker.json"
model_path="$repository_root/assets/models/face_landmarker.task"
expected_model_hash="$($environment_python -c \
    'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["sha256"])' \
    "$model_manifest")"
actual_model_hash="$(sha256sum -- "$model_path" | cut -d' ' -f1)"
[[ "$actual_model_hash" == "$expected_model_hash" ]] || {
    echo "The Face Landmarker model hash does not match its provenance manifest." >&2
    exit 2
}

whisper_model_manifest="$repository_root/third_party/openai-whisper/base-model.json"
whisper_model_path="$repository_root/assets/models/whisper-base.pt"
expected_whisper_model_hash="$($environment_python -c \
    'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["sha256"])' \
    "$whisper_model_manifest")"
actual_whisper_model_hash="$(sha256sum -- "$whisper_model_path" | cut -d' ' -f1)"
[[ "$actual_whisper_model_hash" == "$expected_whisper_model_hash" ]] || {
    echo "The Whisper base model hash does not match its provenance manifest." >&2
    exit 2
}

if [[ "$skip_checks" == "false" ]]; then
    "$repository_root/scripts/check-linux.sh"
    mkdir -p -- "${development_self_test%/*}"
    "$environment_python" -m gazecut \
        --self-test --self-test-report "$development_self_test"
fi

remove_project_owned_path "$work_path"
remove_project_owned_path "$package_root"
remove_project_owned_path "$archive_path"
remove_project_owned_path "$checksum_path"
mkdir -p -- "$dist_path" "$work_path"

"$environment_python" -m PyInstaller \
    --noconfirm \
    --clean \
    --distpath "$dist_path" \
    --workpath "$work_path" \
    "$spec_path"

executable_path="$package_root/GazeCut"
[[ -x "$executable_path" ]] || {
    echo "PyInstaller did not create dist/GazeCut/GazeCut." >&2
    exit 2
}

# PyInstaller creates relative compatibility symlinks for shared libraries. The
# downloadable package uses materialized files so neither archive extraction nor
# installation has to trust link traversal.
while IFS= read -r -d '' package_link; do
    link_target="$(realpath -e -- "$package_link")"
    [[ "$link_target" == "$package_root/"* && -f "$link_target" ]] || {
        echo "PyInstaller created a link outside the package: $package_link" >&2
        exit 2
    }
    materialized_link="$package_link.materializing"
    cp --dereference --preserve=mode,timestamps -- "$link_target" "$materialized_link"
    mv -T -- "$materialized_link" "$package_link"
done < <(find "$package_root" -type l -print0)
[[ -z "$(find "$package_root" -type l -print -quit)" ]] || {
    echo "The materialized Linux package still contains a filesystem link." >&2
    exit 2
}

# PyInstaller copies optional PySide6 modules that the desktop application does
# not import. Qt Virtual Keyboard is GPLv3-only without a commercial Qt licence.
# Remove its libraries and platform input plugin before package acceptance.
for optional_qt_file in \
    "$package_root/PySide6/Qt/lib/libQt6VirtualKeyboard.so.6" \
    "$package_root/PySide6/Qt/lib/libQt6VirtualKeyboardQml.so.6" \
    "$package_root/PySide6/Qt/plugins/platforminputcontexts/libqtvirtualkeyboardplugin.so" \
    "$package_root/libQt6VirtualKeyboard.so.6" \
    "$package_root/libQt6VirtualKeyboardQml.so.6"; do
    if [[ -e "$optional_qt_file" ]]; then
        rm -- "$optional_qt_file"
    fi
done
if find "$package_root" -iname '*virtualkeyboard*' -o -iname '*waylandcompositor*' |
    grep -q .; then
    echo "The Linux package contains a GPL-only Qt module." >&2
    exit 2
fi

cp -- "$repository_root/scripts/install-linux-package.sh" "$package_root/Install-GazeCut.sh"
cp -- "$repository_root/scripts/uninstall-linux-package.sh" "$package_root/Uninstall-GazeCut.sh"
cp -- "$repository_root/scripts/linux-package-common.sh" "$package_root/linux-package-common.sh"
cp -- \
    "$repository_root/packaging/linux/io.github.adamgdwn.gazecut.desktop.in" \
    "$package_root/GazeCut.desktop.in"
chmod 0755 -- \
    "$package_root/Install-GazeCut.sh" \
    "$package_root/Uninstall-GazeCut.sh" \
    "$package_root/linux-package-common.sh"

license_root="$package_root/licenses"
mkdir -p -- "$license_root"
cp -- "$repository_root/THIRD_PARTY_NOTICES.md" "$license_root/THIRD_PARTY_NOTICES.md"
for license_name in GPL-3.0.txt LGPL-2.1.txt LGPL-3.0.txt; do
    cp -- "$repository_root/third_party/licenses/$license_name" "$license_root/$license_name"
done
"$environment_python" "$repository_root/scripts/collect_package_notices.py" \
    --platform linux-x86_64 --destination "$license_root/python"

"$executable_path" --self-test --self-test-report "$packaged_self_test"
packaged_ready="$($environment_python -c \
    'import json,sys; report=json.load(open(sys.argv[1], encoding="utf-8")); print("true" if report["ready"] else "false")' \
    "$packaged_self_test")"
packaged_vision_ready="$($environment_python -c \
    'import json,sys; report=json.load(open(sys.argv[1], encoding="utf-8")); print("true" if report["vision_runtime_ready"] else "false")' \
    "$packaged_self_test")"
packaged_transcription_ready="$($environment_python -c \
    'import json,sys; report=json.load(open(sys.argv[1], encoding="utf-8")); print("true" if report["transcription_runtime_ready"] else "false")' \
    "$packaged_self_test")"
packaged_transcription_inference_ready="$($environment_python -c \
    'import json,sys; report=json.load(open(sys.argv[1], encoding="utf-8")); print("true" if report["transcription_inference_ready"] else "false")' \
    "$packaged_self_test")"
packaged_sampled_shots="$($environment_python -c \
    'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["sampled_shots"])' \
    "$packaged_self_test")"
packaged_runtime_contract_hash="$($environment_python -c \
    'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["runtime_contract_sha256"])' \
    "$packaged_self_test")"
[[ \
    "$packaged_ready" == "true" && \
    "$packaged_vision_ready" == "true" && \
    "$packaged_transcription_ready" == "true" && \
    "$packaged_transcription_inference_ready" == "true" \
]] || {
    echo "The packaged self-test did not prove local vision and transcription inference." >&2
    exit 2
}
[[ "$packaged_runtime_contract_hash" == "$runtime_contract_hash" ]] || {
    echo "The packaged runtime contract does not match the build checkout." >&2
    exit 2
}

desktop_smoke_passed=false
if [[ "$skip_desktop_smoke" == "false" ]]; then
    baseline_helpers="$(pgrep -x ffmpeg || true)"
    QT_QPA_PLATFORM=offscreen "$executable_path" --smoke-test
    current_helpers="$(pgrep -x ffmpeg || true)"
    [[ "$current_helpers" == "$baseline_helpers" ]] || {
        echo "The packaged desktop smoke left an owned FFmpeg helper." >&2
        exit 2
    }
    desktop_smoke_passed=true
fi

if find "$package_root" -type f \( -name '*.mkv' -o -name '*.mp4' -o -name '*.partial' \) -print -quit |
    grep -q .; then
    echo "The package unexpectedly contains retained user media." >&2
    exit 2
fi
if find "$package_root" -type f \( -iname 'ffmpeg' -o -iname 'ffprobe' \) -print -quit |
    grep -q .; then
    echo "The Linux package unexpectedly bundles FFmpeg or FFprobe." >&2
    exit 2
fi

cat > "$package_root/PACKAGE_METADATA" <<EOF
GAZECUT_PACKAGE_SCHEMA=2
GAZECUT_APPLICATION=GazeCut
GAZECUT_VERSION=$application_version
GAZECUT_SOURCE_COMMIT=$source_commit
GAZECUT_PLATFORM=linux-x86_64
GAZECUT_TRANSCRIPTION_RUNTIME=verified
GAZECUT_TRANSCRIPTION_INFERENCE=verified
EOF

build_timestamp="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
gazecut_hash="$(sha256sum -- "$executable_path" | cut -d' ' -f1)"
installer_hash="$(sha256sum -- "$package_root/Install-GazeCut.sh" | cut -d' ' -f1)"
uninstaller_hash="$(sha256sum -- "$package_root/Uninstall-GazeCut.sh" | cut -d' ' -f1)"
helper_hash="$(sha256sum -- "$package_root/linux-package-common.sh" | cut -d' ' -f1)"
launcher_template_hash="$(sha256sum -- "$package_root/GazeCut.desktop.in" | cut -d' ' -f1)"
spec_contract_hash="$(sha256sum -- \
    "$package_root/packaging/package-spec-contract.json" | cut -d' ' -f1)"
notices_hash="$(sha256sum -- "$license_root/THIRD_PARTY_NOTICES.md" | cut -d' ' -f1)"
model_package_hash="$(sha256sum -- "$package_root/assets/models/face_landmarker.task" | cut -d' ' -f1)"
whisper_model_package_hash="$(sha256sum -- "$package_root/assets/models/whisper-base.pt" | cut -d' ' -f1)"

write_build_manifest() {
    local lifecycle_passed="$1"
    "$environment_python" - \
        "$package_root/BUILD_MANIFEST.json" \
        "$application_version" "$source_commit" "$runtime_contract_hash" "$distribution_status" \
        "$build_timestamp" "$python_version" "$pyinstaller_version" \
        "$gazecut_hash" "$model_package_hash" "$whisper_model_package_hash" \
        "$installer_hash" "$uninstaller_hash" \
        "$helper_hash" "$launcher_template_hash" "$spec_contract_hash" "$notices_hash" \
        "$packaged_sampled_shots" "$desktop_smoke_passed" "$lifecycle_passed" \
        "$skip_checks" "$packaged_self_test" <<'PY'
import json
import sys

(
    output,
    application_version,
    source_commit,
    runtime_contract_hash,
    distribution_status,
    build_timestamp,
    python_version,
    pyinstaller_version,
    gazecut_hash,
    model_hash,
    whisper_model_hash,
    installer_hash,
    uninstaller_hash,
    helper_hash,
    launcher_template_hash,
    spec_contract_hash,
    notices_hash,
    sampled_shots,
    desktop_smoke,
    lifecycle,
    skipped_checks,
    self_test_path,
) = sys.argv[1:]
self_test = json.load(open(self_test_path, encoding="utf-8"))
manifest = {
    "schema_version": 2,
    "application": {
        "name": "GazeCut",
        "version": application_version,
        "platform": "linux-x86_64",
        "package_format": "PyInstaller one-folder",
        "distribution_status": distribution_status,
        "source_commit": source_commit,
        "entrypoint": "gazecut.__main__",
        "runtime_contract_sha256": runtime_contract_hash,
    },
    "build": {
        "timestamp_utc": build_timestamp,
        "python_version": python_version,
        "pyinstaller_version": pyinstaller_version,
    },
    "transcription": {
        "engine": self_test["transcription_engine"],
        "engine_version": self_test["transcription_engine_version"],
        "model": self_test["transcription_model"],
        "backend": self_test["transcription_backend"],
        "backend_version": self_test["transcription_backend_version"],
        "inference_verified": self_test["transcription_inference_ready"],
    },
    "assets": {
        "gazecut_exe_sha256": gazecut_hash,
        "face_landmarker_sha256": model_hash,
        "whisper_base_model_sha256": whisper_model_hash,
        "linux_installer_sha256": installer_hash,
        "linux_uninstaller_sha256": uninstaller_hash,
        "linux_lifecycle_helper_sha256": helper_hash,
        "linux_launcher_template_sha256": launcher_template_hash,
        "package_spec_contract_sha256": spec_contract_hash,
        "notices_sha256": notices_hash,
    },
    "provenance": {
        "ffmpeg_manifest": "third_party/ffmpeg/linux-system.json",
        "mediapipe_manifest": "third_party/mediapipe/linux-x86_64.json",
        "face_model_manifest": "third_party/mediapipe/face-landmarker.json",
        "whisper_model_manifest": "third_party/openai-whisper/base-model.json",
        "pyinstaller_manifest": "third_party/pyinstaller/linux-x86_64.json",
        "pyside6_manifest": "third_party/pyside6/linux-x86_64.json",
        "notices": "licenses/THIRD_PARTY_NOTICES.md",
        "gpl_3_license": "licenses/GPL-3.0.txt",
        "lgpl_2_1_license": "licenses/LGPL-2.1.txt",
        "lgpl_3_license": "licenses/LGPL-3.0.txt",
    },
    "validation": {
        "repository_checks": skipped_checks == "false",
        "development_self_test": skipped_checks == "false",
        "packaged_self_test": True,
        "packaged_vision_runtime": True,
        "packaged_transcription_runtime": True,
        "packaged_transcription_inference": self_test["transcription_inference_ready"],
        "packaged_sampled_shots": int(sampled_shots),
        "packaged_desktop_smoke": desktop_smoke == "true",
        "packaged_lifecycle": lifecycle == "true",
        "packaged_runtime_contract": True,
        "retained_user_media_scan": "pass",
        "system_ffmpeg_not_bundled": True,
    },
}
with open(output, "w", encoding="utf-8") as stream:
    json.dump(manifest, stream, indent=2, sort_keys=True)
    stream.write("\n")
PY
}

write_package_hashes() {
    (
        cd -- "$package_root"
        find . -type f ! -name 'PACKAGE_HASHES.txt' -printf '%P\0' |
            sort -z |
            xargs -0 sha256sum -- > PACKAGE_HASHES.txt
    )
}

write_build_manifest false
write_package_hashes
"$repository_root/scripts/test-linux-package-lifecycle.sh" "$package_root"
write_build_manifest true
write_package_hashes

source_epoch="$(git -C "$repository_root" show -s --format=%ct "$source_commit")"
tar \
    --sort=name \
    --mtime="@$source_epoch" \
    --owner=0 \
    --group=0 \
    --numeric-owner \
    -czf "$archive_path" \
    -C "$package_root" \
    .
archive_hash="$(sha256sum -- "$archive_path" | cut -d' ' -f1)"
printf '%s  %s\n' "$archive_hash" "$archive_name" > "$checksum_path"

echo "GazeCut Linux package created: $package_root"
echo "Archive: $archive_path"
echo "SHA-256: $archive_hash"
if [[ "$candidate_build" == "false" ]]; then
    echo "Trust status: local unsigned build; do not distribute."
fi
