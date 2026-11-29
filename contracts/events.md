# 事件、SSE 与轻量总线

统一信封见 [event-envelope.schema.json](schemas/event-envelope.schema.json)，最小实例见 [event.json](fakes/event.json)。run 领域事件另受 [run-event.schema.json](schemas/run-event.schema.json) 约束。

## 信封与顺序

| 字段 | 规则 |
|---|---|
| `event_id` | 全局唯一；总线重投保持不变；SSE `id:` 使用它（transient heartbeat 除外） |
| `request_id` | 触发此事件的原始请求；异步后续事件仍保留根 request |
| `workspace_id` / `principal_id` | 用于隔离和授权过滤，消费者必须校验，不因“内网”跳过 |
| `run_id` | run 事件必填；纯服务事件为 `null` |
| `parent_run_id` | 子 run 指向直接父 run；根 run 为 `null`，不要放祖先数组 |
| `seq` | **每个 run 单独编号**，durable 事件从 1 连续递增；非 run 服务事件为 0 |
| `type` | 小写点分层级，如 `run.output.delta`；同一 type 的 schema 独立演进 |
| `schema_version` | 当前整数 `1`；不是整个产品的版本 |
| `occurred_at` | 生产者提交时的 UTC 时间，不代表消费者收到时间 |
| `producer` | 唯一属主服务，如 `run`；其他服务不得伪造 |
| `persistence` | `durable` 可重放，`transient` 只用于当前连接 |
| `payload` | 该 type + version 的 JSON 对象；禁止放 secret、数据库行或隐式授权 |

`run_id` 是唯一排序域。不同 run 的 seq 不可比较；总线分区的 routing key 使用 `workspace_id:run_id`，非 run 事件使用 `workspace_id:event_id`。生产者必须在同一数据库事务中写领域状态与 outbox，relay 发布后标记，不允许“先提交、后直接发 bus”的丢事件窗口。

## 持久化与去重

- durable run 事件先写 `run.run_events` outbox，再允许 SSE 可见；提交失败则客户端可重试同一 run 状态。
- 同一事件可重复投递。消费者以 `(consumer_name,event_id)` 去重，业务写入与去重记录同一事务提交，然后 ack。
- payload 是发布时快照；消费者不得回查其他服务 schema 来“补齐”。
- 非 run 事件 `seq=0`，需要顺序的领域（音频、渠道回执）在 payload 内定义自己的 `session_id + generation + seq`。

## SSE 与 Last-Event-ID

`GET /api/v1/runs/{run_id}/events` 返回 `text/event-stream`：

```text
id: evt_019b0000-0000-7000-8000-000000000004
event: run.output.delta
data: {"event_id":"evt_019b0000-0000-7000-8000-000000000004","payload":{"content_delta":"你好"}}

```

实际 `data:` 必须是完整信封，上例为节省行宽只展示部分字段。支持 `Last-Event-ID: evt_…`；无法使用 Header 的浏览器可用 `after_seq=<n>`，两者同时存在时 Header 优先且必须指向同一位置。

1. 服务端验证 event 确实属于该 run/workspace/principal，找到后发送 `seq > event.seq` 的 durable 事件，再切 live。
2. 未知或不匹配的 ID 返回 409 `CONFLICT`；早于窗口或日志空洞返回 410 `REPLAY_EXPIRED`，响应含 `run_id`、`oldest_available_seq`、`latest_seq`。
3. 收到 410 后，客户端调用 `GET /api/v1/runs/{run_id}` 获取快照与 `last_seq`，再按 `after_seq=last_seq` 连接。不得从 0 盲放全部事件。
4. 重放和 live 切换由服务端原子游标完成，不能漏掉边界事件；重复 event_id 可去重。
5. 终态事件发送后关闭 run 流。重新连接终态 run 时按重放窗口返回终态，或给快照，不制造新终态事件。

默认部署目标为每 run 至少保留 **3600 秒且最近 10000 条 durable 事件**，配置可以更大，状态接口必须公布实际 `replay_window_seconds` / `replay_capacity`。超过任一限制即可淘汰最旧事件；终态 RunResult 的保留期独立于事件窗口。

## 心跳

- 每 15 秒无 durable 事件时发送 `stream.heartbeat`，`persistence=transient`，`seq=last_committed_seq`，payload 为 `{last_committed_seq,server_time}`。
- heartbeat 有信封级 `event_id` 便于诊断，但**不写 SSE `id:` 字段、不进重放日志、不推进 Last-Event-ID**。这样断线后仍从最后 durable 事件恢复。
- heartbeat 不刷新 run budget，不表示上游仍有进展；仅表示网关到客户端链路可写。
- 连接空闲超时应大于 45 秒。代理不得把 heartbeat 当业务正文或提交给模型。

## 背压

- 每条 SSE 连接的有界队列基线为 256 条或 1 MiB，任一先到即触发；bus consumer 也必须设置显式上限。
- heartbeat、metrics 等 transient 项可先丢弃。durable 项不得静默丢弃；队列持续满 5 秒后，尽量发送 `stream.backpressure`（含 `last_committed_seq`）再关闭连接，客户端按 Last-Event-ID 重连。
- bus 消费失败采用 100/200/400ms…的指数退避加抖动，最多 8 次后进入 DLQ，并保留 `event_id`、错误与首次/末次时间。DLQ 必须告警，修复后按原 event_id 重投。
- run 日志存储到达高水位时先暂停新的 model/tool 调度并发出背压事件；无法保证 durable 写入时以 `RESOURCE_EXHAUSTED` 失败，不能转成内存无限队列。
- 大正文/音频/截图走 ArtifactRef 或专用音频流，不借“背压”把大 blob 塞入总线。

## 取消事件顺序

1. `run.cancel_requested`：先持久化，状态进入 `cancelling`；包含 `reason`、`requested_by`、`deadline_at`。
2. 停止派发新的 model、tool 和 child；向所有活跃子 run 发 `run.child.cancel_requested`，再向当前 model/tool/voice 发送取消。
3. 子 run 和在途工具发布各自取消确认；进程执行器负责终止整个进程组，不等待新工作。
4. 默认宽限 5 秒；到期仍未确认者在终态 payload 的 `details.incomplete` 列出，不能一直卡在 `cancelling`。
5. 最后写唯一 `run.cancelled`（或竞态下已提交的 `run.failed` / `run.succeeded`）终态事件。终态后不再产生领域事件，只允许 transient heartbeat/传输确认。

终态用数据库条件更新保证“先到者胜”。若 success/failure 已先提交，取消请求返回 409 `RUN_NOT_CANCELLABLE`，不能覆盖结果。
