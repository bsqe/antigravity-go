#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="${AGY_GO_HOME:-/data}"
WORKSPACE_ROOT="${CLOUD_WORKSPACE_DIR:-/srv/agy-workspaces/default}"
HOST_NAME="${CLOUD_HOST_NAME:-Cloud-Standby}"
PUBLIC_URL="${CLOUD_PUBLIC_URL:-}"
TOOL_POLICY="${TOOL_POLICY:-edit_files}"
DEFAULT_AGENT_ID="${DEFAULT_AGENT_ID:-}"

mkdir -p "$DATA_DIR" "$DATA_DIR/synced_desktop_brain" "$WORKSPACE_ROOT"

# Bootstrap allowed_roots, default agent, sync secret, API keys, and default cloud workspace idempotently
python - <<'PY'
import os
from pathlib import Path
from agy_bridge.config import ConfigManager
from agy_bridge.store import BridgeStore

data_dir = Path(os.environ.get("AGY_GO_HOME", "/data"))
ws_dir = Path(os.environ.get("CLOUD_WORKSPACE_DIR", "/srv/agy-workspaces/default")).resolve()
ws_dir.mkdir(parents=True, exist_ok=True)
(data_dir / "synced_desktop_brain").mkdir(parents=True, exist_ok=True)

cfg_mgr = ConfigManager(data_dir)
cfg = cfg_mgr.config
roots = list(cfg.allowed_roots)
for r in (str(ws_dir.parent), str(ws_dir)):
    if r not in roots:
        roots.append(r)

updates = {
    "allowed_roots": roots,
    "host_role": "standby",
    "lan_enabled": False,
    "desktop_brain_dir": str((data_dir / "synced_desktop_brain").resolve()),
}
sync_sec = os.environ.get("AGY_SYNC_SECRET", "").strip()
if sync_sec:
    updates["sync_secret"] = sync_sec

ds_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
gem_key = os.environ.get("GEMINI_API_KEY", "").strip()
explicit_agent = os.environ.get("DEFAULT_AGENT_ID", "").strip()

if ds_key:
    updates["deepseek_api_key"] = ds_key
if gem_key:
    updates["gemini_api_key"] = gem_key

if explicit_agent:
    updates["default_agent_id"] = explicit_agent
elif ds_key and cfg.default_agent_id == "antigravity":
    updates["default_agent_id"] = "deepseek_harness"

cfg_mgr.save(cfg.model_copy(update=updates))

store = BridgeStore(cfg_mgr.db_path)
try:
    if not store.list_projects():
        store.create_project(name="CloudWorkspace", path=str(ws_dir))
finally:
    store.close()
PY

ARGS=(
  -m agy_bridge.main
  --data-dir "$DATA_DIR"
  start
  --host 0.0.0.0
  --port 18791
  --host-role standby
  --host-name "$HOST_NAME"
  --tool-policy "$TOOL_POLICY"
  --disable-lan
  --cloudflared off
)

if [ -n "$PUBLIC_URL" ]; then
  ARGS+=(--public-url "$PUBLIC_URL")
fi

exec python "${ARGS[@]}"
