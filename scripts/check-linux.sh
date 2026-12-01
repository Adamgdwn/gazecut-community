#!/usr/bin/env bash

set -uo pipefail

repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
environment_python="$repository_root/.venv/bin/python"
overall_status=0

if [[ -z "${DISPLAY:-}" && -z "${WAYLAND_DISPLAY:-}" ]]; then
    export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-offscreen}"
fi
if [[ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ]]; then
    exec "$repository_root/scripts/run-linux-ci-session.sh" "$0" "$@"
fi

if [[ ! -x "$environment_python" ]]; then
    echo "Run ./scripts/bootstrap-linux.sh before Linux validation." >&2
    exit 2
fi

run_gate() {
    local label="$1"
    shift
    echo "==> $label"
    if "$@"; then
        echo "PASS: $label"
    else
        local status=$?
        echo "FAIL: $label (exit $status)" >&2
        overall_status=1
    fi
}

validate_offline_vision() {
    local trace_path
    if ! command -v strace >/dev/null 2>&1; then
        echo "strace is required for the Linux offline vision network gate." >&2
        return 2
    fi
    trace_path="$(mktemp --tmpdir gazecut-vision-network.XXXXXX)" || return
    strace -f -qq -e trace=network -o "$trace_path" \
        "$environment_python" "$repository_root/scripts/vision-smoke.py"
    local status=$?
    if [[ $status -ne 0 ]]; then
        rm -f -- "$trace_path"
        return "$status"
    fi
    if grep -Eq 'socket\(AF_INET6?|connect\([^,]+, \{sa_family=AF_INET6?' "$trace_path"; then
        echo "Vision runtime attempted an internet-capable socket operation." >&2
        rm -f -- "$trace_path"
        return 1
    fi
    rm -f -- "$trace_path"
    echo "Vision runtime network gate passed: no AF_INET or AF_INET6 socket observed."
}

validate_installed_launcher() {
    local data_home desktop_entry
    data_home="${XDG_DATA_HOME:-${HOME:?HOME is required}/.local/share}"
    desktop_entry="$data_home/applications/io.github.adamgdwn.gazecut.desktop"
    if [[ ! -f "$desktop_entry" ]]; then
        echo "SKIP: editable Linux desktop launcher is not installed for this user."
        return 0
    fi
    "$repository_root/scripts/install-linux-launcher.sh" --check
}

run_linux_tests() {
    (
        cd -- "$repository_root" || return
        # Keep the synthetic desktop and unit suites in fresh Python processes.
        # Qt and D-Bus lifecycle state from the desktop smoke test must not leak
        # into the later desktop unit tests on either a workstation or CI.
        # Run every suite even when an earlier one fails. Stopping at the first
        # failure meant tests/unit was never reached, so a red run reported one
        # suite at a time and hid the rest.
        suite_status=0
        "$environment_python" -m pytest --continue-on-collection-errors \
            tests/integration tests/linux tests/macos \
            --ignore=tests/linux/test_linux_synthetic_desktop.py || suite_status=1
        "$environment_python" -m pytest --continue-on-collection-errors \
            tests/linux/test_linux_synthetic_desktop.py || suite_status=1
        "$environment_python" -m pytest --continue-on-collection-errors \
            tests/unit || suite_status=1
        return "$suite_status"
    )
}

scan_secrets() {
    local scanner="$repository_root/.venv/bin/detect-secrets-hook"
    local -a scan_files=()
    if [[ ! -x "$scanner" ]]; then
        echo "detect-secrets-hook is missing from the project virtual environment." >&2
        return 2
    fi
    mapfile -d '' -t scan_files < <(
        git -C "$repository_root" ls-files --cached --others --exclude-standard -z |
            while IFS= read -r -d '' path; do
                if [[ "$path" != ".secrets.baseline" ]]; then
                    printf '%s\0' "$path"
                fi
            done
    )
    (
        cd -- "$repository_root" || return
        "$scanner" --baseline .secrets.baseline "${scan_files[@]}"
    )
}

snapshot_ffmpeg_processes() {
    if command -v pgrep >/dev/null 2>&1; then
        pgrep -x ffmpeg 2>/dev/null || true
    fi
}

validate_process_cleanup() {
    local -a current_processes=()
    local process_id baseline_id found
    mapfile -t current_processes < <(snapshot_ffmpeg_processes)
    for process_id in "${current_processes[@]}"; do
        found=0
        for baseline_id in "${baseline_ffmpeg_processes[@]}"; do
            if [[ "$process_id" == "$baseline_id" ]]; then
                found=1
                break
            fi
        done
        if [[ $found -eq 0 ]]; then
            echo "A new FFmpeg process remains after validation (PID $process_id)." >&2
            return 1
        fi
    done
    echo "No new FFmpeg process remains after validation."
}

declare -a baseline_ffmpeg_processes=()
mapfile -t baseline_ffmpeg_processes < <(snapshot_ffmpeg_processes)

run_gate "Ruff lint" "$environment_python" -m ruff check "$repository_root"
run_gate "Ruff format" "$environment_python" -m ruff format --check \
    "$repository_root/src" "$repository_root/tests" "$repository_root/scripts"
run_gate "Linux test suite" run_linux_tests
run_gate "Offline vision runtime" validate_offline_vision
run_gate "Installed launcher validation" validate_installed_launcher
run_gate "Secret scan" scan_secrets
# Private operational governance is reviewed separately from this public source tree.
run_gate "Python dependency integrity" "$environment_python" -m pip check
run_gate "Owned media-process cleanup" validate_process_cleanup

if [[ $overall_status -ne 0 ]]; then
    echo "Linux validation has one or more failing gates." >&2
    exit "$overall_status"
fi
echo "Linux validation passed."
