#!/usr/bin/env bash
# One-command setup for a 2C2G Cloud VPS (Alibaba Cloud Lighthouse Docker 26.x / Ubuntu / Debian)
# Provides BOTH:
#   1. Fixed-IP FRP Relay (port 18790) -> forwards to your Home PC when online
#   2. Cloud Standby agy-bridge (port 18791) -> mobile auto-fallback when your Home PC is offline
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

PUBLIC_IP=""
FRP_CONTROL_PORT="7000"
HOME_RELAY_PORT="18790"
CLOUD_STANDBY_PORT="18791"
DEEPSEEK_API_KEY_VAL="${DEEPSEEK_API_KEY:-}"
GEMINI_API_KEY_VAL="${GEMINI_API_KEY:-}"
SKIP_SWAP="0"
USE_GLOBAL_MIRROR="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --public-ip) PUBLIC_IP="$2"; shift 2 ;;
    --frp-port) FRP_CONTROL_PORT="$2"; shift 2 ;;
    --relay-port) HOME_RELAY_PORT="$2"; shift 2 ;;
    --standby-port) CLOUD_STANDBY_PORT="$2"; shift 2 ;;
    --deepseek-key) DEEPSEEK_API_KEY_VAL="$2"; shift 2 ;;
    --gemini-key) GEMINI_API_KEY_VAL="$2"; shift 2 ;;
    --skip-swap) SKIP_SWAP="1"; shift ;;
    --global-mirror) USE_GLOBAL_MIRROR="1"; shift ;;
    -h|--help)
      echo "Usage: bash setup-docker.sh [--public-ip <IP>] [--deepseek-key <KEY>] [--gemini-key <KEY>] [--skip-swap] [--global-mirror]"
      exit 0
      ;;
    *) echo "Unknown option: $1"; exit 1 ;;
  esac
done

echo "=== Antigravity-Go Cloud Relay + Standby Setup (2G VPS Edition) ==="

# 1. Verify Docker & Compose
if ! command -v docker >/dev/null 2>&1; then
  echo "[ERROR] docker is not installed. Please install Docker first."
  exit 1
fi
if docker compose version >/dev/null 2>&1; then
  COMPOSE_CMD=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE_CMD=(docker-compose)
else
  echo "[ERROR] docker compose plugin not found."
  exit 1
fi

# 2. Ensure 2G+ Swap on <= 3G RAM servers so agent spikes never OOM-kill the server
if [ "$SKIP_SWAP" = "0" ] && [ "$(id -u)" -eq 0 ]; then
  TOTAL_MEM_MB="$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)"
  SWAP_TOTAL_MB="$(awk '/SwapTotal/ {print int($2/1024)}' /proc/meminfo)"
  if [ "$TOTAL_MEM_MB" -le 3072 ] && [ "$SWAP_TOTAL_MB" -lt 1536 ]; then
    echo "[Swap] Detected ${TOTAL_MEM_MB} MB RAM with ${SWAP_TOTAL_MB} MB swap. Creating 2G /swapfile..."
    if [ ! -f /swapfile ]; then
      fallocate -l 2G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=2048
      chmod 600 /swapfile
      mkswap /swapfile
    fi
    swapon /swapfile || true
    if ! grep -q '^/swapfile ' /etc/fstab; then
      echo '/swapfile none swap sw 0 0' >> /etc/fstab
    fi
    sysctl -w vm.swappiness=20 >/dev/null 2>&1 || true
    echo "[Swap] 2G swap enabled."
  fi
fi

# 3. Resolve Public IP
if [ -z "$PUBLIC_IP" ]; then
  PUBLIC_IP="$(curl -fsS --max-time 4 https://api.ipify.org 2>/dev/null || curl -fsS --max-time 4 http://members.3322.org/dyndns/getip 2>/dev/null || true)"
  PUBLIC_IP="$(echo "$PUBLIC_IP" | tr -d '[:space:]')"
fi
if [ -z "$PUBLIC_IP" ] && [ -t 0 ]; then
  read -r -p "请输入本机公网 IP（如 203.0.113.10）: " PUBLIC_IP
fi
if [ -z "$PUBLIC_IP" ]; then
  echo "[ERROR] 无法自动获取公网 IP，请使用 --public-ip <IP> 传入。"
  exit 1
fi

# Optional interactive key prompt if neither key was passed
if [ -z "$DEEPSEEK_API_KEY_VAL" ] && [ -z "$GEMINI_API_KEY_VAL" ] && [ -t 0 ]; then
  echo ""
  echo "[云端备用机模型配置] 国内机房推荐优先填 DeepSeek API Key（直连免代理）："
  read -r -p "请输入 DEEPSEEK_API_KEY（可回车跳过）: " DEEPSEEK_API_KEY_VAL
  read -r -p "请输入 GEMINI_API_KEY（可回车跳过）  : " GEMINI_API_KEY_VAL
fi

# 4. Generate or preserve FRP auth token & desktop sync secret
FRP_TOKEN=""
SYNC_SECRET=""
HTTPS_PROXY_VAL="${HTTPS_PROXY:-}"
if [ -f .env ]; then
  FRP_TOKEN="$(grep -E '^FRP_AUTH_TOKEN=' .env | head -n1 | cut -d'=' -f2- || true)"
  SYNC_SECRET="$(grep -E '^CLOUD_SYNC_SECRET=' .env | head -n1 | cut -d'=' -f2- || true)"
  if [ -z "$HTTPS_PROXY_VAL" ]; then
    HTTPS_PROXY_VAL="$(grep -E '^HTTPS_PROXY=' .env | head -n1 | cut -d'=' -f2- || true)"
  fi
fi
_rand_hex24() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 24
  else
    head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'
  fi
}
if [ -z "$FRP_TOKEN" ]; then
  FRP_TOKEN="$(_rand_hex24)"
fi
if [ -z "$SYNC_SECRET" ]; then
  SYNC_SECRET="$(_rand_hex24)"
fi

# 5. Write frps.toml (strictly allow ONLY the configured relay port!)
cat > frps.toml <<EOF
bindPort = ${FRP_CONTROL_PORT}
auth.method = "token"
auth.token = "${FRP_TOKEN}"
allowPorts = [
  { single = ${HOME_RELAY_PORT} }
]
transport.maxPoolCount = 10
EOF
chmod 600 frps.toml

PIP_URL="https://mirrors.aliyun.com/pypi/simple/"
NPM_URL="https://registry.npmmirror.com"
if [ "$USE_GLOBAL_MIRROR" = "1" ]; then
  PIP_URL="https://pypi.org/simple"
  NPM_URL="https://registry.npmjs.org"
fi

DEFAULT_AGENT=""
if [ -n "$DEEPSEEK_API_KEY_VAL" ]; then
  DEFAULT_AGENT="deepseek_harness"
fi

# 6. Write .env
cat > .env <<EOF
FRP_AUTH_TOKEN=${FRP_TOKEN}
CLOUD_SYNC_SECRET=${SYNC_SECRET}
FRP_CONTROL_PORT=${FRP_CONTROL_PORT}
HOME_RELAY_PORT=${HOME_RELAY_PORT}
CLOUD_STANDBY_PORT=${CLOUD_STANDBY_PORT}
CLOUD_HOST_NAME=Cloud-Standby
CLOUD_PUBLIC_URL=http://${PUBLIC_IP}:${CLOUD_STANDBY_PORT}
TOOL_POLICY=edit_files
DEFAULT_AGENT_ID=${DEFAULT_AGENT}
DEEPSEEK_API_KEY=${DEEPSEEK_API_KEY_VAL}
GEMINI_API_KEY=${GEMINI_API_KEY_VAL}
HTTPS_PROXY=${HTTPS_PROXY_VAL}
HTTP_PROXY=${HTTPS_PROXY_VAL}
NO_PROXY=localhost,127.0.0.1,frps,agy-bridge-standby
PIP_INDEX_URL=${PIP_URL}
NPM_REGISTRY=${NPM_URL}
INSTALL_DSH=1
EOF
chmod 600 .env

mkdir -p data/synced_desktop_brain workspaces/default

# 7. Launch containers
echo ""
echo "[Docker] Building and starting frps (relay) + agy-bridge-standby..."
"${COMPOSE_CMD[@]}" up -d --build

echo ""
echo "Waiting 5 seconds for standby bridge startup..."
sleep 5

echo ""
echo "========================================================================"
echo "  部署完成！请按以下 3 步完成防火墙放行、固定中转与对话同步："
echo "========================================================================"
echo ""
echo "[第 1 步] 在云厂商控制台「防火墙」放行以下 3 个 TCP 端口："
echo "  - TCP ${FRP_CONTROL_PORT}  (FRP 加密隧道控制口)"
echo "  - TCP ${HOME_RELAY_PORT}  (主力电脑固定公网中转入口)"
echo "  - TCP ${CLOUD_STANDBY_PORT}  (云端离线备用 Bridge 入口)"
echo ""
echo "[第 2 步] 在你的 Windows 主力电脑上运行下面两行命令（永久绑定中转 + 桌面对话增量同步）："
echo "  .\\AntigravityGoBridge.exe setup-relay --server ${PUBLIC_IP} --server-port ${FRP_CONTROL_PORT} --remote-port ${HOME_RELAY_PORT} --token ${FRP_TOKEN} --no-tls"
echo "  .\\AntigravityGoBridge.exe setup-cloud-sync --url http://${PUBLIC_IP}:${CLOUD_STANDBY_PORT} --sync-token ${SYNC_SECRET}"
echo ""
echo "[第 3 步] 查看云端备用机配对二维码（手机扫码后设为「主电脑离线备用机」）："
echo "  ${COMPOSE_CMD[*]} logs agy-bridge-standby"
echo "========================================================================"
"${COMPOSE_CMD[@]}" logs --tail=60 agy-bridge-standby || true
