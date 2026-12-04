"""LAN discovery, Tailscale detection, self-hosted FRP relay, Cloudflare Tunnel, and pairing URI helpers."""

from .cloudflared import CloudflaredManager, validate_cloudflare_tunnel_token
from .lan import build_pairing_uri, discover_lan_endpoints, render_ascii_qr
from .relay_frp import FrpRelayManager, find_bundled_frpc, find_frpc_binary, render_frpc_toml
from .tailscale import detect_tailscale_endpoints, is_tailscale_installed

__all__ = [
    "CloudflaredManager",
    "FrpRelayManager",
    "build_pairing_uri",
    "detect_tailscale_endpoints",
    "discover_lan_endpoints",
    "find_bundled_frpc",
    "find_frpc_binary",
    "is_tailscale_installed",
    "render_ascii_qr",
    "render_frpc_toml",
    "validate_cloudflare_tunnel_token",
]
