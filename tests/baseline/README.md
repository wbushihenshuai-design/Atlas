# G0 M0/M1 golden baseline

只新增测试与 `tests/fixtures/` golden 文件；不修改生产源码、配置或数据。套件通过 FastAPI 公开 HTTP 接口和模型适配边界观察行为，不使用 VM202、真实模型、外网或项目 `data/`、`workspace/`、`config.json`。

## 运行

要求：Python 3.11+，应用已有运行环境中的 `fastapi` / `starlette` / `httpx`，以及带 FTS5 的 SQLite。测试运行器只使用标准库 `unittest`，不要求 pytest，也不应全局安装依赖。

```bash
python tests/baseline/run.py
```

等价的直接入口：

```bash
python -m unittest discover -s tests/baseline -p "test_*.py" -v
```

若环境已经安装 pytest，也可运行 `python -m pytest tests/baseline -q`。Windows 上如需显式禁止所有字节码写入，可先设置 `PYTHONDONTWRITEBYTECODE=1`；`run.py` 与 harness 本身也会设置 `sys.dont_write_bytecode`。

当前预期：

```text
Ran 22 tests
OK (expected failures=7)
```

`expectedFailure` 是开放缺陷的**期望行为负例**，不是已经通过的能力。若修复后显示 `UNEXPECTED SUCCESS`，运行器返回非零，提醒 reviewer 将探针迁为普通回归并更新 known issue；不要直接删除断言。

## 隔离与安全

- 每个测试在导入 `store` / `tools` / `app` 前，将 `ATLAS_DATA`、`ATLAS_WORKSPACE` 指向独立临时目录。
- `LLM_MOCK=1`，模型名和 base URL 均为测试值；需要自定义响应时使用本地 async fake / fake HTTP client，不发网络请求。
- 临时 SQLite 在每个用例后清理；旧会话测试先从 fixture 构造缺少 M1 摘要列的 M0 数据库。
- 文件越界负例只读写临时目录中的哨兵文件。
- 危险命令正例和绕过样本都 mock `subprocess.run`，不会执行 `rm`、`dd`、`shutdown`、fork bomb 等命令。
- KI-005 唯一实际启动的 Python 子进程只读取本用例临时目录中的无害哨兵，用于证明 workspace 边界可被绕过。

## 已冻结行为

1. **17 工具**：顺序、name、description、JSON parameters/required 与 `/api/tools` 投影精确匹配 `tools.schema.json`。
2. **核心 API**：`/status` 的稳定字段、完整键集合和非负动态 uptime；`/api/config` 完整字段；未知工具和空消息错误文档；记忆保存后的公开计数。
3. **SSE**：`session` 首事件、`done` 尾事件；文本、工具循环、LLM 错误的 JSONL golden；`tool_call -> tool_result -> delta` 顺序；delta 当前 24 字符切片；`tool_result` 事件截断到 3000 字符而数据库保留全文。
4. **压缩**：低于阈值不压缩；超过阈值写 summary 和 compacted watermark；保留原始消息；聊天中的 `compact` 位于模型输出之前；最近消息保留及 `[早前对话摘要]` 注入 system context。
5. **M0 旧会话**：启动时补 M1 列，消息 API 按 id 读取，旧 assistant `tool_calls` 与 tool 消息能继续进入模型上下文。
6. **已通过的安全负例**：10 个文件/目录/文档工具的父路径与绝对路径越界均被拒绝；workspace 根不可删除；当前可识别的危险命令在创建子进程前被拒绝。

SSE golden 只冻结**线上兼容格式**，不证明真流式。记忆普通回归只冻结保存和计数，不宣称 FTS 检索正常。

## Baseline known issues

权威机器可读记录见 `tests/fixtures/known_issues.json`；独立探针在 `test_known_issues.py`。

| ID | 严重度 | 当前问题 |
| --- | --- | --- |
| KI-001 | medium | 完整模型响应返回后才切 24 字符 delta，属于假流式。 |
| KI-002 | medium | 模型响应中的 `reasoning_content` 被丢弃，SSE 未下发。 |
| KI-003 | medium | FTS join 的未限定 `text` 列触发 SQLite 歧义错误；实测相关查询也回退最新记录，无命中同样返回无关最新记录。 |
| KI-004 | high | 危险命令正则存在边界绕过：`rm -rf /`、`dd if=/dev/zero ...`、fork bomb、`chmod -R 777 /` 可到达子进程调用（测试已 mock）。 |
| KI-005 | high | `run_python` / `run_shell` 只设置 cwd，可用绝对或父路径访问 workspace 外，不是文件系统沙箱。 |
| KI-006 | high | 二次压缩不纳入旧 summary 并直接覆盖，首轮摘要中的目标/约束可丢失。 |
| KI-007 | low | 空消息在返回错误前已经创建空会话。 |

## Fixture 地图

- `tools.schema.json`：17 个工具完整 schema 快照。
- `api.contract.json`：`/status` 与 `/api/config` golden。
- `events.catalog.json`：事件字段、顺序与截断目录。
- `chat.text.events.jsonl`、`chat.tool.events.jsonl`、`chat.llm_error.events.jsonl`：确定性 SSE golden。
- `legacy_m0_session.json`：M0 输入行、迁移后 API 期望和旧 tool call。
- `known_issues.json`：开放缺陷、风险、期望行为与独立负例位置。

修改 golden 必须与 intentional production contract change 同审；禁止用当前输出无审查地覆盖 fixtures。真实模型、真网络流式、UI、VM202/dumate 和外部网页/文档解析不在本 baseline 验收范围内。
