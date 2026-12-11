from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler, TimedRotatingFileHandler
from pathlib import Path
from typing import Any, Dict, Optional

from app.core.config import LOGS_DIR, config_manager


class JsonLineFormatter(logging.Formatter):
    """Structured JSONL formatter for machine-parseable, grep-friendly logs."""

    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        extra_data = getattr(record, "extra_data", None)
        if isinstance(extra_data, dict):
            payload["data"] = extra_data
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


class LogManager:
    """
    Three distinct log categories:
    1. access  -> logs/access/access.log   (daily rotation, 7-day retention)
    2. process -> logs/process/process.log (daily rotation, 7-day retention)
    3. error   -> logs/error/error.log     (size rotation, permanent retention)
    """

    def __init__(self) -> None:
        self._initialized = False
        self.access_logger = logging.getLogger("aifactory.access")
        self.process_logger = logging.getLogger("aifactory.process")
        self.error_logger = logging.getLogger("aifactory.error")

    def setup(self) -> None:
        if self._initialized:
            return

        level_name = str(config_manager.get("logging.level", "INFO")).upper()
        level = getattr(logging, level_name, logging.INFO)
        retention_days = int(config_manager.get("logging.retention_days", 7))
        error_max_bytes = int(config_manager.get("logging.error_max_bytes", 20 * 1024 * 1024))
        error_backup_count = int(config_manager.get("logging.error_backup_count", 20))

        access_dir = LOGS_DIR / "access"
        process_dir = LOGS_DIR / "process"
        error_dir = LOGS_DIR / "error"
        for d in (access_dir, process_dir, error_dir):
            d.mkdir(parents=True, exist_ok=True)

        formatter = JsonLineFormatter()
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(
            logging.Formatter("[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s")
        )

        # 1. Access log (7-day timed rotation)
        self._configure_logger(
            self.access_logger,
            level=level,
            handlers=[
                self._build_timed_handler(access_dir / "access.log", retention_days, formatter),
                console_handler,
            ],
        )

        # 2. Process log (7-day timed rotation)
        self._configure_logger(
            self.process_logger,
            level=level,
            handlers=[
                self._build_timed_handler(process_dir / "process.log", retention_days, formatter),
                console_handler,
            ],
        )

        # 3. Error log (size rotation, never auto-deleted by age)
        err_handler = RotatingFileHandler(
            filename=str(error_dir / "error.log"),
            maxBytes=error_max_bytes,
            backupCount=error_backup_count,
            encoding="utf-8",
        )
        err_handler.setFormatter(formatter)
        self._configure_logger(
            self.error_logger,
            level=logging.WARNING,
            handlers=[err_handler, console_handler],
        )

        self._initialized = True

    @staticmethod
    def _configure_logger(logger: logging.Logger, level: int, handlers: list) -> None:
        logger.setLevel(level)
        logger.propagate = False
        logger.handlers.clear()
        for h in handlers:
            logger.addHandler(h)

    @staticmethod
    def _build_timed_handler(
        file_path: Path, backup_count: int, formatter: logging.Formatter
    ) -> TimedRotatingFileHandler:
        handler = TimedRotatingFileHandler(
            filename=str(file_path),
            when="midnight",
            interval=1,
            backupCount=backup_count,
            encoding="utf-8",
        )
        handler.suffix = "%Y-%m-%d"
        handler.setFormatter(formatter)
        return handler

    def log_access(self, message: str, **data: Any) -> None:
        self.access_logger.info(message, extra={"extra_data": data})

    def log_process(self, message: str, **data: Any) -> None:
        self.process_logger.info(message, extra={"extra_data": data})

    def log_error(self, message: str, exc_info: bool = False, **data: Any) -> None:
        self.error_logger.error(message, exc_info=exc_info, extra={"extra_data": data})

    def cleanup_expired_logs(self, retention_days: Optional[int] = None) -> int:
        """
        Explicitly remove rotated access/process logs older than retention_days.
        Never deletes logs/error/.
        """
        days = retention_days if retention_days is not None else int(
            config_manager.get("logging.retention_days", 7)
        )
        cutoff = time.time() - days * 86400
        removed = 0
        for sub in ("access", "process"):
            folder = LOGS_DIR / sub
            if not folder.exists():
                continue
            for item in folder.iterdir():
                if not item.is_file():
                    continue
                # Never delete active current log file
                if item.name in ("access.log", "process.log"):
                    continue
                try:
                    if item.stat().st_mtime < cutoff:
                        item.unlink()
                        removed += 1
                except OSError:
                    continue
        if removed:
            self.log_process("Cleaned expired access/process log files", removed=removed, retention_days=days)
        return removed


log_manager = LogManager()
