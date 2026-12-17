from __future__ import annotations

import atexit
import json
import os
import shutil
import ssl
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import psutil

BASE_DIR = Path(__file__).resolve().parent
RUNTIME_DIR = BASE_DIR / "runtime"
PID_FILE = RUNTIME_DIR / "supervisor.pid"
UPDATE_STATE_FILE = RUNTIME_DIR / "update_state.json"
DEFAULT_CONFIG = BASE_DIR / "config" / "default.json"
LOCAL_CONFIG = BASE_DIR / "config" / "local.json"


def _load_server_endpoint() -> tuple:
    cfg = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8")) if DEFAULT_CONFIG.exists() else {}
    if LOCAL_CONFIG.exists():
        local = json.loads(LOCAL_CONFIG.read_text(encoding="utf-8"))
        for k, v in local.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    server = cfg.get("server", {})
    host = server.get("host", "0.0.0.0")
    port = int(server.get("port", 8787))
    ssl_enabled = bool(server.get("ssl_enabled", False))
    ssl_certfile = str(server.get("ssl_certfile", "") or "").strip()
    ssl_keyfile = str(server.get("ssl_keyfile", "") or "").strip()
    restart_code = int(cfg.get("updater", {}).get("restart_exit_code", 42))
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    return host, port, probe_host, restart_code, ssl_enabled, ssl_certfile, ssl_keyfile


def _ensure_ssl_cert(certfile: str, keyfile: str) -> tuple:
    """Return (cert_path, key_path), auto-generating a self-signed cert via openssl if missing."""
    cert_path = Path(certfile) if certfile else (BASE_DIR / "config" / "ssl" / "cert.pem")
    key_path = Path(keyfile) if keyfile else (BASE_DIR / "config" / "ssl" / "key.pem")
    if cert_path.is_file() and key_path.is_file():
        return str(cert_path), str(key_path)

    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.parent.mkdir(parents=True, exist_ok=True)

    openssl_bin = shutil.which("openssl")
    if not openssl_bin and os.name == "nt":
        for cand in (
            r"C:\Program Files\Git\usr\bin\openssl.exe",
            r"C:\Program Files\Git\mingw64\bin\openssl.exe",
        ):
            if os.path.isfile(cand):
                openssl_bin = cand
                break
    if not openssl_bin:
        raise RuntimeError("SSL enabled but 'openssl' not found to generate self-signed certificate.")

    print(f"[supervisor] Generating self-signed SSL certificate -> {cert_path}", flush=True)
    cmd = [
        openssl_bin,
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(key_path),
        "-out",
        str(cert_path),
        "-days",
        "3650",
        "-subj",
        "/CN=aifactory",
        "-addext",
        "subjectAltName=DNS:localhost,IP:127.0.0.1",
    ]
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.run(cmd, capture_output=True, text=True, creationflags=creationflags)
    if proc.returncode != 0:
        raise RuntimeError(f"openssl cert generation failed: {proc.stderr or proc.stdout}")
    return str(cert_path), str(key_path)


def _kill_process_tree(pid: int) -> None:
    if pid <= 0 or pid == os.getpid():
        return
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return

    children = parent.children(recursive=True)
    for proc in children:
        try:
            proc.terminate()
        except psutil.Error:
            pass
    try:
        parent.terminate()
    except psutil.Error:
        pass

    _, alive = psutil.wait_procs(children + [parent], timeout=4)
    for proc in alive:
        try:
            proc.kill()
        except psutil.Error:
            pass


def _ensure_single_instance(port: int) -> None:
    """
    Guarantee only one AiFactory instance runs on this machine:
    1. Terminate previous supervisor process tree recorded in runtime/supervisor.pid.
    2. Terminate any orphan AiFactory uvicorn/supervisor process still holding our port or script.
    3. Record current supervisor PID.
    """
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    my_pid = os.getpid()
    protected_pids = {my_pid}
    try:
        for parent in psutil.Process(my_pid).parents():
            protected_pids.add(parent.pid)
    except psutil.Error:
        pass

    # 1. Kill previous PID from pidfile
    if PID_FILE.exists():
        try:
            old_pid = int(PID_FILE.read_text(encoding="utf-8").strip())
            if old_pid not in protected_pids and psutil.pid_exists(old_pid):
                print(f"[supervisor] Stopping previous instance (PID {old_pid})...", flush=True)
                _kill_process_tree(old_pid)
        except Exception:
            pass

    # 2. Scan for any leftover AiFactory Python supervisor or uvicorn process
    base_norm = str(BASE_DIR).lower()
    for proc in psutil.process_iter(["pid", "name", "cmdline", "cwd"]):
        try:
            pid = proc.info["pid"]
            if pid in protected_pids:
                continue
            pname = (proc.info.get("name") or "").lower()
            if "python" not in pname:
                continue
            cmdline = " ".join(proc.info.get("cmdline") or []).lower()
            cwd = (proc.info.get("cwd") or "").lower()
            is_ours = (
                ("run_supervisor.py" in cmdline and (base_norm in cmdline or base_norm in cwd))
                or ("uvicorn" in cmdline and "app.main:app" in cmdline and f"--port {port}" in cmdline)
            )
            if is_ours:
                print(f"[supervisor] Cleaning leftover AiFactory process (PID {pid})...", flush=True)
                _kill_process_tree(pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    # 3. Record our PID and register cleanup
    PID_FILE.write_text(str(my_pid), encoding="utf-8")

    def _cleanup_pid() -> None:
        try:
            if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(my_pid):
                PID_FILE.unlink()
        except Exception:
            pass

    atexit.register(_cleanup_pid)


def _check_health(probe_host: str, port: int, timeout_seconds: int = 15, ssl_enabled: bool = False) -> bool:
    scheme = "https" if ssl_enabled else "http"
    url = f"{scheme}://{probe_host}:{port}/api/v1/health"
    ctx = ssl._create_unverified_context() if ssl_enabled else None
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2, context=ctx) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(1)
    return False


def _rollback_update() -> None:
    if not UPDATE_STATE_FILE.exists():
        return
    try:
        state = json.loads(UPDATE_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return
    if not state.get("pending_verify"):
        return

    backup_dir = RUNTIME_DIR / "backup_prev"
    if backup_dir.is_dir():
        print("[supervisor] Health check failed after update; rolling back from runtime/backup_prev...", flush=True)
        for item in backup_dir.iterdir():
            dst = BASE_DIR / item.name
            if item.is_dir():
                shutil.copytree(item, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(item, dst)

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
    _, initial_port, _, _, _, _, _ = _load_server_endpoint()
    _ensure_single_instance(initial_port)

    consecutive_failures = 0
    while True:
        host, port, probe_host, restart_code, ssl_enabled, ssl_certfile, ssl_keyfile = _load_server_endpoint()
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
            "--no-use-colors",
        ]
        if ssl_enabled:
            cert_path, key_path = _ensure_ssl_cert(ssl_certfile, ssl_keyfile)
            cmd.extend(["--ssl-certfile", cert_path, "--ssl-keyfile", key_path])
        scheme = "https" if ssl_enabled else "http"
        print(f"[supervisor] Launching AiFactory API gateway on {scheme}://{host}:{port}", flush=True)
        proc = subprocess.Popen(cmd, cwd=str(BASE_DIR))

        if UPDATE_STATE_FILE.exists():
            try:
                state = json.loads(UPDATE_STATE_FILE.read_text(encoding="utf-8"))
                if state.get("pending_verify"):
                    if _check_health(probe_host, port, timeout_seconds=15, ssl_enabled=ssl_enabled):
                        _mark_update_verified()
                    else:
                        _kill_process_tree(proc.pid)
                        _rollback_update()
                        continue
            except Exception:
                pass

        try:
            rc = proc.wait()
        except KeyboardInterrupt:
            _kill_process_tree(proc.pid)
            raise

        if rc == restart_code:
            print(f"[supervisor] Received update restart code ({rc}); restarting...", flush=True)
            consecutive_failures = 0
            continue
        if rc == 0:
            print("[supervisor] Service exited cleanly. Supervisor exiting.", flush=True)
            break

        consecutive_failures += 1
        backoff = min(30, 2 ** min(consecutive_failures, 5))
        print(f"[supervisor] Crashed (exit={rc}); restarting in {backoff}s...", flush=True)
        time.sleep(backoff)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("[supervisor] Interrupted.", flush=True)
