from __future__ import annotations

import asyncio
import gc
import hashlib
import json
import os
import socket
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlparse

import httpx
import psutil

from app.core.config import config_manager, get_app_version
from app.core.logger import log_manager
from app.core.security import build_signed_headers
from app.core.storage import TaskStorage
from app.drivers.factory import CliDriverFactory
from app.services.file_manager import FileManager
from app.services.task_manager import TaskManager
from app.services.updater import SelfUpdater


_CACHED_HW_FINGERPRINT: Optional[str] = None


def _detect_hardware_fingerprint() -> str:
    """Return a stable, anonymized 32-char hex hardware fingerprint for this machine."""
    global _CACHED_HW_FINGERPRINT
    if _CACHED_HW_FINGERPRINT is not None:
        return _CACHED_HW_FINGERPRINT

    raw_id = ""
    if os.name == "nt":
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Cryptography",
                0,
                winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0),
            ) as key:
                val, _ = winreg.QueryValueEx(key, "MachineGuid")
                raw_id = str(val or "").strip()
        except Exception:
            raw_id = ""
    else:
        for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            try:
                if os.path.exists(path):
                    with open(path, "r", encoding="utf-8") as fh:
                        raw_id = fh.read().strip()
                    if raw_id:
                        break
            except Exception:
                continue

    if not raw_id:
        raw_id = f"{socket.gethostname().lower()}:{uuid.getnode():012x}"

    _CACHED_HW_FINGERPRINT = hashlib.sha256(f"aifactory:{raw_id}".encode("utf-8")).hexdigest()[:32]
    return _CACHED_HW_FINGERPRINT


def _detect_local_ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        sock.close()


class BackgroundScheduler:
    """
    Lightweight background loops:
    1. On startup: sends signed init handshake to {erp.base_url}/api/AiClient/init
       (registers new client with token or verifies trust & updates online status for existing client).
    2. Every 30s: sends signed heartbeat to {erp.base_url}/api/AiClient/heartbeat.
    3. Periodically cleans 7-day expired logs/files and runs lightweight GC.
    """

    def __init__(
        self,
        task_manager: TaskManager,
        file_manager: FileManager,
        storage: TaskStorage,
        updater: SelfUpdater,
        http_client: httpx.AsyncClient,
        drain_hook: Callable[[], Awaitable[None]],
    ) -> None:
        self.task_manager = task_manager
        self.file_manager = file_manager
        self.storage = storage
        self.updater = updater
        self.http_client = http_client
        self.drain_hook = drain_hook
        self._process = psutil.Process(os.getpid())
        self._tasks: List[asyncio.Task] = []
        self.last_heartbeat_ok: float = 0.0
        self.erp_trusted: bool = False
        self.erp_audit_status: int = -1
        self._init_done: bool = False
        self._last_quota_sync_at: float = 0.0
        self._last_quota_refresh_at: float = 0.0

    def _build_erp_url(self, path_key: str, default_path: str) -> str:
        base_url = str(config_manager.get("erp.base_url", "") or "").rstrip("/")
        if not base_url:
            return ""
        path = str(config_manager.get(f"erp.{path_key}", default_path) or default_path)
        if not path.startswith("/"):
            path = "/" + path
        return f"{base_url}{path}"

    async def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._erp_lifecycle_loop(), name="erp-init-heartbeat"),
            asyncio.create_task(self._cleanup_loop(), name="retention-cleanup"),
            asyncio.create_task(self._gc_loop(), name="periodic-gc"),
        ]
        log_manager.log_process("BackgroundScheduler started")

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _build_node_payload(
        self,
        include_token: bool = False,
        include_quota: bool = False,
        force_refresh_quota: bool = False,
    ) -> Dict[str, Any]:
        task_snap = self.task_manager.get_status_snapshot()
        mem_info = self._process.memory_info()
        sys_mem = psutil.virtual_memory()

        payload: Dict[str, Any] = {
            "client_id": config_manager.get("client.client_id", ""),
            "hardware_fingerprint": _detect_hardware_fingerprint(),
            "hostname": socket.gethostname(),
            "ip": _detect_local_ip(),
            "port": int(config_manager.get("server.port", 8787)),
            "version": get_app_version(),
            "timestamp": int(time.time()),
            "status": task_snap["state"],
            "task_metrics": task_snap,
            "pending_tasks": task_snap.get("pending_tasks", []),
            "running_tasks": task_snap.get("running_tasks", []),
            "system": {
                "cpu_percent": psutil.cpu_percent(interval=None),
                "memory_percent": sys_mem.percent,
                "process_rss_mb": round(mem_info.rss / (1024 * 1024), 2),
            },
        }
        if include_quota:
            unified = await CliDriverFactory.list_all_models_unified(force_refresh=force_refresh_quota)
            payload["providers"] = unified.get("providers", [])
            payload["models"] = unified.get("models", [])
            payload["quota"] = unified
        if include_token:
            payload["secret_token"] = str(config_manager.get("client.secret_token", ""))
        return payload

    async def _post_signed(self, url: str, payload: Dict[str, Any]) -> httpx.Response:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        parsed = urlparse(url)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        headers = build_signed_headers(
            client_id=str(config_manager.get("client.client_id", "")),
            secret_token=str(config_manager.get("client.secret_token", "")),
            method="POST",
            path=path,
            body=body,
        )
        headers["Content-Type"] = "application/json"
        app_id = str(config_manager.get("erp.app_id", "") or "").strip()
        app_token = str(config_manager.get("erp.app_token", "") or "").strip()
        if app_id and app_token:
            headers["App-Id"] = app_id
            headers["App-Token"] = app_token
        timeout_sec = int(config_manager.get("erp.http_timeout_seconds", 30))
        return await self.http_client.post(url, content=body, headers=headers, timeout=timeout_sec)

    async def _erp_lifecycle_loop(self) -> None:
        first_run = True
        while True:
            if not first_run:
                interval = max(5, int(config_manager.get("erp.heartbeat_interval_seconds", 30)))
                await asyncio.sleep(interval)
            first_run = False

            if not self._init_done:
                init_url = self._build_erp_url("init_path", "/api/AiClient/init")
                if not init_url:
                    continue
                try:
                    payload = await self._build_node_payload(
                        include_token=True,
                        include_quota=True,
                        force_refresh_quota=False,
                    )
                    self._last_quota_refresh_at = time.time()
                    resp = await self._post_signed(init_url, payload)
                    if self._handle_erp_response("init", init_url, resp):
                        self._init_done = True
                        self._last_quota_sync_at = time.time()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log_manager.log_error("ERP init handshake exception", url=init_url, error=str(exc))
            else:
                hb_url = self._build_erp_url("heartbeat_path", "/api/AiClient/heartbeat")
                if not hb_url:
                    continue
                try:
                    now = time.time()
                    quota_interval = max(60, int(config_manager.get("erp.quota_sync_interval_seconds", 1800)))
                    should_sync_quota = (now - self._last_quota_sync_at) >= quota_interval
                    should_force_refresh = should_sync_quota and ((now - self._last_quota_refresh_at) >= quota_interval)
                    payload = await self._build_node_payload(
                        include_token=False,
                        include_quota=should_sync_quota,
                        force_refresh_quota=should_force_refresh,
                    )
                    if should_force_refresh:
                        self._last_quota_refresh_at = time.time()
                    resp = await self._post_signed(hb_url, payload)
                    if self._handle_erp_response("heartbeat", hb_url, resp) and should_sync_quota:
                        self._last_quota_sync_at = time.time()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log_manager.log_error("ERP heartbeat exception", url=hb_url, error=str(exc))

    def _handle_erp_response(self, action: str, url: str, resp: httpx.Response) -> bool:
        if not (200 <= resp.status_code < 300):
            log_manager.log_error(
                f"ERP {action} returned non-2xx",
                url=url,
                status_code=resp.status_code,
                body=resp.text[:300],
            )
            return False

        try:
            body_json = resp.json()
        except Exception:
            log_manager.log_error(f"ERP {action} returned non-JSON", url=url, body=resp.text[:300])
            return False

        # ERP Rest::result returns code=0 on success; Rest::error returns HTTP 200 with code!=0
        if isinstance(body_json, dict) and "code" in body_json:
            try:
                biz_code = int(body_json.get("code"))
            except (TypeError, ValueError):
                biz_code = -1
            if biz_code != 0:
                msg = str(body_json.get("msg") or body_json.get("message") or "")
                log_manager.log_error(
                    f"ERP {action} rejected (code={biz_code}): {msg}",
                    url=url,
                    code=biz_code,
                    message=msg,
                )
                return False

        data = body_json.get("data") if isinstance(body_json, dict) and isinstance(body_json.get("data"), dict) else body_json
        if isinstance(data, dict):
            self.last_heartbeat_ok = time.time()
            if "trusted" in data:
                self.erp_trusted = bool(data["trusted"])
            if "audit_status" in data:
                self.erp_audit_status = int(data["audit_status"])
            log_manager.log_process(
                f"ERP {action} succeeded",
                url=url,
                trusted=self.erp_trusted,
                audit_status=self.erp_audit_status,
                is_new=data.get("is_new"),
            )

            # Handle optional version update directive piggybacked in ERP heartbeat response
            update_info = data.get("update")
            if isinstance(update_info, dict) and (update_info.get("version") or update_info.get("git_ref")):
                if config_manager.get("updater.auto_update_on_heartbeat", False) or update_info.get("force"):
                    asyncio.create_task(
                        self.updater.check_and_update(
                            target_version=str(update_info.get("version") or "") or None,
                            git_ref=str(update_info.get("git_ref") or "") or None,
                            force=bool(update_info.get("force", False)),
                            on_before_restart=self.drain_hook,
                        ),
                        name="erp-heartbeat-update",
                    )
            return True
        return False

    async def _cleanup_loop(self) -> None:
        while True:
            try:
                log_manager.cleanup_expired_logs()
                self.file_manager.cleanup_expired_files()
                db_days = int(config_manager.get("maintenance.task_db_retention_days", 30))
                removed_rows = self.storage.cleanup_old_tasks(retention_days=db_days)
                if removed_rows:
                    log_manager.log_process("Pruned old SQLite task records", removed_rows=removed_rows)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_manager.log_error("Maintenance cleanup error", exc_info=True, error=str(exc))
            interval = max(300, int(config_manager.get("maintenance.cleanup_interval_seconds", 3600)))
            await asyncio.sleep(interval)

    async def _gc_loop(self) -> None:
        while True:
            interval = max(60, int(config_manager.get("maintenance.gc_interval_seconds", 600)))
            await asyncio.sleep(interval)
            try:
                collected = gc.collect()
                if collected > 0:
                    log_manager.log_process("Periodic GC completed", collected_objects=collected)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
