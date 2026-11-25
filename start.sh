#!/usr/bin/env bash
# Starts the InhibitAI backend on http://127.0.0.1:8000
# macOS and Linux.  Windows: use start.bat instead.
#
#   ./start.sh            serve on 127.0.0.1:8000 (this machine only)
#   ./start.sh 8001       a different port
#   ./start.sh 8000 lan   also reachable from other devices on the network
set -euo pipefail

cd "$(dirname "$0")/backend"

PORT="${1:-8000}"
HOST="127.0.0.1"
[ "${2:-}" = "lan" ] && HOST="0.0.0.0"

PY=".venv/bin/python"

if [ ! -x "$PY" ]; then
    echo "No virtual environment yet. Creating one..."
    python3 -m venv .venv
    "$PY" -m pip install --quiet --upgrade pip
    "$PY" -m pip install --quiet -r requirements.txt
    echo "Done."
fi

# A renamed project folder leaves every console script in .venv/bin pointing at
# the old path, so uvicorn and pytest die with "bad interpreter". Calling the
# interpreter directly sidesteps that, and we repair the scripts if we spot it.
if head -1 .venv/bin/uvicorn 2>/dev/null | grep -qv "^#!$PWD"; then
    OLD=$(head -1 .venv/bin/uvicorn | sed 's|^#!||; s|/\.venv/bin/python.*||')
    if [ -n "$OLD" ] && [ "$OLD" != "$PWD" ]; then
        echo "Repairing virtual environment paths ($OLD -> $PWD)..."
        grep -rl "$OLD" .venv/bin/ 2>/dev/null | while read -r f; do
            sed -i '' "s|$OLD|$PWD|g" "$f" 2>/dev/null || sed -i "s|$OLD|$PWD|g" "$f"
        done
    fi
fi

echo "Model:    $("$PY" -c 'from app.config import get_settings; print(get_settings().model_bundle_path.name)' 2>/dev/null || echo '(default)')"
echo "Database: $("$PY" -c 'from app.config import get_settings; print(get_settings().database_url.split("/")[-1])' 2>/dev/null || echo '(default)')"
echo "Serving:  http://$HOST:$PORT"
echo "The Android emulator reaches this at http://10.0.2.2:$PORT/"
echo

exec "$PY" -m uvicorn app.main:create_app --factory --host "$HOST" --port "$PORT"
