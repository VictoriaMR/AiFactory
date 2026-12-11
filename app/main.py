from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

import httpx
from fastapi import FastAPI

from app.api.deps import AccessLogMiddleware
from app.api.routes import router as api_router
from app.core.config import config_manager, get_app_version
from app.core.logger import log_manager
from app.core.storage import TaskStorage
from app.drivers.factory import load_builtin_drivers
from app.services.erp_transport import (
    BaseErpTransport,
    ErpRuntimeBridge,
    create_erp_transport,
)
from app.services.file_manager import FileManager
from app.services.scheduler import MaintenanceScheduler
from app.services.task_manager import TaskManager
from app.services.updater import SelfUpdater


class AppContext:
    """Central service container owning all long-lived resources for clean startup & teardown."""

    def __init__(self) -> None:
        verify_ssl = bool(config_manager.get("erp.verify_ssl", True))
        self.http_client = httpx.AsyncClient(
            verify=verify_ssl,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=60.0),
        )
        self.storage = TaskStorage()
        self.file_manager = FileManager()
        self.task_manager = TaskManager(
            storage=self.storage,
            file_manager=self.file_manager,
            http_client=self.http_client,
        )
        self.updater = SelfUpdater(http_client=self.http_client)
        self.scheduler = MaintenanceScheduler(
            file_manager=self.file_manager,
            storage=self.storage,
        )
        self.bridge = ErpRuntimeBridge(
            task_manager=self.task_manager,
            updater=self.updater,
            http_client=self.http_client,
            drain_hook=self.drain_before_restart,
        )
        self.transport: BaseErpTransport = create_erp_transport(self.bridge)

    async def start(self) -> None:
        self._bind_delivery_handlers()
        await self.task_manager.start()
        await self.scheduler.start()
        await self.transport.start()
        log_manager.log_process(
            "AiFactory gateway started",
            version=get_app_version(),
            client_id=config_manager.get("client.client_id", ""),
            erp_mode=self.transport.mode_name,
        )

    def _bind_delivery_handlers(self) -> None:
        self.task_manager.set_result_delivery_handlers(
            primary_fn=self.transport.deliver_task_result,
            http_fallback_fn=self.bridge.deliver_http_callback,
        )

    async def reload_transport(self) -> None:
        await self.transport.stop()
        self.transport = create_erp_transport(self.bridge)
        self._bind_delivery_handlers()
        await self.transport.start()
        log_manager.log_process("Reloaded ERP transport", new_mode=self.transport.mode_name)

    async def drain_before_restart(self) -> None:
        await self.transport.stop()
        await self.task_manager.drain_and_stop()

    async def stop(self) -> None:
        await self.transport.stop()
        await self.scheduler.stop()
        await self.task_manager.drain_and_stop()
        await self.http_client.aclose()
        self.storage.close()
        log_manager.log_process("AiFactory gateway stopped cleanly")


def create_app() -> FastAPI:
    log_manager.setup()
    load_builtin_drivers()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        ctx = AppContext()
        app.state.ctx = ctx
        await ctx.start()
        try:
            yield
        finally:
            await ctx.stop()

    app = FastAPI(
        title="AiFactory Local Multi-Model Inference Gateway",
        version=get_app_version(),
        lifespan=lifespan,
    )
    app.add_middleware(AccessLogMiddleware)
    app.include_router(api_router)
    return app


app = create_app()
