"""Reviewable PostgreSQL migration proposals; nothing here executes deployment."""
from __future__ import annotations

MIGRATION_SPECS = [
    {
        "migration_id": "20261120120000_init_memory",
        "service": "memory",
        "schema_name": "memory",
        "from_version": 0,
        "to_version": 1,
        "phase": "expand",
        "requires_downtime": False,
        "destructive": False,
        "prechecks": [
            "确认 memory.schema_migrations 当前版本为 0，且应用与迁移 owner role 分离",
            "确认备份恢复点、依赖服务兼容窗口、锁等待与至少 10 GiB 剩余磁盘",
            "确认 legacy SQLite 回填前只进入隔离 quarantine workspace，不猜测 owner",
            "确认自动记忆（含 INTERNAL_CALL save_memory）只写入 candidates，激素/关系词表与 0..1 取值校验在应用层就位",
        ],
        "steps": [
            "仅在 memory schema 创建 records、candidates、embedding_profiles、embeddings 与幂等表",
            "创建 personality_documents/personality_revisions，版本与变量 JSON 均保留审计；workspace scope 文档即 genome 占位容器，不另建 genome 表",
            "创建 emotion_states（PRIMARY KEY(workspace_id, owner_principal_id)，values_json/changed_at/updated_at）；激素5维+关系7维取值0..1，时间衰减只在读取时惰性计算不落盘，upsert 用 ON CONFLICT DO UPDATE",
            "向量首版使用 BYTEA + 精确 cosine；建立(workspace_id,profile_id)与(memory_id,revision,content_sha256)索引",
            "pgvector 或 sqlite-vec 只作为后续独立 expand 决策，本 Spec 不声明已安装或已验证 ANN",
        ],
        "rollback": {
            "strategy": "drop_expansion",
            "verified_by": "仅对确认无生产数据的空 schema 演练 drop_expansion；否则 forward_fix",
        },
        "owner": "memory-service-owner",
    },
    {
        "migration_id": "20261120120100_backfill_memory_vectors",
        "service": "memory",
        "schema_name": "memory",
        "from_version": 1,
        "to_version": 2,
        "phase": "backfill",
        "requires_downtime": False,
        "destructive": False,
        "prechecks": [
            "确认 expand 版本为 1、旧读路径仍可用、模型及 tokenizer 不可变 digest 与许可证已审批",
            "确认有界批量、checkpoint、暂停条件、磁盘与备份恢复点均有效",
        ],
        "steps": [
            "按 memory_id+revision+content_sha256 幂等回填，每批独立事务并保存 checkpoint",
            "只把 hash/revision 匹配且完整的向量标记 ready；失败批可重试且不覆盖其他 profile",
            "按 workspace/profile 核对行数与召回 golden；完成前不切换默认读 profile",
        ],
        "rollback": {
            "strategy": "forward_fix",
            "verified_by": "暂停回填并继续旧 profile 读路径；核对 checkpoint 与行数，不删除旧向量",
        },
        "owner": "memory-service-owner",
    },
]

# A destructive contract migration is deliberately absent until all old readers
# are proven stopped and privacy/retention owners approve a separate release.
CONTRACT_MIGRATION_STATUS = "not_proposed"
