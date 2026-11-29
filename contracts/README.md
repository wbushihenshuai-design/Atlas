# G0 微服务契约

本目录是 `/api/v1`、内部 HTTP 和轻量事件总线的规范源。实现可生成 OpenAPI，但不得修改这些语义来迁就某个框架。现有行为依据 `../app.py`、`../store.py`、`../tools.py`；目标能力依据 `../../2026-11-20_原生方案-AtlasLike-NativeLinux.md`。

**硬性边界：每个 PostgreSQL schema 只有一个属主服务。其他服务不得以任何方式直接读写它，包括 SQL JOIN、只读账号、视图、FDW、复制库或迁移脚本。需要数据时调用属主 API 或消费事件快照。**

## 服务边界

| 服务 | 拥有 schema / 数据 | 必须提供的职责 | 不属于它的职责 |
|---|---|---|---|
| `gateway` | `gateway`：外部幂等记录、兼容映射 | 认证、限流、`/api/v1`、SSE、legacy 适配、健康聚合 | 直接统计其他库、执行模型或工具 |
| `run` | `run`：sessions、messages、runs、checkpoints、run_events | RunSpec、状态机、预算、父子 run、恢复、上下文压缩 | 直接调用模型上游、直接执行工具 |
| `model` | `model`：provider/catalog/usage | ModelGateway、真上游流式、协议归一化、SecretRef 解析 | 决定工具是否执行、写 run messages |
| `tools` | `tools`：registry、calls、approvals | ToolSpec/Call/Result、权限、审批、幂等、超时、路由执行器 | 读取 artifacts/memory 等 schema |
| `memory` | `memory`：records、FTS、vectors、embedding jobs | 记忆 CRUD、召回、embedding 版本、删除 | 读取 run messages 表 |
| `artifacts` | `artifacts`：blobs、files、revisions、preview grants | WorkspaceFile、ArtifactRef、原子写、ETag、下载/预览授权 | 执行 shell、信任调用方声明的 ACL |
| `web` | `web`：fetch/search cache | 无状态 HTTP 抓取、搜索、正文抽取、SSRF 防护 | 有状态浏览器标签页 |
| `browser` | `browser`：browser sessions/pages | Playwright 页面、标签、截图、正文与动作 | 桌面全局输入注入 |
| `desktop` | `desktop`：desktop sessions/actions | X11 AT-SPI/XTEST、受控计算机动作、ApprovalRef 校验 | 绕过审批、承诺 Wayland 全局控制 |
| `voice` | `voice`：audio sessions/chunks/transcripts | 音频分片、STT/TTS、stop、代际、打断 | 自行推进 run 状态机 |
| `wecom` | `wecom`：messages/receipts/dedupe | 企业微信回调、附件、出站消息、回执 | 将外部用户直接当内部 principal |

渠道和语音作为边缘客户端调用 `gateway`；异步出站通过事件解耦。`run` 不依赖 `wecom` 或 `voice` 的同步接口。

## 依赖方向

```mermaid
flowchart LR
  C[Web UI / wecom / voice] --> G[gateway]
  G --> R[run]
  R --> M[model]
  R --> T[tools]
  R --> Mem[memory]
  T --> A[artifacts]
  T --> W[web]
  T --> B[browser]
  T --> D[desktop]
  T --> Mem
  B --> A
  D --> A
  R -. durable events .-> Bus[(event bus)]
  Bus -. at-least-once .-> C
```

- 同步调用只能沿实线方向；禁止反向回调形成 `run → tools → run`。
- `tools` 是所有工具执行的唯一入口，也拥有工具审批。下游执行器只接受来自 `tools` 的已鉴权调用。
- 总线事件为至少一次投递；消费者用自己的 `event_id` 去重表或等价幂等记录，在自己的事务内提交后 ack。
- 跨服务数据使用契约 DTO；数据库字段名不是共享 API。

## 标识、时间与上下文

所有新 ID 使用“类型前缀 + 小写 UUID”；新部署优先 UUIDv7。ID 只做标识，不承载授权。时间一律 RFC 3339 UTC；字节数用十进制字节，金额用 `microusd` 整数。

| 标识 | 示例 | 规则 |
|---|---|---|
| `request_id` | `req_019b0000-0000-7000-8000-000000000001` | 每个外部请求一个；内部原样传播；缺省时 gateway 生成 |
| `workspace_id` | `ws_…` | 所有资源和事件必带；由服务端绑定，不能信任正文中的租户声明 |
| `principal.principal_id` | `usr_…` / `svc_…` / `chn_…` | 外部由认证令牌得出；内部由 mTLS 身份和短时服务令牌得出 |
| `run_id` / `parent_run_id` | `run_…` | 根 run 的 parent 为 `null`；子 run 不更换 workspace，权限只能收窄 |
| `session_id` | `ses_…`；legacy `s_[0-9a-f]{12}` | 会话是消息集合，不等同 run；一次会话可有多个顺序 run |

公共请求上下文见 [common.schema.json](schemas/common.schema.json)。HTTP 头：

| Header | 必填 | 语义 |
|---|---|---|
| `Authorization` | 外部是 | 外部身份；下游不能改为信任 `X-Principal-ID` |
| `X-Request-ID` | 否 | 有效则传播，无效返回 `VALIDATION_FAILED`，不静默换 ID |
| `Idempotency-Key` | 创建 run / 有副作用调用是 | 见下文 |
| `X-Deadline-At` | 否 | 本次允许的最晚完成时间；下游只能缩短 |
| `X-Run-ID` / `X-Parent-Run-ID` | 内部是 | 与正文一致，不一致返回 400 |
| `traceparent` | 建议 | 只用于追踪，不能作为业务 ID 或授权依据 |

## 版本策略

- 外部路径主版本为 `/api/v1`；新增可选字段、事件类型和枚举的未知值处理规则在 v1 内演进。破坏字段语义、删除字段或收紧必填字段必须升 `/api/v2`。
- `RunSpec.spec_version` 使用 `"1.0"`；每个事件类型的 `schema_version` 当前为 `1`。消费者遇到更高主版本必须拒绝并排入失败处理，不能按 v1 猜测。
- `ToolSpec.version` 和模块版本使用 SemVer。工具输入 schema 向后兼容时升 minor/patch；破坏性变化升 major，并允许 `name` 不变、两个 major 并存。
- HTTP JSON 默认 UTF-8，字段名为 `snake_case`。响应必须 `Content-Type: application/json`；SSE 为 `text/event-stream`。
- 未知 JSON 字段默认拒绝（Schema 的 `additionalProperties: false`）；事件消费者可先持久化再报告 `SCHEMA_VERSION_UNSUPPORTED`，不得丢事件后 ack。

## 错误码

非 2xx 响应统一为 `{ "error": Error }`，Schema 为 `common.schema.json#/$defs/Error`。`message` 可展示但不含 secret、SQL、绝对宿主路径或上游响应全文；诊断放日志并关联 `request_id`。

| HTTP | `code` | `retryable` / 处理 |
|---|---|---|
| 400 | `VALIDATION_FAILED`、`SCHEMA_VERSION_UNSUPPORTED` | 否；修正请求或升级消费者 |
| 401 | `UNAUTHENTICATED` | 否；重新认证，不自动重复原写操作 |
| 403 | `FORBIDDEN`、`FEATURE_DISABLED` | 否；检查 scope/flag |
| 404 | `NOT_FOUND` | 否；属主也应避免泄露他 workspace 资源是否存在 |
| 409 | `CONFLICT`、`REVISION_CONFLICT`、`RUN_NOT_CANCELLABLE`、`CANCELLED` | 否；读取最新状态 |
| 409 | `IDEMPOTENCY_KEY_REUSED` | 否；同 key 不同请求指纹 |
| 410 | `REPLAY_EXPIRED` | 否；按事件文档重新从快照恢复 |
| 422 | `BUDGET_EXCEEDED`、`APPROVAL_INVALID`、`TOOL_OUTCOME_UNKNOWN` | 否；不能盲目重试 |
| 429 | `RATE_LIMITED`、`BUDGET_RATE_LIMITED` | 是；遵循 `Retry-After`，指数退避加抖动 |
| 499 | `CLIENT_CLOSED` | 仅内部日志；外部连接已断开，不强行构造响应 |
| 500 | `INTERNAL` | 否，除非属主明确返回 retryable=true |
| 503 | `UPSTREAM_UNAVAILABLE`、`RESOURCE_EXHAUSTED` | 是；只重试幂等操作 |
| 504 | `DEADLINE_EXCEEDED`、`UPSTREAM_TIMEOUT` | 条件重试；先缩短范围或查询原操作结果 |

SSE 已开始后不能再改 HTTP 状态，使用 `run.failed` / `stream.backpressure` 事件表达。业务失败不能只返回 HTTP 200 加字符串 `ERROR:`。

## SecretRef 与 ACL

`SecretRef` 只有 `{provider,name,version?}`，示例 `{provider:"env",name:"LLM_API_KEY"}`。规则：

1. SecretRef 只能出现在受控配置或内部 ModelGateway 请求；事件、日志、RunResult、legacy 响应和 Artifact 元数据禁止包含它。
2. 只有引用属主解析值；`model` 可解析模型 key，`wecom` 可解析企业微信 key，其他服务不得转发明文。
3. ACL 在 gateway 和资属主各检查一次。最低 scope 为 `run:write`、`run:read`、`tools:execute`、`memory:read`、`memory:write`、`artifacts:read`、`artifacts:write`、`approval:write`、`reasoning:read`。
4. workspace 绑定优先于 principal 声明；跨 workspace 的 service principal 使用单独授权，不能共享“超级 token”。审批人必须是用户 principal，不能是本次 run 的 service principal。

## deadline、cancel、retry 与 idempotency

- 每次调用同时计算 `effective_deadline = min(caller_deadline, now + configured_timeout)`。下游看到剩余时间不足时快速失败，不启动新副作用。
- 客户端断连不自动取消 run；需要取消时调用 `POST /api/v1/runs/{run_id}/cancel`。语音 barge-in 是否取消 run 由 `AudioStop.reason` 明示。
- 429/503 和网络断开仅可自动重试幂等请求；最多 3 次额外尝试，指数退避 100/200/400ms 加 0–100% 抖动，并受 deadline 限制。非幂等操作先按 idempotency key 查询结果。
- 幂等作用域为 `(principal_id, method, canonical_route, key)`，保存请求规范化 SHA-256。默认保留 24h；工具长任务可更长，但必须写入 ToolSpec 实现配置。
- 同 key 同指纹返回首个结果并标 `replayed=true`；同 key 不同指纹返回 `IDEMPOTENCY_KEY_REUSED`。仍在执行时返回 202、原操作 ID 和 `Retry-After`，不能并发执行第二次。
- ToolCall 的稳定 key 推荐 `run_id:call_id`；恢复时 call_id 和 key 不变，`attempt` 增加。`effect.outcome=unknown` 时禁止自动重放。

## Feature flag 与健康检查

Feature flag 名称采用 `domain.feature`（如 `reasoning.raw_internal`）。服务端配置是唯一真源，RunSpec 仅记录允许客户端请求的布尔覆盖；gateway 不转发任意 flag。run 启动时保存**完整解析后的不可变快照**，所有子 run 继承，恢复不重新计算。高风险 flag 必须默认关闭，不能在事件里携带 secret 配置。

每服务提供：

| 端点 | 语义 |
|---|---|
| `GET /health/live` | 进程事件循环可响应；不访问数据库或下游 |
| `GET /health/ready` | 自身配置有效、自己的 schema migration 到位、可接受流量；依赖检查超时 ≤500ms，禁止递归调用下游 `/health/ready` |
| `GET /api/v1/status` | 已认证的能力与版本信息，不公开 SecretRef/绝对路径 |

ready 响应至少含 `{status,service,version,schema_version,time,checks}`；`checks` 各项为 `{status,latency_ms,error?}`。`gateway /status` 仅作 legacy 投影，不能通过跨库 SQL 获取统计。

## 文档导航

- [事件与重放](events.md)
- [ModelGateway 与 Run](run-model.md)
- [工具与产物](tools-artifacts.md)
- [记忆](memory.md)
- [渠道、音频与桌面](channel-audio-desktop.md)
- [模块与迁移](modules-migrations.md)
- [legacy 兼容映射](compatibility.md)
- [必须由架构/产品决定的开放问题](open-questions.md)
- [fake payload 索引](fakes/README.md)
