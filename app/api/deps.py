from __future__ import annotations

import time
import uuid
from typing import Callable

from fastapi import HTTPException, Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.config import config_manager
from app.core.logger import log_manager
from app.core.security import request_verifier


class AccessLogMiddleware(BaseHTTPMiddleware):
    """Logs every incoming HTTP request to logs/access/access.log (7-day retention)."""

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        req_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex[:12]
        start = time.monotonic()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-Id"] = req_id
            return response
        finally:
            duration_ms = int((time.monotonic() - start) * 1000)
            log_manager.log_access(
                "HTTP request",
                request_id=req_id,
                method=request.method,
                path=request.url.path,
                query=request.url.query,
                client_ip=request.client.host if request.client else "",
                client_id=request.headers.get("X-Client-Id", ""),
                status_code=status_code,
                duration_ms=duration_ms,
            )


async def verify_hmac_auth(request: Request) -> None:
    """FastAPI dependency enforcing HMAC-SHA256 signature verification on all business endpoints."""
    if not config_manager.get("server.auth_enabled", True):
        return

    body = await request.body()
    path = request.url.path
    if request.url.query:
        path = f"{path}?{request.url.query}"

    ok, reason = request_verifier.verify(
        expected_client_id=str(config_manager.get("client.client_id", "")),
        secret_token=str(config_manager.get("client.secret_token", "")),
        headers=dict(request.headers),
        method=request.method,
        path=path,
        body=body,
        ttl_seconds=int(config_manager.get("client.signature_ttl_seconds", 300)),
    )
    if not ok:
        log_manager.log_error(
            "HMAC authentication failed",
            method=request.method,
            path=path,
            client_ip=request.client.host if request.client else "",
            reason=reason,
        )
        raise HTTPException(status_code=401, detail=f"Authentication failed: {reason}")
