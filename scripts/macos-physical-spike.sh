#!/usr/bin/env bash

set -euo pipefail

repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
environment_python="$repository_root/.venv/bin/python"

if [[ ! -x "$environment_python" ]]; then
    echo "Run ./scripts/bootstrap-macos.sh before the real-Mac physical spike." >&2
    exit 2
fi
if [[ "$("$environment_python" -c 'import sys; print(sys.platform)')" != "darwin" ]]; then
    echo "The physical spike must run from an Apple Silicon macOS environment." >&2
    exit 2
fi
if [[ "$("$environment_python" -c 'import platform; print(platform.machine())')" != "arm64" ]]; then
    echo "The first GazeCut Mac target requires an Apple Silicon Python runtime." >&2
    exit 2
fi

cd -- "$repository_root"
exec "$environment_python" -m gazecut.macos_physical_spike "$@"
