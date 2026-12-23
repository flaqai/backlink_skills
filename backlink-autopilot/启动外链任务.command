#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:/Applications/Orca.app/Contents/Resources/bin:$PATH"
unset SPD_RUN_DATA SPD_BATCH SPD_PYTHON PYTHONPATH ORCA_ENVIRONMENT ORCA_PAIRING_CODE
trap 'if [ -t 0 ]; then printf "\n按回车键关闭。"; read -r waitkey || :; fi' EXIT
if ! .venv/bin/python -c 'import playwright,openpyxl' 2>/dev/null; then
  py=''
  for x in python3.12 python3.13 python3.11 python3.10 python3; do
    if "$x" -c 'import sys;sys.exit(sys.version_info<(3,10))' 2>/dev/null; then py=$x; break; fi
  done
  if [ -z "$py" ]; then echo '请先安装 Python 3.12。'; exit 1; fi
  "$py" -m venv .venv
  .venv/bin/python -m pip install -r requirements.txt
fi
if [ "${1:-}" = --permissions ]; then
  .venv/bin/python -B mac_access.py --interactive
else
  .venv/bin/python -B start_task.py
fi
