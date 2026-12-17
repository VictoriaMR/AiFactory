from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import httpx

from app.core.config import BASE_DIR, RUNTIME_DIR, config_manager, get_app_version
from app.core.logger import log_manager

UPDATE_STATE_FILE = RUNTIME_DIR / "update_state.json"
BACKUP_DIR = RUNTIME_DIR / "backup_prev"

# Paths inside BASE_DIR that must NEVER be overwritten or deleted during ZIP extraction
PRESERVED_TOP_ENTRIES = {".venv", "logs", "runtime", ".git"}
PRESERVED_REL_PATHS = {
    "config/local.json",
    "config/client_identity.json",
    "config/ssl",
}


def compare_versions(local_ver: str, remote_ver: str) -> int:
    """Return -1 if local < remote, 0 if equal, 1 if local > remote."""
    def parse(v: str) -> Tuple[int, ...]:
        cleaned = v.strip().lstrip("vV")
        parts = []
        for p in cleaned.split("."):
            digits = "".join(ch for ch in p if ch.isdigit())
            parts.append(int(digits) if digits else 0)
        return tuple(parts)

    a, b = parse(local_ver), parse(remote_ver)
    max_len = max(len(a), len(b))
    a += (0,) * (max_len - len(a))
    b += (0,) * (max_len - len(b))
    return -1 if a < b else (1 if a > b else 0)


def _is_preserved(rel_posix: str) -> bool:
    norm = rel_posix.strip("/").replace("\\", "/")
    if not norm:
        return True
    top = norm.split("/", 1)[0]
    if top in PRESERVED_TOP_ENTRIES:
        return True
    for p in PRESERVED_REL_PATHS:
        if norm == p or norm.startswith(p + "/"):
            return True
    return False


def _backup_current_code() -> None:
    if BACKUP_DIR.exists():
        shutil.rmtree(BACKUP_DIR, ignore_errors=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    for item in BASE_DIR.iterdir():
        name = item.name
        if name in PRESERVED_TOP_ENTRIES or name == "__pycache__":
            continue
        dst = BACKUP_DIR / name
        if item.is_dir():
            if name == "config":
                dst.mkdir(parents=True, exist_ok=True)
                for sub in item.iterdir():
                    if f"config/{sub.name}" in PRESERVED_REL_PATHS:
                        continue
                    if sub.is_dir():
                        shutil.copytree(sub, dst / sub.name, dirs_exist_ok=True)
                    else:
                        shutil.copy2(sub, dst / sub.name)
            else:
                shutil.copytree(item, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(item, dst)


def _restore_from_backup() -> None:
    if not BACKUP_DIR.is_dir():
        return
    for item in BACKUP_DIR.iterdir():
        dst = BASE_DIR / item.name
        if item.is_dir():
            shutil.copytree(item, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(item, dst)


def _extract_zip_safely(zip_path: Path) -> List[str]:
    """Extract ZIP into BASE_DIR while strictly preventing ZipSlip and preserving local runtime/config."""
    extracted: List[str] = []
    base_resolved = BASE_DIR.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = info.filename.replace("\\", "/").lstrip("/")
            if not rel or ".." in rel.split("/"):
                continue
            if _is_preserved(rel):
                continue
            dest = (BASE_DIR / rel).resolve()
            if not str(dest).startswith(str(base_resolved)):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, dest.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            extracted.append(rel)
    return extracted


class SelfUpdater:
    """
    HTTP ZIP-based self-updater (downloads release ZIP from ERP /upload/ai_client/ with Lua token auth).
    Performs backup, safe extraction, Python syntax check, requirements sync, and supervisor restart (exit 42).
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()

    async def check_and_update(
        self,
        target_version: Optional[str] = None,
        git_ref: Optional[str] = None,  # kept for backward API compatibility
        force: bool = False,
        on_before_restart: Optional[Any] = None,
        download_base_url: Optional[str] = None,
        download_token: Optional[str] = None,
        package_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not config_manager.get("updater.enabled", True):
            return {"updated": False, "message": "Updater disabled by config"}
        if self._lock.locked():
            return {"updated": False, "message": "Update already in progress"}

        async with self._lock:
            local_ver = get_app_version()
            if target_version and not force and compare_versions(local_ver, target_version) >= 0:
                return {
                    "updated": False,
                    "local_version": local_ver,
                    "target_version": target_version,
                    "message": "Already up to date",
                }

            try:
                result = await self._update_via_zip(
                    target_version=target_version,
                    force=force,
                    download_base_url=download_base_url,
                    download_token=download_token,
                    package_path=package_path,
                )
            except Exception as exc:
                log_manager.log_error("ZIP self-update failed", exc_info=True, error=str(exc))
                return {"updated": False, "message": str(exc)}

            if not result.get("updated"):
                return result

            if on_before_restart is not None:
                await on_before_restart()

            restart_code = int(config_manager.get("updater.restart_exit_code", 42))
            log_manager.log_process(
                "ZIP update applied; scheduling supervisor restart",
                new_version=get_app_version(),
                exit_code=restart_code,
            )
            asyncio.get_running_loop().call_later(1.0, os._exit, restart_code)
            return result

    async def schedule_restart(
        self,
        on_before_restart: Optional[Any] = None,
        reason: str = "",
    ) -> Dict[str, Any]:
        """Gracefully drain running tasks and exit with supervisor restart code (42)."""
        if self._lock.locked():
            return {"restarting": False, "message": "Update or restart already in progress"}

        async with self._lock:
            if on_before_restart is not None:
                await on_before_restart()

            restart_code = int(config_manager.get("updater.restart_exit_code", 42))
            log_manager.log_process(
                "Remote restart requested; scheduling supervisor restart",
                reason=reason or "manual",
                exit_code=restart_code,
            )
            asyncio.get_running_loop().call_later(1.0, os._exit, restart_code)
            return {
                "restarting": True,
                "exit_code": restart_code,
                "version": get_app_version(),
                "message": "Restart scheduled",
            }

    async def _run_cmd(self, cmd: List[str], timeout: int = 120) -> Tuple[int, str, str]:
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(BASE_DIR),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creationflags,
        )
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return (
            proc.returncode if proc.returncode is not None else -1,
            stdout_b.decode("utf-8", errors="replace").strip(),
            stderr_b.decode("utf-8", errors="replace").strip(),
        )

    async def _download_with_token(
        self,
        base_url: str,
        rel_path: str,
        client_id: str,
        token: str,
        dest_path: Optional[Path] = None,
        timeout: int = 180,
    ) -> bytes:
        qs = urlencode({"client_id": client_id, "token": token})
        url = f"{base_url.rstrip('/')}/{rel_path.lstrip('/')}?{qs}"
        verify_ssl = bool(config_manager.get("erp.verify_ssl", False))
        async with httpx.AsyncClient(verify=verify_ssl, follow_redirects=True, timeout=timeout) as client:
            if dest_path is not None:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                async with client.stream("GET", url) as resp:
                    if resp.status_code != 200:
                        raise RuntimeError(f"Download failed ({resp.status_code}): {rel_path}")
                    with dest_path.open("wb") as fh:
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            fh.write(chunk)
                return b""
            resp = await client.get(url)
            if resp.status_code != 200:
                raise RuntimeError(f"Download failed ({resp.status_code}): {rel_path}")
            return resp.content

    async def _update_via_zip(
        self,
        target_version: Optional[str],
        force: bool,
        download_base_url: Optional[str],
        download_token: Optional[str],
        package_path: Optional[str],
    ) -> Dict[str, Any]:
        client_id = str(config_manager.get("client.client_id", "") or "").strip()
        if not client_id:
            raise RuntimeError("Missing client.client_id in config")

        base_url = (
            str(download_base_url or "").strip()
            or str(config_manager.get("erp.base_url", "") or "").strip().rstrip("/") + "/upload/ai_client"
        )
        token = str(download_token or "").strip()
        if not token:
            raise RuntimeError("Missing download_token for ZIP update")

        # 1. Fetch remote config.json to resolve package path & version
        cfg_bytes = await self._download_with_token(base_url, "config.json", client_id, token, timeout=30)
        remote_cfg = json.loads(cfg_bytes.decode("utf-8-sig"))
        remote_ver = str(target_version or remote_cfg.get("app_version") or "").strip()
        pkg_rel = str(package_path or remote_cfg.get("package") or (f"releases/aifactory-{remote_ver}.zip" if remote_ver else "")).strip()
        if not pkg_rel:
            raise RuntimeError("No release package path found in remote config.json")

        local_ver = get_app_version()
        if remote_ver and not force and compare_versions(local_ver, remote_ver) >= 0:
            return {
                "updated": False,
                "local_version": local_ver,
                "target_version": remote_ver,
                "message": "Already up to date",
            }

        # 2. Download release ZIP to temp directory
        tmp_dir = Path(tempfile.gettempdir()) / "aifactory_updates"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_zip = tmp_dir / f"release_{int(time.time())}.zip"

        req_before = (BASE_DIR / "requirements.txt").read_bytes() if (BASE_DIR / "requirements.txt").is_file() else b""
        try:
            await self._download_with_token(base_url, pkg_rel, client_id, token, dest_path=tmp_zip, timeout=300)
            if not zipfile.is_zipfile(tmp_zip):
                raise RuntimeError(f"Downloaded file is not a valid ZIP archive: {pkg_rel}")

            # 3. Backup current code and extract ZIP safely
            await asyncio.to_thread(_backup_current_code)
            extracted_files = await asyncio.to_thread(_extract_zip_safely, tmp_zip)
            if not extracted_files:
                raise RuntimeError("Release ZIP contained no extractable files")

            # 4. Python syntax verification
            rc, out, err = await self._run_cmd(
                [sys.executable, "-m", "compileall", "-q", str(BASE_DIR / "app")],
                timeout=60,
            )
            if rc != 0:
                await asyncio.to_thread(_restore_from_backup)
                raise RuntimeError(f"Syntax check failed; rolled back to v{local_ver}: {err or out}")

            # 5. Sync pip only if requirements.txt changed
            req_after = (BASE_DIR / "requirements.txt").read_bytes() if (BASE_DIR / "requirements.txt").is_file() else b""
            if req_after != req_before and (BASE_DIR / "requirements.txt").is_file():
                pip_timeout = int(config_manager.get("updater.pip_timeout_seconds", 300))
                pip_index = str(remote_cfg.get("pip_index_url") or "https://pypi.tuna.tsinghua.edu.cn/simple").strip()
                rc, out, err = await self._run_cmd(
                    [sys.executable, "-m", "pip", "install", "-r", str(BASE_DIR / "requirements.txt"), "-i", pip_index],
                    timeout=pip_timeout,
                )
                if rc != 0:
                    rc, out, err = await self._run_cmd(
                        [sys.executable, "-m", "pip", "install", "-r", str(BASE_DIR / "requirements.txt")],
                        timeout=pip_timeout,
                    )
                    if rc != 0:
                        await asyncio.to_thread(_restore_from_backup)
                        raise RuntimeError(f"pip install failed; rolled back to v{local_ver}: {err or out}")

            new_ver = get_app_version()
            UPDATE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            UPDATE_STATE_FILE.write_text(
                json.dumps(
                    {
                        "strategy": "zip",
                        "previous_version": local_ver,
                        "target_version": new_ver,
                        "package": pkg_rel,
                        "updated_at": time.time(),
                        "pending_verify": True,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            return {
                "updated": True,
                "previous_version": local_ver,
                "new_version": new_ver,
                "package": pkg_rel,
                "files_count": len(extracted_files),
                "message": f"Updated to v{new_ver}; restarting...",
            }
        finally:
            try:
                if tmp_zip.exists():
                    tmp_zip.unlink()
            except OSError:
                pass
