from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
RUNTIME_DIR = BASE_DIR / "runtime"
UPDATE_STATE_FILE = RUNTIME_DIR / "update_state.json"
DEFAULT_CONFIG = BASE_DIR / "config" / "default.json"
LOCAL_CONFIG = BASE_DIR / "config" / "local.json"


def _load_server_endpoint() -> tuple:
    cfg = {}
    if DEFAULT_CONFIG.exists():
        cfg = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    if LOCAL_CONFIG.exists():
        local = json.loads(LOCAL_CONFIG.read_text(encoding="utf-8"))
        for k, v in local.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    server = cfg.get("server", {})
    host = server.get("host", "127.0.0.1")
    port = int(server.get("port", 8787))
    restart_code = int(cfg.get("updater", {}).get("restart_exit_code", 42))
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    return host, port, probe_host, restart_code


def _check_health(probe_host: str, port: int, timeout_seconds: int = 15) -> bool:
    url = f"http://{probe_host}:{port}/api/v1/health"
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(1)
    return False


def _rollback_if_needed() -> None:
    if not UPDATE_STATE_FILE.exists():
        return
    try:
        state = json.loads(UPDATE_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return
    if not state.get("pending_verify"):
        return

    strategy = state.get("strategy")
    print(f"[supervisor] New version failed health check; rolling back ({strategy})...", flush=True)
    if strategy == "git" and state.get("previous_commit"):
        subprocess.run(
            ["git", "reset", "--hard", state["previous_commit"]],
            cwd=str(BASE_DIR),
            check=False,
        )
    elif strategy == "zip" and state.get("backup_dir"):
        backup_dir = Path(state["backup_dir"])
        if backup_dir.exists():
            for rel in ("app", "VERSION", "requirements.txt", "config/default.json"):
                src = backup_dir / rel
                dst = BASE_DIR / rel
                if not src.exists():
                    continue
                if src.is_dir():
                    if dst.exists():
                        shutil.rmtree(dst, ignore_errors=True)
                    shutil.copytree(src, dst)
                else:
                    shutil.copy2(src, dst)

    state["pending_verify"] = False
    state["rolled_back_at"] = time.time()
    UPDATE_STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _mark_update_verified() -> None:
    if not UPDATE_STATE_FILE.exists():
        return
    try:
        state = json.loads(UPDATE_STATE_FILE.read_text(encoding="utf-8"))
        if state.get("pending_verify"):
            state["pending_verify"] = False
            state["verified_at"] = time.time()
            UPDATE_STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
            print("[supervisor] Post-update health check passed.", flush=True)
    except Exception:
        pass


def main() -> None:
    consecutive_failures = 0
    while True:
        host, port, probe_host, restart_code = _load_server_endpoint()
        cmd = [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            host,
            "--port",
            str(port),
            "--no-access-log",
        ]
        print(f"[supervisor] Launching AiFactory gateway on {host}:{port}", flush=True)
        proc = subprocess.Popen(cmd, cwd=str(BASE_DIR))

        # If an update was just applied, verify health within 15s
        if UPDATE_STATE_FILE.exists():
            try:
                state = json.loads(UPDATE_STATE_FILE.read_text(encoding="utf-8"))
                if state.get("pending_verify"):
                    if _check_health(probe_host, port, timeout_seconds=15):
                        _mark_update_verified()
                    else:
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        _rollback_if_needed()
                        continue
            except Exception:
                pass

        rc = proc.wait()
        if rc == restart_code:
            print(f"[supervisor] Received update restart code ({rc}); restarting immediately...", flush=True)
            consecutive_failures = 0
            continue
        if rc == 0:
            print("[supervisor] Service exited cleanly (code 0). Supervisor exiting.", flush=True)
            break

        consecutive_failures += 1
        backoff = min(30, 2 ** min(consecutive_failures, 5))
        print(f"[supervisor] Service crashed with exit code {rc}; restarting in {backoff}s...", flush=True)
        time.sleep(backoff)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("[supervisor] Interrupted by user.", flush=True)
