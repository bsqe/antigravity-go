"""Native Claude Code headless stream-json runtime adapter (`claude -p`)."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from pathlib import Path
from typing import Any

from ..config import BridgeConfig
from ..protocol import AgentCapabilities, AgentRuntimeInfo
from ..store import AttachmentDiskRecord
from .base import AgentRuntime, ExternalSessionCallback, RuntimeEventEmitter, TurnHandle
from .win_subprocess import (
    build_clean_env,
    probe_cli_version,
    resolve_cli_argv,
    spawn_agent_subprocess,
    terminate_process_tree,
)

CLAUDE_READ_ONLY_TOOLS = "Read,Glob,Grep,LS,WebSearch,WebFetch"


class ClaudeCodeRuntime(AgentRuntime):
    """Drives locally installed Claude Code CLI via `--output-format stream-json`."""

    def __init__(self, config: BridgeConfig) -> None:
        self._config = config
        self._active_turns: dict[str, TurnHandle] = {}
        self._lock = asyncio.Lock()

    def update_config(self, config: BridgeConfig) -> None:
        self._config = config

    def _effective_executable(self) -> str:
        return self._config.agent_binaries.get("claude_code", "").strip() or "claude"

    def probe_info(self, *, is_default: bool = False) -> AgentRuntimeInfo:
        cmd = self._effective_executable()
        resolved, version = probe_cli_version(cmd, ("--version",))
        if not resolved:
            return AgentRuntimeInfo(
                id="claude_code",
                name="Claude Code",
                shortLabel="Claude",
                kind="cli",
                available=False,
                status="not_installed",
                detail=f"未在 PATH 中检测到 `{cmd}`",
                installHint="npm install -g @anthropic-ai/claude-code",
                isDefault=is_default,
                capabilities=AgentCapabilities(
                    streaming=True, thoughts=True, tools=True, images=False, resume=True, cancel=True, acp=False
                ),
            )
        return AgentRuntimeInfo(
            id="claude_code",
            name="Claude Code",
            shortLabel="Claude",
            kind="cli",
            available=True,
            status="ready",
            version=version,
            executablePath=resolved,
            detail="原生 headless stream-json 已就绪（复用本机 Claude 登录态）",
            installHint="npm install -g @anthropic-ai/claude-code",
            isDefault=is_default,
            capabilities=AgentCapabilities(
                streaming=True, thoughts=True, tools=True, images=False, resume=True, cancel=True, acp=False
            ),
        )

    def list_agents(self) -> list[AgentRuntimeInfo]:
        return [self.probe_info()]

    def _build_cli_args(
        self,
        *,
        model: str | None,
        external_session_id: str | None,
        system_instructions: str | None,
    ) -> list[str]:
        args: list[str] = [
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
        ]

        policy = self._config.effective_tool_policy()
        if policy == "read_only":
            args.extend(["--permission-mode", "plan", "--allowedTools", CLAUDE_READ_ONLY_TOOLS])
        elif policy == "edit_files":
            args.extend(["--permission-mode", "acceptEdits", "--disallowedTools", "Bash"])
        else:
            args.extend(["--permission-mode", "bypassPermissions"])

        if model and model.strip():
            args.extend(["--model", model.strip()])
        if external_session_id:
            args.extend(["--resume", external_session_id])
        elif system_instructions and system_instructions.strip():
            args.extend(["--append-system-prompt", system_instructions.strip()])
        return args

    @staticmethod
    def _compose_stdin_prompt(prompt: str, attachments: list[AttachmentDiskRecord]) -> str:
        if not attachments:
            return prompt
        hints = "\n".join(
            f"- Attached image ({att.info.filename}): {att.disk_path}" for att in attachments
        )
        return f"{prompt}\n\n[User attached local image files — inspect with Read if needed]\n{hints}".strip()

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
        agent_id: str = "claude_code",
        external_session_id: str | None = None,
        on_external_session_id: ExternalSessionCallback | None = None,
    ) -> TurnHandle:
        _ = agent_id
        cancelled_flag = asyncio.Event()
        proc_box: dict[str, asyncio.subprocess.Process | None] = {"proc": None}

        async def cancel_backend() -> None:
            cancelled_flag.set()
            proc = proc_box.get("proc")
            if proc is not None:
                await terminate_process_tree(proc)

        async def run() -> None:
            stderr_tail: deque[str] = deque(maxlen=25)
            try:
                cmd = self._effective_executable()
                cli_args = self._build_cli_args(
                    model=model,
                    external_session_id=external_session_id,
                    system_instructions=system_instructions,
                )
                argv = resolve_cli_argv(cmd, cli_args)
                if argv is None:
                    raise RuntimeError(
                        f"未检测到 Claude Code (`{cmd}`)。请先运行: npm install -g @anthropic-ai/claude-code"
                    )

                proc = await spawn_agent_subprocess(argv, cwd=workspace_dir, env=build_clean_env())
                proc_box["proc"] = proc

                # Feed prompt cleanly via stdin to bypass Windows cmd length/quoting traps
                if proc.stdin is not None:
                    stdin_text = self._compose_stdin_prompt(prompt, attachments)
                    proc.stdin.write(stdin_text.encode("utf-8"))
                    await proc.stdin.drain()
                    proc.stdin.close()

                async def drain_stderr() -> None:
                    if proc.stderr is None:
                        return
                    while True:
                        line = await proc.stderr.readline()
                        if not line:
                            break
                        txt = line.decode("utf-8", errors="replace").rstrip()
                        if txt:
                            stderr_tail.append(txt)

                stderr_task = asyncio.create_task(drain_stderr())

                captured_sid = external_session_id
                streamed_text_via_deltas = False
                streamed_thought_via_deltas = False
                seen_tool_ids: set[str] = set()
                usage_meta: dict[str, Any] | None = None
                result_error: str | None = None

                assert proc.stdout is not None
                while True:
                    raw_line = await proc.stdout.readline()
                    if not raw_line:
                        break
                    if cancelled_flag.is_set():
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line or not line.startswith("{"):
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue

                    sid = obj.get("session_id")
                    if isinstance(sid, str) and sid and sid != captured_sid:
                        captured_sid = sid
                        if on_external_session_id is not None:
                            await on_external_session_id(sid)

                    ev_type = str(obj.get("type") or "")

                    if ev_type == "stream_event":
                        inner = obj.get("event")
                        if isinstance(inner, dict):
                            inner_type = str(inner.get("type") or "")
                            if inner_type == "content_block_delta":
                                delta = inner.get("delta")
                                if isinstance(delta, dict):
                                    d_type = str(delta.get("type") or "")
                                    if d_type == "text_delta" and delta.get("text"):
                                        streamed_text_via_deltas = True
                                        await emit("text.delta", {"delta": str(delta["text"])})
                                    elif d_type == "thinking_delta" and delta.get("thinking"):
                                        streamed_thought_via_deltas = True
                                        await emit("thought.delta", {"delta": str(delta["thinking"])})
                            elif inner_type == "message_start":
                                streamed_text_via_deltas = False
                                streamed_thought_via_deltas = False

                    elif ev_type == "assistant":
                        message = obj.get("message")
                        blocks = message.get("content") if isinstance(message, dict) else []
                        if isinstance(blocks, list):
                            for blk in blocks:
                                if not isinstance(blk, dict):
                                    continue
                                btype = str(blk.get("type") or "")
                                if btype == "thinking" and not streamed_thought_via_deltas:
                                    t = str(blk.get("thinking") or "")
                                    if t:
                                        await emit("thought.delta", {"delta": t})
                                elif btype == "text" and not streamed_text_via_deltas:
                                    t = str(blk.get("text") or "")
                                    if t:
                                        await emit("text.delta", {"delta": t})
                                elif btype == "tool_use":
                                    tid = str(blk.get("id") or f"tool_{len(seen_tool_ids)}")
                                    if tid not in seen_tool_ids:
                                        seen_tool_ids.add(tid)
                                        await emit(
                                            "tool.call",
                                            {
                                                "id": tid,
                                                "name": str(blk.get("name") or "tool"),
                                                "args": blk.get("input") if isinstance(blk.get("input"), dict) else {},
                                            },
                                        )

                    elif ev_type == "user":
                        message = obj.get("message")
                        blocks = message.get("content") if isinstance(message, dict) else []
                        if isinstance(blocks, list):
                            for blk in blocks:
                                if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                                    continue
                                tid = str(blk.get("tool_use_id") or "tool")
                                content = blk.get("content")
                                if isinstance(content, list):
                                    preview = "\n".join(
                                        str(c.get("text") or "")
                                        for c in content
                                        if isinstance(c, dict) and c.get("text")
                                    )
                                else:
                                    preview = str(content or "")
                                await emit(
                                    "tool.result",
                                    {
                                        "id": tid,
                                        "name": "tool",
                                        "outputPreview": preview[:500],
                                    },
                                )

                    elif ev_type == "result":
                        if isinstance(obj.get("usage"), dict):
                            usage_meta = dict(obj["usage"])
                            if obj.get("total_cost_usd") is not None:
                                usage_meta["total_cost_usd"] = obj["total_cost_usd"]
                        if obj.get("is_error") is True:
                            result_error = str(obj.get("result") or "Claude Code reported an error")
                        elif not streamed_text_via_deltas and isinstance(obj.get("result"), str):
                            # Fallback if no assistant/stream_event text arrived
                            pass

                await proc.wait()
                await stderr_task

                if cancelled_flag.is_set():
                    await emit("turn.done", {"status": "cancelled"})
                    return

                if result_error:
                    await emit("turn.done", {"status": "error", "error": result_error})
                    return

                if proc.returncode not in (0, None):
                    err_detail = "\n".join(stderr_tail).strip() or f"claude exited with code {proc.returncode}"
                    await emit("turn.done", {"status": "error", "error": err_detail})
                    return

                done_data: dict[str, Any] = {"status": "completed"}
                if usage_meta:
                    done_data["usage"] = usage_meta
                await emit("turn.done", done_data)
            except asyncio.CancelledError:
                proc = proc_box.get("proc")
                if proc is not None:
                    await terminate_process_tree(proc)
                await emit("turn.done", {"status": "cancelled"})
            except Exception as exc:
                await emit("turn.done", {"status": "error", "error": str(exc)})
            finally:
                async with self._lock:
                    cur = self._active_turns.get(session_id)
                    if cur is not None and cur.turn_id == turn_id:
                        self._active_turns.pop(session_id, None)

        task = asyncio.create_task(run(), name=f"claude-turn-{session_id}-{turn_id}")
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

    async def shutdown(self) -> None:
        async with self._lock:
            handles = list(self._active_turns.values())
        for handle in handles:
            await handle.cancel()
