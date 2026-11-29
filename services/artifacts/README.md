# Artifacts 服务（Wave 1 · tools+artifacts+documents 工作流）

WorkspaceFile / ArtifactRef 属主：内容寻址不可变 blob、revision 化路径指针、原子写、强 ETag、workspace jail、配额、下载/预览授权。HTTP 面由 `router.py` 提供（loopback :8105，gateway 代理），主 agent 负责组合与部署。**不接受宿主任意路径**；API 结果只含契约 DTO，永不出现宿主存储路径。

## 状态

- `tests/modules/tools/test_artifacts.py` + `test_routers.py` 全绿；documents 经 `ArtifactServiceStorage` 适配器直连本服务的集成测试在 `tests/modules/documents/test_host_storage.py`。
- 当前实现 = 本地 SQLite（WAL）+ 文件系统 blob，属主单例/存储根。Postgres 是 G0 目标态，提案见 `migration-proposal.json`（expand 阶段，schema 校验测试保证契约形状），本轮不阻塞在 Postgres 上。

## 契约符合性（contracts/tools-artifacts.md）

| 契约要求 | 实现 |
|---|---|
| path 规范化相对路径，拒绝绝对/`..`/NUL/反斜杠/盘符/控制符/`//` | `paths.normalize_path`（FORBIDDEN/VALIDATION_FAILED） |
| 符号链接越界不能只做字符串前缀检查 | `WorkspaceJail.path` 逐分量 `lstat` + 最终 `resolve` 包含检查；delete/move/copy 前 `assert_tree_has_no_symlinks` 全树扫描 |
| revision 每 workspace+path 单调递增从 1；tombstone 保留；重建不复用 | nodes 表 upsert；delete → tombstone(rev+1)； recreate → rev+2 |
| 强 ETag `"<revision>-<sha256>"` | 文件直接格式；目录用子树 manifest（path/kind/revision/sha256 排序 SHA-256），子项变化即变 |
| sha256 对原始字节；size_bytes 是字节数 | `hashlib.sha256(data)`；读回再校验（ARTIFACT_CORRUPT） |
| If-Match 更新 / If-None-Match:* 新建 / 禁最后写入覆盖 | 覆盖已存在文件**必须** If-Match；不匹配 → 409 REVISION_CONFLICT + `details.current`（最新 WorkspaceFile） |
| 同 path 并发写只有一个 expected revision 成功；不同 path 不互阻 | per-path RLock（排序加锁防死锁）+ SQLite BEGIN IMMEDIATE |
| 原子写：同文件系统受限临时文件 → 全字节 → sha256 → flush+fsync → 事务检查 revision/登记 blob/更新指针 → rename → fsync 父目录 | `_write_temp`（O_EXCL|O_NOFOLLOW|**O_BINARY**，0600）+ journal + `os.replace` + `_fsync_parent` |
| 崩溃恢复不破坏已提交版本 | journals 目录恢复日志：未提交 → 还原旧内容/清未引用 blob/临时文件；已提交 → 保留新内容清日志；启动 `_recover_journals` |
| 内容寻址去重不跳过 workspace 授权 | blob 按 workspace 隔离目录；`get_artifact` 强制 workspace_id 过滤（跨 workspace → NOT_FOUND，不泄露存在性） |
| 配额受限 | 按 workspace 内 DISTINCT sha256 字节计；QUOTA_EXCEEDED；单文件 FILE_TOO_LARGE |
| HTML/SVG 不直接预览（G0 #5） | 字节下载一律 `Content-Disposition: attachment` + `nosniff`；预览授权经 documents 字节 sniff + allowlist（见下） |
| preview grant 绑定 (artifact,revision,workspace,principal,purpose)、5min、单用途 nonce | documents `PreviewAuthorizer`（HMAC-SHA256，默认 300s，一次性 nonce）；download grant 同机制 purpose=download |

### 本轮修复的真实缺陷（回归已钉住）

1. **`_quota_used` SQL 列名错误**（`SUM(size)` → `SUM(size_bytes)`）：此前任何 put_bytes 都会 OperationalError，服务完全不可用；无独立测试所以从未暴露。
2. **Windows `os.open` 默认文本模式**：blob/临时文件写入 LF→CRLF 转换，内容寻址 sha 校验必炸。`_write_temp` 强制 `O_BINARY`（Linux 无此 flag，getattr 0）。
3. **blob 并发写入竞态**：同 sha 并发写时 Windows 上 `os.replace`/`read_bytes`/只读 chmod 互相撞 sharing violation（实测 10/30 复现）；改为 **per-(workspace,sha256) 锁**串行「检查→写临时→replace→chmod」，不同内容不同锁不互阻；修复后 0/40 失败。
4. **崩溃恢复清理只读 blob**：Windows 删 0o400 文件 PermissionError → `_force_unlink`（chmod 后删）。
5. **存储层 OSError 泄漏宿主路径**：put/delete/move/copy 的 OSError 统一包成 `ArtifactError("INTERNAL", …)`，消息不含绝对路径（契约错误消息要求）。
6. **search worker 硬死**：recv EOFError/OSError → 结构化 SEARCH_FAILED（原先裸抛）。
7. **If-None-Match 语法校验顺序**：非法值先于前置条件检查 → 400 而非 409。

## HTTP 面（router.py，gateway 已按此代理）

| 端点 | 语义 |
|---|---|
| GET /health/live · /health/ready · /api/v1/status | 健康/能力（ready 检查 SQLite 可查询） |
| GET /internal/v1/workspaces/{ws}/files/{path} | WorkspaceFile 元数据 + ETag 头；`?content=true` → 字节下载（attachment） |
| PUT …/files/{path} | 字节写入；If-Match/If-None-Match 头；X-Run-ID 头必填；Content-Type → media_type；201 新建 / 200 更新 |
| PATCH …/files/{path} | 精确文本编辑 `{old_string,new_string,replace_all?}`（兼容 legacy `{old,new}`）；If-Match 必填（缺 → 428） |
| DELETE …/files/{path} | If-Match 必填；tombstone；禁删根（403） |
| GET /internal/v1/artifacts/{artifact_id} | 不可变 ArtifactRef 元数据（X-Workspace-ID 头定界）；`?content=true` 字节下载 |
| POST /api/v1/artifacts/{id}/preview | 短时单用途预览授权（documents 字节 sniff + allowlist + HMAC） |
| POST /api/v1/artifacts/{id}/download | 短时下载授权（purpose=download，任意媒体类型，含 HTML/SVG） |

错误映射：VALIDATION_FAILED→400、UNAUTHENTICATED→401、FORBIDDEN→403、NOT_FOUND→404、REVISION_CONFLICT/QUOTA_EXCEEDED/EDIT_*→409、PRECONDITION_REQUIRED→428、FILE_TOO_LARGE→413、REGEX_TIMEOUT→504、ARTIFACT_CORRUPT/INTERNAL→500；documents 预览错误 PREVIEW_MEDIA_TYPE_UNSUPPORTED→403、PREVIEW_SIGNING_NOT_CONFIGURED→503、DOCUMENT_TYPE_MISMATCH→400。包络 `{error:{code,message,retryable,request_id,details?}}`。

## 主 agent 接线

```python
from services.artifacts.service import ArtifactService
from services.artifacts.router import create_router
from services.documents import ArtifactServiceStorage, DocumentService, PreviewAuthorizer

artifacts = ArtifactService(storage_root, max_file_bytes=16*1024*1024,
                            workspace_quota_bytes=64*1024*1024)   # 属主单例
documents = DocumentService(ArtifactServiceStorage(artifacts),
                            preview_secret=config.documents_preview_secret)  # >=32 随机字节
downloads = PreviewAuthorizer(config.artifacts_download_secret,
                              audience="atlas.artifacts.download")
app.include_router(create_router(artifacts, documents=documents,
                                 download_authorizer=downloads))  # loopback :8105
```

`ArtifactServiceStorage`（services/documents/host_storage.py）把 documents 的 `expected_revision=None`（再生成）翻译成「读当前 etag → If-Match」，并发编辑仍会 REVISION_CONFLICT，绝不无条件覆盖；`0`=create-only，正数=按 revision 校验后 If-Match。

## 安全边界

- 存储根 0700；blob 0400 只读；临时文件 0600 + O_EXCL|O_NOFOLLOW。
- workspace jail：逐分量 lstat 拒 symlink + resolve 包含检查；目录树操作前全树 symlink 扫描。
- 跨 workspace 一律 NOT_FOUND（不泄露存在性）；URI `artifact://` 不直接授予访问权。
- 预览不信任调用方 MIME：`DocumentService.issue_preview_grant` 先 allowlist 门（仅 DOCX/PPTX/XLSX/PDF），再读字节验 sha + sniff，不符 → DOCUMENT_TYPE_MISMATCH；HTML/SVG/JS/纯文本 → PREVIEW_MEDIA_TYPE_UNSUPPORTED（只可下载）。
- grant token 不进日志/事件/ArtifactRef；响应 Cache-Control: no-store；nonce 一次性（进程内 store；多副本需注入共享原子 store）。
- 内部端点仅 loopback/服务网段（G0 #14）；principal/workspace/run 上下文只信 gateway 注入头。

## Deferred

- **Postgres 属主存储**：`migration-proposal.json`（expand：blobs/files/revisions/preview_grants + 影子双写 + 分批回填 + 校验）；切读/contract 阶段另提 Spec，主 agent 门禁执行。
- **Range/断点下载**：当前 content=true 全量字节；grant 下载流的 Range 支持待 web/gateway 下载通道定型后 additive。
- **多副本 nonce/锁**：进程内 threading 锁与 nonce store 仅单实例；生产替换为 Postgres 原子 consume + 属主事务。
- **孤儿 blob GC**：被拒写入留下的未引用 blob 不计配额（配额按已提交 artifacts 表），定期清理任务随 Postgres 迁移引入。
- **目录 rename 的跨文件系统**：当前同存储根内 os.rename；跨根移动不在 v1 范围。

## 测试

```bash
python -m pytest tests/modules/tools -q -p no:cacheprovider
```

原子写/ETag/revision/tombstone/并发竞态/越界/symlink/配额/去重/blob 完整性/崩溃恢复（pre-commit 与 post-commit 两态）/失败回滚无残留/HTTP CRUD 与授权，全部合成临时存储。
