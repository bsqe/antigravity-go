"""Command-line and double-click launcher entry point for Antigravity-Go Bridge."""

from __future__ import annotations

import argparse
import logging
import multiprocessing
import os
import sys
from pathlib import Path

import uvicorn

from . import __version__
from .api.app import create_app
from .api.routes_channels import collect_channel_status
from .config import ConfigManager, validate_workspace_path
from .runtime import MultiAgentRuntime
from .store import BridgeStore
from .tunnels import CloudflaredManager, FrpRelayManager, render_ascii_qr


def _ensure_stdio() -> None:
    """Guard against None stdio handles and GBK encoding errors on Windows."""
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "a", encoding="utf-8", buffering=1)
    elif hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "a", encoding="utf-8", buffering=1)
    elif hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _print_pairing_banner(
    cfg_mgr: ConfigManager,
    cf_mgr: CloudflaredManager,
    relay_mgr: FrpRelayManager | None = None,
) -> None:
    status = collect_channel_status(cfg_mgr, cf_mgr, relay_mgr)
    print(f"\n=== Antigravity-Go Bridge v{__version__} ===")
    print(f"Host Name   : {status.hostName} (role={status.hostRole})")
    print(f"Listen Port : {status.port}")
    print(f"Auth Mode   : {cfg_mgr.config.auth_mode}")
    print(f"Tool Policy : {cfg_mgr.config.effective_tool_policy()}")
    print(f"API Key Set : {'Yes' if cfg_mgr.config.effective_api_key() else 'No'}")
    print(f"Data Dir    : {cfg_mgr.data_dir}")
    if cfg_mgr.config.cloud_sync_enabled and cfg_mgr.config.cloud_sync_target_url:
        print(
            f"Cloud Sync  : ON -> {cfg_mgr.config.cloud_sync_target_url} "
            f"(every {cfg_mgr.config.cloud_sync_interval_sec}s)"
        )
    print("Endpoints   :")
    if status.endpoints:
        for ep in status.endpoints:
            print(f"  - [{ep.kind}] {ep.baseUrl} ({ep.label})")
    else:
        print(f"  - [loopback] http://127.0.0.1:{status.port}")
    print("\nScan this QR code in the Antigravity-Go mobile app:")
    print(render_ascii_qr(status.pairingUri))
    print(f"Pairing URI : {status.pairingUri}\n")


def _interactive_first_run_setup(cfg_mgr: ConfigManager) -> None:
    """Friendly one-click setup when double-clicking AntigravityGoBridge.exe."""
    if not (sys.stdin is not None and sys.stdin.isatty()):
        return

    cfg = cfg_mgr.config
    if cfg.auth_mode == "api_key" and not cfg.effective_api_key():
        print("\n[首次启动引导] 未检测到 Gemini / Vertex Express API Key。")
        try:
            entered = input("请输入 API Key (AIza... 或 AQ....，直接回车可稍后配置): ").strip()
        except EOFError:
            entered = ""
        if entered:
            cfg = cfg_mgr.save(
                cfg.model_copy(update={"gemini_api_key": entered, "auth_mode": "api_key"})
            )
            print(f"已保存 API Key 到 {cfg_mgr.config_path} (模式: api_key)。\n")

    store = BridgeStore(cfg_mgr.db_path)
    try:
        existing_projects = store.list_projects()
        if not existing_projects:
            print("[首次启动引导] 尚未登记项目工作区目录。")
            try:
                raw_dir = input("请输入要给手机访问的本地项目路径 (直接回车跳过): ").strip().strip('"')
            except EOFError:
                raw_dir = ""
            if raw_dir:
                candidate = Path(raw_dir).expanduser().resolve()
                if candidate.is_dir():
                    roots = list(cfg.allowed_roots)
                    if str(candidate) not in roots:
                        roots.append(str(candidate))
                        cfg = cfg_mgr.save(cfg.model_copy(update={"allowed_roots": roots}))
                    validated = validate_workspace_path(str(candidate), cfg)
                    proj = store.create_project(name=validated.name, path=str(validated))
                    print(f"已登记项目: {proj.name} -> {proj.path}\n")
                else:
                    print(f"目录不存在，已跳过: {raw_dir}\n")
    finally:
        store.close()


def cmd_start(args: argparse.Namespace) -> int:
    cfg_mgr = ConfigManager(args.data_dir)
    if getattr(args, "interactive_setup", False):
        _interactive_first_run_setup(cfg_mgr)

    cfg = cfg_mgr.config
    updates: dict[str, object] = {}

    if args.port is not None:
        updates["port"] = args.port
    if args.local_only:
        updates["bind_host"] = "127.0.0.1"
    elif args.host is not None:
        updates["bind_host"] = args.host
    if getattr(args, "host_name", None):
        updates["host_name"] = args.host_name.strip()
    if getattr(args, "host_role", None):
        updates["host_role"] = args.host_role
    if getattr(args, "public_url", None) is not None:
        updates["public_base_url"] = args.public_url.strip().rstrip("/")
    if getattr(args, "disable_lan", False):
        updates["lan_enabled"] = False
    if args.auth_mode is not None:
        updates["auth_mode"] = args.auth_mode
    if args.cloudflared is not None:
        updates["cloudflared_mode"] = args.cloudflared
    if args.tool_policy is not None:
        updates["sdk_tool_policy"] = args.tool_policy
        updates["sdk_allow_write_tools"] = args.tool_policy == "full"
    elif args.allow_write_tools:
        updates["sdk_tool_policy"] = "full"
        updates["sdk_allow_write_tools"] = True

    if updates:
        cfg = cfg_mgr.save(cfg.model_copy(update=updates))

    cf_mgr = CloudflaredManager(cfg.port)
    relay_mgr = FrpRelayManager(cfg.port, cfg_mgr.data_dir)
    is_double_click = bool(getattr(args, "double_click_mode", False))
    # If self-hosted server relay is configured, prefer it over random Cloudflare Quick Tunnel
    auto_quick = (
        is_double_click
        and not cfg.relay_enabled
        and cf_mgr.installed
        and cfg.cloudflared_mode == "off"
        and not args.local_only
    )
    expect_cf = (
        (auto_quick or cfg.cloudflared_mode in ("quick", "named"))
        and cf_mgr.installed
        and not args.local_only
    )
    expect_relay = cfg.relay_enabled and not args.local_only

    on_tunnel_ready = None
    if not args.managed:
        if expect_relay or expect_cf:
            if expect_relay:
                print(
                    f"\n[Server Relay] 正在连接自有云服务器固定中转 ({cfg.relay_server_addr}:{cfg.relay_server_port})...",
                    flush=True,
                )
            if expect_cf:
                print(
                    "\n[Cloudflare] 正在启动内置公网加密隧道（免注册，支持 5G 远距离连接），请稍候 2-5 秒...",
                    flush=True,
                )

            def _after_tunnel_ready() -> None:
                if expect_relay:
                    if relay_mgr.state.running and relay_mgr.state.public_url:
                        print(f"[Server Relay] 固定中转已就绪: {relay_mgr.state.public_url}", flush=True)
                    else:
                        detail = relay_mgr.state.last_error or "连接失败"
                        print(f"[WARN] 自有服务器中转未就绪（{detail}）", flush=True)
                if expect_cf:
                    if cf_mgr.state.running and cf_mgr.state.public_url:
                        print(f"[Cloudflare] 公网隧道已就绪: {cf_mgr.state.public_url}", flush=True)
                    else:
                        detail = cf_mgr.state.last_error or "网络不可达"
                        print(f"[WARN] Cloudflare 隧道未就绪（{detail}），已自动回退为局域网模式。", flush=True)
                _print_pairing_banner(cfg_mgr, cf_mgr, relay_mgr)

            on_tunnel_ready = _after_tunnel_ready
        else:
            _print_pairing_banner(cfg_mgr, cf_mgr, relay_mgr)

    logging.basicConfig(
        level=logging.WARNING if args.managed else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    app = create_app(
        config_manager=cfg_mgr,
        tunnel_manager=cf_mgr,
        relay_manager=relay_mgr,
        auto_start_tunnel=not args.local_only,
        force_quick_tunnel=auto_quick,
        on_tunnel_ready=on_tunnel_ready,
    )
    uvicorn.run(
        app,
        host=cfg.bind_host,
        port=cfg.port,
        use_colors=False,
        log_config=None,
    )
    return 0


def cmd_pair(args: argparse.Namespace) -> int:
    cfg_mgr = ConfigManager(args.data_dir)
    cf_mgr = CloudflaredManager(cfg_mgr.config.port)
    relay_mgr = FrpRelayManager(cfg_mgr.config.port, cfg_mgr.data_dir)
    _print_pairing_banner(cfg_mgr, cf_mgr, relay_mgr)
    return 0


def cmd_setup_relay(args: argparse.Namespace) -> int:
    cfg_mgr = ConfigManager(args.data_dir)
    cfg = cfg_mgr.config
    if args.disable:
        cfg = cfg_mgr.save(cfg.model_copy(update={"relay_enabled": False}))
        print(f"已关闭自有服务器中转（配置文件: {cfg_mgr.config_path}）。")
        return 0

    server_addr = (args.server or "").strip()
    token = (args.token or "").strip()
    if not server_addr or not token:
        raise ValueError("必须提供 --server <服务器IP或域名> 和 --token <中转鉴权口令>")

    public_url = (args.public_url or "").strip().rstrip("/")
    updated = cfg.model_copy(
        update={
            "relay_enabled": True,
            "relay_server_addr": server_addr,
            "relay_server_port": args.server_port,
            "relay_auth_token": token,
            "relay_remote_port": args.remote_port,
            "relay_public_url": public_url,
            "relay_use_tls": not args.no_tls,
            "cloudflared_mode": "off",
        }
    )
    cfg = cfg_mgr.save(updated)
    relay_mgr = FrpRelayManager(cfg.port, cfg_mgr.data_dir)
    print("已保存自有云服务器固定中转配置：")
    print(f"  Server     : {cfg.relay_server_addr}:{cfg.relay_server_port} (TLS={'on' if cfg.relay_use_tls else 'off'})")
    print(f"  Public URL : {cfg.effective_relay_public_url()}")
    print(f"  frpc Ready : {'Yes' if relay_mgr.installed else 'No (请将 frpc.exe 放入 bridge/vendor/bin 或 PATH)'}")
    print("\n下次启动 Bridge 时将自动连上你的云服务器固定入口，不再依赖随机 Cloudflare 域名。")
    return 0


def cmd_setup_cloud_sync(args: argparse.Namespace) -> int:
    cfg_mgr = ConfigManager(args.data_dir)
    cfg = cfg_mgr.config
    if args.disable:
        cfg_mgr.save(cfg.model_copy(update={"cloud_sync_enabled": False}))
        print(f"已关闭桌面对话云端增量同步（配置文件: {cfg_mgr.config_path}）。")
        return 0

    target_url = (args.url or "").strip().rstrip("/")
    sync_token = (args.sync_token or "").strip()
    if not target_url or not sync_token:
        raise ValueError("必须提供 --url <云端备用机地址> 和 --sync-token <同步口令>")

    interval = max(15, int(args.interval))
    max_convs = max(1, int(args.max_conversations))
    cfg = cfg_mgr.save(
        cfg.model_copy(
            update={
                "cloud_sync_enabled": True,
                "cloud_sync_target_url": target_url,
                "cloud_sync_token": sync_token,
                "cloud_sync_interval_sec": interval,
                "cloud_sync_max_conversations": max_convs,
            }
        )
    )
    print("已开启主电脑 → 云端备用机「桌面对话增量同步」：")
    print(f"  Target URL : {cfg.cloud_sync_target_url}")
    print(f"  Interval   : 每 {cfg.cloud_sync_interval_sec} 秒（仅增量推送变化的纯文本与 .md）")
    print(f"  Max Convs  : 最近 {cfg.cloud_sync_max_conversations} 条对话")
    print("\n下次启动 Bridge 后将在后台自动镜像桌面对话至云端，电脑关机后手机连云端也能浏览历史。")
    return 0


def cmd_reset_token(args: argparse.Namespace) -> int:
    cfg_mgr = ConfigManager(args.data_dir)
    new_token = cfg_mgr.rotate_pairing_token()
    print(f"Rotated pairing token (first 8 chars): {new_token[:8]}...")
    print("Existing QR codes are now invalid. Run `agy-bridge pair` to show the new QR code.")
    return 0


def cmd_add_project(args: argparse.Namespace) -> int:
    cfg_mgr = ConfigManager(args.data_dir)
    if args.trust_root:
        candidate = str(Path(args.path).expanduser().resolve())
        roots = list(cfg_mgr.config.allowed_roots)
        if candidate not in roots:
            roots.append(candidate)
            cfg_mgr.save(cfg_mgr.config.model_copy(update={"allowed_roots": roots}))
    validated = validate_workspace_path(args.path, cfg_mgr.config)
    store = BridgeStore(cfg_mgr.db_path)
    try:
        name = args.name or Path(validated).name
        proj = store.create_project(name=name, path=str(validated))
        print(f"Registered project: {proj.id} ({proj.name}) -> {proj.path}")
    finally:
        store.close()
    return 0


def cmd_agents(args: argparse.Namespace) -> int:
    cfg_mgr = ConfigManager(args.data_dir)
    rt = MultiAgentRuntime(cfg_mgr.config, cfg_mgr.data_dir)
    agents = rt.list_agents()
    print(f"Detected Coding Agent Runtimes ({len(agents)} total):")
    for ag in agents:
        tag = "[DEFAULT] " if ag.isDefault else ""
        ver = f" ({ag.version})" if ag.version else ""
        print(f"  - {ag.id:<18} {tag}{ag.name}{ver}")
        print(f"      status : {ag.status} | kind={ag.kind} | {ag.detail}")
        if ag.executablePath:
            print(f"      path   : {ag.executablePath}")
        elif not ag.available and ag.installHint:
            print(f"      install: {ag.installHint}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg_mgr = ConfigManager(args.data_dir)
    cf_mgr = CloudflaredManager(cfg_mgr.config.port)
    status = collect_channel_status(cfg_mgr, cf_mgr)
    store = BridgeStore(cfg_mgr.db_path)
    try:
        projects = store.list_projects()
        devices = store.list_devices()
    finally:
        store.close()
    print(f"Antigravity-Go Bridge v{__version__}")
    print(f"Config      : {cfg_mgr.config_path}")
    print(f"Host        : {status.hostName} ({cfg_mgr.config.bind_host}:{status.port})")
    print(f"SDK Auth    : {cfg_mgr.config.auth_mode} (API key set: {bool(cfg_mgr.config.effective_api_key())})")
    print(f"Tool Policy : {cfg_mgr.config.effective_tool_policy()}")
    print(f"Tailscale   : {'installed' if status.tailscaleInstalled else 'not found'}")
    cf_label = (
        "bundled"
        if cf_mgr.bundled_available
        else ("installed" if status.cloudflaredInstalled else "not found")
    )
    print(f"Cloudflared : {cf_label} (mode={status.cloudflaredMode})")
    print(f"Projects    : {len(projects)}")
    print(f"Devices     : {len([d for d in devices if not d.revoked])} active / {len(devices)} total")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="AntigravityGoBridge",
        description="Antigravity-Go desktop bridge (official google-antigravity SDK)",
    )
    parser.add_argument("--data-dir", default=None, help="Override state directory (default: ~/.antigravity-go)")
    sub = parser.add_subparsers(dest="command", required=False)

    p_start = sub.add_parser("start", help="Run the bridge HTTP/WebSocket server")
    p_start.add_argument("--host", default=None, help="Bind host (default: 0.0.0.0)")
    p_start.add_argument("--port", type=int, default=None, help="Bind port (default: 18790)")
    p_start.add_argument("--local-only", action="store_true", help="Bind strictly to 127.0.0.1")
    p_start.add_argument("--managed", action="store_true", help="Run quietly under Antigravity Sidecar")
    p_start.add_argument("--host-name", default=None, help="Override displayed host name")
    p_start.add_argument("--host-role", choices=["primary", "standby"], default=None, help="Host role (primary or standby)")
    p_start.add_argument("--public-url", default=None, help="Fixed public base URL (e.g. http://<VPS_IP>:18791)")
    p_start.add_argument("--disable-lan", action="store_true", help="Omit private LAN IPs from pairing QR (useful on cloud VPS)")
    p_start.add_argument("--auth-mode", choices=["api_key", "vertex"], default=None)
    p_start.add_argument("--cloudflared", choices=["off", "quick", "named"], default=None)
    p_start.add_argument(
        "--tool-policy",
        choices=["read_only", "edit_files", "full"],
        default=None,
        help="Remote SDK tool policy (read_only, edit_files, or full)",
    )
    p_start.add_argument("--allow-write-tools", action="store_true", help="Alias for --tool-policy full")
    p_start.set_defaults(func=cmd_start, interactive_setup=False, double_click_mode=False)

    p_pair = sub.add_parser("pair", help="Display current pairing QR code and endpoints")
    p_pair.set_defaults(func=cmd_pair)

    p_reset = sub.add_parser("reset-token", help="Rotate the 48-char pairing token")
    p_reset.set_defaults(func=cmd_reset_token)

    p_proj = sub.add_parser("add-project", help="Register an allowed local workspace directory")
    p_proj.add_argument("path", help="Path to local workspace folder")
    p_proj.add_argument("--name", default=None, help="Display name for the project")
    p_proj.add_argument(
        "--trust-root",
        action="store_true",
        help="Automatically add this directory to allowed_roots in bridge-config.json",
    )
    p_proj.set_defaults(func=cmd_add_project)

    p_status = sub.add_parser("status", help="Show bridge configuration and channel diagnostics")
    p_status.set_defaults(func=cmd_status)

    p_agents = sub.add_parser("agents", help="List discovered coding agent runtimes (Antigravity, DeepSeek Harness, Claude Code, Codex, Gemini CLI)")
    p_agents.set_defaults(func=cmd_agents)

    p_relay = sub.add_parser("setup-relay", help="Configure fixed self-hosted FRP server relay for this desktop host")
    p_relay.add_argument("--server", default="", help="Cloud server public IP or domain")
    p_relay.add_argument("--server-port", type=int, default=7000, help="FRP server control port (default: 7000)")
    p_relay.add_argument("--remote-port", type=int, default=18790, help="Exposed public port mapped on cloud server (default: 18790)")
    p_relay.add_argument("--token", default="", help="FRP auth token generated by setup-server.sh")
    p_relay.add_argument("--public-url", default="", help="Optional public URL override (e.g. https://pc.example.com)")
    p_relay.add_argument("--no-tls", action="store_true", help="Disable FRP transport TLS")
    p_relay.add_argument("--disable", action="store_true", help="Disable self-hosted server relay")
    p_relay.set_defaults(func=cmd_setup_relay)

    p_sync = sub.add_parser(
        "setup-cloud-sync",
        help="Configure read-only incremental desktop conversation sync from this PC to Cloud Standby",
    )
    p_sync.add_argument("--url", default="", help="Cloud Standby base URL (e.g. http://<VPS_IP>:18791)")
    p_sync.add_argument("--sync-token", default="", help="Shared CLOUD_SYNC_SECRET generated on the cloud server")
    p_sync.add_argument("--interval", type=int, default=60, help="Sync interval in seconds (default: 60)")
    p_sync.add_argument("--max-conversations", type=int, default=40, help="Max recent conversations to mirror (default: 40)")
    p_sync.add_argument("--disable", action="store_true", help="Disable background cloud conversation sync")
    p_sync.set_defaults(func=cmd_setup_cloud_sync)
    return parser


def cli(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()
    _ensure_stdio()
    raw_args = sys.argv[1:] if argv is None else argv
    double_click_mode = len(raw_args) == 0

    parser = build_parser()
    if double_click_mode:
        args = parser.parse_args(["start"])
        args.interactive_setup = True
        args.double_click_mode = True
    else:
        args = parser.parse_args(raw_args)
        if not hasattr(args, "func"):
            args = parser.parse_args([*raw_args, "start"])

    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\nBridge stopped.")
        return 0
    except Exception as exc:
        print(f"\n[ERROR] Bridge failed to start: {exc}")
        if double_click_mode and sys.stdin is not None and sys.stdin.isatty():
            try:
                input("\n按回车键退出...")
            except EOFError:
                pass
        return 1


if __name__ == "__main__":
    raise SystemExit(cli(sys.argv[1:]))
