from __future__ import annotations

import asyncio
import inspect
import json
import os
import time
import uuid
from abc import ABC, abstractmethod
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlparse

import httpx
import psutil
import websockets

from app.core.config import config_manager, get_app_version
from app.core.logger import log_manager
from app.core.security import build_signed_headers
from app.drivers.factory import CliDriverFactory
from app.services.task_manager import TaskManager
from app.services.updater import SelfUpdater


class ErpRuntimeBridge:
    """Shared ERP protocol helper used by both HTTP Pull and WebSocket transports."""

    def __init__(
        self,
        task_manager: TaskManager,
        updater: SelfUpdater,
        http_client: httpx.AsyncClient,
        drain_hook: Callable[[], Awaitable[None]],
    ) -> None:
        self.task_manager = task_manager
        self.updater = updater
        self.http_client = http_client
        self.drain_hook = drain_hook
        self._process = psutil.Process(os.getpid())

    async def build_heartbeat_payload(self, include_models: bool = True) -> Dict[str, Any]:
        task_snap = self.task_manager.get_status_snapshot()
        mem_info = self._process.memory_info()
        sys_mem = psutil.virtual_memory()
        quotas = await CliDriverFactory.get_all_quotas(force_refresh=False)
        models_summary: Dict[str, List[str]] = {}
        if include_models:
            all_models = await CliDriverFactory.list_all_models(force_refresh=False)
            for prov, items in all_models.items():
                models_summary[prov] = [
                    str(m["id"]) for m in items if isinstance(m, dict) and "id" in m
                ]

        return {
            "client_id": config_manager.get("client.client_id", ""),
            "version": get_app_version(),
            "mode": config_manager.get("erp.mode", "http_pull"),
            "timestamp": int(time.time()),
            "status": task_snap["state"],
            "task_metrics": task_snap,
            "providers": [p for p in CliDriverFactory.list_providers() if p != "mock"],
            "models": models_summary,
            "quota": quotas,
            "system": {
                "cpu_percent": psutil.cpu_percent(interval=None),
                "memory_percent": sys_mem.percent,
                "process_rss_mb": round(mem_info.rss / (1024 * 1024), 2),
            },
        }

    def sign_request(self, method: str, url: str, body: bytes) -> Dict[str, str]:
        parsed = urlparse(url)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        headers = build_signed_headers(
            client_id=str(config_manager.get("client.client_id", "")),
            secret_token=str(config_manager.get("client.secret_token", "")),
            method=method,
            path=path,
            body=body,
        )
        headers["Content-Type"] = "application/json"
        return headers

    async def post_signed_json(self, url: str, payload: Dict[str, Any], timeout: Optional[int] = None) -> httpx.Response:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = self.sign_request("POST", url, body)
        req_timeout = timeout or int(config_manager.get("erp.http_timeout_seconds", 30))
        return await self.http_client.post(url, content=body, headers=headers, timeout=req_timeout)

    async def deliver_http_callback(self, envelope: Dict[str, Any]) -> bool:
        callback_url = str(envelope.get("callback_url") or "").strip()
        if not callback_url:
            return False
        resp = await self.post_signed_json(callback_url, envelope)
        if 200 <= resp.status_code < 300:
            return True
        log_manager.log_error(
            "HTTP callback returned non-2xx",
            task_id=envelope.get("task_id"),
            callback_url=callback_url,
            status_code=resp.status_code,
            body=resp.text[:500],
        )
        return False

    async def execute_command(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        """Handle a single control command sent by ERP (over heartbeat response or WebSocket)."""
        cmd_id = str(cmd.get("command_id") or cmd.get("request_id") or uuid.uuid4().hex[:12])
        action = str(cmd.get("action") or cmd.get("type") or "").strip().lower()
        params = cmd.get("params") if isinstance(cmd.get("params"), dict) else cmd

        try:
            if action in ("config_push", "update_config"):
                patch = params.get("config") if isinstance(params.get("config"), dict) else params
                config_manager.update_from_remote(patch, persist=True)
                data: Any = {"config": config_manager.get_sanitized()}
            elif action in ("update", "update_cmd"):
                data = await self.updater.check_and_update(
                    target_version=params.get("version") or params.get("target_version"),
                    strategy=params.get("strategy"),
                    git_ref=params.get("git_ref"),
                    download_url=params.get("download_url"),
                    sha256=params.get("sha256"),
                    force=bool(params.get("force", False)),
                    on_before_restart=self.drain_hook,
                )
            elif action == "cancel_task":
                data = await self.task_manager.cancel_task(str(params.get("task_id", "")))
            elif action == "replay_callback":
                data = await self.task_manager.replay_task_callback(str(params.get("task_id", "")))
            elif action in ("query_status", "status"):
                data = await self.build_heartbeat_payload(include_models=False)
            elif action in ("query_quota", "refresh_quota"):
                data = await CliDriverFactory.get_all_quotas(force_refresh=True)
            elif action in ("query_models", "refresh_models"):
                data = await CliDriverFactory.list_all_models(force_refresh=True)
            elif action == "query_task":
                task_id = str(params.get("task_id", ""))
                data = self.task_manager.storage.get_task(task_id) or {"task_id": task_id, "status": "not_found"}
            else:
                return {"command_id": cmd_id, "action": action, "ok": False, "error": f"Unknown command: {action}"}

            return {"command_id": cmd_id, "action": action, "ok": True, "data": data}
        except Exception as exc:
            log_manager.log_error("Failed to execute ERP command", command_id=cmd_id, action=action, error=str(exc))
            return {"command_id": cmd_id, "action": action, "ok": False, "error": str(exc)}


class BaseErpTransport(ABC):
    mode_name: str = "base"

    def __init__(self, bridge: ErpRuntimeBridge) -> None:
        self.bridge = bridge

    @abstractmethod
    async def start(self) -> None:
        pass

    @abstractmethod
    async def stop(self) -> None:
        pass

    @abstractmethod
    async def deliver_task_result(self, envelope: Dict[str, Any]) -> bool:
        pass

    @abstractmethod
    def status(self) -> Dict[str, Any]:
        pass


class LocalOnlyTransport(BaseErpTransport):
    """Pure local mode when no external ERP URL is configured yet."""

    mode_name = "local_only"

    async def start(self) -> None:
        log_manager.log_process("ERP transport running in local_only mode (no outbound ERP connection)")

    async def stop(self) -> None:
        return

    async def deliver_task_result(self, envelope: Dict[str, Any]) -> bool:
        if envelope.get("callback_url"):
            return await self.bridge.deliver_http_callback(envelope)
        return True

    def status(self) -> Dict[str, Any]:
        return {"mode": self.mode_name, "connected": False}


class HttpPullTransport(BaseErpTransport):
    """
    Solution 1: Outbound HTTP Pull Mode (Zero NAT traversal required).
    - 30s heartbeat reports status, quota, models, version, and running_task_ids; receives config/update/commands.
    - Adaptive task pull loop only pulls when free_slots > 0, with exponential backoff when idle.
    - Delivers task results via signed HTTP POST to callback_url.
    """

    mode_name = "http_pull"

    def __init__(self, bridge: ErpRuntimeBridge) -> None:
        super().__init__(bridge)
        self._tasks: List[asyncio.Task] = []
        self._last_heartbeat_ok: float = 0.0
        self._last_pull_ok: float = 0.0
        self._last_error: str = ""

    def _build_url(self, path_key: str, default_path: str) -> str:
        base_url = str(config_manager.get("erp.base_url", "") or "").rstrip("/")
        if not base_url:
            return ""
        path = str(config_manager.get(f"erp.{path_key}", default_path) or default_path)
        if not path.startswith("/"):
            path = "/" + path
        return f"{base_url}{path}"

    async def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._heartbeat_loop(), name="erp-http-heartbeat"),
            asyncio.create_task(self._pull_loop(), name="erp-http-pull"),
        ]
        log_manager.log_process(
            "HttpPullTransport started",
            base_url=config_manager.get("erp.base_url", ""),
            heartbeat_interval=config_manager.get("erp.heartbeat_interval_seconds", 30),
        )

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def deliver_task_result(self, envelope: Dict[str, Any]) -> bool:
        return await self.bridge.deliver_http_callback(envelope)

    def status(self) -> Dict[str, Any]:
        return {
            "mode": self.mode_name,
            "base_url": config_manager.get("erp.base_url", ""),
            "last_heartbeat_ok": self._last_heartbeat_ok,
            "last_pull_ok": self._last_pull_ok,
            "last_error": self._last_error,
        }

    async def _heartbeat_loop(self) -> None:
        while True:
            interval = max(5, int(config_manager.get("erp.heartbeat_interval_seconds", 30)))
            url = self._build_url("heartbeat_path", "/api/ai_gateway/heartbeat")
            if url:
                try:
                    payload = await self.bridge.build_heartbeat_payload(include_models=True)
                    resp = await self.bridge.post_signed_json(url, payload)
                    if 200 <= resp.status_code < 300:
                        self._last_heartbeat_ok = time.time()
                        self._last_error = ""
                        log_manager.log_process(
                            "ERP heartbeat sent",
                            mode="http_pull",
                            status=payload["status"],
                            running=payload["task_metrics"]["running_count"],
                            pending=payload["task_metrics"]["pending_count"],
                        )
                        await self._handle_heartbeat_response(resp)
                    else:
                        self._last_error = f"heartbeat HTTP {resp.status_code}"
                        log_manager.log_error(
                            "ERP heartbeat failed",
                            status_code=resp.status_code,
                            body=resp.text[:300],
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._last_error = str(exc)
                    log_manager.log_error("ERP heartbeat exception", error=str(exc))
            await asyncio.sleep(interval)

    async def _handle_heartbeat_response(self, resp: httpx.Response) -> None:
        try:
            body = resp.json()
        except Exception:
            return
        if not isinstance(body, dict):
            return
        data = body.get("data") if isinstance(body.get("data"), dict) else body

        # 1. Config patch
        if isinstance(data.get("config"), dict) and data["config"]:
            try:
                config_manager.update_from_remote(data["config"], persist=True)
                log_manager.log_process("Applied config patch from ERP heartbeat")
            except Exception as exc:
                log_manager.log_error("Failed applying heartbeat config patch", error=str(exc))

        # 2. Piggybacked tasks (optional)
        if isinstance(data.get("tasks"), list):
            for task_payload in data["tasks"]:
                if isinstance(task_payload, dict):
                    try:
                        await self.bridge.task_manager.submit_task(task_payload, source="erp_heartbeat")
                    except Exception as exc:
                        log_manager.log_error("Failed enqueueing heartbeat task", error=str(exc))

        # 3. Control commands (query/cancel/replay/refresh)
        if isinstance(data.get("commands"), list):
            cmd_url = self._build_url("command_result_path", "/api/ai_gateway/command_result")
            for cmd in data["commands"]:
                if not isinstance(cmd, dict):
                    continue
                res = await self.bridge.execute_command(cmd)
                if cmd_url:
                    try:
                        await self.bridge.post_signed_json(cmd_url, res)
                    except Exception as exc:
                        log_manager.log_error("Failed reporting command result", error=str(exc))

        # 4. Version update directive
        update_info = data.get("update")
        if isinstance(update_info, dict) and update_info.get("version"):
            if config_manager.get("updater.auto_update_on_heartbeat", False) or update_info.get("force"):
                await self.bridge.updater.check_and_update(
                    target_version=str(update_info.get("version")),
                    strategy=update_info.get("strategy"),
                    git_ref=update_info.get("git_ref"),
                    download_url=update_info.get("download_url"),
                    sha256=update_info.get("sha256"),
                    force=bool(update_info.get("force", False)),
                    on_before_restart=self.bridge.drain_hook,
                )

    async def _pull_loop(self) -> None:
        min_interval = max(1, int(config_manager.get("erp.pull_min_interval_seconds", 3)))
        max_interval = max(min_interval, int(config_manager.get("erp.pull_max_interval_seconds", 15)))
        current_interval = min_interval

        while True:
            try:
                url = self._build_url("pull_task_path", "/api/ai_gateway/pull_tasks")
                free_slots = self.bridge.task_manager.free_slots
                if not url or free_slots <= 0:
                    await asyncio.sleep(min_interval)
                    continue

                payload = {
                    "client_id": config_manager.get("client.client_id", ""),
                    "max_tasks": free_slots,
                    "providers": [p for p in CliDriverFactory.list_providers() if p != "mock"],
                }
                resp = await self.bridge.post_signed_json(url, payload)
                if 200 <= resp.status_code < 300:
                    self._last_pull_ok = time.time()
                    body = resp.json() if resp.content else {}
                    data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), (dict, list)) else body
                    tasks_list = data.get("tasks", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])

                    enqueued = 0
                    for task_item in tasks_list:
                        if isinstance(task_item, dict):
                            try:
                                await self.bridge.task_manager.submit_task(task_item, source="erp_http_pull")
                                enqueued += 1
                            except Exception as exc:
                                log_manager.log_error("Failed enqueueing pulled task", error=str(exc))

                    if enqueued > 0:
                        current_interval = min_interval
                    else:
                        current_interval = min(max_interval, int(current_interval * 1.5) + 1)
                else:
                    current_interval = min(max_interval, current_interval * 2)
                    log_manager.log_error("ERP pull_tasks HTTP error", status_code=resp.status_code)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = str(exc)
                current_interval = min(max_interval, current_interval * 2)
                log_manager.log_error("ERP pull_tasks exception", error=str(exc))

            await asyncio.sleep(current_interval)


class WebSocketTransport(BaseErpTransport):
    """
    Solution 2: Outbound Persistent WebSocket Mode (Zero NAT traversal required).
    - Maintains an authenticated outbound WebSocket connection to ERP with auto-reconnect.
    - Sends 30s heartbeat frames + protocol-level ping/pong keepalive.
    - Receives real-time task_dispatch, config_push, update_cmd, query_status/quota/task, cancel_task.
    - Delivers task_result frames over WS with ack confirmation (falls back to HTTP callback if offline).
    """

    mode_name = "websocket"

    def __init__(self, bridge: ErpRuntimeBridge) -> None:
        super().__init__(bridge)
        self._runner_task: Optional[asyncio.Task] = None
        self._ws: Optional[Any] = None
        self._send_lock = asyncio.Lock()
        self._connected: bool = False
        self._pending_result_acks: Dict[str, asyncio.Future] = {}
        self._last_heartbeat_ok: float = 0.0
        self._last_error: str = ""

    async def start(self) -> None:
        self._runner_task = asyncio.create_task(self._connection_loop(), name="erp-ws-client")
        log_manager.log_process(
            "WebSocketTransport started",
            ws_url=config_manager.get("erp.ws_url", ""),
        )

    async def stop(self) -> None:
        if self._runner_task:
            self._runner_task.cancel()
            try:
                await self._runner_task
            except asyncio.CancelledError:
                pass
            self._runner_task = None
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        self._connected = False

    def status(self) -> Dict[str, Any]:
        return {
            "mode": self.mode_name,
            "ws_url": config_manager.get("erp.ws_url", ""),
            "connected": self._connected,
            "last_heartbeat_ok": self._last_heartbeat_ok,
            "last_error": self._last_error,
        }

    async def _send_json(self, frame: Dict[str, Any]) -> bool:
        if not self._connected or self._ws is None:
            return False
        raw = json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
        async with self._send_lock:
            if not self._connected or self._ws is None:
                return False
            await self._ws.send(raw)
        return True

    async def deliver_task_result(self, envelope: Dict[str, Any]) -> bool:
        if not self._connected or self._ws is None:
            return False
        req_id = f"res_{uuid.uuid4().hex[:12]}"
        loop = asyncio.get_running_loop()
        ack_future: asyncio.Future = loop.create_future()
        self._pending_result_acks[req_id] = ack_future

        frame = {
            "type": "task_result",
            "request_id": req_id,
            "task_id": envelope.get("task_id"),
            "data": envelope,
        }
        try:
            sent = await self._send_json(frame)
            if not sent:
                return False
            ack_ok = await asyncio.wait_for(ack_future, timeout=10.0)
            return bool(ack_ok)
        except Exception as exc:
            log_manager.log_error(
                "WebSocket task_result delivery/ack failed",
                task_id=envelope.get("task_id"),
                error=str(exc),
            )
            return False
        finally:
            self._pending_result_acks.pop(req_id, None)

    async def _connection_loop(self) -> None:
        min_delay = max(1, int(config_manager.get("erp.ws_reconnect_min_seconds", 2)))
        max_delay = max(min_delay, int(config_manager.get("erp.ws_reconnect_max_seconds", 60)))
        delay = min_delay

        while True:
            ws_url = str(config_manager.get("erp.ws_url", "") or "").strip()
            if not ws_url:
                await asyncio.sleep(5)
                continue

            try:
                parsed = urlparse(ws_url)
                path = parsed.path or "/"
                if parsed.query:
                    path = f"{path}?{parsed.query}"
                auth_headers = build_signed_headers(
                    client_id=str(config_manager.get("client.client_id", "")),
                    secret_token=str(config_manager.get("client.secret_token", "")),
                    method="GET",
                    path=path,
                    body=b"",
                )
                ping_interval = int(config_manager.get("erp.ws_ping_interval_seconds", 20))
                ping_timeout = int(config_manager.get("erp.ws_ping_timeout_seconds", 10))

                connect_kwargs: Dict[str, Any] = {
                    "ping_interval": ping_interval,
                    "ping_timeout": ping_timeout,
                    "max_size": 16 * 1024 * 1024,
                }
                sig_params = inspect.signature(websockets.connect).parameters
                if "additional_headers" in sig_params:
                    connect_kwargs["additional_headers"] = auth_headers
                else:
                    connect_kwargs["extra_headers"] = auth_headers

                async with websockets.connect(ws_url, **connect_kwargs) as ws:
                    self._ws = ws
                    self._connected = True
                    self._last_error = ""
                    delay = min_delay
                    log_manager.log_process("Connected to ERP WebSocket", ws_url=ws_url)

                    hb_task = asyncio.create_task(self._ws_heartbeat_loop(), name="erp-ws-heartbeat")
                    try:
                        async for raw_msg in ws:
                            await self._handle_message(raw_msg)
                    finally:
                        hb_task.cancel()
                        try:
                            await hb_task
                        except asyncio.CancelledError:
                            pass
                        self._connected = False
                        self._ws = None
                        for fut in self._pending_result_acks.values():
                            if not fut.done():
                                fut.set_result(False)
                        self._pending_result_acks.clear()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._connected = False
                self._ws = None
                self._last_error = str(exc)
                log_manager.log_error(
                    "ERP WebSocket disconnected; will reconnect",
                    ws_url=ws_url,
                    retry_in_seconds=delay,
                    error=str(exc),
                )
                await asyncio.sleep(delay)
                delay = min(max_delay, delay * 2)

    async def _ws_heartbeat_loop(self) -> None:
        while True:
            interval = max(5, int(config_manager.get("erp.heartbeat_interval_seconds", 30)))
            try:
                payload = await self.bridge.build_heartbeat_payload(include_models=True)
                frame = {
                    "type": "heartbeat",
                    "request_id": f"hb_{uuid.uuid4().hex[:10]}",
                    "data": payload,
                }
                if await self._send_json(frame):
                    self._last_heartbeat_ok = time.time()
                    log_manager.log_process(
                        "ERP WebSocket heartbeat sent",
                        status=payload["status"],
                        running=payload["task_metrics"]["running_count"],
                        pending=payload["task_metrics"]["pending_count"],
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_manager.log_error("ERP WebSocket heartbeat error", error=str(exc))
            await asyncio.sleep(interval)

    async def _handle_message(self, raw_msg: Any) -> None:
        if isinstance(raw_msg, bytes):
            raw_msg = raw_msg.decode("utf-8", errors="replace")
        try:
            msg = json.loads(raw_msg)
        except json.JSONDecodeError:
            log_manager.log_error("Received non-JSON WebSocket frame", raw=str(raw_msg)[:200])
            return

        if not isinstance(msg, dict):
            return

        msg_type = str(msg.get("type") or "").strip().lower()
        req_id = str(msg.get("request_id") or uuid.uuid4().hex[:10])
        data = msg.get("data") if isinstance(msg.get("data"), dict) else msg

        if msg_type in ("result_ack", "task_result_ack"):
            fut = self._pending_result_acks.get(req_id)
            if fut and not fut.done():
                fut.set_result(bool(msg.get("ok", True)))
            return

        if msg_type == "heartbeat_ack":
            return

        if msg_type == "task_dispatch":
            try:
                res = await self.bridge.task_manager.submit_task(data, source="erp_websocket")
                await self._send_json(
                    {"type": "task_ack", "request_id": req_id, "ok": True, "data": res}
                )
            except Exception as exc:
                await self._send_json(
                    {
                        "type": "task_ack",
                        "request_id": req_id,
                        "ok": False,
                        "task_id": data.get("task_id"),
                        "error": str(exc),
                    }
                )
            return

        # All other control commands (config_push, update_cmd, query_status, query_quota, query_models, query_task, cancel_task, replay_callback)
        res = await self.bridge.execute_command(
            {"command_id": req_id, "action": msg_type, "params": data}
        )
        await self._send_json(
            {
                "type": f"{msg_type}_ack",
                "request_id": req_id,
                "ok": res.get("ok", False),
                "data": res.get("data"),
                "error": res.get("error"),
            }
        )


def create_erp_transport(bridge: ErpRuntimeBridge) -> BaseErpTransport:
    mode = str(config_manager.get("erp.mode", "http_pull")).strip().lower()
    if mode == "websocket":
        return WebSocketTransport(bridge)
    if mode == "http_pull":
        if not config_manager.get("erp.base_url"):
            return LocalOnlyTransport(bridge)
        return HttpPullTransport(bridge)
    return LocalOnlyTransport(bridge)
