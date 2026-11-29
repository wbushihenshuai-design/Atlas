# Tools 服务（Wave 1 · tools+artifacts+documents 工作流）

工具执行唯一属主：ToolSpec/Call/Result 契约、scope 校验、审批、幂等、超时、进程沙箱与回收、17 个 legacy 工具的 v1 执行器。HTTP 面由 `router.py` 提供（loopback :8103，gateway 代理），主 agent 负责组合与部署。本目录不修改 `app.py`/`store.py`/根 `tools.py`/契约/迁移。

## 状态

- `tests/modules/tools` 全绿（含 HTTP router 回归）；Linux-only 沙箱用例在 Windows 开发机 skip，在 VM202（装 bubblewrap 后）执行。
- 依赖：fastapi/httpx（已预装）；解析器依赖 pypdf/python-docx/openpyxl（已预装）。**VM202 需操作员安装 `bubblewrap`**（`sudo apt-get install bubblewrap`），否则 Linux 上 run_shell/run_python/read_document 返回 `SANDBOX_UNAVAILABLE`（fail-closed，无宿主回退）。

## 契约符合性矩阵（contracts/tools-artifacts.md + compatibility.md 17 工具）

| # | 工具 | owner | risk | idempotency | approval | timeout default/max (ms) | scope | workspace |
|---|---|---|---|---|---|---|---|---|
| 1 | read_file | artifacts | read | idempotent | never | 10000/30000 | artifacts:read | read |
| 2 | write_file | artifacts | write | conditional | policy | 10000/30000 | artifacts:write | write |
| 3 | edit_file | artifacts | write | conditional | policy | 10000/30000 | artifacts:write | write |
| 4 | list_dir | artifacts | read | idempotent | never | 10000/30000 | artifacts:read | read |
| 5 | make_dir | artifacts | write | idempotent | policy | 10000/30000 | artifacts:write | write |
| 6 | delete_path | artifacts | destructive | non_idempotent | **always** | 10000/30000 | artifacts:write | write |
| 7 | move_path | artifacts | destructive | non_idempotent | policy | 10000/30000 | artifacts:write | write |
| 8 | copy_path | artifacts | write | conditional | policy | 10000/30000 | artifacts:write | write |
| 9 | search_files | artifacts | read | idempotent | never | 10000/30000 | artifacts:read | read |
| 10 | run_shell | tools | privileged | non_idempotent | **always** | **20000**/60000 | （tools:execute） | write |
| 11 | run_python | tools | privileged | non_idempotent | **always** | **20000**/60000 | （tools:execute） | write |
| 12 | fetch_url | web | read | idempotent | never | **25000**/30000 | web:read | none |
| 13 | web_search | web | read | idempotent | never | **25000**/30000 | web:read | none |
| 14 | read_document | artifacts | read | idempotent | never | 10000/30000 | artifacts:read | read |
| 15 | system_info | tools | read | idempotent | never | 10000/30000 | （tools:execute） | none |
| 16 | memory_save | memory | write | conditional | policy | 10000/30000 | memory:write | none |
| 17 | memory_search | memory | read | idempotent | never | 10000/30000 | memory:read | none |

所有调用另需 `tools:execute`。`approval=policy` 由注入的 `approval_policy(call, spec)` 回调命中才要求审批；未注入回调时 policy 不触发（delete_path/run_shell/run_python 仍 always）。

### 逐项兼容要点

- **read_file**：保留 `path,start,lines` 与 `%5d| ` 行号文本、`(空文件)`、256 KiB 上限文案；output 附 WorkspaceFile revision/sha256；越界 `FORBIDDEN`。
- **write_file**：保留 `path,content`；新增 `if_match`/`if_none_match:"*"`；**无条件覆盖被拒绝**（REVISION_CONFLICT）；原子写 + ArtifactRef。
- **edit_file**：v1 规范参数 `old_string,new_string`（compatibility #3），**同时保留 legacy `old,new` 别名**供 gateway legacy adapter 直传；两对不可混用、必须成对；`if_match` 必填；唯一匹配/`replace_all` 规则与 legacy 文案一致。
- **list_dir**：legacy 文本默认 ≤200 项；v1 结构化 `entries/cursor/next_cursor/truncated`。
- **make_dir**：递归创建、幂等（重复创建不 bump revision）、返回规范化相对路径。
- **delete_path**：禁删 workspace 根；`if_match` 必填；tombstone 保留 revision；审批 always。
- **move_path / copy_path**：`src,dst` 不变；源/目的各自校验；目的已存在 → REVISION_CONFLICT；move 禁止嵌套目的；copy 返回逐文件 ArtifactRef；在 `asyncio.to_thread` 中执行，不阻塞事件循环。
- **search_files**：`pattern,path,max_hits`；**spawn 隔离进程**执行正则，灾难性回溯可被 terminate/kill → `REGEX_TIMEOUT`；不依赖 rg，授权边界不因引擎缺失改变。
- **run_shell / run_python**：`command`/`code` 不变；默认 20s；进程组取消；输出 16 KiB 截断（`truncation` 结构化）；危险命令黑名单**只是补充**（`details.blacklist_is_security_boundary=false`），不替代沙箱/审批。
- **fetch_url / web_search**：owner=web，经注入回调执行；未接线 → 结构化 `NOT_IMPLEMENTED`；不固定绑定 r.jina.ai；SSRF/大小政策归 web。
- **read_document**：pdf/docx/xlsx/纯文本在沙箱内解析（固定 `PARSER_PROGRAM`，stdin base64 传字节）；页/sheet/截断结构化；原文件作为 ArtifactRef 返回；缺依赖 → `DEPENDENCY_UNAVAILABLE`。
- **system_info**：无参数；`processes`/`host_paths` 恒为 `"omitted"`（compatibility #15 的 scope 过滤；legacy 的 top-cpu/uptime 行有意不保留）。
- **memory_save / memory_search**：owner=memory，回调携带 workspace/owner/source_run；幂等经 ToolCall key；旧全局 NULL session 行为不带入 v1。

## ToolCall / ToolResult 语义

- DTO 全量校验（`models.py`）：ID pattern、Principal（`principal_id/kind/scopes`，scope 文法 `domain:action`，**拒绝裸 `"*"` 超级 token**，uniqueItems）、`deadline_at` RFC3339 带偏移、`approval_ref` 结构、`additionalProperties:false`（未知/缺失字段 → VALIDATION_FAILED）。
- 稳定幂等 key 默认 `run_id:call_id`；作用域 `(principal_id, workspace_id, tool_name, idempotency_key)`；同 key 同指纹 → 首个结果 `replayed=true`；同 key 不同指纹 → `IDEMPOTENCY_KEY_REUSED`；并发同 key 只执行一次。
- `attempt>1` 且无原记录 → `TOOL_OUTCOME_UNKNOWN` + `status=indeterminate` + `effect.outcome=unknown`（**禁止盲重放**）；有原记录 → replay。
- 实际超时 = `min(ToolCall.timeout_ms, ToolSpec.timeout_ms.maximum, deadline 剩余)`；到期 → 设 cancel_event 真杀进程/连接，不用线程池等待冒充取消。
- `effect.outcome`：`committed`=副作用已提交；`none`=确定未发生；`unknown`=不可判定。副作用工具超时/内部失败/下游传输歧义失败（如 memory_save 网络断）→ `indeterminate + unknown + retry_safe=false`，run 必须停止自动恢复执行。
- 取消与成功竞态 → `cancelled + unknown`（副作用工具）。
- v1 失败用 `status + error`（结构化 code），`text` 仅 legacy/模型投影（`ERROR:` 前缀只出现在 text，v1 不解析它）；`legacy_projection` 按 3000 字符截断保护旧 UI。
- 预执行契约违例（未知工具/scope 不足/参数非法/DTO 非法）以 `ToolError` 抛出，由 router 映射 HTTP 4xx 包络；执行期失败返回 200 + ToolResult.status。

## 审批（G0 #6：高风险默认拒绝自动执行）

服务端签发 lifecycle，**ApprovalRef 不可伪造**：

1. `approval=always` 或 policy 命中且无 ref → 返回 `status=approval_required`，`error.details` 含 `approval_id/action_sha256/workspace_id/expires_at`；**不先执行**；同动作未过期待批请求去重复用。
2. 真人经 `POST /api/v1/tool-approvals/{id}:approve`（gateway 注入认证 principal 头）→ `ToolService.approve` 仅接受 `usr_` principal；service principal 不能自审/批准。
3. ApprovalRef 绑定 `(workspace_id, tool, arguments)` 的规范化 SHA-256（`sort_keys` + 紧凑分隔符 + UTF-8）；参数/路径/workspace 任一变化 → `APPROVAL_INVALID`。
4. **单次批准单次消费**：执行即标记 consumed；重用/过期/拒绝/伪造（无服务端记录）→ `APPROVAL_INVALID`（HTTP 422）。
5. `deny` 后原调用不可执行；批准窗口默认 300s（`approval_ttl_seconds` 可配）。
6. `RunSpec.tool_policy.approval_policy=reject_required` 语义由 run 侧实现：遇到 `approval_required` 即失败，不是自动批准。
7. **run 审批环投影（E2E 活体取证后 additive 补齐）**：run 轮询 `GET /api/v1/tool-approvals/{id}`，`status=approved` 时从投影取 `approved_by/approved_at` 重建 ApprovalRef 重试（同 call_id/键）。投影在 **approved/consumed** 时含 `approved_by`（usr_ principal）/`approved_at`（RFC3339 UTC），与 `:approve` 响应完全一致（回归断言投影子集 == ApprovalRef）；**pending/denied 保持原 8 键形状**（deny 不泄漏审批人）。补齐前 run 拒伪造 ref、waiting_approval 至 deadline；补齐后审批环自动闭环，run 侧零改动。

## 沙箱安全边界（sandbox.py）

- **Linux 生产**：bubblewrap 优先（`--unshare-all --die-with-parent --new-session --clearenv`，系统目录 ro-bind，workspace bind 到 `/workspace`）；`start_new_session=True`（setsid）+ `os.killpg(SIGTERM→SIGKILL)` 回收**整棵进程树**；rlimit：CPU=timeout+1s、AS=256MiB、NOFILE=128、FSIZE。无 bwrap → `SANDBOX_UNAVAILABLE`，**绝不宿主回退**。
- **bwrap 进程架构（VM202 实测）**：默认保留 reaper init 为 pid 1（`--new-session` 下它是 session leader，sid=pgid=1），命令以 pid 2 运行——命令本身不是 session leader 是设计语义。安全性质是**沙箱树与宿主会话/进程组完全隔离**（回归断言 sid/pgid ≠ 宿主值）。回收链路：killpg(bwrap 外层组) → bwrap 死 → `--die-with-parent`（PDEATHSIG）杀 pid-1 init → pid namespace 崩塌核杀全部沙箱进程（含孙进程）；tree 回归用心跳文件停更证明。
- **BLAS 线程钉死（VM202 首验修复）**：沙箱 env 强制 `OPENBLAS_NUM_THREADS=OMP_NUM_THREADS=MKL_NUM_THREADS=NUMEXPR_NUM_THREADS=VECLIB_MAXIMUM_THREADS=1`。原因：venv 里 `import openpyxl` 会传递加载 numpy/OpenBLAS，其按宿主 CPU 数（VM202=8）预留线程 arena（≈256MiB）撞上 RLIMIT_AS 直接 abort 整个解释器（"OpenBLAS error: Memory allocation still failed"），表现为 xlsx 解析失败而 docx/pdf 正常。钉 1 线程后启动 VmSize≈14MiB，**256MiB 内存限额原样保留**（300MiB 分配仍 MemoryError，回归钉住）。
- **Windows 开发回退**：显式 `NOT_SANDBOXED`（output.sandboxed=false + 文本警告），taskkill /T /F 回收树；仅作开发便利，**不是安全边界**，生产不启用。
- 取消/超时/输出溢出都走进程组 kill；**不做线程注入**（spec §5.9「线程死了绝不注入」在 v1 由进程级取消天然满足）。
- `run_python` 用 `sys.executable -I -X utf8`：隔离环境 + 强制 UTF-8 输出（Windows GBK 宿主不弄坏中文，spec §5.6 R4）。
- 沙箱内 workspace 在 `/workspace`（cwd），`/tmp` 是全新 tmpfs——**沙箱内代码不得引用宿主绝对路径**（tree 回归用相对路径心跳）。
- 黑名单（fork bomb/mkfs/dd/shutdown/sudo su/rm -rf 绝对路径/chmod -R 777 等，含引号混淆识别）只是 UX/纵深补充。
- cgroup v2 `cgroup.kill` 作为 setsid+killpg 的替代方案：**deferred**（当前 killpg+die-with-parent+pidns 已满足契约进程树回收；bwrap 不可用且需更强隔离时再引入）。

## HTTP 面（router.py，gateway 已按此代理）

| 端点 | 语义 |
|---|---|
| GET /health/live · /health/ready · /api/v1/status | 契约健康/能力（ready 含 checks；不暴露宿主路径/secret） |
| GET /internal/v1/tools?name&version | ToolSpec 列表/查询 |
| POST /internal/v1/tools:execute | ToolCall → 200 ToolResult（含 approval_required/failed/indeterminate）；X-Principal-ID/X-Workspace-ID/X-Run-ID 与正文不一致 → 400 |
| GET /internal/v1/tool-calls/{call_id} | 幂等查询（running stub 或终态结果） |
| POST /internal/v1/tool-calls/{call_id}/cancel | 取消 + 进程树回收 |
| GET /api/v1/tool-approvals/{id} | 审批状态投影（UI 展示动作；run 审批环重建 ApprovalRef：approved/consumed 含 approved_by/approved_at） |
| POST /api/v1/tool-approvals/{id}:approve · :deny | 真人单次批准/拒绝；principal 取自 gateway 注入头；body 必须 `{}` |

错误包络 `{error:{code,message,retryable,request_id,details?}}`；映射：VALIDATION_FAILED→400、UNAUTHENTICATED→401、FORBIDDEN/DANGEROUS_COMMAND→403、NOT_FOUND→404、CONFLICT/IDEMPOTENCY_KEY_REUSED→409、APPROVAL_INVALID/TOOL_OUTCOME_UNKNOWN→422、DEADLINE_EXCEEDED→504、SANDBOX_UNAVAILABLE/NOT_IMPLEMENTED/UPSTREAM_UNAVAILABLE→503、INTERNAL→500。工具级 code（EDIT_NO_MATCH、REGEX_TIMEOUT 等）出现在 ToolResult.error 内，HTTP 仍 200。

## 主 agent 接线

```python
from services.artifacts.service import ArtifactService
from services.tools import LegacyAdapter, ToolService, ToolRegistry, ProcessSandbox
from services.tools.router import create_router

artifacts = ArtifactService(storage_root)          # 属主单例/存储根
adapter = LegacyAdapter(artifacts, ProcessSandbox(),
                        memory_save=..., memory_search=...,   # memory 属主回调（契约 DTO）
                        fetch_url=..., web_search=...)        # web 属主回调
service = ToolService(adapter, ToolRegistry(),
                      approval_policy=lambda call, spec: ...,  # 可选 policy 命中
                      approval_ttl_seconds=300)
app.include_router(create_router(service))        # loopback :8103
```

回调签名：`callback(*, workspace_id, run_id, principal, **工具参数)`；返回 str 或 `{output,text?,artifacts?}`；抛异常 → UPSTREAM_UNAVAILABLE（副作用工具记 unknown）。跨模块只传契约 DTO，不 import 其他工作流内部实现。

## Deferred / 冲突记录（spec 行为参考，契约赢）

- **spec §5.9 后台点火**（background=true 必写 timeout_seconds、continue/cancel/release、task_id、interactive stdin、in_copy 副本借依赖）：冻结 17 工具契约无这些参数，v1 为同步执行 + 真取消。冲突处理：**契约赢**；后台任务语义待契约 additive 升版后实现（run/job 属主协同）。
- **幂等记录保留 24h+ TTL 清理**：当前进程内记录无过期（开发基线）；生产落 Postgres 时按 MigrationSpec 的 expires_at 清理。
- **多副本审批/幂等存储**：进程内 store 仅单实例语义；生产以 Postgres 属主表替换（提案见 `migration-proposal.json`，schema 校验测试在 tests/modules/tools/test_migration_proposals.py）。
- **output_schema 精化**：当前为 `{"type":"object"}` 最小声明；逐工具输出 schema 属 additive 演进。
- **cgroup v2 沙箱替代**、**Windows 生产隔离**：不做（G0 目标 Linux）。

## 测试

```bash
python -m pytest tests/modules/tools -q -p no:cacheprovider
```

覆盖：冻结 JSON Schema 全量 DTO 校验（jsonschema + referencing 解析 $ref）、17 工具映射矩阵、审批 lifecycle/伪造/篡改/单次/过期/deny、幂等/replay/恢复/并发、文件工具端到端、沙箱黑名单/超时/取消/进程树心跳停止/输出溢出、Linux bwrap+setsid+rlimit（skipif）、artifacts 原子写/ETag/revision/tombstone/越界/symlink/配额/blob 完整性/崩溃恢复、HTTP router 全端点、MigrationSpec 提案 schema 校验。全部合成 DB/临时 workspace，无真实用户文件。
