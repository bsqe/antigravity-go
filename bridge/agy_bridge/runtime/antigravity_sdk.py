"""Official `google-antigravity` Python SDK runtime adapter.

Manages one stateful `Agent` context per session, streams semantic chunks
(`Thought`, `Text`, `ToolCall`, `ToolResult`) in exact order via
`ChatResponse.chunks`, supports multimodal image attachments via `from_file`,
and invokes native `await response.cancel()` on mid-turn abort.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import BridgeConfig
from ..protocol import AgentCapabilities, AgentRuntimeInfo
from ..store import AttachmentDiskRecord
from .base import AgentRuntime, ExternalSessionCallback, RuntimeEventEmitter, TurnHandle

READ_ONLY_TOOLS = (
    "LIST_DIR",
    "VIEW_FILE",
    "FIND_FILE",
    "SEARCH_DIR",
    "SEARCH_WEB",
    "READ_URL_CONTENT",
    "FINISH",
)

EDIT_FILES_TOOLS = (
    *READ_ONLY_TOOLS,
    "CREATE_FILE",
    "EDIT_FILE",
)


@dataclass(slots=True)
class _ActiveSessionAgent:
    agent: Any
    workspace_dir: Path
    model: str | None
    tool_policy: str
    system_instructions_hash: str


class AntigravitySdkRuntime(AgentRuntime):
    """Runtime backed directly by the official `google-antigravity` Python SDK."""

    def __init__(self, config: BridgeConfig, sessions_save_dir: Path) -> None:
        self._config = config
        self._save_dir = sessions_save_dir
        self._save_dir.mkdir(parents=True, exist_ok=True)
        self._agents: dict[str, _ActiveSessionAgent] = {}
        self._active_turns: dict[str, TurnHandle] = {}
        self._lock = asyncio.Lock()

    def update_config(self, config: BridgeConfig) -> None:
        """Apply updated Bridge configuration (e.g., tool policy) for subsequent turns."""
        self._config = config

    def probe_info(self, *, is_default: bool = False) -> AgentRuntimeInfo:
        """Report readiness of the official `google-antigravity` Python SDK runtime."""
        sdk_version: str | None = None
        sdk_available = False
        try:
            import importlib.metadata

            import google.antigravity  # noqa: F401

            sdk_available = True
            try:
                sdk_version = importlib.metadata.version("google-antigravity")
            except Exception:
                sdk_version = "installed"
        except Exception:
            sdk_available = False

        has_auth = self._config.auth_mode == "vertex" or bool(self._config.effective_api_key())
        if not sdk_available:
            status = "not_installed"
            detail = "未安装官方 google-antigravity Python SDK"
        elif not has_auth:
            status = "needs_auth"
            detail = "尚未配置 GEMINI_API_KEY（或切换到 vertex 模式）"
        else:
            status = "ready"
            detail = f"官方 SDK 已就绪 ({self._config.auth_mode})"

        return AgentRuntimeInfo(
            id="antigravity",
            name="Google Antigravity",
            shortLabel="AGY",
            kind="sdk",
            available=sdk_available,
            status=status,  # type: ignore[arg-type]
            version=sdk_version,
            detail=detail,
            installHint="pip install google-antigravity",
            isDefault=is_default,
            capabilities=AgentCapabilities(
                streaming=True,
                thoughts=True,
                tools=True,
                images=True,
                resume=True,
                cancel=True,
                acp=False,
            ),
        )

    def list_agents(self) -> list[AgentRuntimeInfo]:
        return [self.probe_info(is_default=True)]

    def _build_local_config(
        self,
        *,
        session_id: str,
        workspace_dir: Path,
        model: str | None,
        system_instructions: str | None = None,
    ) -> Any:
        import google.antigravity as ag
        from google.antigravity import types as ag_types
        from google.antigravity.hooks import policy as ag_policy

        policy_mode = self._config.effective_tool_policy()
        capabilities_kwargs: dict[str, Any] = {}
        extra_policies: list[Any] | None = None
        if policy_mode == "read_only":
            capabilities_kwargs["enabled_tools"] = [
                getattr(ag.BuiltinTools, name)
                for name in READ_ONLY_TOOLS
                if hasattr(ag.BuiltinTools, name)
            ]
        elif policy_mode == "edit_files":
            capabilities_kwargs["enabled_tools"] = [
                getattr(ag.BuiltinTools, name)
                for name in EDIT_FILES_TOOLS
                if hasattr(ag.BuiltinTools, name)
            ]
        elif policy_mode == "full":
            extra_policies = [ag_policy.allow_all()]

        sdk_conversation_id = (
            session_id
            if len(session_id) >= 32
            else str(uuid.uuid5(uuid.NAMESPACE_URL, f"agy-go:{session_id}"))
        )
        session_save_dir = self._save_dir / sdk_conversation_id
        session_save_dir.mkdir(parents=True, exist_ok=True)
        config_kwargs: dict[str, Any] = {
            "workspaces": [str(workspace_dir)],
            "conversation_id": sdk_conversation_id,
            "session_continuation_mode": ag_types.SessionContinuationMode.CREATE_OR_RESUME,
            "save_dir": str(session_save_dir),
            "capabilities": ag.CapabilitiesConfig(**capabilities_kwargs),
        }
        if extra_policies is not None:
            config_kwargs["policies"] = extra_policies
        if system_instructions and system_instructions.strip():
            config_kwargs["system_instructions"] = system_instructions.strip()

        effective_model = (model or self._config.default_model or "").strip()
        if effective_model:
            config_kwargs["model"] = effective_model

        api_key = self._config.effective_api_key()
        if self._config.auth_mode == "vertex":
            config_kwargs["vertex"] = True
            if api_key:
                config_kwargs["api_key"] = api_key
        elif api_key:
            config_kwargs["api_key"] = api_key

        return ag.LocalAgentConfig(**config_kwargs)

    async def _get_or_start_agent(
        self,
        *,
        session_id: str,
        workspace_dir: Path,
        model: str | None,
        system_instructions: str | None = None,
    ) -> Any:
        import google.antigravity as ag

        policy_mode = self._config.effective_tool_policy()
        sys_hash = hashlib.sha256((system_instructions or "").encode("utf-8")).hexdigest()

        async with self._lock:
            existing = self._agents.get(session_id)
            if (
                existing is not None
                and existing.workspace_dir == workspace_dir
                and existing.model == model
                and existing.tool_policy == policy_mode
                and existing.system_instructions_hash == sys_hash
            ):
                return existing.agent

            if existing is not None:
                await self._close_agent_unlocked(session_id)

            local_cfg = self._build_local_config(
                session_id=session_id,
                workspace_dir=workspace_dir,
                model=model,
                system_instructions=system_instructions,
            )
            agent = ag.Agent(local_cfg)
            await agent.__aenter__()
            self._agents[session_id] = _ActiveSessionAgent(
                agent=agent,
                workspace_dir=workspace_dir,
                model=model,
                tool_policy=policy_mode,
                system_instructions_hash=sys_hash,
            )
            return agent

    async def _close_agent_unlocked(self, session_id: str) -> None:
        entry = self._agents.pop(session_id, None)
        if entry is not None:
            try:
                await entry.agent.__aexit__(None, None, None)
            except Exception:
                pass

    @staticmethod
    def _build_prompt_payload(
        prompt: str, attachments: list[AttachmentDiskRecord]
    ) -> Any:
        import google.antigravity as ag

        if not attachments:
            return prompt

        parts: list[Any] = []
        if prompt:
            parts.append(prompt)
        for att in attachments:
            parts.append(ag.from_file(att.disk_path, description=att.info.filename))
        return parts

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
        _ = (agent_id, external_session_id, on_external_session_id)
        from google.antigravity import types as ag_types

        cancelled_flag = asyncio.Event()
        response_box: dict[str, Any] = {"response": None}

        async def cancel_backend() -> None:
            cancelled_flag.set()
            resp = response_box.get("response")
            if resp is not None:
                try:
                    await resp.cancel()
                except Exception:
                    pass

        async def run() -> None:
            try:
                agent = await self._get_or_start_agent(
                    session_id=session_id,
                    workspace_dir=workspace_dir,
                    model=model,
                    system_instructions=system_instructions,
                )
                payload = self._build_prompt_payload(prompt, attachments)
                response = await agent.chat(payload)
                response_box["response"] = response

                if cancelled_flag.is_set():
                    await response.cancel()
                    await emit("turn.done", {"status": "cancelled"})
                    return

                async for chunk in response.chunks:
                    if cancelled_flag.is_set():
                        await response.cancel()
                        await emit("turn.done", {"status": "cancelled"})
                        return

                    if isinstance(chunk, ag_types.Thought):
                        if chunk.text:
                            await emit("thought.delta", {"delta": chunk.text})
                    elif isinstance(chunk, ag_types.Text):
                        if chunk.text:
                            await emit("text.delta", {"delta": chunk.text})
                    elif isinstance(chunk, ag_types.ToolCall):
                        await emit(
                            "tool.call",
                            {
                                "id": chunk.id or chunk.step_id or chunk.name,
                                "name": chunk.name,
                                "args": chunk.args if isinstance(chunk.args, dict) else {},
                            },
                        )
                    elif isinstance(chunk, ag_types.ToolResult):
                        preview = (
                            str(chunk.error)
                            if chunk.error
                            else (str(chunk.result)[:400] if chunk.result is not None else "")
                        )
                        await emit(
                            "tool.result",
                            {
                                "id": chunk.id or chunk.step_id or chunk.name,
                                "name": chunk.name,
                                "outputPreview": preview,
                            },
                        )

                done_data: dict[str, Any] = {
                    "status": "cancelled" if cancelled_flag.is_set() else "completed",
                }
                usage = response.usage_metadata
                if usage is not None and hasattr(usage, "model_dump"):
                    done_data["usage"] = usage.model_dump(mode="json")
                await emit("turn.done", done_data)
            except asyncio.CancelledError:
                resp = response_box.get("response")
                if resp is not None:
                    try:
                        await resp.cancel()
                    except Exception:
                        pass
                await emit("turn.done", {"status": "cancelled"})
            except Exception as exc:
                await emit("turn.done", {"status": "error", "error": str(exc)})
            finally:
                async with self._lock:
                    cur = self._active_turns.get(session_id)
                    if cur is not None and cur.turn_id == turn_id:
                        self._active_turns.pop(session_id, None)

        task = asyncio.create_task(run(), name=f"agy-turn-{session_id}-{turn_id}")
        handle = TurnHandle(
            turn_id=turn_id,
            session_id=session_id,
            task=task,
            cancel_fn=cancel_backend,
        )
        async with self._lock:
            self._active_turns[session_id] = handle
        return handle

    async def cancel_turn(self, session_id: str, turn_id: str | None = None) -> bool:
        async with self._lock:
            handle = self._active_turns.get(session_id)
            if handle is None:
                return False
            if turn_id is not None and handle.turn_id != turn_id:
                return False
        await handle.cancel()
        return True

    async def close_session(self, session_id: str) -> None:
        await self.cancel_turn(session_id)
        async with self._lock:
            await self._close_agent_unlocked(session_id)

    async def shutdown(self) -> None:
        async with self._lock:
            handles = list(self._active_turns.values())
            session_ids = list(self._agents.keys())
        for handle in handles:
            await handle.cancel()
        async with self._lock:
            for sid in session_ids:
                await self._close_agent_unlocked(sid)
