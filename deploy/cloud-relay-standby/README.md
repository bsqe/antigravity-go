# 2G 云服务器一键部署：「主机固定中转 + 离线云端备用机」

适用于已预装 Docker 的 2C2G 云服务器（如 **阿里云轻量应用服务器 Docker 镜像 / Ubuntu / Debian**），一台服务器同时承担两个互不冲突的职责：

1. **主机在线时（仅做高速固定中转）**：通过 `frps`（约 15 MB 内存）为你的 Windows 主力电脑提供固定公网入口（端口 `18790`），不再依赖每次重启都会变的随机 Cloudflare 域名，手机配对一次永久有效，全部本地文件与桌面 Antigravity 对话同步照常使用。
2. **主机离线时（自动切换云端备用机）**：服务器常驻轻量 `agy-bridge-standby` 容器（端口 `18791`，默认内置 DeepSeek Harness `dsh`，国内机房直连免代理），主电脑关机/休眠时手机 App 自动无缝切到云端备用机，电脑恢复开机后顶部一键回连主电脑。

---

## 1. 云服务器防火墙放行（阿里云控制台 → 防火墙）

添加以下 **3 条 TCP 规则**（纯公网 IP 模式，无需 ICP 备案）：

| 端口 | 协议 | 用途 |
| --- | --- | --- |
| `7000` | TCP | FRP 加密控制通道（电脑端 `frpc` 连出） |
| `18790` | TCP | 主力电脑固定公网中转入口（`SRV` 通道） |
| `18791` | TCP | 云端备用 `agy-bridge` 入口 |

> **安全建议**：若后续绑定了已备案域名，可参考 `Caddyfile.example` 并用 `docker compose --profile https up -d` 开启自动 HTTPS，届时仅需放行 `80/443/7000`。

---

## 2. 一键部署云服务器（3 分钟）

SSH 登录云服务器后执行：

```bash
git clone https://github.com/bsqe/antigravity-go.git
cd antigravity-go/deploy/cloud-relay-standby
sudo bash setup-docker.sh
```

脚本会自动完成：
- 检测 2G 内存并自动补充 **2 GB Swap** 防止 OOM；
- 生成高强度随机 `FRP_AUTH_TOKEN` 并写入只允许转发 `18790` 端口的 `frps.toml`；
- 使用阿里云镜像源构建并启动 `agy-frps` 与 `agy-bridge-standby`（默认启用国内直连的 DeepSeek Harness）；
- 直接打印 **云端备用机配对二维码** 与 **主力电脑一键对接命令**。

随时查看云端备用机配对二维码：

```bash
docker compose logs agy-bridge-standby
```

---

## 3. 主力 Windows 电脑对接固定中转 + 桌面对话增量同步（执行一次即可）

复制服务器脚本最后打印出来的两行命令，在你的 Windows 电脑上执行：

```powershell
# 1. 绑定固定中转（校园网若拦截 FRP 默认 TLS，建议保留 --no-tls）
.\AntigravityGoBridge.exe setup-relay --server <服务器公网IP> --server-port 7000 --remote-port 18790 --token <FRP_TOKEN> --no-tls

# 2. 开启主电脑 → 云端备用机「桌面对话增量同步」（每 60 秒只推新增的纯文本与 .md，绝不上传私钥或源码）
.\AntigravityGoBridge.exe setup-cloud-sync --url http://<服务器公网IP>:18791 --sync-token <CLOUD_SYNC_SECRET>
```

> **云端可选代理口**：若国内机房除了直连 DeepSeek 外，还希望按需在云端备用机调用 Gemini / Claude / Codex API，可在服务器 `.env` 中填入合法出站代理 `HTTPS_PROXY=http://...`（已内置 `NO_PROXY=localhost,127.0.0.1,frps,agy-bridge-standby` 避免影响本地回环），再执行 `sudo docker compose up -d` 即可生效。

> 确保本机 `PATH` 或 `bridge/vendor/bin/` 中已有 `frpc.exe`（使用最新 `scripts/build-exe.ps1` 打包的 `.exe` 已自动内置 `frpc.exe`）。

随后像平时一样双击启动 `AntigravityGoBridge.exe`，终端将显示固定入口 `[relay] http://<服务器公网IP>:18790`、云端同步状态与二维码。

---

## 4. 手机 App 配对与绑定「离线自动切云端」

1. 手机扫码配对 **主力电脑**（二维码会自动写入 `LAN` + `SRV 服务器固定中转` 双通道）；
2. 手机再扫码配对 **云端备用机**（`Cloud-Standby`）；
3. 打开手机 App 右上角 **「主机与跨网通道」** → 先切回选中你的 **主力电脑** → 点击 `Cloud-Standby` 右侧的 **「设为离线备用」** 图标；
4. 大功告成！以后打开 App：
   - 电脑开机 → 自动走 `LAN` 或 `SRV` 直连你家电脑；
   - 电脑关机/休眠 → 测速离线后自动无缝切到 `Cloud-Standby`，聊天页顶部出现柔和提示条 **「主电脑离线 · 当前使用云端备用机 [回连主电脑]」**。
