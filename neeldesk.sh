#!/usr/bin/env sh
# NEELDESK launcher for Linux and macOS. Usage: ./neeldesk.sh setup | start | stop | status | ...
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
cd "$HERE"
if [ -x "$HERE/.venv/bin/python" ]; then
    PY="$HERE/.venv/bin/python"
else
    PY=""
    for candidate in python3.12 python3.13 python3 python; do
        if command -v "$candidate" >/dev/null 2>&1; then
            PY=$(command -v "$candidate")
            break
        fi
    done
    if [ -z "$PY" ]; then
        echo "Python was not found. On Debian/Ubuntu: sudo apt-get install -y python3.12 python3.12-venv" >&2
        exit 1
    fi
fi
exec "$PY" -m neeldesk "$@"
