from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.api.deps import verify_hmac_auth
from app.core.config import config_manager, get_app_version
from app.drivers.factory import CliDriverFactory
from app.services.app_installer import cli_app_installer

router = APIRouter(prefix="/api/v1")


class ExecuteRequest(BaseModel):
    task_id: Optional[str] = Field(default=None, description="Optional unique ERP task ID")
    sync: bool = Field(default=True, description="True: wait and return result synchronously (default); False: run async and callback")
    provider: Optional[str] = Field(default=None, description="CLI provider, e.g. agy | codex")
    cli: Optional[str] = Field(default=None, description="Alias for provider")
    model: Optional[str] = Field(default=None, description="Model ID, e.g. gemini-4-neon-medium")
    prompt: str = Field(..., min_length=1, description="Prompt text")
    files: List[Any] = Field(default_factory=list, description="Base64 objects or URLs")
    json_schema: Optional[Any] = Field(default=None, description="Optional JSON schema for structured output")
    effort: Optional[str] = Field(default=None, description="Reasoning effort: none|low|medium|high|xhigh|max")
    callback_url: Optional[str] = Field(default="", description="Callback URL used when sync=False")
    timeout: Optional[int] = Field(default=None, ge=10, le=1800, description="Execution timeout in seconds")
    params: Dict[str, Any] = Field(default_factory=dict, description="Provider-specific extra parameters")


class ConfigPushRequest(BaseModel):
    config: Dict[str, Any] = Field(..., description="Partial config object to merge and persist")
    persist: bool = Field(default=True)


class UpdateTriggerRequest(BaseModel):
    version: Optional[str] = None
    git_ref: Optional[str] = None
    force: bool = False
    download_base_url: Optional[str] = None
    download_token: Optional[str] = None
    package: Optional[str] = None


class CliSyncRequest(BaseModel):
    enabled_clis: List[str] = Field(default_factory=list, description="Enabled CLI provider keys assigned by ERP")
    download_base_url: Optional[str] = Field(default=None, description="ERP resource download base URL")
    download_token: Optional[str] = Field(default=None, description="Temporary Lua download token")
    force_upgrade: bool = Field(default=False, description="Force upgrade installed CLIs to latest version")


@router.get("/health")
async def health(request: Request) -> Dict[str, Any]:
    """Unauthenticated health probe for supervisor and monitoring."""
    ctx = request.app.state.ctx
    return {
        "code": 0,
        "message": "ok",
        "data": {
            "status": "ok",
            "version": get_app_version(),
            "client_id": config_manager.get("client.client_id", ""),
            "task_metrics": ctx.task_manager.get_status_snapshot(),
            "erp_trusted": ctx.scheduler.erp_trusted,
            "erp_audit_status": ctx.scheduler.erp_audit_status,
            "last_heartbeat_ok": ctx.scheduler.last_heartbeat_ok,
        },
    }


@router.post("/execute", dependencies=[Depends(verify_hmac_auth)])
async def execute_inference(body: ExecuteRequest, request: Request) -> Dict[str, Any]:
    """
    Unified inference entry point:
    - sync=True  (default): executes and returns the LLM result synchronously.
    - sync=False          : enqueues async task, returns task_id immediately, and delivers callback_url on completion.
    """
    ctx = request.app.state.ctx
    payload = body.model_dump()
    try:
        if body.sync:
            result = await ctx.task_manager.run_sync_inference(payload)
            return {"code": result.code, "message": result.message, "data": result.to_erp_dict()}
        res = await ctx.task_manager.submit_async_task(payload)
        return {"code": 0, "message": "ok", "data": res}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@router.get("/tasks", dependencies=[Depends(verify_hmac_auth)])
async def list_tasks(
    request: Request,
    status: str = Query(default="pending,running", description="Comma-separated statuses (pending,running,completed,failed,cancelled) or 'all'"),
    limit: int = Query(default=50, ge=1, le=200),
) -> Dict[str, Any]:
    """Query current pending/running async tasks (or filter by status) and node task metrics."""
    ctx = request.app.state.ctx
    status_raw = status.strip().lower()
    if status_raw in ("", "all", "*"):
        statuses = None
    else:
        statuses = [s.strip() for s in status_raw.split(",") if s.strip()]
    tasks = ctx.storage.list_tasks(statuses=statuses, limit=limit)
    summary = ctx.task_manager.get_status_snapshot(include_tasks=False)
    return {
        "code": 0,
        "message": "ok",
        "data": {
            "summary": summary,
            "total": len(tasks),
            "tasks": tasks,
        },
    }


@router.get("/tasks/{task_id}", dependencies=[Depends(verify_hmac_auth)])
async def get_task(task_id: str, request: Request) -> Dict[str, Any]:
    row = request.app.state.ctx.storage.get_task(task_id)
    if not row:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"code": 0, "message": "ok", "data": row}


@router.post("/tasks/{task_id}/cancel", dependencies=[Depends(verify_hmac_auth)])
async def cancel_task(task_id: str, request: Request) -> Dict[str, Any]:
    res = await request.app.state.ctx.task_manager.cancel_task(task_id)
    return {"code": 0, "message": "ok", "data": res}


@router.get("/models", dependencies=[Depends(verify_hmac_auth)])
async def list_models(refresh: bool = Query(default=False)) -> Dict[str, Any]:
    """Return all available CLI models with unified quota metadata."""
    data = await CliDriverFactory.list_all_models_unified(force_refresh=refresh)
    return {"code": 0, "message": "ok", "data": data}


@router.get("/quota", dependencies=[Depends(verify_hmac_auth)])
async def get_quota(refresh: bool = Query(default=False)) -> Dict[str, Any]:
    """Alias returning the same unified all-models + quota format."""
    data = await CliDriverFactory.list_all_models_unified(force_refresh=refresh)
    return {"code": 0, "message": "ok", "data": data}


@router.get("/config", dependencies=[Depends(verify_hmac_auth)])
async def get_config() -> Dict[str, Any]:
    return {"code": 0, "message": "ok", "data": config_manager.get_sanitized()}


@router.post("/config", dependencies=[Depends(verify_hmac_auth)])
async def push_config(body: ConfigPushRequest) -> Dict[str, Any]:
    try:
        config_manager.update_from_remote(body.config, persist=body.persist)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"code": 0, "message": "ok", "data": config_manager.get_sanitized()}


@router.post("/update", dependencies=[Depends(verify_hmac_auth)])
async def trigger_update(body: UpdateTriggerRequest, request: Request) -> Dict[str, Any]:
    ctx = request.app.state.ctx
    res = await ctx.updater.check_and_update(
        target_version=body.version,
        git_ref=body.git_ref,
        force=body.force,
        on_before_restart=ctx.drain_before_restart,
        download_base_url=body.download_base_url,
        download_token=body.download_token,
        package_path=body.package,
    )
    return {"code": 0, "message": res.get("message", "ok"), "data": res}


@router.post("/restart", dependencies=[Depends(verify_hmac_auth)])
async def trigger_restart(request: Request) -> Dict[str, Any]:
    reason = ""
    try:
        raw = await request.body()
        if raw:
            body_obj = json.loads(raw.decode("utf-8"))
            if isinstance(body_obj, dict):
                reason = str(body_obj.get("reason") or "")[:120]
    except Exception:
        reason = ""

    ctx = request.app.state.ctx
    res = await ctx.updater.schedule_restart(
        on_before_restart=ctx.drain_before_restart,
        reason=reason,
    )
    return {"code": 0, "message": res.get("message", "ok"), "data": res}


@router.post("/cli/sync", dependencies=[Depends(verify_hmac_auth)])
async def sync_cli_apps(body: CliSyncRequest, request: Request) -> Dict[str, Any]:
    ctx = request.app.state.ctx
    res = await cli_app_installer.sync_enabled_clis(
        enabled_clis=body.enabled_clis,
        download_base_url=body.download_base_url,
        download_token=body.download_token,
        force_upgrade=body.force_upgrade,
        on_before_upgrade=ctx.drain_before_restart,
    )
    return {"code": 0 if res.get("ok") else 1, "message": res.get("message", "ok"), "data": res}
