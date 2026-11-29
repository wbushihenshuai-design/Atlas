# Wave 1 additive 契约补遗（主 agent 评审批准，2026-11-22）

> 冻结核心 `contracts/` 不动。本文件记录 Wave 1 各工作流的 **additive 扩展**（新路由/表/字段），均向后兼容，经主 agent 评审批准；无破坏性变更。
> **schema 赢原则**：实现与官方 spec 冲突处，冻结契约/schema 优先，差异记录于各服务 README。
> 门禁证据：VM202 py3.13 全门禁 ~945 passed（golden58/gateway169/memory55/employees137/skills64/tools234/documents41/delivery13/run174）；dumate 真实 E2E 44/44 ALL_PASS。

## 1. 批准的新路由 / 面（additive）

- **gateway**：`/api/v1` runs/model/tools/memory/artifacts 全契约 DTO；memory-candidates 双路径（`/api/v1/memory-candidates*` + web 别名 `/internal/v1/memory-candidates*`）；legacy 10 路由逐字反代 M1（SSE 字节级真透传）；health live/ready(≤500ms 禁递归)/v1 status；**legacy upstream health 回退**（`/health/live` 404→同预算探 `/status`，仅 legacy，v1 uniform 不变；gap#1，gateway 即 legacy 适配层 per compatibility.md）。
- **run**：`/internal/v1/runs` 创建/children/快照/events SSE/cancel/recover（gateway README §6 十路由 1:1）+ legacy sessions/messages/compact/stats 聚合（形状逐字 compatibility.md）+ `/internal/v1/dispatch`(批量)/`dispatch/flow`/`dispatch/{root}`/interrupt/review/reports/pending|mark-reported/events/pending|mark-published（outbox relay 面）。employees 缝零内部 import（Protocol + HTTP/进程内双路径）。
- **memory**：`/internal/v1/emotion-state`(GET/POST)、`/internal/v1/internal-calls`(POST)、`/internal/v1/personality-documents/genome`(GET，注册在 `{document_id}` 前) + candidates 全组 + embedding-profiles。
- **employees**：cards CRUD（GET/PATCH fields/DELETE）、chat、dispatch/resolve、continue、restart-reminders、events relay。
- **scheduler**：events、occurrences/{id}/events、events/mark-published relay。
- **tools/artifacts**：routers（tools 8103 / artifacts 8105）`/internal/v1/tools*`、tool-calls、tool-approvals:approve/deny、**`GET /api/v1/tool-approvals/{id}` 投影 approved/consumed 补 `approved_by`/`approved_at`**（gap#2 落地，status 门控，pending/denied 8 键不变，run 审批环据此重建 ApprovalRef 自动 retry）、workspace files、artifacts preview/download。
- **skills**：`confirm(name, approver=usr_…)` 首次确认原语（install 默认 disabled，G0#13）；manager 库面，无新 HTTP 路由。

## 2. 批准的 MigrationSpec 提案（Postgres 迁移门禁执行；本轮 SQLite repository 自动 additive 升级）

| 提案 | 来源 | 内容 |
|---|---|---|
| memory init v0→1 | services/memory/migration_spec.py | +emotion_states（PK workspace+principal，ON CONFLICT DO UPDATE）|
| memory backfill v1→2 | services/memory/migration_spec.py | 候选/激素回填 |
| employees v1→v2 | services/employees/README + repository.py | employee_cards 8 新列 + run_events.published_at |
| scheduler v1→v2 | services/scheduler/README + repository.py | occurrences.request_id + scheduler_events |
| tools expand | services/tools/migration-proposal.json | registry/calls/approvals |
| artifacts expand | services/artifacts/migration-proposal.json | blobs/files/revisions/preview grants |
| run init v0→1 | services/run/README §7 | runs/run_events/checkpoints/idempotency_records 等 7 表 |
| gateway idempotency/audit | services/gateway/README §7 | idempotency_records + audit_log |

登记见 `migrations/manifest.json`。执行纪律按 `migrations/README.md`（先备份/幂等/单写/可回滚，主 agent 执行真实迁移，子 agent 仅合成 DB）。当前 SQLite 属主库已备份（data/atlas.db.bak-integration-*）。

## 3. 契约差异（schema 赢，已记录各 README）

- **run**：TerminalPayload 无 details→incomplete 放 error.details；interrupted→failed+resumable（枚举无 interrupted）。
- **employees**：错误包络 `{"error":{code,message}}` 非 spec `{"ok":False}`；CHECK_STATES 成员自选；continue 须正整数 timeout（契约 over spec B7）；批量/轮上限默认 10/20 可配；spec 未蒸馏细节保守自选 docstring 标注。
- **skills**：version 可选缺省 0.0.0（兼容 agentskills 无 version 形态），升级仍需显式版本。
- **tools**：spec §5.9 后台点火参数（background/timeout_seconds/continue/release/in_copy）冻结 17 工具契约无→v1 同步执行+真取消（进程组 kill 非线程注入，天然满足「线程死了绝不注入」），待契约 additive 升版。

## 4. 仍开放（后续 wave / 主 agent 决策）

- memory 真 bge-m3 serving profile 门槛灰度（G0#9：真模型无关中文 cosine 0.32–0.42，须按 profile 重校准 semantic_min_score ~0.5 起步，需更大评测集；Wave 1 golden 留 fake v2 profile，真模型只断言接线）。
- memory 可选 `GET /internal/v1/stats`（run 提案②：现用冻结 embedding-profiles migration.total 属主投影不伪造，是否独立路由待评审）。
- 远程 MCP / marketplace 安装（G0#13 签名/信任策略待拍板，Wave 1 禁用，install 默认 disabled + confirm）。
- legacy v1-backed 切换（gateway legacy_sse 投影 + run 四聚合面已备，把 /api/sessions|messages|compact|stats 从 M1 反代切到 run 内部面即可，形状逐字已测）。
- Postgres/NATS 实际迁移（infra 延后：G0 默认不自动启动 + docker.io 被墙需 daemon registry-mirror；compose 已改 1ms.run 本地镜像，.env secrets 0600 已生成）。
- 远程暴露 tailnet + ATLAS_GATEWAY_TOKEN（UI 验收时主人决策；当前全 loopback 未设 token）。
- flow 派单（fix 轮/核对环）活体真 dumate（缝已按 test_flow_composition 8 项 VM202 全绿接线，本轮验收范围批量派单+审批闭环）。
- scheduler 生产 handler / MCP 服务器 / web fetch_search 回调（Wave 2 属主）；24h soak（交付门禁）。

## 5. 主 agent 裁决（2026-11-23，UI 真浏览器验收后）

- **models 目录形状**：contracts/run-model.md 要求完整 ModelCatalogEntry（能力/限制）；现 model 属主透传最小 `{"data":[{"id"}]}`。**裁决：契约赢**——model 属主 additive 投影完整目录（Wave 2 补齐）；UI 已兼容两形状（最小条目诚实显示 provider=unknown/窗口「未知」，不伪造能力）。当前不阻塞验收。
- **tools 列表信封**：**裁决统一为 `{"tools":[ToolSpec…]}`**（属主现状），contracts/tools-artifacts.md additive 澄清信封形状；UI 兼容裸数组与信封（normalize.ts unwrapList）。
- **UI 真浏览器验收结论（PASS）**：http 模式 workbench 渲染无白屏无错误条；真实 sessions（11 条含已压缩）、真实 model catalog（dumate/glm/kimi/qwen/deepseek 全列）；发任务→gateway 建 run→真 dumate 流式→**178 durable SSE 事件**时间线（run.queued→tool.call→output.delta→run.succeeded）→工具调用→中文终答「已完成」。证据 deploy/ui-acceptance-final.png + ui-acceptance-render.png。三层客户端 bug（fetch this 绑定 / 导航凭据 / 真实信封形状）均经真浏览器发现并修复（mock/HTTP 测试漏网），回归先红后绿钉住。

## 6. Wave 2+ additive 扩展（主 agent 评审批准，第 30–31 轮；冻结核心仍不动）

> 以下为新属主面/路由，均向后兼容（新增不改旧），冻结 `contracts/` schema 未改。子 agent 实现、主 agent 验收＋集成。

- **skills**（补充第 15 行 Wave-1「无新 HTTP 路由」）：新增 `services/skills/router.py` 安全本地面——`GET /internal/v1/skills`（list）、`GET /internal/v1/skills/{name}`（detail，支持 R7 限定名）、`POST /internal/v1/skills/{name}/toggle`（严格 `{"enabled":bool}`，走 `manager.set_enabled` 管理原语＋http_toggle 审计）、`POST /internal/v1/skills/{name}/confirm`（严格 `{"approver":"usr_…"}`，G0#13 首次启用：approver 须 usr_ 用户 principal，svc_/chn_ 拒 400，未知技能 404，调 `manager.confirm` 为策略权威＋重验暂存字节＋http_confirm 审计；已启用幂等 200）；install/upgrade/rollback → 403 FEATURE_DISABLED（延后，manager 库仍是唯一生命周期路径）。上下文头 X-Principal-ID(401 先)/X-Workspace-ID(400)。120 测试。
- **documents**：`POST /internal/v1/documents/generate`（kind=docx/pptx/xlsx/pdf，brief/data/path，X-Workspace-ID/X-Run-ID）→ GeneratedArtifact；gateway `POST /api/v1/documents/generate`（artifacts:write，转发 run 上下文）。web 文档面板已接。
- **wecom**：gateway `/webhook/wecom`（GET URL 验证 echostr／POST 入站→签名→AES 解密→规范化→去重→建 run）；**豁免 bearer 鉴权**（企微服务器走 msg_signature 加密层），仅 `wecom_configured` 时挂载。WXBizMsgCrypt AES-256-CBC＋ReceiptStore 回执状态机。
- **undo**：gateway `GET /api/undo`、`POST /api/undo/{action_id}/undo|redo`（workspace 从 auth 绑定绝不信任 body，UndoError→404/409/400，run:write scope）；UndoLog 幂等＋无存在性泄漏＋「不伪造 Undo」。artifact-inverse 接线待办。
- **delivery**：atlasctl install/upgrade 加可选 sign_key/verify_key（Ed25519 签名升级，应用前验签＋逐文件 hash，错钥/缺签自动回滚）；默认 None 不变。
- **browser/desktop**：per-OS 适配器能力接口（探测/backend 选择，Wayland 全局输入 FEATURE_DISABLED）；windows_uia/macos_ax 仅适配层标识，**未写入冻结 desktop-action schema**（待契约 additive 升版）。