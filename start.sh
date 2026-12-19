#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  PYTHON_BIN="python"
fi
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "Python 3.10+ is required. Install it first, then run ./start.sh again." >&2
  exit 1
fi

if [ ! -x ".venv/bin/python" ]; then
  echo "[1/3] Creating virtual environment in .venv ..."
  "$PYTHON_BIN" -m venv .venv
fi

if ! .venv/bin/python -c "import fastapi, sqlalchemy, alembic, httpx, apscheduler, feedparser, yaml, uvicorn" >/dev/null 2>&1; then
  echo "[2/3] Installing dependencies. First run may take a few minutes ..."
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements.txt
else
  echo "[2/3] Dependencies already installed."
fi

echo "[3/3] Starting UTD24 Radar. Keep this terminal open; press Ctrl+C to stop."
export UTD_OPEN_BROWSER=1
exec .venv/bin/python -m app
