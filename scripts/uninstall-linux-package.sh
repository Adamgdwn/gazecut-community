#!/usr/bin/env bash

set -euo pipefail

script_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091  # The packaged helper is resolved beside this script.
source "$script_root/linux-package-common.sh"

gc_require_command realpath
gc_require_command sha256sum
gc_require_command find

data_home="${XDG_DATA_HOME:-${HOME:?HOME is required}/.local/share}"
package_root="$script_root"
applications_root="$data_home/gazecut"
desktop_entry_root="$data_home/applications"
desktop_directory="${XDG_DESKTOP_DIR:-$HOME/Desktop}"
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
        --what-if) what_if=true; shift ;;
        --help)
            echo "Usage: Uninstall-GazeCut.sh [--what-if]"
            exit 0
            ;;
        *) gc_die "Unknown uninstaller option '$1'." ;;
    esac
done

gc_load_package "$package_root"
requested_install_id="$GC_INSTALL_ID"
applications_path="$(gc_assert_dedicated_applications_root "$applications_root")"
install_directory="$applications_path/$requested_install_id"
gc_assert_direct_child "$applications_path" "$install_directory" "The installation directory"
[[ -d "$install_directory" && ! -L "$install_directory" ]] ||
    gc_die "That exact GazeCut build is not installed."

source_hash="$(sha256sum -- "$GC_PACKAGE_ROOT/PACKAGE_HASHES.txt" | cut -d' ' -f1)"
gc_load_package "$install_directory"
[[ "$GC_INSTALL_ID" == "$requested_install_id" ]] ||
    gc_die "The installed package identity does not match this uninstaller."
installed_hash="$(sha256sum -- "$install_directory/PACKAGE_HASHES.txt" | cut -d' ' -f1)"
[[ "$source_hash" == "$installed_hash" ]] ||
    gc_die "This uninstaller does not match the installed package."

application_launcher="$(gc_absolute_path "$desktop_entry_root")/io.github.adamgdwn.gazecut.desktop"
desktop_launcher="$(gc_absolute_path "$desktop_directory")/GazeCut.desktop"

if [[ "$what_if" == "true" ]]; then
    printf 'Would uninstall GazeCut %s from %s\n' "$GC_VERSION" "$install_directory"
    gc_launcher_matches_install "$application_launcher" "$requested_install_id" &&
        printf 'Would remove managed launcher %s\n' "$application_launcher"
    gc_launcher_matches_install "$desktop_launcher" "$requested_install_id" &&
        printf 'Would remove managed launcher %s\n' "$desktop_launcher"
    exit 0
fi

if gc_launcher_matches_install "$application_launcher" "$requested_install_id"; then
    rm -- "$application_launcher"
fi
if gc_launcher_matches_install "$desktop_launcher" "$requested_install_id"; then
    rm -- "$desktop_launcher"
fi

gc_assert_direct_child "$applications_path" "$install_directory" "The installation directory"
rm -rf --one-file-system -- "$install_directory"
printf 'GazeCut %s (%s) was uninstalled.\n' "$GC_VERSION" "${GC_SOURCE_COMMIT:0:12}"
printf 'Recordings, settings, cache, and other user data were preserved.\n'
