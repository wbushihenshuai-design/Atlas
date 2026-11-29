# legacy 兼容映射

依据当前 `../app.py`、`../store.py`、`../tools.py`。legacy adapter 位于 gateway，必须保留原路径和响应形状，同时内部调用 v1 服务；**legacy 不是新服务继续访问 SQLite/他服务 schema 的理由。**

| 现有接口 | 兼容级别 | v1 映射与差异 |
|---|---|---|
| `GET /status` | **legacy，保留** | gateway 聚合 run/memory/model/tools 的状态 API。保留 `ok,service,version,uptime_sec,model,mock,tools,ctx_window,compact_at,workspace,sessions,messages,memories`；`workspace` 当前是绝对路径，新部署应给兼容字符串但 `/api/v1/status` 不暴露它 |
| `GET /api/config` | **legacy，保留** | 映射 model catalog + run budget + tool registry；`has_key` 由 model 返回布尔值，SecretRef/key 不下发 |
| `POST /api/chat` | **legacy，保留** | 创建/复用 session 并创建一个 run；旧 SSE 映射见下表。新功能只进 `/api/v1/runs` |
| `GET /api/sessions` | **legacy，保留** | gateway 调 run session API；原数组返回，字段 `id,title,updated_at,has_summary,compacted_upto`。epoch 秒不在 legacy 内改 RFC 3339 |
| `GET /api/sessions/{sid}/messages` | **legacy，保留** | 原数组 `id,role,content,created_at`；不增加 reasoning_content。v1 messages API 才提供完整审计字段 |
| `GET /api/memory/search?q&limit` | **legacy，保留** | 映射 MemorySearchRequest(mode=keyword)，返回 `{query,hits:[text…]}`；limit 原默认 5，v1 最大 50。检索失败返回错误，不伪装成最近记忆 |
| `POST /api/compact?sid` | **legacy，保留** | 调 run compact，保留 `{compacted,summary,compact_at}`；摘要和原文仍由 run 独占 |
| `GET /api/tools` | **legacy，保留** | ToolSpec 投影为 `{name,description}` 数组，不暴露内部权限 |
| `POST /api/tools/{name}` | **legacy，仅验收/受控内网** | 包装为 ToolCall/ToolResult，再投影 `{name,result:text}`。必须认证、绑定默认 workspace 和合成 run；不得保留匿名任意执行 |
| `GET /` | **legacy UI** | 可继续由 gateway 静态托管；不是内部服务 API |

`/status` 的 `ok:true` 只表示 legacy gateway 能给出响应；生产 readiness 以 `/health/ready` 为准。

## `/api/chat` 请求与 SSE

请求仍为 `{session_id?: string, message: string}`。空 message 当前返回 HTTP 200 `{error:"message 为空"}`；为兼容调用方，legacy adapter 可保留该形状，但 v1 一律 400 `VALIDATION_FAILED`。legacy `s_[0-9a-f]{12}` 保留映射，不把它直接当 run_id。

| 旧 event | v1 来源 | 旧 data 形状 / 约束 |
|---|---|---|
| `session` | run 创建 | `{session_id}`；首事件保持不变 |
| `compact` | `run.compacted` | `{summary,compact_at}`；失败仍用 `error(stage=compact)` |
| `delta` | `run.output.delta.content_delta` | `{text}`；只映射正文，不映射 reasoning_content |
| `tool_call` | `run.tool.call` | `{name,args,id}`；args 为解析并校验后的对象 |
| `tool_result` | `run.tool.result` | `{name,result,id}`；result 是 `ToolResult.text` 投影，沿用最多 3000 字符截断以保护旧 UI |
| `error` | model/tool/run failure | `{stage,message}`；stage 仅 `compact|llm|tool|run`，不泄露内部堆栈 |
| `done` | run 终态 + stats API | `{session_id,sessions,messages,memories}`；当前失败流程也可能 done，适配时必须保留或版本化说明，v1 不复制这种含混语义 |

v1 必须真上游流式。legacy adapter 可以把真实 `content_delta` 合并为旧 UI 可处理的块，但不得等待完整响应后按固定 24 字符假装流式。当前 legacy 无 `run_id`、Last-Event-ID、取消和恢复；这些只在 `/api/v1` 提供，不向旧事件增加必填字段。

## 17 个现有工具映射

所有工具 v1 统一 ToolCall/ToolResult。legacy `result` 为字符串；v1 不解析 `ERROR:` 前缀，而由 adapter 将旧字符串结果存到 `text`，新实现直接返回结构化 error。

| # | legacy name | v1 owner / 执行路径 | 兼容与新增约束 |
|---|---|---|---|
| 1 | `read_file` | tools → artifacts | 保留 `path,start,lines` 与行号文本；新结果带 WorkspaceFile revision/sha256，路径越界为 FORBIDDEN |
| 2 | `write_file` | tools → artifacts | 保留 `path,content`；新增 If-Match/If-None-Match、原子写和 ArtifactRef，不能无条件覆盖 |
| 3 | `edit_file` | tools → artifacts | legacy 参数 `old,new` 映射 v1 `old_string,new_string`；保留 replace_all 和唯一匹配规则，必须 expected revision |
| 4 | `list_dir` | tools → artifacts | 保留最多 200 项文本；v1 使用结构化 entries/cursor |
| 5 | `make_dir` | tools → artifacts | 保留递归创建；返回规范化相对 path，workspace 根不可越界 |
| 6 | `delete_path` | tools → artifacts | 保留禁止删除 workspace 根；risk=destructive、If-Match、审批 policy |
| 7 | `move_path` | tools → artifacts | `src,dst` 不变；源/目的各自校验，目的 revision 冲突不可覆盖 |
| 8 | `copy_path` | tools → artifacts | `src,dst` 不变；大目录流式/异步并返回 artifacts，不阻塞事件循环 |
| 9 | `search_files` | tools → artifacts | `pattern,path,max_hits`；正则超时/结果上限结构化，不能因 rg 不存在改变授权边界 |
| 10 | `run_shell` | tools sandbox | `command` 不变；默认 20s、进程组取消、输出截断。危险命令黑名单只是补充，不替代 sandbox/审批 |
| 11 | `run_python` | tools sandbox | `code` 不变；默认 20s，使用受控解释器/依赖，资源限额和取消进程树 |
| 12 | `fetch_url` | tools → web | `url,max_chars`；SSRF、重定向、代理和响应大小政策归 web，错误结构化 |
| 13 | `web_search` | tools → web | `query,max_results`；供应商 403/429 不伪装成功，返回 retryable 和替代建议；不固定绑定 r.jina.ai |
| 14 | `read_document` | tools → artifacts + parser | `path,max_chars`；pdf/docx/xlsx/text 解析在沙箱，页/sheet/截断信息结构化，原文件是 ArtifactRef |
| 15 | `system_info` | tools host probe | 无参数；仅返回允许的主机概况，processes/路径等敏感信息按 scope 过滤 |
| 16 | `memory_save` | tools → memory | `text,kind`；补 workspace/owner/source_run 和幂等，旧工具全局 NULL session 行为不带入 v1 |
| 17 | `memory_search` | tools → memory | `query,limit`；映射 keyword/hybrid，旧 `- text` 列表放 text，v1 返回 MemorySearchResponse |

## 当前存储到微服务属主

| SQLite 当前数据 | 新属主 | 迁移注意 |
|---|---|---|
| `sessions`（含 summary/compacted_upto） | `run` | 保留 legacy sid 与 epoch created/updated 的映射；摘要只是模型上下文索引，原文不删 |
| `messages` | `run` | 现有 tool_calls/tool_call_id/name 保留；新增独立 reasoning_content，不从旧 content 反推 |
| `memories` + `memories_fts` | `memory` | 旧 session 可空；新 owner/workspace 需受控回填，不能默认全员可见 |
| `meta` | 按实际键归属 | 不整张复制到共享 schema；无属主键先列清单再迁移 |
| `workspace` 文件 | `artifacts` | 扫描字节计算 sha256、建立 revision=1；路径/符号链接异常逐条报告，不直接搬进公共库 |

迁移期间仍禁止让 gateway/tools 读取新 `run`/`memory` schema。旧 API 的属主切流必须经 gateway adapter 完成。
