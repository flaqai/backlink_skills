#!/bin/sh
# Attach only. Startup belongs to the coordinator, never a brand or a readback.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
exec "$here/.venv/bin/python" -B "$here/instance.py" "$@"
