"""Universal Agent Client Protocol (ACP) JSON-RPC 2.0 over stdio runtime adapter.

Powers any ACP-compliant coding agent out of the box, including:
- DeepSeek Harness (`dsh --profile acp`)
- Gemini CLI (`gemini --acp`)
- User-registered custom ACP agents in `bridge-config.json`
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import __version__
from ..config import BridgeConfig
from ..protocol import AgentCapabilities, AgentRuntimeInfo
from ..store import AttachmentDiskRecord
from .base import AgentRuntime, ExternalSessionCallback, RuntimeEventEmitter, TurnHandle
from .win_subprocess import (
    build_clean_env,
    find_executable_path,
    probe_cli_version,
    resolve_cli_argv,
    spawn_agent_subprocess,
    terminate_process_tree,
)

logger = logging.getLogger(__name__)

_READ_ONLY_KINDS = frozenset({"read", "search", "fetch", "think", "inspect", "view"})
_EDIT_KINDS = frozenset({"edit", "write", "create", "delete", "move", "patch"})
_READ_TITLE_HINTS = ("read", "view", "list", "search", "find", "grep", "glob", "ls", "web", "fetch")
_EDIT_TITLE_HINTS = ("edit", "write", "create", "patch", "modify", "save", "replace", "delete", "rename")


@dataclass(slots=True)
class AcpAgentSpec:
    """Declarative specification for launching an ACP-speaking agent subprocess."""

    agent_id: str
    name: str
    short_label: str
    default_command: str
    default_args: list[str]
    install_hint: str
    description: str = ""
    version_args: tuple[str, ...] = ("--version",)
    extra_env: dict[str, str] = field(default_factory=dict)
    requires_env_key: str | None = None


def classify_acp_permission(tool_call: dict[str, Any] | None) -> str:
    """Classify an ACP tool permission request into 'read', 'edit', or 'execute'."""
    if not isinstance(tool_call, dict):
        return "execute"

    kind = str(tool_call.get("kind") or "").strip().lower()
    if kind in _READ_ONLY_KINDS:
        return "read"
    if kind in _EDIT_KINDS:
        return "edit"
    if kind in ("execute", "command", "terminal", "shell", "bash"):
        return "execute"

    title = str(tool_call.get("title") or tool_call.get("name") or "").strip().lower()
    if title:
        if any(tok in title for tok in ("bash", "shell", "exec", "command", "terminal", "run_")):
            return "execute"
        if any(tok in title for tok in _EDIT_TITLE_HINTS):
            return "edit"
        if any(tok in title for tok in _READ_TITLE_HINTS):
            return "read"

    # Conservative default (e.g. minimal dsh-acp permission requests without metadata)
    return "execute"


def choose_acp_permission_option(
    *,
    policy_mode: str,
    tool_call: dict[str, Any] | None,
    options: list[dict[str, Any]],
) -> dict[str, Any]:
    """Select an ACP permission response outcome enforcing the bridge's 3-tier policy."""
    action = classify_acp_permission(tool_call)
    allow = (
        policy_mode == "full"
        or (policy_mode == "edit_files" and action in ("read", "edit"))
        or (policy_mode == "read_only" and action == "read")
    )

    preferred_kinds = (
        ("allow_once", "allow_always") if allow else ("reject_once", "reject_always")
    )
    for target_kind in preferred_kinds:
        for opt in options:
            if not isinstance(opt, dict):
                continue
            if str(opt.get("kind") or "").lower() == target_kind and opt.get("optionId"):
                return {"outcome": "selected", "optionId": str(opt["optionId"])}

    # Fallback by optionId / name keywords when kind is omitted
    keywords = ("allow", "approve", "yes") if allow else ("reject", "deny", "cancel", "no")
    for opt in options:
        if not isinstance(opt, dict) or not opt.get("optionId"):
            continue
        blob = f"{opt.get('optionId', '')} {opt.get('name', '')}".lower()
        if any(kw in blob for kw in keywords):
            return {"outcome": "selected", "optionId": str(opt["optionId"])}

    if allow and options and isinstance(options[0], dict) and options[0].get("optionId"):
        return {"outcome": "selected", "optionId": str(options[0]["optionId"])}

    return {"outcome": "cancelled"}


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        if isinstance(content.get("content"), dict) and isinstance(content["content"].get("text"), str):
            return content["content"]["text"]
        return ""
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            txt = _extract_text_from_content(item)
            if txt:
                parts.append(txt)
        return "\n".join(parts)
    return ""


class _AcpProcessSession:
    """Manages one persistent ACP JSON-RPC 2.0 subprocess for a Bridge session."""

    def __init__(
        self,
        *,
        proc: asyncio.subprocess.Process,
        workspace_dir: Path,
        get_policy: Any,
    ) -> None:
        self.proc = proc
        self.workspace_dir = workspace_dir
        self._get_policy = get_policy
        self.acp_session_id: str | None = None
        self.supports_load_session: bool = False
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._write_lock = asyncio.Lock()
        self._active_emit: RuntimeEventEmitter | None = None
        self._stderr_tail: deque[str] = deque(maxlen=25)
        self._reader_task = asyncio.create_task(self._stdout_loop(), name="acp-stdout-reader")
        self._stderr_task = asyncio.create_task(self._stderr_loop(), name="acp-stderr-reader")

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None and not self._reader_task.done()

    def stderr_summary(self) -> str:
        return "\n".join(self._stderr_tail).strip()

    async def _send_json(self, payload: dict[str, Any]) -> None:
        if self.proc.stdin is None or self.proc.returncode is not None:
            raise RuntimeError("ACP agent subprocess is not running")
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            self.proc.stdin.write(line)
            await self.proc.stdin.drain()

    async def request(
        self, method: str, params: dict[str, Any], *, timeout_sec: float | None = 30.0
    ) -> Any:
        req_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": method,
                    "params": params,
                }
            )
            if timeout_sec is not None:
                return await asyncio.wait_for(fut, timeout=timeout_sec)
            return await fut
        finally:
            self._pending.pop(req_id, None)

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send_json({"jsonrpc": "2.0", "method": method, "params": params})

    async def initialize(self) -> dict[str, Any]:
        result = await self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
                "clientInfo": {
                    "name": "antigravity-go-bridge",
                    "version": __version__,
                },
            },
            timeout_sec=30.0,
        )
        caps = result.get("agentCapabilities") if isinstance(result, dict) else {}
        if isinstance(caps, dict):
            self.supports_load_session = bool(caps.get("loadSession"))
        return result if isinstance(result, dict) else {}

    async def ensure_session(self, external_session_id: str | None = None) -> str:
        if self.acp_session_id:
            return self.acp_session_id

        if external_session_id and self.supports_load_session:
            try:
                await self.request(
                    "session/load",
                    {
                        "sessionId": external_session_id,
                        "cwd": str(self.workspace_dir),
                        "mcpServers": [],
                    },
                    timeout_sec=20.0,
                )
                self.acp_session_id = external_session_id
                return external_session_id
            except Exception as exc:
                logger.info("ACP session/load failed (%s); falling back to session/new", exc)

        created = await self.request(
            "session/new",
            {
                "cwd": str(self.workspace_dir),
                "mcpServers": [],
            },
            timeout_sec=30.0,
        )
        sid = str(created.get("sessionId") or "") if isinstance(created, dict) else ""
        if not sid:
            raise RuntimeError("ACP agent did not return a sessionId from session/new")
        self.acp_session_id = sid
        return sid

    async def run_prompt(
        self,
        *,
        session_id: str,
        prompt_blocks: list[dict[str, Any]],
        emit: RuntimeEventEmitter,
    ) -> dict[str, Any]:
        self._active_emit = emit
        try:
            res = await self.request(
                "session/prompt",
                {"sessionId": session_id, "prompt": prompt_blocks},
                timeout_sec=None,
            )
            return res if isinstance(res, dict) else {}
        finally:
            self._active_emit = None

    async def send_cancel(self) -> None:
        if self.acp_session_id and self.alive:
            try:
                await self.notify("session/cancel", {"sessionId": self.acp_session_id})
            except Exception:
                pass

    async def _stderr_loop(self) -> None:
        if self.proc.stderr is None:
            return
        try:
            while True:
                raw = await self.proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    self._stderr_tail.append(line)
        except Exception:
            pass

    async def _stdout_loop(self) -> None:
        assert self.proc.stdout is not None
        try:
            while True:
                raw = await self.proc.stdout.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").strip()
                if not text or not text.startswith("{"):
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                await self._dispatch_message(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail_pending(RuntimeError(f"ACP stdout loop error: {exc}"))
        finally:
            err_tail = self.stderr_summary()
            detail = f"ACP agent process exited unexpectedly ({err_tail})" if err_tail else "ACP agent process exited"
            self._fail_pending(RuntimeError(detail))

    def _fail_pending(self, exc: Exception) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    async def _dispatch_message(self, msg: dict[str, Any]) -> None:
        # 1. Response to a client->agent JSON-RPC request
        if "id" in msg and "method" not in msg:
            req_id = msg.get("id")
            fut = self._pending.get(req_id) if isinstance(req_id, int) else None
            if fut is not None and not fut.done():
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    err_msg = err.get("message") if isinstance(err, dict) else str(err)
                    fut.set_exception(RuntimeError(f"ACP error: {err_msg}"))
                else:
                    fut.set_result(msg.get("result"))
            return

        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # 2. Agent->Client bidirectional RPC request (e.g., session/request_permission)
        if "id" in msg and method:
            await self._handle_agent_request(msg["id"], method, params)
            return

        # 3. One-way notification (session/update)
        if method == "session/update":
            await self._handle_session_update(params)

    async def _handle_agent_request(
        self, req_id: Any, method: str, params: dict[str, Any]
    ) -> None:
        if method == "session/request_permission":
            tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else None
            options = params.get("options") if isinstance(params.get("options"), list) else []
            policy_mode = self._get_policy()
            outcome = choose_acp_permission_option(
                policy_mode=policy_mode,
                tool_call=tool_call,
                options=options,
            )
            await self._send_json({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome}})
            return

        # Politely decline unsupported optional client callbacks (fs/*, terminal/*)
        await self._send_json(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32601,
                    "message": f"Method not supported by remote bridge client: {method}",
                },
            }
        )

    async def _handle_session_update(self, params: dict[str, Any]) -> None:
        emit = self._active_emit
        if emit is None:
            return
        update = params.get("update") if isinstance(params.get("update"), dict) else params
        kind = str(update.get("sessionUpdate") or update.get("type") or "").strip()

        if kind == "agent_thought_chunk":
            delta = _extract_text_from_content(update.get("content"))
            if delta:
                await emit("thought.delta", {"delta": delta})
        elif kind == "agent_message_chunk":
            delta = _extract_text_from_content(update.get("content"))
            if delta:
                await emit("text.delta", {"delta": delta})
        elif kind == "tool_call":
            tool_id = str(update.get("toolCallId") or update.get("id") or "tool")
            name = str(update.get("title") or update.get("kind") or update.get("name") or "tool")
            raw_in = update.get("rawInput")
            args = raw_in if isinstance(raw_in, dict) else ({"input": raw_in} if raw_in else {})
            await emit("tool.call", {"id": tool_id, "name": name, "args": args})
        elif kind == "tool_call_update":
            tool_id = str(update.get("toolCallId") or update.get("id") or "tool")
            name = str(update.get("title") or update.get("kind") or update.get("name") or "tool")
            status = str(update.get("status") or "").lower()
            preview = _extract_text_from_content(update.get("content"))
            if not preview and update.get("rawOutput") is not None:
                raw_out = update["rawOutput"]
                preview = (
                    raw_out
                    if isinstance(raw_out, str)
                    else json.dumps(raw_out, ensure_ascii=False)
                )
            if status in ("completed", "failed", "error") or preview:
                await emit(
                    "tool.result",
                    {"id": tool_id, "name": name, "outputPreview": preview[:500]},
                )
        elif kind == "plan":
            entries = update.get("entries")
            if isinstance(entries, list) and entries:
                lines = [
                    f"- [{e.get('status', 'pending')}] {e.get('content', '')}"
                    for e in entries
                    if isinstance(e, dict) and e.get("content")
                ]
                if lines:
                    await emit("thought.delta", {"delta": "\n".join(lines) + "\n"})

    async def close(self) -> None:
        self._fail_pending(RuntimeError("ACP session closed"))
        await terminate_process_tree(self.proc)
        for task in (self._reader_task, self._stderr_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(self._reader_task, self._stderr_task, return_exceptions=True)


class AcpStdioRuntime(AgentRuntime):
    """Generic ACP JSON-RPC 2.0 stdio adapter parameterized by `AcpAgentSpec`."""

    def __init__(
        self,
        *,
        spec: AcpAgentSpec,
        config: BridgeConfig,
        data_dir: Path,
    ) -> None:
        self.spec = spec
        self._config = config
        self._data_dir = data_dir
        self._sessions: dict[str, _AcpProcessSession] = {}
        self._active_turns: dict[str, TurnHandle] = {}
        self._lock = asyncio.Lock()

    def update_config(self, config: BridgeConfig) -> None:
        self._config = config

    def _effective_executable(self) -> str:
        override = self._config.agent_binaries.get(self.spec.agent_id, "").strip()
        return override or self.spec.default_command

    def _build_env(self) -> dict[str, str]:
        extra = dict(self.spec.extra_env)
        if self.spec.agent_id == "deepseek_harness":
            extra["DSH_HOME"] = str(self._config.effective_dsh_home(self._data_dir))
            ds_key = self._config.effective_deepseek_api_key()
            if ds_key:
                extra["DEEPSEEK_API_KEY"] = ds_key
            if self._config.deepseek_model.strip():
                extra["DSH_MODEL"] = self._config.deepseek_model.strip()
        elif self.spec.agent_id == "gemini_cli":
            api_key = self._config.effective_api_key()
            if api_key:
                extra["GEMINI_API_KEY"] = api_key
        return build_clean_env(extra)

    def probe_info(self, *, is_default: bool = False) -> AgentRuntimeInfo:
        cmd = self._effective_executable()
        resolved, version = probe_cli_version(cmd, self.spec.version_args)
        if not resolved:
            return AgentRuntimeInfo(
                id=self.spec.agent_id,
                name=self.spec.name,
                shortLabel=self.spec.short_label,
                kind="acp",
                available=False,
                status="not_installed",
                detail=f"未在 PATH 中检测到 `{cmd}`",
                installHint=self.spec.install_hint,
                isDefault=is_default,
                capabilities=AgentCapabilities(
                    streaming=True, thoughts=True, tools=True, images=True, resume=True, cancel=True, acp=True
                ),
            )

        env_now = self._build_env()
        needs_auth = bool(
            self.spec.requires_env_key and not env_now.get(self.spec.requires_env_key, "").strip()
        )
        status = "needs_auth" if needs_auth else "ready"
        detail = (
            f"已检测到 `{Path(resolved).name}`，建议设置环境变量 `{self.spec.requires_env_key}`"
            if needs_auth
            else (self.spec.description or f"ACP 协议已就绪 ({Path(resolved).name})")
        )
        return AgentRuntimeInfo(
            id=self.spec.agent_id,
            name=self.spec.name,
            shortLabel=self.spec.short_label,
            kind="acp",
            available=True,
            status=status,  # type: ignore[arg-type]
            version=version,
            executablePath=resolved,
            detail=detail,
            installHint=self.spec.install_hint,
            isDefault=is_default,
            capabilities=AgentCapabilities(
                streaming=True, thoughts=True, tools=True, images=True, resume=True, cancel=True, acp=True
            ),
        )

    def list_agents(self) -> list[AgentRuntimeInfo]:
        return [self.probe_info()]

    async def _get_or_spawn_session(
        self,
        *,
        session_id: str,
        workspace_dir: Path,
        external_session_id: str | None,
    ) -> tuple[_AcpProcessSession, str]:
        async with self._lock:
            existing = self._sessions.get(session_id)
            if existing is not None and existing.alive and existing.workspace_dir == workspace_dir:
                acp_sid = await existing.ensure_session(external_session_id)
                return existing, acp_sid
            if existing is not None:
                self._sessions.pop(session_id, None)
                await existing.close()

        cmd = self._effective_executable()
        argv = resolve_cli_argv(cmd, list(self.spec.default_args))
        if argv is None:
            raise RuntimeError(
                f"未检测到 {self.spec.name} (`{cmd}`)。安装提示: {self.spec.install_hint}"
            )

        proc = await spawn_agent_subprocess(argv, cwd=workspace_dir, env=self._build_env())
        acp_sess = _AcpProcessSession(
            proc=proc,
            workspace_dir=workspace_dir,
            get_policy=lambda: self._config.effective_tool_policy(),
        )
        try:
            await acp_sess.initialize()
            acp_sid = await acp_sess.ensure_session(external_session_id)
        except Exception:
            await acp_sess.close()
            raise

        async with self._lock:
            self._sessions[session_id] = acp_sess
        return acp_sess, acp_sid

    @staticmethod
    def _build_prompt_blocks(
        *,
        prompt: str,
        attachments: list[AttachmentDiskRecord],
        system_instructions: str | None,
        is_first_turn: bool,
    ) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        full_text = prompt
        if is_first_turn and system_instructions and system_instructions.strip():
            full_text = (
                f"[Context / Instructions]\n{system_instructions.strip()}\n\n"
                f"[User Request]\n{prompt}"
            )
        if full_text:
            blocks.append({"type": "text", "text": full_text})
        for att in attachments:
            try:
                b64 = base64.b64encode(att.disk_path.read_bytes()).decode("ascii")
                blocks.append(
                    {
                        "type": "image",
                        "data": b64,
                        "mimeType": att.info.mimeType,
                    }
                )
            except OSError:
                blocks.append({"type": "text", "text": f"[Attached image: {att.disk_path}]"})
        return blocks or [{"type": "text", "text": ""}]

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
        agent_id: str = "deepseek_harness",
        external_session_id: str | None = None,
        on_external_session_id: ExternalSessionCallback | None = None,
    ) -> TurnHandle:
        _ = (model, agent_id)
        cancelled_flag = asyncio.Event()
        session_box: dict[str, _AcpProcessSession | None] = {"sess": None}

        async def cancel_backend() -> None:
            cancelled_flag.set()
            sess = session_box.get("sess")
            if sess is not None:
                await sess.send_cancel()

        async def run() -> None:
            try:
                is_first = external_session_id is None and session_id not in self._sessions
                acp_sess, acp_sid = await self._get_or_spawn_session(
                    session_id=session_id,
                    workspace_dir=workspace_dir,
                    external_session_id=external_session_id,
                )
                session_box["sess"] = acp_sess
                if on_external_session_id is not None and acp_sid and acp_sid != external_session_id:
                    await on_external_session_id(acp_sid)

                if cancelled_flag.is_set():
                    await emit("turn.done", {"status": "cancelled"})
                    return

                blocks = self._build_prompt_blocks(
                    prompt=prompt,
                    attachments=attachments,
                    system_instructions=system_instructions,
                    is_first_turn=is_first,
                )
                result = await acp_sess.run_prompt(
                    session_id=acp_sid,
                    prompt_blocks=blocks,
                    emit=emit,
                )
                stop_reason = str(result.get("stopReason") or "end_turn").lower()
                final_status = (
                    "cancelled"
                    if cancelled_flag.is_set() or stop_reason == "cancelled"
                    else "completed"
                )
                done_data: dict[str, Any] = {"status": final_status}
                if isinstance(result.get("usage"), dict):
                    done_data["usage"] = result["usage"]
                await emit("turn.done", done_data)
            except asyncio.CancelledError:
                sess = session_box.get("sess")
                if sess is not None:
                    await sess.send_cancel()
                await emit("turn.done", {"status": "cancelled"})
            except Exception as exc:
                await emit("turn.done", {"status": "error", "error": str(exc)})
            finally:
                async with self._lock:
                    cur = self._active_turns.get(session_id)
                    if cur is not None and cur.turn_id == turn_id:
                        self._active_turns.pop(session_id, None)

        task = asyncio.create_task(run(), name=f"acp-{self.spec.agent_id}-{session_id}-{turn_id}")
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
            sess = self._sessions.pop(session_id, None)
        if sess is not None:
            await sess.close()

    async def shutdown(self) -> None:
        async with self._lock:
            handles = list(self._active_turns.values())
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for handle in handles:
            await handle.cancel()
        for sess in sessions:
            await sess.close()
