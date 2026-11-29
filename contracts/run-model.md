# ModelGateway 与 Run

Schemas：[ModelGateway](schemas/model-gateway.schema.json)、[RunSpec](schemas/run-spec.schema.json)、[RunResult](schemas/run-result.schema.json)、[RunEvent](schemas/run-event.schema.json)。

## 调用路径

```mermaid
sequenceDiagram
  participant C as Client
  participant G as gateway
  participant R as run
  participant M as model
  participant T as tools
  C->>G: POST /api/v1/runs (Idempotency-Key)
  G->>R: RunSpec + deadline + principal
  R->>M: ModelGateway stream=true
  M-->>R: upstream content/reasoning/tool_call deltas
  R-->>G: durable RunEvent stream
  R->>T: ToolCall (stable idempotency key)
  T-->>R: structured ToolResult
  R-->>C: terminal RunResult / run.* event
```

`model` 只适配上游，不执行 tool call；`run` 决定工具循环并提交消息；`gateway` 不重建模型协议。

### 主要接口

| 接口 | 属主 | 说明 |
|---|---|---|
| `POST /internal/v1/model:generate` | model | 仅 `stream:true`，SSE 输出归一化模型增量 |
| `GET /internal/v1/models` | model | 模型、能力、限制；SecretRef 永不出现 |
| `POST /api/v1/runs` | gateway→run | 创建 RunSpec；202 返回 run_id 与事件地址 |
| `GET /api/v1/runs/{run_id}` | gateway→run | RunResult 快照 |
| `GET /api/v1/runs/{run_id}/events` | gateway→run | SSE + Last-Event-ID |
| `POST /api/v1/runs/{run_id}/cancel` | gateway→run | `{reason,deadline_at}`，幂等取消 |
| `POST /api/v1/runs/{run_id}/recover` | gateway→run | 从 checkpoint 恢复；必须传 `If-Match: "<last_seq>"` 做条件请求 |
| `POST /api/v1/runs/{run_id}/children` | gateway→run | 创建受父预算与权限约束的子 run |

## 真上游流式与 reasoning_content

当前 `../app.py` 的 `call_llm()` 使用非流式 `/chat/completions`，收到完整正文后按 24 字符切片；这不是上游流式，而且丢弃 `reasoning_content`。v1 必须：

1. ModelGateway 向上游发送 `stream=true`，在收到上游 chunk 后立即归一化并转发，禁止等完整响应后伪切片。
2. 正文与推理分别使用 `content_delta`、`reasoning_content_delta`；完整消息分别使用 `content`、`reasoning_content`。不得拼接、互相复制，也不得把 reasoning 放进正文再要求 UI 拆分。
3. tool call 增量按上游 `id + index` 聚合；arguments 仍以 JSON 字符串传输，完整后验证，失败返回结构化错误，不能像 legacy 一样静默当 `{}`。
4. `run` 在提交完整 model message 时分别持久化 `messages.content` 与 `messages.reasoning_content`（均可空字符串/NULL，但语义不同），并记录 `attempt`、上游 `finish_reason` 和 usage。历史原文不被上下文压缩删除。
5. 仅在供应商实际返回时保存 `reasoning_content`。没有该字段就是 absent，**不要求模型产出、还原或暴露隐式 CoT**。
6. `/api/v1` 默认只公开正文和显式 `reasoning_summary`。原始 `reasoning_content` 仅内部传递；外部读取需 `reasoning:read` + 默认关闭的 `reasoning.raw_internal` flag + workspace policy。legacy `/api/chat` 永不新增该字段。
7. 重试的新 attempt 不得把上一 attempt 未提交的 reasoning/content 当成最终答案；已持久化增量仅用于审计和恢复判断。

ModelGateway SSE 最小增量类型为 `model.started`、`model.output.delta`、`model.tool_call.delta`、`model.usage`、`model.completed`、`model.failed`。进入 run outbox 后使用对应 `run.*` 类型；两套 ID 都保留同一 `request_id/run_id/attempt`。

## 状态机

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> running
  queued --> cancelling
  running --> waiting_approval
  waiting_approval --> running
  waiting_approval --> cancelling
  running --> recovering
  recovering --> running
  recovering --> failed
  running --> cancelling
  running --> succeeded
  running --> failed
  cancelling --> cancelled
  cancelling --> failed
  succeeded --> [*]
  failed --> [*]
  cancelled --> [*]
```

- `running` 包含等待模型或工具；不另建无法恢复的内部子状态。
- `waiting_approval` 停止预算中的工具派发，但 wall-clock deadline 仍有效。审批拒绝后按策略 `cancelled` 或 `failed`，不得自动绕过。
- `recovering` 只能由 run 服务进入；人工暂停不是本版本状态。
- `succeeded/failed/cancelled` 为互斥终态，以数据库条件更新保证唯一；每次终态都有 RunResult 和最后一个 durable RunEvent。

## 预算

RunSpec.budget 是硬上限，不是建议：

| 字段 | 规则 |
|---|---|
| `deadline_at` / `max_elapsed_ms` | 两者都执行，实际取更早者；子 run 不得超过父剩余时间 |
| `max_steps` | 一次“模型响应 + 其工具批次”为一步；达到上限失败 `BUDGET_EXCEEDED` |
| `max_tool_calls` | 所有子 run 的花费同时计入根 run 预算 |
| `max_input_tokens` | 压缩后仍超限则失败，不静默丢 system/安全约束 |
| `max_output_tokens` | 传递模型上限并累计实际 usage；reasoning token 单列但也计成本 |
| `max_cost_microusd` | 可选硬上限；无可靠价格时按部署 policy 拒绝该预算或标记不可执行，不能编造成本 |

预算在启动前预留、终态时结算。父给子的时间/token/成本额度总和不得超过父剩余额度；并行子 run 采用预留而非事后才发现超支。

## 父子 run

- 子 run 有独立 `run_id`、`session_id` 可相同、`parent_run_id` 指向直接父级；根 request/workspace 不变。
- principal scopes 取父子交集，子 run 不能提权或改变 workspace；事件仍带实际 principal。
- 父 run 可通过子 run ID 读取快照和事件，但不得直接写子 run 表。父子通信通过 RunEvent 和内部 run API。
- 父取消采用[事件文档](events.md#取消事件顺序)的级联顺序。子失败是否取消兄弟由父 RunSpec 实现策略决定，默认不自动取消。
- 子终态不自动成为父终态；父仍需汇总结果。父已终态后不能创建子 run。

## 恢复与幂等

run 在每个完整 model message、ToolCall 派发前、ToolResult 提交后分别创建 checkpoint。`recovery.checkpoint_seq` 指向最近完整提交点。

| 崩溃位置 | 恢复动作 |
|---|---|
| `queued` | 同一 run 增加 attempt 后调度，不创建重复 run |
| 模型流中、尚无完整消息 | 从新 attempt 重新生成；旧增量保留审计，不拼入最终 message |
| ToolCall 已提交、结果未知 | 用相同 `call_id/idempotency_key` 查询 tools；不得换新 key 重放 |
| 工具有提交结果 | 从该 ToolResult 后继续，不再次执行 |
| `effect.outcome=unknown` / `indeterminate` | `resumable=false` + `TOOL_OUTCOME_UNKNOWN`；必须人工或专用 reconciler 确认，不能自动恢复执行 |
| 等待审批 | 重新读取 tools 的审批状态；ApprovalRef 过期则重新申请 |

`POST recover` 不重置预算、deadline、feature flags 或父关系。原 deadline 已过必须创建新 RunSpec（新 run_id），并显式引用旧结果；不能借恢复无限延长任务。
