from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parents[2]
CONFIG_DIR = BASE_DIR / "config"
DEFAULT_CONFIG_PATH = CONFIG_DIR / "default.json"
LOCAL_CONFIG_PATH = CONFIG_DIR / "local.json"
VERSION_FILE = BASE_DIR / "VERSION"
RUNTIME_DIR = BASE_DIR / "runtime"
LOGS_DIR = BASE_DIR / "logs"


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def get_app_version() -> str:
    if VERSION_FILE.exists():
        return VERSION_FILE.read_text(encoding="utf-8").strip() or "0.0.0"
    return "0.0.0"


class ConfigManager:
    """Thread-safe configuration loader with atomic local.json persistence and hot-reload hooks."""

    def __init__(
        self,
        default_path: Path = DEFAULT_CONFIG_PATH,
        local_path: Path = LOCAL_CONFIG_PATH,
    ) -> None:
        self._default_path = default_path
        self._local_path = local_path
        self._lock = threading.RLock()
        self._data: Dict[str, Any] = {}
        self._local_overrides: Dict[str, Any] = {}
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []
        self.reload()

    def reload(self) -> Dict[str, Any]:
        with self._lock:
            default_data = self._read_json(self._default_path)
            local_data = self._read_json(self._local_path) if self._local_path.exists() else {}
            self._local_overrides = local_data
            self._data = _deep_merge(default_data, local_data)
            self._apply_env_overrides()
            return copy.deepcopy(self._data)

    def _apply_env_overrides(self) -> None:
        env_map = {
            "AIFACTORY_HOST": ("server", "host"),
            "AIFACTORY_PORT": ("server", "port"),
            "AIFACTORY_CLIENT_ID": ("client", "client_id"),
            "AIFACTORY_SECRET_TOKEN": ("client", "secret_token"),
            "AIFACTORY_ERP_MODE": ("erp", "mode"),
            "AIFACTORY_ERP_BASE_URL": ("erp", "base_url"),
            "AIFACTORY_ERP_WS_URL": ("erp", "ws_url"),
            "AIFACTORY_AGY_BIN": ("drivers", "agy", "binary"),
        }
        for env_key, path in env_map.items():
            val = os.environ.get(env_key)
            if val is None or val == "":
                continue
            target = self._data
            for part in path[:-1]:
                target = target.setdefault(part, {})
            if path[-1] == "port":
                try:
                    target[path[-1]] = int(val)
                except ValueError:
                    continue
            else:
                target[path[-1]] = val

    @staticmethod
    def _read_json(path: Path) -> Dict[str, Any]:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"Config file must contain a JSON object: {path}")
        return data

    def get_all(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    def get_sanitized(self) -> Dict[str, Any]:
        """Return config with secrets masked for logging or diagnostics."""
        data = self.get_all()
        if "client" in data and "secret_token" in data["client"]:
            token = str(data["client"]["secret_token"])
            data["client"]["secret_token"] = f"{token[:4]}****{token[-2:]}" if len(token) > 6 else "******"
        if "updater" in data and data["updater"].get("git_token"):
            data["updater"]["git_token"] = "******"
        return data

    def get(self, dot_path: str, default: Any = None) -> Any:
        with self._lock:
            cur: Any = self._data
            for part in dot_path.split("."):
                if not isinstance(cur, dict) or part not in cur:
                    return default
                cur = cur[part]
            return copy.deepcopy(cur)

    def update_from_remote(self, patch: Dict[str, Any], persist: bool = True) -> Dict[str, Any]:
        """Merge ERP-pushed configuration patch, persist atomically to local.json, and notify listeners."""
        if not isinstance(patch, dict):
            raise ValueError("Config patch must be a JSON object")

        # Prevent remote config from accidentally wiping immutable local security keys unless explicitly allowed
        disallowed_top_keys = set(patch.keys()) - {
            "erp", "worker", "drivers", "files", "logging", "updater", "maintenance"
        }
        if disallowed_top_keys:
            raise ValueError(f"Unsupported remote config keys: {sorted(disallowed_top_keys)}")

        with self._lock:
            new_overrides = _deep_merge(self._local_overrides, patch)
            default_data = self._read_json(self._default_path)
            self._data = default_data
            self._apply_env_overrides()
            self._data = _deep_merge(self._data, new_overrides)
            if persist:
                self._atomic_write_json(self._local_path, new_overrides)
            self._local_overrides = new_overrides
            snapshot = copy.deepcopy(self._data)
            listeners = list(self._listeners)

        for callback in listeners:
            try:
                callback(snapshot)
            except Exception:
                pass
        return snapshot

    def add_listener(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            self._listeners.append(callback)

    @staticmethod
    def _atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)


config_manager = ConfigManager()
