from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.api.deps import verify_hmac_auth
from app.core.config import config_manager, get_app_version
from app.drivers.factory import CliDriverFactory

router = APIRouter(prefix="/api/v1")


class TaskSubmitRequest(BaseModel):
    task_id: Optional[str] = Field(default=None, description="Unique ERP task ID")
    provider: Optional[str] = Field(default=None, description="CLI provider name, e.g. agy")
    model: Optional[str] = Field(default=None, description="Model ID, e.g. gemini-4-neon-medium")
    prompt: str = Field(..., min_length=1, description="Prompt text")
    files: List[Any] = Field(default_factory=list, description="Remote URLs or local file paths")
    json_schema: Optional[Any] = Field(default=None, description="Optional JSON schema for structured output")
    effort: Optional[str] = Field(default=None, description="Reasoning effort: none|low|medium|high|xhigh|max")
    callback_url: Optional[str] = Field(default="", description="ERP callback URL")
    timeout: Optional[int] = Field(default=None, ge=10, le=1800, description="Timeout in seconds")
    params: Dict[str, Any] = Field(default_factory=dict, description="Provider-specific extra parameters")


class ConfigPushRequest(BaseModel):
    config: Dict[str, Any] = Field(..., description="Partial configuration object to merge and persist")
    persist: bool = Field(default=True)


class UpdateTriggerRequest(BaseModel):
    version: Optional[str] = None
    strategy: Optional[str] = Field(default=None, description="git or zip")
    git_ref: Optional[str] = None
    download_url: Optional[str] = None
    sha256: Optional[str] = None
    force: bool = False


@router.get("/health")
async def health(request: Request) -> Dict[str, Any]:
    """Lightweight unauthenticated health probe for supervisor and local monitoring."""
    ctx = request.app.state.ctx
    return {
        "code": 0,
        "message": "ok",
        "data": {
            "status": "ok",
            "version": get_app_version(),
            "client_id": config_manager.get("client.client_id", ""),
            "task_metrics": ctx.task_manager.get_status_snapshot(),
            "transport": ctx.transport.status(),
        },
    }


@router.post("/tasks", dependencies=[Depends(verify_hmac_auth)])
async def submit_task(body: TaskSubmitRequest, request: Request) -> Dict[str, Any]:
    """Enqueue an asynchronous inference task (with optional callback_url)."""
    ctx = request.app.state.ctx
    try:
        res = await ctx.task_manager.submit_task(body.model_dump(), source="http_api")
        return {"code": 0, "message": "ok", "data": res}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@router.post("/infer", dependencies=[Depends(verify_hmac_auth)])
async def sync_infer(body: TaskSubmitRequest, request: Request) -> Dict[str, Any]:
    """Synchronous inference endpoint for direct local invocation or debugging."""
    ctx = request.app.state.ctx
    try:
        result = await ctx.task_manager.run_sync_inference(body.model_dump())
        return {"code": result.code, "message": result.message, "data": result.to_erp_dict()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/tasks/{task_id}", dependencies=[Depends(verify_hmac_auth)])
async def get_task(task_id: str, request: Request) -> Dict[str, Any]:
    ctx = request.app.state.ctx
    row = ctx.storage.get_task(task_id)
    if not row:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"code": 0, "message": "ok", "data": row}


@router.post("/tasks/{task_id}/cancel", dependencies=[Depends(verify_hmac_auth)])
async def cancel_task(task_id: str, request: Request) -> Dict[str, Any]:
    ctx = request.app.state.ctx
    res = await ctx.task_manager.cancel_task(task_id)
    return {"code": 0, "message": "ok", "data": res}


@router.get("/models", dependencies=[Depends(verify_hmac_auth)])
async def list_models(refresh: bool = Query(default=False)) -> Dict[str, Any]:
    data = await CliDriverFactory.list_all_models(force_refresh=refresh)
    return {"code": 0, "message": "ok", "data": data}


@router.get("/quota", dependencies=[Depends(verify_hmac_auth)])
async def get_quota(refresh: bool = Query(default=False)) -> Dict[str, Any]:
    data = await CliDriverFactory.get_all_quotas(force_refresh=refresh)
    return {"code": 0, "message": "ok", "data": data}


@router.get("/config", dependencies=[Depends(verify_hmac_auth)])
async def get_config() -> Dict[str, Any]:
    return {"code": 0, "message": "ok", "data": config_manager.get_sanitized()}


@router.post("/config", dependencies=[Depends(verify_hmac_auth)])
async def push_config(body: ConfigPushRequest, request: Request) -> Dict[str, Any]:
    ctx = request.app.state.ctx
    old_mode = str(config_manager.get("erp.mode", "http_pull"))
    old_base = str(config_manager.get("erp.base_url", ""))
    old_ws = str(config_manager.get("erp.ws_url", ""))
    try:
        config_manager.update_from_remote(body.config, persist=body.persist)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Hot-switch ERP transport if mode/endpoint changed
    new_mode = str(config_manager.get("erp.mode", "http_pull"))
    new_base = str(config_manager.get("erp.base_url", ""))
    new_ws = str(config_manager.get("erp.ws_url", ""))
    if (new_mode, new_base, new_ws) != (old_mode, old_base, old_ws):
        await ctx.reload_transport()

    return {"code": 0, "message": "ok", "data": config_manager.get_sanitized()}


@router.post("/update", dependencies=[Depends(verify_hmac_auth)])
async def trigger_update(body: UpdateTriggerRequest, request: Request) -> Dict[str, Any]:
    ctx = request.app.state.ctx
    res = await ctx.updater.check_and_update(
        target_version=body.version,
        strategy=body.strategy,
        git_ref=body.git_ref,
        download_url=body.download_url,
        sha256=body.sha256,
        force=body.force,
        on_before_restart=ctx.drain_before_restart,
    )
    return {"code": 0, "message": res.get("message", "ok"), "data": res}
