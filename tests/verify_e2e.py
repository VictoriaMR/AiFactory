from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import httpx
import uvicorn
import websockets
from fastapi import FastAPI, Request

# Ensure project root is importable
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.config import LOGS_DIR, RUNTIME_DIR, config_manager
from app.core.security import build_signed_headers, request_verifier

CLIENT_ID = "local-node-01"
SECRET_TOKEN = "change-me-in-local-json"
GATEWAY_PORT = 18787
MOCK_ERP_HTTP_PORT = 18888
MOCK_ERP_WS_PORT = 18889


def signed_post_kwargs(method: str, path: str, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") if payload is not None else b""
    headers = build_signed_headers(
        client_id=CLIENT_ID,
        secret_token=SECRET_TOKEN,
        method=method,
        path=path,
        body=body,
    )
    if payload is not None:
        headers["Content-Type"] = "application/json"
    return {"content": body, "headers": headers}


async def run_all_tests() -> None:
    # --- 1. Start Mock ERP HTTP Server (for Solution 1: http_pull) ---
    erp_events: Dict[str, List[Any]] = {
        "heartbeats": [],
        "callbacks": [],
        "pulled": [],
        "ws_heartbeats": [],
        "ws_acks": [],
        "ws_results": [],
    }
    run_suffix = str(int(time.time()))
    http_task_id = f"erp-http-task-{run_suffix}"
    ws_task_id = f"erp-ws-task-{run_suffix}"
    mock_erp_tasks = [
        {
            "task_id": http_task_id,
            "provider": "mock",
            "model": "mock-echo",
            "prompt": "Summarize attachment",
            "files": [f"http://127.0.0.1:{MOCK_ERP_HTTP_PORT}/files/sample.txt"],
            "callback_url": f"http://127.0.0.1:{MOCK_ERP_HTTP_PORT}/callback",
        }
    ]

    erp_app = FastAPI()

    @erp_app.get("/files/sample.txt")
    async def serve_sample_file():
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse("Hello from remote ERP attachment!")

    @erp_app.post("/api/ai_gateway/heartbeat")
    async def erp_heartbeat(request: Request):
        body = await request.body()
        ok, reason = request_verifier.verify(
            CLIENT_ID, SECRET_TOKEN, dict(request.headers), "POST", request.url.path, body
        )
        assert ok, f"Mock ERP heartbeat signature verification failed: {reason}"
        erp_events["heartbeats"].append(json.loads(body.decode("utf-8")))
        return {"code": 0, "message": "ok", "data": {}}

    @erp_app.post("/api/ai_gateway/pull_tasks")
    async def erp_pull_tasks(request: Request):
        body = await request.body()
        ok, reason = request_verifier.verify(
            CLIENT_ID, SECRET_TOKEN, dict(request.headers), "POST", request.url.path, body
        )
        assert ok, f"Mock ERP pull signature verification failed: {reason}"
        tasks_to_send = []
        if mock_erp_tasks:
            tasks_to_send.append(mock_erp_tasks.pop(0))
            erp_events["pulled"].append(tasks_to_send[0]["task_id"])
        return {"code": 0, "data": {"tasks": tasks_to_send}}

    @erp_app.post("/callback")
    async def erp_callback(request: Request):
        body = await request.body()
        ok, reason = request_verifier.verify(
            CLIENT_ID, SECRET_TOKEN, dict(request.headers), "POST", request.url.path, body
        )
        assert ok, f"Mock ERP callback signature verification failed: {reason}"
        erp_events["callbacks"].append(json.loads(body.decode("utf-8")))
        return {"code": 0, "message": "received"}

    erp_server = uvicorn.Server(
        uvicorn.Config(erp_app, host="127.0.0.1", port=MOCK_ERP_HTTP_PORT, log_level="error")
    )
    erp_http_task = asyncio.create_task(erp_server.serve())

    # --- 2. Start Mock ERP WebSocket Server (for Solution 2: websocket) ---
    ws_connected_event = asyncio.Event()
    ws_server_holder: Dict[str, Any] = {"ws": None}

    async def ws_handler(websocket, path: str = ""):
        if hasattr(websocket, "request"):
            req_headers = dict(websocket.request.headers)
            req_path = websocket.request.path
        else:
            req_headers = dict(websocket.request_headers)
            req_path = path or getattr(websocket, "path", "/")
        ok, reason = request_verifier.verify(
            CLIENT_ID, SECRET_TOKEN, req_headers, "GET", req_path, b""
        )
        assert ok, f"Mock ERP WS handshake signature failed: {reason}"
        ws_server_holder["ws"] = websocket
        ws_connected_event.set()
        async for raw in websocket:
            msg = json.loads(raw)
            mtype = msg.get("type")
            if mtype == "heartbeat":
                erp_events["ws_heartbeats"].append(msg)
                await websocket.send(json.dumps({"type": "heartbeat_ack", "request_id": msg.get("request_id")}))
            elif mtype == "task_result":
                erp_events["ws_results"].append(msg)
                await websocket.send(json.dumps({"type": "result_ack", "request_id": msg.get("request_id"), "ok": True}))
            else:
                erp_events["ws_acks"].append(msg)

    ws_server = await websockets.serve(ws_handler, "127.0.0.1", MOCK_ERP_WS_PORT)

    # --- 3. Start AiFactory Gateway in-process ---
    config_manager.reload()
    config_manager.update_from_remote(
        {
            "erp": {
                "mode": "http_pull",
                "base_url": f"http://127.0.0.1:{MOCK_ERP_HTTP_PORT}",
                "heartbeat_interval_seconds": 5,
                "pull_min_interval_seconds": 1,
                "pull_max_interval_seconds": 3,
            }
        },
        persist=False,
    )

    from app.main import create_app

    gw_app = create_app()
    gw_server = uvicorn.Server(
        uvicorn.Config(gw_app, host="127.0.0.1", port=GATEWAY_PORT, log_level="error")
    )
    gw_task = asyncio.create_task(gw_server.serve())

    base = f"http://127.0.0.1:{GATEWAY_PORT}"
    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            # Wait for gateway health
            for _ in range(30):
                try:
                    r = await client.get(f"{base}/api/v1/health")
                    if r.status_code == 200:
                        break
                except Exception:
                    await asyncio.sleep(0.2)
            else:
                raise RuntimeError("Gateway did not become healthy")
            print("[PASS] 1. Gateway health check OK:", r.json()["data"]["version"])

            # Test 2: Security (unsigned -> 401, replay -> 401)
            r_unauth = await client.get(f"{base}/api/v1/models")
            assert r_unauth.status_code == 401, f"Expected 401, got {r_unauth.status_code}"
            kw = signed_post_kwargs("GET", "/api/v1/config")
            r_ok = await client.get(f"{base}/api/v1/config", headers=kw["headers"])
            assert r_ok.status_code == 200, f"Expected 200, got {r_ok.status_code}"
            r_replay = await client.get(f"{base}/api/v1/config", headers=kw["headers"])
            assert r_replay.status_code == 401, f"Expected replay 401, got {r_replay.status_code}"
            print("[PASS] 2. HMAC-SHA256 authentication & anti-replay verified")

            # Test 3: agy models & quota
            kw_m = signed_post_kwargs("GET", "/api/v1/models")
            r_m = await client.get(f"{base}/api/v1/models", headers=kw_m["headers"])
            assert r_m.status_code == 200
            agy_models = r_m.json()["data"].get("agy", [])
            assert len(agy_models) >= 5, f"Expected agy models, got: {agy_models}"

            kw_q = signed_post_kwargs("GET", "/api/v1/quota")
            r_q = await client.get(f"{base}/api/v1/quota", headers=kw_q["headers"])
            assert r_q.status_code == 200
            agy_quota = r_q.json()["data"].get("agy", {})
            assert len(agy_quota.get("items", [])) >= 1, f"Expected agy quota items, got: {agy_quota}"
            print(f"[PASS] 3. agy models ({len(agy_models)} models) & quota ({len(agy_quota['items'])} items) verified")

            # Test 4: Real stateless agy inference
            infer_payload = {
                "provider": "agy",
                "model": "gemini-4-neon-low",
                "prompt": "Reply with exactly: GATEWAY_AGY_OK",
                "timeout": 60,
            }
            kw_inf = signed_post_kwargs("POST", "/api/v1/infer", infer_payload)
            r_inf = await client.post(f"{base}/api/v1/infer", **kw_inf)
            assert r_inf.status_code == 200, f"agy infer HTTP error: {r_inf.text}"
            inf_data = r_inf.json()
            assert inf_data["code"] == 0, f"agy infer failed: {inf_data}"
            assert "GATEWAY_AGY_OK" in inf_data["data"]["text"], f"Unexpected agy reply: {inf_data['data']['text']}"
            print(f"[PASS] 4. Real stateless agy inference OK (duration={inf_data['data']['duration_ms']}ms, reply={inf_data['data']['text']!r})")

            # Test 5: Solution 1 (http_pull) heartbeat + pull + file localization + signed callback
            for _ in range(30):
                if erp_events["heartbeats"] and erp_events["callbacks"]:
                    break
                await asyncio.sleep(0.5)
            assert erp_events["heartbeats"], "Did not receive HTTP heartbeat"
            assert erp_events["callbacks"], "Did not receive HTTP callback"
            cb = erp_events["callbacks"][0]
            assert cb["task_id"] == http_task_id
            assert cb["status"] == "completed"
            assert "Hello from remote ERP attachment!" in cb["result"]["text"], f"Attachment not localized/extracted: {cb}"
            print("[PASS] 5. Solution 1 (HTTP Pull) heartbeat + task pull + file localization + signed callback verified")

            # Test 6: Hot-switch to Solution 2 (websocket) via POST /api/v1/config
            switch_payload = {
                "config": {
                    "erp": {
                        "mode": "websocket",
                        "ws_url": f"ws://127.0.0.1:{MOCK_ERP_WS_PORT}/ws/ai_gateway",
                        "heartbeat_interval_seconds": 5,
                    }
                },
                "persist": False,
            }
            kw_sw = signed_post_kwargs("POST", "/api/v1/config", switch_payload)
            r_sw = await client.post(f"{base}/api/v1/config", **kw_sw)
            assert r_sw.status_code == 200, f"Config switch failed: {r_sw.text}"

            await asyncio.wait_for(ws_connected_event.wait(), timeout=10)
            ws_conn = ws_server_holder["ws"]

            # Dispatch a task over WebSocket
            await ws_conn.send(
                json.dumps(
                    {
                        "type": "task_dispatch",
                        "request_id": "req-ws-1",
                        "data": {
                            "task_id": ws_task_id,
                            "provider": "mock",
                            "model": "mock-echo",
                            "prompt": "Hello over WebSocket",
                        },
                    }
                )
            )
            # Query live status over WebSocket
            await ws_conn.send(json.dumps({"type": "query_status", "request_id": "req-ws-status"}))

            for _ in range(30):
                if erp_events["ws_heartbeats"] and erp_events["ws_results"] and len(erp_events["ws_acks"]) >= 2:
                    break
                await asyncio.sleep(0.3)

            assert erp_events["ws_heartbeats"], "Did not receive WS heartbeat"
            assert erp_events["ws_results"], "Did not receive WS task_result"
            ws_res = erp_events["ws_results"][0]
            assert ws_res["task_id"] == ws_task_id
            assert "Hello over WebSocket" in ws_res["data"]["result"]["text"]
            assert any(a.get("type") == "query_status_ack" and a.get("ok") for a in erp_events["ws_acks"])
            print("[PASS] 6. Solution 2 (WebSocket) auth handshake + heartbeat + task_dispatch + result callback + query_status verified")

            # Test 7: Verify 3-tier logs & localized files exist
            assert (LOGS_DIR / "access" / "access.log").exists()
            assert (LOGS_DIR / "process" / "process.log").exists()
            assert (LOGS_DIR / "error" / "error.log").exists()
            localized_files = list((RUNTIME_DIR / "files").rglob("*sample.txt"))
            assert localized_files, "Localized attachment file not found in runtime/files/"
            print(f"[PASS] 7. 3-tier logs & localized file verified ({localized_files[0]})")

            print("\n=== ALL END-TO-END TESTS PASSED ===")
    finally:
        gw_server.should_exit = True
        erp_server.should_exit = True
        ws_server.close()
        await ws_server.wait_closed()
        await asyncio.gather(gw_task, erp_http_task, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(run_all_tests())
