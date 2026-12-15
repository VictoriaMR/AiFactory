from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import BASE_DIR, RUNTIME_DIR, config_manager, get_app_version
from app.core.logger import log_manager

UPDATE_STATE_FILE = RUNTIME_DIR / "update_state.json"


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
    Git-based self-updater with syntax check, requirements sync, and automatic rollback.
    Exits with code 42 so run_supervisor.py performs graceful restart & health verification.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()

    async def check_and_update(
        self,
        target_version: Optional[str] = None,
        git_ref: Optional[str] = None,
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

            try:
                result = await self._update_via_git(target_ref=git_ref, target_version=target_version)
            except Exception as exc:
                log_manager.log_error("Git self-update failed", exc_info=True, error=str(exc))
                return {"updated": False, "message": str(exc)}

            if not result.get("updated"):
                return result

            if on_before_restart is not None:
                await on_before_restart()

            restart_code = int(config_manager.get("updater.restart_exit_code", 42))
            log_manager.log_process(
                "Update applied; scheduling supervisor restart",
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

    async def _update_via_git(
        self, target_ref: Optional[str], target_version: Optional[str]
    ) -> Dict[str, Any]:
        if not (BASE_DIR / ".git").exists():
            raise RuntimeError("Current directory is not a git repository")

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
            return {"updated": False, "commit": old_commit, "message": "Already at target commit"}

        rc, _, err = await self._run_cmd(["git", "reset", "--hard", target_commit])
        if rc != 0:
            raise RuntimeError(f"git reset --hard failed: {err}")

        # Syntax check
        rc, out, err = await self._run_cmd([sys.executable, "-m", "compileall", "-q", str(BASE_DIR / "app")], timeout=60)
        if rc != 0:
            await self._run_cmd(["git", "reset", "--hard", old_commit])
            raise RuntimeError(f"Syntax check failed; rolled back to {old_commit}: {err or out}")

        # Sync pip if requirements.txt changed
        rc, diff_out, _ = await self._run_cmd(["git", "diff", "--name-only", old_commit, target_commit])
        changed_files = [line.strip() for line in diff_out.splitlines() if line.strip()]
        if "requirements.txt" in changed_files:
            pip_timeout = int(config_manager.get("updater.pip_timeout_seconds", 300))
            rc, out, err = await self._run_cmd(
                [sys.executable, "-m", "pip", "install", "-r", str(BASE_DIR / "requirements.txt")],
                timeout=pip_timeout,
            )
            if rc != 0:
                await self._run_cmd(["git", "reset", "--hard", old_commit])
                raise RuntimeError(f"pip install failed; rolled back to {old_commit}: {err or out}")

        UPDATE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        UPDATE_STATE_FILE.write_text(
            json.dumps(
                {
                    "strategy": "git",
                    "previous_commit": old_commit,
                    "target_commit": target_commit,
                    "target_version": target_version or get_app_version(),
                    "updated_at": time.time(),
                    "pending_verify": True,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return {
            "updated": True,
            "previous_commit": old_commit,
            "new_commit": target_commit,
            "new_version": get_app_version(),
            "changed_files": changed_files,
        }
