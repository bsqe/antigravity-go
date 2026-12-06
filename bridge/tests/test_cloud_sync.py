"""Tests for read-only incremental desktop conversation sync (Home PC -> Cloud Standby)."""

from __future__ import annotations

import asyncio
import gzip
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from agy_bridge.api.app import create_app
from agy_bridge.api.routes_sync import MAX_ARTIFACT_BYTES, MAX_TRANSCRIPT_BYTES
from agy_bridge.cloud_sync_worker import CloudSyncWorker, collect_incremental_snapshot
from agy_bridge.config import ConfigManager
from agy_bridge.main import cli
from agy_bridge.runtime import MultiAgentRuntime
from agy_bridge.store import BridgeStore
from agy_bridge.tunnels import CloudflaredManager


def _make_standby_app(tmp_path: Path, *, sync_secret: str = "sync_secret_token_test_123456") -> dict[str, Any]:
    standby_dir = tmp_path / "standby_data"
    ws_root = tmp_path / "standby_ws"
    ws_root.mkdir(parents=True, exist_ok=True)
    demo_repo = ws_root / "cloud_repo"
    demo_repo.mkdir(exist_ok=True)

    cfg_mgr = ConfigManager(standby_dir)
    cfg_mgr.save(
        cfg_mgr.config.model_copy(
            update={
                "host_name": "Cloud-Standby",
                "host_role": "standby",
                "default_agent_id": "deepseek_harness",
                "allowed_roots": [str(ws_root)],
                "lan_enabled": False,
                "tailscale_enabled": False,
                "cloudflared_mode": "off",
                "public_base_url": "http://203.0.113.50:18791",
                "sync_secret": sync_secret,
            }
        )
    )
    store = BridgeStore(cfg_mgr.db_path)
    app = create_app(
        config_manager=cfg_mgr,
        store=store,
        runtime=MultiAgentRuntime(cfg_mgr.config, cfg_mgr.data_dir),
        tunnel_manager=CloudflaredManager(18791),
        auto_start_tunnel=False,
    )
    return {
        "app": app,
        "cfg_mgr": cfg_mgr,
        "store": store,
        "sync_secret": sync_secret,
        "demo_repo": demo_repo,
    }


def _pair_headers(client: TestClient, cfg_mgr: ConfigManager) -> dict[str, str]:
    pair = client.post(
        "/api/v1/auth/pair",
        json={
            "pairingToken": cfg_mgr.config.pairing_token,
            "deviceName": "Pixel Phone",
            "platform": "android",
        },
    )
    assert pair.status_code == 200
    return {"Authorization": f"Bearer {pair.json()['deviceToken']}"}


def _write_local_conversation(
    brain_root: Path,
    conv_id: str,
    entries: list[dict[str, Any]],
    *,
    artifacts: dict[str, str] | None = None,
) -> Path:
    conv_dir = brain_root / conv_id
    logs_dir = conv_dir / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "transcript.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n",
        encoding="utf-8",
    )
    if artifacts:
        for name, body in artifacts.items():
            (conv_dir / name).write_text(body, encoding="utf-8")
    return conv_dir


def test_sync_endpoints_require_valid_sync_token_and_enforce_security_guards(tmp_path: Path) -> None:
    env = _make_standby_app(tmp_path)
    sync_secret = env["sync_secret"]

    with TestClient(env["app"]) as client:
        # Missing or invalid X-Agy-Sync-Token -> 401
        assert client.get("/api/v1/sync/manifest").status_code == 401
        assert client.get("/api/v1/sync/manifest", headers={"X-Agy-Sync-Token": "wrong"}).status_code == 401
        assert (
            client.post(
                "/api/v1/sync/desktop-snapshot",
                json={"sourceHost": "HomePC", "conversations": []},
            ).status_code
            == 401
        )

        sync_headers = {"X-Agy-Sync-Token": sync_secret}

        # Valid token returns empty manifest initially
        r = client.get("/api/v1/sync/manifest", headers=sync_headers)
        assert r.status_code == 200
        assert r.json() == {"conversations": {}, "mirroredConversations": 0}

        # Reject invalid gzip body
        bad_gz = client.post(
            "/api/v1/sync/desktop-snapshot",
            headers={**sync_headers, "Content-Encoding": "gzip", "Content-Type": "application/json"},
            content=b"not-valid-gzip",
        )
        assert bad_gz.status_code == 400

        # Reject path traversal conversationId
        bad_cid = client.post(
            "/api/v1/sync/desktop-snapshot",
            headers=sync_headers,
            json={
                "sourceHost": "HomePC",
                "conversations": [
                    {
                        "conversationId": "../escape",
                        "transcriptJsonl": "{}\n",
                    }
                ],
            },
        )
        assert bad_cid.status_code == 400

        # Reject non-.md artifacts (secrets / env / binary)
        bad_art = client.post(
            "/api/v1/sync/desktop-snapshot",
            headers=sync_headers,
            json={
                "sourceHost": "HomePC",
                "conversations": [
                    {
                        "conversationId": "conv-1111-2222-3333-444444444444",
                        "artifacts": [{"name": "secrets.json", "sha256": "0" * 64, "content": '{"token":"nope"}'}],
                    }
                ],
            },
        )
        assert bad_art.status_code == 400

        # Reject oversized artifact (> MAX_ARTIFACT_BYTES)
        huge_art = client.post(
            "/api/v1/sync/desktop-snapshot",
            headers=sync_headers,
            json={
                "sourceHost": "HomePC",
                "conversations": [
                    {
                        "conversationId": "conv-1111-2222-3333-444444444444",
                        "artifacts": [{"name": "huge.md", "sha256": "0" * 64, "content": "x" * (MAX_ARTIFACT_BYTES + 16)}],
                    }
                ],
            },
        )
        assert huge_art.status_code == 413

        # Reject oversized transcript (> MAX_TRANSCRIPT_BYTES)
        huge_t = client.post(
            "/api/v1/sync/desktop-snapshot",
            headers=sync_headers,
            json={
                "sourceHost": "HomePC",
                "conversations": [
                    {
                        "conversationId": "conv-1111-2222-3333-444444444444",
                        "transcriptJsonl": "a" * (MAX_TRANSCRIPT_BYTES + 16),
                    }
                ],
            },
        )
        assert huge_t.status_code == 413
    env["store"].close()


def test_incremental_desktop_sync_end_to_end_and_no_cross_engine_handoff(tmp_path: Path) -> None:
    env = _make_standby_app(tmp_path)
    cfg_mgr: ConfigManager = env["cfg_mgr"]
    sync_secret: str = env["sync_secret"]
    sync_headers = {"X-Agy-Sync-Token": sync_secret}

    # Prepare mock local PC desktop brain with transcripts, .md artifact, AND excluded sensitive/binary files
    local_brain = tmp_path / "pc_brain"
    conv_id = "pc-aaaa-bbbb-cccc-1234567890ab"
    entries = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "created_at": "2026-12-05T02:00:00Z",
            "content": "<USER_REQUEST>\n梳理 Antigravity 云端同步架构\n</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T02:00:04Z",
            "content": "已完成增量同步架构梳理，见 implementation_plan.md。",
        },
    ]
    conv_dir = _write_local_conversation(
        local_brain,
        conv_id,
        entries,
        artifacts={"implementation_plan.md": "# Cloud Sync Plan\n\nVersion 1.\n"},
    )
    # Drop files that MUST NEVER be collected or uploaded
    (conv_dir / "secrets.json").write_text('{"api_key": "DO_NOT_UPLOAD"}', encoding="utf-8")
    (conv_dir / ".env").write_text("GEMINI_API_KEY=DO_NOT_UPLOAD\n", encoding="utf-8")
    (conv_dir / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\nFAKE")
    nested = conv_dir / "scratch"
    nested.mkdir()
    (nested / "nested.md").write_text("should not be synced", encoding="utf-8")

    # 1. Collect initial delta
    delta1, manifest1 = collect_incremental_snapshot(local_brain, source_host="HomePC", max_conversations=20)
    assert len(delta1.conversations) == 1
    c1 = delta1.conversations[0]
    assert c1.conversationId == conv_id
    assert c1.transcriptJsonl is not None
    assert [a.name for a in c1.artifacts] == ["implementation_plan.md"]

    with TestClient(env["app"]) as client:
        dev_headers = _pair_headers(client, cfg_mgr)

        # 2. Push gzipped snapshot to Standby
        gz_payload = gzip.compress(delta1.model_dump_json().encode("utf-8"))
        push1 = client.post(
            "/api/v1/sync/desktop-snapshot",
            headers={**sync_headers, "Content-Encoding": "gzip", "Content-Type": "application/json"},
            content=gz_payload,
        )
        assert push1.status_code == 200
        body1 = push1.json()
        assert body1["ok"] is True
        assert body1["updatedConversations"] == 1
        assert body1["updatedFiles"] == 2
        assert body1["skippedFiles"] == 0
        assert body1["mirroredConversations"] == 1

        # Verify excluded files were NEVER written to standby mirror dir
        mirror_conv_dir = cfg_mgr.data_dir / "synced_desktop_brain" / conv_id
        assert (mirror_conv_dir / ".system_generated" / "logs" / "transcript.jsonl").is_file()
        assert (mirror_conv_dir / "implementation_plan.md").is_file()
        assert not (mirror_conv_dir / "secrets.json").exists()
        assert not (mirror_conv_dir / ".env").exists()
        assert not (mirror_conv_dir / "photo.png").exists()
        assert not (mirror_conv_dir / "scratch").exists()

        # 3. Verify Standby desktop endpoints immediately expose mirrored conversations
        settings_res = client.get("/api/v1/settings", headers=dev_headers)
        assert settings_res.status_code == 200
        assert settings_res.json()["desktopSyncAvailable"] is True
        assert settings_res.json()["desktopBrainDir"].endswith("synced_desktop_brain")

        list_res = client.get("/api/v1/desktop/conversations", headers=dev_headers)
        assert list_res.status_code == 200
        convs = list_res.json()
        assert len(convs) == 1
        assert convs[0]["id"] == conv_id
        assert "梳理 Antigravity 云端同步架构" in convs[0]["title"]
        assert "implementation_plan.md" in [a["name"] for a in convs[0]["artifacts"]]

        detail_res = client.get(f"/api/v1/desktop/conversations/{conv_id}", headers=dev_headers)
        assert detail_res.status_code == 200
        detail = detail_res.json()
        assert len(detail["messages"]) == 2
        assert "已完成增量同步架构梳理" in detail["messages"][1]["content"]

        # 4. Verify /api/v1/sync/status reports standby mirror metadata
        status_res = client.get("/api/v1/sync/status", headers=dev_headers)
        assert status_res.status_code == 200
        st_body = status_res.json()
        assert st_body["role"] == "standby"
        assert st_body["mirroredConversations"] == 1
        assert st_body["sourceHost"] == "HomePC"
        assert st_body["lastSyncedAtMs"] > 0

        # 5. Idempotency: remote manifest matches local state -> 0 delta conversations
        remote_manifest = client.get("/api/v1/sync/manifest", headers=sync_headers).json()["conversations"]
        assert remote_manifest == manifest1
        delta2, _ = collect_incremental_snapshot(
            local_brain,
            source_host="HomePC",
            known_manifest=remote_manifest,
        )
        assert delta2.conversations == []

        # 6. Edit ONLY artifact -> delta contains ONLY the changed .md (transcriptJsonl is None)
        (conv_dir / "implementation_plan.md").write_text("# Cloud Sync Plan\n\nVersion 2!\n", encoding="utf-8")
        delta3, manifest3 = collect_incremental_snapshot(
            local_brain,
            source_host="HomePC",
            known_manifest=remote_manifest,
        )
        assert len(delta3.conversations) == 1
        assert delta3.conversations[0].transcriptJsonl is None
        assert [a.name for a in delta3.conversations[0].artifacts] == ["implementation_plan.md"]
        push3 = client.post(
            "/api/v1/sync/desktop-snapshot",
            headers=sync_headers,
            json=delta3.model_dump(),
        )
        assert push3.status_code == 200
        assert push3.json()["updatedFiles"] == 1

        # 7. Append a new turn to transcript -> delta sends ONLY transcript (artifacts == [])
        entries.append(
            {
                "step_index": 2,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-05T02:05:00Z",
                "content": "<USER_REQUEST>\n补充测试验证\n</USER_REQUEST>",
            }
        )
        _write_local_conversation(local_brain, conv_id, entries)
        delta4, _ = collect_incremental_snapshot(
            local_brain,
            source_host="HomePC",
            known_manifest=manifest3,
        )
        assert len(delta4.conversations) == 1
        assert delta4.conversations[0].transcriptJsonl is not None
        assert delta4.conversations[0].artifacts == []
        push4 = client.post(
            "/api/v1/sync/desktop-snapshot",
            headers=sync_headers,
            json=delta4.model_dump(),
        )
        assert push4.status_code == 200
        assert push4.json()["updatedFiles"] == 1

        detail_after = client.get(f"/api/v1/desktop/conversations/{conv_id}", headers=dev_headers).json()
        assert len(detail_after["messages"]) == 3
        assert "补充测试验证" in detail_after["messages"][2]["content"]

        # 8. Confirm NO cross-engine handoff override: standby default_agent_id is "deepseek_harness",
        #    but continue_desktop_conversation keeps default session agentId ("antigravity").
        proj_res = client.post(
            "/api/v1/projects",
            headers=dev_headers,
            json={"name": "CloudRepo", "path": str(env["demo_repo"])},
        )
        assert proj_res.status_code == 201
        cont_res = client.post(
            f"/api/v1/desktop/conversations/{conv_id}/continue",
            headers=dev_headers,
            json={"projectId": proj_res.json()["id"]},
        )
        assert cont_res.status_code == 201
        assert cont_res.json()["session"]["agentId"] == "antigravity"
    env["store"].close()


def test_cloud_sync_worker_sync_once_and_cli_setup_cloud_sync(tmp_path: Path, monkeypatch) -> None:
    # CLI roundtrip: setup-cloud-sync & --disable
    pc_data = tmp_path / "pc_data"
    rc = cli(
        [
            "--data-dir",
            str(pc_data),
            "setup-cloud-sync",
            "--url",
            "http://203.0.113.50:18791/",
            "--sync-token",
            "my_sync_secret_999",
            "--interval",
            "30",
            "--max-conversations",
            "25",
        ]
    )
    assert rc == 0
    pc_cfg_mgr = ConfigManager(pc_data)
    assert pc_cfg_mgr.config.cloud_sync_enabled is True
    assert pc_cfg_mgr.config.cloud_sync_target_url == "http://203.0.113.50:18791"
    assert pc_cfg_mgr.config.cloud_sync_token == "my_sync_secret_999"
    assert pc_cfg_mgr.config.cloud_sync_interval_sec == 30
    assert pc_cfg_mgr.config.cloud_sync_max_conversations == 25

    # Wire CloudSyncWorker.sync_once() to push into a real Standby TestClient via monkeypatched transport
    env = _make_standby_app(tmp_path, sync_secret="my_sync_secret_999")
    local_brain = tmp_path / "worker_brain"
    conv_id = "worker-conv-1111-2222-333333333333"
    _write_local_conversation(
        local_brain,
        conv_id,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-05T03:00:00Z",
                "content": "<USER_REQUEST>\n后台同步 Worker 冒烟测试\n</USER_REQUEST>",
            }
        ],
    )
    pc_cfg_mgr.save(pc_cfg_mgr.config.model_copy(update={"desktop_brain_dir": str(local_brain)}))

    with TestClient(env["app"]) as standby_client:
        import agy_bridge.cloud_sync_worker as worker_mod

        def fake_fetch(target_url: str, sync_token: str, timeout_sec: float = 10.0) -> dict[str, dict[str, Any]]:
            r = standby_client.get("/api/v1/sync/manifest", headers={"X-Agy-Sync-Token": sync_token})
            assert r.status_code == 200
            return r.json()["conversations"]

        def fake_push(
            target_url: str,
            sync_token: str,
            payload: Any,
            timeout_sec: float = 20.0,
        ) -> dict[str, Any]:
            gz = gzip.compress(payload.model_dump_json().encode("utf-8"))
            r = standby_client.post(
                "/api/v1/sync/desktop-snapshot",
                headers={
                    "X-Agy-Sync-Token": sync_token,
                    "Content-Encoding": "gzip",
                    "Content-Type": "application/json",
                },
                content=gz,
            )
            assert r.status_code == 200
            return r.json()

        monkeypatch.setattr(worker_mod, "_http_fetch_manifest", fake_fetch)
        monkeypatch.setattr(worker_mod, "_http_push_snapshot", fake_push)

        worker = CloudSyncWorker(pc_cfg_mgr)
        res1 = asyncio.run(worker.sync_once())
        assert res1 is not None
        assert res1["updatedConversations"] == 1
        assert worker.last_push_at_ms > 0
        assert worker.last_error == ""

        # Second sync_once with no changes pushes nothing
        res2 = asyncio.run(worker.sync_once())
        assert res2 == {"ok": True, "updatedConversations": 0, "updatedFiles": 0}

    env["store"].close()

    # Disable via CLI
    rc_off = cli(["--data-dir", str(pc_data), "setup-cloud-sync", "--disable"])
    assert rc_off == 0
    assert ConfigManager(pc_data).config.cloud_sync_enabled is False
