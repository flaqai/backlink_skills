#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
mkdir -p data
touch data/STOP
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:/Applications/Orca.app/Contents/Resources/bin:$PATH"
unset SPD_RUN_DATA SPD_BATCH SPD_PYTHON PYTHONPATH ORCA_ENVIRONMENT ORCA_PAIRING_CODE
./run start_task.py stop
