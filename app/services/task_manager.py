from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlparse

import httpx

from app.core.config import config_manager
from app.core.logger import log_manager
from app.core.security import build_signed_headers
from app.core.storage import TaskStorage
from app.drivers.base import InferenceRequest, InferenceResult
from app.drivers.factory import CliDriverFactory
from app.services.file_manager import FileManager


class TaskManager:
    """
    Unified sync/async inference orchestrator:
    - Sync mode (default): runs under the concurrency semaphore and returns InferenceResult directly.
    - Async mode (sync=False): persists task to SQLite, dispatches via asyncio.Queue to worker pool,
      and delivers signed HTTP POST callback to callback_url with exponential backoff retry.
    """

    def __init__(
        self,
        storage: TaskStorage,
        file_manager: FileManager,
        http_client: httpx.AsyncClient,
    ) -> None:
        self.storage = storage
        self.file_manager = file_manager
        self.http_client = http_client

        self._max_concurrency = max(1, int(config_manager.get("worker.max_concurrency", 1)))
        self._queue_max_size = max(10, int(config_manager.get("worker.queue_max_size", 100)))
        self._queue: asyncio.Queue[str] = asyncio.Queue(maxsize=self._queue_max_size)
        self._semaphore = asyncio.Semaphore(self._max_concurrency)
        self._workers: List[asyncio.Task] = []
        self._retry_loop_task: Optional[asyncio.Task] = None

        self._running_tasks: Dict[str, asyncio.Task] = {}
        self._cancelled_task_ids: Set[str] = set()
        self._last_finished_at: Dict[str, float] = {}
        self._consecutive_async_counts: Dict[str, int] = {}
        self._accepting_tasks: bool = True
        self._started: bool = False

    def get_status_snapshot(self, include_tasks: bool = True) -> Dict[str, Any]:
        running = list(self._running_tasks.keys())
        pending = self._queue.qsize()
        free_slots = max(0, self._max_concurrency - len(running) - pending) if self._accepting_tasks else 0
        state = "updating" if not self._accepting_tasks else ("busy" if len(running) >= self._max_concurrency else "idle")
        snap: Dict[str, Any] = {
            "state": state,
            "accepting_tasks": self._accepting_tasks,
            "max_concurrency": self._max_concurrency,
            "running_count": len(running),
            "pending_count": pending,
            "free_slots": free_slots,
            "running_task_ids": running,
        }
        if include_tasks:
            pending_rows = self.storage.list_tasks(statuses=["pending"], limit=50)
            running_rows = self.storage.list_tasks(statuses=["running"], limit=20)
            snap["pending_task_ids"] = [r["task_id"] for r in pending_rows]
            snap["pending_tasks"] = pending_rows
            snap["running_tasks"] = running_rows
        return snap

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._accepting_tasks = True

        recoverable = self.storage.get_recoverable_tasks()
        for row in recoverable:
            try:
                self._queue.put_nowait(row["task_id"])
            except asyncio.QueueFull:
                break
        if recoverable:
            log_manager.log_process("Recovered unfinished tasks from SQLite", count=len(recoverable))

        for idx in range(self._max_concurrency):
            self._workers.append(asyncio.create_task(self._worker_loop(idx), name=f"worker-{idx}"))

        self._retry_loop_task = asyncio.create_task(self._callback_retry_loop(), name="callback-retry")
        log_manager.log_process("TaskManager started", max_concurrency=self._max_concurrency)

    async def drain_and_stop(self, timeout_seconds: Optional[int] = None) -> None:
        self._accepting_tasks = False
        wait_limit = timeout_seconds if timeout_seconds is not None else int(
            config_manager.get("worker.graceful_shutdown_timeout_seconds", 120)
        )
        deadline = time.monotonic() + wait_limit
        while self._running_tasks and time.monotonic() < deadline:
            await asyncio.sleep(0.5)

        if self._retry_loop_task:
            self._retry_loop_task.cancel()
            try:
                await self._retry_loop_task
            except asyncio.CancelledError:
                pass
            self._retry_loop_task = None

        for w in self._workers:
            w.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        self._started = False
        log_manager.log_process("TaskManager stopped", remaining_running=len(self._running_tasks))

    async def run_sync_inference(self, payload: Dict[str, Any]) -> InferenceResult:
        """Default synchronous execution path."""
        if not self._accepting_tasks:
            raise RuntimeError("Service is draining/updating and not accepting new requests")
        task_id = str(payload.get("task_id") or f"sync_{uuid.uuid4().hex[:12]}").strip()
        start = time.monotonic()
        async with self._semaphore:
            result = await self._execute_core(task_id=task_id, payload=payload, is_async=False)
        duration_ms = int((time.monotonic() - start) * 1000)
        log_manager.log_process(
            "Sync inference finished",
            task_id=task_id,
            code=result.code,
            provider=result.provider,
            model=result.model,
            duration_ms=duration_ms,
            text_len=len(result.text),
        )
        return result

    async def submit_async_task(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Async execution path when sync=False."""
        if not self._accepting_tasks:
            raise RuntimeError("Service is draining/updating and not accepting new tasks")

        task_id = str(payload.get("task_id") or f"task_{uuid.uuid4().hex[:16]}").strip()
        raw_provider = payload.get("provider") or payload.get("cli")
        raw_model = str(payload.get("model") or "").strip()
        provider = CliDriverFactory.resolve_provider(raw_provider, raw_model)
        model = raw_model or str(config_manager.get(f"drivers.{provider}.default_model", "")).strip()
        callback_url = str(payload.get("callback_url") or "").strip()

        CliDriverFactory.get_driver(provider)

        if self._queue.full():
            raise RuntimeError("Task queue is full")

        created = self.storage.create_task(
            task_id=task_id,
            source="http_api",
            provider=provider,
            model=model,
            payload=payload,
            callback_url=callback_url,
        )
        if not created:
            existing = self.storage.get_task(task_id)
            return {
                "accepted": True,
                "duplicate": True,
                "task_id": task_id,
                "status": existing["status"] if existing else "unknown",
            }

        await self._queue.put(task_id)
        log_manager.log_process(
            "Async task enqueued",
            task_id=task_id,
            provider=provider,
            model=model,
            has_callback=bool(callback_url),
            queue_size=self._queue.qsize(),
        )
        return {"accepted": True, "duplicate": False, "task_id": task_id, "status": "pending"}

    async def cancel_task(self, task_id: str) -> Dict[str, Any]:
        self._cancelled_task_ids.add(task_id)
        running_coro = self._running_tasks.get(task_id)
        if running_coro and not running_coro.done():
            running_coro.cancel()
            return {"task_id": task_id, "cancelled": True, "state": "cancelling_running"}
        row = self.storage.get_task(task_id)
        if row and row["status"] == "pending":
            self.storage.mark_finished(
                task_id=task_id,
                status="cancelled",
                result={"code": -3, "message": "Task cancelled"},
                error_msg="Task cancelled",
                duration_ms=0,
            )
            return {"task_id": task_id, "cancelled": True, "state": "cancelled_pending"}
        return {"task_id": task_id, "cancelled": False, "state": row["status"] if row else "not_found"}

    async def _worker_loop(self, worker_idx: int) -> None:
        while True:
            task_id = await self._queue.get()
            try:
                if task_id in self._cancelled_task_ids:
                    self._cancelled_task_ids.discard(task_id)
                    continue
                row = self.storage.get_task(task_id)
                if not row or row["status"] != "pending":
                    continue
                exec_task = asyncio.create_task(self._process_one_task(row))
                self._running_tasks[task_id] = exec_task
                try:
                    await exec_task
                finally:
                    self._running_tasks.pop(task_id, None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_manager.log_error(
                    "Worker loop error",
                    exc_info=True,
                    worker_idx=worker_idx,
                    task_id=task_id,
                    error=str(exc),
                )
            finally:
                self._queue.task_done()

    async def _process_one_task(self, row: Dict[str, Any]) -> None:
        task_id = row["task_id"]
        payload = row["payload"]
        self.storage.mark_running(task_id)
        start = time.monotonic()

        try:
            async with self._semaphore:
                result = await self._execute_core(task_id=task_id, payload=payload, is_async=True)
            duration_ms = int((time.monotonic() - start) * 1000)
            status = "completed" if result.code == 0 else "failed"
            result_dict = result.to_erp_dict()
            result_dict["task_id"] = task_id
            result_dict["status"] = status
            self.storage.mark_finished(
                task_id=task_id,
                status=status,
                result=result_dict,
                error_msg="" if result.code == 0 else result.message,
                duration_ms=duration_ms,
            )
            log_manager.log_process(
                "Async task finished",
                task_id=task_id,
                status=status,
                code=result.code,
                provider=result.provider,
                model=result.model,
                duration_ms=duration_ms,
                text_len=len(result.text),
            )
        except asyncio.CancelledError:
            duration_ms = int((time.monotonic() - start) * 1000)
            self.storage.mark_finished(
                task_id=task_id,
                status="cancelled",
                result={"task_id": task_id, "status": "cancelled", "code": -3, "message": "Task cancelled"},
                error_msg="Task cancelled",
                duration_ms=duration_ms,
            )
            log_manager.log_process("Async task cancelled", task_id=task_id, duration_ms=duration_ms)
        except Exception as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            err_msg = str(exc)
            self.storage.mark_finished(
                task_id=task_id,
                status="failed",
                result={"task_id": task_id, "status": "failed", "code": -1, "message": err_msg},
                error_msg=err_msg,
                duration_ms=duration_ms,
            )
            log_manager.log_error(
                "Async task raised exception",
                exc_info=True,
                task_id=task_id,
                duration_ms=duration_ms,
                error=err_msg,
            )

        updated_row = self.storage.get_task(task_id)
        if updated_row and updated_row.get("callback_url"):
            await self._deliver_http_callback(updated_row)

    async def _apply_human_pacing(self, provider: str, is_async: bool) -> float:
        """
        Human-like anti-risk pacing per CLI provider:
        - Idle requests (elapsed >= target delay) execute immediately with 0 wait.
        - Back-to-back requests sleep only the remaining random jitter before invoking the CLI,
          never blocking sync response return after inference finishes.
        - Async batch workloads use wider random jitter plus a periodic breathing pause.
        """
        if provider == "mock":
            return 0.0

        last_at = self._last_finished_at.get(provider, 0.0)
        if last_at <= 0.0:
            return 0.0

        now = time.monotonic()
        elapsed = max(0.0, now - last_at)
        if elapsed >= 60.0:
            self._consecutive_async_counts[provider] = 0

        if is_async:
            min_d = max(0.0, float(config_manager.get("worker.async_delay_min_seconds", 3.0) or 0))
            max_d = max(min_d, float(config_manager.get("worker.async_delay_max_seconds", 8.0) or min_d))
            target_delay = random.uniform(min_d, max_d) if max_d > 0 else 0.0

            pause_every = int(config_manager.get("worker.batch_pause_every", 10) or 0)
            consec = self._consecutive_async_counts.get(provider, 0)
            if pause_every > 0 and consec > 0 and (consec % pause_every == 0):
                p_min = max(0.0, float(config_manager.get("worker.batch_pause_min_seconds", 10.0) or 0))
                p_max = max(p_min, float(config_manager.get("worker.batch_pause_max_seconds", 20.0) or p_min))
                if p_max > 0:
                    target_delay = max(target_delay, random.uniform(p_min, p_max))
        else:
            min_d = max(0.0, float(config_manager.get("worker.sync_delay_min_seconds", 1.5) or 0))
            max_d = max(min_d, float(config_manager.get("worker.sync_delay_max_seconds", 3.5) or min_d))
            target_delay = random.uniform(min_d, max_d) if max_d > 0 else 0.0

        remaining = target_delay - elapsed
        if remaining <= 0.05:
            return 0.0

        wait_sec = min(remaining, 60.0)
        log_manager.log_process(
            "Applying human-like pacing delay",
            provider=provider,
            mode="async" if is_async else "sync",
            delay_seconds=round(wait_sec, 2),
        )
        await asyncio.sleep(wait_sec)
        return wait_sec

    async def _execute_core(self, task_id: str, payload: Dict[str, Any], is_async: bool = False) -> InferenceResult:
        raw_provider = payload.get("provider") or payload.get("cli")
        raw_model = str(payload.get("model") or "").strip()
        provider = CliDriverFactory.resolve_provider(raw_provider, raw_model)
        model = raw_model or str(config_manager.get(f"drivers.{provider}.default_model", "")).strip()
        prompt = str(payload.get("prompt") or "")
        files = payload.get("files") or []
        json_schema = payload.get("json_schema")
        effort = payload.get("effort")
        timeout_sec = int(payload.get("timeout") or config_manager.get("worker.default_timeout_seconds", 300))
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

        localized_files: List[str] = []
        if files:
            localized_files, extracted_text = await self.file_manager.localize_files(
                task_id=task_id,
                file_items=files,
                http_client=self.http_client,
            )
            if extracted_text:
                prompt = f"{prompt}\n\n{extracted_text}".strip()

        req = InferenceRequest(
            task_id=task_id,
            provider=provider,
            model=model,
            prompt=prompt,
            files=localized_files,
            json_schema=json_schema,
            effort=effort,
            timeout_seconds=timeout_sec,
            params=params,
        )
        driver = CliDriverFactory.get_driver(provider)
        await self._apply_human_pacing(provider, is_async=is_async)
        try:
            return await driver.invoke(req)
        finally:
            if provider != "mock":
                self._last_finished_at[provider] = time.monotonic()
                if is_async:
                    self._consecutive_async_counts[provider] = self._consecutive_async_counts.get(provider, 0) + 1

    async def _deliver_http_callback(self, row: Dict[str, Any]) -> bool:
        task_id = row["task_id"]
        callback_url = str(row.get("callback_url") or "").strip()
        if not callback_url:
            return True

        attempts = int(row.get("callback_attempts") or 0) + 1
        envelope = {
            "task_id": task_id,
            "client_id": config_manager.get("client.client_id", ""),
            "status": row["status"],
            "duration_ms": row.get("duration_ms", 0),
            "result": row.get("result") or {},
        }
        body = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        parsed = urlparse(callback_url)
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

        delivered = False
        try:
            timeout_sec = int(config_manager.get("erp.http_timeout_seconds", 30))
            resp = await self.http_client.post(callback_url, content=body, headers=headers, timeout=timeout_sec)
            delivered = 200 <= resp.status_code < 300
            if not delivered:
                log_manager.log_error(
                    "HTTP callback returned non-2xx",
                    task_id=task_id,
                    callback_url=callback_url,
                    status_code=resp.status_code,
                    body=resp.text[:300],
                )
        except Exception as exc:
            log_manager.log_error(
                "HTTP callback request failed",
                task_id=task_id,
                callback_url=callback_url,
                attempt=attempts,
                error=str(exc),
            )

        if delivered:
            self.storage.update_callback_status(task_id, "delivered", attempts, 0.0)
            log_manager.log_process("Callback delivered", task_id=task_id, attempts=attempts)
            return True

        max_retries = int(config_manager.get("erp.callback_max_retries", 5))
        delays = config_manager.get("erp.callback_retry_delays", [5, 15, 60, 180, 300])
        if attempts >= max_retries:
            self.storage.update_callback_status(task_id, "exhausted", attempts, 0.0)
            log_manager.log_error("Callback retries exhausted", task_id=task_id, attempts=attempts)
            return False

        delay = int(delays[min(attempts - 1, len(delays) - 1)]) if delays else 30
        self.storage.update_callback_status(task_id, "retry", attempts, time.time() + delay)
        log_manager.log_process("Scheduled callback retry", task_id=task_id, retry_in_seconds=delay)
        return False

    async def _callback_retry_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(5)
                for row in self.storage.get_due_callback_retries():
                    await self._deliver_http_callback(row)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_manager.log_error("Callback retry loop error", exc_info=True, error=str(exc))
