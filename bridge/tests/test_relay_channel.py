"""Tests for self-hosted FRP server relay (`frpc`), cloud standby public URL, and `setup-relay` CLI."""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from agy_bridge.api.app import create_app
from agy_bridge.config import BridgeConfig, ConfigManager
from agy_bridge.main import cli
from agy_bridge.runtime import MultiAgentRuntime
from agy_bridge.store import BridgeStore
from agy_bridge.tunnels import CloudflaredManager, FrpRelayManager, render_frpc_toml

FAKE_FRPC_OK = r"""
import sys, time
print("2026-12-04 12:00:00 [I] [service.go] login to server success", flush=True)
print("2026-12-04 12:00:00 [I] [proxy_manager.go] [agy-home] start proxy success", flush=True)
try:
    while True:
        time.sleep(0.2)
except KeyboardInterrupt:
    pass
"""

FAKE_FRPC_AUTH_FAIL = r"""
import sys
print("2026-12-04 12:00:00 [E] [service.go] token in login doesn't match from configuration", flush=True)
sys.exit(1)
"""

FAKE_FRPC_TIMEOUT = r"""
import time
print("2026-12-05 10:04:23 [I] [client/service.go:295] try to connect to server...", flush=True)
print("2026-12-05 10:04:23 [W] [client/service.go:298] connect to server error: session shutdown", flush=True)
try:
    while True:
        time.sleep(0.2)
except KeyboardInterrupt:
    pass
"""


def _write_fake_frpc(tmp_path: Path, name: str, code: str) -> Path:
    py_file = tmp_path / f"{name}.py"
    py_file.write_text(code, encoding="utf-8")
    if sys.platform == "win32":
        wrapper = tmp_path / f"{name}.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_file}" %*\r\n', encoding="utf-8")
    else:
        wrapper = tmp_path / name
        wrapper.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_file}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
    return wrapper


def test_render_frpc_toml_contains_tls_and_reconnect() -> None:
    body = render_frpc_toml(
        server_addr="203.0.113.10",
        server_port=7000,
        auth_token="secret_token_abc",
        local_port=18790,
        remote_port=18790,
        proxy_name="agy-laptop",
        use_tls=True,
    )
    assert 'serverAddr = "203.0.113.10"' in body
    assert "serverPort = 7000" in body
    assert "loginFailExit = false" in body
    assert 'token = "secret_token_abc"' in body
    assert "tls.enable = true" in body
    assert "remotePort = 18790" in body


def test_frp_relay_manager_start_and_stop(tmp_path: Path, monkeypatch) -> None:
    fake_frpc = _write_fake_frpc(tmp_path, "frpc_ok", FAKE_FRPC_OK)
    monkeypatch.setenv("AGY_FRPC_PATH", str(fake_frpc))

    async def scenario() -> None:
        mgr = FrpRelayManager(18790, tmp_path)
        assert mgr.installed is True
        cfg = BridgeConfig(
            relay_enabled=True,
            relay_server_addr="203.0.113.10",
            relay_server_port=7000,
            relay_auth_token="tok_1234567890",
            relay_remote_port=18790,
        )
        st = await mgr.start(cfg, timeout_sec=5.0)
        try:
            assert st.running is True
            assert st.public_url == "http://203.0.113.10:18790"
            ep = mgr.current_endpoint(cfg)
            assert ep is not None
            assert ep.kind == "relay"
            assert ep.baseUrl == "http://203.0.113.10:18790"
            assert (tmp_path / "frpc-runtime.toml").is_file()
        finally:
            await mgr.stop()
        assert mgr.state.running is False

    asyncio.run(scenario())


def test_frp_relay_manager_fast_fails_on_auth_error(tmp_path: Path, monkeypatch) -> None:
    fake_frpc = _write_fake_frpc(tmp_path, "frpc_bad", FAKE_FRPC_AUTH_FAIL)
    monkeypatch.setenv("AGY_FRPC_PATH", str(fake_frpc))

    async def scenario() -> None:
        mgr = FrpRelayManager(18790, tmp_path)
        cfg = BridgeConfig(
            relay_enabled=True,
            relay_server_addr="203.0.113.10",
            relay_auth_token="wrong_token",
        )
        st = await mgr.start(cfg, timeout_sec=5.0)
        assert st.running is False
        assert "exited early" in st.last_error

    asyncio.run(scenario())


def test_frp_relay_manager_reports_real_logs_on_timeout(tmp_path: Path, monkeypatch) -> None:
    fake_frpc = _write_fake_frpc(tmp_path, "frpc_timeout", FAKE_FRPC_TIMEOUT)
    monkeypatch.setenv("AGY_FRPC_PATH", str(fake_frpc))

    async def scenario() -> None:
        mgr = FrpRelayManager(18790, tmp_path)
        cfg = BridgeConfig(
            relay_enabled=True,
            relay_server_addr="203.0.113.10",
            relay_auth_token="tok_timeout",
        )
        st = await mgr.start(cfg, timeout_sec=0.8)
        try:
            assert st.running is False
            assert "session shutdown" in st.last_error
            ep = mgr.current_endpoint(cfg)
            assert ep is not None
            assert ep.available is False
            assert ep.detail is not None and "session shutdown" in ep.detail
        finally:
            await mgr.stop()

    asyncio.run(scenario())


def test_cli_setup_relay_and_channels_standby_endpoint(tmp_path: Path) -> None:
    data_dir = tmp_path / "pc_data"
    rc = cli(
        [
            "--data-dir",
            str(data_dir),
            "setup-relay",
            "--server",
            "203.0.113.20",
            "--server-port",
            "7000",
            "--remote-port",
            "18790",
            "--token",
            "relay_secret_token_999",
        ]
    )
    assert rc == 0

    cfg_mgr = ConfigManager(data_dir)
    assert cfg_mgr.config.relay_enabled is True
    assert cfg_mgr.config.relay_server_addr == "203.0.113.20"
    assert cfg_mgr.config.effective_relay_public_url() == "http://203.0.113.20:18790"
    assert cfg_mgr.config.cloudflared_mode == "off"

    # Cloud standby host exposing public_base_url via /api/v1/channels and QR pairingUri
    standby_dir = tmp_path / "standby_data"
    standby_cfg = ConfigManager(standby_dir)
    standby_cfg.save(
        standby_cfg.config.model_copy(
            update={
                "host_name": "Cloud-Standby",
                "host_role": "standby",
                "lan_enabled": False,
                "tailscale_enabled": False,
                "public_base_url": "http://203.0.113.20:18791",
            }
        )
    )
    store = BridgeStore(standby_cfg.db_path)
    app = create_app(
        config_manager=standby_cfg,
        store=store,
        runtime=MultiAgentRuntime(standby_cfg.config, standby_cfg.data_dir),
        tunnel_manager=CloudflaredManager(18791),
        auto_start_tunnel=False,
    )
    with TestClient(app) as client:
        pair = client.post(
            "/api/v1/auth/pair",
            json={
                "pairingToken": standby_cfg.config.pairing_token,
                "deviceName": "Phone",
                "platform": "android",
            },
        ).json()
        headers = {"Authorization": f"Bearer {pair['deviceToken']}"}
        ch = client.get("/api/v1/channels", headers=headers)
        assert ch.status_code == 200
        body = ch.json()
        assert body["hostRole"] == "standby"
        assert any(
            ep["kind"] == "relay" and ep["baseUrl"] == "http://203.0.113.20:18791"
            for ep in body["endpoints"]
        )
        # Verify pairingUri encodes the fixed relay endpoint
        qs = parse_qs(urlparse(body["pairingUri"]).query)
        raw_eps = qs["eps"][0]
        raw_eps += "=" * ((4 - len(raw_eps) % 4) % 4)
        decoded_eps = json.loads(base64.urlsafe_b64decode(raw_eps).decode("utf-8"))
        assert decoded_eps == [
            {"k": "relay", "u": "http://203.0.113.20:18791", "l": "Cloud Standby (Fixed)"}
        ]
    store.close()
