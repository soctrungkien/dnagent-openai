#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

PY="${PYTHON:-python3.15}"
if ! command -v "$PY" >/dev/null 2>&1; then
  PY="python3"
fi

if [ ! -d .venv ]; then
  echo "→ Tạo môi trường ảo bằng $PY"
  "$PY" -m venv .venv
  .venv/bin/python -m pip install --upgrade pip >/dev/null
  .venv/bin/pip install -q -r requirements.txt
fi

exec .venv/bin/python run.py "$@"
