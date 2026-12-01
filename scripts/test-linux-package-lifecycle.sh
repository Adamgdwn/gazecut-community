#!/usr/bin/env bash

set -euo pipefail

repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
package_root="${1:-$repository_root/dist/GazeCut}"

[[ -d "$package_root" && ! -L "$package_root" ]] || {
    echo "A regular packaged GazeCut directory is required." >&2
    exit 2
}

test_root="$(mktemp -d -t gazecut-linux-lifecycle.XXXXXX)"
cleanup() {
    rm -rf --one-file-system -- "$test_root"
}
trap cleanup EXIT

test_home="$test_root/home"
test_data="$test_home/.local/share"
test_desktop="$test_home/Desktop"
applications_root="$test_data/gazecut"
desktop_entry_root="$test_data/applications"
mkdir -p -- "$test_home/.config/gazecut" "$test_home/Videos/GazeCut" "$test_desktop"
printf '%s\n' preserve > "$test_home/.config/gazecut/settings.json"
printf '%s\n' preserve > "$test_home/Videos/GazeCut/keep.mp4"

common_arguments=(
    --applications-root "$applications_root"
    --desktop-entry-root "$desktop_entry_root"
    --desktop-directory "$test_desktop"
)
export HOME="$test_home"
export XDG_DATA_HOME="$test_data"
export XDG_DESKTOP_DIR="$test_desktop"

preflight_bin="$test_root/preflight-bin"
mkdir -p -- "$preflight_bin"
for command_name in dirname realpath sha256sum find mktemp grep ffmpeg ffprobe; do
    ln -s -- "$(command -v -- "$command_name")" "$preflight_bin/$command_name"
done
set +e
PATH="$preflight_bin" /bin/bash "$package_root/Install-GazeCut.sh" \
    "${common_arguments[@]}" --what-if 2>"$test_root/missing-prerequisite.stderr"
preflight_status=$?
set -e
[[ $preflight_status -eq 2 ]] || {
    echo "The installer did not reject a missing Linux runtime prerequisite." >&2
    exit 2
}
grep -Fq "Linux prerequisites are missing: pactl" "$test_root/missing-prerequisite.stderr"
[[ ! -e "$applications_root" ]] || {
    echo "A failed prerequisite check changed the installation directory." >&2
    exit 2
}

"$package_root/Install-GazeCut.sh" "${common_arguments[@]}" --what-if >/dev/null
[[ ! -e "$applications_root" ]] || {
    echo "The installer what-if path changed the filesystem." >&2
    exit 2
}

"$package_root/Install-GazeCut.sh" "${common_arguments[@]}" >/dev/null
application_launcher="$desktop_entry_root/io.github.adamgdwn.gazecut.desktop"
desktop_launcher="$test_desktop/GazeCut.desktop"
grep -Fqx 'X-GazeCut-Managed=true' "$application_launcher"
grep -Fqx 'X-GazeCut-Managed=true' "$desktop_launcher"

installed_directory="$(find "$applications_root" -mindepth 1 -maxdepth 1 -type d -print -quit)"
[[ -n "$installed_directory" && -x "$installed_directory/GazeCut" ]] || {
    echo "The lifecycle test did not create the versioned installation." >&2
    exit 2
}
"$installed_directory/Install-GazeCut.sh" "${common_arguments[@]}" >/dev/null

"$package_root/Uninstall-GazeCut.sh" "${common_arguments[@]}" --what-if >/dev/null
[[ -d "$installed_directory" ]] || {
    echo "The uninstaller what-if path removed the installation." >&2
    exit 2
}
"$package_root/Uninstall-GazeCut.sh" "${common_arguments[@]}" >/dev/null

[[ ! -e "$installed_directory" && ! -e "$application_launcher" && ! -e "$desktop_launcher" ]] || {
    echo "The exact uninstall left package-owned files or launchers." >&2
    exit 2
}
[[ "$(<"$test_home/.config/gazecut/settings.json")" == "preserve" ]] || {
    echo "The exact uninstall changed settings." >&2
    exit 2
}
[[ "$(<"$test_home/Videos/GazeCut/keep.mp4")" == "preserve" ]] || {
    echo "The exact uninstall changed user media." >&2
    exit 2
}

echo "Linux package lifecycle passed."
