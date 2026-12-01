#!/usr/bin/env bash

set -euo pipefail

repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
environment_python="$repository_root/.venv/bin/python"

if [[ ! -x "$environment_python" ]]; then
    echo "GazeCut is not bootstrapped. Run ./scripts/bootstrap-linux.sh first." >&2
    exit 2
fi

exec "$environment_python" -m gazecut.linux_launcher \
    --repository-root "$repository_root" "$@"
