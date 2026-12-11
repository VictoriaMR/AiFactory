#!/usr/bin/env bash
set -euo pipefail

CLIENT_ID=""
SECRET_TOKEN=""
ERP_MODE="http_pull"
ERP_BASE_URL=""
ERP_WS_URL=""
PORT="8787"
MAX_CONCURRENCY="3"
PIP_INDEX_URL=""
INSTALL_SYSTEMD="false"
START_NOW="false"
FORCE_CONFIG="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --client-id) CLIENT_ID="$2"; shift 2 ;;
    --secret-token) SECRET_TOKEN="$2"; shift 2 ;;
    --erp-mode) ERP_MODE="$2"; shift 2 ;;
    --erp-base-url) ERP_BASE_URL="$2"; shift 2 ;;
    --erp-ws-url) ERP_WS_URL="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --max-concurrency) MAX_CONCURRENCY="$2"; shift 2 ;;
    --pip-index-url) PIP_INDEX_URL="$2"; shift 2 ;;
    --install-systemd) INSTALL_SYSTEMD="true"; shift ;;
    --start-now) START_NOW="true"; shift ;;
    --force-config) FORCE_CONFIG="true"; shift ;;
    *) echo "Unknown argument: $1" >&2; exit 1 ;;
  esac
done

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_ROOT"

echo "=============================================="
echo "  AiFactory One-Click Deploy (Linux)"
echo "=============================================="

# 1. Check Python 3 & Git
PYTHON_BIN="$(command -v python3 || command -v python || true)"
if [[ -z "$PYTHON_BIN" ]]; then
  echo "[ERROR] python3 not found in PATH. Please install Python 3.9+ first." >&2
  exit 1
fi
echo "[OK] Python detected: $($PYTHON_BIN --version) ($PYTHON_BIN)"

if command -v git >/dev/null 2>&1; then
  echo "[OK] Git detected: $(git --version)"
else
  echo "[WARN] git not found in PATH. Git auto-update strategy will be unavailable."
fi

# 2. Detect available AI CLIs (agy / codex)
AGY_BIN=""
if [[ -x "$HOME/.gemini/bin/agy" ]]; then
  AGY_BIN="$HOME/.gemini/bin/agy"
elif command -v agy >/dev/null 2>&1; then
  AGY_BIN="$(command -v agy)"
fi
[[ -n "$AGY_BIN" ]] && echo "[OK] agy CLI detected: $AGY_BIN"

CODEX_BIN="$(command -v codex || true)"
[[ -n "$CODEX_BIN" ]] && echo "[OK] codex CLI detected: $CODEX_BIN"

DEFAULT_PROVIDER="codex"
if [[ -n "$AGY_BIN" ]]; then
  DEFAULT_PROVIDER="agy"
elif [[ -n "$CODEX_BIN" ]]; then
  DEFAULT_PROVIDER="codex"
else
  echo "[WARN] No AI CLI (agy / codex) detected in PATH yet."
fi
echo "[INFO] Auto-selected default_provider = $DEFAULT_PROVIDER"

# 3. Create .venv & install requirements
if [[ ! -x ".venv/bin/python" ]]; then
  echo "[STEP] Creating virtual environment (.venv)..."
  "$PYTHON_BIN" -m venv .venv
fi
echo "[STEP] Installing Python dependencies..."
".venv/bin/python" -m pip install --upgrade pip
if [[ -n "$PIP_INDEX_URL" ]]; then
  ".venv/bin/pip" install -r requirements.txt -i "$PIP_INDEX_URL"
else
  ".venv/bin/pip" install -r requirements.txt
fi
chmod +x "$PROJECT_ROOT/start.sh" "$PROJECT_ROOT/deploy.sh"
echo "[OK] Dependencies installed."

# 4. Generate config/local.json (preserve existing unless --force-config)
LOCAL_CONFIG="$PROJECT_ROOT/config/local.json"
if [[ -f "$LOCAL_CONFIG" && "$FORCE_CONFIG" != "true" ]]; then
  echo "[SKIP] config/local.json already exists (use --force-config to overwrite)."
else
  if [[ -z "$CLIENT_ID" ]]; then
    CLIENT_ID="$(hostname | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')"
  fi
  if [[ -z "$SECRET_TOKEN" ]]; then
    SECRET_TOKEN="$(".venv/bin/python" -c 'import secrets; print(secrets.token_hex(24))')"
    echo "[INFO] Generated random secret_token (configure this same token in ERP): $SECRET_TOKEN"
  fi

  ".venv/bin/python" - "$LOCAL_CONFIG" "$CLIENT_ID" "$SECRET_TOKEN" "$ERP_MODE" "$ERP_BASE_URL" "$ERP_WS_URL" "$PORT" "$MAX_CONCURRENCY" "$DEFAULT_PROVIDER" "$AGY_BIN" "$CODEX_BIN" <<'PY'
import json, sys
from pathlib import Path

out_path = Path(sys.argv[1])
cfg = {
    "server": {"host": "127.0.0.1", "port": int(sys.argv[7]), "auth_enabled": True},
    "client": {"client_id": sys.argv[2], "secret_token": sys.argv[3]},
    "erp": {"mode": sys.argv[4], "base_url": sys.argv[5], "ws_url": sys.argv[6]},
    "worker": {"max_concurrency": int(sys.argv[8])},
    "drivers": {
        "default_provider": sys.argv[9],
        "agy": {"binary": sys.argv[10]},
        "codex": {"binary": sys.argv[11]},
    },
}
out_path.parent.mkdir(parents=True, exist_ok=True)
out_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
  echo "[OK] Generated config/local.json (client_id=$CLIENT_ID, mode=$ERP_MODE, provider=$DEFAULT_PROVIDER)"
fi

# 5. Startup self-check
echo "[STEP] Running startup self-check..."
".venv/bin/python" -c "from app.main import app; from app.drivers.factory import CliDriverFactory; print('Loaded providers:', CliDriverFactory.list_providers())"
echo "[OK] Self-check passed."

# 6. Optional systemd service registration (runs under current user)
if [[ "$INSTALL_SYSTEMD" == "true" ]]; then
  SERVICE_FILE="/etc/systemd/system/aifactory.service"
  RUN_USER="$(id -un)"
  echo "[STEP] Installing systemd service: $SERVICE_FILE (user=$RUN_USER)..."
  sudo tee "$SERVICE_FILE" >/dev/null <<EOF
[Unit]
Description=AiFactory Local Multi-Model Inference Gateway
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$PROJECT_ROOT
ExecStart=$PROJECT_ROOT/.venv/bin/python $PROJECT_ROOT/run_supervisor.py
Restart=always
RestartSec=3
Environment=PATH=$HOME/.gemini/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable aifactory
  if [[ "$START_NOW" == "true" ]]; then
    sudo systemctl restart aifactory
    echo "[OK] systemd service 'aifactory' started. Check: systemctl status aifactory"
  else
    echo "[OK] systemd service 'aifactory' enabled. Run: sudo systemctl start aifactory"
  fi
elif [[ "$START_NOW" == "true" ]]; then
  echo "[STEP] Starting AiFactory gateway in background (nohup)..."
  nohup "$PROJECT_ROOT/start.sh" > "$PROJECT_ROOT/logs/supervisor.out" 2>&1 &
  echo "[OK] Started (PID $!). Check health: curl http://127.0.0.1:$PORT/api/v1/health"
else
  echo ""
  echo "Deploy complete! Run ./start.sh to launch the gateway."
fi
