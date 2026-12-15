#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BOOT_FILE="$ROOT_DIR/config.json"

echo "=============================================="
echo "  AiFactory Bootstrap & Start (Linux)"
echo "=============================================="

PYTHON_BIN="$(command -v python3 || command -v python || true)"
[[ -z "$PYTHON_BIN" ]] && { echo "[ERROR] python3 not found in PATH." >&2; exit 1; }

# 1. Read config.json (if present) using python3
eval "$("$PYTHON_BIN" - "$ROOT_DIR" "$BOOT_FILE" <<'PY'
import json, os, shlex, sys
root, boot_path = sys.argv[1], sys.argv[2]
boot = json.loads(open(boot_path, encoding="utf-8").read()) if os.path.exists(boot_path) else {}
if os.path.exists(os.path.join(root, ".git")):
    app_dir = root
else:
    raw = boot.get("app_dir") or "repo"
    app_dir = raw if os.path.isabs(raw) else os.path.join(root, raw)
print(f"APP_DIR={shlex.quote(app_dir)}")
print(f"REPO_URL={shlex.quote(str(boot.get('repo_url', '')))}")
print(f"BRANCH={shlex.quote(str(boot.get('branch', 'main')))}")
print(f"AUTO_PULL={shlex.quote('true' if boot.get('auto_pull_on_start', True) else 'false')}")
print(f"PIP_INDEX_URL={shlex.quote(str(boot.get('pip_index_url', '')))}")
PY
)"

# 2. git clone or git pull
if [[ ! -d "$APP_DIR/.git" ]]; then
  [[ -z "$REPO_URL" ]] && { echo "[ERROR] Not a git repo and repo_url is empty in config.json." >&2; exit 1; }
  echo "[STEP] Cloning $REPO_URL ($BRANCH) -> $APP_DIR"
  git clone -b "$BRANCH" "$REPO_URL" "$APP_DIR"
elif [[ "$AUTO_PULL" == "true" ]] && command -v git >/dev/null 2>&1; then
  echo "[STEP] Pulling latest code ($BRANCH) in $APP_DIR"
  if git -C "$APP_DIR" fetch --tags origin; then
    git -C "$APP_DIR" reset --hard "origin/$BRANCH"
  else
    echo "[WARN] git fetch failed (offline?); starting with existing local code."
  fi
fi

cd "$APP_DIR"

# 3. Create .venv & sync requirements only when requirements.txt changes
if [[ ! -x ".venv/bin/python" ]]; then
  echo "[STEP] Creating .venv..."
  "$PYTHON_BIN" -m venv .venv
  ".venv/bin/python" -m pip install --upgrade pip
fi

REQ_HASH="$(".venv/bin/python" -c "import hashlib; print(hashlib.sha256(open('requirements.txt','rb').read()).hexdigest())")"
OLD_HASH="$(cat .venv/.req_hash 2>/dev/null || true)"
if [[ "$REQ_HASH" != "$OLD_HASH" ]]; then
  echo "[STEP] Installing/updating Python dependencies..."
  if [[ -n "$PIP_INDEX_URL" ]]; then
    ".venv/bin/pip" install -r requirements.txt -i "$PIP_INDEX_URL"
  else
    ".venv/bin/pip" install -r requirements.txt
  fi
  echo "$REQ_HASH" > .venv/.req_hash
else
  echo "[OK] Dependencies up to date."
fi

# 4. Sync config.json -> config/local.json
if [[ -f "$BOOT_FILE" ]]; then
  ".venv/bin/python" - "$BOOT_FILE" "$APP_DIR/config/local.json" <<'PY'
import json, os, re, secrets, shutil, socket, sys
from pathlib import Path

boot_path, local_path = Path(sys.argv[1]), Path(sys.argv[2])
boot = json.loads(boot_path.read_text(encoding="utf-8"))
drivers_raw = boot.get("drivers") or {}
drivers_out = {k: v for k, v in drivers_raw.items() if k not in ("agy_binary", "codex_binary")}

agy_cfg = drivers_out.get("agy") if isinstance(drivers_out.get("agy"), dict) else {}
raw_agy_bin = str(agy_cfg.get("binary") or "").strip()
agy_bin = raw_agy_bin if (raw_agy_bin and Path(raw_agy_bin).exists()) else (str(Path.home() / ".gemini/bin/agy") if (Path.home() / ".gemini/bin/agy").exists() else (shutil.which("agy") or ""))
agy_cfg = {**agy_cfg, "enabled": bool(agy_cfg.get("enabled", True)), "binary": agy_bin}
drivers_out["agy"] = agy_cfg

codex_cfg = drivers_out.get("codex") if isinstance(drivers_out.get("codex"), dict) else {}
raw_codex_bin = str(codex_cfg.get("binary") or "").strip()
codex_bin = raw_codex_bin if (raw_codex_bin and Path(raw_codex_bin).exists()) else (shutil.which("codex") or "")
codex_cfg = {**codex_cfg, "enabled": bool(codex_cfg.get("enabled", True)), "binary": codex_bin}
drivers_out["codex"] = codex_cfg

def_prov = drivers_out.get("default_provider") or ("agy" if agy_bin else ("codex" if codex_bin else "agy"))
drivers_out["default_provider"] = def_prov

# Per-machine identity stored inside repo/config/client_identity.json (never written to outer template config.json)
identity_path = local_path.parent / "client_identity.json"
identity = {}
if identity_path.exists():
    try:
        identity = json.loads(identity_path.read_text(encoding="utf-8"))
    except Exception:
        identity = {}
boot_client = boot.get("client") if isinstance(boot.get("client"), dict) else {}
cid = str(identity.get("client_id") or boot_client.get("client_id") or "").strip()
tok = str(identity.get("secret_token") or boot_client.get("secret_token") or "").strip()
if not cid or not tok:
    lan_ip = "127.0.0.1"
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        lan_ip = s.getsockname()[0]
    except Exception:
        pass
    finally:
        s.close()
    if not cid:
        host_slug = re.sub(r"[^a-z0-9_-]", "-", socket.gethostname().lower())
        ip_slug = re.sub(r"[^0-9]", "-", lan_ip)
        cid = f"{host_slug}-{ip_slug}"[:64]
    if not tok:
        tok = secrets.token_hex(24)
    identity_path.parent.mkdir(parents=True, exist_ok=True)
    identity_path.write_text(
        json.dumps({"client_id": cid, "secret_token": tok, "hostname": socket.gethostname(), "ip": lan_ip}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"[INFO] Initialized machine identity in repo/config/client_identity.json (client_id={cid}, ip={lan_ip})")

srv = boot.get("server") or {}
erp = boot.get("erp") or {}
wrk = boot.get("worker") or {}
local_cfg = {
    "server": {"host": srv.get("host", "0.0.0.0"), "port": int(srv.get("port", 8787)), "auth_enabled": bool(srv.get("auth_enabled", True))},
    "client": {"client_id": cid, "secret_token": tok},
    "erp": {
        "base_url": erp.get("base_url", "https://erp.baycheer.cn/"),
        "app_id": str(erp.get("app_id", "") or ""),
        "app_token": str(erp.get("app_token", "") or ""),
        "verify_ssl": bool(erp.get("verify_ssl", True)),
    },
    "worker": {
        "max_concurrency": int(wrk.get("max_concurrency", 1)),
        "cooldown_seconds": float(wrk.get("cooldown_seconds", 2)),
    },
    "drivers": drivers_out,
}
local_path.parent.mkdir(parents=True, exist_ok=True)
local_path.write_text(json.dumps(local_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(f"[OK] Synced config/local.json (client_id={cid}, provider={def_prov})")
PY
fi

echo "[STEP] Launching AiFactory supervisor..."
exec ".venv/bin/python" "$APP_DIR/run_supervisor.py"
