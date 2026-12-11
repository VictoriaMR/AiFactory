from __future__ import annotations

import asyncio
import base64
import json
import socket
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict

import httpx
import uvicorn
from fastapi import FastAPI, Request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.config import config_manager
from app.core.security import build_signed_headers, request_verifier


def detect_lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def sign_request(client_id: str, secret_token: str, method: str, path: str, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") if payload is not None else b""
    headers = build_signed_headers(client_id, secret_token, method, path, body)
    if payload is not None:
        headers["Content-Type"] = "application/json"
    return {"content": body, "headers": headers}


async def main() -> None:
    config_manager.reload()
    client_id = str(config_manager.get("client.client_id"))
    secret_token = str(config_manager.get("client.secret_token"))
    port = int(config_manager.get("server.port", 8787))
    lan_ip = detect_lan_ip()
    base = f"http://{lan_ip}:{port}"
    cb_port = 18891
    cb_url = f"http://{lan_ip}:{cb_port}/erp/callback"

    received: list[Dict[str, Any]] = []
    cb_event = asyncio.Event()
    cb_app = FastAPI()

    @cb_app.post("/erp/callback")
    async def on_callback(request: Request) -> Dict[str, Any]:
        body = await request.body()
        ok, reason = request_verifier.verify(client_id, secret_token, dict(request.headers), "POST", request.url.path, body)
        assert ok, f"Invalid callback signature: {reason}"
        received.append(json.loads(body.decode("utf-8")))
        cb_event.set()
        return {"code": 0, "message": "ok"}

    cb_server = uvicorn.Server(uvicorn.Config(cb_app, host="0.0.0.0", port=cb_port, log_level="error"))
    cb_task = asyncio.create_task(cb_server.serve())

    try:
        await asyncio.sleep(0.4)
        async with httpx.AsyncClient(timeout=90.0) as client:
            # 1. Health check
            r_h = await client.get(f"{base}/api/v1/health")
            assert r_h.status_code == 200
            print(f"[PASS] 1. Health OK ({base}) v{r_h.json()['data']['version']}")

            # 2. Unsigned request rejected
            r_u = await client.post(f"{base}/api/v1/execute", json={"prompt": "hi"})
            assert r_u.status_code == 401
            print("[PASS] 2. Unsigned request blocked with 401")

            # 3. Default SYNC execution (sync omitted -> defaults to True) with real agy CLI
            sync_payload = {
                "provider": "agy",
                "model": "gemini-4-neon-low",
                "prompt": "Reply with exactly: SYNC_DEFAULT_OK",
                "timeout": 60,
            }
            kw_sync = sign_request(client_id, secret_token, "POST", "/api/v1/execute", sync_payload)
            t0 = time.monotonic()
            r_sync = await client.post(f"{base}/api/v1/execute", **kw_sync)
            assert r_sync.status_code == 200, r_sync.text
            sync_body = r_sync.json()
            assert sync_body["code"] == 0 and "SYNC_DEFAULT_OK" in sync_body["data"]["text"]
            print(f"[PASS] 3. Default SYNC agy execute OK in {int((time.monotonic()-t0)*1000)}ms -> {sync_body['data']['text']!r}")

            # 4. ASYNC execution (sync=False) + Base64 attachment + signed callback
            task_id = f"async-b64-{uuid.uuid4().hex[:8]}"
            txt_b64 = base64.b64encode(b"OrderNote: Priority VIP").decode()
            async_payload = {
                "task_id": task_id,
                "sync": False,
                "provider": "mock",
                "model": "mock-echo",
                "prompt": "Process order",
                "files": [{"name": "order.txt", "mime_type": "text/plain", "base64": txt_b64}],
                "callback_url": cb_url,
            }
            kw_async = sign_request(client_id, secret_token, "POST", "/api/v1/execute", async_payload)
            r_async = await client.post(f"{base}/api/v1/execute", **kw_async)
            assert r_async.status_code == 200, r_async.text
            assert r_async.json()["data"]["status"] == "pending"

            await asyncio.wait_for(cb_event.wait(), timeout=15)
            cb_data = received[0]
            assert cb_data["task_id"] == task_id and cb_data["status"] == "completed"
            assert "OrderNote: Priority VIP" in cb_data["result"]["text"]

            # Verify SQLite task lookup
            get_path = f"/api/v1/tasks/{task_id}"
            kw_get = sign_request(client_id, secret_token, "GET", get_path)
            r_get = await client.get(f"{base}{get_path}", headers=kw_get["headers"])
            assert r_get.status_code == 200 and r_get.json()["data"]["callback_status"] == "delivered"
            print(f"[PASS] 4. ASYNC (sync=False) + Base64 file + signed callback verified ({task_id})")

            print("\n=== STREAMLINED API GATEWAY VERIFICATION PASSED ===")
    finally:
        cb_server.should_exit = True
        await cb_task


if __name__ == "__main__":
    asyncio.run(main())
