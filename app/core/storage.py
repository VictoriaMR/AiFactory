from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.config import RUNTIME_DIR

DB_PATH = RUNTIME_DIR / "db" / "tasks.sqlite3"


class TaskStorage:
    """Lightweight SQLite persistence for task durability, callback retry, and crash recovery."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self._db_path = db_path
        self._lock = threading.RLock()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    callback_url TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    result_json TEXT DEFAULT '',
                    error_msg TEXT DEFAULT '',
                    duration_ms INTEGER DEFAULT 0,
                    callback_status TEXT DEFAULT 'none',
                    callback_attempts INTEGER DEFAULT 0,
                    next_callback_at REAL DEFAULT 0,
                    created_at REAL NOT NULL,
                    started_at REAL DEFAULT 0,
                    finished_at REAL DEFAULT 0,
                    updated_at REAL NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_callback ON tasks(callback_status, next_callback_at)"
            )
            self._conn.commit()

    def create_task(
        self,
        task_id: str,
        source: str,
        provider: str,
        model: str,
        payload: Dict[str, Any],
        callback_url: str = "",
    ) -> bool:
        """Insert a new task. Returns False if task_id already exists (idempotent)."""
        now = time.time()
        cb_status = "pending" if callback_url else "none"
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, source, provider, model, payload_json, callback_url,
                        status, callback_status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                    """,
                    (
                        task_id,
                        source,
                        provider,
                        model,
                        json.dumps(payload, ensure_ascii=False),
                        callback_url,
                        cb_status,
                        now,
                        now,
                    ),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def mark_running(self, task_id: str) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET status='running', started_at=?, updated_at=? WHERE task_id=?",
                (now, now, task_id),
            )
            self._conn.commit()

    def mark_finished(
        self,
        task_id: str,
        status: str,
        result: Dict[str, Any],
        error_msg: str,
        duration_ms: int,
    ) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                UPDATE tasks
                SET status=?, result_json=?, error_msg=?, duration_ms=?,
                    finished_at=?, updated_at=?
                WHERE task_id=?
                """,
                (
                    status,
                    json.dumps(result, ensure_ascii=False, default=str),
                    error_msg[:2000],
                    duration_ms,
                    now,
                    now,
                    task_id,
                ),
            )
            self._conn.commit()

    def update_callback_status(
        self,
        task_id: str,
        callback_status: str,
        attempts: int,
        next_callback_at: float = 0.0,
    ) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                UPDATE tasks
                SET callback_status=?, callback_attempts=?, next_callback_at=?, updated_at=?
                WHERE task_id=?
                """,
                (callback_status, attempts, next_callback_at, now, task_id),
            )
            self._conn.commit()

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            return self._row_to_dict(row) if row else None

    def list_tasks(
        self,
        statuses: Optional[List[str]] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """List lightweight task summaries filtered by optional statuses (excludes heavy payload/result blobs)."""
        safe_limit = max(1, min(200, int(limit)))
        cols = (
            "task_id, source, provider, model, callback_url, status, error_msg, "
            "duration_ms, callback_status, callback_attempts, created_at, started_at, finished_at, updated_at"
        )
        with self._lock:
            if statuses:
                clean = [str(s).strip().lower() for s in statuses if str(s).strip()]
                placeholders = ",".join("?" for _ in clean)
                order = "created_at ASC" if set(clean).issubset({"pending", "running"}) else "updated_at DESC"
                rows = self._conn.execute(
                    f"SELECT {cols} FROM tasks WHERE status IN ({placeholders}) ORDER BY {order} LIMIT ?",
                    (*clean, safe_limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    f"SELECT {cols} FROM tasks ORDER BY updated_at DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_recoverable_tasks(self) -> List[Dict[str, Any]]:
        """On startup, recover tasks left in pending/running state."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE status IN ('pending', 'running') ORDER BY created_at ASC"
            ).fetchall()
            # Reset interrupted 'running' tasks back to 'pending'
            self._conn.execute(
                "UPDATE tasks SET status='pending', updated_at=? WHERE status='running'",
                (time.time(),),
            )
            self._conn.commit()
            return [self._row_to_dict(r) for r in rows]

    def get_due_callback_retries(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        ts = now if now is not None else time.time()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM tasks
                WHERE status IN ('completed', 'failed', 'cancelled')
                  AND callback_status = 'retry'
                  AND next_callback_at <= ?
                ORDER BY next_callback_at ASC
                LIMIT 50
                """,
                (ts,),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def cleanup_old_tasks(self, retention_days: int = 30) -> int:
        cutoff = time.time() - retention_days * 86400
        with self._lock:
            cur = self._conn.execute(
                """
                DELETE FROM tasks
                WHERE status IN ('completed', 'failed', 'cancelled')
                  AND callback_status IN ('none', 'delivered', 'exhausted')
                  AND updated_at < ?
                """,
                (cutoff,),
            )
            self._conn.commit()
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["payload"] = json.loads(d["payload_json"]) if d.get("payload_json") else {}
        d["result"] = json.loads(d["result_json"]) if d.get("result_json") else {}
        return d
