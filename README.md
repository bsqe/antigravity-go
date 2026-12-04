# Antigravity-Go

仿照 `dsh-Go` 架构设计的 **多 Agent 移动端远程操控套件**（原生支持 **Google Antigravity / DeepSeek Harness / Claude Code / OpenAI Codex CLI / Gemini CLI** 及任意 ACP 协议 Agent）：
- **插件化多引擎后端（RuntimeRegistry + 通用 ACP 引擎）**：
  - **Google Antigravity**：内置官方 `google-antigravity` Python SDK 与 Antigravity 2.0 原生 Plugin / Sidecar / Hooks；
  - **DeepSeek Harness (`dsh`) & Gemini CLI (`gemini`)**：通过标准 **ACP (Agent Client Protocol, JSON-RPC 2.0 over stdio)** 通用引擎原生驱动（`dsh --profile acp` / `gemini --acp`），并支持在 `bridge-config.json` 中零代码扩展任意自定义 ACP Agent；
  - **Claude Code (`claude`) & OpenAI Codex CLI (`codex`)**：原生 Headless 流式 JSON 适配器，自动保留多轮会话（`--resume` / `exec resume`）并复用本机登录态。
- **跨网极速连接**：局域网扫码配对 + **48 位随机配对口令 + 设备令牌 SHA-256 存证**，自动融合并并行测速 **LAN / Tailscale / Cloudflare Tunnel** 三通道择优连接。
- **电脑端对话同步 & 一键接力续聊**：只读扫描本机 `~/.gemini/antigravity/brain/` 下的桌面 Antigravity 对话记录（含思考过程、工具调用与 `implementation_plan.md` 等 Artifact），手机端一键导入历史并带上下文接力继续操作，支持增量同步电脑新增轮次。
- **统一三档远程权限护栏**：支持在手机设置页或命令行随时切换 `read_only`（默认只读）/ `edit_files`（允许改工作区文件）/ `full`（改文件 + 执行命令），自动映射至 Antigravity SDK、ACP 权限回调、Claude Code `--permission-mode` 与 Codex `--sandbox`。
- **原生 Flutter 客户端**：纯 Dart 协议包 `packages/agy_client` + Flutter/Riverpod 原生 App（`app/`），支持多主机切换、新建会话自由选 Agent 引擎、多项目工作区、电脑对话同步与接力、思考过程折叠卡片、Markdown 渲染、相册/拍照发图与中途停止生成。

---

## 效果展示

<table>
  <tr>
    <td align="center" valign="top" width="33%">
      <img src="docs/images/remote-control.jpg" width="250" alt="Cloudflare 跨网远距离操控电脑" /><br />
      <b>5G / Cloudflare 远距离操控</b><br />
      <sub>跨网直连电脑工作区，远程调用工具执行任务</sub>
    </td>
    <td align="center" valign="top" width="33%">
      <img src="docs/images/desktop-handoff.jpg" width="250" alt="电脑端对话同步与一键接力" /><br />
      <b>电脑端对话同步 & 一键接力</b><br />
      <sub>查看桌面历史与工具调用，带上下文无缝续聊</sub>
    </td>
    <td align="center" valign="top" width="33%">
      <img src="docs/images/channels-permissions.jpg" width="250" alt="多通道自动测速与三档远程权限" /><br />
      <b>多通道择优 & 三档权限控制</b><br />
      <sub>LAN / Tailscale / Cloudflare 自动切换，按需开关读写权限</sub>
    </td>
  </tr>
</table>

---

## 目录结构

| 路径 | 说明 |
| --- | --- |
| `bridge/` | 电脑端 Python Bridge 服务（FastAPI + WebSocket + SQLite WAL + `google-antigravity` SDK） |
| `plugin/` | Antigravity 2.0 原生插件（`plugin.json`、`sidecars/bridge/sidecar.json`、`hooks.json`） |
| `packages/agy_client/` | 纯 Dart 协议客户端 SDK（零 Flutter 依赖，含多通道并行测速与 WS 断线补发） |
| `app/` | Flutter 原生手机 App（Android + iOS） |
| `scripts/` | Windows / macOS / Linux 插件一键安装脚本与 Windows `.exe` 打包脚本（`build-exe.ps1`） |
| `deploy/cloud-relay-standby/` | 2G 云服务器 Docker Compose 一键部署包（主机固定 FRP 中转 + 主机离线云端备用 Bridge） |
| `.github/workflows/ci.yml` | Python `pytest` + Windows 便携版 `.exe` 打包 + Dart/Flutter 测试 + 云端自动构建 Android APK |

---

## 快速开始

### 1. 启动电脑端 Bridge（两种方式任选）

#### 方式 A：Windows 一键免环境 `.exe`（推荐，已内置 Cloudflare 公网隧道）
- 可直接从 GitHub Actions Artifacts 下载 `antigravity-go-bridge-win-x64.zip` 解压，或本机运行 `.\scripts\build-exe.ps1` 本地打包（脚本会自动拉取并打入官方 `cloudflared.exe`）。
- **双击 `AntigravityGoBridge.exe`**（务必保留同目录下的 `_internal` 文件夹）：
  - 首次运行会自动进入交互式引导：输入 API Key（支持 Google AI Studio 新版 `AQ....` 或旧版 `AIza...` Key）和本地项目目录，自动写入配置与白名单。
  - **一键自动拉起内置 Cloudflare 免费公网加密隧道**（免注册、不与手机其他 VPN 冲突），并在终端二维码中同时写入局域网地址和 `https://xxxx.trycloudflare.com` 公网地址——手机连 5G 或在校园网 AP 隔离下也能远距离直接扫码连接！若只想纯局域网运行，可用命令行加 `start --cloudflared off`。

#### 方式 B：Python 源码运行（Windows / macOS / Linux）

需要 Python `3.11+`：

```powershell
cd bridge
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

配置官方 SDK 凭据（二选一）：
- **Google AI Studio API Key（推荐，免费免绑卡）**：设置环境变量 `GEMINI_API_KEY` 或写入 `bridge-config.json`（默认模式 `api_key`，同时兼容 2026 新版 `AQ....` 与旧版 `AIza...` 前缀）
- **Vertex AI（GCP 项目 / ADC / Vertex Express）**：启动时显式加上 `--auth-mode vertex`（或在配置中设 `"auth_mode": "vertex"`）

登记一个允许远程访问的工作区目录并启动（加 `--trust-root` 会自动加入允许根目录白名单，无需手改 JSON）：

```powershell
.\.venv\Scripts\python.exe -m agy_bridge.main add-project "E:\path\to\your\project" --name "MyProject" --trust-root
.\.venv\Scripts\python.exe -m agy_bridge.main start
```

启动后终端会打印本机 LAN / Tailscale / Cloudflare 地址和**配对二维码**。

- 查看二维码：`python -m agy_bridge.main pair`
- 查看本机已检测的 Agent 引擎（Antigravity / DeepSeek Harness / Claude Code / Codex / Gemini CLI）：`python -m agy_bridge.main agents`
- 轮换 48 位配对口令（旧码立即作废）：`python -m agy_bridge.main reset-token`
- 启用免登录 Cloudflare 临时外网隧道（需本机已安装 `cloudflared`）：启动时追加 `--cloudflared quick`
- 设置远程工具权限档位（默认 `read_only` 只读安全模式）：启动时追加 `--tool-policy edit_files` 或 `--tool-policy full`（也可在手机 App「主机与通道设置」中随时切换）

#### 接入 DeepSeek Harness (`dsh`) / Claude Code / Codex / Gemini CLI

Bridge 会自动扫描宿主机 `PATH` 中已安装的编码 Agent，无需额外打包：
- **DeepSeek Harness**：安装 `@deepseek-ai/dsh` 并配置环境变量 `DEEPSEEK_API_KEY`（或在 `bridge-config.json` 中填写 `deepseek_api_key` / `dsh_home`），Bridge 会以 `dsh --profile acp` 自动托管会话与权限；
- **Claude Code / OpenAI Codex CLI / Gemini CLI**：只要本机已安装 `claude` / `codex` / `gemini` 并完成一次命令行登录，在手机端点击「新建会话」即可直接选用；
- **自定义 ACP Agent**：在 `~/.antigravity-go/bridge-config.json` 的 `custom_acp_agents` 数组中填写 `id`、`name`、`command`、`args` 即可零代码接入任何支持 ACP 协议的 Agent。

### 2. 挂载为 Antigravity 2.0 原生插件 / Sidecar（可选）

让 Antigravity 2.0 自动拉起守护 Bridge 并通过 `hooks.json` 实时推送桌面会话事件：

- **Windows**：
  ```powershell
  .\scripts\install-plugin.ps1
  ```
- **macOS / Linux**：
  ```bash
  bash scripts/install-plugin.sh
  ```

插件将安装到 `~/.gemini/config/plugins/antigravity-go/`。

### 3. 构建或安装 Flutter 手机 App

#### 方式 A：GitHub Actions 云端自动出包（本机无需装 Flutter）
将仓库推送到 GitHub 后，触发 `.github/workflows/ci.yml`，即可在 Actions Artifacts 中直接下载 `app-arm64-v8a-release.apk`。

#### 方式 B：本机安装 Flutter SDK 后构建

```bash
cd packages/agy_client && dart pub get && dart test
cd ../../app
# 若尚未生成 Gradle Wrapper，先补齐 Android 构建骨架（保留自定义 AndroidManifest.xml）
flutter pub get
flutter analyze
flutter test
flutter build apk --release --split-per-abi
```

打开手机 App → 点击「扫码配对电脑」→ 扫描终端二维码即可开始对话。

---

## 运行自动化测试

```powershell
# Bridge 全量单元 + 集成 + 官方 SDK 契约测试
.\bridge\.venv\Scripts\python.exe -m pytest -v bridge/tests
```
