# Documents / Office / Preview（WS2b）

从结构化简报和合成/业务数据生成 DOCX、PPTX、XLSX、PDF，在提交前回读校验，并返回符合现有 `ArtifactRef` 契约的不可变产物引用。模块不修改 `app.py`、`store.py`、`tools.py`、契约、迁移或根依赖，由主 agent 注入存储并接线。

## 能力边界

| 能力 | 实现 | 回读证据 |
|---|---|---|
| DOCX | `python-docx`：标题、摘要、章节、要点、表格、下一步 | 标题/正文非空、表格数量与行数、文本抽取 |
| PPTX | `python-pptx`：至少 6 页，标题/要点/表格/原生可编辑柱状图 | 页数、逐页文本、原生 chart/series 数量 |
| XLSX | `openpyxl`：多 sheet、样式、冻结/筛选、数字格式、本地公式与跨 sheet 汇总 | sheet 尺寸、样式、公式文本和数量；不伪称已计算 |
| PDF | ReportLab 独立生成，或 LibreOffice 从 DOCX/PPTX 转换 | `%PDF-` 签名、pypdf 页数、逐页文本；拒绝改扩展名伪造 |
| 预览 | 字节 sniff + 元数据描述 + HMAC 短时单用途 grant | MIME、sha256、revision、页/slide/sheet 信息；不含公共下载 URL |

DOCX 的真实分页需要渲染引擎；未安装 LibreOffice 时只报告结构信息。PPTX 报告 slide 数，XLSX 报告各 sheet 的行列/公式/样式。XLSX 初始报告的 `formula_results` 为 `not_recalculated`；只有 LibreOffice 重算且所有公式缓存均非空后才标记 `recalculated`。

## 依赖

运行依赖见 `requirements.txt`，测试依赖见 `requirements-dev.txt`。不要修改仓库根依赖。临时测试环境示例：

```bash
python3 -m venv /tmp/atlas-documents-venv
/tmp/atlas-documents-venv/bin/pip install -r services/documents/requirements-dev.txt
/tmp/atlas-documents-venv/bin/python -m pytest tests/modules/documents -q
```

LibreOffice 是**可选系统依赖**，不由 Python requirements 提供，也不会被模块自动安装。

## 主 agent 接线接口

### 1. 实现 ArtifactStorage Protocol

**现成适配器（Wave 1 新增）**：`services.documents.ArtifactServiceStorage` 已把本协议桥接到 artifacts 属主服务，主 agent 可直接注入：

```python
from services.artifacts.service import ArtifactService
from services.documents import ArtifactServiceStorage, DocumentService

artifacts = ArtifactService(storage_root)          # artifacts 属主单例
service = DocumentService(
    storage=ArtifactServiceStorage(artifacts),
    preview_secret=config.documents_preview_secret,  # 至少 32 个随机字节，从 secret 配置注入
    preview_ttl_seconds=300,
)
```

适配器语义：`expected_revision=None`（再生成）翻译为「读当前 etag → If-Match 提交」，并发编辑仍产生 `REVISION_CONFLICT`，绝不无条件覆盖；`0` → If-None-Match:* create-only；正数 → 校验当前 revision 后 If-Match。`get_bytes` 经 `get_artifact(content=True)` 走 workspace 过滤 + sha 校验；存储层 `ARTIFACT_CORRUPT` 翻译为 `ARTIFACT_CONTENT_MISMATCH`。集成回归见 `tests/modules/documents/test_host_storage.py`。

自行实现适配器时签名如下（关键字参数不可省略）：

```python
put_bytes(
    *, workspace_id: str, path: str, data: bytes, media_type: str,
    created_by_run_id: str, expected_revision: int | None = None,
) -> ArtifactRef | dict

get_bytes(artifact: ArtifactRef | dict) -> bytes
```

- `put_bytes` 必须走宿主现有 ACL、不可变 blob、原子写与 revision 逻辑。`expected_revision=None` 无前置条件，`0` 表示 create-only，正数表示 If-Match。本模块生成调用传 `None`，由宿主正常分配递增 revision。
- `path` 是 workspace 相对路径，不是宿主路径。模块先做 NFC、绝对路径、`..`、反斜杠、NUL、盘符/冒号与控制字符检查。
- `get_bytes` 必须在宿主侧再次做 workspace/principal 授权。模块收到 bytes 后重新核对实际大小和 sha256，不信任 ArtifactRef 或调用方 MIME。
- 返回 mapping 使用冻结契约字段：`artifact_id/workspace_id/uri/media_type/size_bytes/sha256/revision/created_by_run_id/created_at`。也可返回带同名属性的对象。

### 2. 生成与工具输出

```python
bundle = service.generate_bundle(
    brief=brief_dict,
    data=data_dict,
    workspace_id=workspace_id,
    run_id=run_id,
    output_prefix="documents/quarterly-brief",
)
output = {kind: generated.to_dict() for kind, generated in bundle.items()}
```

每个 `GeneratedArtifact.to_dict()` 返回：

- `path`：可变 WorkspaceFile 的相对路径；
- `artifact`：严格 ArtifactRef 字段字典；
- `validation`：回读结构报告；
- `preview`：安全元数据描述，不含授权 token。

单格式方法：`generate_docx()`、`generate_pptx()`、`generate_xlsx()`、`generate_pdf()`。已有 ArtifactRef 的转换：

```python
service.generate_pdf_from_office(docx_or_pptx_ref, run_id=run_id, path="documents/rendered.pdf")
service.recalculate_xlsx(xlsx_ref, run_id=run_id, path="documents/recalculated.xlsx")
service.validate_artifact(artifact_ref)
service.describe_artifact(artifact_ref)
```

`generate_bundle()` 不是跨四产物事务：若后一个格式失败，前面已经提交的 Artifact 保留，错误以带稳定 `code` 的 `DocumentError` 抛出。工具层可用 `exc.to_dict()` 投影为结构化错误。

### 3. 简报/数据输入

合成完整例子在 `tests/modules/documents/fixtures/brief.json` 与 `data.json`：

- brief：`title`、`summary`、`bullets`、`sections[{title,paragraphs,bullets}]`、`table{headers,rows}`、`next_steps`。
- data：`chart{title,categories,series[{name,values}]}`、`sheets[{name,headers,rows,formulas,formats}]`。
- XLSX 普通单元格文本不得以 `= + - @` 开头；公式只能放在显式 `formulas` mapping。生成侧允许本地算术和 `SUM/AVERAGE/MIN/MAX/COUNT/COUNTA/ROUND/ABS`，拒绝外链、DDE、WEBSERVICE、RTD、命令和其他活动函数。

### 4. 预览授权

```python
grant = service.issue_preview_grant(artifact_ref, principal_id=authenticated_principal_id)
# 将 grant 仅返回给已认证调用方；不要记录 token，不要放进 ArtifactRef/事件/Referer。

# 签发前宿主必须检查当前 workspace ACL；撤销权限后不得继续换发。
claims = service.authorize_preview(token, artifact_ref, principal_id=authenticated_principal_id)
# 成功后仍须由宿主重新检查当前 workspace ACL，再 get_bytes 并返回单次响应。
```

token 绑定 `(artifact_id,revision,workspace_id,principal_id,purpose,audience,sha256)`，含 `iat/exp/nonce`，HMAC-SHA256 签名，默认 300 秒且一次性。签名密钥只来自配置，没有默认密钥或公共无授权下载。模块只提供 grant/authorize 接口，**不注册 HTTP 路由**（artifacts router 代理 `/api/v1/artifacts/{id}/preview|download`）。

**媒体门与字节 sniff（Wave 1 新增，G0 #5）**：`issue_preview_grant` 先按 allowlist 拒绝非 Office/PDF 媒体（HTML/SVG/JS/纯文本 → `PREVIEW_MEDIA_TYPE_UNSUPPORTED`，只可下载），再经存储读回字节、验 sha256、sniff 实际类型；声明 MIME 与字节不符 → `DOCUMENT_TYPE_MISMATCH`。`PreviewAuthorizer.issue/authorize` 本身也带媒体门（纵深防御）。`purpose` 允许 `preview|download`：download grant 供 artifacts 下载通道使用，任意媒体类型均可（下载一律 attachment），preview 仍限四类。

默认 nonce store 是进程内线程安全实现；多副本生产部署必须向 `PreviewAuthorizer(nonce_store=...)` 注入带原子 consume 的共享存储，否则不同副本间不能防重放。撤销授权后宿主必须停止换发并在读取前重新检查 ACL。

## LibreOffice 适配

```python
status = service.libreoffice_status()
```

`LibreOfficeAdapter` 查找 `soffice/libreoffice`，以参数数组运行，无 shell；每次转换使用自动清理的内部临时目录、独立 UserInstallation profile、120 秒超时和输出大小限制。临时文件是实现细节，公共 API 不接宿主输入/输出路径，最终 bytes 仍由 `DocumentService` 经 ArtifactStorage 提交。

VM202 缺失时的**操作员命令**（模块不会执行）：

```bash
sudo apt-get update
sudo apt-get install libreoffice-core libreoffice-writer libreoffice-calc libreoffice-impress
soffice --headless --version
```

详见 `delivery/libreoffice-notes.md`。真实 LO 集成测试在未安装时 skip；其余生成、回读、安全、预览与 fake-runner 适配测试照常执行。

## 安全策略

- OOXML 解析前检查 ZIP 总/单项大小、条目数、压缩比、重复成员、加密、symlink、绝对/穿越路径。
- 拒绝宏、ActiveX、macroEnabled content type、外部 relationship（包括外部 hyperlink）、OLE/DDE/attachedTemplate。
- 校验 XLSX 公式，拒绝 DDE、命令、WEBSERVICE、RTD、外部工作簿/协议等。
- PDF 拒绝加密、JavaScript、OpenAction/AA、Launch、URI/GoToR、RichMedia/XFA 等活动内容。
- 默认限制：输入 50 MiB、OOXML 解压总量 200 MiB、2048 entries、压缩比 200；可用 `SecurityLimits` 收紧。
- 不执行宏、公式或外链，不发起文档内容中的网络请求。

## 测试

```bash
python -m pytest tests/modules/documents -q -p no:cacheprovider
python -m pytest tests/modules/documents -q -m slow  # 有真实 soffice 时执行 LO 渲染/重算
```

测试覆盖四格式正例、原生结构/公式、页与文本、ArtifactRef/revision、预览绑定/过期/重放/篡改、宏/外链/穿越/zip bomb/DDE/PDF JS、LibreOffice 缺失和 fake-runner 命令，以及 Wave 1 新增：真实 ArtifactService 适配器集成（再生成 revision、expected_revision 语义、blob 损坏→ARTIFACT_CONTENT_MISMATCH）、HTML/SVG/JS/纯文本预览拒绝、伪造 MIME 的字节 sniff 拒绝。所有 fixtures 均为合成数据。实跑记录见 `tests/modules/documents/RESULTS.md` 与 `junit.xml`。

## 已知限制 / Deferred

- `validate_artifact` 执行的是**生成级结构回读**（DOCX 需正文+表格、PPTX ≥6 页+原生 chart、XLSX 多 sheet+公式、PDF 可抽取文本），不是通用文档可读性判断；任意上传文档的宽松解析走 tools 的 `read_document`（沙箱解析器，无结构门槛）。
- DOCX 真实分页、PPTX 视觉渲染依赖 LibreOffice（可选系统依赖，未装时只报告结构信息，真实 LO 测试 skip）。
- `generate_bundle` 非跨四产物事务：后一格式失败时已提交 Artifact 保留（README 上文已述）。
- 预览 nonce 进程内 store：多副本需共享原子存储（见上）。
- 与 artifacts/tools 的 HTTP 组合由主 agent 完成；本模块不注册路由、不读宿主路径、不装系统包。
