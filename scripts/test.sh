#!/usr/bin/env bash
set -euo pipefail

project_root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$project_root"

if [[ ! -x .venv/bin/python ]]; then
    if ! command -v python3.14 >/dev/null 2>&1; then
        echo "Python 3.14 is required to create the project-local .venv." >&2
        exit 1
    fi
    python3.14 -m venv .venv
fi

if ! .venv/bin/python -c 'import sys; raise SystemExit(sys.version_info[:2] != (3, 14))'; then
    echo ".venv must use Python 3.14. Recreate it locally, then rerun ./scripts/test.sh." >&2
    exit 1
fi

.venv/bin/python -m pip install --disable-pip-version-check -r requirements.txt
exec .venv/bin/python -m pytest -q
