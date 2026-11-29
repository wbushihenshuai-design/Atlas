# SearXNG 非生产部署草案

> **未启动、未验收、未修改生产 Docker。** 本目录只是评审输入，不是可宣称完成的 SearXNG 集成。`compose.draft.yml` 故意设置 `restart: "no"`，镜像必须由主 agent 明确选择经过批准的 tag 或不可变 digest。

## 网络边界

```mermaid
flowchart LR
  A[atlas web tool] -->|POST 127.0.0.1:8888/search| N[loopback nginx draft]
  N -->|127.0.0.1:8889, 10 req/min/IP| S[SearXNG container]
  S -->|internal limiter-backend only| R[Redis: no published port]
  S -->|explicit outbound proxy or direct HTTPS| E[approved search engines]
```

- 容器内 `bind_address=0.0.0.0` 只用于接受容器网络流量；宿主机唯一发布地址是 `127.0.0.1:8889`。
- 应用只访问代理 `127.0.0.1:8888`；代理覆盖 `X-Forwarded-For`，不信任调用方提供的转发头。
- Redis 仅在独立 `internal` 网络，无宿主机端口。SearXNG 保留外网 egress 才能查询搜索引擎。
- 草案只允许 `POST /search`，`limit_req=10r/m`、`burst=5`、单 IP 两连接；429 返回 `Retry-After`。这不是应用登录限流的替代品。
- 代理关闭访问日志，避免查询词落盘；应用层也必须按敏感数据政策处理查询与结果。

## 文件

| 文件 | 用途 |
|---|---|
| `compose.draft.yml` | SearXNG + Redis，资源限制、只读根文件系统、loopback 发布 |
| `settings.yml.draft` | limiter、POST、超时、连接池、非公共实例；空 `secret_key` 使缺失密钥时失败关闭 |
| `nginx.conf.draft` | loopback API 代理、限流、请求头覆盖、方法与 body 限制 |

## 主 agent 评审后才能执行的步骤

1. 选择经过供应链审核的 SearXNG/Redis 镜像并记录 digest；不得使用漂移的 `latest`。
2. 确认所选 SearXNG 镜像 entrypoint 确实把 `SEARXNG_SECRET` 应用到 `secret_key`。若不支持，生成独立 `settings.yml`，以 0600 挂载；不得使用草案中的空值或硬编码值启动。
3. 本地 env 文件保持 0600、不得提交。注意 compose `environment` 和代理 URL 可能经 `docker inspect` 暴露；生产应改用受控挂载，代理 URL 不嵌入账号密码。
4. 只执行配置解析和 `nginx -t`，先在隔离环境验证镜像 healthcheck、Redis limiter 和只读/tmpfs 兼容性。配置渲染日志不得包含秘密。
5. 如需代理，仅设置 `SEARXNG_OUTBOUND_HTTP_PROXY` / `SEARXNG_OUTBOUND_HTTPS_PROXY`。它只作用于 SearXNG 出网，不修改模型路由、不改全局代理。
6. 验收搜索引擎 429/超时、代理 429、DNS/重定向行为、JSON 格式和响应大小；不得通过放大 burst 或关闭 limiter 来消错。
7. 远程开放必须另走 gateway 认证、授权、CSRF 与审计设计；loopback SearXNG 端口不得直接映射公网或 tailnet。

可用于主 agent 的只读静态校验命令（**WS8 未执行**）：

```sh
docker compose --env-file /path/to/local-0600.env -f delivery/searxng/compose.draft.yml config --quiet
nginx -t -c /path/to/approved-nginx.conf
```

这里没有任何 `docker compose up`、生产容器变更或真实搜索请求。
