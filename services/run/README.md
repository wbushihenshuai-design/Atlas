# run 服务（Wave 2 · run 工作流）

Atlas OS 2.6.6 Linux 原生重写的 **run 属主 HTTP 服务面**：run/job/事件、取消、恢复、父子 run、审计、上下文压缩、legacy 会话聚合（G0 §3）。M2 派单 E2E 的关键缺失件——gateway 已按契约把 `/api/v1/runs` 代理到 run upstream（默认 **8102**），本服务补齐该 HTTP 属主层。

- 状态：**本地测试全绿**（`python -m pytest tests/modules/run -q -p no:cacheprovider`，**180 项**，含真实 employees 公开缝组合证明 8 项 + 审批环活体回归 6 项）。
- 运行：`./services/run/run.sh`（uvicorn factory，默认 `127.0.0.1:8102`，`PORT`/`HOST`/`ATLAS_RUN_*` 可覆盖）。
- 范式：`create_app` 工厂同 `services/model/service.py`；`create_router(service)` 组合同 tools/artifacts/memory；出站短生命周期 client 同 gateway `upstream.py`。
- Python ≥3.11，UTF-8，type hints；依赖仅 fastapi/uvicorn/httpx/pydantic（已预装）。

## 1. 架构：包装而非修改 M1 原语

**`orchestrator.py` / `registry.py` / `events.py` / `sink_sqlite.py` 零改动**（M1 `app.py` 进程内复用它们，golden 依赖）。新 HTTP 面全部 additive，包装它们：

```
gateway ──/internal/v1/runs*──> router.py ──> RunService (service.py)
                                                │
        RunExecution + ContractEventBridge + RepositoryRunSink + ToolsExecutor + RunModelAdapter
                                                │  (execution.py，全部 additive)
                                                ▼
                    AgentOrchestrator(EventLog 鸭子接口, RunRegistry, RunSink 协议)  ← 原样复用
                                                │
   outbox.py（契约信封 durable outbox + SSE 语义）   repository.py（run 属主 SQLite + 复用 store.Store 会话/消息代码）
                                                │
                       clients.py ──HTTP──> model(8111) / tools(8103) / memory(8104)
                       dispatch.py + seams.py + employees_http.py ──> employees 公开缝/HTTP
```

| 新文件 | 职责 |
|---|---|
| `ids.py` | 契约 ID 前缀/正则、RFC 3339 UTC（`Z` 后缀）、`new_id` |
| `errors.py` | `RunError` 契约包络（common.schema.json#/$defs/Error）+ 上游错误映射 |
| `dto.py` | 冻结 schema 的 pydantic 逐字镜像（extra=forbid）：RunSpec/RunResult/EventEnvelope/各 payload/ToolCall/ToolResult/ModelGenerateRequest/MemorySearch/Cancel/Empty |
| `config.py` | `RunConfig`（env > JSON 文件 > 默认；`ATLAS_RUN_CONFIG`/`ATLAS_RUN_<FIELD>`） |
| `context.py` | 服务端上下文绑定：loopback 边界、X-Request-ID 校验、头/body 交叉核对、单租户 workspace 绑定、双重 ACL |
| `repository.py` | run 属主 SQLite：runs/run_events/checkpoints/idempotency_records + **复用 `store.Store`**（只读 import 共享文件，同 sink_sqlite.py 先例）于 run 自己的 DB 文件，legacy 投影逐字保留 |
| `outbox.py` | 契约信封 durable outbox：per-run seq 从 1 连续、终态唯一（先到者胜）、replay 窗口淘汰+墓碑、Last-Event-ID/after_seq 游标解析（409/410）、原子 replay→live、transient heartbeat/backpressure 信封 |
| `execution.py` | `RunExecution`（每 run 上下文）+ `ContractEventBridge`（内部事件词汇→契约信封，原始事件仍入 EventLog 审计）+ `RepositoryRunSink`（RunSink 协议：消息持久化/checkpoint/run.message.completed/唯一终态）+ `ToolsExecutor`（allowed_tools/预算/审批环/稳定幂等键/indeterminate 禁重放）+ `RunModelAdapter`（stream_with_failover 鸭子接口→model HTTP） |
| `clients.py` | model/tools/memory 出站：**trust_env=False + 共享 SSL ctx + 建连 retries=2**、deadline 收缩、上下文头、M1/契约双 model 面 |
| `seams.py` | employees 集成的**结构化 Protocol**（ChildDispatcher/DispatchResolver/TimeoutPolicy/SlotPoolSeam/FlowControllerSeam/CheckRunner/TestCopyBuilder/Planner/PendingReportsSeam）——服务代码零 employees import |
| `employees_http.py` | `EmployeesHttpSeam`：employees 公开 router 的 HTTP 适配器（execute_children 语义逐字复现：先建全部子 run 再并发 start；前台等待超时转后台） |
| `dispatch.py` | 派单操作面（additive）：批量 all-or-nothing、超时矩阵透传、名额/流程接头驱动（R9）、汇报门禁（R21/R22） |
| `service.py` | `RunService` 生命周期（create/cancel/recover/children/worker/legacy 聚合）+ `create_app`（纯 ASGI 中间件：request-id/loopback/500 包络，SSE 安全不缓冲 body） |
| `router.py` | `create_router(service)`：gateway §6 十条 + legacy 四聚合 + additive dispatch/reports/relay + 健康 |

## 2. gateway README §6 提案符合性矩阵

| §6 内部路由 | 状态 | 语义要点 | 回归 |
|---|---|---|---|
| POST /internal/v1/runs | ✅ | RunSpec 全量校验（extra=forbid）→ 202 `{run_id, events_url}`；Idempotency-Key 必需且与 body 一致；principal/request_id/workspace 头覆写交叉核对 | test_create_run / test_idempotency |
| POST /internal/v1/runs/{parent}/children | ✅ | 子 RunSpec；scopes 取父∩子（不提权）；预算预留（deadline/steps/tools/tokens ≤ 父剩余）；父终态/取消中拒派 | test_children |
| GET /internal/v1/runs/{id} | ✅ | RunResult 快照（冻结 schema 逐字，jsonschema 交叉验证）；reasoning 默认剥离 | test_create_run / test_dto |
| GET /internal/v1/runs/{id}/events | ✅ | SSE 完整信封；Last-Event-ID + after_seq（Header 优先且须同位）；409 CONFLICT / 410 REPLAY_EXPIRED（顶层 run_id/oldest_available_seq/latest_seq，gateway 透传形状）；heartbeat 无 id；终态关流；背压 stream.backpressure 后关流、durable 不丢 | test_sse（17 项，含真 TCP 增量/心跳/断连） |
| POST /internal/v1/runs/{id}/cancel | ✅ | 幂等；run.cancel_requested 先持久化→cancelling→级联子 run（run.child.cancel_requested）→registry 取消（不直连上游）→在途工具 cancel→宽限 5s→details.incomplete；终态 409 RUN_NOT_CANCELLABLE | test_cancel（10 项） |
| POST /internal/v1/runs/{id}/recover | ✅ | If-Match: "<last_seq>" 必需；不符 409 REVISION_CONFLICT；终态 409（新 RunSpec 指引）；deadline 已过 409 deadline_expired；unknown 422 TOOL_OUTCOME_UNKNOWN；attempt+1 不重置预算/flags/父关系；checkpoint 恢复（pending 工具先查同 call_id，禁盲重放）；重启 interrupted 可恢复 | test_recover（12 项） |
| GET /internal/v1/sessions?workspace_id | ✅ | legacy 数组逐字：`id,title,updated_at,has_summary,compacted_upto`（epoch 秒、0/1 整数） | test_legacy |
| GET /internal/v1/sessions/{sid}/messages | ✅ | legacy 数组逐字：`id,role,content,created_at`；**永不加 reasoning_content**；未知 sid 返回 `[]`（M1 行为逐字）；ses_/s_ 双格式 | test_legacy |
| POST /internal/v1/sessions/{sid}/compact | ✅ | `{compacted,summary,compact_at}` 三元组逐字；阈值/keep_recent/上轮摘要前馈同 M1 公式；摘要经 model 属主 HTTP（不直连上游）；失败 503 details.stage=compact | test_legacy |
| GET /internal/v1/stats?workspace_id | ✅ | `{sessions,messages,memories}` 三键逐字；memories 来自 memory 属主（见 §5.3） | test_legacy |

健康（契约 README 表）：`/health/live` 零下游；`/health/ready` 仅自身配置+schema（PRAGMA user_version）+存储，**禁递归下游 ready**，≤500ms；`/api/v1/status` 能力投影（replay_window_seconds/replay_capacity/feature_flags/upstreams 布尔/runs 计数），不露 SecretRef/绝对路径。test_health 9 项。

## 3. 契约符合性要点

- **DTO**：`dto.py` 逐字镜像冻结 schema；`test_dto.py` 用 jsonschema Draft 2020-12 + referencing 注册表对 `contracts/schemas/*.json` 做**权威交叉验证**（fake payload 往返 + 服务实际产出的快照/信封在 test_create_run/test_sse 中逐条过冻结 schema）。未知字段一律 400 VALIDATION_FAILED（非 FastAPI 422）。
- **事件信封**：event_id `evt_<uuid>`、seq per-run 从 1 连续、schema_version=1、producer="run"、occurred_at RFC3339 UTC、durable 先写 `run_events`（与状态同事务）再 SSE 可见；heartbeat transient、seq=last_committed_seq、payload `{last_committed_seq,server_time}`、**不写 SSE id、不入重放日志**；终态事件唯一（outbox 守卫 + repository 条件更新双保险），payload.last_seq=自身 seq。
- **取消**：经 `RunRegistry.cancel`（token + attached task cancel），不直连 model 上游；在途工具经 tools 属主 cancel API；级联顺序按 events.md；宽限到期强制终态 + `details.incomplete`（见 §5.1）。
- **幂等**：属主侧 `(principal_id, method, canonical_route, key)`，指纹=规范化 SHA-256 **排除 request_id**；replay/reused/in-flight(202+Retry-After)/失败释放/TTL 全语义（SQLite 持久，比 gateway 内存版更强）；工具稳定键 `run_id:call_id`（call_id 为属主签发 `call_<uuid>`，模型上游 id 映射之）；`effect.outcome=unknown`/indeterminate → TOOL_OUTCOME_UNKNOWN + resumable=false，**禁自动重放**（恢复先 GET 同 call_id）。
- **上下文头**：X-Principal-ID/X-Workspace-ID/X-Run-ID/X-Request-ID 服务端绑定——头存在则 body 必须一致（不一致 400，不静默纠正）；workspace 非本租户 403；非 loopback 一律 403（G0 #14，中间件层）；X-Request-ID 无效 400、缺省生成、全响应回带；出站带全套上下文头 + X-Deadline-At（只能缩短）。
- **reasoning**（#3）：内部持久化（messages.reasoning_content / runs.output_reasoning）；快照与 SSE 默认剥离，仅当服务端 flag `reasoning.raw_internal=true` **且** principal 有 `reasoning:read` 才放行（与 gateway 双重剥离一致）；legacy messages 永不返回。
- **出站纪律**（INTEGRATION-NOTES #15）：所有 httpx client `trust_env=False` + 模块级共享 `ssl.create_default_context()` + 建连 retries=2（不重放副作用）；`effective_deadline=min(caller, now+configured)` 收缩传输超时。test_clients 用**真实 TCP + 毒代理 env** 证明系统代理被忽略。
- **预算**：deadline/max_elapsed 取早者、每事件边界+传输超时 cooperative 执行；max_steps（orchestrator 上限→BUDGET_EXCEEDED）；max_tool_calls（派发前检查，含子 run 预留）；max_input_tokens（模型调用前估算，超限失败不丢 system）；max_output_tokens（增量累计估算）；子 run 预留制（reserve_child_budget 原子检查+预留，终态结算实际花费入父）。

## 4. employees 缝接线（G0 依赖方向合规）

**服务代码零 employees import**（`seams.py` 全部为本地结构化 Protocol）。两条集成路径：

1. **HTTP（默认，零耦合）**：配置 `ATLAS_RUN_EMPLOYEES_URL`（employees 属主端口由主 agent 部署定）→ `EmployeesHttpSeam` 自动注入，走 employees 公开 router（`/api/v1/employees/dispatch/resolve|runs|…`）。execute_children 语义逐字复现：批量 all-or-nothing 检查 → **先建全部子 run** → 一次并发 start → wait；前台等待超时→后台（服务端 wait 任务继续收尾 root）。
2. **进程内 Protocol 注入（主 agent 组合）**：`create_app(dispatcher=…, resolver=…, timeout_policy=…, slots=…, flow=…, check=…, build_copy=…, planner=…, quota=…, cards=…, root_spec_factory=…, child_spec_factory=…)`。组合配方（`test_flow_composition.py` 用**真实 employees 公开对象**逐字验证）：

```python
from services.employees import dispatch as emp_dispatch
from services.employees.cards import effective_parallel
from services.employees.loop import LoopController, SlotPool, plan_loop
from services.employees.models import Budget, ChildSpec, GroupPolicy, RootSpec
from services.employees.orchestrator import EmployeeOrchestrator
from services.employees.repository import EmployeeRepository
from services.employees.testing import run_check
from services.employees.workspace import Workspace

repository = EmployeeRepository(db_path)          # employees 属主库
repository.seed_fixed_roster(default_model_ref="dumate/deepseek-v4.1-flash")  # 前置！否则拒派核对员
orchestrator = EmployeeOrchestrator(repository, model_gateway, models_provider, tool_executor)
slots = SlotPool(limit_for=lambda eid: effective_parallel(repository.get_employee(eid)))  # B5 名额活读
flow  = LoopController(slot_pool=slots)
workspace = Workspace(home, root, employee_id)

def resolver(**kw):                                # 镜像 employees router /dispatch/resolve
    written = kw.pop("timeout_seconds", None)
    r = emp_dispatch.resolve_dispatch_target(repository.list_employees(),
                                             default_model_ref=…, **kw)
    return {"target": r.target, "temporary": r.temporary, "candidates": r.candidates,
            "rejection_reason": r.rejection_reason,
            "timeout_seconds": emp_dispatch.resolve_timeout(r.target, written, role=kw.get("role"))}

create_app(config=…, dispatcher=orchestrator, resolver=resolver,
           timeout_policy=emp_dispatch,            # 超时矩阵纯函数模块（B2/R20）
           slots=slots, flow=flow, check=run_check,
           build_copy=lambda loop: workspace.build_test_copy(copies / f"round-{loop.round_no}-{uuid}"),
           planner=plan_loop, quota=emp_dispatch.DispatchQuota(),
           cards=…,                                # 临时员工建卡（repository.create_employee 包装）
           root_spec_factory=lambda d: RootSpec(…, budget=Budget(**d["budget"]), policy=GroupPolicy(**d["policy"])),
           child_spec_factory=lambda d: ChildSpec(…, messages=tuple(d["messages"]), scopes=frozenset(…)))
```

**已证明的缝语义**（test_flow_composition，8 项，真实 EmployeeOrchestrator/LoopController/SlotPool/run_check/Workspace/seed_fixed_roster + 合成 FakeModel/临时目录）：
- R9 接头顺序 `submit→execute_task→test_step→release_slot→take→claim_finalize`（RecordingFlow 逐字断言）；
- B5 名额 `limit_for=cards.effective_parallel` 活读：parallel=1 时两流程并发仅 1 票持有，第二个排队不占线程；
- R10/R15 测试副本每轮重建（3 轮 3 个新目录）；run_check 真实子进程（`sys.executable -c`，零花费）；
- 测试不过→最多 2 轮 fix→「改满2轮」remainder 交回；核对员「不过」→fix→「通过」→finalize；
- 核对员模型没配好（seed 无 default_model_ref）→plan.review_on=False + 逐字原因，不派核对；
- R1 批量先建全部子 run 再 start（start 时刻 root 下 4 行）；B2 超时矩阵 scout180/worker300/analyst240/monitor600/reviewer240 经 resolver 透传到子 budget；
- R26 interrupt→flow.stopped+stop_reason+cancelled 汇报；R21/R22 view_pending/mark_reported 门禁（跳过 view 拒绝）。

**流程驱动关键决策**：`_drive_flow` 用 aggregate 轮询等待单个分支终态，**不在中途调 wait()**（employees wait 会终结 root，导致 fix/核对子 run 撞 PARENT_NOT_ACTIVE）；root 只在流程终态后收尾一次。fix 轮复用同一 root_task_id/工作间（R8），每轮新建子 run + 新测试副本。

## 5. 契约差异与自选默认（契约赢原则）

1. **TerminalPayload.details.incomplete**：events.md 散文要求终态 payload 带 `details.incomplete`，但冻结 `run-event.schema.json` TerminalPayload `additionalProperties:false` 只允许 `{state,last_seq,error}` → **schema 赢**：incomplete 放入 `error.details.incomplete`（error.code=CANCELLED）。
2. **interrupted 状态**：契约 RunResult.state 枚举无 interrupted（registry 内部有）→ 重启时非终态 run 映射为 `failed + recovery.resumable=true + reason="interrupted_by_restart"`（error=INTERNAL），recover 走 recovering→queued attempt+1。真实崩溃不写终态事件；recover 后新 attempt 可产生新终态（outbox 对 run.recovered 重置终态守卫，旧终态留作审计历史）。
3. **stats.memories 来源**：memory 属主无 count API → 用**冻结** `GET /internal/v1/embedding-profiles` 的 `migration.total`（属主报告的 ACL 可见记录数，非 run 侧猜测）；可配 `ATLAS_RUN_MEMORY_STATS_PATH` 切到未来的专用 stats 路由（additive 提案，见 §7）。memory 不可达 → 503，**不伪造 0**。
4. **审批恢复投影**：run 侧审批环轮询 tools `GET /api/v1/tool-approvals/{id}`，approved 后需 `approved_by/approved_at` 构造 ApprovalRef 重试（同 call_id/键，attempt 不变）。投影缺口已由 tools 属主 **c23d10b** 补齐（approved 时 10 键含 approved_by/at）；run 侧环经 VM202 活体 probe（approval-ring-success-20261122-101351）+ 本地 executor 级回归（test_approval_ring，真实 RunRegistry 终态路径）双重验证。投影缺字段时 run 保持 waiting_approval（不伪造审批）——该守卫亦有回归钉住。
5. **model 双面**：M1 model 服务（8111）只有 `/api/v1/models` + `/api/v1/chat/stream`；契约内部面是 `/internal/v1/models` + `/internal/v1/model:generate`。默认走 M1 面（开箱即用 E2E），`ATLAS_RUN_MODEL_CATALOG_PATH`/`ATLAS_RUN_MODEL_GENERATE_PATH` 可切契约面（含 `model:generate` 即启用契约 DTO + model.* 归一化）。两面都归一化为 orchestrator 内部事件词汇；M1 面出站消息转 OpenAI 形状且**不回传 reasoning_content**（M1 history 同行为）。
6. **legacy 消息持久化**：v1 run 创建时仅追加 spec.messages 的**最后一条 user 消息**（新轮次）到会话存储；早前上下文属同会话先前 run（避免重复写入）。legacy 未知 sid messages 返回 `[]`（M1 逐字行为）。
7. **派单批量拒绝策略**：任一 item 被 resolver 拒绝（如核对员模型没配好）→ 整批不派（保守 all-or-nothing，R2/B9 姿态），409 + details.rejections 逐条原因。
8. **HTTP-only 模式的超时默认**：未注入 timeout_policy 时，flow_total_cap/wait_seconds/batch_item_timeouts 用文档化本地镜像（45min/30s/1~600，与 employees 公开纯函数同语义）；注入后用真实模块。名额/流程接头在 HTTP-only 模式由 employees 侧 LoopController 组合承担（run 侧 flow 缝需进程内注入）。
9. **子 run 花费结算**：子终态时实际 steps/tool_calls/tokens 计入父（settle_child_budget），预留释放；并行子 run 预留制防事后超支（契约 run-model.md 预算）。
10. **错误消息卫生**：orchestrator 通用异常字符串仅保留白名单前缀（RunError/ModelStreamError/BudgetExceeded/JSON 参数错误），其余归约为 `run failed (<ExcType>)`，杜绝上游正文/宿主路径泄漏。

## 6. Deferred（本轮范围控制）

1. **真实 NATS relay**：outbox 已写 `run_events.published_at` 标记 + `/internal/v1/events/pending|mark-published` 面（employees 同构）；relay 由主 agent infra 承载（Wave #4）。
2. **mTLS/短时服务令牌**：内部信任=loopback 网络边界 + gateway 注入上下文（G0 #14 本轮全 loopback，同 gateway/tools/memory）。
3. **审批事件驱动恢复**：当前轮询 tools 投影（0.5s）；tools→run 推送需 additive 契约（§5.4 投影提案先行）。
4. **进程内 failed run 的 recover**：registry 终态记录不可逆（不改 M1 原语），进程内真终态 run 恢复=新 RunSpec；重启 interrupted 恢复已支持。
5. **dispatch HTTP-only 的 flow 接头**：fix 轮/核对环需进程内 flow/slots/check/build_copy 缝（employees router 无 resume/flow 端点）；HTTP 模式批量派单/状态/中断/评审可用。
6. **自动上下文压缩**：v1 run 对超 max_input_tokens 直接失败（不静默丢 system）；压缩经显式 compact 端点（legacy adapter 在 run 前调用）。run 内自动 compact + run.compacted 事件待 legacy v1-backed 切换时接。
7. **语音/桌面/企微 flag**：feature_flags 快照保存+子继承，运行时行为属后续工作流。
8. **Postgres 属主库**：本轮 SQLite（Wave 1 基线），MigrationSpec 见 §7；多副本幂等 nonce/分布式限流不在本轮。
9. **背压 DLQ/高水位暂停调度**：SSE 连接级背压已实现（有界队列+stream.backpressure+关流重连不丢）；outbox 高水位暂停新调度未接（容量淘汰已实现）。

## 7. MigrationSpec 提案（新表，交主 agent；migrations/ 未动）

```json
{
  "migration_id": "20261122000000_init_run",
  "service": "run",
  "schema_name": "run",
  "from_version": 0,
  "to_version": 1,
  "phase": "expand",
  "requires_downtime": false,
  "destructive": false,
  "prechecks": [
    "确认 run schema 不存在或 schema_version=0",
    "确认 PostgreSQL 目标库可写且备份恢复点可用",
    "确认 legacy SQLite sessions/messages 回填窗口（compatibility.md 属主切流）已排期"
  ],
  "steps": [
    "CREATE SCHEMA run; CREATE TABLE run.schema_migrations(version int, applied_at timestamptz)",
    "CREATE TABLE run.sessions(session_id text PRIMARY KEY, legacy_sid text UNIQUE, workspace_id text NOT NULL, title text, summary text, compacted_upto bigint DEFAULT 0, created_at timestamptz, updated_at timestamptz)",
    "CREATE TABLE run.messages(id bigserial PRIMARY KEY, session_id text REFERENCES run.sessions, workspace_id text NOT NULL, role text, content text, reasoning_content text, tool_calls jsonb, tool_call_id text, name text, created_at timestamptz)",
    "CREATE TABLE run.runs(run_id text PRIMARY KEY, parent_run_id text, session_id text, workspace_id text NOT NULL, principal_id text NOT NULL, state text CHECK(state IN ('queued','running','waiting_approval','cancelling','recovering','succeeded','failed','cancelled')), spec_json jsonb NOT NULL, attempt int DEFAULT 1, steps int DEFAULT 0, tool_calls int DEFAULT 0, input_tokens bigint DEFAULT 0, output_tokens bigint DEFAULT 0, reasoning_tokens bigint DEFAULT 0, cost_microusd bigint DEFAULT 0, output_content text, output_reasoning text, artifacts_json jsonb DEFAULT '[]', error_json jsonb, recovery_json jsonb, checkpoint_seq bigint DEFAULT 0, last_seq bigint DEFAULT 0, reserved_json jsonb DEFAULT '{}', cancel_requested boolean DEFAULT false, cancel_reason text, created_at timestamptz, started_at timestamptz, finished_at timestamptz)",
    "CREATE TABLE run.run_events(event_id text PRIMARY KEY, run_id text NOT NULL, seq bigint NOT NULL, type text NOT NULL, envelope_json jsonb NOT NULL, occurred_at timestamptz, published_at timestamptz, UNIQUE(run_id, seq))",
    "CREATE TABLE run.checkpoints(run_id text, seq bigint, attempt int, messages_json jsonb, pending_tool_json jsonb, created_at timestamptz, PRIMARY KEY(run_id, seq))",
    "CREATE TABLE run.idempotency_records(principal_id text, method text, canonical_route text, idempotency_key text, request_fingerprint char(64), state text CHECK(state IN ('in_flight','complete')), response_status int, response_body jsonb, operation_id text, created_at timestamptz, expires_at timestamptz, PRIMARY KEY(principal_id,method,canonical_route,idempotency_key))",
    "CREATE INDEX run_events_run ON run.run_events(run_id, seq); CREATE INDEX runs_parent ON run.runs(parent_run_id); CREATE INDEX idempotency_expires ON run.idempotency_records(expires_at)"
  ],
  "rollback": {"strategy": "drop_expansion", "verified_by": "空库回滚演练后核对 schema_version=0"},
  "owner": "run-service-owner"
}
```

领域状态与 outbox 同事务提交（契约 events.md）；终态条件更新（`UPDATE … WHERE state NOT IN (终态)`）保证先到者胜。legacy 回填（sessions/messages 从 M1 SQLite）按 compatibility.md 经属主 API/受控迁移，不跨库直写。

**additive 路由提案（未冻结，交主 agent 评审）**：
- memory 属主：`GET /internal/v1/stats?workspace_id → {memories}`（可选；当前用 embedding-profiles 投影替代）；tools 审批投影 approved 时补 `approved_by/approved_at`（§5.4）。
- run 属主 additive 面（本服务已实现，供 gateway/web 后续接线）：`POST /internal/v1/dispatch`（批量派单）、`POST /internal/v1/dispatch/flow`（代码/研究流程）、`GET /internal/v1/dispatch/{root}`、`POST /internal/v1/dispatch/{root}/interrupt`、`POST /internal/v1/dispatch/runs/{id}/review`、`GET /internal/v1/dispatch/reports/pending`、`POST /internal/v1/dispatch/reports/mark-reported`、`GET /internal/v1/events/pending`、`POST /internal/v1/events/mark-published`。

## 8. 配置（env > JSON 文件 > 默认）

| env | 默认 | 说明 |
|---|---|---|
| ATLAS_RUN_PORT / HOST（或 PORT/HOST） | 8102 / 127.0.0.1 | 监听 |
| ATLAS_RUN_DB | `<ATLAS_DATA\|./data>/run.db` | run 属主 SQLite（合成测试用临时路径） |
| ATLAS_RUN_MODEL_URL | http://127.0.0.1:8111 | model 属主 |
| ATLAS_RUN_MODEL_CATALOG_PATH / MODEL_GENERATE_PATH | /api/v1/models / /api/v1/chat/stream | M1 面；契约面设 /internal/v1/models / /internal/v1/model:generate |
| ATLAS_RUN_TOOLS_URL / MEMORY_URL | http://127.0.0.1:8103 / :8104 | tools/memory 属主 |
| ATLAS_RUN_EMPLOYEES_URL | 空 | 配置后自动启用 employees HTTP 缝 |
| ATLAS_RUN_MEMORY_STATS_PATH | 空 | 专用 memory stats 路由（空=embedding-profiles 投影） |
| ATLAS_RUN_WORKSPACE_ID / PRINCIPAL_ID | ws_…002 / usr_…005 | 单租户绑定（与 gateway/web 一致） |
| ATLAS_RUN_UPSTREAM_TIMEOUT_MS | 30000 | 出站超时；X-Deadline-At 只能缩短 |
| ATLAS_RUN_REPLAY_WINDOW_SECONDS / REPLAY_CAPACITY | 3600 / 10000 | Wave #4 开发基线，status 公布 |
| ATLAS_RUN_HEARTBEAT_SEC | 15 | SSE 心跳 |
| ATLAS_RUN_SSE_QUEUE_CAPACITY / SSE_BACKPRESSURE_CLOSE_SEC | 256 / 5 | 连接级背压 |
| ATLAS_RUN_MAX_CONCURRENT_RUNS | 8 | worker 并发（超出排队 queued） |
| ATLAS_RUN_CANCEL_GRACE_SEC | 5 | 取消宽限 |
| ATLAS_RUN_APPROVAL_POLL_SEC | 0.5 | 审批轮询 |
| ATLAS_RUN_CTX_WINDOW / RESERVED_OUTPUT / HEADROOM / COMPACT_AT / KEEP_RECENT | 1000000/131072/16384/推导/6 | 压缩预算（M1 公式） |
| ATLAS_RUN_DISPATCH_BATCH_LIMIT / TURN_LIMIT / MAX_CONCURRENCY | 10 / 20 / 4 | 派单配额（B9 保守默认） |
| ATLAS_RUN_IDEMPOTENCY_TTL_SEC | 86400 | 幂等保留 24h |
| ATLAS_RUN_FEATURE_FLAGS | {"reasoning.raw_internal":false,…} | 服务端唯一真源；RunSpec 快照保存 |

无任何凭据配置项——model 属主持有上游 key（SecretRef 规则 2）。

## 9. 测试（180 项）

```
python -m pytest tests/modules/run -q -p no:cacheprovider
```

| 文件 | 项数 | 覆盖 |
|---|---|---|
| test_dto.py | 18 | 冻结 schema jsonschema 交叉验证（往返+payload 分支）、extra=forbid、ID/budget/RFC3339/uniqueItems 负例 |
| test_create_run.py | 32 | 202 形状、全生命周期事件序列+快照过冻结 schema、工具环（call_id 映射/稳定键/上下文头）、spoof/remote/scope/无效头 400/403、预算四限、reasoning 剥离/放行、model 失败结构化不泄漏、契约 model:generate 面 |
| test_idempotency.py | 9 | replay/reuse/in-flight/失败释放/TTL/request_id 排除/principal 作用域/路由作用域/begin 语义 |
| test_sse.py | 17 | after_seq/Last-Event-ID/同位校验/409/410 形状+快照恢复/淘汰墓碑/终态重连/心跳无 id（真 TCP）/背压关流+重连不丢（生成器级确定性）/断连不取消/真增量（真 TCP gated model） |
| test_cancel.py | 10 | 事件顺序+partial 持久化（真 TCP 中途取消）/幂等/终态 409/queued 取消不 start/宽限 incomplete+工具 cancel/级联子 run/registry 中介/body 校验 |
| test_children.py | 11 | 202+父链接/scopes 交集/预算预留 422/并行预留/父终态拒派/未知父 404/路径不符 400/子失败不连坐/花费结算入父/同 API 读子 |
| test_recover.py | 12 | If-Match 必需/不符/终态/unknown 422 禁重放/deadline 过期/queued attempt+1 不重置/重启 interrupted 恢复/checkpoint committed 续跑不重执行/unknown 阻断/空 body |
| test_approval_ring.py | 6 | **executor 级审批环（真实 RunRegistry 终态路径）**：approval_required→waiting_approval→:approve(usr_)→10 键投影→自动 retry（同 call_id/稳定键/单次消费）→**succeeded 终态+registry SUCCEEDED**；denied→APPROVAL_INVALID；reject_required 即失败；waiting 中 cancel 合法；投影缺审批人不伪造 ref 持续等待；双工具环连续审批后终态合法 |
| test_legacy.py | 14 | sessions/messages 逐字形状（epoch/0-1/无 reasoning）/未知 sid []/compact 三元组+阈值+摘要前馈+经 model 属主+失败 stage/stats 三键+属主来源+不可达 503/workspace 门禁 |
| test_health.py | 9 | live 零下游/ready 仅自身≤500ms/schema 缺失 503/config 错误 503/status 无秘密无路径/remote 403/无效 request-id/404 包络 |
| test_dispatch.py | 17 | 先建全部再 start/拒绝不派/批量配额逐字文案/注入 quota 映射/超时矩阵透传/前台转后台/中断/评审/汇报门禁/未接线 503/HTTP 适配器（真 employees router 形状 fake）+错误包络映射 |
| test_flow_composition.py | 8 | **真实 employees 公开缝**：R9 接头顺序/B5 名额活读/R10 副本每轮重建/fix 轮耗尽 remainder/核对不过→fix→通过/核对员模型门禁/R1 批量先建后 start/B2 矩阵/R26 中断汇报 |
| test_clients.py | 17 | 共享 SSL ctx/毒代理 env 真 TCP 忽略/不可达映射/deadline 取早/tools 包络保留+5xx 归一化/审批环客户端级 poll+retry/model 双面归一化/OpenAI 消息转换/memory 投影计数 |

### 9.1 审批环漏 await bug 修复记录（2026-11-22，主 agent 活体复验回派）

- **根因**：`execution.py` `_wait_approval` finally 块调用 **async** 的 `RunRegistry.transition` 漏 `await` → 协程从未执行（VM202 svc-run.log `RuntimeWarning: coroutine 'RunRegistry.transition' was never awaited`）→ registry 卡 WAITING_APPROVAL → orchestrator 终态转换 `waiting_approval -> succeeded` 非法 → ValueError → 终态 failed INTERNAL「run failed (ValueError)」。repository 侧已回 running、工具 retry 与模型终答均已成功，唯独 registry 终态炸。
- **为何原 174 项没抓**：审批投影缺口补齐前环永远 waiting 至 deadline 只能 cancel（WAITING_APPROVAL→CANCELLING 合法，且 cancel 时 repository state≠waiting_approval 跳过 finally 转换）；test_clients 只驱动客户端级 poll+retry，未驱动 executor+真实 registry 终态路径。tools c23d10b 补齐投影后首次走通 approve→retry→succeed 即触雷（活体 probe run_65b408f4）。
- **修复**：finally 块 `await self.registry.transition(...)`（一行；registry.py 本就是 async，M1 原语零改动）。
- **回归先红后绿**：test_approval_ring 修前复现 `'failed' != 'succeeded'` + error `INTERNAL "run failed (ValueError)"` 逐字（证据 `tests/modules/run/red-evidence-approval-ring.txt`）；修后 6/6 绿，且 `-W error::RuntimeWarning` 下全绿（证明该路径无未 await 协程残留）。
- **同类排查**：全量审计 services/run 所有 async 调用点（registry.create/transition/cancel/mark_cancelled、outbox.publish、tools/model/memory client、dispatcher/flow 缝、router→service）——**仅此一处漏 await**；4 处未 await 的 `flow.*` 调用（submit/release_slot/interrupt/get）本就是 LoopController 同步方法，正确。

fake upstream 默认**进程内 ASGI 虚拟端口（18700+ 段）**注入 `transport_factory`——零 socket 竞态；**虚拟端口以 bound（不 listen）socket 预留**：本机 TCP 动态端口范围起始 1024（`netsh int ipv4 show dynamicport tcp`），OS 分配的临时端口（LiveServer/start_real 端口 0）可能落入 18700+ 段造成 transport_factory 误路由（整套偶发 404/挂起的根因之一），预留后 OS 不会分配已 bind 端口，碰撞消除。需要真 TCP 时序的用例（增量 SSE/心跳/中途取消 partial/毒代理）用端口 0 真实 server（uvicorn `timeout_graceful_shutdown=3`，fake model `start_real()` 线程服务器）。

**Windows 开发机环境注记**（与 gateway/employees 交付同款）：本机当前有 3 个长跑高 CPU 进程（非本工作流），并行高负载下整套运行偶发 OS 级 loopback/proactor 停顿（随机位点、低 CPU、单独文件/分批稳定全绿；本轮实测整套重跑即绿）。已做收敛：wait_state 单 client 复用轮询（Defender 放大 httpx client 构造）、共享 SSL ctx、trust_env=False、建连 retries=2、uvicorn 优雅退出 3s、虚拟端口预留。`ATLAS_RUN_TEST_WATCHDOG=<秒>` 可武装 faulthandler 全线程栈 dump（默认关；**勿设短于整套预期时长**——到期 `exit=True` 会终止仍在正常跑的整套，高负载下整套可达数分钟）。**门禁权威在 VM202 Debian13（epoll，无此病理）**。

## 10. 红线自查

零花费（FakeModel/合成 DB/`sys.executable -c` 合成测试命令，无真实上游）；不运行目标程序（AtlasOS.exe/Setup/wgc）；凭据不打印不落盘不提交（服务无凭据配置项，model 属主持 key）；未 git commit；未 SSH；未 pip；未动 app.py/store.py/tools.py/contracts/migrations/其他 services/web/tests/baseline|contract；**services/run 四个 M1 原语文件零改动**（git diff 验证）；不碰 ~/.dsh。
