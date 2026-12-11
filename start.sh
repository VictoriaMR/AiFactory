#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [[ ! -x ".venv/bin/python" ]]; then
  echo "[ERROR] .venv not found. Please run ./deploy.sh first." >&2
  exit 1
fi

exec ".venv/bin/python" run_supervisor.py
