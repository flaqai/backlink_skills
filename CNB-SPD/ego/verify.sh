#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
export CNB_EGO_INTEGRATION=0 CNB_EGO_SPD_ROOT="$PWD/apps/marketing/spd"
# Isolate profile locks and local registration from the operator's device.
check_home=$(mktemp -d)
trap 'rm -rf "$check_home"' EXIT
export CNB_EGO_HOME="$check_home"
export PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/ego"
if [ ! -x ego/.venv/bin/python ]; then uv venv --python 3.12 ego/.venv; fi
uv pip install --python ego/.venv/bin/python -r ego/requirements-lock.txt
ego/.venv/bin/python -B -c 'from runtime import CNB; import modules.ledger, websockets.sync.server; from pathlib import Path; assert Path(modules.ledger.__file__).resolve().is_relative_to(CNB)'
ego/.venv/bin/python -B -m pytest -q -p no:cacheprovider ego/tests --tb=short
