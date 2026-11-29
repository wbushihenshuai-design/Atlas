# employees 服务（Wave 1 · employees+scheduler 工作流）

状态：**本地测试全绿**（`python -m pytest tests/modules/employees_scheduler -q -p no:cacheprovider`，137 项，含本工作流新增 123 项 spec 语义回归＋路由冒烟）。
行为规格权威：`D:\work\GOOGLE\atlas-re\atlas-spec.md` §5.4 dispatch-employee（A R1–R30 / B 1–17）。
绑定接口：`contracts/`（冻结）。spec 细节在不破坏契约前提下实现；冲突时契约赢，差异记录在 §4。

## 1. 模块地图

| 文件 | 职责 |
|---|---|
| `models.py` | Budget/RootSpec/ChildSpec/EmployeeCard（新增 kind/avatar/parallel/commands/check/custom/mcp 字段，全部带默认值，向后兼容） |
| `repository.py` | 属主 SQLite：卡/子 run/评审/outbox；schema v2（v1  additive 升级）；relay 标记/replay 修剪；continue/soft-remove/固定名单 |
| `orchestrator.py` | 有界子 run 编排（原有）＋ 前台等待超时转后台、continue（本次开机内）、批量/轮配额 all-or-nothing |
| `dispatch.py` | **新** resolve_dispatch_target（单派/批派/当场等共用）、超时矩阵、流程总时限、派单元规则文本、配额、team_snapshot、master_name |
| `cards.py` | **新** 卡字段门禁（只认卡 API）、档案不存钥匙＋每次现取、.removed 软删/找回、[记住:] 冲突检查、MCP 分配、技能拼文字限长、帮手提示词/交回格式 |
| `chat.py` | **新** 员工卡聊天＝只聊不干活：自己模型/无工具/闲着不调模型/90s 超时文案/鉴权拒绝族/[告诉主管:]/[记住:] |
| `loop.py` | **新** 内存 Loop/LoopController：plan_loop/worth_checking、on_submit→execute_task→test_step→放名额→take→on_interrupt 接头、SlotPool 名额票、claim_finalize 只一次、PendingReports（view_pending/mark_reported 门禁） |
| `review.py` | **新** read_columns/review_columns/parse_verdict（[严重]不过/没写结论不算过/照抄提示当没写/最后写那遍为准）、英文词边界、交回≤4000字 |
| `workspace.py` | **新** resolve_home/manifest.json（系统-only）/copy-on-write＋read_before(编号,轮)＋乐观锁、改动全文≤2万/共≤6万/二进制不放、show_diff/merge(可子集)/unmerge/盘上大小写/HELD_MERGE_REPLY、borrow_deps（Linux symlink＝Windows junction）、测试副本≤2万文件/1GB/排除生成目录与私密/删副本不跟链接 |
| `testing.py` | **新** run_check：state/returncode/output_tail(40行)/summary，每 0.25s 看 stop；测试命令只从 task/worker 来，系统不猜 |
| `provider.py` | 依赖缝（ModelGateway/ModelProvider/ToolExecutor/RunOrchestrator 协议；wait 增加可选 timeout） |
| `router.py` | HTTP 适配（原有端点不变）＋ 新增：`GET /cards/{id}`、`PATCH /cards/{id}/fields`、`DELETE /cards/{id}`、`POST /cards/{id}/chat`、`POST /dispatch/resolve`、`POST /runs/{id}/continue`、`GET /restart-reminders`、`GET /events/pending`、`POST /events/mark-published`；`POST /cards` 接受 kind/avatar/parallel/commands/check/custom/mcp（additive）；VALIDATION_FAILED→400 |
| `health.py` | readiness＋MigrationSpec 提案暴露 |

## 2. spec §5.4 符合性矩阵

图例：✅ 已实现（本轮新增或原有）｜🔧 本轮缺口补齐｜📐 契约差异（见 §4）｜⏭ deferred（属主在别的工作流，见 §5）

| spec 规则 | 状态 | 实现位置 | 回归测试 |
|---|---|---|---|
| R1 派单元规则「需要我在场吗？不需要就派」；多任务一次一起派不串行 | 🔧 | `dispatch.DISPATCH_META_RULE/DISPATCH_SELF_RULE`；`orchestrator.execute_children`（先建全部子 run 再 start，并发受 root policy 限） | test_dispatch.test_meta_rule_text…；test_orchestrator_spec.test_batch_dispatches_all_at_once… |
| R2 resolve_dispatch_target：编号→名字不分大小写、唯一匹配、None+候选、拒派核对员给原因（按她真正会用的那家） | 🔧 | `dispatch.resolve_dispatch_target`（单派/批派/当场等共用同一函数） | test_dispatch.ResolveDispatchTargetTests（6 项） |
| R3 档案不存钥匙；模型项只记厂商/模型名/地址；每次派活/执行现取 | 🔧 | `cards.write_profile/read_profile/resolve_subagent_model`（key-like 字段拒写＋读时防御剥离；key_resolver 每次调用） | test_cards.KeylessProfileTests；test_chat.test_no_tools_no_supervisor_memory_or_keys… |
| R4 卡字段只从卡 API：avatar/parallel(1~10,null=5)/commands(干活/核对)/check(查看/干活)；不传不动；对话路不认 | 🔧 | `models.EmployeeCard.__post_init__`＋`cards.normalize_card_patch`＋`repository.update_card_fields`；chat 永不触字段 | test_cards.CardFieldTests；test_chat.test_chat_never_changes_card_fields |
| R5 只有自定义员工可删；整 folder 挪 employees/.removed/<编号>-<时间>；不真删可找回；不在原地冒头像文件夹 | 🔧 | `repository.remove_employee`（custom-only 软删）＋`cards.remove_employee_folder/restore_employee_folder`；roster/get/resolve/chat 全排除 removed | test_cards.RemovalTests；test_chat.test_removed_employee_chat_does_not_resurrect_folder |
| R6 员工卡聊天只聊不干活：自己模型(没配跟默认)/无工具/闲着不调模型/不碰文件/不派活/只写自己工作间/碰不到主管记忆钥匙 | 🔧 | `chat.EmployeeCardChat`（tools=[] 恒定；空消息零调用；上下文仅边界提示+自己历史；日志只写 employees/<id>/chat.jsonl） | test_chat.ChatBoundaryTests（11 项） |
| R7 [告诉主管:一句话]／[记住:一句话]；冲突规矩不写直接说做不了 | 🔧 | `chat.parse_chat_tags`＋`cards.remember_rule`（安全冲突正则→「这是系统卡着的，做不了。」） | test_chat.test_tags…/test_conflicting_rule…；test_cards.test_remember… |
| R8 Loop 只在内存重启不续跑；root_task_id 同编号同工作间；plan_loop 派活那一刻定；worth_checking 第1轮看证据 | 🔧 | `loop.LoopController`（纯内存 dict）＋`plan_loop/worth_checking` | test_loop.test_memory_only_restart…/test_same_root_id_and_workspace…/PlanTests |
| R9 接头 on_submit(锁工作间)→execute_task→test_step(放名额前、占名额)→放名额→take→on_interrupt；claim_finalize 只一次（一份待汇报一次通知） | 🔧 | `loop.submit/execute_task/test_step/release_slot/take/interrupt/claim_finalize` | test_loop.test_joints_order…/test_submit_locks…/test_review_only_stop… |
| R10 test_on：完整副本跑测试（要开能跑命令）再给核对员；没过接着改最多2轮；改满也交回写明还剩什么；in_copy 每轮重建 | 🔧 | `loop.take`（MAX_FIX_ROUNDS=2＋remainder）＋`workspace.build_test_copy`（每轮新目录）＋`cards.require_commands_permission` | test_loop.test_same_root_id…（2轮后交回）/test_real_test_copy_pipeline |
| R11 测试命令系统不猜，从 task/worker 来；run_check {state,returncode,output_tail(40行),summary}；每0.25s看停下 | 🔧 | `testing.resolve_test_command/run_check`（POLL_INTERVAL=0.25，OUTPUT_TAIL_LINES=40） | test_testing.RunCheckTests（7 项） |
| R12 read_columns/review_columns：发现栏缩进更深；引的出处/结论不算新栏；没写结论永远不算过；[严重]不过；照抄提示当没写；最后写那遍为准；做完没有 成/部分/没成 | 🔧 | `review.read_columns/review_columns/parse_verdict` | test_review.ColumnTests/VerdictTests（9 项） |
| R13 改动全文每文件≤2万字/共≤6万字/二进制不放；交回≤4000字；show_diff；merge 可子集；盘上大小写 page.TSX→Page.tsx；锁着回 HELD_MERGE_REPLY | 🔧 | `workspace.review_payload/show_diff/merge/unmerge/_home_target`＋`review.truncate_handback` | test_workspace（payload/merge/casing/held 4 项）；test_review.HandbackTests |
| R14 resolve_home(workdir 优先,否则任务路径推)；manifest.json 记家/原路径/原哈希/合没合（帮手只写 files/）；borrow_deps node_modules 联接指回家；借 venv 设 VIRTUAL_ENV+PYTHONDONTWRITEBYTECODE=1 | 🔧 | `workspace.resolve_home/Workspace.manifest/write_file/borrow_deps/link_directory`（Linux symlink；Windows _winapi.CreateJunction→mklink /J 兜底；建不起来抛 OSError） | test_workspace.test_resolve_home…/test_helper_cannot_write_manifest…/test_borrow_deps… |
| R15 测试副本≤2万文件/1GB 先数清再拷超了不建；不拷 .git/.hg/.svn/node_modules/.venv/__pycache__/*.egg-info；私密不拷；删副本不跟链接 | 🔧 | `workspace.build_test_copy/remove_test_copy/PrivateGuard/GENERATED_DIRS` | test_workspace.TestCopyTests（3 项） |
| R16–R19 命令护栏/解析/cmd_tool 白名单/环境净化 | ⏭🔧 | 护栏本体属 tools 工作流（沙箱/进程回收）；employees 侧已实现权限门（`cards.require_commands_permission`，0x24df0088 逐字文案）与临时分工禁跑 | test_cards.test_commands_permission_verbatim_text |
| R20 时限默认：loop_test_seconds max(配置1~600默认300,min(主脑,600))；核对 max(主脑,核对默认,代码300/查资料420)；wait 1~600 坏值 DEFAULT_WAIT；no_wait_cap 不封600；正整数(300.0算)坏值按没写返回0 | 🔧 | `dispatch.normalize_timeout/loop_test_timeout/review_timeout/wait_seconds` | test_dispatch.TimeoutMatrixTests（6 项） |
| R21/R22 汇报去重：只认终态；说过一次就算交代到了；禁止跳过 view_pending/mark_reported/凭空标记 | 🔧 | `loop.PendingReports`（终态门禁＋去重＋view 门禁＋幂等 mark）；主脑轮次集成属 run 工作流 | test_loop.PendingReportTests |
| R23 事件轮 / R24 后台回执 | ⏭ | 属 run/主循环（ConversationTurn）；employees 提供终态通知（claim_finalize/interrupt 各一份） | — |
| R25 MCP 名单规整≤3台/派活只能从分到的挑；技能每个≤4000字合计≤8000字截断「（后面省略）」 | 🔧 | `cards.normalize_mcp_names/validate_dispatch_mcp/assemble_skills`；MCP 连接生命周期属 skills_mcp | test_cards.test_mcp…/test_skill_text_limits… |
| R26 停下语义：owner/all/me/别的；停在哪一步；第一次叫才 True；核对单独停不算整条停；不带编号＝全部在走流程 | 🔧 | `loop.interrupt/interrupt_review/classify_stop_reason/_stop_detail` | test_loop.InterruptTests（4 项） |
| R27 搜索排除私密/本体拷贝 | ⏭🔧 | 引擎层属 tools/web；employees 侧 `PrivateGuard` 覆盖拷贝路径（atlas 文件夹/identity.bin/本体标记） | test_workspace.test_private_places_never_read |
| R28 乐观锁：读后被改/删移→这次没有改动（逐字文案）；expected_hash 不符不拷；read_before 按(编号,轮) | 🔧 | `workspace._check_read/copy_in/write_file/read_original`（0x24e08a2d 逐字） | test_workspace.test_read_before_and_optimistic_lock/test_expected_hash…/test_reads_registry… |
| R29 master_name() 取不到写「用户」；外来文字防注入改写 | 🔧⏭ | `cards.master_name`；回执改写属 run 层 | test_cards.test_master_name_fallback… |
| R30/B10/B11 项目判定/task_journal/ATLAS.MD | ⏭ | 属 run/tools 层（项目登记与必读注入）；helpers 提示词已留 project 栏 | — |
| B1 操作类型全集 | 🔧📐 | dispatch/status/interrupt/result/merge/unmerge/retry/continue/list/employees/employee_save/employee_remove 已有对应缝；view_pending/mark_reported 在 PendingReports；dispatch_batch/batch_status/cleanup 的 HTTP 面待 run 集成（§5） | test_orchestrator_spec/test_loop |
| B2 超时矩阵 scout180/worker300/analyst240/monitor600/reviewer240；自定义 view180/work300/review240；临时180/双没写300；批外层是每件默认；流程三时间任一不封顶/全缺45min | 🔧 | `dispatch.FIXED_TIMEOUTS/KIND_TIMEOUTS/TEMP_*/resolve_timeout/batch_item_timeouts/flow_total_cap` | test_dispatch.test_fixed_role…/test_flow_total_cap…/test_batch_outer… |
| B3 角色/临时分工：只写 role 派固定员工；别的角色名＝临时(干活型,role_prompt)；双没写＝临时(执行员,无档案)；种类收窄 | 🔧 | `dispatch.resolve_dispatch_target`＋`repository.seed_fixed_roster`（小探/分析师/阿工/核对员/监视员，custom=False） | test_dispatch.test_role_only…/test_unknown_role_and_bare… |
| B4 当场等仅下一步马上要用；主人来消息或约9分钟没完转后台 | 🔧 | `dispatch.should_switch_to_background`（540s）＋`orchestrator.wait(timeout=…)`（超时不终结 root，分支继续后台跑） | test_dispatch.test_foreground_wait…；test_orchestrator_spec.test_wait_timeout… |
| B5 名额队列：每员工默认5；票('reserved',名额)/('bypass',None)；上限现读(锁外)；排着不占线程；被停的排队活放回总队列最前 | 🔧 | `loop.SlotPool`（limit_for 活读；FIFO waiters；stop_waiting 立即了结） | test_loop.SlotPoolTests（3 项） |
| B6 copy-on-write：第一次写先拷原文件；读过原文件就算读过；别多套一层家目录；改前先 read；整份重写拦（edit 语义由 tools 层执行） | 🔧 | `workspace.write_file/copy_in`（files/ 单层映射，无家目录套层） | test_workspace.test_first_write…/test_reads_registry… |
| B7 continue：只在这次开机里；到点原工作间编号不变；timeout 正整数 | 🔧📐 | `orchestrator.continue_run`＋`repository.continue_run`（_executed_this_boot 门禁；0x24eccc6d/0x24ea3679 逐字；root 已终态时同事务重开） | test_orchestrator_spec.ContinueTests（4 项） |
| B8 流程根行只认 stage test/review/fix/wait round 1~9；工作间锁着由收尾拆；每步提交前再查停下 | 🔧 | `loop.Loop.stage/round_no`（MAX_ROUND=9）＋submit 锁/claim_finalize 拆＋_active 每步复查 | test_loop.test_review_rounds_capped_at_nine… |
| B9 批量上限：超了一件都没派（逐字文案） | 🔧📐 | `dispatch.DispatchQuota`＋`execute_children(batch_limit/quota)`（默认值见 §4） | test_dispatch.test_batch_and_turn_limits…；test_orchestrator_spec（2 项） |
| B12 工程纪律注入/交回格式 | 🔧 | `cards.compose_helper_prompt/HANDBACK_FORMAT`（project 多一栏） | test_cards.test_master_name_fallback_and_helper_prompt_sections |
| B13 帮手禁止操作清单 | 🔧⏭ | 提示词注入已含清单；命令级拦截属 tools 护栏 | test_cards（prompt 断言） |
| B14 分外接程序 MCP | 🔧⏭ | 分配/子集校验在 employees；连接生命周期属 skills_mcp | test_cards.test_mcp… |
| B15 重启提醒/补存 | 🔧 | `repository.recover`（running→interrupted）＋`restart_reminders()`（retry/cancel 即清）；scheduler 侧见 scheduler/README | test_orchestrator_spec.RestartReminderTests |
| B16 团队显示：waiting 不算忙；who 打码≤20字；名字按编号取现在的 | 🔧 | `dispatch.team_snapshot/mask_who`（UI 形状属 web） | test_dispatch.test_team_snapshot… |
| B17 每任务模型现取 | 🔧 | `cards.resolve_subagent_model`＋orchestrator 每 attempt 现读 `models.configs(model_ref)` | test_cards.KeylessProfileTests |
| 0x24df93dc 英文词边界（failure/okapi 不算） | 🔧 | `review.mentions_word` | test_review.test_word_boundary… |
| 0x24a3552d/0x24a35211 聊天超时/鉴权文案 | 🔧 | `chat.CHAT_TIMEOUT_REPLY/auth_refusal`（看/清/聊/改/换头像族） | test_chat.test_timeout…/test_auth_refusal_family |

## 3. MigrationSpec 提案（交主 agent；migrations/ 未动）

`repository.MIGRATION_SPEC`（v1→v2，expand，非破坏，不停服）：
- `employee_cards` 增列 kind/avatar/parallel/commands_enabled/check_enabled/custom/removed_at/mcp_json（可空或带兼容默认）。
- `run_events` 增列 published_at（relay 标记）。
- 旧库打开即自动 additive 升级（`_UPGRADE_V1`）；v1 代码在新库上仍可运行（忽略新列）。
- rollback=drop_expansion（新列/新表未承载生产数据前）；历史提案保留在 `MIGRATION_SPECS`。
- 回归：test_outbox.test_v1_database_upgrades_additively（employees/scheduler 各一）。

## 4. 契约差异与自选默认（spec 未蒸馏出的细节，按契约优先原则定）

1. **错误包络**：spec 员工 API 错误形状 `{"ok":False,"status":…,"error":…}`（0x24ddf4b0）与冻结契约 `{"error":{code,message,…}}` 冲突 → **契约赢**，router 沿用契约包络；`DELETE /cards` 成功体保留 `ok:true`。
2. **CHECK_STATES**：spec 只给常量名未给成员 → 取 `passed/failed/timeout/stopped/error`（testing.py 文档化）。
3. **continue 时限**：B7 描述「不写照原来」与报错契约 0x24eccc6d「continue 要写 timeout_seconds」冲突 → 按报错契约**必须写正整数**（300.0 算），坏值拒绝且时限不变。
4. **批量/轮上限 N**：spec 未给数值 → 可配置默认 batch=10、turn=20（DispatchQuota），文案逐字前缀保留。
5. **DEFAULT_WAIT=30**、**worth_checking 启发式**（无改动且无未决发现→不核）、**resolve_home 推路径**（任务路径最近公共祖先）、**HELD_MERGE_REPLY 文案**、**私密判定**（atlas 目录/identity.bin/.atlas-app-copy 标记，可配置）、**1GB=1024³**、**测试副本不拷符号链接**：spec 未蒸馏出精确定义，均按保守语义实现并在代码 docstring 标注。
6. **事件 replay 窗口**：按 Wave #4 开发基线 3600s/10000 条，health 公布 `replay_window_seconds/replay_capacity`；`prune_events` 对 ISO 微秒舍入留 1µs 容差。
7. **固定员工编号**：取角色名本身（scout/analyst/worker/reviewer/monitor），名字 小探/分析师/阿工/核对员/监视员；spec 只蒸馏出 阿工/小探 两个名字，其余为自选。
8. **outbox relay**：本服务只写 outbox＋提供 pending/mark-published 面；真实总线（NATS）relay 由主 agent infra 拉起，至少一次＋消费侧 (consumer_name,event_id) 去重已在测试中模拟验证。

## 5. Deferred（属主在其他工作流/集成阶段）

- **命令护栏/解析/环境净化/进程树回收（R16–R19、B13 命令级）** → tools 工作流（沙箱唯一入口）；employees 已供权限门与 command_scope 缝。
- **MCP 连接生命周期、技能 registry（R25/B14 运行时）** → skills_mcp 工作流。
- **事件轮 R23、后台回执 R24、ConversationTurn 汇报轮集成（R21 主循环侧）** → run/主 agent。
- **项目登记 task_journal/ATLAS.MD（R30/B10/B11）、搜索排除引擎层（R27）、外来文字防注入改写（R29 后半）** → run/tools/web。
- **loop/workspace/testing 的 HTTP 暴露与 run 服务接线**（dispatch_batch/batch_status/cleanup 操作面）→ 主 agent 串行集成（本轮以 Python 缝＋回归交付，路由只加 employees 属主面）。
- **team_cards UI 形状（B16）** → web 工作流（team_snapshot 数据缝已备）。

## 6. 红线自查

零花费（FakeModel/合成 DB，无真实上游）；不运行目标程序（run_check 测试只用 `sys.executable -c` 合成命令）；凭据不打印不落盘不提交（profile 拒存 key-like 字段，key 只在内存 runtime config）；未 git commit；未 SSH；未 pip；未动 app.py/store.py/tools.py/contracts/migrations/其他 services/web/tests/baseline|contract。