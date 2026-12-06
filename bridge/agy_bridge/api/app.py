"""FastAPI application assembly and lifespan wiring."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .. import __version__
from ..cloud_sync_worker import CloudSyncWorker
from ..config import ConfigManager
from ..hooks_receiver import router as hooks_router
from ..runtime.base import AgentRuntime
from ..runtime.registry import MultiAgentRuntime
from ..store import BridgeStore
from ..tunnels import CloudflaredManager, FrpRelayManager
from .routes_agents import router as agents_router
from .routes_auth import router as auth_router
from .routes_channels import router as channels_router
from .routes_desktop import router as desktop_router
from .routes_projects import router as projects_router
from .routes_sessions import router as sessions_router
from .routes_sync import router as sync_router
from .ws_stream import ConnectionHub, router as ws_router


def create_app(
    *,
    config_manager: ConfigManager | None = None,
    store: BridgeStore | None = None,
    runtime: AgentRuntime | None = None,
    tunnel_manager: CloudflaredManager | None = None,
    relay_manager: FrpRelayManager | None = None,
    auto_start_tunnel: bool = True,
    force_quick_tunnel: bool = False,
    on_tunnel_ready: Callable[[], None] | None = None,
) -> FastAPI:
    cfg_mgr = config_manager or ConfigManager()
    db_store = store or BridgeStore(cfg_mgr.db_path)
    agent_runtime = runtime or MultiAgentRuntime(cfg_mgr.config, cfg_mgr.data_dir)
    cf_manager = tunnel_manager or CloudflaredManager(cfg_mgr.config.port)
    frp_manager = relay_manager or FrpRelayManager(cfg_mgr.config.port, cfg_mgr.data_dir)
    sync_worker = CloudSyncWorker(cfg_mgr)
    hub = ConnectionHub()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if auto_start_tunnel:
            cfg = cfg_mgr.config
            if cfg.relay_enabled:
                await frp_manager.start(cfg)
            if (force_quick_tunnel or cfg.cloudflared_mode == "quick") and cf_manager.installed:
                await cf_manager.start_quick()
            elif (
                cfg.cloudflared_mode == "named"
                and cf_manager.installed
                and cfg.cloudflared_token
                and cfg.cloudflared_hostname
            ):
                await cf_manager.start_named(cfg.cloudflared_token, cfg.cloudflared_hostname)
            if cfg.cloud_sync_enabled:
                sync_worker.start()
        if on_tunnel_ready is not None:
            on_tunnel_ready()
        try:
            yield
        finally:
            await sync_worker.stop()
            await agent_runtime.shutdown()
            await frp_manager.stop()
            await cf_manager.stop()
            if store is None:
                db_store.close()

    app = FastAPI(
        title="Antigravity-Go Bridge",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.config_manager = cfg_mgr
    app.state.store = db_store
    app.state.runtime = agent_runtime
    app.state.tunnel_manager = cf_manager
    app.state.relay_manager = frp_manager
    app.state.cloud_sync_worker = sync_worker
    app.state.ws_hub = hub

    @app.get("/", include_in_schema=False)
    async def root() -> dict[str, object]:
        return {
            "ok": True,
            "service": "antigravity-go-bridge",
            "version": __version__,
            "ping": "/api/v1/ping",
        }

    app.include_router(auth_router)
    app.include_router(agents_router)
    app.include_router(projects_router)
    app.include_router(sessions_router)
    app.include_router(channels_router)
    app.include_router(desktop_router)
    app.include_router(sync_router)
    app.include_router(hooks_router)
    app.include_router(ws_router)
    return app
