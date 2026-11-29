# scheduler 服务（Wave 1 · employees+scheduler 工作流）

状态：**本地测试全绿**（`python -m pytest tests/modules/employees_scheduler -q -p no:cacheprovider`，137 项，其中 scheduler 相关 18 项：原有 7＋本轮新增 11）。
最高约束：`docs/G0.md`（有副作用定时任务漏跑不补，只读最多补一次）＋ `contracts/`（冻结）。
行为参考：spec §5.4 B15（重启提醒/补存）；调度本体（cron/interval/once、IANA 时区、名额并发）为原有实现，本轮核验语义并补齐 outbox 与漏跑边界。

## 1. 模块地图

| 文件 | 职责 |
|---|---|
| `models.py` | ScheduleSpec（新增可选 workspace_id/principal_id 绑定字段）/JobOutcome/显式时区 cron 解析/due_plan |
| `repository.py` | 属主 SQLite：schedules/occurrences（schedule_id+scheduled_for 幂等）；**新** scheduler_events outbox（与状态变更同事务）；schema v2（v1 additive 升级）；**新** cancel_missed_queued_side_effects |
| `service.py` | 单属主 poller、有界 worker、restart recovery（**新**：回收排队中的有副作用漏跑）、board 快照 |
| `provider.py` | 显式 handler 注册表（无动态 import、无隐式副作用） |
| `router.py` | HTTP 适配（原有端点不变）＋ 新增：`GET /events`、`GET /occurrences/{id}/events`、`POST /events/mark-published` |
| `health.py` | readiness＋MigrationSpec 提案暴露 |

## 2. G0 漏跑策略符合性矩阵

| 场景 | 策略 | 状态 | 实现 | 回归 |
|---|---|---|---|---|
| 重启 recovery：有副作用 schedule 错过 N 次 | 不补；记 cancelled/MISSED_SIDE_EFFECT＋`schedule.missed.skipped` 事件 | ✅ | `repository.enqueue_due(recovery=True)` | test_scheduler.test_restart_backfills…；test_outbox.test_missed_side_effect… |
| 重启 recovery：只读 schedule 错过 N 次 | 最多补一次（合并到最新一次，coalesced=N-1） | ✅ | 同上（allow_run=read_only） | test_scheduler_policy.test_readonly_backfill_coalesces… |
| **重启前已排队未派发的有副作用 occurrence** | **不补**：recovery 时取消（MISSED_SIDE_EFFECT），不再派发 | 🔧 本轮缺口补齐 | `repository.cancel_missed_queued_side_effects`＋`service.recover` | test_scheduler_policy.test_queued_side_effect_before_restart… |
| 重启前已排队未派发的只读 occurrence | 保留，照常跑一次 | ✅ | 同上（read_only 跳过取消） | test_scheduler_policy（waiting/readonly 路径） |
| once  schedule 错过（停机期间） | 只读补一次；有副作用不补 | 🔧 边界回归 | due_plan once 分支 | test_scheduler_policy.test_once_schedules_during_downtime |
| 重复 recovery/poll | 不重复补跑、不重复建 occurrence | ✅ | next_run_at 前移＋UNIQUE(schedule_id,scheduled_for) | test_scheduler_policy（重复 recover 断言）；test_scheduler.test_occurrence_deduplication… |
| 运行中（非重启）poll 错过多个间隔 | 合并到最新一次照常跑（不属「漏跑不补」范畴） | ✅ | enqueue_due(recovery=False) | test_scheduler_policy.test_live_poll_coalesces… |
| running 中进程重启 | interrupted，不自动续跑，须显式 retry | ✅ | recover_running/mark_interrupted | test_scheduler.test_restart_marks_running_interrupted… |
| waiting（等审批）跨重启 | 保持 waiting，等显式 complete | ✅ 边界回归 | recovery 只动 running/queued | test_scheduler_policy.test_waiting_job_survives_restart… |
| disabled schedule | 永不入队 | ✅ 边界回归 | enqueue_due enabled 检查 | test_scheduler_policy.test_disabled_schedule_never_enqueues |
| cron 错过区间过大（>10000 次） | 拒绝并提示前移 start_at，不静默补 | ✅ 边界回归 | due_plan MISSED_RANGE_TOO_LARGE | test_scheduler_policy.test_cron_missed_range_too_large… |
| 终态不可覆盖/取消幂等/retry 复用 occurrence | 条件更新保证 | ✅ | _finish_running/request_cancel/retry | test_scheduler.test_failure_cannot_be_overwritten… |

## 3. Outbox 事件（contracts/events.md）

- **同事务**：所有 occurrence 生命周期与 schedule 变更在 `_tx` 内写状态＋`scheduler_events`，无「先提交后发 bus」窗口。
- **信封**：完整 13 字段；非 run 服务事件 `seq=0`、`run_id/parent_run_id=null`、`producer="scheduler"`、`persistence="durable"`、`schema_version=1`；type 目录：
  `schedule.created` / `schedule.updated` / `schedule.missed.skipped` /
  `schedule.occurrence.queued|started|succeeded|failed|cancelled|cancel_requested|waiting|interrupted`。
- **request_id**：每个 occurrence 创建时生成一个根 request，其全部生命周期事件沿用（异步后续保留根 request）；v1 旧行在首个事件时补生成。
- **workspace/principal 绑定**：ScheduleSpec 显式携带优先；缺省绑定服务端配置的本地默认（单租户开发基线，Wave #1）：
  `LOCAL_DEV_WORKSPACE_ID=ws_00000000-0000-7000-8000-000000000000`、`LOCAL_DEV_PRINCIPAL_ID=svc_00000000-0000-7000-8000-000000000000`（可经 `SchedulerRepository(workspace_id=…, principal_id=…)` 覆盖；生产由 gateway 绑定真实值，不信任正文租户声明）。
- **至少一次＋消费侧幂等**：`GET /events?unpublished_only=true` 供 relay 拉取，`POST /events/mark-published` 发布后标记；重复投递由消费者按 `(consumer_name,event_id)` 去重（test_outbox 模拟验证）。真实 NATS relay 由主 agent infra 承载。
- **顺序**：list_events 按 rowid（插入序）返回，避免同刻时间戳 tie-break 乱序。

## 4. MigrationSpec 提案（交主 agent；migrations/ 未动）

`repository.MIGRATION_SPEC`（v1→v2，expand，非破坏，不停服）：
- `occurrences` 增列 request_id（可空；旧行首事件时补生成）。
- 新表 `scheduler_events`（event_id 主键、envelope_json、published_at、created_at）＋ pending 索引。
- 旧库打开即自动 additive 升级；v1 代码忽略新列/新表仍可运行；rollback=drop_expansion。
- 回归：test_outbox.test_v1_database_upgrades_additively。

## 5. 已知限制 / 契约差异

1. **cron DST**：next_cron_after 按 UTC 分钟步进转本地时区匹配——春季跳变缺口内的本地时间自然跳过；秋季回拨重叠小时可能触发两次（同一 UTC 分钟只匹配一次，但重叠的两个 UTC 分钟对应同一本地钟点）。IANA 时区语义以显式 timezone_name 为准；如需「重叠只跑一次」需后续加 fold 去重（deferred，未蒸馏出原版行为）。
2. **本地默认绑定**（§3）是开发基线自选值，spec/契约未给单租户默认 workspace 的具体 UUID；生产部署必须由 gateway/配置覆盖。
3. **trigger 幂等**：同一秒重复 trigger 命中 UNIQUE(schedule_id,scheduled_for) 返回既有 occurrence（不新建、不发新事件）——与原版「手动触发」语义一致。
4. **poll_interval=0.25s** 与 spec run_check 的 0.25s 节拍一致，属自选默认（可配置）。
5. 事件 replay 窗口：scheduler 事件为非 run 事件（seq=0），保留策略由 relay/消费侧负责；outbox 未做容量修剪（本轮量级小，deferred 到 infra 门禁）。

## 6. 红线自查

零花费（合成 handler/合成 DB）；不运行目标程序；凭据不落盘不打印不提交；未 git commit；未 SSH；未 pip；未动共享文件/契约/迁移目录/其他工作流目录。