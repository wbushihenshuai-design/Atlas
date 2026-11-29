# Atlas

**本地优先、单机独立、可开源分发的跨平台 AI 助手**（本地优先全栈 AI 个人助手）。许可 **PolyForm Noncommercial 1.0.0**（个人非商业免费使用与修改，禁止商用）。

每台机器独立运行、可配置：理解与决策交给你自选的大模型（DeepSeek／通义／Kimi／智谱／OpenAI／本地 Ollama，OpenAI 兼容端点），密钥与个人数据只存本机。多机集中是可选高级部署，**不是产品默认**。

<p align="center">
  <img src="docs/assets/shibao-wechat-qr.png" alt="狮宝网络 公众号二维码" width="520">
</p>

> ### 关注公众号「狮宝网络」· 扫码免费激活
>
> - 公众号：**狮宝网络**（微信认证服务号）
> - 官网：**https://lionbao.com**
> - 微信小程序：**狮子的宝**
>
> Atlas 个人非商业免费使用（PolyForm Noncommercial 1.0.0）。首次启动打开 `/hud/`，用微信扫码关注「狮宝网络」即可**免费激活**，并解锁**云端 3D 全息高精度模型库**（猛禽火箭发动机、航空涡扇、重型燃气轮机、四缸汽车发动机、六速变速箱、永磁同步电机 6 大高精度拆解模型，凭 openid 免费下载、即刻全息投影）。激活**不赠送**任何大模型额度或 API Key，大脑密钥仍由你自备。

> 状态：**Jarvis Slim Core 单进程极简架构已上线**（常驻内存仅 `~61 MiB`，零 Node 前端构建依赖即可一键运行 Soma 磨砂 3D 全息控制台 `/hud/`，内置分级宿主机 Shell、Rust `vercel-labs/agent-browser` 无头浏览器、**零键鼠抢占** AT-SPI2 / `:99` 虚拟屏桌面操控、流式双向语音以及可选微信/打印机插件桥接；同时 100% 保留 Wave 1 完整 14 单元模式与 40 个 Go 属主包）。

## 快速开始（开源一键自检安装 · 推荐 Slim 模式）

在一台全新的 Debian / Ubuntu Linux 主机（支持无 `sudo` 纯普通用户安装，支持国内镜像自动切换与缺失无头浏览器自动补齐）：

```bash
# 1. 自动创建 .venv、自动下载校验 Rust agent-browser 与便携无头浏览器、生成 ~/.config/jarvis/jarvis.env (0600)
bash install.sh --user-service

# 2. 填入你的大模型 API Key（OpenAI / DeepSeek / 通义 / Ollama 兼容接口）后重启用户级守护
nano ~/.config/jarvis/jarvis.env
systemctl --user restart jarvis-slim.service

# 3. 随时体检系统、浏览器、零打扰桌面与扩展插件就绪状态
bash install.sh --doctor
```

打开浏览器访问 `http://<主机IP>:8109/hud/` 即可进入 Soma 磨砂全息控制台（支持手机浏览器免提持续语音对讲与句级流式播报）。

## 已实现的能力整链

| 域 | 内容 |
|---|---|
| **gateway** | 单租户 bearer 鉴权＋loopback 安全默认、幂等/限流、`/api/v1` 全契约 DTO、legacy 兼容反代、各属主代理（skills/voice/employees/terminal/documents） |
| **run** | 会话上下文重建、逐 run 模型路由、durable 事件/outbox/SSE、预算/deadline、dispatch、compact/stats、checkpoint 续接 |
| **model** | OpenAI 兼容流式、per-request 模型/reasoning 覆盖、failover、目录投影、测连接 onboarding |
| **tools** | 17 工具冻结目录、SSRF 安全网页搜索/抓取、ProcessSandbox（bwrap/rlimit/危险命令 denylist）、审批、持久终端会话（沙箱/审批 fail-closed） |
| **memory** | 语义/关键词/hybrid 召回、候选审批、情绪/人格、embedding-profile、阈值校准 harness |
| **artifacts** | 条件写/ETag/revision、预览/下载授权、Office 文档生成（docx/pptx/xlsx/pdf） |
| **browser** | 独立可见受控窗口＋**同 target 镜像**、profile 隔离、CDP、per-OS 适配器（真浏览器验收待安排） |
| **desktop** | 动作哈希绑定审批、审批分级、能力门禁（Wayland FEATURE_DISABLED）、per-OS 适配器（真桌面验收待安排） |
| **voice** | 可选、文本完整、BYO；许可证门禁（拒 CC-NC-SA 唤醒权重/电影声音）、引擎适配、turn 编排＋barge-in、WS edge（真音频验收待安排） |
| **employees / scheduler** | 员工卡/dispatch/flow/undo、调度 cron/occurrence/outbox/run_dispatch |
| **skills / mcp** | 技能 HTTP 面＋首次启用 confirm（G0#13）、MCP 本地服务器配置接入 |
| **wecom** | WXBizMsgCrypt AES＋签名＋回执状态机＋网关回调挂载 |
| **undo** | 撤销/重做全链（核心＋网关＋artifact 逆操作桥＋写路径接线） |
| **delivery** | M1 安装/升级/回滚＋多库备份＋Ed25519 签名升级＋soak 框架 |
| **web** | React 工作台：chat 事件时间线/文档/技能/语音/工具/模型/员工/记忆/撤销/IDE 终端/设置 onboarding，诚实回退不伪造 |

## 架构

按领域属主拆分（`services/*`），gateway 统一鉴权与代理；冻结契约在 `contracts/`（**additive-only**，schema 赢原则）。存储 SQLite（Postgres 迁移延后）；服务间内部 HTTP＋轻量事件。Go 核心在 `internal/`（38 属主纯逻辑移植，跨语言 probe 字节级对齐），逐属主绞杀者替换 Python，不 big-bang。

详见 [G0 范围](docs/G0.md)、[跨平台研究](docs/CROSS-PLATFORM-RESEARCH.md)、[additive 契约补遗](contracts/ADDITIVE-WAVE1.md)。

## 运维（单机）
本机部署走「一键脚本 + systemd 自活」：

```bash
bash deploy/atlasctl.sh status          # 14 个单元健康表
bash install.sh --user-service         # 装用户级守护并开机自启
systemctl --user restart jarvis-slim   # 重启服务
```

端口：legacy 8100／gateway 8101／run 8102／tools 8103／memory 8104／artifacts 8105／employees 8106／scheduler 8107／mcp 8108／workbench 8109／**desktop 8110**／model 8111／**browser 8114**／**voice 8120**（全部 loopback；gateway/workbench 才可对外）。

## 本地运行

```bash
./run.sh                 # 骨架，默认 http://127.0.0.1:8100
cd web && npm install && npm run dev   # 工作台（默认 mock 模式开箱即用）
```

无 `config.json` 且无 `LLM_API_KEY` 时进入 `LLM_MOCK=1`（仅链路测试，非真实模型验收）。生产配置参考 `config.example.json`；真实 `config.json` 保持 0600 且**不得提交**。工作台「设置」面板提供「接入大脑」测连接 onboarding（chat＋tool-calling）。

## 测试

```bash
python -m pytest tests/modules tests/contract -o addopts=""   # 完整单元测试套件
python -m pytest tests/baseline -o addopts=""                 # 冻结基线 21（与 modules 分跑，避免同名导入撞）
go test ./internal/...                                       # 40 属主
cd web && npm test && npx tsc --noEmit                       # vitest 173＋tsc 0
```

进程内清洗代理 env（`http(s)_proxy` 清空、`no_proxy=localhost,127.0.0.1`）以避免系统代理干扰 loopback 测试。

## 仍待的真实环境验收门禁（需许可/资源，非代码缺项）

- 真浏览器/真桌面功能＋视觉验收（先经主人许可才开浏览器/真机）。
- 真音频唤醒/ASR/TTS/声纹＋权利干净中文唤醒模型选型（openWakeWord 权重 CC-BY-NC-SA **禁分发**）。
- 真 bge-m3 阈值实证校准（本地无模型，0.5 provisional）。
- 终端真 bwrap（Linux）沙箱运行。
- 24h soak 真执行＋签名/公证资源（macOS Developer ID／Windows 签名）。
- 轻量指标整棵进程树同口径实测。

## 微信激活门禁与云端 3D 资产（方案 C）

<p align="center">
  <img src="docs/assets/shibao-wechat-qr.png" alt="狮宝网络 公众号二维码" width="520">
</p>

**公众号「狮宝网络」（微信认证服务号）· 官网 https://lionbao.com · 微信小程序「狮子的宝」**

- 首次启动 `/hud/` 会弹出**不可跳过**的扫码激活门：微信扫码关注「狮宝网络」后自动激活（复用 lionbao.com 公开 B2 认证服务号接口，无需任何 AppSecret）。
- 激活记录 `{openid, sence_id, activated_at}` 用本机自动生成的 0600 密钥（`data/.wechat_gate_key`）做 HMAC-SHA256 签名后写入 `data/wechat_activation.json`（0600），手写假 JSON 无法绕过。未激活时 `/api/hud/*` 一律 403 `WECHAT_ACTIVATION_REQUIRED`，`/ws/hud` 以关闭码 4403 拒绝；`/hud/` 静态页、`/health/*`、`/login`、`/logout` 与 `/api/atlas/wechat/*` 保持放行以完成激活。
- 公开仓库仅内置 **1 个轻量演示模型**（工业离心泵）开箱即玩；其余 **6 个高精度模型**在激活后凭 openid 从 `ATLAS_ASSET_HUB_URL` 下载，sha256 校验通过后缓存至 `data/holo_cache/`，3D 全息画布立刻渲染。模型清单见 `services/hud/holo_catalog.json`。
- 运营 / 自托管可用极简云端资产分发服务（纯 stdlib）：

  ```bash
  python3 scripts/asset_hub_server.py --assets-dir /path/to/holo_samples --host 0.0.0.0 --port 8110
  # 可选加固（可叠加）：--openid-whitelist openids.txt ｜ --token-secret <secret> ｜ --verify-url <openid 校验接口>
  # 签发令牌：python3 scripts/asset_hub_server.py --assets-dir ... --token-secret <secret> --issue-token <openid>
  ```

- 相关环境变量见 `.env.example`：`ATLAS_WECHAT_GATE_ENABLED`（默认 `1`）、`ATLAS_LIONBAO_BASE`、`ATLAS_WECHAT_ACTIVATION_FILE`、`ATLAS_ASSET_HUB_URL`。
- 坦诚说明：激活**只解锁云端 3D 资产**，不提供免费大模型额度或 API Key；个人非商业使用免费，商用需另行授权。

## 许可

**PolyForm Noncommercial License 1.0.0**（见 [LICENSE](LICENSE)）：

- ✅ **允许**：个人学习、个人日常自用、研究、修改与非商业再分发。
- ❌ **禁止**：任何形式的商业用途（包括但不限于商业运营、SaaS 托管收费、集成至商业产品或企业内部商业化部署）。如需商业授权，请单独联系作者。

第三方组件许可证见各模块说明与 [跨平台研究](docs/CROSS-PLATFORM-RESEARCH.md)。本仓库**不捆绑第三方非授权模型权重或影视角色声音**。