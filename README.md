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
> Atlas 个人非商业免费使用（PolyForm Noncommercial 1.0.0）。首次启动打开 `/hud/`，完成欢迎、模型接入与真实回复验证，语音和个人微信按需配置。扫码关注「狮宝网络」可解锁**云端 3D 全息高精度模型库**（猛禽火箭发动机、航空涡扇、重型燃气轮机、四缸汽车发动机、六速变速箱、永磁同步电机 6 大高精度拆解模型，凭 openid 免费下载、即刻全息投影）；关注后在微信小程序「狮子的宝」完成一次点击，还可在设置向导领取 **$1 体验 Key** 并自动测连保存（每微信号限领 1 次，服务端验签发放）。也可以随时手动填入自己的大模型 API Key。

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

### 一键自签 HTTPS（局域网/裸 IP 录音必读）

浏览器只允许在**安全上下文**（HTTPS 或本机 `localhost`）里使用麦克风。手机/其他电脑通过局域网 IP 访问明文 HTTP 时无法录音，开源版内置零门槛解决方案：

```bash
bash install.sh --https        # 写入 ATLAS_TLS_SELF_SIGNED=1（也可手动在 jarvis.env 中设置）
systemctl --user restart jarvis-slim.service
```

- 启用后服务自动以 `https://<主机IP>:8109/hud/` 启动：首次运行自动生成（之后复用）**10 年期 ECDSA 自签证书** `data/tls/atlas-cert.pem` + `0600` 私钥 `atlas-key.pem`，SAN 自动包含 `localhost`、`127.0.0.1`、`::1` 与本机局域网 IP；换网段后证书不覆盖新 IP 时会自动重新生成。
- 首次打开浏览器会提示证书不受信任：选择「高级 → 继续访问」即可正常录音；想消除提示，把 `atlas-cert.pem` 安装进系统/浏览器信任库。
- 额外域名或固定 IP：`ATLAS_TLS_EXTRA_HOSTS=192.168.1.50,atlas.example.com`；已有正式证书可直接 `ATLAS_TLS_CERT` + `ATLAS_TLS_KEY`（优先于自签）。
- 不开 HTTPS 也可以：在部署主机本机用 `http://localhost:8109/hud/`，或挂任意 HTTPS 域名反向代理。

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

- 公众号入口提供扫码激活，默认仅在解锁云端资产时使用；设置 `ATLAS_WECHAT_REQUIRE_HUD=1` 可恢复全局激活门：微信扫码关注「狮宝网络」后自动激活（复用 lionbao.com 公开 B2 认证服务号接口，无需任何 AppSecret）。
- **双协议扫码 + 智能兜底**：`ATLAS_WECHAT_AUTH_PROVIDER=auto`（默认）优先走 `ai.lionbao.com` 扫码登录（`/api/login/qr` + `/api/login/check`，激活后带回微信昵称与头像）；上游超时、报错或返回 `ticket=undefined` / `ticket=null` / `ticket=&` / 空 `ticket=` 坏二维码时**严格拦截并自动无缝降级**到 `lionbao.com` B2 取码。也可强制 `ai_lionbao` 或 `lionbao_b2`。`/api/atlas/wechat/status` 支持显式 `provider`，或按 `sence_id` 格式自动路由（纯数字 → B2，非纯数字 → ai.lionbao）；`/api/atlas/wechat/me` 返回 `provider` / `nickname` / `avatar`（未提供时为空字符串），HUD 顶栏与品牌卡展示圆角头像 + 昵称。
- 激活记录 `{openid, sence_id, provider, nickname, avatar, activated_at}` 用本机自动生成的 0600 密钥（`data/.wechat_gate_key`）做 HMAC-SHA256 签名后**原子写入** `data/wechat_activation.json`（0600）；`nickname` / `avatar` 一并纳入签名防篡改，兼容读取旧版无昵称/头像的激活记录，手写假 JSON 无法绕过。启用全局激活门后，未激活时 `/api/hud/*` 一律 403 `WECHAT_ACTIVATION_REQUIRED`，`/ws/hud` 以关闭码 4403 拒绝；`/hud/` 静态页、`/health/*`、`/login`、`/logout` 与 `/api/atlas/wechat/*` 保持放行以完成激活。
- 公开仓库仅内置 **1 个轻量演示模型**（工业离心泵）开箱即玩；其余 **6 个高精度模型**在激活后凭 openid 从 `ATLAS_ASSET_HUB_URL` 下载，sha256 校验通过后缓存至 `data/holo_cache/`，3D 全息画布立刻渲染。模型清单见 `services/hud/holo_catalog.json`。
- 运营 / 自托管可用极简云端资产分发服务（纯 stdlib）：

  ```bash
  python3 scripts/asset_hub_server.py --assets-dir /path/to/holo_samples --host 0.0.0.0 --port 8110
  # 可选加固（可叠加）：--openid-whitelist openids.txt ｜ --token-secret <secret> ｜ --verify-url <openid 校验接口>
  # 签发令牌：python3 scripts/asset_hub_server.py --assets-dir ... --token-secret <secret> --issue-token <openid>
  ```

- 相关环境变量见 `.env.example`：`ATLAS_WECHAT_GATE_ENABLED`（默认 `1`）、`ATLAS_WECHAT_AUTH_PROVIDER`（`auto` / `ai_lionbao` / `lionbao_b2`，默认 `auto`）、`ATLAS_AI_LIONBAO_BASE`（默认 `https://ai.lionbao.com`）、`ATLAS_LIONBAO_BASE`、`ATLAS_WECHAT_ACTIVATION_FILE`、`ATLAS_ASSET_HUB_URL`、`ATLAS_TRIAL_STATUS_URL`、`ATLAS_TRIAL_CLAIM_URL`。
- **$1 体验 Key 领取**：关注「狮宝网络」后，在微信小程序「狮子的宝」完成一次点击，即可在设置向导「$1 体验 Key」页一键领取并自动配置。领取完全由服务端验证：身份只来自本机 HMAC 验签的激活记录，浏览器提交的任何 openid/Key/额度一律忽略；上游未上线时诚实降级为手动填 Key。站长接入契约、幂等防刷（1 openid 限领 1 次、$1 限额）与部署命令见 [LIONBAO-TRIAL-INTEGRATION.md](docs/LIONBAO-TRIAL-INTEGRATION.md)，参考发放器为 `scripts/trial_issuer_example.py`（纯 stdlib + SQLite 账本，`--self-test` 自检）。
- 坦诚说明：激活解锁云端 3D 资产；$1 体验 Key 需额外完成小程序点击后由服务端限量发放，不是无限免费额度。个人非商业使用免费，商用需另行授权。

## 许可

**PolyForm Noncommercial License 1.0.0**（见 [LICENSE](LICENSE)）：

- ✅ **允许**：个人学习、个人日常自用、研究、修改与非商业再分发。
- ❌ **禁止**：任何形式的商业用途（包括但不限于商业运营、SaaS 托管收费、集成至商业产品或企业内部商业化部署）。如需商业授权，请单独联系作者。

第三方组件许可证见各模块说明与 [跨平台研究](docs/CROSS-PLATFORM-RESEARCH.md)。本仓库**不捆绑第三方非授权模型权重或影视角色声音**。

## 首次设置（Slim HUD）

打开 `/hud/` 可完成六屏设置，菜单「设置 · 大脑、语音与微信」可重新进入。

- 先测试并保存模型，再发送第一句话。模型测试区分对话与工具调用能力。保存前会重新验证，失败保留旧配置。
- 新用户的模型、设置进度与个人微信授权保存在 `data/setup.json`，文件从创建起为 0600。服务重启后读取；部署环境显式提供 `LLM_API_KEY` 时以环境为准，网页不覆盖。
- 麦克风由明确的语音按钮申请。HTTPS 或本机 localhost 下可试音、试喊「贾维斯 / Jarvis」，声纹录入及删除复用已有服务端回执。局域网明文 HTTP 无法录音时，运行 `bash install.sh --https`（或设 `ATLAS_TLS_SELF_SIGNED=1`）改用 `https://` 打开即可，详见上文「一键自签 HTTPS」。云端 ASR/TTS 可能处理音频。第 4 步提供多音色卡片（Edge 免费开箱 / 通义百炼 / OpenAI 兼容），点卡片即保存，点播放键现场试听；HUD 菜单「播报音色」可随时切换。
- 微信第 5 步自动检测本机官方客户端（Windows / macOS / Linux，含 AT-SPI2 登录态识别；无桌面服务器诚实提示），可一键拉起官方微信扫码登录。开启发送、加好友、通话等写权限前**必须勾选确认风控与封号风险告知**（后端强制校验，未确认返回 400）：Atlas 只通过系统官方辅助功能模拟人工操作，不修改客户端、不注入内存，但高频批量操作仍可能触发风控，建议低频自用或小号测试。读取、发送、加好友、拨号分别授权，默认关闭；外发逐次确认；非交互桥接遇到需确认的操作返回拒绝。远程桥接收在「高级选项」折叠面板，更换连接方式会撤销原授权。
- 「$1 体验 Key」页提供三步领取：① 微信扫码关注「狮宝网络」（直接调起扫码门）→ ② 小程序「狮子的宝」完成一次点击 → ③ 一键领取并自动配置。状态实时来自 `/api/hud/setup/trial/status`；领取由服务端验证、测连后原子保存，浏览器不提交额度或密钥，手动填 Key 始终并行可用。
- 向导报告助手文件/桥接地址配置情况，尚不验证真实微信登录账号；真实语音、播报与微信设备应按实际回执验收。

回归测试 `python -m pytest tests/modules/hud -o addopts=""`。新安装应完成真实文字对话，重启后仍可使用；自检不向微信联系人发送消息。
