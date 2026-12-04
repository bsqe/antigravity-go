"""Comprehensive tests for multi-agent adapters (ACP/DeepSeek Harness, Claude Code, Codex, Registry)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agy_bridge.api.app import create_app
from agy_bridge.config import BridgeConfig, ConfigManager, CustomAcpAgentConfig
from agy_bridge.runtime.acp_stdio import (
    AcpAgentSpec,
    AcpStdioRuntime,
    choose_acp_permission_option,
    classify_acp_permission,
)
from agy_bridge.runtime.claude_code import ClaudeCodeRuntime
from agy_bridge.runtime.codex_cli import CodexCliRuntime
from agy_bridge.runtime.registry import MultiAgentRuntime
from agy_bridge.runtime.win_subprocess import _unwrap_windows_cmd_shim
from agy_bridge.store import AttachmentDiskRecord, BridgeStore
from agy_bridge.protocol import AttachmentInfo
from agy_bridge.tunnels import CloudflaredManager

# ── Mock Subprocess Scripts (pure Python, zero external deps) ─────────────────

FAKE_ACP_SERVER_CODE = r"""
import json, os, sys

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

req_counter = 100
loaded_sessions = set()

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {"loadSession": True},
                "agentInfo": {"name": "fake-dsh-acp", "version": "0.1.0"},
            },
        })
    elif method == "session/new":
        sid = "acp_sess_001"
        loaded_sessions.add(sid)
        send({"jsonrpc": "2.0", "id": msg_id, "result": {"sessionId": sid}})
    elif method == "session/load":
        sid = params.get("sessionId", "acp_sess_001")
        loaded_sessions.add(sid)
        send({"jsonrpc": "2.0", "id": msg_id, "result": {}})
    elif method == "session/prompt":
        sid = params.get("sessionId", "acp_sess_001")
        blocks = params.get("prompt") or []
        user_text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        image_count = sum(1 for b in blocks if b.get("type") == "image")

        # Emit thinking chunk
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "ACP reasoning step. "},
                },
            },
        })

        # Request permission for a shell command (tests 3-tier policy interception!)
        req_counter += 1
        perm_id = req_counter
        send({
            "jsonrpc": "2.0",
            "id": perm_id,
            "method": "session/request_permission",
            "params": {
                "sessionId": sid,
                "toolCall": {"toolCallId": "tc_shell_1", "kind": "execute", "title": "run_shell"},
                "options": [
                    {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
                ],
            },
        })
        perm_reply = json.loads(sys.stdin.readline())
        outcome = (perm_reply.get("result") or {}).get("outcome") or {}
        chosen = outcome.get("optionId", "none")

        # Emit tool_call + tool_call_update
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc_shell_1",
                    "title": "run_shell",
                    "kind": "execute",
                    "rawInput": {"cmd": "echo hi"},
                },
            },
        })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc_shell_1",
                    "title": "run_shell",
                    "status": "completed",
                    "rawOutput": f"perm={chosen}",
                },
            },
        })

        # Emit final text echoing DSH_HOME/key status, permission decision, prompt & images
        dsh_home_set = bool(os.environ.get("DSH_HOME"))
        ds_key = os.environ.get("DEEPSEEK_API_KEY", "")
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {
                        "type": "text",
                        "text": f"ACP({sid}) perm={chosen} key={ds_key} dsh_home={dsh_home_set} imgs={image_count} :: {user_text}",
                    },
                },
            },
        })
        send({"jsonrpc": "2.0", "id": msg_id, "result": {"stopReason": "end_turn"}})
"""

FAKE_CLAUDE_CLI_CODE = r"""
import json, sys

argv = sys.argv[1:]
prompt = sys.stdin.read()

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

resume_id = None
if "--resume" in argv:
    resume_id = argv[argv.index("--resume") + 1]
sid = resume_id or "claude_sess_987"

emit({"type": "system", "subtype": "init", "session_id": sid})
emit({
    "type": "stream_event",
    "session_id": sid,
    "event": {"type": "message_start", "message": {"id": "m1"}},
})
emit({
    "type": "stream_event",
    "session_id": sid,
    "event": {
        "type": "content_block_delta",
        "delta": {"type": "thinking_delta", "thinking": "Claude thinking..."},
    },
})
emit({
    "type": "stream_event",
    "session_id": sid,
    "event": {
        "type": "content_block_delta",
        "delta": {"type": "text_delta", "text": f"Claude reply(resumed={bool(resume_id)}): "},
    },
})
emit({
    "type": "stream_event",
    "session_id": sid,
    "event": {
        "type": "content_block_delta",
        "delta": {"type": "text_delta", "text": prompt.strip()},
    },
})
# Final assistant envelope should NOT duplicate already-streamed text/thought deltas,
# but SHOULD emit tool_use!
emit({
    "type": "assistant",
    "session_id": sid,
    "message": {
        "content": [
            {"type": "thinking", "thinking": "Claude thinking..."},
            {"type": "text", "text": f"Claude reply(resumed={bool(resume_id)}): {prompt.strip()}"},
            {"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"file_path": "README.md"}},
        ]
    },
})
emit({
    "type": "user",
    "session_id": sid,
    "message": {
        "content": [
            {"type": "tool_result", "tool_use_id": "tu_1", "content": "ok readme"},
        ]
    },
})
emit({
    "type": "result",
    "session_id": sid,
    "is_error": False,
    "total_cost_usd": 0.0025,
    "usage": {"input_tokens": 120, "output_tokens": 45},
    "result": f"flags={' '.join(argv)}",
})
"""

FAKE_CODEX_CLI_CODE = r"""
import json, sys

argv = sys.argv[1:]
prompt = sys.stdin.read()

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

is_resume = "resume" in argv
thread_id = "codex_thread_555"
if is_resume:
    idx = argv.index("resume")
    # Find session id token after resume flags
    for tok in argv[idx + 1:]:
        if not tok.startswith("-") and tok != "-":
            thread_id = tok
            break

emit({"type": "thread.started", "thread_id": thread_id})
emit({"type": "turn.started"})
emit({"type": "item.updated", "item": {"id": "r1", "type": "reasoning", "text": "Step 1."}})
emit({"type": "item.completed", "item": {"id": "r1", "type": "reasoning", "text": "Step 1. Step 2."}})
emit({"type": "item.started", "item": {"id": "c1", "type": "command_execution", "command": "git status"}})
emit({
    "type": "item.completed",
    "item": {"id": "c1", "type": "command_execution", "command": "git status", "exit_code": 0, "aggregated_output": "clean"},
})
emit({"type": "item.updated", "item": {"id": "m1", "type": "agent_message", "text": "Codex: "}})
emit({
    "type": "item.completed",
    "item": {"id": "m1", "type": "agent_message", "text": f"Codex: resumed={is_resume} :: {prompt.strip()}"},
})
emit({"type": "turn.completed", "usage": {"input_tokens": 80, "output_tokens": 30}})
"""


def _write_fake_wrapper(tmp_path: Path, name: str, python_code: str) -> Path:
    script_py = tmp_path / f"{name}_stub.py"
    script_py.write_text(python_code, encoding="utf-8")
    if sys.platform == "win32":
        wrapper = tmp_path / f"{name}.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script_py}" %*\r\n', encoding="utf-8")
    else:
        wrapper = tmp_path / name
        wrapper.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{script_py}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
    return wrapper


# ── Unit Tests: Permission Classification & Windows Shim Unwrapping ───────────


def test_acp_permission_policy_mapping() -> None:
    opts = [
        {"optionId": "allow_once", "kind": "allow_once"},
        {"optionId": "reject_once", "kind": "reject_once"},
    ]
    read_tc = {"kind": "read", "title": "read_file"}
    edit_tc = {"kind": "edit", "title": "write_file"}
    exec_tc = {"kind": "execute", "title": "bash"}
    minimal_dsh_tc = {"toolCallId": "tc_1"}  # minimal dsh-acp metadata

    assert classify_acp_permission(read_tc) == "read"
    assert classify_acp_permission(edit_tc) == "edit"
    assert classify_acp_permission(exec_tc) == "execute"
    assert classify_acp_permission(minimal_dsh_tc) == "execute"

    # read_only: only allows read
    assert choose_acp_permission_option(policy_mode="read_only", tool_call=read_tc, options=opts)["optionId"] == "allow_once"
    assert choose_acp_permission_option(policy_mode="read_only", tool_call=edit_tc, options=opts)["optionId"] == "reject_once"
    assert choose_acp_permission_option(policy_mode="read_only", tool_call=exec_tc, options=opts)["optionId"] == "reject_once"
    assert choose_acp_permission_option(policy_mode="read_only", tool_call=minimal_dsh_tc, options=opts)["optionId"] == "reject_once"

    # edit_files: allows read + edit, rejects execute
    assert choose_acp_permission_option(policy_mode="edit_files", tool_call=edit_tc, options=opts)["optionId"] == "allow_once"
    assert choose_acp_permission_option(policy_mode="edit_files", tool_call=exec_tc, options=opts)["optionId"] == "reject_once"

    # full: allows everything including minimal dsh-acp
    assert choose_acp_permission_option(policy_mode="full", tool_call=exec_tc, options=opts)["optionId"] == "allow_once"
    assert choose_acp_permission_option(policy_mode="full", tool_call=minimal_dsh_tc, options=opts)["optionId"] == "allow_once"


def test_windows_cmd_shim_unwrapping(tmp_path: Path) -> None:
    # 1. Native .exe shim (like claude.cmd)
    exe_target = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    exe_target.parent.mkdir(parents=True)
    exe_target.write_bytes(b"MZ")
    claude_cmd = tmp_path / "claude.cmd"
    claude_cmd.write_text(
        '@ECHO off\r\n"%dp0%\\node_modules\\@anthropic-ai\\claude-code\\bin\\claude.exe" %*\r\n',
        encoding="utf-8",
    )
    assert _unwrap_windows_cmd_shim(claude_cmd) == [str(exe_target.resolve())]

    # 2. Node JS shim (like codex.cmd / dsh.cmd)
    js_target = tmp_path / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    js_target.parent.mkdir(parents=True)
    js_target.write_text("// stub", encoding="utf-8")
    codex_cmd = tmp_path / "codex.cmd"
    codex_cmd.write_text(
        '@ECHO off\r\n"%_prog%"  "%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n',
        encoding="utf-8",
    )
    unwrapped = _unwrap_windows_cmd_shim(codex_cmd)
    assert len(unwrapped) == 2
    assert unwrapped[1] == str(js_target.resolve())


# ── Adapter Integration Tests (Real Subprocesses) ─────────────────────────────


def test_acp_stdio_runtime_deepseek_harness_lifecycle(tmp_path: Path) -> None:
    async def scenario() -> None:
        wrapper = _write_fake_wrapper(tmp_path, "dsh", FAKE_ACP_SERVER_CODE)
        data_dir = tmp_path / "data"
        workspace = tmp_path / "repo"
        workspace.mkdir()
        img_path = tmp_path / "shot.png"
        img_path.write_bytes(b"\x89PNG\r\n\x1a\n12345678")

        cfg = BridgeConfig(
            sdk_tool_policy="read_only",
            deepseek_api_key="sk-ds-test",
            agent_binaries={"deepseek_harness": str(wrapper)},
        )
        spec = AcpAgentSpec(
            agent_id="deepseek_harness",
            name="DeepSeek Harness",
            short_label="DSH",
            default_command="dsh",
            default_args=["--profile", "acp"],
            install_hint="npm i -g @deepseek-ai/dsh",
            requires_env_key="DEEPSEEK_API_KEY",
        )
        rt = AcpStdioRuntime(spec=spec, config=cfg, data_dir=data_dir)
        try:
            events_1: list[tuple[str, dict[str, Any]]] = []
            saved_ext: list[str] = []

            async def emit_1(ev_type: str, data: dict[str, Any]) -> None:
                events_1.append((ev_type, data))

            async def save_ext(ext_id: str) -> None:
                saved_ext.append(ext_id)

            att = AttachmentDiskRecord(
                info=AttachmentInfo(
                    id="att_1",
                    sessionId="s1",
                    filename="shot.png",
                    mimeType="image/png",
                    sizeBytes=16,
                    sha256="abc",
                    createdAtMs=1,
                ),
                disk_path=img_path,
            )

            h1 = await rt.start_turn(
                session_id="s1",
                turn_id="t1",
                workspace_dir=workspace,
                prompt="你好 DeepSeek Harness",
                attachments=[att],
                model=None,
                emit=emit_1,
                on_external_session_id=save_ext,
            )
            await h1.task

            assert saved_ext == ["acp_sess_001"]
            text_1 = "".join(d["delta"] for t, d in events_1 if t == "text.delta")
            thought_1 = "".join(d["delta"] for t, d in events_1 if t == "thought.delta")
            assert "ACP reasoning step." in thought_1
            assert "perm=reject_once" in text_1  # read_only rejected execute!
            assert "key=sk-ds-test" in text_1
            assert "dsh_home=True" in text_1
            assert "imgs=1" in text_1
            assert "你好 DeepSeek Harness" in text_1
            assert any(t == "tool.call" and d["name"] == "run_shell" for t, d in events_1)
            assert any(t == "tool.result" and "perm=reject_once" in d["outputPreview"] for t, d in events_1)
            assert events_1[-1] == ("turn.done", {"status": "completed"})

            # Switch policy to full and verify second turn reuses session and allows execute!
            rt.update_config(cfg.model_copy(update={"sdk_tool_policy": "full"}))
            events_2: list[tuple[str, dict[str, Any]]] = []

            async def emit_2(ev_type: str, data: dict[str, Any]) -> None:
                events_2.append((ev_type, data))

            h2 = await rt.start_turn(
                session_id="s1",
                turn_id="t2",
                workspace_dir=workspace,
                prompt="Run build now",
                attachments=[],
                model=None,
                emit=emit_2,
                external_session_id="acp_sess_001",
            )
            await h2.task
            text_2 = "".join(d["delta"] for t, d in events_2 if t == "text.delta")
            assert "perm=allow_once" in text_2
            assert events_2[-1] == ("turn.done", {"status": "completed"})
        finally:
            await rt.shutdown()

    asyncio.run(scenario())


def test_claude_code_runtime_streaming_and_resume(tmp_path: Path) -> None:
    async def scenario() -> None:
        wrapper = _write_fake_wrapper(tmp_path, "claude", FAKE_CLAUDE_CLI_CODE)
        workspace = tmp_path / "repo"
        workspace.mkdir()
        cfg = BridgeConfig(
            sdk_tool_policy="edit_files",
            agent_binaries={"claude_code": str(wrapper)},
        )
        rt = ClaudeCodeRuntime(cfg)
        try:
            # Verify CLI args map all 3 tiers cleanly
            ro_rt = ClaudeCodeRuntime(cfg.model_copy(update={"sdk_tool_policy": "read_only"}))
            ro_args = ro_rt._build_cli_args(model="sonnet", external_session_id=None, system_instructions="ctx")
            assert "--permission-mode" in ro_args and "plan" in ro_args
            assert "--allowedTools" in ro_args

            ef_args = rt._build_cli_args(model=None, external_session_id="sid_1", system_instructions=None)
            assert "acceptEdits" in ef_args and "--disallowedTools" in ef_args and "--resume" in ef_args

            full_rt = ClaudeCodeRuntime(cfg.model_copy(update={"sdk_tool_policy": "full"}))
            full_args = full_rt._build_cli_args(model=None, external_session_id=None, system_instructions=None)
            assert "bypassPermissions" in full_args

            # Turn 1: fresh session, no duplicate text from final assistant envelope
            events_1: list[tuple[str, dict[str, Any]]] = []
            captured_sid: list[str] = []

            async def emit_1(ev_type: str, data: dict[str, Any]) -> None:
                events_1.append((ev_type, data))

            async def on_sid(s: str) -> None:
                captured_sid.append(s)

            h1 = await rt.start_turn(
                session_id="cs1",
                turn_id="t1",
                workspace_dir=workspace,
                prompt="重构路由",
                attachments=[],
                model=None,
                emit=emit_1,
                on_external_session_id=on_sid,
            )
            await h1.task

            assert captured_sid == ["claude_sess_987"]
            text_1 = "".join(d["delta"] for t, d in events_1 if t == "text.delta")
            thought_1 = "".join(d["delta"] for t, d in events_1 if t == "thought.delta")
            assert text_1 == "Claude reply(resumed=False): 重构路由"
            assert thought_1 == "Claude thinking..."
            assert any(t == "tool.call" and d["name"] == "Read" for t, d in events_1)
            assert any(t == "tool.result" and d["outputPreview"] == "ok readme" for t, d in events_1)
            assert events_1[-1][0] == "turn.done"
            assert events_1[-1][1]["status"] == "completed"
            assert events_1[-1][1]["usage"]["total_cost_usd"] == 0.0025

            # Turn 2: resumed session
            events_2: list[tuple[str, dict[str, Any]]] = []

            async def emit_2(ev_type: str, data: dict[str, Any]) -> None:
                events_2.append((ev_type, data))

            h2 = await rt.start_turn(
                session_id="cs1",
                turn_id="t2",
                workspace_dir=workspace,
                prompt="继续补测试",
                attachments=[],
                model=None,
                emit=emit_2,
                external_session_id="claude_sess_987",
            )
            await h2.task
            text_2 = "".join(d["delta"] for t, d in events_2 if t == "text.delta")
            assert text_2 == "Claude reply(resumed=True): 继续补测试"
        finally:
            await rt.shutdown()

    asyncio.run(scenario())


def test_codex_cli_runtime_streaming_and_resume(tmp_path: Path) -> None:
    async def scenario() -> None:
        wrapper = _write_fake_wrapper(tmp_path, "codex", FAKE_CODEX_CLI_CODE)
        workspace = tmp_path / "repo"
        workspace.mkdir()
        cfg = BridgeConfig(
            sdk_tool_policy="read_only",
            agent_binaries={"codex": str(wrapper)},
        )
        rt = CodexCliRuntime(cfg)
        try:
            events_1: list[tuple[str, dict[str, Any]]] = []
            captured_tid: list[str] = []

            async def emit_1(ev_type: str, data: dict[str, Any]) -> None:
                events_1.append((ev_type, data))

            async def on_tid(tid: str) -> None:
                captured_tid.append(tid)

            h1 = await rt.start_turn(
                session_id="cx1",
                turn_id="t1",
                workspace_dir=workspace,
                prompt="检查仓库状态",
                attachments=[],
                model=None,
                emit=emit_1,
                on_external_session_id=on_tid,
            )
            await h1.task

            assert captured_tid == ["codex_thread_555"]
            thought_1 = "".join(d["delta"] for t, d in events_1 if t == "thought.delta")
            text_1 = "".join(d["delta"] for t, d in events_1 if t == "text.delta")
            # Cumulative deltas deduplicated accurately
            assert thought_1 == "Step 1. Step 2."
            assert text_1 == "Codex: resumed=False :: 检查仓库状态"
            assert any(t == "tool.call" and d["name"] == "command_execution" for t, d in events_1)
            assert any(t == "tool.result" and "[exit=0] clean" in d["outputPreview"] for t, d in events_1)
            assert events_1[-1][1]["status"] == "completed"

            # Turn 2: resume thread
            events_2: list[tuple[str, dict[str, Any]]] = []

            async def emit_2(ev_type: str, data: dict[str, Any]) -> None:
                events_2.append((ev_type, data))

            h2 = await rt.start_turn(
                session_id="cx1",
                turn_id="t2",
                workspace_dir=workspace,
                prompt="再看 diff",
                attachments=[],
                model=None,
                emit=emit_2,
                external_session_id="codex_thread_555",
            )
            await h2.task
            text_2 = "".join(d["delta"] for t, d in events_2 if t == "text.delta")
            assert text_2 == "Codex: resumed=True :: 再看 diff"
        finally:
            await rt.shutdown()

    asyncio.run(scenario())


def test_multi_agent_rest_and_ws_routing(tmp_path: Path) -> None:
    dsh_wrapper = _write_fake_wrapper(tmp_path, "dsh", FAKE_ACP_SERVER_CODE)
    claude_wrapper = _write_fake_wrapper(tmp_path, "claude", FAKE_CLAUDE_CLI_CODE)
    workspace_root = tmp_path / "ws"
    demo_repo = workspace_root / "repo"
    demo_repo.mkdir(parents=True)

    data_dir = tmp_path / "bridge_data"
    cfg_mgr = ConfigManager(data_dir)
    cfg_mgr.save(
        cfg_mgr.config.model_copy(
            update={
                "allowed_roots": [str(workspace_root)],
                "deepseek_api_key": "sk-ds-live",
                "agent_binaries": {
                    "deepseek_harness": str(dsh_wrapper),
                    "claude_code": str(claude_wrapper),
                },
                "custom_acp_agents": [
                    CustomAcpAgentConfig(
                        id="my_acp",
                        name="My Custom ACP",
                        short_label="MYACP",
                        command=str(dsh_wrapper),
                        args=["--profile", "acp"],
                    )
                ],
            }
        )
    )
    store = BridgeStore(cfg_mgr.db_path)
    runtime = MultiAgentRuntime(cfg_mgr.config, cfg_mgr.data_dir)
    app = create_app(
        config_manager=cfg_mgr,
        store=store,
        runtime=runtime,
        tunnel_manager=CloudflaredManager(cfg_mgr.config.port),
        auto_start_tunnel=False,
    )

    with TestClient(app) as client:
        pair = client.post(
            "/api/v1/auth/pair",
            json={"pairingToken": cfg_mgr.config.pairing_token, "deviceName": "Phone", "platform": "android"},
        ).json()
        headers = {"Authorization": f"Bearer {pair['deviceToken']}"}

        # 1. Discover agents (5 built-in + 1 custom ACP)
        ag_res = client.get("/api/v1/agents", headers=headers)
        assert ag_res.status_code == 200
        agents_by_id = {a["id"]: a for a in ag_res.json()}
        assert {"antigravity", "deepseek_harness", "gemini_cli", "claude_code", "codex", "my_acp"} <= set(
            agents_by_id.keys()
        )
        assert agents_by_id["deepseek_harness"]["available"] is True
        assert agents_by_id["deepseek_harness"]["status"] == "ready"
        assert agents_by_id["claude_code"]["available"] is True

        # 2. Update defaultAgentId via /api/v1/settings
        upd = client.post(
            "/api/v1/settings",
            headers=headers,
            json={"defaultAgentId": "deepseek_harness"},
        )
        assert upd.status_code == 200
        assert upd.json()["defaultAgentId"] == "deepseek_harness"

        # 3. Create project & sessions with explicit and invalid agentId
        proj = client.post(
            "/api/v1/projects",
            headers=headers,
            json={"name": "Repo", "path": str(demo_repo)},
        ).json()

        bad = client.post(
            "/api/v1/sessions",
            headers=headers,
            json={"projectId": proj["id"], "agentId": "nonexistent_agent"},
        )
        assert bad.status_code == 400

        # Default session picks up deepseek_harness
        s_dsh = client.post(
            "/api/v1/sessions",
            headers=headers,
            json={"projectId": proj["id"], "title": "DSH Chat"},
        ).json()
        assert s_dsh["agentId"] == "deepseek_harness"

        # Explicit claude_code session
        s_claude = client.post(
            "/api/v1/sessions",
            headers=headers,
            json={"projectId": proj["id"], "title": "Claude Chat", "agentId": "claude_code"},
        ).json()
        assert s_claude["agentId"] == "claude_code"

        # 4. Run WebSocket turn on DeepSeek Harness and verify external_session_id persists!
        with client.websocket_connect("/api/v1/ws") as ws:
            ws.send_json({"type": "auth", "token": pair["deviceToken"]})
            assert ws.receive_json()["type"] == "auth.ok"

            ws.send_json({"type": "turn.send", "sessionId": s_dsh["id"], "text": "Hello DSH"})
            collected_text = ""
            while True:
                ev = ws.receive_json()
                if ev["type"] == "text.delta":
                    collected_text += ev["data"]["delta"]
                elif ev["type"] == "turn.done":
                    assert ev["data"]["status"] == "completed"
                    break
            assert "Hello DSH" in collected_text
            assert store.get_external_session_id(s_dsh["id"]) == "acp_sess_001"

            # 5. Run WebSocket turn on Claude Code in same bridge instance!
            ws.send_json({"type": "turn.send", "sessionId": s_claude["id"], "text": "Hello Claude"})
            claude_text = ""
            while True:
                ev = ws.receive_json()
                if ev["type"] == "text.delta":
                    claude_text += ev["data"]["delta"]
                elif ev["type"] == "turn.done":
                    assert ev["data"]["status"] == "completed"
                    break
            assert "Claude reply(resumed=False): Hello Claude" in claude_text
            assert store.get_external_session_id(s_claude["id"]) == "claude_sess_987"
    store.close()
