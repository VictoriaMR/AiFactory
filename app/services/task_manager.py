from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

import httpx

from app.core.config import config_manager
from app.core.logger import log_manager
from app.core.storage import TaskStorage
from app.drivers.base import InferenceRequest, InferenceResult
from app.drivers.factory import CliDriverFactory
from app.services.file_manager import FileManager

ResultDeliveryFn = Callable[[Dict[str, Any]], Awaitable[bool]]


class TaskManager:
    """
    Async in-process task orchestrator:
    - Persists tasks to SQLite before enqueueing (zero task loss across restarts).
    - Uses asyncio.Queue for instant event-driven worker wakeup (zero polling overhead).
    - Bounds CLI subprocess concurrency via asyncio.Semaphore.
    - Delivers callbacks via pluggable handler (WebSocket primary or signed HTTP POST) with persistent retry.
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

        self._max_concurrency = max(1, int(config_manager.get("worker.max_concurrency", 3)))
        self._queue_max_size = max(10, int(config_manager.get("worker.queue_max_size", 100)))
        self._queue: asyncio.Queue[str] = asyncio.Queue(maxsize=self._queue_max_size)
        self._semaphore = asyncio.Semaphore(self._max_concurrency)
        self._workers: List[asyncio.Task] = []
        self._retry_loop_task: Optional[asyncio.Task] = None

        self._running_tasks: Dict[str, asyncio.Task] = {}
        self._cancelled_task_ids: Set[str] = set()
        self._accepting_tasks: bool = True
        self._started: bool = False

        self._result_delivery_fn: Optional[ResultDeliveryFn] = None
        self._http_callback_fn: Optional[ResultDeliveryFn] = None

    def set_result_delivery_handlers(
        self,
        primary_fn: Optional[ResultDeliveryFn],
        http_fallback_fn: Optional[ResultDeliveryFn],
    ) -> None:
        self._result_delivery_fn = primary_fn
        self._http_callback_fn = http_fallback_fn

    @property
    def accepting_tasks(self) -> bool:
        return self._accepting_tasks

    def set_accepting_tasks(self, accepting: bool) -> None:
        self._accepting_tasks = accepting

    @property
    def max_concurrency(self) -> int:
        return self._max_concurrency

    @property
    def running_task_ids(self) -> List[str]:
        return list(self._running_tasks.keys())

    @property
    def running_count(self) -> int:
        return len(self._running_tasks)

    @property
    def pending_count(self) -> int:
        return self._queue.qsize()

    @property
    def free_slots(self) -> int:
        if not self._accepting_tasks:
            return 0
        return max(0, self._max_concurrency - len(self._running_tasks) - self._queue.qsize())

    def get_status_snapshot(self) -> Dict[str, Any]:
        running = self.running_task_ids
        pending = self.pending_count
        state = "updating" if not self._accepting_tasks else ("busy" if len(running) >= self._max_concurrency else "idle")
        return {
            "state": state,
            "accepting_tasks": self._accepting_tasks,
            "max_concurrency": self._max_concurrency,
            "running_count": len(running),
            "pending_count": pending,
            "free_slots": self.free_slots,
            "running_task_ids": running,
        }

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._accepting_tasks = True

        # Recover unfinished tasks from SQLite
        recoverable = self.storage.get_recoverable_tasks()
        for row in recoverable:
            try:
                self._queue.put_nowait(row["task_id"])
            except asyncio.QueueFull:
                break
        if recoverable:
            log_manager.log_process("Recovered unfinished tasks from SQLite", count=len(recoverable))

        for idx in range(self._max_concurrency):
            worker = asyncio.create_task(self._worker_loop(idx), name=f"task-worker-{idx}")
            self._workers.append(worker)

        self._retry_loop_task = asyncio.create_task(
            self._callback_retry_loop(), name="callback-retry-loop"
        )
        log_manager.log_process(
            "TaskManager started",
            max_concurrency=self._max_concurrency,
            queue_max_size=self._queue_max_size,
        )

    async def drain_and_stop(self, timeout_seconds: Optional[int] = None) -> None:
        """Stop accepting new tasks and wait gracefully for running tasks to finish."""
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

    async def submit_task(
        self,
        payload: Dict[str, Any],
        source: str = "http_api",
    ) -> Dict[str, Any]:
        if not self._accepting_tasks:
            raise RuntimeError("Service is draining/updating and not accepting new tasks")

        task_id = str(payload.get("task_id") or f"task_{uuid.uuid4().hex[:16]}").strip()
        provider = str(payload.get("provider") or config_manager.get("drivers.default_provider", "agy")).strip().lower()
        model = str(payload.get("model") or config_manager.get(f"drivers.{provider}.default_model", "")).strip()
        callback_url = str(payload.get("callback_url") or "").strip()

        # Validate provider early before persisting
        CliDriverFactory.get_driver(provider)

        if self._queue.full():
            raise RuntimeError("Task queue is full")

        created = self.storage.create_task(
            task_id=task_id,
            source=source,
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
            "Task enqueued",
            task_id=task_id,
            source=source,
            provider=provider,
            model=model,
            has_callback=bool(callback_url),
            queue_size=self._queue.qsize(),
        )
        return {
            "accepted": True,
            "duplicate": False,
            "task_id": task_id,
            "status": "pending",
        }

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
                result={"code": -3, "message": "Task cancelled by ERP"},
                error_msg="Task cancelled by ERP",
                duration_ms=0,
            )
            return {"task_id": task_id, "cancelled": True, "state": "cancelled_pending"}
        return {"task_id": task_id, "cancelled": False, "state": row["status"] if row else "not_found"}

    async def run_sync_inference(self, payload: Dict[str, Any]) -> InferenceResult:
        """Execute a synchronous inference request respecting the same concurrency semaphore."""
        task_id = str(payload.get("task_id") or f"sync_{uuid.uuid4().hex[:12]}")
        async with self._semaphore:
            return await self._execute_core(task_id=task_id, payload=payload)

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
                    "Unexpected worker loop error",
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
                result = await self._execute_core(task_id=task_id, payload=payload)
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
                "Task execution finished",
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
            result_dict = {
                "task_id": task_id,
                "status": "cancelled",
                "code": -3,
                "text": "",
                "file": [],
                "message": "Task cancelled",
                "duration_ms": duration_ms,
            }
            self.storage.mark_finished(
                task_id=task_id,
                status="cancelled",
                result=result_dict,
                error_msg="Task cancelled",
                duration_ms=duration_ms,
            )
            log_manager.log_process("Task cancelled during execution", task_id=task_id, duration_ms=duration_ms)
        except Exception as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            err_msg = str(exc)
            result_dict = {
                "task_id": task_id,
                "status": "failed",
                "code": -1,
                "text": "",
                "file": [],
                "message": err_msg,
                "duration_ms": duration_ms,
            }
            self.storage.mark_finished(
                task_id=task_id,
                status="failed",
                result=result_dict,
                error_msg=err_msg,
                duration_ms=duration_ms,
            )
            log_manager.log_error(
                "Task execution raised exception",
                exc_info=True,
                task_id=task_id,
                duration_ms=duration_ms,
                error=err_msg,
            )

        # Deliver callback / result notification
        updated_row = self.storage.get_task(task_id)
        if updated_row:
            await self._deliver_result(updated_row)

    async def _execute_core(self, task_id: str, payload: Dict[str, Any]) -> InferenceResult:
        provider = str(payload.get("provider") or config_manager.get("drivers.default_provider", "agy")).strip().lower()
        model = str(payload.get("model") or config_manager.get(f"drivers.{provider}.default_model", "")).strip()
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
        return await driver.invoke(req)

    async def replay_task_callback(self, task_id: str) -> Dict[str, Any]:
        """Re-deliver a completed/failed task result on ERP command."""
        row = self.storage.get_task(task_id)
        if not row:
            return {"task_id": task_id, "ok": False, "message": "Task not found"}
        if row["status"] not in ("completed", "failed", "cancelled"):
            return {"task_id": task_id, "ok": False, "message": f"Task still {row['status']}"}
        ok = await self._deliver_result(row)
        return {"task_id": task_id, "ok": ok}

    async def _deliver_result(self, row: Dict[str, Any]) -> bool:
        task_id = row["task_id"]
        callback_url = row.get("callback_url") or ""
        attempts = int(row.get("callback_attempts") or 0) + 1

        envelope = {
            "task_id": task_id,
            "client_id": config_manager.get("client.client_id", ""),
            "status": row["status"],
            "callback_url": callback_url,
            "duration_ms": row.get("duration_ms", 0),
            "result": row.get("result") or {},
        }

        delivered = False
        # 1. Try primary transport handler (e.g., WebSocket in ws mode, or HTTP callback in http_pull mode)
        if self._result_delivery_fn is not None:
            try:
                delivered = await self._result_delivery_fn(envelope)
            except Exception as exc:
                log_manager.log_error(
                    "Primary result delivery failed",
                    task_id=task_id,
                    attempt=attempts,
                    error=str(exc),
                )

        # 2. Fallback to signed HTTP callback if callback_url is present and primary failed
        if not delivered and callback_url and self._http_callback_fn is not None:
            try:
                delivered = await self._http_callback_fn(envelope)
            except Exception as exc:
                log_manager.log_error(
                    "HTTP fallback callback failed",
                    task_id=task_id,
                    attempt=attempts,
                    callback_url=callback_url,
                    error=str(exc),
                )

        if delivered:
            self.storage.update_callback_status(task_id, "delivered", attempts, 0.0)
            log_manager.log_process("Task result delivered", task_id=task_id, attempts=attempts)
            return True

        # Only schedule retries if a callback destination actually exists
        if not callback_url and self._result_delivery_fn is None:
            self.storage.update_callback_status(task_id, "none", 0, 0.0)
            return True

        max_retries = int(config_manager.get("erp.callback_max_retries", 5))
        delays = config_manager.get("erp.callback_retry_delays", [5, 15, 60, 180, 300])
        if attempts >= max_retries:
            self.storage.update_callback_status(task_id, "exhausted", attempts, 0.0)
            log_manager.log_error(
                "Task callback retries exhausted",
                task_id=task_id,
                attempts=attempts,
                callback_url=callback_url,
            )
            return False

        delay = int(delays[min(attempts - 1, len(delays) - 1)]) if delays else 30
        self.storage.update_callback_status(task_id, "retry", attempts, time.time() + delay)
        log_manager.log_process(
            "Scheduled task callback retry",
            task_id=task_id,
            attempts=attempts,
            retry_in_seconds=delay,
        )
        return False

    async def _callback_retry_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(5)
                due_rows = self.storage.get_due_callback_retries()
                for row in due_rows:
                    await self._deliver_result(row)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_manager.log_error("Callback retry loop error", exc_info=True, error=str(exc))
