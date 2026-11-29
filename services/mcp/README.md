# WS3a MCP client and ToolProvider adapter — Wave 1 (skills+mcp)

Status: `tests/modules/skills_mcp` 全绿（64 项，含本轮新增负例/生命周期回归）。
契约边界：本包只做 MCP 客户端 + ToolSpec 投影适配器；ACL/审批/幂等/ToolResult
持久化仍归 `tools` 属主（contracts/tools-artifacts.md）。不 import 其他工作流
内部实现，不改 app.py/store.py/tools.py/contracts/migrations。

## Wave 1 安全红用例：根因与修复

`test_mcp_http.py::HTTPMCPTests::test_remote_and_credential_urls_are_rejected`
此前 FAILED。**取证结论：不是 URL 守卫缺失，而是冷启动时序 flake + 守卫识别缺口两类问题叠加。**

1. **直接根因（flake）**：失败发生在 `asyncSetUp` 的 `connect()`，不在安全断言。
   实测（本机 Win11，两次独立新进程探针）：`httpx.AsyncClient()` 构造
   （SSL context + certifi CA bundle 加载，Defender 首扫放大）**每次约 2.7s**，
   阻塞事件循环（asyncio slow-callback 警告 2.594s/3.109s 与实测吻合），
   而 setUp 预算仅 `timeout_ms=300`；另外 `notifications/initialized` 的
   `notify()` 硬编码 1000ms，SSE 模式首个冷 POST 可超预算 → `MCPTimeout`。
   热态复跑 3/3 绿、整文件绿，与主 agent 观察到的"唯一红"一致。
2. **守卫缺口（真实安全面）**：原守卫只查 scheme/loopback/userinfo 真值，
   漏掉：空 userinfo 标记（`http://@127.0.0.1/`，`username==""` 为 falsy）、
   URL 内嵌凭据 query/fragment（`?token=`/`?api_key=`/`?password=` 等）、
   非法端口、控制字符/CRLF 注入（urlsplit 会静默剥离 `\t\r\n`）。

**修复（additive，双层 fail-closed）**：
- `transports.validate_loopback_url(url)` 单一真源：scheme 仅 http/https；
  userinfo 用 `is not None` 判定（空 `@` 也拒）；host 必须是**字面量** loopback
  （127.0.0.0/8、::1）或恰好 `localhost`——不做 DNS 解析，天然免疫 DNS rebinding；
  私网/链路本地(169.254.169.254 元数据)/CGNAT(100.64/10 tailnet)/0.0.0.0/
  十进制/十六进制/八进制 IP 变形/`localhost.evil.com`/nip.io 一律拒；
  凭据形状 query/fragment 参数名黑名单（token/access_token/api_key/password/
  secret/authorization/session/sig/code 等，大小写不敏感，`;` 分隔变体也查）；
  端口 1–65535；控制字符/空白直接拒。**错误消息永不回显 URL 本身**（防凭据入日志）。
- `MCPClientConfig.__post_init__` 与 `StreamableHTTPTransport.__init__` 都调用
  同一守卫：坏 URL 在 config 构造即失败，无需等到 client/连接。
- `notify()` 预算改为可配（`notify_timeout_ms`，client 传 `config.timeout_ms`），
  不再硬编码 1s；取消通知仍保持 0.5s best-effort 上限（不阻断权威取消）。
- 测试 harness：setUp 预算 300/1500ms → 10000/30000ms（stdio .spawn 冷启动同理）；
  **尖锐超时断言不变**——仍用显式 `timeout_ms=50` 覆盖，语义零削弱。
- 负例回归：`URLGuardTests`（无 socket/无 DNS 的纯构造检查）覆盖远程/内网/
  元数据/tailnet/IP 变形/userinfo 四形态/凭据 query 12 例/坏 scheme/坏端口/
  CRLF/Tab/空 host，共 40+ 拒绝断言 × config/client/transport 三层，另含
  正例（127/8 全段、::1、localhost、良性 query）与"消息不回显凭据"断言。

映射 IPv6 说明：`::ffff:127.0.0.1` 在已打 CVE-2024-4032 补丁的 stdlib
（3.12.4+/3.11.9+，含 VM202 3.13）被判为真 loopback → 接受；旧 stdlib 保守拒绝。
两个方向都安全；`::ffff:<非loopback>`（如映射私网/元数据）在所有版本一律拒（有回归）。

## Protocol and dependency

Minimal MCP JSON-RPC 2.0 client：`initialize`、`notifications/initialized`、
`tools/list`（含 cursor 翻页，上限 100 页）、`tools/call`、`notifications/cancelled`。
stdio = 换行分隔 JSON；Streamable HTTP = 单 POST 通道，接受 `application/json`
与 `text/event-stream` 两种响应（spec R19 的 SSE 流形态），传播 `Mcp-Session-Id`
与 `MCP-Protocol-Version`，拒绝跟随重定向。依赖 `httpx>=0.27,<1`
（本目录 requirements.in）；不使用官方 `mcp` SDK；stdio 纯标准库。

## Spec §5.6 生命周期符合性（R13–R19）

| 规则 | 实现 | 回归 |
|---|---|---|
| R13 开机不自动连、用到时连、做完再断 | 注册/构造零 I/O（`state=new`，进程不 spawn）；`MCPClient.connected()` 异步上下文 = connect-on-use/disconnect-after，异常路径也 close | test_mcp_lifecycle: registration/connected scope ×4 |
| R14 失败原因脱敏（不带钥匙/网址/查询串） | 守卫与连接错误消息为固定文案，不回显 URL/凭据；health 不含 command/url/env/绝对路径 | URLGuardTests.test_rejection_messages…；test_router_health public-health 断言 |
| R16 工具刷新：翻完所有页、比对后发布、in_place 留位 | `list_tools` 全量翻页 + canonical fingerprint 比对，变化才 `schema_generation+=1`；`router.refresh(ns)` 只重取该组，其余组规格原样保留，发布按名排序 → 位置稳定（= replace_group_in_place 语义）；整表原子 `_rebuild`，失败保留旧表 | RefreshSemanticsTests ×2（双 namespace） |
| R17 会话替换：明确拒绝→新会话，不重放 | HTTP 404/408/425/429/5xx → `MCPDisconnected`；`reconnect()` 显式新会话 + 重发现；失败副作用调用**永不自动重放**（outcome 可能 unknown） | test_mcp_http/test_mcp_stdio disconnect-reconnect |
| R18 内容契约 | `content` 必须数组、`text` 必须字符串、`isError` 必须 bool；structuredContent 透传给属主，1MiB 消息上限截断失败 | malformed 用例 |
| R19 JSON-RPC 2.0 校验、原子发布、重名报错 | envelope/id/result-xor-error 校验；`_rebuild` 原子替换；归一化重名 `MCPConflict` fail-closed 保留旧表 | test_router_health collision |
| 状态灯 | `health()` state/last_outcome/tool_count/schema_generation；`MCPHealth.live()` 零 I/O，`ready(probe=True)` 每探测 ≤500ms | test_status_lights_follow_session_lifecycle |

## Wiring

```python
config = MCPClientConfig.stdio("fixture", [python, "server.py", "--root", tmp])
client = MCPClient(config)
router = MCPRouter()
router.register(client)            # 不连接；安全默认 privileged + approval=always
async with client.connected():     # 用到时连
    specs = await router.discover()
    result = await router.call("fixture__write_fixture", {...},
                               expected_schema_generation=client.schema_generation)
# 退出上下文即断开（做完再断）
```

`MCPToolProvider` 把发现的工具投影为 ToolSpec 字段（`namespace__tool_name`，
归一化冲突 fatal）。默认 `privileged/approval=always/non_idempotent/workspace=write`；
tools 属主仍须执行 ACL、审批、call 记录、幂等与 ToolResult 持久化。
`expected_schema_generation` 在副作用前拒绝过期模型/工具快照（MCPConflict）。

## Timeout, cancellation and recovery

每次调用 `min(request timeout, configured maximum)`；超时/显式 Event 取消/
task 取消都发 `notifications/cancelled` 并抛结构化 `MCPTimeout`/`MCPCancelled`，
不用线程池等待。stdio close 杀真实子进程（POSIX 进程组 SIGTERM→SIGKILL）；
HTTP 取消关闭在途流式响应。断连 → `disconnected`，必须显式 `reconnect()`；
`last_outcome` 记录 succeeded/tool_error/timed_out/cancelled/disconnected。

## Security boundary（本轮冻结）

- 仅接受**无凭据字面量 loopback URL**；远程 MCP、OAuth、URL headers、真实用户
  凭据一律不实现（G0 #13/#14、Wave 安全默认 #14 全 loopback）。
- 凭据只能走属主 SecretRef 流程，永不进 URL/config/事件/日志
  （contracts/tools-artifacts.md：query token 不入日志）。
- 不跟随重定向（防 loopback→远程跳转 SSRF）；消息/响应 1MiB 上限。

## Deferred（已知限制，非本轮门禁）

- 远程 MCP（url+headers）与 marketplace 远程安装同属 G0 #13 禁用面，待签名/
  信任策略落地后由主 agent 统一开版；`MCPClientConfig` 无 headers 字段是有意设计。
- 可选的 server-initiated GET event stream、sampling/roots/elicitation/
  resources/prompts 未实现；HTTP 会话 DELETE 留给服务器过期。
- 不内嵌完整 JSON Schema 校验器；参数/结果策略校验归 tools 属主。
- 取消是协作式的：服务器忽略取消时 outcome=unknown，调用方不得假定 none。
- Windows stdio close 只终止直接子进程；孙进程树回收归 tools 属主 Job Object。
- 无新表、无 MigrationSpec 提案（本包无持久化；状态全在调用方）。

## Test map（64 项全绿，本目录 scope）

test_mcp_http 10（协议/SSE/超时取消/断连重连 + URLGuard 6）·
test_mcp_stdio 6 · test_router_health 3 · test_mcp_lifecycle 8 ·
test_skills 8 · test_skills_compat 29。
fake server 端口一律 0（ephemeral）；正例 URL 用保留段 18400+（不实际监听）。
