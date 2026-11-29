# atlas-workbench（web/）

Atlas OS 2.6.6 Linux 原生重写的浏览器工作台：React 19 + Vite 6 + TypeScript + vitest。
本目录由 Wave 1 web（UI）工作流独占；后端契约见 `../contracts/`（冻结），集成令见 `../docs/INTEGRATION-WAVE.md`。
**UI 不自创后端协议**：所有请求路径与 DTO 均来自冻结契约或已存在的属主服务 API；缺口在下方 [Deferred](#deferred缺口不伪造后端能力) 明示。

## 快速开始

```bash
cd web
npm install          # 依赖隔离在 web/node_modules，零花费，无新增依赖
npm run dev          # http://127.0.0.1:5173（默认 mock 模式，不请求后端）
npm test             # vitest run（28 文件 173 用例，进程内 mock，不监听端口）
npm run build        # tsc --noEmit && vite build
```

参考资产 `web/assets/`、`web/UI3.html` 为 gitignored 只读参考，不参与 workbench 构建；
IdePanel 保持自绘 textarea 编辑器，未引入 monaco 等重型依赖。

## Transport 切换（mock / http / legacy）

配置来自 `.env`（真实值不提交；`.env.example` 只有空模板）或构建期环境变量：

| 变量 | 取值 | 说明 |
|---|---|---|
| `VITE_API_MODE` | `mock`（默认）/ `http` / `legacy` | 未知值回退 mock，不会静默连真实后端 |
| `VITE_API_BASE_URL` | 如 `http://127.0.0.1:18100` | gateway base URL；留空 = 同源（gateway 静态托管 UI 时） |
| `VITE_API_BASE` | 同上 | 等价别名；`VITE_API_BASE_URL` 优先；尾部斜杠自动去除 |

- **mock**：`src/api/mock/server.ts` 进程内契约 fake，发出真实 SSE 字节（含断线、410 重放过期、背压场景），供 vitest 与离线 dev。不请求任何网络。
- **http**：`HttpTransport(baseUrl)` + `WorkbenchClient`，走 `/api/v1` 契约路由与契约文档化的 `/internal/v1/*` 属主路由（经 gateway；见下方集成注意）。认证由 gateway 负责（`credentials: 'include'`），UI 不持有、不显示、不保存任何凭据/SecretRef。默认 `fetchImpl` 用箭头包装 `(input, init) => fetch(input, init)` 保证自由调用（this===undefined）——裸 fetch 引用经 `this.fetchImpl()` 方法调用会触发浏览器 "Illegal invocation"（真实浏览器验收发现，已修并加 this 校验回归测试；注入 vi.fn() 的 mock 测试不校验 this，抓不到此类 bug）。
- **legacy**：`HttpTransport(baseUrl)` + `LegacyClient`（`src/api/legacy.ts`），按 `contracts/compatibility.md` 消费 M1 形状：`/status`、`/api/config`、`/api/sessions`、`/api/sessions/{sid}/messages`、`/api/tools`、`/api/memory/search`、`POST /api/chat` SSE。

切换后侧栏环境行显示当前模式；设置抽屉显示 gateway 版本与重放窗口。

### legacy 兼容语义（与 v1 的差异，均为契约规定）

- legacy 无 `run_id`、Last-Event-ID、取消、恢复、审批 —— 这些只在 `/api/v1` 提供。UI 相应隐藏/禁用入口并标注原因。
- SSE 映射：`session`→会话绑定；`delta{text}`→正文增量；`tool_call{name,args,id}` / `tool_result{name,result,id}`→工具事件（result 为 ≤3000 字符文本投影，`effect.outcome=unknown`，不解析 `ERROR:` 前缀）；`compact{summary,compact_at}`→压缩摘要（legacy `compact_at` 是 token 阈值，投影用接收时间仅供显示）；`error{stage,message}`→结构化失败；`done`→终态。
- **error 先到则保持 failed**：legacy 失败流程也可能发 `done`，适配层不复制这种含混语义（compatibility.md 要求保留或版本化说明，此处选择前者）。
- `POST /api/chat` 非幂等：done 前断线**不自动重连**，报错并提示刷新会话历史；done 后以服务端 `GET messages` 为准。
- 空 message：legacy 返回 HTTP 200 `{error:"message 为空"}`，原样透出（v1 模式则是 400 `VALIDATION_FAILED`）。
- `reasoning` / `run` 等 M1 additive 事件被忽略：原始 reasoning 永不外显（G0 决策 #3）。
- 时间线信封是**本地投影**（`evt_legacy_*`、`persistence=transient`），不是服务端 durable 事件；时间线头部标注「legacy 本地投影 · 无重放」。
- `/status`→`ServiceStatus` 投影（`schema_version:'legacy'`、重放窗口 0）；`/api/config`→单模型目录投影（provider `legacy`，`max_output_tokens` 取 `reserved_output`，`base_url` 不显示）；`/api/tools`→仅 name/description 表，不伪造风险/审批/幂等字段；`/api/memory/search`→纯文本 hits，无 memory_id/revision，遗忘/候选入口隐藏。

## 契约符合性（http/mock 模式）

### Run 与 SSE（contracts/events.md、run-model.md）

| 契约点 | 实现 |
|---|---|
| `POST /api/v1/runs`（RunSpec 1.0 + Idempotency-Key + X-Request-ID） | `WorkbenchClient.createRun`；预算/工具策略/feature flags 按 schema 填写 |
| `POST /api/v1/runs/{id}/children` | 员工面板派单；子 run 继承 session，parent_run_id 指向根 |
| `GET /api/v1/runs/{id}` 快照 | 终态后读取 RunResult；子 run 状态刷新 |
| `POST /api/v1/runs/{id}/cancel` `{reason,deadline_at}` | Composer/运行栏/看板/子 run 停止；终态后 409 `RUN_NOT_CANCELLABLE` 透出 |
| `GET /api/v1/runs/{id}/events` SSE | `streamRunEvents`：Last-Event-ID Header + `after_seq` 同位置双通道 |
| 事件类型 | `run.queued/started/output.delta/message.completed/tool.call/tool.result/compacted/approval.required/cancel_requested/child.cancel_requested/recovered/succeeded/failed/cancelled` + `stream.heartbeat/backpressure` 全部按 `RunEventPayloadMap` 消费 |
| `run.output.delta` | 只把 `content_delta` 拼入正文；`reasoning_content_delta` 不外显（时间线仅提示收到内部增量） |
| 410 `REPLAY_EXPIRED` | 读快照 → `after_seq=last_seq` 重连，不从 0 盲放；快照终态则停止 |
| 409 `CONFLICT`（Last-Event-ID 不匹配） | 非重试错误，直接上报 |
| `stream.backpressure` | 立即按 Last-Event-ID 重连（有界 3 次），连接状态提示「背压」 |
| heartbeat | transient、无 SSE `id:`，不推进游标/Last-Event-ID |
| 去重与顺序 | `event_id` 去重 + durable `seq` 单调过滤；`schema_version≠1` 拒绝（`SCHEMA_VERSION_UNSUPPORTED`）；`run_id` 不匹配拒绝；SSE id 与信封 event_id 一致性校验 |
| 重试预算 | 指数退避 100/200/400ms + 抖动，最多 3 次额外尝试；429 遵循 Retry-After；非幂等写不自动重试 |
| 错误包络 | 非 2xx 统一 `{error:{code,message,retryable,request_id,…}}` → `ApiError` |

### 审批（contracts/tools-artifacts.md、G0 决策 #6）

- `run.approval.required` → ApprovalDialog：展示工具名、完整参数、`call_id`、**完整 64 位 `action_sha256`**、过期时间（秒级倒计时，过期禁用批准）。
- 批准 = `POST /api/v1/tool-approvals/{id}:approve`，拒绝 = `:deny`；文案与行为均为**真人单次批准**：只授权与哈希一致的一次调用，参数/路径/workspace 变化即 `APPROVAL_INVALID`；busy 期间按钮禁用防重复提交。
- 弹窗可「最小化，稍后审批」→ 悬浮 pill 召回；run 保持 `waiting_approval`，不绕过审批。
- 拒绝后 run 走 `cancel_requested → cancelled`，不执行原调用。

### Workspace 文件（IDE）

- `GET /internal/v1/workspaces/{ws}/files/{path}`（元数据）+ `?content=true`（正文）。
- `PUT` 携带强 ETag `If-Match: "<revision>-<sha256>"`；409 `REVISION_CONFLICT` → 重读最新版本 → 冲突对话框（保留我的未保存版本 / 载入最新），**无强制覆盖**。
- 状态栏显示 revision 与 If-Match；mock 提供「模拟外部写入」演示冲突（仅 mock 模式可见）。

### 终端（**契约假设**，backend HTTP face 尚未接线）

backend 还没有 terminal HTTP face，`contracts/` 里也没有这一面，所以这里**只钉住 UI 与 client/mock 共同遵守的契约**（不改 backend/contracts），并在未接线时诚实降级：

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| POST | `/internal/v1/terminal/sessions` | `{workspace_id, shell?}` | `TerminalSession{session_id,workspace_id,shell,state,created_at}` |
| POST | `…/sessions/{id}/write` | `{data:string}` | 2xx（body 忽略） |
| GET | `…/sessions/{id}/read?cursor=<n>` | — | `TerminalReadResult{session_id,output,next_cursor,state,exited,exit_code}` |
| DELETE | `…/sessions/{id}` | — | 204 |

- **read 二选一语义**：不带 `cursor` = 当前输出尾部**快照**（替换面板输出）；带 `cursor=N` = 只返回 N 之后的**增量**（面板追加）。`next_cursor` 缺失 = 属主未声明游标，下轮不带 cursor。
- **字段诚实约定**：缺 `shell`/`state`/`created_at` 显示「未声明」；`exited`/`exit_code` 缺失为 `null`（不按输出猜进程状态）；缺 `session_id` 的创建响应视为契约不符 → client 报错，不伪造 id 去拼后续路径。
- **未接线降级**：属主路由不存在（404/405/501）→ 面板显示「**终端 API 未接线**：HTTP 404 …」，会话栏保持「无终端会话」、输出区不渲染任何行，**绝不伪造终端输出**；其他失败按契约错误透出并保留上一次真实输出。
- **mock**：`MockTransport` 提供同契约的进程内假终端（会话表 + 输出 buffer + 游标），**从不 spawn 进程**；写入只回显 `$ <input>` 与一行 `[mock] 未执行真实 shell：…`，输出显式带 `[mock]` 前缀，UI 同时标注「契约 mock · 不执行 shell」。
- **additive**：IDE 文件编辑（读取/ETag 条件写/409 合并）与原有「本地 mock 命令」（折叠在 `本地 mock 命令` 里，仍不执行 shell）全部保留；终端会话区只是新增的第三块。

### 员工卡片（services/employees M2 面）

- 卡片清单：`GET /api/v1/employees/cards`（属主裸数组 / `{cards:[…]}` 都兼容），面板逐行显示 name/role/model_ref/status/skills/kind/current_run_id/updated_at。
- **诚实回退**：`normalizeEmployeeCards` 在 API 边界丢弃缺 `employee_id` 的条目、把词表外 status 归一为 `unknown`、把 epoch 秒换算成 ISO（越界 = null），缺 name 用 `employee_id` 作身份回填。面板对缺失字段显示「模型未声明 / 角色未声明 / 技能未声明 / 更新时间未声明」，**不补默认模型、不把未声明状态猜成 active**。
- **接线状态**：gateway 目前**未代理** employees 前缀（`services/gateway/v1.py` 无该路由，见下「Deferred 1」），因此 HTTP 模式会 404 → 面板显示「员工卡片 API 未接线：…」，并明确 fixture roster 只是本地派单示例。
- 派单仍是真实接线：`POST /api/v1/runs/{parent}/children`；卡片上的「N 个子 run」与状态由真实子 run 快照推导。

### 记忆（contracts/memory.md + services/memory M2 候选面）

- 召回：`POST /internal/v1/memories:search`（keyword/semantic/hybrid，limit≤50，失败不回退「最近 N 条」）。
- 遗忘：`DELETE /internal/v1/memories/{id}` + `If-Match` revision（覆盖记录/FTS/向量）；两段确认防误删；revision 不匹配 409 透出。
- 候选（G0：自动记忆先入候选）：`GET/POST /internal/v1/memory-candidates`、`PATCH {id}`（更正，If-Match）、`POST {id}:approve`（采纳为 MemoryRecord，可选 visibility）、`POST {id}:reject`、`DELETE {id}`。**这些路由来自 services/memory 已提交的 M2 API 面（additive，未写入冻结 contracts/memory.md）**；gateway 未挂载时面板单独降级显示「候选 API 未接线」，不影响主流程。
- embedding profile：`GET /internal/v1/embedding-profiles`，面板展示不可变 profile 定义（model/dimensions/distance），不再硬编码。
- 候选状态：列表既有 `proposed/promoted/rejected` 徽章，也有「待确认 X · 已采纳 Y · 已拒绝 Z」计数；词表外状态不归类、显示「未知状态」。
- 召回结果的诚实回退：`kind`/`memory_id`/`revision`/`score`/`text` 缺失时显示「未声明类型（…）/ memory_id 未声明 / revision 未声明 / score 未声明 /（属主未返回 text）」，**不用 0、0.0 或编造 ID 占位**；memory_id 缺失时遗忘按钮 fail-closed 禁用。
- 情绪状态：`GET /internal/v1/emotion-state`（ADDITIVE-WAVE1 的 emotion-genome 面）只读投影。`values` 是惰性衰减后的读值、`stored_values` 是最近一次显式调整的落盘值（两者分开显示，衰减不落盘）；缺失维度不补基线、越界或非数值维度在边界丢弃，面板只显示属主返回的 0–1 维度数量。gateway 未代理该路由时显示「情绪状态不可用：…」，**不回退成本地编造的激素数值**。

### 模型 / 工具 / 状态

- 模型目录：`GET /internal/v1/models`（ModelCatalogEntry），按 provider 分组；effort 只请求供应商显式能力；`reasoning.raw_internal` 状态来自 `/api/v1/status` feature flags。
- 工具注册表：`GET /internal/v1/tools`（ToolSpec：owner/risk/approval/idempotency/timeout）。
- 状态：`GET /api/v1/status`（version/schema_version/replay_window_seconds/replay_capacity/feature_flags）。
- 产物预览：`POST /api/v1/artifacts/{id}/preview` 短时授权；HTML 走 `sandbox=""` 无脚本 iframe + `referrerPolicy=no-referrer`；下载按钮禁用（download API 未接，见 deferred）。

## 面板接线状态

| 面板 | 真实接线 | 本地 fixture / 降级 |
|---|---|---|
| 对话 | run 创建/SSE/审批/取消/压缩摘要/终态快照/预览授权 | — |
| 任务看板 | run 卡（根 run + 子 run）状态来自快照，取消走契约 cancel；durable seq 指标 | 任务卡 CRUD 无契约（deferred），lane 移动仅本地 |
| 记忆 | 召回/遗忘/候选全流程 + embedding profiles + 情绪状态只读投影 | legacy 模式纯文本投影；emotion-state 未代理时显示「不可用」 |
| 员工 | 卡片清单 = `GET /api/v1/employees/cards`；派单 = `POST …/children`；卡片状态由真实子 run 快照推导；子 run 数统计 | legacy/未接线时卡片区如实报错或降级；本地 roster 明确标注 fixture；卡片写入（POST/PATCH/DELETE）deferred |
| 技能与 MCP | 状态灯来自 `/api/v1/status` + 启动探测（gateway/目录/注册表/flag）；ToolSpec 表真实 | 技能开关仅本地；MCP 连接灯恒灰「无契约路由」，不伪造连接 |
| 模型 | catalog + provider 分组 + effort + raw_internal flag | legacy 单模型投影并标注 |
| IDE | 文件读取/ETag 条件写/409 合并；终端会话面按契约假设接线（新建/写入/增量读取/关闭，mock 与 client 同契约） | 文件树是 fixture 路径（目录索引 deferred）；**终端 HTTP face backend 尚未接线** → http 模式 404 时显示「终端 API 未接线」且无假输出；本地 mock 命令不执行 shell；legacy 模式整面板降级说明 |
| 设置 / onboarding | 「接入大脑」= `POST /internal/v1/model/test-connection`（BYO base_url/model/api_key → ok/chat_ok/tools_ok/model/latency_ms/error?）；chat/tools 徽章逐项按属主原值渲染 | legacy 模式降级说明；http 模式若该 POST 未被 gateway 代理则如实透出契约错误（见 Deferred 12），不伪造测试成功 |

### 设置 / onboarding（接入大脑 · BYO）

开源目标「每台机器都可配置」：任何一台机器填入自己的 LLM 端点即可验证能否接入大脑。

| 项 | 内容 |
|---|---|
| 路由 | `POST /internal/v1/model/test-connection` |
| 请求 | `{base_url, api_key, model}`（三项必填；base_url 必须是 http(s) URL，本地先校验） |
| 响应 | `{ok, chat_ok, tools_ok, model, latency_ms, error?}` |
| UI | 侧栏「设置」/ 顶栏齿轮 → 设置页；`base_url`、`模型 id`、`API key`（password）输入 + 「测试连接」 |

- **诚实渲染**：连接 = `ok`、聊天 = `chat_ok`、工具 = `tools_ok`，各自 `true/false/null` → 「连通/未连通」「支持/不支持/未声明」；`latency_ms`/`model` 按响应原值显示（缺失 = 未声明），`error` 原文用 `role="alert"` 透出。缺失字段在 `normalizeModelConnection` 归一化为 `null`，**绝不把缺省当成功**，`tools_ok=false` 时明确标注「工具调用不支持」，不伪造 agent 工具环可用。
- **密钥边界（BYO）**：`api_key` 只随本次测试请求发出，页面不写入 localStorage / 文件、不回显，结果里也没有回写；请求失败清空上一次结果，避免旧成功徽章冒充本次连接。
- **语音可选**：设置页明确说明「不接语音也能完成接入大脑」；voice 面板仍是只读投影，不打开设备。
- **mock 场景**（`MockTransport`，契约测试用）：`base_url` 含 `no-tools` → `ok/chat_ok=true, tools_ok=false`；含 `unreachable` → `ok=false` + `error`；其余 → 全通过。mock 不出网、不校验真实密钥。

## Deferred（缺口，不伪造后端能力）

1. **员工卡片写入 / gateway 代理缺口**：UI 已按属主形状消费 `GET /api/v1/employees/cards`（只读清单），但 gateway 路由清单里仍**没有 employees 前缀**（`services/gateway/v1.py`）→ HTTP 模式 404，面板据此显示「未接线」。卡片写入（POST/PATCH/DELETE）与 chat/dispatch 同属该前缀，同样 deferred；派单仍走契约 children 路由。
2. **memory emotion-state 代理缺口**：`GET /internal/v1/emotion-state` 属 memory 属主 ADDITIVE-WAVE1 扩展面，gateway README 第 6 条明确「personality/emotion/internal-calls 未代理」→ 面板显示「情绪状态不可用」，不伪造激素值。
3. **后台任务 CRUD / scheduler**：`/api/v1/scheduler/*`（M2）同上未接 → 看板任务卡仅本地状态；run 卡真实。
4. **skills/MCP 注册与连接状态**：skills 服务无 HTTP router，MCP router 是进程内对象；冻结契约未定义 registry/status 路由 → 状态灯只反映可证实信号，MCP 恒灰。
5. **IDE 目录树**：契约只有 per-file 路由，结构化 `entries/cursor` 目录索引未定义 → fixture 路径 + 面板内注明。
6. **子 run 独立 SSE**：子 run 状态走 `GET` 快照刷新（派单后/父终态后/手动），未对每个子 run 开事件流；子 run 的审批事件不会弹出（其审批需后续接流或快照面补齐）。
7. **Artifact 下载**：`POST /api/v1/artifacts/{id}/download` 未接，下载按钮禁用。
8. **检查点恢复 UI**：`client.recoverRun`（If-Match last_seq）已实现，但 mock 仅保留终态、无可恢复检查点场景，设置抽屉按钮禁用。
9. **legacy 模式**：无取消/重连/审批/子 run/卡片/候选/情绪状态 API（契约规定，非实现缺口）。
10. **语音/桌面/企微**：feature flag 关闭，入口仅信息架构占位（G0 范围外本轮不做）。
11. **终端 HTTP face（本轮新增，backend 未接线）**：`/internal/v1/terminal/sessions*` 是 UI 侧的**契约假设**（见上方「终端」），backend 尚未实现、`contracts/` 也未定义、本轮未改 backend/contracts。HTTP 模式创建会话会 404 → 面板显示「终端 API 未接线」；mock 模式走进程内契约 fake（不执行 shell）。接 backend 时按该表实现即可，UI/client/mock 已同契约。
12. **模型连接测试路由的 gateway 代理**：设置页消费 `POST /internal/v1/model/test-connection`（本轮按给定契约在 UI/client/mock 侧落地，**未改 backend/contracts**）。gateway 目前只代理 `GET /internal/v1/models`，尚未挂载该 POST → http 模式会收到 404，面板如实透出契约错误、不伪造连接成功；mock 模式可完整验证成功 / 工具不支持 / 失败三种结论。

### 给 gateway 工作流的集成注意（已对照 services/gateway 实测核对）

- gateway（Wave 1 并行建造）已暴露 UI 所需的全部路由：`/api/v1/runs*`、`/api/v1/tool-approvals/{id}:approve|deny`、`/api/v1/artifacts/{id}/preview|download`、`/api/v1/status`、`/internal/v1/models|tools|memories:search|embedding-profiles` 别名、`/api/v1/memories` CRUD + `:forget`、`/internal/v1/workspaces/{ws}/files/{path}` GET/PUT/PATCH/DELETE，以及 legacy 反向代理（/status /api/config /api/chat /api/sessions /api/sessions/{sid}/messages /api/memory/search /api/compact /api/tools）。
- **上轮缺口已闭合**：第二轮核对时 gateway 已补挂 `/api/v1/memory-candidates*` 与 `/internal/v1/memory-candidates*`（memory 属主服务实现），候选面板全功能。
- **本轮仍未代理（UI 已如实降级，不阻塞验收）**：`/api/v1/employees/cards`（属主 M2 面，gateway 无 employees 前缀）与 `/internal/v1/emotion-state`（gateway README 第 6 条明确未代理）。验收时 curl 这两条得到 404 属预期，面板会显示「未接线 / 不可用」而不是空表或假数据。
- **新增终端契约假设**：`/internal/v1/terminal/sessions*` 是本轮 UI 侧钉住的契约（backend 尚未实现、gateway 路由清单里没有该前缀），HTTP 模式 404 属预期 → IDE 面板显示「终端 API 未接线」且不渲染假输出；接 backend 时按上方「终端」表实现即可。
- gateway 默认租户 `ws_019b0000-0000-7000-8000-000000000002` / `usr_019b0000-0000-7000-8000-000000000005` 与 UI 常量一致；principal/workspace 由 gateway 认证绑定（正文声明会被服务端覆盖/校验），UI 不发送内部身份头。
- `WORKSPACE_ID`/`PRINCIPAL` 常量（`src/api/client.ts`）是开发期单租户占位，与 gateway 默认配置对齐；多租户部署时以 gateway 认证结果为准。
- **UI 不消费 runs 列表 / memory 列表路由**：gateway 无 `GET /api/v1/runs`（列表）与 `/api/v1/memory/records`；任务看板 run 卡状态来自 `GET /api/v1/runs/{id}` 快照 + 本地派单记录，记忆面板走 `POST …/memories:search`。验收时若 curl 这两个路径得到 405/404，与 UI 无关。

## 真实数据形状适配（第二轮浏览器验收回归）

真实 gateway 透传属主形状，**列表信封不统一**；mock fixtures 曾是裸数组，导致 vitest 全绿但真实浏览器白屏（`b.map is not a function`）。修复原则：**在 API 边界统一归一化（`src/api/normalize.ts`），渲染层 `.map` 永不接触非数组**。

| 路由 | 真实形状（curl 实测 + 属主源码核对） | UI 适配 |
|---|---|---|
| `GET /internal/v1/models` | **`{"data":[{"id":"dumate-lite"},…]}`** 信封，最小条目 | `normalizeModelCatalog` 解包 `data`；`id`→`name`；未知字段诚实留空（capabilities/efforts=`[]`、窗口=0→面板显示「未知」），`available` 缺省 true（目录已列出视为可选），**不伪造能力** |
| `GET /internal/v1/tools` | **`{"tools":[ToolSpec…]}`** 信封 | `unwrapList(…, 'tools')` |
| `GET /api/sessions`、`…/messages` | 裸数组（legacy 代理逐字透传 M1） | 直通 + `Array.isArray` 防御 |
| `POST …/memories:search` | `{query,mode,embedding_profile_id,hits}` | `hits` 数组防御 |
| `GET …/memory-candidates`、`…/embedding-profiles` | `{candidates:[…]}`、`{profiles:[…]}` | 解包 + 数组防御 |
| `GET /api/v1/employees/cards` | 属主回裸数组（`list[dict]`，updated_at=epoch 秒）；缺字段最小条目真实存在 | `normalizeEmployeeCards` 兼容裸数组/`{cards:[…]}`；epoch→ISO、词表外 status→`unknown`、缺 id 丢弃，面板显示「未声明」 |
| `GET /internal/v1/emotion-state` | `{values,stored_values,changed_at,seconds_since_change,baseline,decay_half_life_seconds}` | `normalizeEmotionState` 只保留 0–1 有限维度（不夹取/不补基线），缺失字段 null |
| `POST /api/v1/runs` | 202 `{run_id,events_url}`（幂等 in-flight 时 `{status,run_id}`） | 只读 `run_id`，兼容 |
| `GET /api/v1/runs/{id}` | 契约 RunResult 快照 | 原样消费 |
| `GET /api/v1/status` | ServiceStatus + 附加 `upstreams` | 原样消费（附加字段忽略） |

**契约冲突（报告主 agent 裁决，UI 不擅自改 gateway）**：
1. `contracts/run-model.md` 要求 `GET /internal/v1/models` 返回「模型、能力、限制」；真实 model 属主只给 `{"data":[{"id"}]}`（无 capabilities/limits，信封）。契约赢 → model/gateway 属主应投影完整目录；UI 已兼容两种形状并诚实显示未知字段。
2. `contracts/tools-artifacts.md` 的 `GET /internal/v1/tools`「返回 ToolSpec」未明确信封；真实属主返回 `{"tools":[…]}`，mock/契约目标用裸数组。UI 两种都接受；建议属主统一为契约裸数组或契约 additive 明确信封。

## 测试与构建

- `npx vitest run`：**28 文件 173 用例全绿**。全部走进程内 mock/fake transport，**不监听任何端口**（天然满足 ephemeral 端口纪律，无并发撞端口面）。
  - `api/sse.test.ts`（6）：SSE 解析/拆包/CRLF/多行 data/heartbeat 无 id/abort。
  - `api/transport.test.ts`（6）：base URL/错误包络/Retry-After/204/SSE Accept/**默认 fetch this 绑定**（校验 this 的 guard 作默认 fetch，钉住浏览器 Illegal invocation 回归；先红后绿）。
  - `api/config.test.ts`（7）：三模式切换/base 别名/未知值回退。
  - `api/client.test.ts`（8）：全链路审批、Last-Event-ID 重连去重、410 快照恢复、背压重连、取消与 409、heartbeat 游标、[fail] 终态、children、schema_version 拒绝。
  - `api/legacy.test.ts`（8）：ok/tool/fail/compact/drop/空 message/reasoning 忽略/legacy 投影。
  - `api/memory.test.ts`（6）：召回/遗忘/If-Match 409/候选更正采纳拒绝/候选遗忘/profiles。
  - `api/gateway-shapes.test.tsx`（6）：**真实 gateway 形状回归**（models={data:[{id}]}、tools={tools:[…]} 信封；先红后绿，修前复现 `models.map is not a function` 白屏）+ unwrapList/normalizeModelCatalog 单元 + http 模式 App 渲染/发任务流式到终态。
  - `workbench.test.tsx`（6）：审批哈希→批准→预览、拒绝→取消、最小化→员工派单→子 run、看板取消、记忆遗忘+采纳、IDE 409 合并。
  - `employees.test.tsx`（6）：卡片清单（name/role/model_ref/status/在岗计数）、最小条目诚实回退、API 未接线报错不伪造、失败后刷新恢复、空 roster 空态、legacy 降级。
  - `memory.test.tsx`（7）：召回+候选计数+情绪状态维度、情绪 API 不可用、0 维度空态、候选 promoted/rejected 计数与徽章、召回空结果、召回字段缺失诚实回退（含遗忘按钮 fail-closed）、legacy 降级。
  - `api/employees.test.ts`（6）：`normalizeEmployeeCards`（裸数组/信封/奇异形状/epoch/词表外 status/最小条目）与 `normalizeEmotionState`（越界维度丢弃/非对象 payload/缺失字段 null）。
  - `legacy-ui.test.tsx`（3）：legacy 聊天/失败/面板降级。
  - `terminal.test.tsx`（3）：IDE 终端面板渲染（编辑器保留 + 会话栏/输出/输入）、mock 契约往返（新建→写入→输出尾部→关闭）、**http 模式 404 如实显示「终端 API 未接线」且不渲染任何伪造输出**。
  - `api/terminal.test.ts`（4）：终端契约往返（尾部快照 / cursor 增量 / 关闭后 404）、exit 后状态与 409、创建响应缺 session_id 拒绝、`normalizeTerminal*` 缺字段落空/null。
  - `settings.test.tsx`（9）：设置页渲染（侧栏/顶栏导航、BYO 与语音可选说明、未测试空态）、测试连接成功（chat/tools 徽章 + latency/model + api_key 不回显）、工具不支持（chat 支持 / tools 不支持）、属主 `ok=false`+error、请求非 2xx、属主未声明字段（逐项「未声明」不伪造成功）、base_url 本地校验、legacy 降级。
- `npx tsc --noEmit`：通过（strict + noUnusedLocals/Parameters）。
- **部署构建必须 http 模式**（默认无 .env 时是 mock，曾导致部署错版）：
  ```powershell
  $env:VITE_API_MODE='http'; $env:VITE_API_BASE_URL=''; npx vite build
  ```
  留空 base = 同源（经 8109 代理）。构建后已验证 dist 内联 `VITE_API_MODE:"http"`、`VITE_API_BASE_URL:""`。dev/vitest 不设这两个变量即回到 mock。
- `npx vite build`：通过。产物（2026-11-22 实测，真实形状适配后，http 模式）：
  - `dist/index.html` 0.56 kB（gzip 0.37 kB）
  - `dist/assets/index-CBrM8wOd.css` 47.11 kB（gzip 9.32 kB）
  - `dist/assets/index-DYXDdwnJ.js` 360.24 kB（gzip 107.98 kB）
- 依赖：本轮**未新增任何 npm 依赖**（package.json 不变）；npm install 162 包，全部 MIT/ISC/Apache-2.0 类开源许可，零花费。esbuild postinstall 被 allow-scripts 策略跳过，但平台二进制来自 `@esbuild/win32-x64` optional dependency，已验证 `esbuild --version` 与构建正常。

## 安全与红线

- 凭据不打印、不落盘、不提交；`.env.example` 只有空模板；`.gitignore` 覆盖 `.env`/`.env.local`/`node_modules`/`dist`。
- SecretRef/上游 base_url 由属主解析，不在模型目录或设置抽屉里展示；设置页 onboarding 允许调用方输入**自己的** `base_url`/`api_key` 做一次性连接测试：只随请求发出，不写 localStorage/文件、不回显、不进入结果或日志。
- 原始 reasoning 不外显；预览 HTML 无脚本 sandbox；终端不执行真实 shell（真实执行必须经 run_shell + 沙箱 + 审批）；终端会话面是契约假设，未接线时如实显示「终端 API 未接线」，不伪造输出。
- 不 git commit（主 agent 统一提交）；不 SSH；npm 只在 web/ 内。