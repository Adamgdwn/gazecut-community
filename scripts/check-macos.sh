#!/usr/bin/env bash

set -uo pipefail

repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
environment_python="$repository_root/.venv/bin/python"
overall_status=0

if [[ ! -x "$environment_python" ]]; then
    echo "Run ./scripts/bootstrap-macos.sh before macOS validation." >&2
    exit 2
fi
if [[ "$("$environment_python" -c 'import sys; print(sys.platform)')" != "darwin" ]]; then
    echo "The macOS checker must run from an Apple Silicon macOS environment." >&2
    exit 2
fi
if [[ "$("$environment_python" -c 'import platform; print(platform.machine())')" != "arm64" ]]; then
    echo "The first GazeCut Mac target requires an Apple Silicon Python runtime." >&2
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

run_macos_tests() {
    (
        cd -- "$repository_root" || return
        QT_QPA_PLATFORM=offscreen "$environment_python" -m pytest --continue-on-collection-errors
    )
}

validate_offline_vision() {
    local sandbox_profile
    if ! command -v sandbox-exec >/dev/null 2>&1; then
        echo "sandbox-exec is required for the macOS network-denied vision gate." >&2
        return 2
    fi
    sandbox_profile='(version 1) (allow default) (deny network*)'
    sandbox-exec -p "$sandbox_profile" \
        "$environment_python" "$repository_root/scripts/vision-smoke.py"
    local status=$?
    if [[ $status -ne 0 ]]; then
        return "$status"
    fi
    echo "Vision runtime completed with macOS network access denied."
}

scan_secrets() {
    local scanner="$repository_root/.venv/bin/detect-secrets-hook"
    local -a scan_files=()
    if [[ ! -x "$scanner" ]]; then
        echo "detect-secrets-hook is missing from the project virtual environment." >&2
        return 2
    fi
    while IFS= read -r -d '' path; do
        if [[ "$path" != ".secrets.baseline" ]]; then
            scan_files+=("$path")
        fi
    done < <(git -C "$repository_root" ls-files --cached --others --exclude-standard -z)
    (
        cd -- "$repository_root" || return
        "$scanner" --baseline .secrets.baseline "${scan_files[@]}"
    )
}

snapshot_ffmpeg_processes() {
    pgrep -x ffmpeg 2>/dev/null || true
}

validate_process_cleanup() {
    local process_id
    while IFS= read -r process_id; do
        if [[ -z "$process_id" ]]; then
            continue
        fi
        if ! grep -Fqx -- "$process_id" <<<"$baseline_ffmpeg_processes"; then
            echo "A new FFmpeg process remains after validation (PID $process_id)." >&2
            return 1
        fi
    done < <(snapshot_ffmpeg_processes)
    echo "No new FFmpeg process remains after validation."
}

baseline_ffmpeg_processes="$(snapshot_ffmpeg_processes)"

run_gate "Ruff lint" "$environment_python" -m ruff check "$repository_root"
run_gate "Ruff format" "$environment_python" -m ruff format --check \
    "$repository_root/src" "$repository_root/tests" "$repository_root/scripts"
run_gate "Mac icon provenance" "$environment_python" \
    "$repository_root/scripts/build-macos-icon.py" --check
run_gate "macOS test suite" run_macos_tests
run_gate "Network-denied vision runtime" validate_offline_vision
run_gate "Synthetic record/render self-test" "$environment_python" -m gazecut --self-test
run_gate "Secret scan" scan_secrets
# Private operational governance is reviewed separately from this public source tree.
run_gate "Python dependency integrity" "$environment_python" -m pip check
run_gate "Owned media-process cleanup" validate_process_cleanup

if [[ $overall_status -ne 0 ]]; then
    echo "macOS validation has one or more failing gates." >&2
    exit "$overall_status"
fi
echo "macOS validation passed."
