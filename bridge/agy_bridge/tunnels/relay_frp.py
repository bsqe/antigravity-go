"""Self-hosted FRP reverse-tunnel client (`frpc`) manager for fixed-IP/domain server relay."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from ..config import BridgeConfig
from ..protocol import ChannelEndpoint

PROXY_READY_RE = re.compile(r"start proxy success", re.IGNORECASE)
AUTH_FAIL_RE = re.compile(r"(token in login doesn't match|login to server failed|invalid token)", re.IGNORECASE)

FRPC_CANDIDATES = (
    "frpc",
    r"C:\Program Files\frp\frpc.exe",
    r"C:\frp\frpc.exe",
    "/opt/homebrew/bin/frpc",
    "/usr/local/bin/frpc",
    "/usr/bin/frpc",
)


def find_bundled_frpc() -> str | None:
    """Locate `frpc` bundled inside PyInstaller `_MEIPASS` or `bridge/vendor/bin`."""
    env_override = os.environ.get("AGY_FRPC_PATH", "").strip()
    if env_override:
        p = Path(env_override).expanduser()
        if p.is_file():
            return str(p.resolve())

    binary_name = "frpc.exe" if sys.platform == "win32" else "frpc"
    search_paths: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        search_paths.append(Path(meipass) / "agy_bridge" / "bin" / binary_name)
        search_paths.append(Path(meipass) / binary_name)
    if getattr(sys, "frozen", False):
        search_paths.append(Path(sys.executable).resolve().parent / binary_name)
    search_paths.append(Path(__file__).resolve().parents[2] / "vendor" / "bin" / binary_name)

    for candidate in search_paths:
        if candidate.is_file():
            return str(candidate.resolve())
    return None


def find_frpc_binary() -> str | None:
    bundled = find_bundled_frpc()
    if bundled:
        return bundled
    for candidate in FRPC_CANDIDATES:
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
        p = Path(candidate)
        if p.is_file():
            return str(p)
    return None


def _toml_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def render_frpc_toml(
    *,
    server_addr: str,
    server_port: int,
    auth_token: str,
    local_port: int,
    remote_port: int,
    proxy_name: str = "agy-bridge-home",
    use_tls: bool = True,
) -> str:
    """Render an FRP v0.52+ TOML client configuration with auto-reconnect enabled."""
    tls_val = "true" if use_tls else "false"
    return (
        f'serverAddr = "{_toml_escape(server_addr)}"\n'
        f"serverPort = {int(server_port)}\n"
        "loginFailExit = false\n\n"
        "[auth]\n"
        'method = "token"\n'
        f'token = "{_toml_escape(auth_token)}"\n\n'
        "[transport]\n"
        f"tls.enable = {tls_val}\n"
        "heartbeatInterval = 15\n"
        "heartbeatTimeout = 45\n\n"
        "[[proxies]]\n"
        f'name = "{_toml_escape(proxy_name)}"\n'
        'type = "tcp"\n'
        'localIP = "127.0.0.1"\n'
        f"localPort = {int(local_port)}\n"
        f"remotePort = {int(remote_port)}\n"
    )


@dataclass(slots=True)
class RelayState:
    enabled: bool = False
    running: bool = False
    public_url: str = ""
    last_error: str = ""


class FrpRelayManager:
    """Supervises an optional `frpc` reverse tunnel pointing at the user's cloud server."""

    def __init__(self, local_port: int, data_dir: Path) -> None:
        self.local_port = local_port
        self.data_dir = data_dir
        self.state = RelayState()
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._proxy_ready = asyncio.Event()
        self._recent_logs: deque[str] = deque(maxlen=15)

    @property
    def bundled_available(self) -> bool:
        return find_bundled_frpc() is not None

    @property
    def installed(self) -> bool:
        return find_frpc_binary() is not None

    def current_endpoint(self, config: BridgeConfig | None = None) -> ChannelEndpoint | None:
        if self.state.running and self.state.public_url:
            return ChannelEndpoint(
                kind="relay",
                label="Server Relay (Fixed)",
                baseUrl=self.state.public_url.rstrip("/"),
                available=True,
            )
        if config is not None and config.relay_enabled:
            url = config.effective_relay_public_url()
            if url:
                return ChannelEndpoint(
                    kind="relay",
                    label="Server Relay (Fixed)",
                    baseUrl=url.rstrip("/"),
                    available=self.state.running,
                    detail=self.state.last_error or None,
                )
        return None

    async def start(self, config: BridgeConfig, *, timeout_sec: float = 18.0) -> RelayState:
        await self.stop()

        if not config.relay_enabled:
            self.state = RelayState(enabled=False, running=False)
            return self.state

        server_addr = config.relay_server_addr.strip()
        auth_token = config.relay_auth_token.strip()
        public_url = config.effective_relay_public_url()
        if not server_addr or not auth_token or not public_url:
            self.state = RelayState(
                enabled=True,
                running=False,
                public_url=public_url,
                last_error="Relay config incomplete (requires server address and auth token).",
            )
            return self.state

        binary = find_frpc_binary()
        if not binary:
            self.state = RelayState(
                enabled=True,
                running=False,
                public_url=public_url,
                last_error="frpc binary is not installed or bundled.",
            )
            return self.state

        safe_host = re.sub(r"[^A-Za-z0-9_-]+", "-", config.host_name).strip("-") or "home"
        toml_body = render_frpc_toml(
            server_addr=server_addr,
            server_port=config.relay_server_port,
            auth_token=auth_token,
            local_port=self.local_port,
            remote_port=config.relay_remote_port,
            proxy_name=f"agy-{safe_host[:24]}-{self.local_port}",
            use_tls=config.relay_use_tls,
        )
        cfg_path = self.data_dir / "frpc-runtime.toml"
        cfg_path.write_text(toml_body, encoding="utf-8")
        try:
            os.chmod(cfg_path, 0o600)
        except OSError:
            pass

        self._proxy_ready = asyncio.Event()
        self._recent_logs.clear()
        self.state = RelayState(enabled=True, running=False, public_url=public_url)

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        self._proc = await asyncio.create_subprocess_exec(
            binary,
            "-c",
            str(cfg_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=creationflags,
        )
        self._reader_task = asyncio.create_task(self._consume_output(), name="frpc-reader")

        wait_ready = asyncio.create_task(self._proxy_ready.wait())
        wait_exit = asyncio.create_task(self._proc.wait())
        try:
            done, pending = await asyncio.wait(
                {wait_ready, wait_exit},
                timeout=timeout_sec,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

            if self._proxy_ready.is_set() and self._proc.returncode is None:
                self.state.running = True
                self.state.last_error = ""
            elif self._proc.returncode is not None:
                tail = " | ".join(list(self._recent_logs)[-3:])
                self.state.running = False
                self.state.last_error = (
                    f"frpc exited early (code {self._proc.returncode}): {tail}"
                    if tail
                    else f"frpc exited early with code {self._proc.returncode}"
                )
            else:
                # Timed out before `start proxy success`: keep frpc retrying in background,
                # but report running=False and surface the real frpc log lines cleanly.
                tail = " | ".join(list(self._recent_logs)[-3:])
                self.state.running = False
                self.state.last_error = (
                    f"frpc 连接超时（仍在后台自动重试）: {tail}"
                    if tail
                    else (
                        self.state.last_error
                        or "frpc 连接超时（未收到 start proxy success，仍在后台自动重试）"
                    )
                )
        except Exception as exc:
            self.state.running = False
            self.state.last_error = str(exc)

        return self.state

    async def _consume_output(self) -> None:
        assert self._proc is not None
        stream = self._proc.stdout
        if stream is None:
            return
        try:
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                self._recent_logs.append(line)
                if PROXY_READY_RE.search(line):
                    self.state.running = True
                    self.state.last_error = ""
                    self._proxy_ready.set()
                elif AUTH_FAIL_RE.search(line):
                    self.state.last_error = line
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            if self._proc is not None and self._proc.returncode is not None:
                self.state.running = False

    async def stop(self) -> None:
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
        self._reader_task = None

        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=2.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        self._proc = None
        self.state.running = False
