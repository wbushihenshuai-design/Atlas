# 工具与产物

Schemas：[ToolSpec](schemas/tool-spec.schema.json)、[ToolCall](schemas/tool-call.schema.json)、[ToolResult](schemas/tool-result.schema.json)、[ArtifactRef](schemas/artifact-ref.schema.json)、[WorkspaceFile](schemas/workspace-file.schema.json)。

## 工具注册与执行

| 接口 | 属主 | 语义 |
|---|---|---|
| `GET /internal/v1/tools` | tools | 返回 ToolSpec；支持按 name/version 查询 |
| `POST /internal/v1/tools:execute` | tools | 接收 ToolCall；同步短结果或 202 + call_id |
| `GET /internal/v1/tool-calls/{call_id}` | tools | 幂等查询，恢复时先调用 |
| `POST /internal/v1/tool-calls/{call_id}/cancel` | tools | 取消执行并回收进程树 |
| `POST /api/v1/tool-approvals/{approval_id}:approve` | tools | 用户审批，绑定 action hash 与过期时间 |
| `POST /api/v1/tool-approvals/{approval_id}:deny` | tools | 拒绝；不执行原调用 |

ToolSpec 是执行政策的声明，不是文档注释。registry 中 name+major version 必须唯一；模型只看到允许工具的 `name/description/input_schema`，不看到 SecretRef、宿主路径或内部 ACL。

### 权限与审批

1. gateway 认证、`run` 校验 allowed_tools、`tools` 再校验 principal scope 和 workspace；执行器校验来自 `tools` 的调用身份。
2. `risk=read` 不自动代表安全：网络读取、桌面截图仍可能有数据外泄风险。
3. `approval=always` 或 policy 命中时，tools 返回 `approval_required`，不先执行。ApprovalRef 绑定 workspace、规范化动作 SHA-256、审批人、审批/过期时间。
4. 审批后参数、路径、目标窗口、workspace 任一变化都使 hash 不匹配，返回 `APPROVAL_INVALID`。批准一次只能用于一个 action；service principal 不能自审。
5. `RunSpec.tool_policy.approval_policy=reject_required` 表示遇到必需审批即失败，不是自动批准。

### 超时、重试与结果

- `min(ToolCall.timeout_ms, ToolSpec.timeout_ms.maximum, deadline 剩余时间)` 是实际超时。shell/python 默认 20000ms，网络默认 25000ms；任何服务不得用线程池等待代替真正的进程/连接取消。
- `idempotent` 可按通用策略重试；`conditional` 只有相同 idempotency key 且实现支持结果查询时重试；`non_idempotent` 不自动重试。
- 有副作用调用在启动前创建 call 记录，完成后同事务保存 ToolResult。`replayed=true` 表示返回首次结果。
- `effect.outcome=committed` 表示副作用已提交，`none` 表示确定未发生，`unknown` 表示不可判定。`unknown` 或 `status=indeterminate` 时 run 停止自动恢复执行。
- v1 失败用 `status + error`，不依赖 legacy `ERROR:` 字符串。`output` 为结构化 JSON，`text` 仅用于 legacy/模型文本投影；大输出必须截断并给 cursor 或 ArtifactRef。

## ArtifactRef 与 WorkspaceFile

Artifact 是**不可变内容版本**，WorkspaceFile 是 workspace 内的**可变路径指针**。写入一个新版本会创建 ArtifactRef，并把 WorkspaceFile 指向其 sha256/revision；历史 Artifact 不随后续编辑变化。

| 字段 | 规则 |
|---|---|
| `path` | UTF-8 规范化相对路径，拒绝绝对路径、`..`、NUL、反斜杠逃逸和符号链接越界；不能只做字符串前缀检查 |
| `revision` | 每 workspace+path 单调递增，从 1 开始；删除保留 tombstone，重建不复用 revision |
| `etag` | 强 ETag，格式 `"<revision>-<sha256>"`；不能用弱 ETag 做写并发控制 |
| `sha256` | 对原始字节计算的 64 位小写 hex，不是文本字符或 base64 的 hash |
| `size_bytes` | 原始内容字节数；文本不是字符数 |
| `artifact_id` / `uri` | 不可变引用；URI 不直接授予访问权限 |

### 主要产物接口

| 接口 | 语义 |
|---|---|
| `GET /internal/v1/workspaces/{ws}/files/{path}` | WorkspaceFile 元数据；`?content=true` 走受限下载 |
| `PUT /internal/v1/workspaces/{ws}/files/{path}` | 字节写入；`If-Match` 更新，`If-None-Match: *` 新建 |
| `PATCH /internal/v1/workspaces/{ws}/files/{path}` | 精确文本编辑，必须 `If-Match`，返回新 revision |
| `DELETE /internal/v1/workspaces/{ws}/files/{path}` | 必须 `If-Match`，创建 tombstone |
| `GET /internal/v1/artifacts/{artifact_id}` | 元数据；内容下载另做授权 |
| `POST /api/v1/artifacts/{artifact_id}/download` | 返回短时下载授权，支持 ETag/Range |
| `POST /api/v1/artifacts/{artifact_id}/preview` | 返回短时、单用途预览授权 |

revision 不匹配返回 409 `REVISION_CONFLICT` 和最新 WorkspaceFile，调用方必须重读并合并；禁止“最后写入覆盖”。

## 原子写与一致性

1. 在目标文件**同一文件系统**创建权限受限临时文件，写完全部字节，计算 sha256，flush + fsync。
2. 在 artifacts 事务中检查 expected revision、登记不可变 blob 元数据并更新 path 指针；随后原子 rename，必要时 fsync 父目录。
3. 多步实现必须通过单一属主事务/恢复日志消除“元数据已更新但文件未替换”的可见中间态；崩溃恢复可清理未引用临时文件，不能破坏已提交版本。
4. 同一 path 并发写只能一个 expected revision 成功；不同 path 不互相阻塞。目录操作也按 path 做 ACL 与越界检查。
5. 读取方只在提交后发现新 revision；永远读不到半文件。内容寻址存储需校验实际 sha256，去重不能跳过 workspace 授权。

具体数据库与文件系统无法提供一个真正跨资源事务时，实现必须采用“先写不可变 blob、最后提交可恢复指针”的顺序，并以修复任务收敛；API 仍只能暴露上述原子语义。

## 下载与预览授权

- preview grant 绑定 `(artifact_id,revision,workspace_id,principal_id,purpose)`，默认 5 分钟、单 audience、一次性 nonce；撤销 workspace 权限后不得继续换发。
- URL query token 不进入访问日志、事件、Referer 或 ArtifactRef；最推荐使用 `Authorization: Bearer <short-lived>` 换取同源 HttpOnly/Secure/SameSite=Strict 会话或单次响应。
- preview 不信任调用方 MIME，按字节 sniff + allowlist。HTML/SVG 默认下载；确需预览时放独立 origin 的 sandbox iframe，无脚本、无同源凭据、严格 CSP。
- 浏览器/桌面截图同样先成为 ArtifactRef，再按相同 ACL 预览。缩略图不是新权限边界，也必须绑定原 artifact。
