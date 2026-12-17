from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import RUNTIME_DIR, config_manager
from app.core.logger import log_manager
from app.drivers.base import BaseCliDriver, InferenceRequest, InferenceResult
from app.drivers.factory import register_driver

EMPTY_WORKSPACE_DIR = RUNTIME_DIR / "empty_workspace"
STATELESS_SETTINGS_PATH = RUNTIME_DIR / "agy_stateless_settings.json"
READONLY_MEDIA_SETTINGS_PATH = RUNTIME_DIR / "agy_readonly_media_settings.json"
TEMP_SCHEMA_DIR = RUNTIME_DIR / "tmp" / "schemas"
VISUAL_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf"}
READONLY_MEDIA_SETTINGS = {
    "permissions": {
        "allow": ["view_file"],
        "deny": [
            "run_command", "write_to_file", "replace_file_content", "multi_replace_file_content",
            "sed_file", "notebook_edit", "notebook_execution", "open_browser_url", "browser_subagent",
            "search_web", "read_url_content", "call_mcp_tool", "invoke_subagent", "run_workflow",
            "schedule", "delete_knowledge", "list_dir", "find_by_name", "grep_search",
            "generate_image", "send_command_input", "send_message", "define_subagent",
            "manage_subagents", "manage_task", "manage_inbox",
        ],
    }
}


SHANGHAI_TZ = timezone(timedelta(hours=8))


def _to_shanghai_time(iso_str: str) -> Optional[str]:
    text = iso_str.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text


EFFORT_ORDER = ("none", "low", "medium", "high", "xhigh", "max")
EFFORT_SUFFIX_RE = re.compile(r"^(?P<base>.+)-(?P<effort>none|low|medium|high|xhigh|max)$", re.IGNORECASE)
NAME_EFFORT_RE = re.compile(r"\s*\((?:none|low|medium|high|xhigh|max)\)\s*$", re.IGNORECASE)
NO_EFFORT_MODEL_PREFIXES = ("gemini-pro-orchestrator",)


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
        ro_desired = json.dumps(READONLY_MEDIA_SETTINGS, ensure_ascii=False, indent=2)
        if not READONLY_MEDIA_SETTINGS_PATH.exists() or READONLY_MEDIA_SETTINGS_PATH.read_text(encoding="utf-8") != ro_desired:
            READONLY_MEDIA_SETTINGS_PATH.write_text(ro_desired, encoding="utf-8")
        return STATELESS_SETTINGS_PATH

    @staticmethod
    def _build_clean_env() -> Dict[str, str]:
        """Keep essential OS/auth env vars while avoiding workspace leakage."""
        env = os.environ.copy()
        for noisy_key in ("PWD", "OLDPWD", "VIRTUAL_ENV"):
            env.pop(noisy_key, None)
        env.setdefault("AGY_CLI_DISABLE_AUTO_UPDATE", "true")
        return env

    async def invoke(self, req: InferenceRequest) -> InferenceResult:
        agy_bin = self._resolve_binary()
        stateless_settings_path = self._ensure_sandbox_files()

        raw_model = (req.model or str(config_manager.get("drivers.agy.default_model", "gemini-4-neon"))).strip()
        effort = (req.effort or str(config_manager.get("drivers.agy.default_effort", ""))).strip().lower()
        model, pass_effort_flag = await self._resolve_cli_model(raw_model, effort)
        timeout_sec = max(10, int(req.timeout_seconds or config_manager.get("worker.default_timeout_seconds", 300)))

        # Detect localized image/PDF attachments so agy can inspect them via read-only view_file
        visual_files = [
            str(Path(fp).resolve())
            for fp in (req.files or [])
            if Path(fp).suffix.lower() in VISUAL_EXTENSIONS and Path(fp).exists()
        ]
        add_dirs: List[str] = []
        if visual_files:
            seen_dirs = set()
            for vf in visual_files:
                parent_dir = str(Path(vf).parent)
                if parent_dir not in seen_dirs:
                    seen_dirs.add(parent_dir)
                    add_dirs.append(parent_dir)
            settings_path = READONLY_MEDIA_SETTINGS_PATH
            file_lines = "\n".join(f"- {vf}" for vf in visual_files)
            prompt_content = (
                f"{req.prompt}\n\n"
                f"[Attached visual/PDF files — use view_file to inspect them before answering; do NOT call any other tools]:\n"
                f"{file_lines}"
            ).strip()
        else:
            settings_path = stateless_settings_path
            prompt_content = (
                "[System rule: Answer directly from the provided prompt text. Do NOT attempt to invoke any tools.]\n\n"
                f"{req.prompt}"
            ).strip()

        # Pass prompt via stream-json stdin to completely bypass Windows 32KB CreateProcess command-line limit
        cmd: List[str] = [
            agy_bin,
            "--model",
            model,
            "--disable-slash-commands",
            "--settings",
            str(settings_path),
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--print-timeout",
            f"{timeout_sec}s",
        ]
        for ad in add_dirs:
            cmd.extend(["--add-dir", ad])

        if pass_effort_flag:
            cmd.extend(["--effort", pass_effort_flag])

        stdin_payload = json.dumps(
            {"event": "user", "message": {"content": prompt_content}},
            ensure_ascii=False,
        ) + "\n"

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
                prompt_len=len(prompt_content),
                visual_files_count=len(visual_files),
                has_schema=req.json_schema is not None,
                timeout_seconds=timeout_sec,
            )

            # Give outer subprocess wait a small grace buffer over agy --print-timeout
            returncode, stdout, stderr, duration_ms = await self.run_subprocess(
                cmd=cmd,
                cwd=EMPTY_WORKSPACE_DIR,
                stdin_text=stdin_payload,
                timeout_seconds=timeout_sec + 15,
                env=self._build_clean_env(),
            )
            if (
                returncode != 0
                and pass_effort_flag
                and "--effort is not supported" in (stderr or stdout).lower()
            ):
                log_manager.log_process(
                    "Model rejected --effort flag; retrying without --effort",
                    task_id=req.task_id,
                    model=model,
                    rejected_effort=pass_effort_flag,
                )
                retry_cmd = []
                skip_next = False
                for arg in cmd:
                    if skip_next:
                        skip_next = False
                        continue
                    if arg == "--effort":
                        skip_next = True
                        continue
                    retry_cmd.append(arg)
                returncode, stdout, stderr, retry_ms = await self.run_subprocess(
                    cmd=retry_cmd,
                    cwd=EMPTY_WORKSPACE_DIR,
                    stdin_text=stdin_payload,
                    timeout_seconds=timeout_sec + 15,
                    env=self._build_clean_env(),
                )
                duration_ms += retry_ms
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
            err_detail = (stderr or stdout).strip()[-1000:]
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
            raw_text = stdout.strip()
            if not raw_text:
                return InferenceResult(
                    code=-1,
                    text="",
                    message="agy returned empty output",
                    provider="agy",
                    model=model,
                    duration_ms=duration_ms,
                )
            return InferenceResult(
                code=0,
                text=raw_text,
                message="ok",
                provider="agy",
                model=model,
                duration_ms=duration_ms,
            )

        status = str(parsed.get("status", "SUCCESS")).upper()
        denied_actions = parsed.get("denied_actions") or []
        resp_text = str(parsed.get("response", "")).rstrip("\r\n")
        if not resp_text and parsed.get("structured_output") is not None:
            so = parsed.get("structured_output")
            resp_text = so if isinstance(so, str) else json.dumps(so, ensure_ascii=False)

        if status != "SUCCESS" or (not resp_text.strip()):
            err_msg = str(parsed.get("error") or parsed.get("message") or "")
            if not err_msg and denied_actions:
                err_msg = f"agy permission denied actions: {denied_actions}"
            if not err_msg:
                err_msg = f"agy returned empty response (status={status})"
            return InferenceResult(
                code=-1,
                text=resp_text,
                message=err_msg,
                query_id=str(parsed.get("conversation_id", "")),
                raw_response=parsed,
                provider="agy",
                model=model,
                duration_ms=duration_ms,
            )

        return InferenceResult(
            code=0,
            text=resp_text,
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
        # stream-json emits one NDJSON object per line; prefer the final {"event": "result", "result": {...}}
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not (line.startswith("{") and line.endswith("}")):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("event") == "result" and isinstance(obj.get("result"), dict):
                return obj["result"]
            if "status" in obj or "response" in obj:
                return obj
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
            reset_at = _to_shanghai_time(parts[3].strip()) if len(parts) >= 4 else None
            match = re.search(r"(\d+(?:\.\d+)?)", pct_str)
            remaining_pct: Optional[float] = float(match.group(1)) if match else None
            items.append(
                {
                    "group": group,
                    "metric": metric,
                    "remaining_text": pct_str,
                    "remaining_percent": remaining_pct,
                    "reset_at": reset_at,
                }
            )

        quota_data = {
            "provider": "agy",
            "fetched_at": int(time.time()),
            "items": items,
        }
        self._quota_cache = (time.time(), quota_data)
        return quota_data

    @staticmethod
    def _supports_effort_flag(model_id: str) -> bool:
        mid = str(model_id or "").strip().lower()
        return not any(mid.startswith(prefix) for prefix in NO_EFFORT_MODEL_PREFIXES)

    async def _resolve_cli_model(self, requested_model: str, requested_effort: str) -> Tuple[str, str]:
        """
        Resolve merged base model ID (e.g. 'gemini-4-neon' + effort='high') back to
        the concrete agy CLI model ID ('gemini-4-neon-high'). Full IDs pass through untouched.
        Models that do not accept --effort (e.g. gemini-pro-orchestrator*) always return empty effort.
        """
        if not self._supports_effort_flag(requested_model):
            return requested_model, ""

        if EFFORT_SUFFIX_RE.match(requested_model):
            return requested_model, ""

        try:
            raw_models = await self.list_models(force_refresh=False)
        except Exception:
            raw_models = []

        raw_ids = {str(m.get("id", "")).strip() for m in raw_models}
        if requested_model in raw_ids:
            return requested_model, (requested_effort if self._supports_effort_flag(requested_model) else "")

        chosen = requested_effort or "medium"
        candidate = f"{requested_model}-{chosen}"
        if candidate in raw_ids:
            return candidate, ""

        for fallback_effort in ("medium", "low", "high", "xhigh"):
            cand = f"{requested_model}-{fallback_effort}"
            if cand in raw_ids:
                return cand, ""

        return requested_model, (requested_effort if self._supports_effort_flag(requested_model) else "")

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

        # Merge effort-suffixed variants (e.g. gemini-4-neon-low/medium/high/xhigh -> gemini-4-neon)
        merged_order: List[str] = []
        merged_map: Dict[str, Dict[str, Any]] = {}
        for m in models:
            mid = str(m.get("id", "")).strip()
            mname = str(m.get("name", mid)).strip()
            match = EFFORT_SUFFIX_RE.match(mid)
            if match:
                base_id = match.group("base")
                effort_val = match.group("effort").lower()
                base_name = NAME_EFFORT_RE.sub("", mname).strip() or base_id
            else:
                base_id = mid
                effort_val = ""
                base_name = mname

            if base_id not in merged_map:
                merged_order.append(base_id)
                merged_map[base_id] = {
                    "id": base_id,
                    "name": base_name,
                    "efforts": [],
                }
            if effort_val and effort_val not in merged_map[base_id]["efforts"]:
                merged_map[base_id]["efforts"].append(effort_val)

        unified: List[Dict[str, Any]] = []
        for base_id in merged_order:
            item_meta = merged_map[base_id]
            efforts_sorted = sorted(
                item_meta["efforts"],
                key=lambda e: EFFORT_ORDER.index(e) if e in EFFORT_ORDER else 99,
            )
            default_effort = (
                "medium"
                if "medium" in efforts_sorted
                else (efforts_sorted[0] if efforts_sorted else None)
            )

            grp = match_group(base_id)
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
                    "id": base_id,
                    "name": item_meta["name"],
                    "group": grp["group"],
                    "efforts": efforts_sorted,
                    "default_effort": default_effort,
                    "available": available,
                    "quota": {
                        "weekly_remaining_pct": w_pct,
                        "weekly_reset_at": grp["weekly_reset_at"],
                        "five_hour_remaining_pct": None if w_pct == 0 else h5_pct,
                        "five_hour_reset_at": grp["five_hour_reset_at"],
                        "label": quota_label,
                    },
                    "display_label": f"{item_meta['name']} [{quota_label}]",
                }
            )
        return unified

    async def health_check(self) -> Dict[str, Any]:
        try:
            bin_path = self._resolve_binary()
            return {"provider": "agy", "available": True, "binary": bin_path}
        except Exception as exc:
            return {"provider": "agy", "available": False, "error": str(exc)}
