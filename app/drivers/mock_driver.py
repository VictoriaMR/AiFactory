from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List

from app.drivers.base import BaseCliDriver, InferenceRequest, InferenceResult
from app.drivers.factory import register_driver


@register_driver("mock")
class MockCliDriver(BaseCliDriver):
    """Lightweight built-in mock driver for integration tests and pipeline verification."""

    async def invoke(self, req: InferenceRequest) -> InferenceResult:
        start = time.monotonic()
        delay = float(req.params.get("mock_delay_seconds", 0.05))
        if delay > 0:
            await asyncio.sleep(min(delay, 5.0))
        if req.params.get("mock_fail"):
            return InferenceResult(
                code=-1,
                text="",
                message=str(req.params.get("mock_error", "Mock failure triggered")),
                provider="mock",
                model=req.model or "mock-echo",
                duration_ms=int((time.monotonic() - start) * 1000),
            )
        reply = f"[mock:{req.model or 'mock-echo'}] {req.prompt}"
        return InferenceResult(
            code=0,
            text=reply,
            message="ok",
            query_id=req.task_id,
            raw_response={"echo": reply, "files_count": len(req.files)},
            provider="mock",
            model=req.model or "mock-echo",
            duration_ms=int((time.monotonic() - start) * 1000),
        )

    async def list_models(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        return [{"id": "mock-echo", "name": "Mock Echo Model", "provider": "mock"}]

    async def get_quota(self, force_refresh: bool = False) -> Dict[str, Any]:
        return {"provider": "mock", "items": [{"group": "Mock", "metric": "Unlimited", "remaining_percent": 100}]}
