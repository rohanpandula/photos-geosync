#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

if [ ! -d ".venv" ]; then
  echo "Creating Python virtual environment..."
  python3 -m venv .venv
  PIP_USER=0 .venv/bin/pip install --upgrade pip >/dev/null
  PIP_USER=0 .venv/bin/pip install -r requirements.txt
fi

if [ ! -x "bridge/GeoBridge.app/Contents/MacOS/GeoBridge" ]; then
  echo "Building GeoBridge.app..."
  ./bridge/build.sh
fi

echo "Starting GeoSync Web UI on http://127.0.0.1:8790 ..."
exec .venv/bin/uvicorn app.server:app --host 127.0.0.1 --port 8790
