"""Native OpenAI Codex CLI JSONL runtime adapter (`codex exec --json`)."""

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


def _extract_item_text(item: dict[str, Any]) -> str:
    if isinstance(item.get("text"), str):
        return item["text"]
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for entry in content:
            if isinstance(entry, dict) and isinstance(entry.get("text"), str):
                parts.append(entry["text"])
            elif isinstance(entry, str):
                parts.append(entry)
        return "".join(parts)
    summary = item.get("summary")
    if isinstance(summary, list):
        return "\n".join(str(s) for s in summary if s)
    return ""


class CodexCliRuntime(AgentRuntime):
    """Drives locally installed OpenAI Codex CLI via `codex exec --json`."""

    def __init__(self, config: BridgeConfig) -> None:
        self._config = config
        self._active_turns: dict[str, TurnHandle] = {}
        self._lock = asyncio.Lock()

    def update_config(self, config: BridgeConfig) -> None:
        self._config = config

    def _effective_executable(self) -> str:
        return self._config.agent_binaries.get("codex", "").strip() or "codex"

    def probe_info(self, *, is_default: bool = False) -> AgentRuntimeInfo:
        cmd = self._effective_executable()
        resolved, version = probe_cli_version(cmd, ("--version",))
        if not resolved:
            return AgentRuntimeInfo(
                id="codex",
                name="OpenAI Codex CLI",
                shortLabel="Codex",
                kind="cli",
                available=False,
                status="not_installed",
                detail=f"未在 PATH 中检测到 `{cmd}`",
                installHint="npm install -g @openai/codex",
                isDefault=is_default,
                capabilities=AgentCapabilities(
                    streaming=True, thoughts=True, tools=True, images=True, resume=True, cancel=True, acp=False
                ),
            )
        return AgentRuntimeInfo(
            id="codex",
            name="OpenAI Codex CLI",
            shortLabel="Codex",
            kind="cli",
            available=True,
            status="ready",
            version=version,
            executablePath=resolved,
            detail="原生 `codex exec --json` 已就绪（支持图片附件与线程续聊）",
            installHint="npm install -g @openai/codex",
            isDefault=is_default,
            capabilities=AgentCapabilities(
                streaming=True, thoughts=True, tools=True, images=True, resume=True, cancel=True, acp=False
            ),
        )

    def list_agents(self) -> list[AgentRuntimeInfo]:
        return [self.probe_info()]

    def _build_cli_args(
        self,
        *,
        workspace_dir: Path,
        attachments: list[AttachmentDiskRecord],
        model: str | None,
        external_session_id: str | None,
    ) -> list[str]:
        policy = self._config.effective_tool_policy()
        sandbox = (
            "read-only"
            if policy == "read_only"
            else ("workspace-write" if policy == "edit_files" else "danger-full-access")
        )

        if external_session_id:
            args: list[str] = [
                "exec",
                "--cd",
                str(workspace_dir),
                "-s",
                sandbox,
                "resume",
                "--json",
                "--skip-git-repo-check",
            ]
            if model and model.strip():
                args.extend(["-m", model.strip()])
            for att in attachments:
                args.extend(["-i", str(att.disk_path)])
            args.extend([external_session_id, "-"])
            return args

        args = [
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--cd",
            str(workspace_dir),
            "-s",
            sandbox,
        ]
        if policy == "full":
            args.append("--approve-for-me")
        if model and model.strip():
            args.extend(["-m", model.strip()])
        for att in attachments:
            args.extend(["-i", str(att.disk_path)])
        args.append("-")
        return args

    @staticmethod
    def _compose_stdin_prompt(
        prompt: str, system_instructions: str | None, *, is_resume: bool
    ) -> str:
        if not is_resume and system_instructions and system_instructions.strip():
            return (
                f"[Context / Instructions]\n{system_instructions.strip()}\n\n"
                f"[User Request]\n{prompt}"
            )
        return prompt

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
        agent_id: str = "codex",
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
                    workspace_dir=workspace_dir,
                    attachments=attachments,
                    model=model,
                    external_session_id=external_session_id,
                )
                argv = resolve_cli_argv(cmd, cli_args)
                if argv is None:
                    raise RuntimeError(
                        f"未检测到 OpenAI Codex CLI (`{cmd}`)。请先运行: npm install -g @openai/codex"
                    )

                proc = await spawn_agent_subprocess(argv, cwd=workspace_dir, env=build_clean_env())
                proc_box["proc"] = proc

                if proc.stdin is not None:
                    stdin_text = self._compose_stdin_prompt(
                        prompt, system_instructions, is_resume=bool(external_session_id)
                    )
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

                captured_thread = external_session_id
                emitted_text_len: dict[str, int] = {}
                emitted_reason_len: dict[str, int] = {}
                seen_tools: set[str] = set()
                usage_meta: dict[str, Any] | None = None
                turn_error: str | None = None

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
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(ev, dict):
                        continue

                    ev_type = str(ev.get("type") or "")

                    if ev_type == "thread.started":
                        tid = ev.get("thread_id")
                        if isinstance(tid, str) and tid and tid != captured_thread:
                            captured_thread = tid
                            if on_external_session_id is not None:
                                await on_external_session_id(tid)

                    elif ev_type in ("item.started", "item.updated", "item.completed"):
                        item = ev.get("item")
                        if not isinstance(item, dict):
                            continue
                        item_id = str(item.get("id") or f"item_{len(seen_tools)}")
                        item_type = str(item.get("type") or "")

                        if item_type == "reasoning":
                            full = _extract_item_text(item)
                            prev = emitted_reason_len.get(item_id, 0)
                            if len(full) > prev:
                                delta = full[prev:]
                                emitted_reason_len[item_id] = len(full)
                                await emit("thought.delta", {"delta": delta})

                        elif item_type == "agent_message":
                            full = _extract_item_text(item)
                            prev = emitted_text_len.get(item_id, 0)
                            if len(full) > prev:
                                delta = full[prev:]
                                emitted_text_len[item_id] = len(full)
                                await emit("text.delta", {"delta": delta})

                        elif item_type == "command_execution":
                            cmd_str = str(item.get("command") or "")
                            if item_id not in seen_tools:
                                seen_tools.add(item_id)
                                await emit(
                                    "tool.call",
                                    {
                                        "id": item_id,
                                        "name": "command_execution",
                                        "args": {"command": cmd_str} if cmd_str else {},
                                    },
                                )
                            if ev_type == "item.completed":
                                out = str(item.get("aggregated_output") or "")
                                exit_code = item.get("exit_code")
                                preview = (
                                    f"[exit={exit_code}] {out}".strip()
                                    if exit_code is not None
                                    else out
                                )
                                await emit(
                                    "tool.result",
                                    {
                                        "id": item_id,
                                        "name": "command_execution",
                                        "outputPreview": preview[:500],
                                    },
                                )

                        elif item_type == "file_change":
                            changes = item.get("changes")
                            paths = [
                                f"{c.get('kind', 'edit')}: {c.get('path', '')}"
                                for c in changes
                                if isinstance(c, dict)
                            ] if isinstance(changes, list) else []
                            if item_id not in seen_tools:
                                seen_tools.add(item_id)
                                await emit(
                                    "tool.call",
                                    {
                                        "id": item_id,
                                        "name": "file_change",
                                        "args": {"changes": paths},
                                    },
                                )
                            if ev_type == "item.completed":
                                await emit(
                                    "tool.result",
                                    {
                                        "id": item_id,
                                        "name": "file_change",
                                        "outputPreview": ", ".join(paths)[:500],
                                    },
                                )

                        elif item_type in ("mcp_tool_call", "web_search"):
                            tname = str(item.get("tool") or item.get("name") or item_type)
                            if item_id not in seen_tools:
                                seen_tools.add(item_id)
                                args_obj = item.get("arguments")
                                if not isinstance(args_obj, dict):
                                    args_obj = {"query": item.get("query")} if item.get("query") else {}
                                await emit(
                                    "tool.call",
                                    {"id": item_id, "name": tname, "args": args_obj},
                                )
                            if ev_type == "item.completed":
                                res_val = item.get("result") or item.get("error") or ""
                                preview = (
                                    res_val
                                    if isinstance(res_val, str)
                                    else json.dumps(res_val, ensure_ascii=False)
                                )
                                await emit(
                                    "tool.result",
                                    {
                                        "id": item_id,
                                        "name": tname,
                                        "outputPreview": preview[:500],
                                    },
                                )

                    elif ev_type == "turn.completed":
                        if isinstance(ev.get("usage"), dict):
                            usage_meta = dict(ev["usage"])

                    elif ev_type in ("turn.failed", "error"):
                        err = ev.get("error")
                        if isinstance(err, dict):
                            turn_error = str(err.get("message") or err)
                        else:
                            turn_error = str(ev.get("message") or err or "Codex turn failed")

                await proc.wait()
                await stderr_task

                if cancelled_flag.is_set():
                    await emit("turn.done", {"status": "cancelled"})
                    return

                if turn_error:
                    await emit("turn.done", {"status": "error", "error": turn_error})
                    return

                if proc.returncode not in (0, None):
                    err_detail = "\n".join(stderr_tail).strip() or f"codex exited with code {proc.returncode}"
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

        task = asyncio.create_task(run(), name=f"codex-turn-{session_id}-{turn_id}")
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
