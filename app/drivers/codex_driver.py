from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.config import RUNTIME_DIR, config_manager
from app.core.logger import log_manager
from app.drivers.base import BaseCliDriver, InferenceRequest, InferenceResult
from app.drivers.factory import register_driver

EMPTY_WORKSPACE_DIR = RUNTIME_DIR / "empty_workspace"
TEMP_CODEX_DIR = RUNTIME_DIR / "tmp" / "codex"
SHANGHAI_TZ = timezone(timedelta(hours=8))
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def _ts_to_shanghai(val: Any) -> Optional[str]:
    if val is None or val == "":
        return None
    try:
        if isinstance(val, (int, float)):
            return datetime.fromtimestamp(float(val), tz=timezone.utc).astimezone(SHANGHAI_TZ).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        s = str(val).strip()
        if s.isdigit():
            return datetime.fromtimestamp(float(s), tz=timezone.utc).astimezone(SHANGHAI_TZ).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(val)


@register_driver("codex")
class CodexCliDriver(BaseCliDriver):
    """
    Stateless LLM inference driver backed by OpenAI `codex exec`.
    - Runs inside isolated empty sandbox `runtime/empty_workspace` with `--sandbox read-only`
      and `--skip-git-repo-check`.
    - Reads real available models & efforts from `~/.codex/models_cache.json`.
    - Reads latest 5h/7d rate-limit quota telemetry from `~/.codex/sessions/**/*.jsonl`.
    """

    def _codex_home(self) -> Path:
        env_home = os.environ.get("CODEX_HOME", "").strip()
        return Path(env_home) if env_home else (Path.home() / ".codex")

    def _resolve_binary(self) -> str:
        return self.resolve_binary(which_names=["codex.cmd", "codex.exe", "codex"])

    @classmethod
    def _normalize_strict_schema(cls, node: Any) -> Any:
        """OpenAI strict JSON Schema requires additionalProperties=false on every object node."""
        if isinstance(node, dict):
            out = {k: cls._normalize_strict_schema(v) for k, v in node.items()}
            if out.get("type") == "object" and "additionalProperties" not in out:
                out["additionalProperties"] = False
            return out
        if isinstance(node, list):
            return [cls._normalize_strict_schema(item) for item in node]
        return node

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

        model = (req.model or str(config_manager.get("drivers.codex.default_model", ""))).strip()
        effort = (req.effort or str(config_manager.get("drivers.codex.default_effort", ""))).strip().lower()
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
        if effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])

        for fp in req.files:
            if Path(fp).suffix.lower() in IMAGE_EXTENSIONS and Path(fp).exists():
                cmd.extend(["-i", str(fp)])

        try:
            if req.json_schema is not None:
                schema_file = TEMP_CODEX_DIR / f"schema_{req.task_id}_{uuid.uuid4().hex[:8]}.json"
                schema_obj = req.json_schema
                if isinstance(schema_obj, str):
                    try:
                        schema_obj = json.loads(schema_obj)
                    except Exception:
                        schema_obj = None
                if schema_obj is not None:
                    normalized = self._normalize_strict_schema(schema_obj)
                    schema_file.write_text(
                        json.dumps(normalized, ensure_ascii=False),
                        encoding="utf-8",
                    )
                else:
                    schema_file.write_text(str(req.json_schema), encoding="utf-8")
                cmd.extend(["--output-schema", str(schema_file)])

            cmd.append("-")

            log_manager.log_process(
                "Invoking codex stateless inference",
                task_id=req.task_id,
                model=model,
                effort=effort or None,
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
            raw_err = (stderr or stdout).strip()
            # Keep the tail because codex prints banner + prompt at the top and ERROR lines at the bottom
            err_detail = raw_err[-1000:] if len(raw_err) > 1000 else raw_err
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

    def _read_models_cache(self) -> List[Dict[str, Any]]:
        mc = self._codex_home() / "models_cache.json"
        if not mc.exists():
            return []
        try:
            raw = json.loads(mc.read_text(encoding="utf-8", errors="replace"))
            items = raw.get("models", []) if isinstance(raw, dict) else raw
            if not isinstance(items, list):
                return []
            result: List[Dict[str, Any]] = []
            for m in items:
                if not isinstance(m, dict):
                    continue
                if str(m.get("visibility", "list")).lower() == "hide":
                    continue
                slug = str(m.get("slug") or m.get("id") or "").strip()
                if not slug:
                    continue
                name = str(m.get("display_name") or slug).strip()
                efforts = [
                    str(x.get("effort")).lower()
                    for x in (m.get("supported_reasoning_levels") or [])
                    if isinstance(x, dict) and x.get("effort")
                ]
                default_effort = str(m.get("default_reasoning_level") or "").lower() or (
                    "medium" if "medium" in efforts else (efforts[0] if efforts else None)
                )
                result.append(
                    {
                        "id": slug,
                        "name": name,
                        "provider": "codex",
                        "efforts": efforts,
                        "default_effort": default_effort,
                    }
                )
            return result
        except Exception:
            return []

    def _read_latest_rate_limits(self) -> Optional[Dict[str, Any]]:
        sessions_dir = self._codex_home() / "sessions"
        if not sessions_dir.exists():
            return None
        try:
            files = sorted(
                sessions_dir.rglob("*.jsonl"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for fp in files[:10]:
                latest: Optional[Dict[str, Any]] = None
                for line in fp.read_text(encoding="utf-8", errors="replace").splitlines():
                    if "rate_limits" not in line:
                        continue
                    try:
                        obj = json.loads(line)
                        payload = obj.get("payload", obj)
                        if isinstance(payload, dict) and isinstance(payload.get("rate_limits"), dict):
                            latest = payload["rate_limits"]
                    except Exception:
                        continue
                if latest:
                    return latest
        except Exception:
            pass
        return None

    async def list_models(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        cached = self._read_models_cache()
        if cached:
            return cached
        configured_models = config_manager.get(
            "drivers.codex.models",
            ["gpt-5-codex", "gpt-5", "o4-mini"],
        )
        return [
            {"id": str(m), "name": str(m), "provider": "codex", "efforts": [], "default_effort": None}
            for m in configured_models
        ]

    @staticmethod
    def _extract_quota_windows(rl: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Classify primary/secondary rate-limit windows by window_minutes (e.g. 10080=7d, 300=5h)."""
        res: Dict[str, Any] = {
            "w_pct": None,
            "w_reset": None,
            "h5_pct": None,
            "h5_reset": None,
        }
        if not isinstance(rl, dict):
            return res

        for key in ("primary", "secondary"):
            win = rl.get(key)
            if not isinstance(win, dict) or win.get("used_percent") is None:
                continue
            rem = max(0, min(100, int(round(100 - float(win["used_percent"])))))
            reset_str = _ts_to_shanghai(win.get("resets_at"))
            win_mins = win.get("window_minutes")

            # 10080 mins = 7 days; >= 1440 mins (1 day) -> weekly bucket; otherwise 5h bucket
            if isinstance(win_mins, (int, float)) and win_mins >= 1440:
                is_weekly = True
            elif isinstance(win_mins, (int, float)) and win_mins > 0:
                is_weekly = False
            else:
                is_weekly = (key == "secondary")

            if is_weekly:
                res["w_pct"] = rem
                res["w_reset"] = reset_str
            else:
                res["h5_pct"] = rem
                res["h5_reset"] = reset_str
        return res

    async def get_quota(self, force_refresh: bool = False) -> Dict[str, Any]:
        rl = self._read_latest_rate_limits()
        wins = self._extract_quota_windows(rl)
        items: List[Dict[str, Any]] = []
        if wins["w_pct"] is not None:
            items.append(
                {
                    "group": "Codex",
                    "metric": "Weekly Limit Remaining",
                    "remaining_text": f"{wins['w_pct']}%",
                    "remaining_percent": wins["w_pct"],
                    "reset_at": wins["w_reset"],
                }
            )
        if wins["h5_pct"] is not None:
            items.append(
                {
                    "group": "Codex",
                    "metric": "Five Hour Limit Remaining",
                    "remaining_text": f"{wins['h5_pct']}%",
                    "remaining_percent": wins["h5_pct"],
                    "reset_at": wins["h5_reset"],
                }
            )
        return {
            "provider": "codex",
            "fetched_at": int(time.time()),
            "items": items,
            "note": "" if items else "codex CLI 无独立查额度子命令，需执行至少 1 次 codex 对话后从本地会话采集最新限流快照",
        }

    async def list_models_with_quota(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        models = await self.list_models(force_refresh=force_refresh)
        rl = self._read_latest_rate_limits()
        wins = self._extract_quota_windows(rl)

        w_pct: Optional[int] = wins["w_pct"]
        w_reset: Optional[str] = wins["w_reset"]
        h5_pct: Optional[int] = wins["h5_pct"]
        h5_reset: Optional[str] = wins["h5_reset"]

        if w_pct is not None or h5_pct is not None:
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
        else:
            available = True
            quota_label = "未采集(执行1次后同步)"

        unified: List[Dict[str, Any]] = []
        for m in models:
            mid = str(m.get("id", ""))
            mname = str(m.get("name", mid))
            unified.append(
                {
                    "provider": "codex",
                    "id": mid,
                    "name": mname,
                    "group": "Codex",
                    "efforts": m.get("efforts", []),
                    "default_effort": m.get("default_effort"),
                    "available": available,
                    "quota": {
                        "weekly_remaining_pct": w_pct,
                        "weekly_reset_at": w_reset,
                        "five_hour_remaining_pct": None if w_pct == 0 else h5_pct,
                        "five_hour_reset_at": h5_reset,
                        "label": quota_label,
                    },
                    "display_label": f"{mname} [{quota_label}]" if (w_pct is not None or h5_pct is not None) else f"[codex] {mname}",
                }
            )
        return unified

    async def health_check(self) -> Dict[str, Any]:
        try:
            bin_path = self._resolve_binary()
            return {"provider": "codex", "available": True, "binary": bin_path}
        except Exception as exc:
            return {"provider": "codex", "available": False, "error": str(exc)}
