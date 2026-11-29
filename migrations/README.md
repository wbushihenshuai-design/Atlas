# 数据库迁移纪律

## 原则

1. **先备份、再迁移、可回滚。**任何真实迁移都由主 agent 执行，子 agent 只用合成数据库。
2. 每次迁移有全局递增 `migration_id`、来源版本、目标版本、前置检查、执行、校验与回滚/前滚说明。
3. PostgreSQL 中各服务使用独立 schema 与最小权限账号；服务不得跨 schema 读写其他服务数据。
4. 迁移必须幂等：重复执行不产生重复会话、消息、记忆、任务 occurrence 或外部副作用。
5. 切换只允许单写，不做长期双写；shadow 阶段只读对比，失败可回到旧 SQLite。

## M1 → 微服务数据层路径

1. 对运行中的 SQLite 使用 Python `sqlite3.Connection.backup()` 做一致性快照，记录会话/消息/记忆/摘要行数与文件 SHA-256。
2. 导出规范化 JSONL（含原 ID、时间戳、工具调用与摘要水位），密钥不进入导出物。
3. 在临时 PostgreSQL 中执行 schema 创建与导入，核对数量、外键、ID 映射、压缩水位和权限。
4. 运行 golden read 对比：会话列表、历史顺序、记忆召回、摘要、压缩后继续对话。
5. 通过后才切换写路径；异常时恢复旧服务和旧 SQLite，保留失败现场。
6. 迁移期间正在执行的 run 标为 `interrupted`，不得重复执行外部副作用。

## 文件约定

- `migrations/NNNN_description.sql`：仅 DDL，禁止隐式跨服务依赖。
- `migrations/NNNN_description.md`：前置条件、数据对账和回滚/前滚步骤。
- `migrations/manifest.json`：版本、checksum、依赖与执行顺序。

真实数据库文件、备份和凭据均不得提交到仓库。
