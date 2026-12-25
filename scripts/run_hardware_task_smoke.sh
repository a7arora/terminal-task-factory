#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
PYTHON="$ROOT/.venv/bin/python"
if [ ! -x "$PYTHON" ]; then
    printf '%s\n' "Missing project virtual environment: $PYTHON" >&2
    exit 1
fi
cd "$ROOT"
exec /usr/bin/caffeinate -i "$PYTHON" "$ROOT/scripts/hardware_task_smoke.py" "$@"
