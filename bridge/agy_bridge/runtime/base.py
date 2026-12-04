"""Abstract runtime contract decoupling Bridge API/WS from underlying Agent engines."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..store import AttachmentDiskRecord

if TYPE_CHECKING:
    from ..config import BridgeConfig
    from ..protocol import AgentRuntimeInfo

RuntimeEventEmitter = Callable[[str, dict[str, Any]], Awaitable[None]]
ExternalSessionCallback = Callable[[str], Awaitable[None]]


@dataclass(slots=True)
class TurnHandle:
    """Handle representing an active in-flight agent turn."""

    turn_id: str
    session_id: str
    task: asyncio.Task[None]
    cancel_fn: Callable[[], Awaitable[None]] | None = None

    async def cancel(self) -> None:
        if self.cancel_fn is not None:
            try:
                await self.cancel_fn()
            except Exception:
                pass
        if not self.task.done():
            self.task.cancel()


class AgentRuntime(ABC):
    """Runtime lifecycle and streaming turn interface."""

    @abstractmethod
    async def start_turn(
        self,
        *,
        session_id: str,
        turn_id: str,
        workspace_dir: Path,
        prompt: str,
        attachments: list[AttachmentDiskRecord],
        model: str | None,
        emit: RuntimeEventEmitter,
        system_instructions: str | None = None,
        agent_id: str = "antigravity",
        external_session_id: str | None = None,
        on_external_session_id: ExternalSessionCallback | None = None,
    ) -> TurnHandle:
        """Start an asynchronous streaming turn and emit protocol deltas via `emit`."""

    @abstractmethod
    async def cancel_turn(self, session_id: str, turn_id: str | None = None) -> bool:
        """Abort the active turn for `session_id` (optionally matching `turn_id`)."""

    @abstractmethod
    async def close_session(self, session_id: str) -> None:
        """Release runtime resources associated with `session_id`."""

    @abstractmethod
    async def shutdown(self) -> None:
        """Gracefully close all active sessions and turns."""

    def update_config(self, config: BridgeConfig) -> None:
        """Apply updated Bridge configuration (e.g., tool policy, API keys)."""

    def list_agents(self) -> list[AgentRuntimeInfo]:
        """Discover available backend agents supported by this runtime."""
        return []
