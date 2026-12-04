"""Pluggable multi-agent RuntimeRegistry routing each session to its chosen backend."""

from __future__ import annotations

import asyncio
from pathlib import Path

from ..config import BridgeConfig
from ..protocol import AgentRuntimeInfo
from ..store import AttachmentDiskRecord
from .acp_stdio import AcpAgentSpec, AcpStdioRuntime
from .antigravity_sdk import AntigravitySdkRuntime
from .base import AgentRuntime, ExternalSessionCallback, RuntimeEventEmitter, TurnHandle
from .claude_code import ClaudeCodeRuntime
from .codex_cli import CodexCliRuntime

BUILTIN_ACP_SPECS: tuple[AcpAgentSpec, ...] = (
    AcpAgentSpec(
        agent_id="deepseek_harness",
        name="DeepSeek Harness",
        short_label="DSH",
        default_command="dsh",
        default_args=["--profile", "acp"],
        install_hint="npm install -g @deepseek-ai/dsh（并配置 DEEPSEEK_API_KEY）",
        description="通过原生 ACP 协议 (`dsh --profile acp`) 驱动 DeepSeek Harness",
        version_args=("--version",),
        requires_env_key="DEEPSEEK_API_KEY",
    ),
    AcpAgentSpec(
        agent_id="gemini_cli",
        name="Gemini CLI",
        short_label="Gemini",
        default_command="gemini",
        default_args=["--acp"],
        install_hint="npm install -g @google/gemini-cli",
        description="通过原生 ACP 协议 (`gemini --acp`) 驱动 Google Gemini CLI",
        version_args=("--version",),
    ),
)


class MultiAgentRuntime(AgentRuntime):
    """Routes turns and session lifecycles across multiple coding agent adapters."""

    def __init__(self, config: BridgeConfig, data_dir: Path) -> None:
        self._config = config
        self._data_dir = data_dir
        self._adapters: dict[str, AgentRuntime] = {}
        self._session_agents: dict[str, str] = {}
        self._lock = asyncio.Lock()

        # Built-in adapters
        self._adapters["antigravity"] = AntigravitySdkRuntime(
            config, data_dir / "sdk_sessions"
        )
        for spec in BUILTIN_ACP_SPECS:
            self._adapters[spec.agent_id] = AcpStdioRuntime(
                spec=spec, config=config, data_dir=data_dir
            )
        self._adapters["claude_code"] = ClaudeCodeRuntime(config)
        self._adapters["codex"] = CodexCliRuntime(config)

        # User-defined custom ACP agents from bridge-config.json
        self._sync_custom_acp_adapters(config)

    def _sync_custom_acp_adapters(self, config: BridgeConfig) -> None:
        for custom in config.custom_acp_agents:
            cid = custom.id.strip()
            if not cid or cid in self._adapters:
                continue
            spec = AcpAgentSpec(
                agent_id=cid,
                name=custom.name,
                short_label=custom.short_label or cid[:8].upper(),
                default_command=custom.command,
                default_args=list(custom.args),
                install_hint=f"检查自定义 ACP 命令 `{custom.command}` 是否可执行",
                description=custom.description or f"自定义 ACP 引擎 ({custom.command})",
                extra_env=dict(custom.env),
            )
            self._adapters[cid] = AcpStdioRuntime(
                spec=spec, config=config, data_dir=self._data_dir
            )

    def register_adapter(self, agent_id: str, adapter: AgentRuntime) -> None:
        """Dynamically register or replace a runtime adapter (useful for plugins/tests)."""
        self._adapters[agent_id] = adapter

    def has_agent(self, agent_id: str) -> bool:
        return agent_id in self._adapters

    def update_config(self, config: BridgeConfig) -> None:
        self._config = config
        self._sync_custom_acp_adapters(config)
        for adapter in self._adapters.values():
            adapter.update_config(config)

    def list_agents(self) -> list[AgentRuntimeInfo]:
        default_id = (self._config.default_agent_id or "antigravity").strip() or "antigravity"
        out: list[AgentRuntimeInfo] = []
        for aid, adapter in self._adapters.items():
            if hasattr(adapter, "probe_info"):
                info = adapter.probe_info(is_default=(aid == default_id))  # type: ignore[attr-defined]
                out.append(info)
            else:
                for item in adapter.list_agents():
                    out.append(item.model_copy(update={"isDefault": item.id == default_id}))
        return out

    def _resolve_adapter(self, agent_id: str) -> AgentRuntime:
        key = (agent_id or self._config.default_agent_id or "antigravity").strip() or "antigravity"
        adapter = self._adapters.get(key)
        if adapter is None:
            known = ", ".join(sorted(self._adapters.keys()))
            raise ValueError(f"Unknown agentId '{key}'. Available adapters: {known}")
        return adapter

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
        resolved_id = (agent_id or self._config.default_agent_id or "antigravity").strip() or "antigravity"
        adapter = self._resolve_adapter(resolved_id)
        async with self._lock:
            self._session_agents[session_id] = resolved_id
        return await adapter.start_turn(
            session_id=session_id,
            turn_id=turn_id,
            workspace_dir=workspace_dir,
            prompt=prompt,
            attachments=attachments,
            model=model,
            emit=emit,
            system_instructions=system_instructions,
            agent_id=resolved_id,
            external_session_id=external_session_id,
            on_external_session_id=on_external_session_id,
        )

    async def cancel_turn(self, session_id: str, turn_id: str | None = None) -> bool:
        async with self._lock:
            aid = self._session_agents.get(session_id)
        if aid and aid in self._adapters:
            if await self._adapters[aid].cancel_turn(session_id, turn_id):
                return True
        for adapter in self._adapters.values():
            if await adapter.cancel_turn(session_id, turn_id):
                return True
        return False

    async def close_session(self, session_id: str) -> None:
        async with self._lock:
            aid = self._session_agents.pop(session_id, None)
        if aid and aid in self._adapters:
            await self._adapters[aid].close_session(session_id)
            return
        for adapter in self._adapters.values():
            await adapter.close_session(session_id)

    async def shutdown(self) -> None:
        async with self._lock:
            self._session_agents.clear()
        await asyncio.gather(
            *(adapter.shutdown() for adapter in self._adapters.values()),
            return_exceptions=True,
        )
