from __future__ import annotations

import base64
import csv
import hashlib
import mimetypes
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from app.core.config import RUNTIME_DIR, config_manager
from app.core.logger import log_manager

FILES_ROOT = RUNTIME_DIR / "files"
TMP_ROOT = RUNTIME_DIR / "tmp"

TEXT_EXTENSIONS = {".txt", ".csv", ".json", ".md", ".xlsx"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


class FileManager:
    """
    Handles localizing remote task attachments into runtime/files/YYYY-MM-DD/<task_id>/,
    extracting text content for text/table files, and 7-day automatic retention cleanup.
    """

    def __init__(self) -> None:
        FILES_ROOT.mkdir(parents=True, exist_ok=True)
        TMP_ROOT.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _sanitize_name(name: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._")
        return cleaned or "file"

    async def localize_files(
        self,
        task_id: str,
        file_items: List[Any],
        http_client: httpx.AsyncClient,
    ) -> Tuple[List[str], str]:
        """
        Download remote URLs (or verify local paths) into today's task folder.
        Returns: (localized_file_paths, extracted_text_appendix)
        """
        if not file_items:
            return [], ""

        allowed_exts = {
            str(e).lower() for e in config_manager.get("files.allowed_extensions", [])
        }
        max_bytes = int(config_manager.get("files.max_file_size_mb", 50)) * 1024 * 1024
        timeout_sec = int(config_manager.get("files.download_timeout_seconds", 60))

        date_str = datetime.now().strftime("%Y-%m-%d")
        safe_task = self._sanitize_name(task_id)[:64]
        task_dir = FILES_ROOT / date_str / safe_task
        task_dir.mkdir(parents=True, exist_ok=True)

        localized: List[str] = []
        text_chunks: List[str] = []

        for idx, item in enumerate(file_items):
            b64_data = ""
            mime_type = ""
            if isinstance(item, dict):
                b64_data = str(item.get("base64") or item.get("data") or "").strip()
                mime_type = str(item.get("mime_type") or item.get("type") or "").strip()
                source = str(item.get("url") or item.get("path") or "").strip()
                custom_name = str(item.get("name") or "").strip()
            else:
                raw_str = str(item).strip()
                if raw_str.lower().startswith("data:") and ";base64," in raw_str:
                    b64_data = raw_str
                    source = ""
                else:
                    source = raw_str
                custom_name = ""

            if not b64_data and not source:
                continue

            if b64_data:
                local_path = self._save_base64_one(
                    b64_data=b64_data,
                    target_dir=task_dir,
                    index=idx,
                    custom_name=custom_name,
                    mime_type=mime_type,
                    allowed_exts=allowed_exts,
                    max_bytes=max_bytes,
                )
            elif source.lower().startswith(("http://", "https://")):
                local_path = await self._download_one(
                    url=source,
                    target_dir=task_dir,
                    index=idx,
                    custom_name=custom_name,
                    allowed_exts=allowed_exts,
                    max_bytes=max_bytes,
                    timeout_sec=timeout_sec,
                    http_client=http_client,
                )
            else:
                src_path = Path(source)
                if not src_path.exists() or not src_path.is_file():
                    raise FileNotFoundError(f"Local file not found: {source}")
                ext = src_path.suffix.lower()
                if allowed_exts and ext not in allowed_exts:
                    raise ValueError(f"File extension not allowed: {ext}")
                if src_path.stat().st_size > max_bytes:
                    raise ValueError(f"File exceeds max size limit ({max_bytes} bytes): {source}")
                dest_name = self._sanitize_name(custom_name or src_path.name)
                local_path = task_dir / f"{idx:02d}_{dest_name}"
                shutil.copy2(src_path, local_path)

            localized.append(str(local_path))

            extracted = self._extract_text_if_applicable(local_path)
            if extracted:
                text_chunks.append(f"[File: {local_path.name}]\n{extracted}")

        log_manager.log_process(
            "Localized task files",
            task_id=task_id,
            count=len(localized),
            extracted_text_blocks=len(text_chunks),
        )
        return localized, "\n\n".join(text_chunks)

    async def _download_one(
        self,
        url: str,
        target_dir: Path,
        index: int,
        custom_name: str,
        allowed_exts: set,
        max_bytes: int,
        timeout_sec: int,
        http_client: httpx.AsyncClient,
    ) -> Path:
        parsed = urlparse(url)
        url_basename = Path(parsed.path).name
        filename = self._sanitize_name(custom_name or url_basename or f"file_{index}")
        ext = Path(filename).suffix.lower()
        if allowed_exts and ext and ext not in allowed_exts:
            raise ValueError(f"Disallowed file extension '{ext}' for URL: {url}")

        url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()[:8]
        dest_path = target_dir / f"{index:02d}_{url_hash}_{filename}"
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")

        total_bytes = 0
        try:
            async with http_client.stream("GET", url, timeout=timeout_sec, follow_redirects=True) as resp:
                resp.raise_for_status()
                with tmp_path.open("wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        total_bytes += len(chunk)
                        if total_bytes > max_bytes:
                            raise ValueError(
                                f"Downloaded file exceeds max_file_size_mb ({max_bytes} bytes): {url}"
                            )
                        f.write(chunk)
            os.replace(tmp_path, dest_path)
            return dest_path
        except Exception:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise

    def _save_base64_one(
        self,
        b64_data: str,
        target_dir: Path,
        index: int,
        custom_name: str,
        mime_type: str,
        allowed_exts: set,
        max_bytes: int,
    ) -> Path:
        """Decode raw Base64 or data-URI string into runtime/files/YYYY-MM-DD/<task_id>/."""
        raw_b64 = b64_data
        detected_mime = mime_type

        if raw_b64.lower().startswith("data:") and "," in raw_b64:
            header, raw_b64 = raw_b64.split(",", 1)
            # header example: data:image/jpeg;base64
            mime_part = header[5:].split(";", 1)[0].strip()
            if mime_part:
                detected_mime = mime_part

        # Quick pre-check before decoding huge payloads
        if len(raw_b64) > int(max_bytes * 1.45) + 1024:
            raise ValueError(f"Base64 payload exceeds max_file_size_mb ({max_bytes} bytes)")

        try:
            content = base64.b64decode(raw_b64, validate=False)
        except Exception as exc:
            raise ValueError(f"Invalid base64 file content: {exc}")

        if len(content) > max_bytes:
            raise ValueError(f"Decoded base64 file exceeds max_file_size_mb ({max_bytes} bytes)")

        ext = Path(custom_name).suffix.lower() if custom_name else ""
        if not ext and detected_mime:
            if "/" in detected_mime:
                guessed = mimetypes.guess_extension(detected_mime) or ""
                if guessed == ".jpe":
                    guessed = ".jpg"
                ext = guessed.lower()
            else:
                ext = "." + detected_mime.lstrip(".").lower()

        if allowed_exts and ext not in allowed_exts:
            raise ValueError(f"Disallowed base64 file extension '{ext}' (mime='{detected_mime}')")

        base_name = self._sanitize_name(custom_name) if custom_name else f"b64_{index}{ext}"
        if not Path(base_name).suffix and ext:
            base_name = f"{base_name}{ext}"

        content_hash = hashlib.sha256(content).hexdigest()[:8]
        dest_path = target_dir / f"{index:02d}_{content_hash}_{base_name}"
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
        with tmp_path.open("wb") as f:
            f.write(content)
        os.replace(tmp_path, dest_path)
        return dest_path

    @staticmethod
    def _extract_text_if_applicable(file_path: Path) -> str:
        ext = file_path.suffix.lower()
        if ext not in TEXT_EXTENSIONS:
            return ""
        if ext in (".txt", ".json", ".md"):
            return file_path.read_text(encoding="utf-8", errors="replace").strip()
        if ext == ".csv":
            rows: List[str] = []
            with file_path.open("r", encoding="utf-8", errors="replace", newline="") as f:
                reader = csv.reader(f)
                for row in reader:
                    rows.append(", ".join(row))
            return "\n".join(rows).strip()
        if ext == ".xlsx":
            import openpyxl

            wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
            try:
                ws = wb.active
                lines: List[str] = []
                for row in ws.iter_rows(values_only=True):
                    vals = ["" if v is None else str(v) for v in row]
                    if any(vals):
                        lines.append(", ".join(vals))
                return "\n".join(lines).strip()
            finally:
                wb.close()
        return ""

    def cleanup_expired_files(self, retention_days: Optional[int] = None) -> Dict[str, int]:
        """Remove localized files and temp artifacts older than retention_days (default 7 days)."""
        days = retention_days if retention_days is not None else int(
            config_manager.get("files.retention_days", 7)
        )
        cutoff = time.time() - days * 86400
        removed_files = 0
        removed_dirs = 0

        for root in (FILES_ROOT, TMP_ROOT):
            if not root.exists():
                continue
            for dirpath, dirnames, filenames in os.walk(root, topdown=False):
                dp = Path(dirpath)
                for fn in filenames:
                    fp = dp / fn
                    try:
                        if fp.stat().st_mtime < cutoff:
                            fp.unlink()
                            removed_files += 1
                    except OSError:
                        continue
                if dp != root:
                    try:
                        if not any(dp.iterdir()):
                            dp.rmdir()
                            removed_dirs += 1
                    except OSError:
                        continue

        if removed_files or removed_dirs:
            log_manager.log_process(
                "Cleaned expired localized/temp files",
                removed_files=removed_files,
                removed_dirs=removed_dirs,
                retention_days=days,
            )
        return {"removed_files": removed_files, "removed_dirs": removed_dirs}
