# WS3a Skill runtime — Wave 1 (skills+mcp)

Status: `tests/modules/skills_mcp` 全绿（99 项，含本轮新增 HTTP face 回归）。
`SkillManager` 实现严格 SKILL.md 发现/校验、本地 Git 安装、不可变版本、
升级/回滚、启停与卸载；**从不执行技能代码或包脚本**（worker 运行是显式原语，
见下）。不 import app.py/store.py/tools.py，无生产数据库默认值；测试注入
`SQLiteSkillStore(':memory:')` 或临时 SQLite 路径（合成 DB）。

依赖：`PyYAML>=6,<7`（本目录 requirements.in，仅 `yaml.safe_load`）；
Git 与 Python 为外部运行时前提。不改根依赖。

## Wave 1 additive 补齐（spec §5.6 / G0 #13）

### R8 · SKILL.md frontmatter 兼容

```yaml
---
name: fixture.writer          # 必填，小写模块风格标识
description: Local fixture    # 必填，≤1024 字符
version: 1.0.0                # 可选；缺省 0.0.0（见冲突记录）
permissions: [workspace:read] # 可选，domain:action，静态 allowlist 校验
license: MIT                  # 可选（agentskills/Claude 兼容）
tags: [writing, demo]         # 可选，≤32 个，标识符形状
tools_required: [file_tool]   # 可选，≤64 个工具名声明
---
```

未知字段、重复 permissions/tags、不安全 name、非法 YAML/对象标签一律 fail-closed。
Markdown 正文永不执行。`SkillManifest.as_dict()` 新增 license/tags/tools_required
键（additive，旧消费方不受影响）。

### R8 · Claude Code Plugin spec（plugin.json）

`find_plugin_manifest(root)` 认根 `plugin.json` 与 `.claude-plugin/plugin.json`。
`parse_plugin_json` 校验 name/description 必填，version/author/category/homepage/
license 可选；`commands/agents/hooks/mcpServers/skills` 等路径声明仅做类型检查
后**忽略——永不执行或跟随**。homepage 拒绝内嵌凭据。投影为 SkillManifest 时
permissions=()（最小权限：plugin 本身不声明权限，各 SKILL.md 自行声明）。

### R9 · marketplace.json（source 三格式，远程默认禁用）

`parse_marketplace_json` 校验 `.claude-plugin/marketplace.json`：
- 本仓库子路径（`"./plugins/x"`）→ `local_subpath`，`installable=True`
  （仍只能走本地 Git SkillManager 流程；拒绝 `..`/绝对路径/反斜杠）；
- 整仓库 URL（字符串或 `{source:"url"}`、`{source:"github",repo}`）→ `repo_url`；
- git-subdir 跨仓库（`{source:"git",url,path?,ref,sha}`）→ `git_subdir`，
  **必须锁 ref + 40 位 hex sha**。

远程两类 `installable=False`（G0 #13 未签名/远程模块默认禁用）；解析纯元数据，
**零网络访问**；URL 带 userinfo/控制字符直接拒；重名 plugin 报错。

### R7 · 识别层级与嵌套注册

`discover_skills` 认：根 SKILL.md；直接子目录（legacy Atlas 形态，无效子目录
报错不静默）；plugin 形态（有 plugin.json 或 skills/ 目录）下的最外层
`<名>/SKILL.md`、`skills/<sub>/SKILL.md`、`skills/<组>/<名>/SKILL.md`，
登记名 `<plugin>/<skill>`（`DiscoveredSkill.qualified_name`）。
tests/examples/templates 目录永不计入（即使含无效 manifest）。
一个都登记不上 → ManifestError（照实报错，不说成装好了）。

### G0 #13 · 未签名默认禁用 + 首次确认

- `install()` 首次激活现在 **enabled=False**（未签名模块默认禁用；本轮无签名
  基础设施，所有本地安装均按未签名处理）。状态/版本/审计照常，`status="installed"`。
- 新增 `confirm(name, approver=usr_…)`：首次使用确认。仅契约形状 user principal
  可确认（service principal 自确认 → ApprovalRequiredError）；确认前按不可变
  inventory 重验全部字节（篡改 → SkillSecurityError）；审计 `first_confirmed`
  记录版本+声明权限+确认人。
- `set_enabled()` 保留为受控管理面原语（contracts/modules-migrations.md）；
  用户面首次启用必须走 `confirm()`，gateway/tools 属主负责路由。
- 权限**扩张**（升级或回滚）仍走原 action-hash 绑定审批（不变）。
- 静态 allowlist：`SkillManager(allowed_permissions=…)`；声明超出 allowlist
  在 staging 即拒。最小权限：MCP 投影默认 privileged+approval=always。
- 模块无 DB 凭据：store 路径由调用方注入；worker 环境白名单 scrub（见下）。

### R1/R2 · toolpack 静态校验（toolpack.py，零执行）

`validate_toolpack(skill_dir)`：skill.json `tools` 数组每项**必有 function
字段**（R2，缺了主脑看不到工具）；tools.py 经 **AST 静态解析**（不 import/不执行）
要求顶层 `def` 工具函数 + 顶层 `get_tools()`（R1）；class 方法、嵌套 def、
async def 都不算顶层同步函数 → 拒。`get_tools()` 返回值求值留给 tools 属主
装载时执行（文档化 deferred 边界）。

### R3/R4 · .venv 隔离 + _worker.py JSON in/out（worker.py）

`run_skill_worker(skill_dir, payload, timeout_s=…)`：只用
`<skill>/.venv/Scripts/python.exe`(Win)/`.venv/bin/python`(Unix)——**缺 .venv
拒绝，绝不回退全局 Python**；JSON 参数经 argv 传入，stdout 必须恰好一个 JSON
对象；环境 scrub 到安全白名单（PATH/SYSTEMROOT/…+PYTHONIOENCODING=utf-8），
**DATABASE_URL/*_API_KEY 等凭据永不传给模块**（G0 #13）；POSIX 独立进程组，
超时 killpg 整组并报 `UPSTREAM_TIMEOUT`（结果未确认 = effect.outcome=unknown
语义）；Windows 终止直接子进程（孙进程树归 tools 属主 Job Object）；
stderr 捕获但永不回显进错误消息（可能含秘密）；输出 1MiB 上限；
worker 路径经 `safe_skill_path` 防越界。同步接口（spec R28）。
该原语不决定启用/审批——属主必须先完成首次确认与审批。

## Security and activation（原有边界，保持）

- 仅接受显式本地 Git work tree；HTTP/SSH 远程、submodule、symlink、 traversal、
  超尺寸包、同版本内容替换 fail-closed。安装只跑受信 Git（hooksPath 置空、
  GIT_ALLOW_PROTOCOL=file、禁终端提示），永不跑仓库代码。
- postinstall 等生命周期脚本、`postinstall*` 文件、curl/wget 管道 shell/Python
  在激活前拒绝。
- 每个非 .git 文件入 inventory `{path,sha256,size_bytes}`；版本存于不可变
  version+commit 目录；当前指针在 SkillStateStore，不是可变 symlink。
- 审批 action hash 绑定操作/新旧版本/commit/新旧权限；批准时重验状态与全部
  staged 字节；`usr_<uuid>` 之外的审批人拒绝。
- uninstall 先 rename 到 trash 再删状态，失败回滚。

## 契约 vs spec 冲突记录（契约赢）

1. **version 必填性**：spec R8 的 agentskills/Claude 形态 SKILL.md/plugin.json
   不要求 version；Atlas 不可变版本生命周期需要 SemVer。裁决：兼容解析接受
   缺省 version 并 staging 为 `0.0.0`；升级必须显式选择不同版本，同版本不同
   内容仍 CONFLICT fail-closed。契约（modules-migrations 受控管理面）不被放宽。
2. **marketplace 一键安装远程 plugin**（spec R9）：与 G0 #13"远程模块默认禁用"
   冲突。裁决：远程 source 只解析登记、`installable=False`，安装面保持本地
   Git only；远程开版待签名/信任策略由主 agent 统一决定。
3. **skill_load 即执行技能约束**（spec R10）：本包只做生命周期与声明校验，
   上下文装载/执行策略归 run/tools 属主，不在本包实现。

## Main-agent wiring

管理面用 `manager.store.list_skills()`/`manager.health()`/`manager.file_inventory()`；
用户面首次启用走 `confirm()`；权限扩张走 approve/deny。本包不暴露匿名 HTTP
管理 API，不自行授予声明权限——tools 属主仍须校验 principal scope/workspace/
审批策略。无新表、无 MigrationSpec 提案（现有 SQLite 表结构未变；Postgres
目标态迁移由主 agent 按 modules-migrations 门禁统一提案）。

## HTTP face（router.py，additive，安全本地子集）

`create_router(manager)` / `create_skills_app(manager)`：只暴露**本地安全操作**，
生产组合仍归属主 agent（仅 loopback/服务网络，G0 #14）。网关是认证边界：
`/internal/v1/*` 一律要求注入 `X-Workspace-ID`（缺失 400 VALIDATION_FAILED）与
`X-Principal-ID`（缺失 401 UNAUTHENTICATED）；`X-Request-ID` 回显（缺省零值
req）。技能 inventory 是主机全局的——workspace 是调用方上下文（toggle 时入
审计），**不做 inventory 作用域过滤**。不暴露匿名管理 API（见下节边界）。

- `GET /health/live`、`GET /health/ready`（store 探针，形状同 artifacts/tools）。
- `GET /internal/v1/skills`：`manager.store.list_skills()` → name/version/enabled/
  description/permissions + installed/enabled 计数。
- `GET /internal/v1/skills/{name}`：status/version/permissions/commit；`{name:path}`
  支持 R7 嵌套注册名 `<plugin>/<skill>`；未安装 → 404 NOT_FOUND。
- `POST /internal/v1/skills/{name}/toggle`：body 恰为 `{"enabled": bool}`（多余/
  缺失/非 bool/非 JSON → 400）；走 `manager.set_enabled()`（受控管理面原语，
  manager 审计 enabled/disabled），另记 `http_toggle` 审计（principal/workspace/
  request_id）。**用户面首次启用仍由 gateway/tools 属主路由到 `confirm()`**
  （G0 #13），本路由不授予声明权限、不执行技能代码。
- install/upgrade/rollback：**DEFERRED** → 403 FEATURE_DISABLED（需本地 Git
  生命周期；manager 库面仍是唯一安装/升级/回滚路径）。uninstall 未暴露。

错误一律经 errors 模块结构化信封 `{"error": {code,message,retryable,request_id}}`；
响应 payload 不含主机路径。无新表、无 MigrationSpec 提案。

## Deferred / known limits

- 签名/来源证明（provenance）仍是产品策略：本包验证 commit 同一性与字节，
  不验证签名者身份；故一切安装按未签名默认禁用。
- marketplace 远程 fetch/安装、plugin 升级自动备份的远程形态：禁用面，待开版。
- Git work tree 未提交编辑被忽略（ref 解析到 commit）。
- 文件系统与 SQLite 非分布式事务；staging/trash 收敛留给属主服务。
- worker stderr 诊断落日志（关联 request_id）归 tools 属主；本包不回显。
- `get_tools()` 运行时求值与 getattr 装载归 tools 属主（静态校验已挡格式错误）。

## Test map（scope 99 项全绿）

test_skills 8（发现/生命周期/审批/篡改/安全拒绝）·
test_skills_compat 29（frontmatter 兼容 3 · plugin/marketplace 6 ·
嵌套发现 4 · 默认禁用+首次确认 4 · toolpack 静态校验 6 · worker 隔离 6）·
test_skills_router 27（HTTP face：health/list/status/toggle/审计/上下文头/
FEATURE_DISABLED/路径不外泄；合成 fixture 经真实 store 接口 staging，零 Git 零网络）·
其余为 MCP 侧（见 services/mcp/README.md）。
venv fixture 用 `--without-pip` 创建（零网络零安装）；全部合成 DB/合成 fixture。
