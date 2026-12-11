from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.config import RUNTIME_DIR, config_manager
from app.core.logger import log_manager
from app.drivers.base import BaseCliDriver, InferenceRequest, InferenceResult
from app.drivers.factory import register_driver

EMPTY_WORKSPACE_DIR = RUNTIME_DIR / "empty_workspace"
TEMP_CODEX_DIR = RUNTIME_DIR / "tmp" / "codex"


@register_driver("codex")
class CodexCliDriver(BaseCliDriver):
    """
    Stateless LLM inference driver backed by OpenAI `codex exec`.
    - Runs inside isolated empty sandbox `runtime/empty_workspace` with `--sandbox read-only`
      and `--skip-git-repo-check` so no project files or commands are touched.
    - Supports `--model`, `--output-schema` (JSON schema), and `-o` final message capture.
    """

    def _resolve_binary(self) -> str:
        configured = str(config_manager.get("drivers.codex.binary", "") or "").strip()
        if configured and Path(configured).exists():
            return configured
        for candidate in ("codex", "codex.cmd", "codex.exe"):
            found = shutil.which(candidate)
            if found:
                return found
        raise FileNotFoundError(f"codex CLI binary not found (configured='{configured}')")

    @staticmethod
    def _build_clean_env() -> Dict[str, str]:
        env = os.environ.copy()
        for noisy_key in ("PWD", "OLDPWD", "VIRTUAL_ENV"):
            env.pop(noisy_key, None)
        return env

    async def invoke(self, req: InferenceRequest) -> InferenceResult:
        codex_bin = self._resolve_binary()
        EMPTY_WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
        TEMP_CODEX_DIR.mkdir(parents=True, exist_ok=True)

        model = (req.model or str(config_manager.get("drivers.codex.default_model", "gpt-5-codex"))).strip()
        timeout_sec = max(10, int(req.timeout_seconds or config_manager.get("worker.default_timeout_seconds", 300)))
        sandbox_mode = str(config_manager.get("drivers.codex.sandbox_mode", "read-only"))

        out_file = TEMP_CODEX_DIR / f"out_{req.task_id}_{uuid.uuid4().hex[:8]}.txt"
        schema_file: Optional[Path] = None

        cmd: List[str] = [
            codex_bin,
            "exec",
            "--skip-git-repo-check",
            "--sandbox",
            sandbox_mode,
            "--color",
            "never",
            "-C",
            str(EMPTY_WORKSPACE_DIR),
            "-o",
            str(out_file),
        ]
        if model:
            cmd.extend(["--model", model])

        try:
            if req.json_schema is not None:
                schema_file = TEMP_CODEX_DIR / f"schema_{req.task_id}_{uuid.uuid4().hex[:8]}.json"
                if isinstance(req.json_schema, str):
                    schema_file.write_text(req.json_schema, encoding="utf-8")
                else:
                    schema_file.write_text(
                        json.dumps(req.json_schema, ensure_ascii=False),
                        encoding="utf-8",
                    )
                cmd.extend(["--output-schema", str(schema_file)])

            # Pass prompt via stdin ("-") to avoid Windows command-line length limits
            cmd.append("-")

            log_manager.log_process(
                "Invoking codex stateless inference",
                task_id=req.task_id,
                model=model,
                prompt_len=len(req.prompt),
                has_schema=req.json_schema is not None,
                timeout_seconds=timeout_sec,
            )

            returncode, stdout, stderr, duration_ms = await self.run_subprocess(
                cmd=cmd,
                cwd=EMPTY_WORKSPACE_DIR,
                stdin_text=req.prompt,
                timeout_seconds=timeout_sec,
                env=self._build_clean_env(),
            )
            final_text = ""
            if out_file.exists():
                final_text = out_file.read_text(encoding="utf-8", errors="replace").strip()
            if not final_text:
                final_text = stdout.strip()
        except TimeoutError as exc:
            log_manager.log_error(
                "codex inference timed out",
                task_id=req.task_id,
                model=model,
                timeout_seconds=timeout_sec,
            )
            return InferenceResult(
                code=-2,
                text="",
                message=str(exc),
                provider="codex",
                model=model,
                duration_ms=timeout_sec * 1000,
            )
        finally:
            for tmp in (out_file, schema_file):
                if tmp and tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass

        if returncode != 0:
            err_detail = (stderr or stdout).strip()[:1000]
            log_manager.log_error(
                "codex CLI exited with non-zero code",
                task_id=req.task_id,
                model=model,
                returncode=returncode,
                stderr=err_detail,
            )
            return InferenceResult(
                code=-1,
                text=final_text,
                message=f"codex exit code {returncode}: {err_detail}",
                provider="codex",
                model=model,
                duration_ms=duration_ms,
            )

        return InferenceResult(
            code=0,
            text=final_text,
            message="ok",
            query_id=req.task_id,
            raw_response={"stdout_len": len(stdout)},
            provider="codex",
            model=model,
            duration_ms=duration_ms,
        )

    async def list_models(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        configured_models = config_manager.get(
            "drivers.codex.models",
            ["gpt-5-codex", "gpt-5", "o4-mini"],
        )
        return [
            {"id": str(m), "name": str(m), "provider": "codex"}
            for m in configured_models
        ]

    async def get_quota(self, force_refresh: bool = False) -> Dict[str, Any]:
        return {
            "provider": "codex",
            "fetched_at": int(time.time()),
            "items": [],
            "note": "codex CLI does not expose a local quota command; availability verified via binary check",
        }

    async def health_check(self) -> Dict[str, Any]:
        try:
            bin_path = self._resolve_binary()
            return {"provider": "codex", "available": True, "binary": bin_path}
        except Exception as exc:
            return {"provider": "codex", "available": False, "error": str(exc)}
