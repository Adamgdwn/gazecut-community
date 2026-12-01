#!/usr/bin/env bash

# Shared fail-closed helpers for the packaged Linux installer and uninstaller.
# This file is sourced; callers own `set -euo pipefail` and user-facing actions.

gc_die() {
    printf 'GazeCut package error: %s\n' "$1" >&2
    exit 2
}

gc_absolute_path() {
    realpath -m -- "$1"
}

gc_require_command() {
    command -v -- "$1" >/dev/null 2>&1 || gc_die "Required command '$1' was not found."
}

gc_require_linux_customer_runtime() {
    local missing=()
    local command_name

    for command_name in ffmpeg ffprobe pactl; do
        command -v -- "$command_name" >/dev/null 2>&1 || missing+=("$command_name")
    done
    if [[ ${#missing[@]} -gt 0 ]]; then
        gc_die "Linux prerequisites are missing: ${missing[*]}. On Ubuntu or Pop!_OS 24.04, run 'sudo apt-get update && sudo apt-get install ffmpeg pulseaudio-utils libegl1 python3-dbus python3-gi desktop-file-utils', then run this installer again."
    fi
}

gc_verify_package_runtime() {
    local executable="$1"
    local check_root self_test_report

    check_root="$(mktemp -d -t gazecut-install-check.XXXXXX)"
    self_test_report="$check_root/self-test.json"
    printf 'Checking local media and transcription. This can take about a minute...\n'
    if ! "$executable" --self-test --self-test-report "$self_test_report" \
        >"$check_root/self-test.stdout" 2>"$check_root/self-test.stderr"; then
        rm -rf --one-file-system -- "$check_root"
        gc_die "The package could not complete its local media and transcription check. Run '$executable --self-test' for details, repair the listed prerequisite, and try again."
    fi
    if (
        [[ ! -s "$self_test_report" ]] ||
        ! grep -Eq '"ready"[[:space:]]*:[[:space:]]*true' "$self_test_report" ||
        ! grep -Eq '"transcription_runtime_ready"[[:space:]]*:[[:space:]]*true' "$self_test_report" ||
        ! grep -Eq '"transcription_inference_ready"[[:space:]]*:[[:space:]]*true' "$self_test_report"
    ); then
        rm -rf --one-file-system -- "$check_root"
        gc_die "The package self-test did not prove its local transcription capability. Reinstall a verified GazeCut package and try again."
    fi
    printf 'Checking desktop startup...\n'
    if ! QT_QPA_PLATFORM=offscreen "$executable" --smoke-test \
        >"$check_root/smoke.stdout" 2>"$check_root/smoke.stderr"; then
        rm -rf --one-file-system -- "$check_root"
        gc_die "The GazeCut desktop runtime could not start. Install the documented Ubuntu or Pop!_OS prerequisites, then run this installer again."
    fi
    rm -rf --one-file-system -- "$check_root"
    printf 'Local media, transcription, and desktop checks passed.\n'
}

gc_assert_dedicated_applications_root() {
    local requested="$1"
    local resolved

    [[ -n "$requested" && "$requested" != *$'\n'* && "$requested" != *$'\r'* ]] ||
        gc_die "The applications directory is invalid."
    resolved="$(gc_absolute_path "$requested")"
    [[ "$resolved" != "/" && "$resolved" != "$HOME" ]] ||
        gc_die "The applications directory is too broad."
    [[ "${resolved##*/}" == "gazecut" && "${resolved%/*}" != "" ]] ||
        gc_die "The applications directory must end in a dedicated 'gazecut' folder."
    [[ ! -L "$requested" ]] || gc_die "The applications directory cannot be a link."
    printf '%s\n' "$resolved"
}

gc_assert_direct_child() {
    local parent="$1"
    local child="$2"
    local kind="$3"

    [[ "${child%/*}" == "$parent" && "$child" != "$parent" ]] ||
        gc_die "$kind must be one direct child of the GazeCut applications directory."
}

gc_load_package() {
    local requested_root="$1"
    local metadata_path hashes_path line key value
    local schema="" application="" version="" commit="" platform=""
    local transcription_runtime="" transcription_inference=""
    local schema_count=0 application_count=0 version_count=0 commit_count=0 platform_count=0
    local transcription_runtime_count=0 transcription_inference_count=0

    GC_PACKAGE_ROOT="$(gc_absolute_path "$requested_root")"
    [[ -d "$GC_PACKAGE_ROOT" && ! -L "$requested_root" && ! -L "$GC_PACKAGE_ROOT" ]] ||
        gc_die "The package root must be a regular, non-link directory."
    [[ -z "$(find "$GC_PACKAGE_ROOT" -type l -print -quit)" ]] ||
        gc_die "The package contains an unsupported filesystem link."

    metadata_path="$GC_PACKAGE_ROOT/PACKAGE_METADATA"
    hashes_path="$GC_PACKAGE_ROOT/PACKAGE_HASHES.txt"
    [[ -f "$metadata_path" && ! -L "$metadata_path" ]] ||
        gc_die "The package is missing PACKAGE_METADATA."
    [[ -f "$hashes_path" && ! -L "$hashes_path" ]] ||
        gc_die "The package is missing PACKAGE_HASHES.txt."
    [[ $(stat -c '%s' -- "$metadata_path") -le 4096 ]] ||
        gc_die "PACKAGE_METADATA is unexpectedly large."
    [[ $(stat -c '%s' -- "$hashes_path") -le 1048576 ]] ||
        gc_die "PACKAGE_HASHES.txt is unexpectedly large."

    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ "$line" == *=* && "$line" != *$'\r'* ]] ||
            gc_die "PACKAGE_METADATA is malformed."
        key="${line%%=*}"
        value="${line#*=}"
        case "$key" in
            GAZECUT_PACKAGE_SCHEMA) schema="$value"; ((schema_count += 1)) ;;
            GAZECUT_APPLICATION) application="$value"; ((application_count += 1)) ;;
            GAZECUT_VERSION) version="$value"; ((version_count += 1)) ;;
            GAZECUT_SOURCE_COMMIT) commit="$value"; ((commit_count += 1)) ;;
            GAZECUT_PLATFORM) platform="$value"; ((platform_count += 1)) ;;
            GAZECUT_TRANSCRIPTION_RUNTIME)
                transcription_runtime="$value"; ((transcription_runtime_count += 1))
                ;;
            GAZECUT_TRANSCRIPTION_INFERENCE)
                transcription_inference="$value"; ((transcription_inference_count += 1))
                ;;
            *) gc_die "PACKAGE_METADATA contains an unreviewed field." ;;
        esac
    done < "$metadata_path"

    [[ $schema_count -eq 1 && "$schema" == "2" ]] ||
        gc_die "The package schema is not supported."
    [[ $application_count -eq 1 && "$application" == "GazeCut" ]] ||
        gc_die "The package does not identify GazeCut."
    [[ $platform_count -eq 1 && "$platform" == "linux-x86_64" ]] ||
        gc_die "The package is not the reviewed Linux x86_64 build."
    [[ $transcription_runtime_count -eq 1 && "$transcription_runtime" == "verified" ]] ||
        gc_die "The package was not verified with its local transcription runtime."
    [[ $transcription_inference_count -eq 1 && "$transcription_inference" == "verified" ]] ||
        gc_die "The package was not verified with a local transcription inference."
    [[ $version_count -eq 1 && "$version" =~ ^[A-Za-z0-9][A-Za-z0-9.-]{0,63}$ ]] ||
        gc_die "The package version is unsafe."
    [[ "$version" != *..* ]] || gc_die "The package version is unsafe."
    [[ $commit_count -eq 1 && "$commit" =~ ^[0-9a-f]{40}$ ]] ||
        gc_die "The package source commit is invalid."

    # shellcheck disable=SC2034  # Exported to scripts that source this file.
    GC_VERSION="$version"
    # shellcheck disable=SC2034  # Exported to scripts that source this file.
    GC_SOURCE_COMMIT="$commit"
    # shellcheck disable=SC2034  # Exported to scripts that source this file.
    GC_INSTALL_ID="$version-${commit:0:12}"
    [[ -x "$GC_PACKAGE_ROOT/GazeCut" ]] || gc_die "The GazeCut executable is missing."
    [[ -x "$GC_PACKAGE_ROOT/Install-GazeCut.sh" ]] || gc_die "The installer is missing."
    [[ -x "$GC_PACKAGE_ROOT/Uninstall-GazeCut.sh" ]] || gc_die "The uninstaller is missing."
    [[ -f "$GC_PACKAGE_ROOT/GazeCut.desktop.in" && ! -L "$GC_PACKAGE_ROOT/GazeCut.desktop.in" ]] ||
        gc_die "The canonical desktop launcher template is missing."
    [[ -f "$GC_PACKAGE_ROOT/BUILD_MANIFEST.json" ]] || gc_die "The build manifest is missing."

    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ "$line" =~ ^[0-9a-f]{64}\ \ .+ ]] || gc_die "PACKAGE_HASHES.txt is malformed."
        value="${line:66}"
        [[ "$value" != /* && "$value" != ../* && "$value" != */../* && "$value" != *$'\n'* ]] ||
            gc_die "PACKAGE_HASHES.txt contains an unsafe path."
    done < "$hashes_path"
    (
        cd -- "$GC_PACKAGE_ROOT"
        sha256sum --quiet --check PACKAGE_HASHES.txt
    ) || gc_die "The package integrity check failed."
}

gc_launcher_is_managed() {
    local path="$1"
    [[ -f "$path" && ! -L "$path" ]] || return 1
    grep -Fqx 'X-GazeCut-Managed=true' "$path"
}

gc_launcher_matches_install() {
    local path="$1"
    local install_id="$2"
    gc_launcher_is_managed "$path" &&
        grep -Fqx "X-GazeCut-Install-Id=$install_id" "$path"
}

gc_assert_launcher_manageable() {
    local path="$1"
    local replace="$2"

    if [[ -e "$path" || -L "$path" ]]; then
        [[ "$replace" == "true" ]] || gc_launcher_is_managed "$path" ||
            gc_die "A different launcher exists at '$path'; use --replace-launchers only after review."
        [[ ! -L "$path" ]] || gc_die "A launcher path cannot be a filesystem link."
    fi
}

gc_write_launcher() {
    local path="$1"
    local template="$2"
    local executable="$3"
    local working_directory="$4"
    local icon="$5"
    local install_id="$6"
    local temporary line

    [[ -f "$template" && ! -L "$template" ]] ||
        gc_die "The canonical desktop launcher template is unavailable."
    [[ $(stat -c '%s' -- "$template") -le 65536 ]] ||
        gc_die "The canonical desktop launcher template is unexpectedly large."
    for placeholder in \
        'Exec=@EXEC@' \
        'TryExec=@TRY_EXEC@' \
        'Path=@WORKING_DIRECTORY@' \
        'Icon=@ICON@' \
        '@INSTALL_ID@'; do
        [[ $(grep -Fxc -- "$placeholder" "$template") -eq 1 ]] ||
            gc_die "The canonical desktop launcher template is malformed."
    done
    if grep -F '@' "$template" |
        grep -Fvx \
            -e 'Exec=@EXEC@' \
            -e 'TryExec=@TRY_EXEC@' \
            -e 'Path=@WORKING_DIRECTORY@' \
            -e 'Icon=@ICON@' \
            -e '@INSTALL_ID@' >/dev/null; then
        gc_die "The launcher template has an unknown field."
    fi

    mkdir -p -- "${path%/*}"
    temporary="$(mktemp --tmpdir="${path%/*}" '.gazecut-launcher.XXXXXX')"
    while IFS= read -r line || [[ -n "$line" ]]; do
        case "$line" in
            'Exec=@EXEC@') printf 'Exec="%s"\n' "${executable//\\/\\\\}" ;;
            'TryExec=@TRY_EXEC@') printf 'TryExec=%s\n' "$executable" ;;
            'Path=@WORKING_DIRECTORY@') printf 'Path=%s\n' "$working_directory" ;;
            'Icon=@ICON@') printf 'Icon=%s\n' "$icon" ;;
            '@INSTALL_ID@') printf 'X-GazeCut-Install-Id=%s\n' "$install_id" ;;
            *) printf '%s\n' "$line" ;;
        esac
    done < "$template" > "$temporary"
    chmod 0755 -- "$temporary"
    mv -f -- "$temporary" "$path"
    if command -v desktop-file-validate >/dev/null 2>&1; then
        desktop-file-validate "$path" || gc_die "The installed desktop launcher is invalid."
    fi
}
