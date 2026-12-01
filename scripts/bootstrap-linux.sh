#!/usr/bin/env bash

set -euo pipefail

repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
virtual_environment="$repository_root/.venv"
python_command="${1:-python3.12}"

if [[ $# -gt 1 ]]; then
    echo "Usage: scripts/bootstrap-linux.sh [python-3.12-command]" >&2
    exit 2
fi

if ! command -v -- "$python_command" >/dev/null 2>&1; then
    echo "GazeCut requires a CPython 3.12 interpreter; '$python_command' was not found." >&2
    exit 2
fi

host_platform="$("$python_command" -c 'import sys; print(sys.platform)')"
host_architecture="$("$python_command" -c 'import platform; print(platform.machine())')"
host_version="$("$python_command" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
host_bits="$("$python_command" -c 'import struct; print(struct.calcsize("P") * 8)')"
host_implementation="$("$python_command" -c 'import platform; print(platform.python_implementation())')"

if [[ "$host_platform" != "linux" ]]; then
    echo "GazeCut's Linux bootstrap cannot run on platform '$host_platform'." >&2
    exit 2
fi
if [[ "$host_architecture" != "x86_64" || "$host_bits" != "64" ]]; then
    echo "GazeCut requires x86_64 Linux; found $host_architecture with $host_bits-bit Python." >&2
    exit 2
fi
if [[ "$host_implementation" != "CPython" || "$host_version" != "3.12" ]]; then
    echo "GazeCut requires CPython 3.12; found $host_implementation $host_version." >&2
    exit 2
fi

if [[ -e "$virtual_environment" && ! -x "$virtual_environment/bin/python" ]]; then
    echo "The existing .venv is not a usable Linux virtual environment." >&2
    echo "Move it aside or remove it, then run this command again." >&2
    exit 2
fi

if [[ ! -x "$virtual_environment/bin/python" ]]; then
    "$python_command" -m venv "$virtual_environment"
fi

environment_python="$virtual_environment/bin/python"
environment_version="$("$environment_python" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
environment_bits="$("$environment_python" -c 'import struct; print(struct.calcsize("P") * 8)')"
environment_implementation="$("$environment_python" -c 'import platform; print(platform.python_implementation())')"

if [[ "$environment_implementation" != "CPython" || "$environment_version" != "3.12" ]]; then
    echo "The existing .venv uses $environment_implementation $environment_version, not CPython 3.12." >&2
    echo "Move it aside or remove it, then run this command again." >&2
    exit 2
fi
if [[ "$environment_bits" != "64" ]]; then
    echo "The existing .venv uses $environment_bits-bit Python; GazeCut requires 64-bit Python." >&2
    exit 2
fi

"$environment_python" -m pip install --only-binary=:all: \
    --require-hashes \
    --requirement "$repository_root/requirements-linux-lock.txt"
"$environment_python" -m pip install \
    --no-build-isolation \
    --no-deps \
    --require-hashes \
    --requirement "$repository_root/requirements-whisper-lock.txt"
"$environment_python" -m pip install \
    --no-build-isolation \
    --no-deps \
    --editable "$repository_root"
"$environment_python" "$repository_root/scripts/install-mediapipe-model.py"
"$environment_python" "$repository_root/scripts/install-whisper-model.py"

echo "Linux bootstrap complete."
echo "Run ./scripts/check-linux.sh to validate the checkout."
echo "Run ./run.sh --version to verify the editable entry point."
