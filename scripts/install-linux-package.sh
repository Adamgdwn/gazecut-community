#!/usr/bin/env bash

set -euo pipefail

script_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091  # The packaged helper is resolved beside this script.
source "$script_root/linux-package-common.sh"

gc_require_command realpath
gc_require_command sha256sum
gc_require_command find
gc_require_command mktemp
gc_require_command grep

data_home="${XDG_DATA_HOME:-${HOME:?HOME is required}/.local/share}"
package_root="$script_root"
applications_root="$data_home/gazecut"
desktop_entry_root="$data_home/applications"
desktop_directory="${XDG_DESKTOP_DIR:-$HOME/Desktop}"
desktop_shortcut=true
replace_launchers=false
what_if=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --package-root|--applications-root|--desktop-entry-root|--desktop-directory)
            [[ $# -ge 2 ]] || gc_die "Option '$1' requires a value."
            case "$1" in
                --package-root) package_root="$2" ;;
                --applications-root) applications_root="$2" ;;
                --desktop-entry-root) desktop_entry_root="$2" ;;
                --desktop-directory) desktop_directory="$2" ;;
            esac
            shift 2
            ;;
        --no-desktop-shortcut) desktop_shortcut=false; shift ;;
        --replace-launchers) replace_launchers=true; shift ;;
        --what-if) what_if=true; shift ;;
        --help)
            echo "Usage: Install-GazeCut.sh [--no-desktop-shortcut] [--replace-launchers] [--what-if]"
            exit 0
            ;;
        *) gc_die "Unknown installer option '$1'." ;;
    esac
done

gc_require_linux_customer_runtime
gc_load_package "$package_root"
applications_path="$(gc_assert_dedicated_applications_root "$applications_root")"
install_directory="$applications_path/$GC_INSTALL_ID"
gc_assert_direct_child "$applications_path" "$install_directory" "The installation directory"

desktop_entry_root="$(gc_absolute_path "$desktop_entry_root")"
[[ "$desktop_entry_root" != "/" && "$desktop_entry_root" != "$HOME" ]] ||
    gc_die "The desktop-entry directory is too broad."
[[ ! -L "$desktop_entry_root" ]] || gc_die "The desktop-entry directory cannot be a link."
application_launcher="$desktop_entry_root/io.github.adamgdwn.gazecut.desktop"
gc_assert_launcher_manageable "$application_launcher" "$replace_launchers"

desktop_launcher=""
if [[ "$desktop_shortcut" == "true" ]]; then
    desktop_directory="$(gc_absolute_path "$desktop_directory")"
    [[ "$desktop_directory" != "/" && "$desktop_directory" != "$HOME" ]] ||
        gc_die "The desktop directory is too broad."
    [[ ! -L "$desktop_directory" ]] || gc_die "The desktop directory cannot be a link."
    desktop_launcher="$desktop_directory/GazeCut.desktop"
    gc_assert_launcher_manageable "$desktop_launcher" "$replace_launchers"
fi

if [[ "$what_if" == "true" ]]; then
    printf 'Would install GazeCut %s from commit %s into %s\n' \
        "$GC_VERSION" "${GC_SOURCE_COMMIT:0:12}" "$install_directory"
    printf 'Would manage launcher %s\n' "$application_launcher"
    [[ -z "$desktop_launcher" ]] || printf 'Would manage launcher %s\n' "$desktop_launcher"
    exit 0
fi

gc_verify_package_runtime "$GC_PACKAGE_ROOT/GazeCut"

mkdir -p -- "$applications_path"
if [[ -e "$install_directory" || -L "$install_directory" ]]; then
    [[ -d "$install_directory" && ! -L "$install_directory" ]] ||
        gc_die "The versioned installation path is not a regular directory."
    source_hash="$(sha256sum -- "$GC_PACKAGE_ROOT/PACKAGE_HASHES.txt" | cut -d' ' -f1)"
    gc_load_package "$install_directory"
    [[ "$GC_INSTALL_ID" == "${install_directory##*/}" ]] ||
        gc_die "The existing installation has mismatched package identity."
    installed_hash="$(sha256sum -- "$install_directory/PACKAGE_HASHES.txt" | cut -d' ' -f1)"
    [[ "$source_hash" == "$installed_hash" ]] ||
        gc_die "A different build already uses this installation identity."
else
    staging_directory="$(mktemp -d "$applications_path/.installing-$GC_INSTALL_ID.XXXXXX")"
    gc_assert_direct_child "$applications_path" "$staging_directory" "The staging directory"
    cleanup_staging() {
        if [[ -n "${staging_directory:-}" && -d "$staging_directory" ]]; then
            rm -rf --one-file-system -- "$staging_directory"
        fi
    }
    trap cleanup_staging EXIT
    cp -a -- "$GC_PACKAGE_ROOT/." "$staging_directory/"
    gc_load_package "$staging_directory"
    [[ "$GC_INSTALL_ID" == "${install_directory##*/}" ]] ||
        gc_die "The staged package identity changed unexpectedly."
    mv -- "$staging_directory" "$install_directory"
    staging_directory=""
    trap - EXIT
fi

installed_executable="$install_directory/GazeCut"
installed_icon="$install_directory/assets/gazecut-icon.png"
launcher_template="$install_directory/GazeCut.desktop.in"
gc_write_launcher \
    "$application_launcher" "$launcher_template" "$installed_executable" "$install_directory" \
    "$installed_icon" "$GC_INSTALL_ID"
if [[ -n "$desktop_launcher" ]]; then
    mkdir -p -- "$desktop_directory"
    gc_write_launcher \
        "$desktop_launcher" "$launcher_template" "$installed_executable" "$install_directory" \
        "$installed_icon" "$GC_INSTALL_ID"
fi

printf 'GazeCut %s installed from commit %s.\n' "$GC_VERSION" "${GC_SOURCE_COMMIT:0:12}"
printf 'Application launcher: %s\n' "$application_launcher"
printf 'Recordings and settings remain outside the versioned installation directory.\n'
