#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT="$SCRIPT_DIR"
# Select a bootstrap interpreter, without changing the caller's workspace.
supports_python() {
    "$1" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)' >/dev/null 2>&1
}
if [[ -n "${PYTHON:-}" ]]; then
    candidates=("$PYTHON")
else
    candidates=(python3.11 python3 "$ROOT/.venv/bin/python")
fi
for candidate in "${candidates[@]}"; do
    if interpreter="$(command -v -- "$candidate")" && supports_python "$interpreter"; then
        exec "$interpreter" "$ROOT/astra.py" "$@"
    fi
done
printf 'Astra: Python 3.11 or newer is required (selected: %s).\n' "${PYTHON:-}" >&2
exit 1
