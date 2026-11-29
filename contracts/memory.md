# 记忆与 embedding

Schemas：[MemoryRecord](schemas/memory-record.schema.json)、[MemorySearchRequest/Response](schemas/memory-search.schema.json)。

## 所有权与接口

`memory` 独占 `memory` schema。run 通过 API 取得召回快照，工具 `memory_save/memory_search` 由 tools 调用同一 API；禁止 tools 再注入一个直接操作数据库的 callback。

| 接口 | 语义 |
|---|---|
| `POST /internal/v1/memories` | 创建记忆，正文为 MemoryRecord 的可写字段 + request context；支持 Idempotency-Key |
| `POST /internal/v1/memories:search` | MemorySearchRequest，按 principal/workspace 过滤 |
| `GET /internal/v1/memories/{memory_id}` | 单条读取，不泄露他 workspace 是否存在 |
| `PATCH /internal/v1/memories/{memory_id}` | `If-Match` revision 更新；文本变化使旧 embedding 失效 |
| `DELETE /internal/v1/memories/{memory_id}` | 同事务/可恢复流程删除记录、FTS 与所有向量版本 |
| `GET /internal/v1/embedding-profiles` | 可用 profile、状态、dimensions、迁移进度 |

`kind` 固定为 `fact|preference|task|episode`。`visibility=principal` 仅 owner 可读，`workspace` 还需调用方具有 `memory:read`。session_id/source_run_id 是溯源，不替代 ACL。

## 写入与召回

- 自动记忆必须由显式策略触发，并保留 source_run_id/session_id；不能沿用“文本包含‘我/记住/喜欢’就写”的隐式规则作为 v1 默认。
- MemoryRecord.text 是事实正文，不拼接向量、模型标签或权限信息。revision 更新文本后 `content_sha256` 必须重算。
- keyword 使用 FTS；semantic 使用指定 embedding profile；hybrid 分别取候选后在服务内融合。响应标明实际 mode/profile，分数只在同 mode/profile 内比较。
- limit 默认 5、最大 50；过期记忆默认不返回。检索失败必须返回结构化错误，不能像当前 `store.recall()` 一样静默退回“最近 N 条”造成无关记忆注入。
- run 将召回结果作为带 source memory_id 的上下文快照保存，以便审计“当时看到了什么”；之后修改记忆不会篡改旧 run 快照。

## embedding 版本是不可变 profile

`Embedding` 的以下字段共同构成 `profile_id` 的不可变定义：

| 字段 | 示例 | 变更影响 |
|---|---|---|
| `model` + `model_revision` | `bge-large-zh-v1.5` + 上游不可变 digest | 必须新 profile |
| `tokenizer_revision` | tokenizer 文件 digest | 必须新 profile |
| `dimensions` | `1024` | 不同维度绝不共索引 |
| `normalization` / `distance` | `l2` / `cosine` | 改变即新 profile |
| `content_sha256` | 对规范化 UTF-8 正文的 SHA-256 | 用于跳过重复嵌入和检测陈旧向量 |

物理索引键至少为 `(workspace_id, embedding_profile_id)`，单条向量还记录 `(memory_id,revision,content_sha256)`。**禁止跨 profile 直接计算相似度、比较分数或写进同一向量列。**

## 升级与删除

1. `expand`：注册新 profile 并创建独立索引，旧 profile 继续服务。
2. `backfill`：按 memory_id+revision 增量嵌入，批量有界、可重试；只有 `status=ready` 且 hash 匹配的向量可检索。
3. 切换默认读 profile 后可短期双读；双读按 memory_id 去重，不将两个 profile 的原始 cosine 分数直接相加，使用各自归一化/排名融合。
4. 校验召回和 backfill 完成后切换；旧索引按独立 MigrationSpec 延迟 `contract`，不能在第一版同时删旧向量。
5. 删除/遗忘请求必须覆盖所有 profile、缓存和 FTS；run 的历史审计快照是否删除由隐私政策决定，但不能因旧索引残留继续被召回。

当前 SQLite FTS 的迁移映射见 [compatibility.md](compatibility.md)；PostgreSQL schema、具体向量扩展与模型上线选择属于部署决策，不在本契约暗定。
