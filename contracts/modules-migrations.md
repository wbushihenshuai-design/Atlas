# ModuleHooks 与 MigrationSpec

Schemas：[ModuleHooks](schemas/module-hooks.schema.json)、[MigrationSpec](schemas/migration-spec.schema.json)。本文件只定义扩展与迁移契约，不授权安装模块或执行部署。

## 模块边界

模块是显式注册的扩展，不是可任意 import 服务内部代码、读取环境变量或直连数据库的插件。每个模块声明 ModuleHooks，由属主服务校验 `module_id/version/api_version/permissions/subscriptions/hooks`。

| hook | 同步语义 | 可修改内容 |
|---|---|---|
| `on_run_start` | 可拒绝；按 order 执行 | 仅声明的 RunSpec metadata/allowed flag，不可改 principal/workspace |
| `on_model_request` | 可拒绝；受剩余 deadline 限制 | 声明的 messages/model 参数，不可注入 SecretRef |
| `on_tool_call` | 可拒绝；可要求审批 | 不允许把 denied 改为 approved，不可换 workspace |
| `on_tool_result` | 可失败或继续 | 可裁剪 output，不可伪造 effect=committed |
| `on_run_end` | 异步审计优先 | 不改终态 |
| `on_memory_write` | 可拒绝或脱敏 | 不改 owner/workspace/source_run_id |
| `on_channel_message` | 可拒绝入站/出站 | 不伪造 principal、receipt 或外部签名 |

### HookCall 执行规则

- 每次调用有唯一 `hook_call_id`、原始 request/workspace/run、`schema_version` 和 deadline；上下文最小化，只传声明所需字段。
- `sync` 在事务外调用，默认 1000ms、ToolSpec 可声明至 30000ms；调用期间不持有数据库锁。返回字段经 JSON Schema 再校验。
- `async` 经 durable outbox 投递，不阻塞主流程；接收方至少一次去重。async 不得声明 `failure=deny` 来事后反转已提交动作。
- 同 `order` 按 module_id 字典序，所有顺序可预测。`failure=continue` 记录错误继续，`deny` 拒绝当前动作，`fail_run` 使 run 结构化失败。
- 非幂等 hook 不自动重试；幂等 hook 使用稳定 hook_call_id。模块超时不可被解释为批准。
- 模块只能经宿主提供的窄 API 访问资源，仍携带原 principal 并做 ACL；没有“模块特权绕过”。事件里不得出现 secret。
- 注册、升级、禁用由受控管理面执行并写审计；信任来源、签名与安装权限见[开放问题](open-questions.md)，不能由实现 agent 自行放开。

## MigrationSpec

每个 migration 只修改 `service == schema_name 属主` 的 PostgreSQL schema。公共数据库实例不是共享数据通道；跨服务数据搬移必须调用属主导出/导入 API 或消费事件，并单独核验。

| phase | 允许的改动 | 发布要求 |
|---|---|---|
| `expand` | 新表/列/索引、可空字段、兼容默认值 | 新旧代码均可运行；禁止同时 drop/rename 旧字段 |
| `backfill` | 小批、可恢复、幂等的数据回填 | 有进度、限流、校验和暂停条件；不持长事务 |
| `contract` | 删除旧列/索引/兼容代码依赖 | 必须在确认所有版本不再读写的后续发布，单独 Spec |

Spec 至少填写 from/to version、破坏性、是否停服、prechecks、steps、rollback 与 owner。SQL 文件不是本 Schema 的替代；Spec 描述可验证的运维语义。

### 执行不变量

1. `to_version = from_version + 1`；服务启动检查自己的 schema_migrations，版本不符不 ready。
2. migration 使用独立 owner role 和受控锁超时；应用运行 role 不应拥有 DDL。禁止跨 schema `GRANT` 作为“临时方案”。
3. prechecks 至少验证当前版本、剩余磁盘、锁等待、备份/恢复点以及依赖服务兼容窗口。
4. backfill 批提交并保存 checkpoint；重跑不产生重复数据。回填校验使用行数 + 业务不变量，不只看脚本 exit 0。
5. 默认 rollback 为 `forward_fix`；`restore_backup` 需要明确 RPO/RTO 与批准，不能当作无损失按钮。`drop_expansion` 只允许尚未承载生产数据的新结构。
6. destructive=true 或 requires_downtime=true 必须单独审批与维护窗口；普通实现 agent 不得自行执行。
7. 数据迁移完成后更新 ready 版本；回滚应用代码前必须证明旧代码兼容当前 schema。

## 从单体拆分的数据顺序

推荐按 `expand → 属主 API 双写/迁移 → 校验 → 切读 → 延迟 contract` 分服务推进，而不是一次性复制 SQLite 后让所有服务共库。每一步以 RunSpec/ToolResult/MemoryRecord 等契约为边界，保留原 request/run/session ID 映射和审计时间；切读前禁止双属主写同一新表。
