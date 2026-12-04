"""REST endpoint exposing discovered multi-agent runtimes on the desktop host."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ..auth import require_device_auth
from ..protocol import AgentRuntimeInfo
from ..store import DeviceRecord

router = APIRouter(prefix="/api/v1", tags=["agents"])


@router.get("/agents", response_model=list[AgentRuntimeInfo])
async def list_agents(
    request: Request,
    _: DeviceRecord = Depends(require_device_auth),
) -> list[AgentRuntimeInfo]:
    runtime = getattr(request.app.state, "runtime", None)
    if runtime is None or not hasattr(runtime, "list_agents"):
        return []
    return list(runtime.list_agents())
