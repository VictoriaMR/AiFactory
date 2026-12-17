from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import httpx

from app.core.config import config_manager
from app.core.logger import log_manager
from app.drivers.factory import CliDriverFactory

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
    On-demand CLI installer driven by ERP's enabled_clis selection.
    Downloads platform-specific config.json & resources from ERP /upload/ai_client/ with Lua token auth.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()

    async def _download_resource(
        self,
        base_url: str,
        rel_path: str,
        client_id: str,
        token: str,
        dest_path: Optional[Path] = None,
        timeout: int = 240,
    ) -> bytes:
        qs = urlencode({"client_id": client_id, "token": token})
        url = f"{base_url.rstrip('/')}/{rel_path.lstrip('/')}?{qs}"
        verify_ssl = bool(config_manager.get("erp.verify_ssl", False))
        async with httpx.AsyncClient(verify=verify_ssl, follow_redirects=True, timeout=timeout) as client:
            if dest_path is not None:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                async with client.stream("GET", url) as resp:
                    if resp.status_code != 200:
                        raise RuntimeError(f"HTTP download failed ({resp.status_code}): {rel_path}")
                    with dest_path.open("wb") as fh:
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            fh.write(chunk)
                return b""
            resp = await client.get(url)
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP download failed ({resp.status_code}): {rel_path}")
            return resp.content

    async def _run_cmd(self, cmd: List[str], timeout: int = 180) -> Tuple[int, str, str]:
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
        download_base_url: str,
        download_token: str,
        client_id: str,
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
            elif min_ver_raw:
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

        # Drain running tasks once before overwriting an existing CLI binary
        if existing and needs_upgrade and on_before_upgrade is not None:
            if drained_flag is None or not drained_flag[0]:
                await on_before_upgrade()
                if drained_flag is not None:
                    drained_flag[0] = True

        if install_type == "copy":
            if not download_token:
                raise RuntimeError(f"Missing download_token to download '{source}'")
            target_raw = str(spec.get("target") or "")
            if not target_raw:
                raise ValueError(f"Missing target path for copy app '{name}'")
            target_path = Path(_expand_path(target_raw))
            tmp_file = target_path.with_suffix(target_path.suffix + ".downloading")
            await self._download_resource(download_base_url, source, client_id, download_token, dest_path=tmp_file, timeout=300)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(tmp_file, target_path)
            if os.name != "nt":
                os.chmod(target_path, 0o755)
            _add_dir_to_process_path(str(target_path.parent))

        elif install_type == "npm":
            npm_bin = shutil.which("npm.cmd") or shutil.which("npm")
            if not npm_bin:
                raise RuntimeError("npm not found in PATH; ensure Node.js is installed")
            pkg_spec = source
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
            if os.name == "nt":
                npm_global = Path(_expand_path(r"%APPDATA%\npm"))
                if npm_global.is_dir():
                    _add_dir_to_process_path(str(npm_global))

        elif install_type in ("exe", "msi"):
            if not download_token:
                raise RuntimeError(f"Missing download_token to download '{source}'")
            tmp_dir = Path(tempfile.gettempdir()) / "aifactory_installers"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            local_installer = tmp_dir / Path(source).name
            await self._download_resource(download_base_url, source, client_id, download_token, dest_path=local_installer, timeout=300)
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
            if os.name == "nt":
                shell_cmd = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", source]
            else:
                shell_cmd = ["/bin/sh", "-c", source]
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
        download_base_url: Optional[str] = None,
        download_token: Optional[str] = None,
        force_upgrade: bool = False,
        on_before_upgrade: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        if self._lock.locked():
            return {"ok": False, "message": "CLI sync already in progress", "results": {}}

        normalized = []
        for item in enabled_clis or []:
            key = str(item).strip().lower()
            if key and key != "mock" and key not in normalized:
                normalized.append(key)

        async with self._lock:
            client_id = str(config_manager.get("client.client_id", "") or "").strip()
            base_url = (
                str(download_base_url or "").strip()
                or str(config_manager.get("erp.base_url", "") or "").strip().rstrip("/") + "/upload/ai_client"
            )
            token = str(download_token or "").strip()

            remote_cfg: Dict[str, Any] = {}
            cfg_err = ""
            if token and client_id:
                try:
                    raw = await self._download_resource(base_url, "config.json", client_id, token, timeout=30)
                    remote_cfg = json.loads(raw.decode("utf-8-sig"))
                except Exception as exc:
                    cfg_err = str(exc)

            platform_key = "windows" if os.name == "nt" else "linux"
            platform_cfg = remote_cfg.get(platform_key) if isinstance(remote_cfg.get(platform_key), dict) else {}
            cli_apps = platform_cfg.get("cli_apps") if isinstance(platform_cfg.get("cli_apps"), dict) else (
                remote_cfg.get("cli_apps") if isinstance(remote_cfg.get("cli_apps"), dict) else {}
            )
            npm_registry = str(remote_cfg.get("npm_registry") or DEFAULT_NPM_REGISTRY).strip()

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
                        msg = cfg_err or f"CLI '{name}' not defined in remote config.json ({platform_key}.cli_apps)"
                        drivers_patch[name] = {"enabled": False}
                        results[name] = {"ok": False, "action": "failed", "binary": "", "message": msg}
                    continue

                try:
                    item_res = await self._install_one(
                        name=name,
                        spec=spec,
                        download_base_url=base_url,
                        download_token=token,
                        client_id=client_id,
                        npm_registry=npm_registry,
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
