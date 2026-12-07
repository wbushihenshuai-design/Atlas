# Atlas

**本地优先的单机开源 AI 个人助手**：单进程 ~56 MiB 的 3D 全息控制台、零 Key 本地语音闭环、全平台个人微信安全接管。理解与决策交给你自选的大模型（DeepSeek／通义／Kimi／智谱／OpenAI／本地 Ollama，OpenAI 兼容端点），密钥与个人数据只存本机。

> 📖 **[完整使用教程（三端安装 / 60秒激活 / 语音免提 / 微信接管 / 做梦记忆） → 点击阅读 `docs/QUICKSTART-GUIDE.md`](docs/QUICKSTART-GUIDE.md)**

> **许可：PolyForm Noncommercial 1.0.0** —— 个人非商业使用与修改免费，**禁止任何商业用途**。详见 [LICENSE](LICENSE)。

<p align="center">
  <img src="docs/assets/shibao-wechat-qr.png" alt="狮宝网络 公众号二维码" width="520">
</p>

> ### 🦁 关注公众号「狮宝网络」· 扫码免费激活
>
> - 微信扫码关注**狮宝网络**（认证服务号 · 官网 https://lionbao.com ）即可免费激活，解锁 **6 大高精度云端 3D 全息模型**：猛禽火箭发动机、航空涡扇、重型燃气轮机、四缸汽车发动机、六速变速箱、永磁同步电机（凭 openid 免费下载、即刻全息投影）。
> - 关注后在微信小程序**「狮子的宝」**完成一次点击，即可在设置向导领取 **$1 体验 Key**（每微信号限领 1 次，服务端验签发放、自动测连保存）。
> - 不扫码也能完整使用：随时手动填入自己的大模型 API Key，或直连本机 Ollama。

## 界面实景预览

**3D 全息控制台 + 无框实时网页视口**（圆环核心、右侧可交互浏览器、2 行滚动字幕、胶囊输入栏）：

![Atlas HUD 浏览器预览](docs/assets/hud-browser-preview.png)

**聆听态 · 3D 莫比乌斯拧麻花 `∞` 丝带**（粒子实时形变）：

![Atlas 莫比乌斯无限丝带](docs/assets/hud-mobius-infinity.png)

**RonDesignLab 黑曜磨砂玻璃向导 · 微信桌面伴侣配对**（免 SSH 反向连接 + 封号风险强制勾选）：

![Atlas 向导与微信伴侣配对](docs/assets/hud-onboarding-wechat.png)

## 核心亮点

1. **单进程 ~56 MiB 全息 3D 控制台（`/hud/`）**：圆环 ↔ 3D 莫比乌斯拧麻花 `∞` ↔ 声波纹实时形变；右侧无框大圆角实时网页视口（可点击／滚动／切换桌面态）；2 行电影感滚动字幕；极简单行胶囊输入栏。零 Node 构建依赖，纯静态 WebGL2。
2. **零 Key 本地极速语音闭环**：内置阿里开源 `SenseVoiceSmall`（`sherpa-onnx` int8 CPU 推理，中英日韩粤 + 自动标点）+ 14 款多引擎音色（含 6 款零 Key 免费 `Edge-TTS`，对话中直接说「换个女声」当轮实时变声）+ 专属声纹识别 + **三层抗杂音智能打断**（300–3400 Hz 人声频带预筛 + 软暂停无缝续播 + SenseVoice／声纹二次确认 + 强抗噪模式）。
3. **全平台个人微信安全接管**（详见 [docs/WECHAT-TAKEOVER.md](docs/WECHAT-TAKEOVER.md)）：Windows 11 UIA、macOS 辅助功能、Linux AT-SPI2 官方客户端直连（零内存注入、零改包）+ 云服务器免 SSH 反向连接桌面伴侣（`scripts/atlas_wechat_companion.py`）；强制封号风险勾选 + 细粒度权限 + 写操作逐次审批 + G3 窗口标题校验与回读自证。
4. **零门槛部署体验**：首次打开 `/hud/` 自动进入 6 步磨砂玻璃图形化向导（本机 Ollama、自带云端 Key、或扫码领取 $1 体验 Key，无需手改配置文件）；一键开启局域网自签 HTTPS（`--https`），内置同源 HTTPS SSE+POST 自动降级通道——无需手动装证书即可在 Chrome／Safari 正常录音。

## 原生 Rust 桌面客户端（Windows 11 / macOS / Linux 独立窗口版）

无需打开浏览器网页、无地址栏、免配 HTTPS 自签证书，双击图标直接打开深色全息客户端窗口（支持右下角系统托盘常驻、`Alt+Space` 全局快捷键呼出、WebView2 麦克风免弹窗直通）：

- **直接下载安装包（免装 Python）**：前往 GitHub **Releases** 下载对应系统的安装包双击安装即用：
  - **Windows 11**：`Atlas_0.2.0_x64-setup.exe`（内置便携 Python 3.12 + Win11 UIA 桌面/微信原生驱动）
  - **macOS (Apple Silicon / Intel)**：`Atlas_0.2.0_aarch64.dmg`
  - **Linux**：`Atlas_0.2.0_amd64.AppImage` / `.deb`
- **Windows 11 本机源码一键编译原生客户端**：
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\build-windows-desktop.ps1 -Launch
  # 如需打包带内置 Python 的独立安装程序 Setup.exe：
  powershell -ExecutionPolicy Bypass -File .\build-windows-desktop.ps1 -Bundle
  ```

## 快速开始（四种方式任选）

### 1. Linux 一键自检安装

```bash
bash install.sh --https --user-service   # .venv + 语音模型 + 自签 HTTPS + 用户级守护（开机自启）
# 或不装守护直接跑：
python3 start.py --https
```

打开 `https://<主机IP>:8109/hud/`。体检随时可用：`bash install.sh --doctor`。支持无 sudo 纯普通用户安装、国内 PyPI 镜像自动切换。

### 2. Windows 11 PowerShell 一键安装启动

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
python start.py
```

`install.ps1` 支持 `-Https`（自签 HTTPS）、`-SkipVoice`、`-SkipBrowser`、`-Start`（装完立即启动）。自动安装 Win11 微信 UIA 接管所需的 `uiautomation`。

### 3. macOS 一键安装启动

```bash
bash install.sh
python3 start.py
```

自动发现本机 Chrome／Edge／Chromium；微信接管走系统辅助功能（首次按提示授权）。

### 4. Docker / NAS（飞牛 fnOS、群晖、1Panel、云服务器）一键启动

```bash
docker compose up -d
```

打开 `https://<IP>:8109/hud/`。**零 `.env` 配置**：网关令牌自动生成并持久化（`data/.gateway_token`，0600），`SenseVoiceSmall` 首次启动自动下载；`data/`、`models/` 以卷持久化。默认自签 HTTPS，首次访问按浏览器提示「高级 → 继续访问」即可录音。

> **局域网录音必读**：浏览器只在安全上下文（HTTPS 或 localhost）开放麦克风。`--https` 自动生成 10 年期 ECDSA 自签证书（SAN 含本机局域网 IP）；未装证书时语音自动走同源 SSE+POST 降级通道。想消除证书提示，可下载 `/api/atlas/tls/cert` 安装进系统信任库。

## 架构与能力

按领域属主拆分（`services/*`），gateway 统一鉴权与代理；冻结契约在 `contracts/`（**additive-only**，schema 赢原则）。存储 SQLite；Go 核心在 `internal/`（跨语言 probe 字节级对齐），逐属主绞杀者替换，不 big-bang。生产入口：`start.py` → `deploy/compose/serve_workbench.py`（单进程 Slim 模式，`/hud/` 全息控制台 + 同源 API）。

| 域 | 内容 |
|---|---|
| **gateway** | 单租户 bearer 鉴权＋loopback 安全默认、幂等/限流、`/api/v1` 全契约 DTO、属主代理 |
| **run** | 会话重建、逐 run 模型路由、durable 事件/outbox/SSE、预算/deadline、checkpoint 续接 |
| **model** | OpenAI 兼容流式、per-request 模型/reasoning 覆盖、failover、测连接 onboarding |
| **tools** | 17 工具冻结目录、SSRF 安全搜索/抓取、ProcessSandbox、审批、持久终端会话 |
| **memory** | 语义/关键词/hybrid 召回（SQLite FTS5 + sqlite-vec）、候选审批、情绪/人格 |
| **artifacts** | 条件写/ETag/revision、预览/下载授权、Office 文档生成（docx/pptx/xlsx/pdf） |
| **browser / desktop** | 受控浏览器窗口＋同 target 镜像、CDP；零键鼠抢占 AT-SPI2 桌面操控、动作哈希审批 |
| **voice** | SenseVoice/Edge-TTS 零 Key 闭环、多引擎音色、声纹、turn 编排＋三层智能打断 |
| **wechat** | Win11 UIA / macOS AX / Linux AT-SPI2 原生接管＋免 SSH 桌面伴侣、三道写门禁 |
| **employees / scheduler** | 员工卡/dispatch/flow/undo、cron/occurrence/outbox |
| **skills / mcp** | 技能 HTTP 面＋首次启用 confirm、MCP 本地服务器接入 |
| **delivery** | 安装/升级/回滚＋多库备份＋Ed25519 签名升级＋soak 框架 |
| **web** | React 工作台：chat 时间线/文档/技能/语音/工具/模型/员工/记忆/撤销/终端/设置 |

详见 [G0 范围](docs/G0.md)、[跨平台研究](docs/CROSS-PLATFORM-RESEARCH.md)、[微信接管架构](docs/WECHAT-TAKEOVER.md)、[$1 体验 Key 站长接入](docs/LIONBAO-TRIAL-INTEGRATION.md)。

## 开发者测试

```bash
pytest                  # 全量 2313 项（含冻结基线，开箱即跑）
go test ./...           # Go 属主包
cd web && npm test      # React 工作台 vitest
```

> **冻结 M1 基线**：根目录 `app.py`、`store.py`、`tools.py`、`ui.html`、`run.sh`、`config.example.json`、`sample-report-by-agent.md` 是冻结的 M1 兼容夹具（SHA-256 锁定于 `docs/m1-file-hashes.json`，永不修改）。它们仅作历史基线回归；生产 HUD 请使用 `start.py` / `install.sh` / `deploy/compose/serve_workbench.py`。

## 许可

**PolyForm Noncommercial License 1.0.0**（见 [LICENSE](LICENSE)）：

- ✅ **允许**：个人学习、日常自用、研究、修改与非商业再分发。
- ❌ **禁止**：任何商业用途（商业运营、SaaS 托管收费、集成至商业产品或企业内部商业化部署）。商业授权请单独联系作者。

第三方组件许可证见各模块说明与[跨平台研究](docs/CROSS-PLATFORM-RESEARCH.md)。本仓库**不捆绑第三方非授权模型权重或影视角色声音**；GDDXX-Jarvis（GPL-3.0）仅作只读架构对比研究，零 GPL 代码复制进 Atlas。