# gateway 服务（Wave 1）

Atlas OS 2.6.6 Linux 原生重写的集成入口。职责（G0 §3）：**认证、限流、路由、客户端 SSE、legacy 适配、健康聚合、外部幂等记录**。不实现领域业务，不直连任何服务数据库，不重建模型协议。

- 状态：**Wave 1 核心完成，模块测试全绿**（`python -m pytest tests/modules/gateway -q -p no:cacheprovider`）。
- 运行：`./services/gateway/run.sh`（uvicorn factory，默认 `127.0.0.1:8101`，`PORT`/`HOST` 可覆盖）。
- 范式：`create_app` 工厂同 `services/model/service.py`；出站 HTTP 同 `services/model/client.py` 的短生命周期 client 范式。
- Python ≥3.11，UTF-8，type hints；依赖仅 fastapi/uvicorn/httpx/pydantic（已预装）。

## 1. 架构与模式

```
client ──> gateway ──legacy 反向代理──> M1 monolith (app.py, 默认 8100)
              └────/api/v1 路由──────> run / model / tools / memory / artifacts（内部 HTTP，契约 DTO）
```

**绞杀者模式**：Wave 1 的 legacy 面（`/status`、`/api/config`、`/api/chat`、`/api/sessions`、`/api/sessions/{sid}/messages`、`/api/memory/search`、`/api/compact`、`/api/tools`、`/api/tools/{name}`）逐字反向代理到可配置 M1 upstream（`ATLAS_GATEWAY_LEGACY_URL`，默认 `http://127.0.0.1:8100`）：状态码、响应体、Content-Type 原样透传，**SSE 为字节级真透传**（`aiter_bytes` 逐块转发，不缓冲、不按固定字符假流式；有确定性握手测试证明增量到达）。`GET /` 由 gateway 本地静态托管 `ui.html`（`ATLAS_GATEWAY_UI_PATH`），不依赖 M1 存活。

`legacy_sse.py` 已实现并单测冻结的 `run.* → legacy SSE` 投影（compatibility.md 映射表：delta 只映射正文、tool_result 3000 字符截断、error.stage 白名单、done 形状）。**v1-backed legacy 切换本轮 deferred**：需要 run 属主先暴露 session/stats 内部 API（见 §6 提案），切换时事件映射层已就绪。

## 2. 路由清单

### legacy（代理 M1，形状逐字保留）
| 路由 | scope | 说明 |
|---|---|---|
| GET /status | run:read | legacy 投影透传（含 workspace 绝对路径——legacy 兼容保留；v1 status 不暴露） |
| GET /api/config | run:read | 透传（has_key 布尔，无 SecretRef/key） |
| POST /api/chat | run:write | SSE 真透传；空 message 的 200 `{error:"message 为空"}` 形状保留 |
| GET /api/sessions | run:read | 原数组、epoch 秒不改 RFC 3339 |
| GET /api/sessions/{sid}/messages | run:read | 不增加 reasoning_content |
| GET /api/memory/search | memory:read | `{query,hits:[text…]}` 透传 |
| POST /api/compact | run:write | `{compacted,summary,compact_at}` 透传 |
| GET /api/tools | tools:execute | `{name,description}` 投影透传 |
| POST /api/tools/{name} | tools:execute | 认证 + 默认 workspace 绑定 + 合成 run_id 审计日志；`ATLAS_GATEWAY_LEGACY_TOOLS_ENABLED=0` 可整体禁用（403 FEATURE_DISABLED）；带 Idempotency-Key 时走幂等 |
| GET / | 豁免 | 静态 UI 壳（无数据）；其调用的数据 API 全部仍受认证 |

### /api/v1（契约 DTO，upstream 可配置）
| 路由 | scope | upstream |
|---|---|---|
| GET /api/v1/status | 认证即可 | 自身能力/版本 + 下游摘要；不露 SecretRef/绝对路径/token |
| POST /api/v1/runs | run:write | run `POST /internal/v1/runs`（RunSpec 全量校验，202 + run_id/events_url） |
| POST /api/v1/runs/{parent}/children | run:write | run `POST /internal/v1/runs/{parent}/children` |
| GET /api/v1/runs/{id} | run:read | run 快照（RunResult）；默认剥离 output.reasoning_content |
| GET /api/v1/runs/{id}/events | run:read | run SSE；Last-Event-ID / after_seq 透传；增量过滤 reasoning；409/410 按 events.md 透传 |
| POST /api/v1/runs/{id}/cancel | run:write | `{reason,deadline_at}`；RUN_NOT_CANCELLABLE 等包络透传 |
| POST /api/v1/runs/{id}/recover | run:write | 必须 `If-Match: "<last_seq>"` |
| GET /api/v1/models（别名 /internal/v1/models） | run:read | model catalog（路径可配，见 §3） |
| GET /api/v1/tools（别名 /internal/v1/tools） | tools:execute | ToolSpec 注册表 |
| POST /api/v1/tools:execute | tools:execute | ToolCall 全量校验 + 幂等 |
| GET /api/v1/tool-calls/{id}、POST …/cancel | tools:execute | tools 属主 |
| POST /api/v1/tool-approvals/{id}:approve / :deny | approval:write | tools 属主 |
| POST /api/v1/memories:search（别名 /internal/v1/memories:search） | memory:read | MemorySearchRequest/Response |
| POST /api/v1/memories | memory:write | 创建 + 幂等；owner 绑定认证 principal |
| GET/PATCH/DELETE /api/v1/memories/{id}、POST …:forget | memory:read/write | If-Match 透传 |
| GET /api/v1/memory/embedding-profiles（别名 /internal/v1/embedding-profiles） | memory:read | workspace 绑定注入 |
| POST /api/v1/memory-candidates（别名 /internal/v1/memory-candidates） | memory:write | 候选提案 + 幂等（additive M2 面） |
| GET /api/v1/memory-candidates（别名同上） | memory:read | 候选列表（workspace 绑定） |
| PATCH /api/v1/memory-candidates/{id} | memory:write | 更正，必须 If-Match |
| POST /api/v1/memory-candidates/{id}:approve / :reject | memory:write | 采纳/拒绝，必须 If-Match |
| DELETE /api/v1/memory-candidates/{id} | memory:write | 遗忘 |
| POST /api/v1/artifacts/{id}/preview / download | artifacts:read | artifacts 属主授权 |
| GET/PUT/PATCH/DELETE /internal/v1/workspaces/{ws}/files/{path} | artifacts:read/write | workspace 绑定 + `..` 拒绝 + If-Match/ETag 透传 |

`/internal/v1/*` 别名是 **gateway 本地兼容面**（web workbench mock 模式现用这些路径），与外部路由同样的认证/限流/scope；真正的内部服务仍仅 loopback/服务网段（G0 #14）。

### 健康
- `GET /health/live`：进程可响应；**不查任何下游**。
- `GET /health/ready`：自身配置 + 并行探测各 upstream `/health/live`（**禁止递归 ready**），每项 ≤`ready_timeout_ms`（默认 500，配置上限 500）；响应 `{status,service,version,schema_version,time,checks:{name:{status,latency_ms,error?}}}`；全下游挂 → 503 not_ready，部分挂 → 200 degraded。
- **legacy 兼容探测**（2026-11-22 主 agent 集成决策，方案②）：冻结的 M1 `app.py` 只有 `/status`、没有 `/health/live`，uniform 探测会把 legacy 误报 degraded。gateway 本就是 legacy 适配层（compatibility.md「legacy adapter 位于 gateway」），故 **仅对 legacy upstream**（`upstreams()` 字典键 `legacy`，即 `ATLAS_GATEWAY_LEGACY_URL`）：先探 `/health/live`，**404 时在同一 ≤500ms 预算内回退探 `/status`（200=ok）**；首探超时不回退。其余 v1 upstream 保持 uniform `/health/live`、绝不回退；任何下游都不探 `/health/ready`（禁递归不变）。不动冻结 app.py/golden。回归见 `LegacyHealthFallbackTests`（回退 ok、/status 也挂 degraded/503 语义不变、v1 404 不回退、预算共享、首探超时跳过回退）。
- `GET /api/v1/status`：认证后能力投影（web `ServiceStatus` 形状 + upstreams 摘要 + replay_window_seconds/replay_capacity + feature_flags）。

## 3. 配置（env > JSON 文件 > 默认）

`ATLAS_GATEWAY_CONFIG` 指向 JSON 文件（键=字段名）；`ATLAS_GATEWAY_<FIELD>` 覆盖；`create_app(config=GatewayConfig(...))` 显式注入优先。

| env | 默认 | 说明 |
|---|---|---|
| ATLAS_GATEWAY_TOKEN | 空 | 单租户 bearer；**空=未配置→拒绝一切非 loopback API 访问**（G0 #1/#14 安全默认） |
| ATLAS_GATEWAY_LEGACY_URL | http://127.0.0.1:8100 | M1 legacy upstream |
| ATLAS_GATEWAY_RUN_URL | http://127.0.0.1:8102 | run 属主（端口为主 agent 部署提案，可改） |
| ATLAS_GATEWAY_MODEL_URL | http://127.0.0.1:8111 | model 属主 |
| ATLAS_GATEWAY_TOOLS_URL | http://127.0.0.1:8103 | tools 属主（提案） |
| ATLAS_GATEWAY_MEMORY_URL | http://127.0.0.1:8104 | memory 属主（提案） |
| ATLAS_GATEWAY_ARTIFACTS_URL | http://127.0.0.1:8105 | artifacts 属主（提案） |
| ATLAS_GATEWAY_MODEL_CATALOG_PATH | /internal/v1/models | 契约内部路径；接 M1 model 服务时设 `/api/v1/models` |
| ATLAS_GATEWAY_WORKSPACE_ID / PRINCIPAL_ID | ws_…002 / usr_…005 | 单租户绑定（与 web 常量一致） |
| ATLAS_GATEWAY_SCOPES | run:write,run:read,tools:execute,memory:read,memory:write,artifacts:read,artifacts:write,approval:write | 默认不含 reasoning:read（#3） |
| ATLAS_GATEWAY_ALLOW_LOOPBACK | 1 | loopback 无 token 放行；0=严格模式 |
| ATLAS_GATEWAY_TRUST_PROXY_HEADERS | 0 | 仅在可信反代（剥离客户端 XFF）后开启 |
| ATLAS_GATEWAY_RATE_CAPACITY / RATE_REFILL_PER_SEC | 60 / 30 | 每 principal 令牌桶 |
| ATLAS_GATEWAY_UPSTREAM_TIMEOUT_MS | 30000 | 出站超时；X-Deadline-At 只能缩短 |
| ATLAS_GATEWAY_READY_TIMEOUT_MS | 500 | ready 探测上限（契约 ≤500ms） |
| ATLAS_GATEWAY_IDEMPOTENCY_TTL_SEC | 86400 | 幂等记录保留 24h |
| ATLAS_GATEWAY_REPLAY_WINDOW_SECONDS / REPLAY_CAPACITY | 3600 / 10000 | status 公布的开发基线（#4）；run 属主实际值接入后以其为准 |
| ATLAS_GATEWAY_LEGACY_TOOLS_ENABLED | 1 | /api/tools/{name} 开关（#7 受控验收） |
| ATLAS_GATEWAY_UI_PATH | <repo>/ui.html | 静态 UI |
| ATLAS_GATEWAY_FEATURE_FLAGS | {"reasoning.raw_internal":false,"voice.realtime":false,"desktop.control":false} | 服务端配置是唯一真源 |

token 永不打印、不落盘、不进 repr/public_dict/status。

## 4. 契约符合性要点

- **错误包络**：一切 gateway 自身非 2xx = `{"error":{code,message,retryable,request_id,run_id?,details?}}`（common.schema.json）；message ≤1024、不含 secret/SQL/绝对路径/上游正文。上游 well-formed 包络保留 code/retryable/details 并重写 request_id；非包络上游错误归一化（5xx→503 UPSTREAM_UNAVAILABLE retryable，429 保留 Retry-After）。schema 校验失败一律 **400 VALIDATION_FAILED**（非 FastAPI 默认 422）。
- **未知 JSON 字段拒绝**：RunSpec/ToolCall/MemorySearch/MemoryCreate/Candidate*/Cancel/Empty 全部 pydantic `extra="forbid"`，逐字镜像冻结 schema（ID 正则、budget 范围、enum、RFC3339、uniqueItems）。
- **X-Request-ID**：有效则端到端传播；无效 → 400（不静默换 ID）；缺省生成 `req_<uuid>`；所有响应带头。
- **Idempotency-Key**：创建 run/children/tools:execute/memories/candidates 必需；作用域 `(principal_id, method, canonical_route, key)`；指纹=规范化 SHA-256（**排除 request_id**，重试换新 ID 仍可 replay）；同 key 同指纹 → 首个结果 + `replayed:true`（body 字段 + `Idempotency-Replayed` 头）；同 key 异指纹 → 409 IDEMPOTENCY_KEY_REUSED；执行中 → 202 + 操作 ID + Retry-After；上游失败 → 释放 key 可重试。
- **认证/ACL**：principal 仅由认证得出，**永不信任客户端 X-Principal-ID/X-Scopes**；RunSpec/ToolCall 的 principal 与 request_id 由 gateway 覆写；workspace_id 服务端绑定（不符 → 403）；scope 在 gateway 查一次，属主凭注入的上下文头再查一次（双重 ACL）。内部上下文头（X-Workspace-ID/X-Principal-ID/X-Scopes/X-Run-ID/X-Parent-Run-ID/X-Deadline-At）仅由 gateway 注入，属主只接受 loopback/服务网段来源。
- **reasoning 默认不外发**（#3）：RunResult.output.reasoning_content 与事件 reasoning_content_delta 默认剥离/置空；仅当服务端 flag `reasoning.raw_internal=true` 且 principal 有 `reasoning:read` 才放行；legacy 永不返回。
- **SSE**：v1 events 增量解析（拆 UTF-8/CRLF 安全），校验 run_id/workspace_id 绑定，heartbeat 不带 SSE id、不推进 Last-Event-ID；410 携带 oldest_available_seq/latest_seq 透传；更高 schema_version 事件原样转发由消费者拒绝（events.md，web client 已实现）。客户端断连不取消 run（契约）。
- **安全默认**：loopback 默认可放行；远程必须 token；未配置 token 拒绝外部写（及读）；出站 `trust_env=False`（**永不走系统代理**——Windows 开发机实测 httpx 默认会拾取系统代理导致 loopback 调用绕路）；连接建立重试 retries=2（仅建连阶段，不重放副作用）；共享 SSL context（避免 Windows 每 client ~1s 证书加载）。

## 5. Deferred / 已知限制（本轮范围控制）

1. **限流简化**：单进程内存令牌桶（每 principal），无分布式/每 IP 维度、无持久化。
2. **审计简化**：结构化日志（request_id 关联；legacy 工具调用带合成 run_id + 参数 SHA-256，不记参数明文）；无持久审计表、无防篡改保留。
3. **幂等记录在内存**：重启丢失（24h TTL 懒清理）。持久化见 §7 MigrationSpec 提案。
4. **legacy v1-backed 切换 deferred**：等 run 属主 session/stats 内部 API（§6）；投影层已就绪并单测。
5. **run/model/tools/memory/artifacts 的 HTTP 属主层**：run 服务当前只有进程内原语（registry/orchestrator），其 HTTP 层由 run 工作流/主 agent 建造；gateway 按 §6 提案路径对接，fake upstream 全量测试。model 现服务（8111）catalog 在 `/api/v1/models`，用 `ATLAS_GATEWAY_MODEL_CATALOG_PATH` 适配。
6. **personality/emotion/internal-calls 等 memory 扩展面**未代理（UI 本轮未用）；additive 后续补。
7. **mTLS/短时服务令牌**未实现（#1 安全默认：本轮全 loopback）；服务间信任靠网络边界 + gateway 注入上下文。
8. **背压队列上限/DLQ**：gateway SSE 为透传/过滤，不持有 durable 队列；背压语义由 run 属主 outbox 承担（events.md）。
9. `/api/v1/status` 的 replay 窗口为配置公布值；run 属主实际窗口接入后应改由其 status 供给。
10. 反代部署注意：nginx 需 `proxy_buffering off`（gateway 已发 `X-Accel-Buffering: no`）；开 `TRUST_PROXY_HEADERS` 前反代必须剥离客户端 XFF。

## 6. 上游集成面提案（交主 agent / run 工作流接线）

gateway 期望 run 属主提供（与冻结外部面 1:1，内部前缀 `/internal/v1`，同 memory/tools 约定）：

| 内部路由 | 语义 |
|---|---|
| POST /internal/v1/runs | RunSpec → 202 `{run_id, events_url}` |
| POST /internal/v1/runs/{parent}/children | 子 RunSpec → 202 |
| GET /internal/v1/runs/{id} | RunResult 快照 |
| GET /internal/v1/runs/{id}/events | SSE 完整信封 + Last-Event-ID/after_seq；409/410 按 events.md |
| POST /internal/v1/runs/{id}/cancel | 幂等取消；终态后 409 RUN_NOT_CANCELLABLE |
| POST /internal/v1/runs/{id}/recover | If-Match 条件恢复 |
| GET /internal/v1/sessions?workspace_id | legacy 形状会话数组（id,title,updated_at,has_summary,compacted_upto） |
| GET /internal/v1/sessions/{sid}/messages | legacy 形状消息数组（id,role,content,created_at） |
| POST /internal/v1/sessions/{sid}/compact | `{compacted,summary,compact_at}` |
| GET /internal/v1/stats?workspace_id | `{sessions,messages,memories}`（legacy done/status 聚合用） |

后四项是 legacy v1-backed 切换所需（compatibility.md「gateway 调 run session API」「run 终态 + stats API」），形状以 legacy 兼容表为准；**未冻结，属主实现时若调整需同步 gateway adapter**。memory/tools/model/artifacts 内部面已冻结（contracts/memory.md、tools-artifacts.md、run-model.md），gateway 直接按契约对接。

## 7. MigrationSpec 提案（新表，交主 agent；本服务本轮只用内存/合成数据）

```json
{
  "migration_id": "20261122000000_init_gateway",
  "service": "gateway",
  "schema_name": "gateway",
  "from_version": 0,
  "to_version": 1,
  "phase": "expand",
  "requires_downtime": false,
  "destructive": false,
  "prechecks": [
    "确认 gateway schema 不存在或 schema_version=0",
    "确认 PostgreSQL 目标库可写且备份恢复点可用"
  ],
  "steps": [
    "CREATE SCHEMA gateway; CREATE TABLE gateway.schema_migrations(version int, applied_at timestamptz)",
    "CREATE TABLE gateway.idempotency_records(principal_id text, method text, canonical_route text, idempotency_key text, request_fingerprint char(64), state text CHECK(state IN ('in_flight','complete')), response_status int, response_body jsonb, operation_id text, created_at timestamptz, expires_at timestamptz, PRIMARY KEY(principal_id,method,canonical_route,idempotency_key))",
    "CREATE INDEX idempotency_records_expires ON gateway.idempotency_records(expires_at)",
    "CREATE TABLE gateway.audit_log(request_id text, principal_id text, workspace_id text, method text, route text, status int, synthetic_run_id text, args_sha256 char(64), occurred_at timestamptz)（审计持久化，deferred 项 2 的落地面）"
  ],
  "rollback": {
    "strategy": "drop_expansion",
    "verified_by": "空库回滚演练后核对 schema_version=0"
  },
  "owner": "gateway-service-owner"
}
```

幂等记录写入属主事务、TTL 清理任务由主 agent 部署时接线；gateway 代码侧存储接口已隔离（`idempotency.IdempotencyStore`），替换为 SQLite/Postgres 实现不动路由层。

## 8. 测试

```
python -m pytest tests/modules/gateway -q -p no:cacheprovider
```

覆盖：legacy 形状 golden（逐字断言 compatibility.md 字段集）、**SSE 真透传确定性握手**（fake 只在客户端收到首块后才继续；缓冲即失败）、v1 events 增量同理、auth 负例（loopback/远程/错 token/未配置/严格模式/scope/spoof 头）、幂等（replay/reuse/in-flight 202/失败释放/TTL/指纹排除 request_id）、健康（live 隔离/ready ≤500ms/禁递归/degraded/status 不露 secret）、错误包络（request-id 传播/无效拒绝/上游映射/Retry-After/超时 504/未知字段 400/404/405/意外 500）、限流 429、reasoning 剥离、候选面板全链路、workspace 文件越界拒绝、legacy SSE 投影单测。

fake upstream 默认走 **进程内 ASGI 虚拟端口（18100+ 段，不真实 bind）** 注入 gateway 的 `transport_factory` 测试钩子——零 socket 竞态；仅 4 个需要真实 TCP 时序的用例（增量 SSE×2、ready 探测超时、上游读超时）用端口 0 真实 server，并对 Windows loopback 偶发建连抖动做一次重试兜底（增量断言本身不放宽）。生产 `create_app()` 不传钩子，走真实网络。

**Windows 开发机环境注记**：本机实测偶发（约 1/6 全套运行）OS 级 loopback/proactor 停顿（低 CPU、随机测试位点、与 gateway 逻辑无关；单独文件运行稳定全绿）。已做收敛：超时探测 fake 静默关闭不回写（避免 proactor close 死锁）、uvicorn `timeout_graceful_shutdown=3`（不留弃置事件循环）、建连 retries=2、共享 SSL context、出站 trust_env=False。目标环境 VM202 Debian13（epoll）无此病理。若在本机遇到整套停顿：重跑即可，或设 `ATLAS_GATEWAY_TEST_WATCHDOG=120` 让 faulthandler 自动 dump 线程栈定位（tests/modules/gateway/conftest.py，默认关闭）。