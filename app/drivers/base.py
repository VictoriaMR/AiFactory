from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import psutil

from app.core.config import config_manager


@dataclass
class InferenceRequest:
    task_id: str
    provider: str
    model: str
    prompt: str
    files: List[str] = field(default_factory=list)
    json_schema: Optional[Any] = None
    effort: Optional[str] = None
    timeout_seconds: int = 300
    params: Dict[str, Any] = field(default_factory=dict)


@dataclass
class InferenceResult:
    code: int = 0
    text: str = ""
    file: List[Dict[str, Any]] = field(default_factory=list)
    message: str = "ok"
    query_id: str = ""
    raw_response: Any = None
    provider: str = ""
    model: str = ""
    duration_ms: int = 0

    def to_erp_dict(self) -> Dict[str, Any]:
        """Standard response shape aligned with ERP AiDriver::success / error."""
        return {
            "code": self.code,
            "text": self.text,
            "file": self.file,
            "message": self.message,
            "query_id": self.query_id,
            "provider": self.provider,
            "model": self.model,
            "duration_ms": self.duration_ms,
            "response": self.raw_response,
        }


async def kill_process_tree(pid: int) -> None:
    """Terminate a process and all its children cleanly to prevent zombie/handle leaks on Windows."""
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

    _, alive = psutil.wait_procs(children + [parent], timeout=3)
    for proc in alive:
        try:
            proc.kill()
        except psutil.Error:
            pass


class BaseCliDriver(ABC):
    """
    Abstract base driver for any local AI CLI (agy, claude, codex, gemini, ollama, etc.).
    Mirrors ERP's AiDriver abstraction while adding safe subprocess lifecycle management.
    """

    provider_name: str = ""

    @abstractmethod
    async def invoke(self, req: InferenceRequest) -> InferenceResult:
        """Execute a single inference call and return standardized InferenceResult."""

    @abstractmethod
    async def list_models(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Return available models for this CLI provider."""

    @abstractmethod
    async def get_quota(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Return quota/usage metrics for this CLI provider."""

    async def list_models_with_quota(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """
        Return unified per-model entries with standardized quota fields:
        {
          "provider", "id", "name", "group", "available",
          "quota": {
            "weekly_remaining_pct", "weekly_reset_at",
            "five_hour_remaining_pct", "five_hour_reset_at", "label"
          },
          "display_label"
        }
        """
        models = await self.list_models(force_refresh=force_refresh)
        unified: List[Dict[str, Any]] = []
        for m in models:
            mid = str(m.get("id", ""))
            mname = str(m.get("name", mid))
            unified.append(
                {
                    "provider": self.provider_name,
                    "id": mid,
                    "name": mname,
                    "group": self.provider_name,
                    "efforts": [],
                    "default_effort": None,
                    "available": True,
                    "quota": {
                        "weekly_remaining_pct": None,
                        "weekly_reset_at": None,
                        "five_hour_remaining_pct": None,
                        "five_hour_reset_at": None,
                        "label": "unknown",
                    },
                    "display_label": f"[{self.provider_name}] {mname}",
                }
            )
        return unified

    async def health_check(self) -> Dict[str, Any]:
        return {"provider": self.provider_name, "available": self.is_enabled()}

    def is_enabled(self) -> bool:
        return bool(config_manager.get(f"drivers.{self.provider_name}.enabled", True))

    def resolve_binary(
        self,
        which_names: Optional[List[str]] = None,
        extra_candidates: Optional[List[Path]] = None,
    ) -> str:
        """Resolve CLI executable path from config.json (drivers.<provider>.binary), then PATH/fallbacks."""
        if not self.is_enabled():
            raise RuntimeError(f"CLI provider '{self.provider_name}' is disabled in config")

        configured = str(config_manager.get(f"drivers.{self.provider_name}.binary", "") or "").strip()
        if configured:
            if Path(configured).exists():
                return configured
            found_cfg = shutil.which(configured)
            if found_cfg:
                return found_cfg
            # Configured path does not exist on this machine; fall back to PATH & standard locations

        for name in (which_names or [self.provider_name]):
            found = shutil.which(name)
            if found:
                return found

        for cand in (extra_candidates or []):
            if cand.exists():
                return str(cand)

        hint = f" (configured='{configured}' not found)" if configured else ""
        raise FileNotFoundError(f"CLI binary for '{self.provider_name}' not found in config or PATH{hint}")

    @staticmethod
    async def run_subprocess(
        cmd: List[str],
        cwd: Path,
        stdin_text: Optional[str] = None,
        timeout_seconds: int = 300,
        env: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, str, str, int]:
        """
        Run an external CLI command asynchronously with strict timeout and process-tree cleanup.
        Returns: (returncode, stdout_str, stderr_str, duration_ms)
        """
        start = time.monotonic()
        creationflags = 0
        if os.name == "nt":
            creationflags = subprocess.CREATE_NO_WINDOW

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            creationflags=creationflags,
        )

        try:
            stdin_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(input=stdin_bytes),
                timeout=timeout_seconds,
            )
            duration_ms = int((time.monotonic() - start) * 1000)
            return (
                proc.returncode if proc.returncode is not None else -1,
                stdout_b.decode("utf-8", errors="replace"),
                stderr_b.decode("utf-8", errors="replace"),
                duration_ms,
            )
        except asyncio.TimeoutError:
            await kill_process_tree(proc.pid)
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except Exception:
                pass
            duration_ms = int((time.monotonic() - start) * 1000)
            raise TimeoutError(f"CLI subprocess timed out after {timeout_seconds}s")
        except asyncio.CancelledError:
            await kill_process_tree(proc.pid)
            raise
