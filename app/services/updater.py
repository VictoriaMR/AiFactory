from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse, urlunparse

import httpx

from app.core.config import BASE_DIR, RUNTIME_DIR, config_manager, get_app_version
from app.core.logger import log_manager

UPDATE_STATE_FILE = RUNTIME_DIR / "update_state.json"
BACKUPS_DIR = RUNTIME_DIR / "backups"
TMP_UPDATE_DIR = RUNTIME_DIR / "tmp" / "updates"

# Paths that must NEVER be overwritten or deleted during ZIP update
PROTECTED_PATHS = {"config/local.json", "runtime", "logs", ".venv", ".git"}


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


class SelfUpdater:
    """
    Supports two upgrade strategies:
    1. git (default): git fetch + git reset --hard <target_ref>, pip sync on requirements.txt diff,
       python compileall check, rollback to old_commit on failure.
    2. zip (fallback): download + SHA256 verify + backup + compileall + atomic overlay.
    Triggers supervisor graceful restart via exit code 42.
    """

    def __init__(self, http_client: httpx.AsyncClient) -> None:
        self.http_client = http_client
        self._lock = asyncio.Lock()

    async def check_and_update(
        self,
        target_version: Optional[str] = None,
        strategy: Optional[str] = None,
        git_ref: Optional[str] = None,
        download_url: Optional[str] = None,
        sha256: Optional[str] = None,
        force: bool = False,
        on_before_restart: Optional[Any] = None,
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

            chosen_strategy = (strategy or str(config_manager.get("updater.strategy", "git"))).strip().lower()
            log_manager.log_process(
                "Starting self-update",
                strategy=chosen_strategy,
                local_version=local_ver,
                target_version=target_version,
                git_ref=git_ref,
            )

            try:
                if chosen_strategy == "git":
                    result = await self._update_via_git(target_ref=git_ref, target_version=target_version)
                elif chosen_strategy == "zip":
                    if not download_url:
                        raise ValueError("download_url is required for zip update strategy")
                    result = await self._update_via_zip(
                        download_url=download_url,
                        expected_sha256=sha256,
                        target_version=target_version,
                    )
                else:
                    raise ValueError(f"Unsupported update strategy: {chosen_strategy}")
            except Exception as exc:
                log_manager.log_error("Self-update failed", exc_info=True, strategy=chosen_strategy, error=str(exc))
                return {"updated": False, "strategy": chosen_strategy, "message": str(exc)}

            if not result.get("updated"):
                return result

            # Gracefully drain tasks and schedule supervisor restart (exit code 42)
            if on_before_restart is not None:
                await on_before_restart()

            restart_code = int(config_manager.get("updater.restart_exit_code", 42))
            log_manager.log_process(
                "Update applied; scheduling process exit for supervisor restart",
                new_version=get_app_version(),
                exit_code=restart_code,
            )
            asyncio.get_running_loop().call_later(1.0, os._exit, restart_code)
            return result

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

    async def _update_via_git(
        self, target_ref: Optional[str], target_version: Optional[str]
    ) -> Dict[str, Any]:
        if not (BASE_DIR / ".git").exists():
            raise RuntimeError("Current directory is not a git repository (.git not found)")

        remote = str(config_manager.get("updater.git_remote", "origin"))
        branch = str(config_manager.get("updater.git_branch", "main"))
        ref = target_ref or f"{remote}/{branch}"

        rc, old_commit, err = await self._run_cmd(["git", "rev-parse", "HEAD"])
        if rc != 0:
            raise RuntimeError(f"git rev-parse HEAD failed: {err}")

        rc, _, err = await self._run_cmd(["git", "fetch", "--tags", remote], timeout=120)
        if rc != 0:
            raise RuntimeError(f"git fetch failed: {err}")

        rc, target_commit, err = await self._run_cmd(["git", "rev-parse", ref])
        if rc != 0:
            raise RuntimeError(f"git rev-parse {ref} failed: {err}")

        if target_commit == old_commit:
            return {
                "updated": False,
                "strategy": "git",
                "commit": old_commit,
                "message": "Git HEAD already matches target ref",
            }

        # Apply target ref cleanly
        rc, _, err = await self._run_cmd(["git", "reset", "--hard", target_commit])
        if rc != 0:
            raise RuntimeError(f"git reset --hard failed: {err}")

        # Syntax check all python files under app/
        ok_syntax, syntax_err = await self._compile_check(BASE_DIR / "app")
        if not ok_syntax:
            await self._run_cmd(["git", "reset", "--hard", old_commit])
            raise RuntimeError(f"Syntax check failed; rolled back to {old_commit}: {syntax_err}")

        # Check if requirements.txt changed
        rc, diff_out, _ = await self._run_cmd(["git", "diff", "--name-only", old_commit, target_commit])
        changed_files = [line.strip() for line in diff_out.splitlines() if line.strip()]
        if "requirements.txt" in changed_files:
            pip_ok, pip_err = await self._sync_pip_requirements()
            if not pip_ok:
                await self._run_cmd(["git", "reset", "--hard", old_commit])
                raise RuntimeError(f"pip install failed; rolled back to {old_commit}: {pip_err}")

        self._write_update_state(
            {
                "strategy": "git",
                "previous_commit": old_commit,
                "target_commit": target_commit,
                "target_version": target_version or get_app_version(),
                "updated_at": time.time(),
                "pending_verify": True,
            }
        )
        return {
            "updated": True,
            "strategy": "git",
            "previous_commit": old_commit,
            "new_commit": target_commit,
            "new_version": get_app_version(),
            "changed_files": changed_files,
        }

    async def _update_via_zip(
        self,
        download_url: str,
        expected_sha256: Optional[str],
        target_version: Optional[str],
    ) -> Dict[str, Any]:
        TMP_UPDATE_DIR.mkdir(parents=True, exist_ok=True)
        BACKUPS_DIR.mkdir(parents=True, exist_ok=True)

        zip_path = TMP_UPDATE_DIR / f"release_{int(time.time())}.zip"
        stage_dir = TMP_UPDATE_DIR / f"stage_{int(time.time())}"
        backup_dir = BACKUPS_DIR / f"backup_{get_app_version()}_{int(time.time())}"

        try:
            # 1. Stream download
            hasher = hashlib.sha256()
            async with self.http_client.stream("GET", download_url, timeout=180, follow_redirects=True) as resp:
                resp.raise_for_status()
                with zip_path.open("wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        hasher.update(chunk)
                        f.write(chunk)

            actual_sha = hasher.hexdigest().lower()
            if expected_sha256 and actual_sha != expected_sha256.strip().lower():
                raise ValueError(f"SHA256 mismatch: expected={expected_sha256}, actual={actual_sha}")

            # 2. Extract to staging dir with zip-slip protection
            stage_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(zip_path, "r") as zf:
                for member in zf.infolist():
                    dest = (stage_dir / member.filename).resolve()
                    if not str(dest).startswith(str(stage_dir.resolve())):
                        raise ValueError(f"Unsafe zip entry path: {member.filename}")
                zf.extractall(stage_dir)

            # Handle single top-level folder in zip if present
            entries = list(stage_dir.iterdir())
            src_root = entries[0] if len(entries) == 1 and entries[0].is_dir() and (entries[0] / "app").exists() else stage_dir

            # 3. Compile check staged app/
            if (src_root / "app").exists():
                ok_syntax, syntax_err = await self._compile_check(src_root / "app")
                if not ok_syntax:
                    raise RuntimeError(f"Staged release syntax check failed: {syntax_err}")

            # 4. Backup current replaceable code
            backup_dir.mkdir(parents=True, exist_ok=True)
            for rel in ("app", "VERSION", "requirements.txt", "config/default.json"):
                src = BASE_DIR / rel
                if src.exists():
                    dst = backup_dir / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if src.is_dir():
                        shutil.copytree(src, dst)
                    else:
                        shutil.copy2(src, dst)

            req_before = (BASE_DIR / "requirements.txt").read_text(encoding="utf-8") if (BASE_DIR / "requirements.txt").exists() else ""

            # 5. Overlay files while strictly skipping protected paths
            for root_dir, _, files in os.walk(src_root):
                rel_dir = Path(root_dir).relative_to(src_root)
                rel_dir_posix = rel_dir.as_posix()
                if any(rel_dir_posix == p or rel_dir_posix.startswith(p + "/") for p in PROTECTED_PATHS):
                    continue
                for fn in files:
                    rel_file = (rel_dir / fn).as_posix()
                    if any(rel_file == p or rel_file.startswith(p + "/") for p in PROTECTED_PATHS):
                        continue
                    src_file = Path(root_dir) / fn
                    dst_file = BASE_DIR / rel_dir / fn
                    dst_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_file, dst_file)

            req_after = (BASE_DIR / "requirements.txt").read_text(encoding="utf-8") if (BASE_DIR / "requirements.txt").exists() else ""
            if req_after != req_before:
                pip_ok, pip_err = await self._sync_pip_requirements()
                if not pip_ok:
                    self._restore_backup(backup_dir)
                    raise RuntimeError(f"pip install failed; restored backup: {pip_err}")

            self._write_update_state(
                {
                    "strategy": "zip",
                    "backup_dir": str(backup_dir),
                    "target_version": target_version or get_app_version(),
                    "updated_at": time.time(),
                    "pending_verify": True,
                }
            )
            return {
                "updated": True,
                "strategy": "zip",
                "backup_dir": str(backup_dir),
                "new_version": get_app_version(),
            }
        finally:
            if zip_path.exists():
                try:
                    zip_path.unlink()
                except OSError:
                    pass
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)

    @staticmethod
    def _restore_backup(backup_dir: Path) -> None:
        if not backup_dir.exists():
            return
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
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

    async def _compile_check(self, target_dir: Path) -> Tuple[bool, str]:
        rc, out, err = await self._run_cmd(
            [sys.executable, "-m", "compileall", "-q", str(target_dir)],
            timeout=60,
        )
        return rc == 0, (err or out)

    async def _sync_pip_requirements(self) -> Tuple[bool, str]:
        timeout_sec = int(config_manager.get("updater.pip_timeout_seconds", 300))
        rc, out, err = await self._run_cmd(
            [sys.executable, "-m", "pip", "install", "-r", str(BASE_DIR / "requirements.txt")],
            timeout=timeout_sec,
        )
        return rc == 0, (err or out)

    @staticmethod
    def _write_update_state(state: Dict[str, Any]) -> None:
        UPDATE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        UPDATE_STATE_FILE.write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
