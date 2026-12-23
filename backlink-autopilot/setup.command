#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
unset SPD_RUN_DATA SPD_BATCH SPD_PYTHON PYTHONPATH
python3 -c 'import sys; assert sys.version_info >= (3,10), "请先安装 Python 3.10 或以上版本"'
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
./run prepare_device.py
