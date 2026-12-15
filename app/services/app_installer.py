from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from app.core.config import config_manager
from app.core.logger import log_manager
from app.drivers.factory import CliDriverFactory

DEFAULT_SHARE_DIR = r"\\192.168.100.105\AiClient"
DEFAULT_NPM_REGISTRY = "https://registry.npmmirror.com"


def _expand_path(raw: str) -> str:
    if not raw:
        return ""
    return os.path.expandvars(os.path.expanduser(raw.strip()))


def _is_valid_executable(path_str: str) -> bool:
    if not path_str:
        return False
    lower = path_str.lower()
    if "\\microsoft\\windowsapps\\" in lower or lower.endswith(".ps1"):
        return False
    return os.path.isfile(path_str)


def _find_cli_executable(name: str, check_paths: Optional[List[str]] = None) -> str:
    if name:
        candidates = [f"{name}.exe", f"{name}.cmd", f"{name}.bat", name] if os.name == "nt" else [name]
        for cand in candidates:
            found = shutil.which(cand)
            if found and _is_valid_executable(found):
                return found

    for raw in check_paths or []:
        expanded = _expand_path(str(raw))
        if _is_valid_executable(expanded):
            return expanded

    return ""


def _add_dir_to_process_path(dir_path: str) -> None:
    if not dir_path or not os.path.isdir(dir_path):
        return
    cur = os.environ.get("PATH", "")
    parts = [p for p in cur.split(os.pathsep) if p]
    if dir_path not in parts:
        os.environ["PATH"] = dir_path + os.pathsep + cur


def _parse_version_tuple(raw: str) -> Optional[Tuple[int, ...]]:
    m = re.search(r"(\d+\.\d+(?:\.\d+)?)", str(raw or ""))
    if not m:
        return None
    return tuple(int(part) for part in m.group(1).split("."))


def _compare_version_tuples(a: Tuple[int, ...], b: Tuple[int, ...]) -> int:
    max_len = max(len(a), len(b))
    pa = a + (0,) * (max_len - len(a))
    pb = b + (0,) * (max_len - len(b))
    return -1 if pa < pb else (1 if pa > pb else 0)


class CliAppInstaller:
    """
    On-demand CLI installer driven by ERP's enabled_clis selection and shared config.json (cli_apps).
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()

    def _load_share_config(self, share_dir: str) -> Dict[str, Any]:
        cfg_path = Path(share_dir) / "config.json"
        if not cfg_path.is_file():
            raise FileNotFoundError(f"Shared config not found: {cfg_path}")
        return json.loads(cfg_path.read_text(encoding="utf-8-sig"))

    async def _run_cmd(self, cmd: List[str], timeout: int = 180) -> tuple[int, str, str]:
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creationflags,
        )
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return (
            proc.returncode if proc.returncode is not None else -1,
            stdout_b.decode("utf-8", errors="replace").strip(),
            stderr_b.decode("utf-8", errors="replace").strip(),
        )

    async def _get_installed_version(self, exe_path: str) -> Optional[Tuple[int, ...]]:
        try:
            rc, out, err = await self._run_cmd([exe_path, "--version"], timeout=15)
            if rc == 0:
                return _parse_version_tuple(out or err)
        except Exception:
            pass
        return None

    async def _install_one(
        self,
        name: str,
        spec: Dict[str, Any],
        share_app_dir: Path,
        npm_registry: str,
        force_upgrade: bool = False,
        on_before_upgrade: Optional[Callable[[], Awaitable[None]]] = None,
        drained_flag: Optional[List[bool]] = None,
    ) -> Dict[str, Any]:
        check_paths = list(spec.get("check_paths") or [])
        install_type = str(spec.get("type") or "").strip().lower()
        source = str(spec.get("source") or "").strip()
        args_str = str(spec.get("args") or "").strip()
        min_ver_raw = str(spec.get("min_version") or "").strip()

        existing = _find_cli_executable(name, check_paths)
        needs_upgrade = False

        if existing:
            if force_upgrade:
                needs_upgrade = True
            elif install_type == "copy" and source:
                src_path = share_app_dir / source
                target_path = Path(_expand_path(str(spec.get("target") or existing)))
                if src_path.is_file() and target_path.is_file():
                    s_stat, d_stat = src_path.stat(), target_path.stat()
                    if s_stat.st_size != d_stat.st_size or s_stat.st_mtime > d_stat.st_mtime + 2:
                        needs_upgrade = True
            if not needs_upgrade and min_ver_raw:
                min_ver = _parse_version_tuple(min_ver_raw)
                if min_ver is not None:
                    cur_ver = await self._get_installed_version(existing)
                    if cur_ver is None or _compare_version_tuples(cur_ver, min_ver) < 0:
                        needs_upgrade = True

        if existing and not needs_upgrade:
            _add_dir_to_process_path(str(Path(existing).parent))
            return {
                "ok": True,
                "action": "already_installed",
                "binary": existing,
                "message": "Already installed",
            }

        # Drain running tasks once before overwriting an existing CLI binary on Windows
        if existing and needs_upgrade and on_before_upgrade is not None:
            if drained_flag is None or not drained_flag[0]:
                await on_before_upgrade()
                if drained_flag is not None:
                    drained_flag[0] = True

        if install_type == "copy":
            src_path = share_app_dir / source
            if not src_path.exists():
                raise FileNotFoundError(f"Shared source not found: {src_path}")
            target_raw = str(spec.get("target") or "")
            if not target_raw:
                raise ValueError(f"Missing target path for copy app '{name}'")
            target_path = Path(_expand_path(target_raw))

            def _do_copy() -> None:
                if src_path.is_dir():
                    target_path.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(src_path, target_path, dirs_exist_ok=True)
                else:
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_path, target_path)

            await asyncio.to_thread(_do_copy)
            bin_dir = str(target_path if src_path.is_dir() else target_path.parent)
            _add_dir_to_process_path(bin_dir)

        elif install_type == "npm":
            npm_bin = shutil.which("npm.cmd") or shutil.which("npm")
            if not npm_bin:
                raise RuntimeError("npm not found in PATH; ensure Node.js is installed")
            local_pkg = share_app_dir / source if source else None
            if local_pkg and local_pkg.exists():
                pkg_spec = str(local_pkg)
            else:
                pkg_spec = source
                # When force-upgrading an unpinned npm package, append @latest
                if pkg_spec and force_upgrade:
                    has_ver = ("@" in pkg_spec[1:]) if pkg_spec.startswith("@") else ("@" in pkg_spec)
                    if not has_ver:
                        pkg_spec = f"{pkg_spec}@latest"
            if not pkg_spec:
                raise ValueError(f"Empty npm source for '{name}'")
            rc, _, err = await self._run_cmd(
                [npm_bin, "install", "-g", pkg_spec, f"--registry={npm_registry}"],
                timeout=240,
            )
            if rc != 0:
                rc, _, err2 = await self._run_cmd([npm_bin, "install", "-g", pkg_spec], timeout=240)
                if rc != 0:
                    raise RuntimeError(f"npm install failed (exit={rc}): {(err2 or err)[-400:]}")
            npm_global = Path(_expand_path(r"%APPDATA%\npm"))
            if npm_global.is_dir():
                _add_dir_to_process_path(str(npm_global))

        elif install_type in ("exe", "msi"):
            src_path = share_app_dir / source
            if not src_path.is_file():
                raise FileNotFoundError(f"Installer not found: {src_path}")
            tmp_dir = Path(tempfile.gettempdir()) / "aifactory_installers"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            local_installer = tmp_dir / src_path.name
            await asyncio.to_thread(shutil.copy2, src_path, local_installer)
            try:
                if install_type == "msi":
                    cmd = ["msiexec.exe", "/i", str(local_installer)] + (args_str.split() if args_str else [])
                else:
                    cmd = [str(local_installer)] + (args_str.split() if args_str else [])
                rc, _, err = await self._run_cmd(cmd, timeout=300)
                if rc not in (0, 3010):
                    raise RuntimeError(f"Installer exited with code {rc}: {err[-400:]}")
            finally:
                try:
                    local_installer.unlink()
                except OSError:
                    pass

        elif install_type == "cmd":
            if not source:
                raise ValueError(f"Empty cmd source for '{name}'")
            shell_cmd = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", source]
            rc, _, err = await self._run_cmd(shell_cmd, timeout=300)
            if rc != 0:
                raise RuntimeError(f"cmd install failed (exit={rc}): {err[-400:]}")
        else:
            raise ValueError(f"Unsupported install type '{install_type}' for '{name}'")

        installed_bin = _find_cli_executable(name, check_paths)
        if not installed_bin:
            raise RuntimeError(f"Installed '{name}', but executable still not found in PATH/check_paths")

        return {
            "ok": True,
            "action": "updated" if needs_upgrade else "installed",
            "binary": installed_bin,
            "message": "Updated successfully" if needs_upgrade else "Installed successfully",
        }

    async def sync_enabled_clis(
        self,
        enabled_clis: List[str],
        share_dir_override: Optional[str] = None,
        force_upgrade: bool = False,
        on_before_upgrade: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        """
        Sync ERP-assigned CLI list to this node:
        1. Install/update every selected CLI from shared config.json (cli_apps).
        2. Persist drivers.<name>.enabled and binary to local.json.
        3. Disable any unselected CLI so quota & inference skip them immediately.
        """
        if self._lock.locked():
            return {"ok": False, "message": "CLI sync already in progress", "results": {}}

        normalized = []
        for item in enabled_clis or []:
            key = str(item).strip().lower()
            if key and key != "mock" and key not in normalized:
                normalized.append(key)

        async with self._lock:
            share_dir = (
                str(share_dir_override or "").strip()
                or str(config_manager.get("share_dir", "") or "").strip()
                or DEFAULT_SHARE_DIR
            )
            share_cfg: Dict[str, Any] = {}
            share_err = ""
            try:
                share_cfg = await asyncio.to_thread(self._load_share_config, share_dir)
            except Exception as exc:
                share_err = str(exc)

            cli_apps = share_cfg.get("cli_apps") if isinstance(share_cfg.get("cli_apps"), dict) else {}
            npm_registry = str(share_cfg.get("npm_registry") or DEFAULT_NPM_REGISTRY).strip()
            share_app_dir = Path(share_dir) / "app"

            known_providers = set(p for p in CliDriverFactory.list_providers() if p != "mock")
            known_providers.update(str(k).strip().lower() for k in cli_apps.keys() if k)
            known_providers.update(normalized)

            results: Dict[str, Dict[str, Any]] = {}
            drivers_patch: Dict[str, Any] = {}
            active_enabled: List[str] = []
            drained_flag = [False]

            for name in sorted(known_providers):
                if name not in normalized:
                    drivers_patch[name] = {"enabled": False}
                    results[name] = {"ok": True, "action": "disabled", "binary": "", "message": "Disabled"}
                    continue

                spec = cli_apps.get(name) if isinstance(cli_apps.get(name), dict) else None
                if spec is None:
                    # Fallback: check if already installed on PATH even when share is offline
                    existing = _find_cli_executable(name, [])
                    if existing:
                        drivers_patch[name] = {"enabled": True, "binary": existing}
                        active_enabled.append(name)
                        results[name] = {
                            "ok": True,
                            "action": "already_installed",
                            "binary": existing,
                            "message": "Already installed (local)",
                        }
                    else:
                        msg = share_err or f"CLI '{name}' not defined in shared config cli_apps"
                        drivers_patch[name] = {"enabled": False}
                        results[name] = {"ok": False, "action": "failed", "binary": "", "message": msg}
                    continue

                try:
                    item_res = await self._install_one(
                        name,
                        spec,
                        share_app_dir,
                        npm_registry,
                        force_upgrade=force_upgrade,
                        on_before_upgrade=on_before_upgrade,
                        drained_flag=drained_flag,
                    )
                    drivers_patch[name] = {"enabled": True, "binary": item_res["binary"]}
                    active_enabled.append(name)
                    results[name] = item_res
                except Exception as exc:
                    log_manager.log_error("CLI sync install failed", cli=name, error=str(exc))
                    drivers_patch[name] = {"enabled": False}
                    results[name] = {"ok": False, "action": "failed", "binary": "", "message": str(exc)}

            if active_enabled:
                cur_default = str(config_manager.get("drivers.default_provider", "") or "").strip().lower()
                if cur_default not in active_enabled:
                    drivers_patch["default_provider"] = active_enabled[0]

            config_manager.update_from_remote({"drivers": drivers_patch}, persist=True)
            log_manager.log_process(
                "Synced ERP-assigned CLIs",
                requested=normalized,
                active=active_enabled,
                results=results,
            )

            all_ok = all(results[n]["ok"] for n in normalized if n in results)
            return {
                "ok": all_ok,
                "enabled_clis": active_enabled,
                "requested_clis": normalized,
                "results": results,
                "message": "CLI配置同步完成" if all_ok else "部分CLI安装失败，请查看详情",
            }


cli_app_installer = CliAppInstaller()
