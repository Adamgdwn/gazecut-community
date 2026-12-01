#!/usr/bin/env bash

set -euo pipefail

repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
virtual_environment="$repository_root/.venv-package"
python_command="${1:-python3.12}"

if [[ $# -gt 1 ]]; then
    echo "Usage: scripts/bootstrap-linux-package.sh [python-3.12-command]" >&2
    exit 2
fi

if ! command -v -- "$python_command" >/dev/null 2>&1; then
    echo "GazeCut packaging requires CPython 3.12; '$python_command' was not found." >&2
    exit 2
fi

host="$($python_command - <<'PY'
import platform
import struct
import sys

print(sys.platform, platform.machine(), struct.calcsize("P") * 8)
print(platform.python_implementation(), f"{sys.version_info.major}.{sys.version_info.minor}")
PY
)"
if [[ "$host" != $'linux x86_64 64\nCPython 3.12' ]]; then
    echo "GazeCut Linux packages require 64-bit CPython 3.12 on x86_64 Linux." >&2
    printf 'Found: %s\n' "$host" >&2
    exit 2
fi

if [[ -e "$virtual_environment" && ! -x "$virtual_environment/bin/python" ]]; then
    echo "The existing .venv-package is not a usable Linux virtual environment." >&2
    exit 2
fi
if [[ ! -x "$virtual_environment/bin/python" ]]; then
    "$python_command" -m venv "$virtual_environment"
fi

environment_python="$virtual_environment/bin/python"
environment="$($environment_python - <<'PY'
import platform
import struct
import sys

print(sys.platform, platform.machine(), struct.calcsize("P") * 8)
print(platform.python_implementation(), f"{sys.version_info.major}.{sys.version_info.minor}")
PY
)"
if [[ "$environment" != $'linux x86_64 64\nCPython 3.12' ]]; then
    echo "The existing .venv-package is not 64-bit CPython 3.12 on x86_64 Linux." >&2
    printf 'Found: %s\n' "$environment" >&2
    exit 2
fi

"$environment_python" -m pip install --only-binary=:all: \
    --require-hashes \
    --requirement "$repository_root/requirements-linux-lock.txt"
"$environment_python" -m pip install --only-binary=:all: \
    --no-deps \
    --require-hashes \
    --requirement "$repository_root/requirements-linux-package-lock.txt"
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

installed_pyinstaller="$($environment_python -c \
    'import importlib.metadata; print(importlib.metadata.version("pyinstaller"))')"
if [[ "$installed_pyinstaller" != "6.21.0" ]]; then
    echo "Expected PyInstaller 6.21.0; found $installed_pyinstaller." >&2
    exit 2
fi

echo "Linux packaging bootstrap complete."
echo "Run ./scripts/build-linux-package.sh to create the held internal candidate."
