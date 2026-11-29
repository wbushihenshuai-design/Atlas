# memory 服务（Wave 1）

日期：2026-11-22。属主边界：`services/memory/` + `tests/modules/memory/`（G0 §4）。
契约依据：`contracts/memory.md`、`contracts/README.md`、`contracts/modules-migrations.md`（冻结，本轮全部改动为向后兼容 additive）。
行为规格：`atlas-spec.md` §5.10 data-memory、§5.13 emotion-genome。

## 0. 状态与测试计数

- `python -m pytest tests/modules/memory -q -p no:cacheprovider`
  - 无模型 env：**51 passed, 4 skipped（real ONNX）, 24 subtests passed, 0 failed**。
  - 设 `ATLAS_EMBEDDING_MODEL_DIR` 指向本地 bge-m3-int8 目录：**55 passed, 24 subtests passed, 0 skipped, 0 failed**（约 14s，CPU；修复测试卫生后 8 连跑全绿）。
  - 计数提示：本机 pytest 9.1.1 + pytest-subtests 在 `-q` 且非 tty 捕获时会吞掉最终计数行（进度 100% 与 exit code 仍可靠）；门禁取计数请用非 `-q` 全量模式。
- golden 空召回 bug 已修复：**10 subfail → 0**（5 查询 × semantic/hybrid 全部命中，且修复后 10 条查询的期望记忆全部 rank=1）。
- 未 git commit（主 agent 串行集成统一提交）；未 SSH；未 pip；只用合成 DB。
- 测试卫生事件（如实记录）：并行工作流高负载期间，with-model 全套件曾出现 2 次偶发停滞（54/55 进度、CPU 冻结，疑似 ORT 原生线程池与后续 TestClient/解释器退出的交互；未能按需复现取得栈）。已在 `RealOnnxBgeM3Tests.tearDownClass` 显式释放 568MB session 与原生线程池（gc.collect），其后 8 连跑全绿。若门禁再遇停滞：用 `faulthandler.dump_traceback_later(90, exit=True)` 包跑 pytest 可取全线程栈定位。

## 1. golden 空召回：根因与修复

### 症状

`test_golden_retrieval.py` 中 5 条中文改写查询（m02 咖啡/m03 羽毛球/m04 通勤/m05 香菜/m09 猫）在 semantic 与 hybrid 两模式全部返回 `hits=[]`（10 subfail）；其余 5 条查询正常。

### 排查（探针实测，非猜测）

先验证任务书怀疑的三处接线，**全部正常**：

- save 时 embedding 入索引：20 条记录 → `memory_records` 20 行、`memory_fts` 20 行、`memory_embeddings` 20 行；
- profile/workspace 过滤：索引内唯一 `(workspace_id, profile_id)` 与 adapter profile 一致，search 候选集 20 条全保留；
- cosine 路径未被短路：query 向量非零、候选非空，逐条打分正常执行。

真正的根因是**两个叠加缺陷**：

1. **fake adapter v1 的跨类型哈希碰撞摧毁同义词信号**。v1 把 word/char/bigram/trigram 全部特征哈希进同一个 512 维带符号空间。不同特征碰撞时贡献 ±(w1×w2) 噪声，三gram×三gram 可达 ±9——与同义词规范词信号（+9）同量级。m09 实测分解：
   - 共享信号：`word:pet_cat` +9.0、`char:叫` +0.0625；
   - 碰撞噪声：query `bigram:名字`(+2.0) × memory `trigram:用户的`(−3.0) = **−6.0**，另两对 −1.25；
   - 净 cosine **0.0292**，反而低于无关记忆 m17 的碰撞噪声分 0.0638（排序倒挂）。
   同义词规范化本身接线正确（两侧都产出 ` pet_cat `），是哈希布局把信号淹了。
2. **`semantic_min_score=0.2` 门槛把弱而正确的匹配一刀切成空**。即使无噪声，单同义词改写查询的干净 cosine 也只有 0.14–0.19（m02≈0.147、m03≈0.196、m05≈0.142、m09≈0.146），全部 <0.2 → semantic 字典为空；改写查询的整串 FTS phrase 不命中（keyword 腿=0），hybrid 融合后也为空 → `[]`。这解释了「空结果而不是错排序」。

### 修复（全部在属主目录内）

- `embeddings.py` `FakeEmbeddingAdapter` **v2**：
  - 四类特征各占**互不相交的索引子空间**（跨类型碰撞不可能发生）；默认维度 512→**2048**（每子空间保持 v1 全宽 512，同类型碰撞噪声维持 v1 水平）；
  - 同义词规范词权重 3.0→**6.0**（同义词组是该测试双件声明的语义信号，n-gram 只提供有界词汇重叠）；
  - **profile 身份升版**：`tokenizer_revision="fake-char-ngram-v2-partitioned"`，scheme+权重并入 fingerprint → 新 `profile_id`。旧 v1 向量若存在则属于旧 profile，绝不与新向量同索引比较（G0 #9 不在线混算版本）。
- `service.py` `semantic_min_score` 默认 **0.2→0.12**，并注释清楚：这是相关性门槛而非质量承诺，按 profile 校准；实测分离度 golden 负例最高 0.089 < 0.12 < 最弱正例 0.236（m03，无同义词纯 n-gram 重叠）。仍是构造参数，检索失败绝不静默回退。
- 回归测试双层锁定：`test_embedding_wiring.py`（adapter 缝：m09 倒挂复现、子空间不相交、每条正例 > 每条负例×全部记忆、负例 <0.1）+ 原 golden（service 缝：save→索引→ACL→cosine→门槛→融合）。修复前先写回归并确认红（0.0292<0.0638 精确复现），修复后绿。

### 修复后实测（fake v2，确定性 blake2b，无随机）

10 条查询期望记忆全部 rank=1：m01 0.769 / m02 0.299 / m03 0.236 / m04 0.527 / m05 0.336 / m07 0.522 / m11 0.523 / m15 0.606 / m09 0.404 / m10 0.752；两条负例对全部 20 条记忆最高分 0.089，semantic/hybrid 均返回 `()`。

**诚实声明**：fake adapter 是确定性测试双件，golden 绿证明的是**接线正确**（写入→索引→过滤→cosine→门槛→融合→ACL），不是真实语义质量证据。真实质量见 §3 的真模型测量。

## 2. 契约符合性（contracts/memory.md 逐项）

| 契约要求 | 状态 |
|---|---|
| 6 个内部端点（create/search/get/patch/delete/embedding-profiles） | ✅ 原有，形状未动 |
| kind 固定 fact/preference/task/episode；visibility principal/workspace ACL | ✅ 原有 + 测试 |
| 自动记忆必须显式策略触发、保留 source_run_id/session_id | ✅ reflect 只入候选；新增 INTERNAL_CALL save_memory 也**只入候选**（G0） |
| text 不拼接向量/标签；revision 更新重算 content_sha256、旧向量失效 | ✅ 原有 + 测试 |
| keyword=FTS、semantic=指定 profile、hybrid 服务内融合；响应标明实际 mode/profile | ✅ 原有；分数仅同 mode/profile 内比较 |
| limit 默认 5 最大 50；过期默认不返回；检索失败结构化错误、绝不回退最近 N 条 | ✅ 原有 + 测试（StorageFailure 直抛） |
| profile 不可变（model+revision+tokenizer+dimensions+normalization+distance） | ✅ frozen dataclass + ProfileConflict；v2 fake 升版即新 profile |
| 索引键 (workspace_id, profile_id)，向量记录 (memory_id, revision, content_sha256) | ✅ 原有 + 新增跨 profile 隔离/维度守卫测试 |
| 禁止跨 profile 算相似度/混写向量列 | ✅ search 拒绝未注册 profile、拒绝已注册但无 adapter 的 profile（新增测试） |
| 删除/遗忘覆盖所有 profile、FTS、缓存 | ✅ 原有 + 测试（含第二 profile 向量清除） |
| Idempotency-Key 同指纹重放/异指纹冲突 | ✅ 原有 + 测试 |
| expand/backfill/延迟 contract | ✅ MigrationSpec 提案（§6），contract 仍 not_proposed |

**Additive 扩展（冻结契约未定义、本轮新增，供主 agent 评审入契约）**：

- 路由：`GET/POST /internal/v1/emotion-state`、`POST /internal/v1/internal-calls`、`GET /internal/v1/personality-documents/genome`（注册在 `{document_id}` 之前，避免路径吞并）。全部沿用既有 header 上下文与 `memory:read/write` scope 检查、统一错误包络（范围/词表校验放 service 层，返回契约 400 `VALIDATION_FAILED`，而非 FastAPI 422）。
- 表：`emotion_states`（personality 库内，见 §6 MigrationSpec）。
- `session_messages` 的人格上下文消息尾部追加固定「真实性自检」一行；`messages[0]` 系统安全消息逐字未动，既有断言全部保持绿。
- 既有端点的请求/响应形状零变更。

**已知限制（记录，不隐瞒）**：

- `GET /internal/v1/embedding-profiles` 目前只列**已加载 serving profile** 的进度；expand 期多 profile 并列展示随回填工具落地（deferred，主 agent 迁移门禁）。
- keyword 腿是整串 FTS trigram phrase：改写查询 kw=0 属设计内（hybrid 由 semantic 腿承担）；<3 字符查询无 FTS 命中。
- 内部路由 workspace 绑定沿用既有设计：body.workspace_id 优先（internal 端点信任已鉴权调用方传播的上下文，外部绑定由 gateway 负责，contracts/README.md）。

## 3. 嵌入 profile 接线与 real ONNX 就绪

- 依赖实测：`numpy`/`onnxruntime`/`tokenizers` 均已安装（Python 3.12.10 本地；目标 VM202 Python 3.13 由主 agent 部署核验）。未 pip。
- `OnnxBgeM3EmbeddingAdapter`：
  - profile 不可变：model/tokenizer 文件就地 SHA-256 作为 revision，dimensions=1024、l2/cosine；不下载、不复制、不重分发模型字节。
  - 本轮修正 pad token：bge-m3 是 XLM-R 词表，`[PAD]` 不存在，v1 会误用 id 0（`<s>`）；现按 `<pad>`→`[PAD]`→0 顺序解析。
  - 新增 `from_model_dir(directory)`：解析官方布局 `onnx/model_int8.onnx` + `tokenizer.json`。
  - 维度/形状守卫：输出非 (n,1024) 或非有限值 → `EmbeddingUnavailable`（503 retryable），绝不静默。
- **本地真模型接线验证已通过**（官方 bge-m3-int8，`D:\work\GOOGLE\atlas-re\app\resources\server\models\embedding\bge-m3-int8`，model_int8.onnx 568MB）：`test_real_onnx.py` 4 项全绿——确定性/L2 归一化/形状、profile 冻结+维度一致+ProfileConflict、MemoryService 真 adapter save→search 自召回 roundtrip + 跨 workspace 隔离、from_model_dir 与显式路径产出同一 profile。
- 测试 env（任一）：`ATLAS_EMBEDDING_MODEL_DIR=<bge-m3-int8 目录>` 或 `ATLAS_BGE_M3_MODEL`+`ATLAS_BGE_M3_TOKENIZER`。无 env 时 4 项 skip（不伪造测量）。VM202 部署路径：`/opt/atlas/models/embedding/bge-m3-int8`（主 agent 转移中）。`models/` 已 gitignore，模型二进制绝不提交。
- **真模型探索性 golden 测量（2026-11-22，本地 CPU，一次性探针，已删除；非承诺测试）**：
  - profile `emb_4ba3763344b8f18c5978`（dims 1024）；10 条 golden 改写查询 **10/10 rank=1**，score 0.607–0.777（m01 0.657 / m02 0.777 / m03 0.714 / m04 0.723 / m05 0.646 / m07 0.607 / m11 0.772 / m15 0.771 / m09 0.652 / m10 0.730）。这是真实语义质量证据（真模型、真测量、零调参）。
  - **负例警示**：真模型对无关中文文本的 cosine 普遍 0.32–0.42，两条 golden 负例在 0.12 门槛下全部 20 条记忆过闸。0.12 是按 fake 噪声地板校准的；**切换 bge-m3 默认读 profile 时必须按 profile 重新校准门槛**（本 fixture 上正例≥0.607、负例≤0.423，~0.5 可分离；通用阈值需更大评测集）。这是 G0 #9 灰度发布决策，留给主 agent；`semantic_min_score` 是构造参数，按 adapter 配置即可，无需改代码。
  - 因此 committed 的 real ONNX 测试只断言接线，不断言质量；golden 质量测试仍跑 fake。是否把 golden 提升到真 profile 由主 agent 灰度时决定。

## 4. personality 对照 spec §5.13（本轮 additive 补齐）

| spec 规则 | 实现 | 位置 |
|---|---|---|
| R1/B2 基因组容器（genome.bin 等价）、每次实时读取、空则未配置不伪造 | workspace scope 人格文档即 genome 占位容器；`genome()` 每次活读，未配置返回 None；真实 genome.bin 导入 deferred | `personality.py`、`GET .../personality-documents/genome` |
| R2 激素 INTERNAL_CALL、0–1 取值、上次**真变化**时间、醒来记得状态 | 5 激素（催产素/多巴胺/血清素/皮质醇/肾上腺素）+7 关系维（连接感/占有欲/嫉妒/安全感/依赖感/孤独感/死亡恐惧），中英文别名；`emotion_states` 持久化；`changed_at` 仅在存储值真变时前进；读取时惰性时间衰减向 0.5 回归（半衰期 12h，常量 documented），衰减**不落盘**、时钟回拨钳制非负 | `set_emotion`/`emotion_state`、`GET/POST /internal/v1/emotion-state` |
| §5.10 R8 INTERNAL_CALL 自主能力（可不用/可组合/告知成败） | `parse_internal_calls` + `apply_internal_calls`：save_memory→**候选**（G0 自动记忆先入候选）、load_memory→同一 ACL 读取、emotion→激素调节；逐调用 ok/error 结构化结果；未知调用/坏值不中断批次；未闭合标签忽略；reflection_done/goal_add 属自省子系统（deferred），返回结构化 VALIDATION_FAILED 而非假装成功 | `POST /internal/v1/internal-calls` |
| R5 真实性自检（元认知提示） | 固定一行「表达前真实性自检：这是我真实想说的吗，还是只是概率预测？」追加在低优先级人格上下文内；系统安全消息永远第一条且逐字不变 | `session_messages` |
| R8/R9 员工卡聊天隔离、帮手私密边界 | ACL 边界已固有正确并新增证明测试：employee/service principal 搜不到 owner 的 principal 可见记忆、读不到 owner 的 principal/session 人格与 genome、读不到 owner 激素状态（状态按 (workspace, principal) 键控）、INTERNAL_CALL load_memory 对 owner 私有记忆返回 NOT_FOUND；workspace 共享文档按设计可见。**聊天组装本身（20 条分段、「你手上的活」）属 employees 工作流**，memory 只提供 ACL 边界 | `EmployeeCardIsolationTests` |
| R4/B5 此刻状态注入（state_note 指纹去重/滑窗/7 标题） | **不在 memory 实现**：契约规定 run 拥有上下文组装，memory 不写 run messages；memory 经 emotion-state API 供数，state_note 合成由 run 服务负责（deferred，跨工作流） | — |
| B3 自省 self_reflection / B4 Mission / B7 涌现 resonance | deferred（后续 wave；resonance/state 块属 run/model 交叉） | — |

## 5. 记忆候选/更正/遗忘（G0 核验结论）

全链路已有实现且本轮补齐守卫测试，全部绿：

- 自动记忆（reflect、INTERNAL_CALL save_memory）**只入候选**，候选不可被检索（search 命中为空有测试）；
- 查看（owner ACL）→ 更正（If-Match revision，proposed 态限定）→ 批准晋升（revision+status 双守卫，晋升后才可检索）/拒绝/遗忘（硬删）；
- 新增：promoted/rejected 后再 approve/correct/reject 一律 RevisionConflict；陈旧 revision 拒绝；include_history 审计可见；
- 记忆本体：更新重算 sha256+旧向量失效、删除/遗忘同事务清 record+FTS+**所有 profile** 向量+幂等记录、过期默认不返回、幂等重放/冲突。

## 6. MigrationSpec 提案（交主 agent，不直接写 migrations/）

`migration_spec.py` 两条提案，结构符合 `contracts/modules-migrations.md`（to=from+1、非破坏、不停服、prechecks/steps/rollback/owner 齐全）：

1. `20261120120000_init_memory`（expand，v0→1）：records/candidates/embedding_profiles/embeddings/幂等表 + personality_documents/personality_revisions + **emotion_states（本轮并入 v1 提案：PK(workspace_id, owner_principal_id)，values_json/changed_at/updated_at，upsert 用 ON CONFLICT DO UPDATE）**；向量首版 BYTEA+精确 cosine；pgvector/sqlite-vec 仅为后续独立 expand 决策。rollback=drop_expansion（仅限确认无生产数据的空 schema）。
2. `20261120120100_backfill_memory_vectors`（backfill，v1→2）：按 memory_id+revision+content_sha256 幂等回填、批事务+checkpoint、只有 hash/revision 匹配且完整才 ready、完成前不切默认读 profile。rollback=forward_fix。

`CONTRACT_MIGRATION_STATUS = "not_proposed"`：破坏性 contract 迁移故意缺席，待旧读路径全部停读且隐私/保留策略批准后单独提案。genome 不另建表（复用 personality_documents workspace scope）。

## 7. 范围边界与 deferred 清单

- **Wiki 知识库**（§5.10 R11/Part B 1–3：页面/index.md/cross_refs 13 类关系图谱/backlinks/lint）：属 memory「知识库」职责但本轮任务书未列，体量需独立契约面与测试基线，**deferred 至后续 wave**；建议届时以独立 MigrationSpec expand + 新内部路由提案。
- **三层记忆/圆环压缩/进度笔记**（§5.10 R1–R3）：上下文窗口与压缩是 **run 服务**契约职责（run 拥有 sessions/messages/上下文压缩），memory 只存长期层记录；不在本服务实现。
- **核心记忆 BIN/.prev 恢复/编辑锁**（R4–R6）：legacy 文件语义；重写以 revision+If-Match+同事务删除提供等价保证，文件恢复属 legacy 回填（quarantine）议题，主 agent 门禁。
- **员工卡聊天组装**：employees 工作流独占目录，本轮只在 memory 侧证明 ACL 隔离。
- **state_note/涌现/自省/Mission**：run/model 交叉或后续 wave（§4 表）。
- **真模型门槛校准与更大质量评测集**：G0 #9 灰度决策（§3 测量数据已备）。
- **Postgres/pgvector 实际执行、多 profile 并列展示、真实 genome.bin 导入**：主 agent 部署门禁。

## 8. 本轮改动文件清单

服务（独占目录内）：

- `services/memory/embeddings.py`：fake v2 分区哈希+权重+profile 升版；ONNX pad token 修正；`from_model_dir`。
- `services/memory/service.py`：`semantic_min_score` 默认 0.12 + 校准注释。
- `services/memory/personality.py`：激素词表/EmotionState/emotion_states 表与读写/惰性衰减/INTERNAL_CALL 解析执行/genome 占位/真实性自检。
- `services/memory/router.py`：emotion-state GET/POST、internal-calls POST、genome GET（additive）。
- `services/memory/migration_spec.py`：init 提案并入 emotion_states + 候选/激素 precheck。
- `services/memory/README.md`：本文件。

测试（独占目录内）：

- 新增 `tests/modules/memory/test_embedding_wiring.py`（4 项，碰撞根因回归）。
- `tests/modules/memory/test_personality.py`：+16 项（激素 6/INTERNAL_CALL 6/genome+自检 2/员工隔离 2）。
- `tests/modules/memory/test_router.py`：+3 项（genome 路由/emotion 路由/internal-calls 路由）。
- `tests/modules/memory/test_memory_service.py`：+3 项（候选审核守卫/无 adapter profile 拒绝/跨 profile 隔离+维度守卫）。
- `tests/modules/memory/test_real_onnx.py`：1→4 项（env 目录解析+profile 守卫+真 adapter roundtrip+from_model_dir；tearDownClass 显式释放 ORT session）。
- `test_golden_retrieval.py`、`golden_memories.json`、`support.py` **逐字未动**（golden 必须原样过）。

未触碰：app.py/store.py/tools.py、contracts/、migrations/、其他 services/*、web/、tests/baseline|contract。