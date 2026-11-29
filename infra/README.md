# 基础设施（G0 声明，未部署）

`compose.yml` 仅声明两个开发基础设施：

- PostgreSQL 17：单一实例，按服务创建独立 database/schema 与最小权限账号；不允许服务互相直写表。
- NATS：轻量事件总线，承载 run/event/审计；客户端 SSE 不代替服务间事件流。

两个端口都只绑定 `127.0.0.1`。内存上限：Postgres 768 MiB、NATS 128 MiB，符合 VM202 限资源方案。

## 使用纪律

1. 主 agent 在本地 `.env` 注入 `POSTGRES_PASSWORD` 与 `NATS_TOKEN`；文件已 gitignore，禁止提交。
2. G0 只冻结配置，不自动启动；启动前先确认 Docker 可用且不碰现有容器。
3. 生产数据迁移、备份与恢复由主 agent 执行；子 agent 只用临时实例与合成数据。
4. 服务账号按最小权限分配，应用代码不得使用超级用户连接其他服务 schema。
5. 任一基础设施故障时，服务必须健康降级，不得静默切换 SQLite 并造成双写分叉。

后续数据库初始化脚本由主 agent 在 `migrations/` 中统一维护。
