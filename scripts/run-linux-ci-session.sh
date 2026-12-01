#!/usr/bin/env bash

set -euo pipefail

script_directory="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
service_python="${GAZECUT_CI_SERVICE_PYTHON:-/usr/bin/python3}"

if [[ "${1:-}" != "--inside-session" ]]; then
    [[ $# -gt 0 ]] || {
        echo "Usage: run-linux-ci-session.sh COMMAND [ARGUMENT ...]" >&2
        exit 2
    }
    exec dbus-run-session -- bash "$0" --inside-session "$@"
fi

shift
[[ $# -gt 0 ]] || {
    echo "A command is required inside the isolated CI session." >&2
    exit 2
}
[[ -x "$service_python" ]] || {
    echo "The CI ScreenSaver service Python is unavailable: $service_python" >&2
    exit 2
}

ready_path="$(mktemp --tmpdir gazecut-ci-screensaver.XXXXXX)"
rm -f -- "$ready_path"
"$service_python" "$script_directory/linux-ci-screensaver.py" "$ready_path" &
service_pid=$!

cleanup() {
    kill "$service_pid" 2>/dev/null || true
    wait "$service_pid" 2>/dev/null || true
    rm -f -- "$ready_path"
}
trap cleanup EXIT INT TERM

for _attempt in {1..100}; do
    if [[ -f "$ready_path" ]]; then
        exec_status=0
        "$@" || exec_status=$?
        exit "$exec_status"
    fi
    if ! kill -0 "$service_pid" 2>/dev/null; then
        echo "The isolated CI ScreenSaver service exited before becoming ready." >&2
        exit 2
    fi
    sleep 0.05
done

echo "The isolated CI ScreenSaver service did not become ready." >&2
exit 2
