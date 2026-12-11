from __future__ import annotations

import asyncio
import gc
from typing import List

from app.core.config import config_manager
from app.core.logger import log_manager
from app.core.storage import TaskStorage
from app.services.file_manager import FileManager


class MaintenanceScheduler:
    """
    Long-running hygiene scheduler:
    - Periodically cleans expired access/process logs (>7 days) and localized files (>7 days).
    - Prunes archived SQLite tasks beyond task_db_retention_days.
    - Runs periodic gc.collect() to prevent memory bloat over weeks of uptime.
    """

    def __init__(self, file_manager: FileManager, storage: TaskStorage) -> None:
        self.file_manager = file_manager
        self.storage = storage
        self._tasks: List[asyncio.Task] = []

    async def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._cleanup_loop(), name="maintenance-cleanup"),
            asyncio.create_task(self._gc_loop(), name="maintenance-gc"),
        ]
        log_manager.log_process("MaintenanceScheduler started")

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def run_cleanup_once(self) -> None:
        log_manager.cleanup_expired_logs()
        self.file_manager.cleanup_expired_files()
        db_days = int(config_manager.get("maintenance.task_db_retention_days", 30))
        removed_rows = self.storage.cleanup_old_tasks(retention_days=db_days)
        if removed_rows:
            log_manager.log_process("Pruned old SQLite task records", removed_rows=removed_rows)

    async def _cleanup_loop(self) -> None:
        while True:
            try:
                await self.run_cleanup_once()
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
