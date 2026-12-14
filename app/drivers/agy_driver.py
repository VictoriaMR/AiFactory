from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import RUNTIME_DIR, config_manager
from app.core.logger import log_manager
from app.drivers.base import BaseCliDriver, InferenceRequest, InferenceResult
from app.drivers.factory import register_driver

EMPTY_WORKSPACE_DIR = RUNTIME_DIR / "empty_workspace"
STATELESS_SETTINGS_PATH = RUNTIME_DIR / "agy_stateless_settings.json"
TEMP_SCHEMA_DIR = RUNTIME_DIR / "tmp" / "schemas"


@register_driver("agy")
class AgyCliDriver(BaseCliDriver):
    """
    Pure stateless LLM inference engine backed by `agy -p`.
    - Always executes in an isolated empty sandbox directory (`runtime/empty_workspace`).
    - Always passes `--disable-slash-commands` and session-scoped `--settings` to physically deny all tools.
    """

    def __init__(self) -> None:
        self._models_cache: Tuple[float, List[Dict[str, Any]]] = (0.0, [])
        self._quota_cache: Tuple[float, Dict[str, Any]] = (0.0, {})
        self._ensure_sandbox_files()

    def _resolve_binary(self) -> str:
        fallback = Path.home() / ".gemini" / "bin" / ("agy.exe" if os.name == "nt" else "agy")
        return self.resolve_binary(which_names=["agy", "agy.exe"], extra_candidates=[fallback])

    def _ensure_sandbox_files(self) -> Path:
        EMPTY_WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
        TEMP_SCHEMA_DIR.mkdir(parents=True, exist_ok=True)
        settings_obj = config_manager.get(
            "drivers.agy.stateless_settings",
            {"permissions": {"deny": ["*"]}},
        )
        STATELESS_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        desired = json.dumps(settings_obj, ensure_ascii=False, indent=2)
        if not STATELESS_SETTINGS_PATH.exists() or STATELESS_SETTINGS_PATH.read_text(encoding="utf-8") != desired:
            STATELESS_SETTINGS_PATH.write_text(desired, encoding="utf-8")
        return STATELESS_SETTINGS_PATH

    @staticmethod
    def _build_clean_env() -> Dict[str, str]:
        """Keep essential OS/auth env vars while avoiding workspace leakage."""
        env = os.environ.copy()
        for noisy_key in ("PWD", "OLDPWD", "VIRTUAL_ENV"):
            env.pop(noisy_key, None)
        return env

    async def invoke(self, req: InferenceRequest) -> InferenceResult:
        agy_bin = self._resolve_binary()
        settings_path = self._ensure_sandbox_files()

        model = (req.model or str(config_manager.get("drivers.agy.default_model", "gemini-4-neon-medium"))).strip()
        effort = (req.effort or str(config_manager.get("drivers.agy.default_effort", ""))).strip()
        timeout_sec = max(10, int(req.timeout_seconds or config_manager.get("worker.default_timeout_seconds", 300)))

        cmd: List[str] = [
            agy_bin,
            "-p",
            req.prompt,
            "--model",
            model,
            "--disable-slash-commands",
            "--settings",
            str(settings_path),
            "--output-format",
            "json",
            "--print-timeout",
            f"{timeout_sec}s",
        ]

        if effort:
            cmd.extend(["--effort", effort])

        schema_file: Optional[Path] = None
        try:
            if req.json_schema is not None:
                schema_file = TEMP_SCHEMA_DIR / f"schema_{req.task_id}_{uuid.uuid4().hex[:8]}.json"
                if isinstance(req.json_schema, str):
                    schema_file.write_text(req.json_schema, encoding="utf-8")
                else:
                    schema_file.write_text(
                        json.dumps(req.json_schema, ensure_ascii=False),
                        encoding="utf-8",
                    )
                cmd.extend(["--json-schema", str(schema_file)])

            log_manager.log_process(
                "Invoking agy stateless inference",
                task_id=req.task_id,
                model=model,
                effort=effort or None,
                prompt_len=len(req.prompt),
                has_schema=req.json_schema is not None,
                timeout_seconds=timeout_sec,
            )

            # Give outer subprocess wait a small grace buffer over agy --print-timeout
            returncode, stdout, stderr, duration_ms = await self.run_subprocess(
                cmd=cmd,
                cwd=EMPTY_WORKSPACE_DIR,
                timeout_seconds=timeout_sec + 15,
                env=self._build_clean_env(),
            )
        except TimeoutError as exc:
            log_manager.log_error(
                "agy inference timed out",
                task_id=req.task_id,
                model=model,
                timeout_seconds=timeout_sec,
            )
            return InferenceResult(
                code=-2,
                text="",
                message=str(exc),
                provider="agy",
                model=model,
                duration_ms=timeout_sec * 1000,
            )
        finally:
            if schema_file and schema_file.exists():
                try:
                    schema_file.unlink()
                except OSError:
                    pass

        if returncode != 0:
            err_detail = (stderr or stdout).strip()[:1000]
            log_manager.log_error(
                "agy CLI exited with non-zero code",
                task_id=req.task_id,
                model=model,
                returncode=returncode,
                stderr=err_detail,
            )
            return InferenceResult(
                code=-1,
                text="",
                message=f"agy exit code {returncode}: {err_detail}",
                provider="agy",
                model=model,
                duration_ms=duration_ms,
            )

        parsed = self._parse_json_stdout(stdout)
        if parsed is None:
            # Fallback if CLI returned plain text
            return InferenceResult(
                code=0,
                text=stdout.strip(),
                message="ok",
                provider="agy",
                model=model,
                duration_ms=duration_ms,
            )

        status = str(parsed.get("status", "SUCCESS")).upper()
        if status != "SUCCESS":
            err_msg = str(parsed.get("error") or parsed.get("message") or f"agy status={status}")
            return InferenceResult(
                code=-1,
                text=str(parsed.get("response", "")),
                message=err_msg,
                query_id=str(parsed.get("conversation_id", "")),
                raw_response=parsed,
                provider="agy",
                model=model,
                duration_ms=duration_ms,
            )

        return InferenceResult(
            code=0,
            text=str(parsed.get("response", "")).rstrip("\r\n"),
            message="ok",
            query_id=str(parsed.get("conversation_id", "")),
            raw_response={
                "conversation_id": parsed.get("conversation_id"),
                "duration_seconds": parsed.get("duration_seconds"),
                "num_turns": parsed.get("num_turns"),
                "usage": parsed.get("usage"),
            },
            provider="agy",
            model=model,
            duration_ms=duration_ms,
        )

    @staticmethod
    def _parse_json_stdout(stdout: str) -> Optional[Dict[str, Any]]:
        text = stdout.strip()
        if not text:
            return None
        try:
            obj = json.loads(text)
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            # In case status lines precede the JSON object, try the last JSON line
            for line in reversed(text.splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        continue
            return None

    async def list_models(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        ttl = int(config_manager.get("drivers.agy.models_cache_ttl_seconds", 300))
        cached_at, cached_items = self._models_cache
        if not force_refresh and cached_items and (time.time() - cached_at) < ttl:
            return cached_items

        agy_bin = self._resolve_binary()
        self._ensure_sandbox_files()
        returncode, stdout, stderr, _ = await self.run_subprocess(
            cmd=[agy_bin, "models"],
            cwd=EMPTY_WORKSPACE_DIR,
            timeout_seconds=30,
            env=self._build_clean_env(),
        )
        if returncode != 0:
            raise RuntimeError(f"agy models failed (exit={returncode}): {(stderr or stdout).strip()}")

        models: List[Dict[str, Any]] = []
        for raw_line in stdout.splitlines():
            line = raw_line.strip()
            if not line or line.lower().startswith("fetching "):
                continue
            if "\t" in line:
                model_id, display_name = line.split("\t", 1)
                models.append(
                    {
                        "id": model_id.strip(),
                        "name": display_name.strip(),
                        "provider": "agy",
                    }
                )
        self._models_cache = (time.time(), models)
        return models

    async def get_quota(self, force_refresh: bool = False) -> Dict[str, Any]:
        ttl = int(config_manager.get("drivers.agy.quota_cache_ttl_seconds", 60))
        cached_at, cached_data = self._quota_cache
        if not force_refresh and cached_data and (time.time() - cached_at) < ttl:
            return cached_data

        agy_bin = self._resolve_binary()
        self._ensure_sandbox_files()
        returncode, stdout, stderr, _ = await self.run_subprocess(
            cmd=[agy_bin, "usage"],
            cwd=EMPTY_WORKSPACE_DIR,
            timeout_seconds=30,
            env=self._build_clean_env(),
        )
        if returncode != 0:
            raise RuntimeError(f"agy usage failed (exit={returncode}): {(stderr or stdout).strip()}")

        items: List[Dict[str, Any]] = []
        for raw_line in stdout.splitlines():
            if not raw_line.strip():
                continue
            parts = raw_line.split("\t")
            if len(parts) < 3:
                continue
            group = parts[0].strip()
            metric = parts[1].strip()
            pct_str = parts[2].strip()
            reset_at = parts[3].strip() if len(parts) >= 4 else ""
            match = re.search(r"(\d+(?:\.\d+)?)", pct_str)
            remaining_pct: Optional[float] = float(match.group(1)) if match else None
            items.append(
                {
                    "group": group,
                    "metric": metric,
                    "remaining_text": pct_str,
                    "remaining_percent": remaining_pct,
                    "reset_at": reset_at or None,
                }
            )

        quota_data = {
            "provider": "agy",
            "fetched_at": int(time.time()),
            "items": items,
        }
        self._quota_cache = (time.time(), quota_data)
        return quota_data

    async def list_models_with_quota(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        models = await self.list_models(force_refresh=force_refresh)
        quota_raw = await self.get_quota(force_refresh=force_refresh)

        # Group usage metrics by normalized group name
        groups: Dict[str, Dict[str, Any]] = {}
        for item in quota_raw.get("items", []):
            grp_name = str(item.get("group", "")).strip()
            grp_key = grp_name.lower()
            entry = groups.setdefault(
                grp_key,
                {
                    "group": grp_name,
                    "weekly_remaining_pct": None,
                    "weekly_reset_at": None,
                    "five_hour_remaining_pct": None,
                    "five_hour_reset_at": None,
                },
            )
            metric = str(item.get("metric", "")).lower()
            pct = item.get("remaining_percent")
            reset_at = item.get("reset_at")
            if "weekly" in metric:
                entry["weekly_remaining_pct"] = int(round(pct)) if pct is not None else None
                entry["weekly_reset_at"] = reset_at
            elif "five hour" in metric or "5h" in metric:
                entry["five_hour_remaining_pct"] = int(round(pct)) if pct is not None else None
                entry["five_hour_reset_at"] = reset_at

        def match_group(model_id: str) -> Dict[str, Any]:
            mid = model_id.lower()
            if "claude" in mid or "gpt" in mid:
                for k, v in groups.items():
                    if "claude" in k or "gpt" in k:
                        return v
            else:
                for k, v in groups.items():
                    if "gemini" in k:
                        return v
            return {
                "group": "Other",
                "weekly_remaining_pct": None,
                "weekly_reset_at": None,
                "five_hour_remaining_pct": None,
                "five_hour_reset_at": None,
            }

        unified: List[Dict[str, Any]] = []
        for m in models:
            mid = str(m.get("id", ""))
            mname = str(m.get("name", mid))
            grp = match_group(mid)
            w_pct = grp["weekly_remaining_pct"]
            h5_pct = grp["five_hour_remaining_pct"]

            w_text = f"{w_pct}%" if w_pct is not None else "--"
            if w_pct == 0:
                h5_text = "disabled"
                available = False
            elif h5_pct == 0:
                h5_text = "0%"
                available = False
            else:
                h5_text = f"{h5_pct}%" if h5_pct is not None else "--"
                available = True

            quota_label = f"7d:{w_text} | 5h:{h5_text}"
            unified.append(
                {
                    "provider": "agy",
                    "id": mid,
                    "name": mname,
                    "group": grp["group"],
                    "available": available,
                    "quota": {
                        "weekly_remaining_pct": w_pct,
                        "weekly_reset_at": grp["weekly_reset_at"],
                        "five_hour_remaining_pct": None if w_pct == 0 else h5_pct,
                        "five_hour_reset_at": grp["five_hour_reset_at"],
                        "label": quota_label,
                    },
                    "display_label": f"{mname} [{quota_label}]",
                }
            )
        return unified

    async def health_check(self) -> Dict[str, Any]:
        try:
            bin_path = self._resolve_binary()
            return {"provider": "agy", "available": True, "binary": bin_path}
        except Exception as exc:
            return {"provider": "agy", "available": False, "error": str(exc)}
