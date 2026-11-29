# Go 核心（绞杀者迁移起点）

用户目标"全项目 Go 语言化"的第一步。策略见 [整体方案 §3/§8](<../docs/PRODUCT-COMPLETION-PLAN.md>)：
**保留冻结 HTTP/事件契约与 golden，逐属主把 Python 换成 Go，不 big-bang。**

## 已落地

- `go.mod`（module `atlas`，go 1.26）。
- 39 个纯逻辑属主包（每个镜像一个 Python owner，结构化错误码＋跨语言 pin；`internal/canon` 为共享助手，不计入）。
- `internal/webguard`：SSRF 守卫的 Go 移植，**镜像 `services/web/guard.py`**（IP denylist＋URL 语法＋DNS 全应答校验＋IP 钉住语义），
  结构化错误码与 Python 一致（VALIDATION_FAILED/FORBIDDEN/UPSTREAM_UNAVAILABLE）。Go 表驱动测试覆盖同等正负例。
- `internal/gatewayauth`：gateway 单租户 Bearer/loopback 认证纯逻辑移植，**镜像 `services/gateway/auth.py`**
  （loopback 集合/前缀、常量时间比对、未配置 token 即拒绝、客户端自报 principal 不采信）。
  结构化错误码与 Python 一致（UNAUTHENTICATED/FORBIDDEN）。
- `internal/gatewaylogic`：gateway 幂等＋限流纯逻辑移植，**镜像 `services/gateway/idempotency.py` 与 `ratelimit.py`**
  （`fingerprint_payload` 的 canonical SHA-256：`json.dumps(ensure_ascii=False, sort_keys=True,
  separators=(",",":"), default=str)` 逐字节镜像，含 Python repr 浮点格式与 NaN/Infinity 字面量、
  顶层 `request_id` 排除；`IdempotencyStore.begin/complete/abort` 的 new/replay/in_flight/reused 判定与
  24h 惰性 TTL 重放窗口；`replay_response`/`in_flight_response` 的状态/正文/头整形；
  `TokenBucket.consume`↔`RateLimiter.check` 的 token 桶补算（NaN 保持首参的 CPython `max/min` 语义、
  时钟回拨可负值）。时钟全部注入（float64 秒）。ASGI/FastAPI 中间件不移植（仍留 Python）。
  探针 `testdata/probe_gatewaylogic.py`（91 行/90 例，双跑字节一致）＋补充扫描
  `testdata/probe_gatewaylogic_sweep.py`（500 个随机嵌套载荷，零分歧）；Go 侧 24 个测试/64 个子例全部
  Python 硬编码 pin。
- `internal/memorylogic`：记忆检索纯逻辑移植，**镜像 `services/memory`**（models.normalize_text 的 strip/长度/NFC、
  repository.SqliteBlobVectorIndex.search 的 float32 精确余弦与 keyword_scores 的 rank→score 变换、
  service.search 的 hybrid 融合/semantic_min_score 门控/(-score,id) 排序）。NEP 50 float32 除法管线逐位镜像；
  随机向量夹具按实测累加噪声容差对齐（精确夹具逐位相等）。探针 `testdata/probe_memorylogic.py`（CPython 3.12.10＋NumPy 2.5.1，
  双跑字节一致），NFC 表由 `testdata/gen_norm_tables.py` 从同一 unicodedata 15.0.0 生成，pins 由 `testdata/gen_test_pins.py` 生成。
- `internal/emotionstate`：记忆**情绪状态**纯逻辑移植，**镜像 `services/memory/personality.py`＋`models.py`**
  （情绪词表 5 激素＋7 关系维与中英别名、`_emotion_key`、`set_emotion` 判定半（[0,1] 夹取／NaN/Inf 拒绝／
  13 维基线初始化／`changed_at` 仅在存储值**真变化**时前进）、`emotion_state` 读取投影（向 0.5 惰性衰减、
  半衰期 43200s、**时钟回拨钳 0**、任意存量键一并衰减、`stored_values`/`seconds_since_change`/`baseline`/
  `decay_half_life_seconds` 信封、衰减不落盘）、`parse_time`、人格文档投影（`PersonalityVersion.to_dict`、
  `genome` 占位＝workspace scope 文档、未配置即 `nil` 绝不伪造、`_effective` 的 session＞principal＞workspace
  优先级与 variables 合并序）、`_validate`（16384 字符/64 变量/变量名与值边界）、INTERNAL_CALL 的
  `parse_internal_calls`＋未知调用／emotion 参数／逐调用错误信封）。**复用** `internal/memorylogic` 的
  `Error`（同一 `services/memory/errors.py` 信封）与 `NormalizeText`（NFC 表）。**不移植**：SQLite 仓储/DDL/
  revision 历史、`RequestContext`/`Principal` ACL（禁用消息已给出构造器）、uuid／`utc_now`、
  `string.Template` 会话消息渲染、`apply_internal_calls` 里的 MemoryService 调用。探针
  `testdata/probe_emotionstate.py`（151 条记录，CPython 3.12.10 win32＋真实 SQLite 仓储、时钟与 uuid 钉死，
  双跑字节一致）＋ pins 由 `testdata/gen_test_pins.py` 生成；Go 15 个测试／131 run（116 子例）／151 pin。
  已知分歧：`parse_time` 只镜像 `fromisoformat` 常用子集（basic 形式/周日期等不接，情绪表值恒来自 `utc_now`）、
  `float()` 不接数字下划线与全角数字、`str.isalnum` 用 `IsLetter||IsNumber` 近似、`0.5**x` 用 `math.Pow`
  （极端 elapsed 可差 1 ulp，pins 对 `decay[999999.0]` 用 1e-15 相对容差并在测试内注明）。
- `internal/employeechat`：员工**聊天＋派活**纯逻辑移植，**镜像 `services/employees/chat.py`／`dispatch.py`／
  `cards.remember_rule`／`orchestrator.py` 的 continue·recover 门禁**（`CHAT_SYSTEM_PROMPT`、`auth_refusal`、
  `parse_chat_tags`、`send` 路由序：认证拒绝→员工查询→空消息→`MODEL_NOT_CONFIGURED`→系统提示＋「老板教过的规矩」
  →消息拼装、回复信封与超时信封、`remember_rule` 否认清单（`(?i)` 单字符折叠）与 profile 变更、history 40 条滑窗、
  chat.jsonl 行逐字节；超时矩阵 `default_timeout_for`/`resolve_timeout`/`loop_test_timeout`/`review_timeout`/
  `wait_seconds`/`flow_total_cap`/`batch_item_timeouts`、前台转后台、`mask_who`、`team_snapshot`、
  `resolve_dispatch_target`（编号优先→**casefold** 姓名唯一匹配／固定角色 vs 临时帮手／reviewer 未配模型拒绝）、
  `DispatchQuota` 原样中文拒绝、`ContinueGate`/`RecoverGate`）。**与 `internal/employeelogic` 互补、不重复**：
  员工卡校验、run 状态机、`ContinueDecision`、`RestartReminders` 仍在 employeelogic（本包只补其前置门禁，
  `Error`/`GetEmployee` 直接复用）。**与 `internal/runorchestration` 去重**：`NormalizeTimeout`/
  `BatchItemTimeouts`/`FlowTotalCap`/`WaitSeconds` 与 run 侧 `_local_*` 逐行同义，故直接委派
  （`LoopTestTimeout` 三参版不同，故自实现；`DispatchQuota` 是员工属主本尊，与 runorchestration.TurnQuota
  有测试断言中文文本逐字节一致）。`str.casefold` 由 `testdata/gen_casefold.py` 从同一 CPython 生成
  `casefold_tables.go`（1530 个码点，覆盖 ß→ss/ſ→s/ς→σ）。**不移植**：模型流与 asyncio 超时、逐轮 key 解析、
  profile／chat.jsonl 文件 IO、仓储读取、线程锁（quota 纯值、调用方串行化）。探针
  `testdata/probe_employeechat.py`（318 条记录，真实 chat/dispatch/orchestrator 代码＋假 seam，双跑字节一致）
  ＋ pins 由 `testdata/gen_test_pins.py` 生成；Go 27 个测试／163 run（136 子例）／318 pin。
  已知分歧：Go map 无插入序（JSON 无义）、字段缺失读作空串而非 KeyError、非字符串规则项被跳过、
  chat.jsonl 总转义 U+2028/9（CPython 不转）、`1e300` 饱和（同 runorchestration）。
- `internal/employeeloop`：员工 **flow/汇报门禁**纯逻辑移植，**镜像 `services/employees/loop.py`**（`plan_loop` 的 flow/test/review
  三态门与原文理由＋`flow_total_cap`（直接委派 `runorchestration.FlowTotalCap`）、`worth_checking` 第 1 轮证据启发式、
  `classify_stop_reason` 的 owner/all/me/other、`_stop_detail` 按 stage/round 的文案；`PendingReports` 的 R21/R22 门禁：只认终态
  （REPORT_NOT_TERMINAL）→ view_pending 前禁止 report / mark_reported（REPORT_WITHOUT_VIEW，两处文案不同）→ 清掉后再 report 是
  REPORT_UNKNOWN（消息内嵌 Python list repr）→ mark_reported 幂等；以及 `LoopController` 的 submit/get/active_loops/_active/
  interrupt/interrupt_review/claim_finalize 纯决策（LOOP_EXISTS、LOOP_NOT_FOUND「重启不续跑」、LOOP_NOT_ACTIVE、停止详情＋`（actor）`、
  一次 finalize 恰好一条 pending report＋一条 notification）。**与 employeelogic/employeechat 互补、不重复**：员工卡校验、run 状态机、
  `ContinueDecision`、`RestartReminders` 排序、prune/list 仍在 employeelogic（`restart_reminders` 的 NULL-first/finished_at/run_id
  排序未被本包复制，本包只测 R8 的"重启不续跑"内存语义）；聊天路由/派活与 orchestrator 前置门在 employeechat；`Error`/`TerminalStates`
  直接复用，仅给 employeelogic 新增 `PythonListRepr` 一个 additive 助手。**不移植**：asyncio 关节（execute_task/test_step/take 的
  reviewer 调用、SlotPool 排队/waiter）、workspace 锁、`review.parse_verdict`（take 的裁决解析属 review.py）。探针
  `testdata/probe_employeeloop.py`（49 条记录，真实 PendingReports/LoopController，workspace=None，双跑字节一致）＋
  `testdata/gen_test_pins.py`；Go 9 个测试／54 run（45 子例）／49 pin。已知分歧：report 缺 `root_task_id` 按空串（Python KeyError）、
  view_pending/report 返回同一 map 引用（与 Python 别名一致）、Go map 无插入序（pin 用 canonical JSON）、actor 用 "" 代替 None。
- `internal/memoryprofile`：记忆**嵌入档案**纯逻辑移植，**镜像 `services/memory/models.py`＋`repository.py`＋`service.py`** 的档案面
  （`EmbeddingProfile.__post_init__` 四段校验与原文 ValueError、`_PROFILE_ID.fullmatch`（尾随换行/空格也拒绝）、`derive_id` 的
  canonical JSON `[model, model_revision, tokenizer_revision, dimensions, normalization, distance]`（ensure_ascii=False、紧凑分隔、
  UTF-8、SHA-256 前 20 hex、`emb_` 前缀）、`to_dict` 插入序投影、`register_profile` 不可变规则（同 profile_id 不同定义 →
  ProfileConflict 409 EMBEDDING_PROFILE_CONFLICT；`definition_json` 排序字节逐字节可比）、`profile_progress` 与
  `/internal/v1/embedding-profiles` 投影（status ready/backfilling、index_backend、migration total/ready/pending 且 ready 为
  **去重键交集**）＋`{"profiles":[...]}` 信封、`content_sha256`）。**与 memorylogic 互补、不重复**：`normalize_text` 直接复用
  `memorylogic.NormalizeText`（同一 NFC 表），检索/排序/余弦/关键词/权重全部仍只在 memorylogic。**不移植**：SQLite 仓储/DDL/FK、
  definition_json 落库写入、Fake/ONNX 适配器与向量归一化、uuid/时钟。探针 `testdata/probe_memoryprofile.py`（62 条记录，真实
  SQLiteMemoryRepository＋MemoryService＋FakeEmbeddingAdapter，显式 id，双跑字节一致）＋`testdata/gen_test_pins.py`；Go 8 个测试／
  57 run（49 子例）／62 pin（其中 10 条是有序投影 pin，逐字节校验 to_dict/progress/信封的 dict 顺序）。已知分歧：dimensions 为
  int64（Python 的 `EmbeddingProfile(dimensions=True)` 在 Go 不可达）、定义比较在类型化字段上做（Python 的 `1024.0 == 1024` 由
  loader 折叠）、`DefinitionJSON` 不转义 U+2028/9（encoding/json 会转；Python ensure_ascii=False 不转）。
- `internal/toolslogic`：工具校验/政策纯逻辑移植，**镜像 `services/tools`**（models.ToolCall/from_dict/parse_rfc3339/public_error、
  legacy.validate_arguments＋edit_file 别名对、registry.build_specs 17 工具数据与 name@major 解析、
  sandbox.dangerous_command_reason 否认清单（NFKC＋str.lower（含希腊词尾 σ）＋shlex 状态机逐行镜像）＋run_python 代码守卫、
  service._check_scopes/_approval_required/_side_effecting）。结构化错误码与 router._ERROR_STATUS 映射一致。
  探针 `testdata/probe_toolslogic.py`（382 例，双跑字节一致）＋补充宽覆盖扫描 `testdata/probe_toolslogic_sweep.py`
  （3990 shell 串＋4000 宽 Unicode 串，零分歧）；NFKC/lower/cased 表由 `testdata/gen_tables.py` 生成。
- `internal/modelcatalog`：模型目录投影纯逻辑移植，**镜像 `services/model`**（`ProviderConfig.public_dict` 的
  provider_id/base_url/model/reasoning_effort/has_key、`/api/v1/provider` 与 `/health/ready` 投影、
  `ModelGateway.list_models` 的 `base_url.rstrip('/')+"/models"`、仅 api_key 真值时 Bearer 头、非 200
  ModelGatewayError（message/status_code/body 截 2000 码点）、id 过滤
  `[item["id"] for item in payload.get("data", []) if item.get("id")]` 的真值语义与畸形上游的
  AttributeError/TypeError、`/api/v1/models` 的 `{"data":[{"id":…}]}` 信封）。复用 `internal/modelroute`
  的 `ProviderConfig`（同一冻结结构，不重复定义）。**additive** ModelCatalogEntry 投影（capabilities/limits）
  按 contracts/ADDITIVE-WAVE1.md §5「契约赢」＋ web/src/api/types.ts 契约钉壳，**无 Python 对应实现**：
  未知能力/窗口诚实留空（0/`[]`/`available:true`），绝不伪造。探针 `testdata/probe_modelcatalog.py`
  （47 条记录，双跑字节一致；d30 属 httpx 解码、python 行属环境横幅，测试头注明不 pin）＋ Go 8 个测试。
- `internal/artifactpreview`：工件预览/下载授权纯逻辑移植，**镜像 `services/documents/preview.py`＋`models.py`**
  （`ArtifactRef.from_value/validate` 的 str/int 强制与字段读取顺序（created_at 先读）、`_assert_previewable`
  的 DOCX/PPTX/XLSX/PDF 白名单、`_b64encode/_b64decode` 的 binascii 宽松语义（忽略非字母表字符/补 padding/
  Incorrect padding）、`PreviewAuthorizer.issue/authorize`（canonical
  `json.dumps(sort_keys=True,separators=(",",":"),ensure_ascii=True)` claims＋HMAC-SHA256 令牌、TTL 窗口、
  绑定比较（`True==1`、`3.0==3`）、TTL 上限、单次 nonce 存储）与 `preview_descriptor`）。
  **不重复** artifactrev/artifactstorage 的 ETag/revision/条件写/路径/损坏校验：`Error` 复用 artifactrev，
  工件行→ArtifactRef DTO 直接复用 `artifactstorage.ArtifactRefDTO`。令牌逐字节可复现（时钟/nonce 注入）。
  探针 `testdata/probe_artifactpreview.py`（127 条记录，双跑字节一致；c2/f10/a34 三个无 Go 对应物的用例在测试头注明）
  ＋ Go 12 个测试。
- `internal/shellsandbox`：shell 沙箱**策略**纯逻辑移植，**镜像 `services/tools/sandbox.py` 的 ProcessSandbox 纯决策**
  （`status`/`_backend` 后端矩阵含 Windows NOT_SANDBOXED 回退与 `SANDBOX_UNAVAILABLE`；`_bwrap_prefix` 的工作目录隔离规则：
  固定 argv、/usr /bin /sbin /lib /lib64＋解释器路径的只读 bind、三条跳过规则（不存在／等于 workspace／在 workspace 内）、
  按规范化路径去重、`--bind ws /workspace --chdir /workspace --` 尾部；`_limits` 的 rlimit 算术；run_shell/run_python 的
  argv 构造；reader 的**输出上限记账**（`max(0, max-used)` 追加＋original>max 才置 overflow）；SandboxResult 信封
  （utf-8 replace 解码、returned 计**原始字节**、`rlimit`/`not_applied`、sandboxed 仅 BUBBLEWRAP）与 cancelled 信封；
  轮询 sleep 夹取）。**与 `internal/toolslogic` 互补、不重复**：危险命令 deny 清单（`dangerous_command_reason`/`ShellGuard`）
  与 run_python 代码守卫仍只在 toolslogic，run_shell 的"先 deny 再选后端"顺序留给组合层；`Error` 复用 toolslogic 的 ToolError。
  **不移植**：进程执行/线程调度/kill-tree/rlimit 落地/`Path.resolve(strict=True)` 符号链接解析（留 OS/宿主，调用方给已解析路径）。
  探针 `testdata/probe_shellsandbox.py`（66 条记录，CPython 3.12.10 win32 双跑字节一致；Linux-only 分支以 sys.platform/
  os.name 与 `PurePosixPath` 子类＋注入 exists() 集合模拟，被测算法为属主自身代码；结果信封来自真实 `run_python` 本地执行）
  ＋ Go 9 个测试/64 条 Python pin（另含 to_dict 键序与 sandboxed 形状 pin）。
- `internal/webservices`：web 抓取/搜索**纯逻辑**移植，**镜像 `services/web/service.py`**（`_html_to_text` 的
  `charset=([\w-]+)`（含 re.I 对 U+017F LONG S 的折叠）/script-style-noscript 回引号规则/tag 剥离/html.unescape/Unicode
  空白折叠/按**码点**截断；CPython `html.unescape` 全表语义（named/numeric remap/drop/最长前缀回退，表由同一 CPython 生成）；
  `DuckDuckGoHtmlProvider.search_url`（quote 默认 safe="/"）与 `parse`（两条 (?is) 正则的**属性顺序**怪癖、协议相对、
  `/l/?uddg=` 经 parse_qs 解包、非 http 丢弃）；`_pinned_request` 投影；`_safe_get` 的 301/302/303/307/308 手动重定向
  （缺 Location、每跳复检、max_redirects+1 次、too many redirects）、`max_bytes` 上限与"读到即停"语义、
  HTTP 状态→retryable 映射；`fetch_url`/`web_search` 的 output/text 形状与 max_chars/max_results 夹取）。**与
  `internal/webguard` 互补、不重复**：URL 接受判定、IP denylist、DNS 全应答校验与 IP 钉住仍只在 webguard，本包直接复用
  `webguard.ValidateURLSyntax`/`ResolvePublicIP` 与 `webguard.Error`。**不移植**：httpx client/超时/连接池/trust_env 与真实
  DNS（`Transport`/`Resolver` 注入，包内零网络）。探针 `testdata/probe_webservices.py`（2777 条记录，CPython 3.12.10＋
  httpx 0.28.1，httpx.MockTransport＋注入 DNS，双跑字节一致）＋ `testdata/gen_tables.py` 生成 html5/invalid_charref/
  invalid_codepoint/cp1252/iso-8859-15/charset-alias 表 ＋ Go 12 个测试（45 个 scenario 子测试）/2871 条 Python pin；
  已知覆盖缺口：未实现的 CPython codec（gbk/shift_jis/utf-16 等）走 utf-8 回退，探针用例在 pins 里注明不入 pin。
- `internal/runevents`：run **事件桥／outbox** 纯逻辑移植，**镜像 `services/run/events.py`＋`outbox.py`＋
  `service.py` sse_stream 的整形＋`repository.py`／`router.py`／`dispatch.py` 的 relay 判定**（M1 EventLog 的
  seq 从 1 起、信封 `ev_<uuidhex>`、`max_replay_per_run` 按最旧裁剪、replay(seq>after,limit)、空闲 heartbeat
  `seq=cursor`＋`payload.next_seq`；契约 outbox 的 durable 信封 13 字段插入序、终态 first-writer-wins（第二次终态
  返回 nil **不消耗 seq**）、`run.recovered` 先清终态守卫、终态 `payload.last_seq=自身 seq`（dict merge 原位替换）、
  `_prune` 先容量后窗口＋`event_id→seq` 墓碑（上限 100000，按插入序裁最旧）并请求持久 prune、`resolve_cursor`
  的 409/410 分支与 `run_id/oldest_available_seq/latest_seq` details、heartbeat/backpressure transient 信封、
  subscribe 的"终态已送达即关闭"；`serialize_sse` 的 `id:` 仅 durable＋`event: `＋紧凑 data 行；`sse_stream` 的
  reasoning 抹除与 durable/transient 弃队、backpressure 关门；relay 的 `event_ids`/`task_ids` 400 校验、
  `{"marked":n}`（空输入 0、去重后计实际未发布行数）/`{"cleared":[...]}` 投影与 `flow reports seam is not
  configured` 503）。**SSE 逐字节**由包内有序 JSON 编码器保证：镜像
  `json.dumps(ensure_ascii=False, separators=(",",":"))` 的插入序、CPython `repr(float)`（`1e+16`/`1e-07`/`-0.0`）、
  `\u00xx` 控制符与裸 UTF-8（U+2028 不转义）、`NaN/Infinity/-Infinity` 字面量；`occurred_at` 镜像
  `ids.to_rfc3339`（UTC＋毫秒截断＋Z），`parse_rfc3339` 兼容空格分隔形式。**与 `internal/runstate` 互补、不重复**：
  状态机合法性、`mark_terminal` 的持久竞态、取消/恢复守卫全部仍在 runstate，本包只做事件侧终态守卫（保证事件日志
  与状态一致），`Error` 直接复用 `runstate.Error`；seam 异常仍走已移植的 `runorchestration.MapSeamError`。
  **不移植**：asyncio Lock/Condition、`run_events` 的 INSERT/DELETE/`published_at` UPDATE、NATS relay、uuid 随机
  与 time.time（时钟/ID 注入）、FastAPI 路由。探针 `testdata/probe_runevents.py`（19 条记录，真实 EventLog/outbox/
  SQLite repository，uuid/time/new_id/iso_now 钉死，双跑字节一致）＋ `.out.jsonl`；Go 24 个测试。
  已知分歧：JSON 整数限 int64；`map[string]any` 载荷按键排序（Python 按插入序，`Obj` 才逐字节）；负 epoch 时间戳
  在 CPython win32 `fromtimestamp` 直接 OSError（Go 支持）；`_prune` 的 `occurred_at` 不可解析时 Go 返回错误
  （Python 同样抛出，且两者都是"先 append 再抛"）。
- `internal/configlogic`：gateway **配置解析/校验**纯逻辑移植，**镜像 `services/gateway/config.py`**
  （29 字段 dataclass 顺序与默认值、`DEFAULT_SCOPES` 8 项、`DEFAULT_FEATURE_FLAGS` 三项插入序；
  `__post_init__` 三条校验（超时正数／ready≤500／rate_capacity≥1 且 refill>0，NaN 因比较为假而**放行**——照抄不修）；
  `_parse_bool/_parse_int/_parse_float` 的 `str().strip().lower()` 语义、PEP-515 下划线、`+7`/`.5`/`1e400→inf`、
  三条 ValueError 原文＋`{value!r}` repr；`from_env` 优先级 默认<文件(`ATLAS_GATEWAY_CONFIG`)<`ATLAS_GATEWAY_<FIELD>`<overrides、
  未知键排序去重合并（文件键原样＋环境变量原名）、按 dict 插入序解析（首个失败与 Python 一致）、
  `scopes` 的 **str 分支丢空项 / 列表分支保留空项**不对称、`feature_flags` 先 json.loads 再要求全 bool（1/1.0/null 拒绝）；
  `token_configured`/`wecom_configured`/`upstreams()`（rstrip("/")＋真值过滤，skills/voice **故意排除**）/
  `public_dict()`（13 键插入序、token/ui_path/绝对路径永不出现、upstreams 为 sorted 名单））。投影用有序
  `Values`（Python dict 序）返回，便于逐字节序列化。**不移植**：真实文件 IO（注入 `ReadFileFunc`）、`os.environ`、
  FastAPI 挂载/启动期。探针 `testdata/probe_configlogic.py`（8 条记录，真实解析/构造/from_env＋临时 JSON 文件，
  双跑字节一致）＋ `.out.jsonl`；Go 14 个测试。已知分歧：`ui_path` 默认取仓库相对 `ui.html`（Python 由 `__file__`
  推绝对路径，public_dict 本就不含）；int 解析不接 Unicode 数字（`１２３`/`٣`）；`str.lower` 用逐码点映射
  （ASCII flag 词表等价）；`scopes` 非可迭代值的错误文本为 Go 自有；`ATLAS_GATEWAY_CONFIG` 不可读消息保留 Python
  前缀但其 OSError/JSONDecodeError 正文随平台/版本变化，不 pin。
- `internal/legacysessions`：legacy **会话/消息/压缩/统计 形状投影与聚合**纯逻辑移植，**镜像 `store.py`＋
  `services/run/repository.py`＋`services/run/router.py`＋`services/run/service.py`＋`services/gateway/legacy.py`**
  （`list_sessions` 的 `id,title,updated_at,has_summary,compacted_upto` 投影与 `ORDER BY updated_at DESC LIMIT ?` 语义
  （LIMIT 0 → 空数组、负数 = 不限、并列按 SQLite 观测到的稳定降序）；legacy `messages` 投影只取 `id,role,content,created_at`
  （绝不追加 reasoning_content）；`has_summary` 是 SQL `summary IS NOT NULL`，空串摘要仍为 1（非 Python 真值）；`compacted_upto`
  NULL 保持 JSON null；`s_<12hex>` 旧 sid 生成（`ensure_session` 的 `sid or …` 语义）＋`SESSION_ID_RE`
  （`ses_<uuid>`|`s_<12hex>`，400 VALIDATION_FAILED 原文）；`RunRepository.stats()` 的 `{sessions,messages}` 二键投影
  （**故意丢弃** store 的 memories 计数）与 `RunService.stats()` 的 `{sessions,messages,memories}` 三键信封；`RunService.compact`
  的纯聚合半部（500 条 history 窗口、`used<=compact_at` 与 `len<=keep_recent+1` 两道门、`ids[-keep_recent:]`
  （0/负数的 Python 切片语义）、positional `zip(history, ids)` 的 `old` 清单、上一轮摘要 prefix 前插、
  `max(ids - keep_ids, default=0)` cutoff、`{compacted,summary,compact_at}` 响应）；`legacy.py._sessions_url` 的 P01 目标选择
  （`legacy_sessions_v1` 关 → None 保持 M1；开 → run base `rstrip("/")`＋path＋**原样** query；run_url 空 →
  503 UPSTREAM_UNAVAILABLE「run upstream is not configured」）与 legacy 四 route ↔ run 内部路径表（sessions/messages 已切 v1，
  compact/stats 仍走 M1，映射仅作文档化接线目标）。**复用**：token 估算直接调 `runorchestration.EstimateTokens`
  （同一 execution.py 启发式）、有序 JSON/CPython 浮点 repr 用 `runevents.Obj`/`EncodeJSON`、run 侧错误信封 `runstate.Error`、
  gateway 侧 `gatewaylogic.Error`。**不重复**：`internal/runsession` 的上下文拼装（本包从不组装模型上下文，只决定喂哪些存量消息）、
  `store.Store` 的 SQL/DDL/`history`/`compactable`/`set_summary`、`_summarize` 的中文 prompt/convo 格式化（每消息 1200 字截断、
  `[tool_calls: …]` 后缀、20000 字上限）与模型流、`ensure_session` 的 INSERT/UPDATE、`_proxy_bytes`/`_proxy_sse` 与
  `forwarded_request_headers`/`safe_response_headers`、run 的 `bind_context`/`require_scope`/`workspace_guard`、memory owner 的
  `count_memories` HTTP 调用（memories 计数注入）。探针 `testdata/probe_legacysessions.py`（36 条记录：真实 `Store`＋
  `RunRepository`＋`RunService.compact`（假 model seam，同库二次跑以 pin `old` 清单）＋`RunService.stats`（假 memory seam）＋
  真实 `SESSION_ID_RE`、router endpoint 守卫、`_sessions_url`、`create_legacy_router`/`create_router` 路由表；uuid 钉死，
  双跑字节一致）＋ pins 由 `testdata/gen_test_pins.py` 生成；Go 26 个测试／57 run（31 子例）／36 pin。
  已知分歧与边界：`ORDER BY updated_at DESC` 并列序属 SQLite 观测行为（Go 用稳定降序镜像，SQL 不保证）；rowid 限 int64；
  truthy 非字符串 content 在 Python 抛 TypeError、Go 记 0 token（content 列 NOT NULL TEXT，契约外）；**>500 条可压缩消息**时
  history 窗口与全量 id 列表位置错配，最新 2 条会被摘要却又仍在原文（cutoff 落后最大 id），已 pin；`if not old` 分支按契约不可达
  （ids ⊇ history），仍镜像并有单测；keep_recent<0 按 Python `ids[k:]` 只压缩最老 k 条。
- `internal/modelstream`：模型网关 **SSE 帧/故障转移纯决策**移植，**镜像 `services/model/openai_stream.py`＋`gateway.py`＋`service.py`**
  （`SSEDecoder` 逐行 `rstrip("\r\n")`／`:` 注释／`data:` 5 字符后 `lstrip()`／空行以 `"\n"` 拼接刷新，裸 `data:` 冲成 `""`；
  `OpenAIStreamParser.feed_payload` 的 `[DONE]`→provider_done、role/reasoning_content/content 三通道分离与**同帧顺序**、
  tool_calls 按 `index` 的 **Python dict 键语义**聚合（`1`≡`1.0`≡`True`、`"2"` 独立、非整数浮点独立、list/dict 不可哈希报 TypeError）、
  `started` 仅在 id/name 真值时翻转一次、`arguments` 逐片 `str(value)` 累加、`finish_reason` 真值才记、
  `final_tool_calls` 按 index 排序（str/int 混合抛 CPython TypeError 且**先写左操作数**）、`validated_tool_calls` 的
  `arguments or "{}"` 校验；`stream_chat_completions` 的 `stream=True` 插入（已有键原位替换）、非 200 的
  `Model gateway returned HTTP n`＋`body[:2000]` **码点**截断、无终端帧门禁
  「Upstream closed before a terminal frame; the answer is truncated」、收尾 `upstream_closed`；
  `stream_with_failover` 的重试集 `{408,409,425,429,500,502,503,504}`＋`status_code is None`、
  **一旦出过内容（delta/reasoning/tool_call_start/tool_call_delta）就不再转移**、`provider_error`/`provider_failover`
  信封与「先发 provider_error 再抛原异常」顺序；`_event` 的 **json.dumps 默认分隔符** SSE 字节、`error` 事件
  payload **无 `type` 键**且键序 message/status_code/provider_id/model；`stream_chat` 的
  `{**event, "provider_id", "model"}` additive 富化（modelroute 文档里挂空的那块）。**与 `internal/modelroute`
  互补、不重复**：`EffectiveProvider`（model/reasoning_effort 覆写）、`ParseStreamBody`、`StreamChatPayload`/
  `StreamChatURL`/`StreamChatHeaders` 与 reasoning_effort 的 payload 规则全部仍只在 modelroute；本包从「请求已建好、
  provider 已选定」之后接手，reasoning 在本包只表现为独立的 `reasoning_content` 增量通道。帧 JSON 由包内
  **CPython `json.loads` 兼容解码器**（NaN/Infinity/-Infinity 字面量、重复键保首位置、超 int64 走 `*big.Int`、
  `JSONDecodeError` 九种报文与 `line/column (char)` 位置）＋`pyjson.go` 默认分隔符编码器负责。**不移植**：
  httpx 流/超时/`aiter_lines`、真实 POST、async generator、env 读取。探针 `testdata/probe_modelstream.py`
  （99 条记录，CPython 3.12.10 win32＋httpx 0.28.1，MockTransport 与脚本化 `stream_chat`，双跑字节一致）＋ pins 由
  `testdata/gen_test_pins.py` 生成；Go 13 个测试／97 run（84 子例）／99 pin。已知分歧：`JSONDecodeError` 位置是**字节**偏移
  （Python 是字符偏移，ASCII 帧一致）；孤立代理项以 WTF-8 存并按 `\uXXXX` 回写；`sorted(tools)` >2 个互不可比键的
  TypeError 操作数命名不 pin（两边都抛）；末行 `assert last_error` 分支 Python 不可达，Go 仅保留 `LastError` 观测。
- `internal/memoryrepo`：记忆**仓储投影**纯逻辑移植，**镜像 `services/memory/repository.py`＋`service.py` 读路径 ACL＋`models.py` 的 to_dict**
  （`_row_to_record` 的 `embedding_profile_id`→profile 查表（缺失 `KeyError`）＋`MemoryRecord.__post_init__` 按属主顺序校验
  （`normalize_text`／kind/visibility／revision／created_at+updated_at+expires_at 时间戳，**存储文本保留原文**，NFC 返回值被丢弃）；
  `_row_to_candidate` **零校验**；`get_record`/`get_candidate` 的 nil 行→nil；`MemoryRecord`/`Embedding`/`CandidateMemory`/
  `MemoryFilters` 的**有序 to_dict**；`list_records` 的 workspace 过滤（**无 ORDER BY**）；`Principal.has_scope`（`ns:*`
  通配、`memory` 裸命名空间不够）、`_context`（workspace 先于 scope）、`_can_read`（同 workspace 且 workspace 可见或本人）、
  `_readable_record`（不存在与无权一律 NOT_FOUND）、`_filtered_records`（kinds 空＝不过滤／session 非 None 才过滤／
  `expires_at <= now` 丢弃）；`create_record` 幂等判定（同哈希重放原记录、异哈希 409 IDEMPOTENCY_CONFLICT、
  原记录被删 404「the original idempotent memory was deleted or forgotten」）、`update_record`/`delete_record` 的
  rowcount 守卫与属主默认报文、`delete_record` 的四步清理顺序、`_insert_record` 的 **15 列存储形状**（即候选→记录提升的写入形状）
  与 FTS 行/向量键、`propose_candidate` 的 11 列形状、`keyword_scores` 的 FTS 短语构造（`"` 翻倍、<3 字符短路）与
  rank→score 变换、`_load_profiles` 的 `definition_json`→profile 行加载、`_create_schema` 版本门禁与 `health()` 投影。
  **复用**：`memorylogic.Error`／`NormalizeText`、`memorycandidates.Candidate`（行→DTO 直接产出该共享结构）、
  `memoryprofile.EmbeddingProfile`/`ProfileView`。**不重复**：余弦检索／关键词评分融合／命中排序仍在 memorylogic；
  候选状态机（approve/reject/correct/forget、revision 递增、content_sha256、reflect 上限、候选列表排序）仍在 memorycandidates；
  profile 校验/derive_id/register_profile 不可变规则/profile_progress 仍在 memoryprofile；DDL、FTS5 bm25、向量 BLOB、
  事务、`_storage_errors`、uuid/时钟仍留 Python。探针 `testdata/probe_memoryrepo.py`（64 条记录，真实
  `SQLiteMemoryRepository`＋`MemoryService` ACL 助手＋假 adapter，仅对「属主写入器不会产出」的行用裸 SQL 造，
  双跑字节一致）＋ pins 由 `testdata/gen_test_pins.py` 生成；Go 18 个测试／24 run（6 子例）／64 pin。
  已知分歧：`list_records` 无 ORDER BY，实测返回的是 `memory_records_workspace` 索引序（非插入序），故 Go 只保序调用方
  行序、pin 只比集合；`parse_time` 只镜像属主会写/读的 RFC 3339 形式（含空格分隔、显式偏移、小数秒），
  basic 格式与纯日期形式不接；`definition_json` 加载走 Go `encoding/json`（畸形报文与「多个未知关键字」的报错名与环境相关，不 pin）；
  `dimensions` 为 int64（Python 接受 4.5/True，见 memoryprofile 分歧）；`UpdateGuard` 由调用方传入行是否存在
  （对应属主在坏 rowcount 后的二次 `get_record`）。
- `internal/schedulerrepo`：scheduler **读侧投影/选取**纯逻辑移植，**镜像 `services/scheduler/repository.py`＋`service.py`**
  （`_schedule`：`spec_json` 解回 `ScheduleSpec`＋`enabled` INTEGER→bool，且 Python pop 后重插使 `spec` 排到 dict 末尾；
  `_occurrence`：`cancel_requested` 转 bool、`scheduled_at=iso_time(scheduled_for)` 追加在末尾；`ScheduleSpec.to_dict`
  13 键顺序、`from_dict(**value)` 的 dataclass TypeError 原文（未知名/缺 1·2·3·4 个必填位的 `'a', 'b', and 'c'` 连接式）、
  `spec_json` 的 **ensure_ascii=True 紧凑字节**（探针用真实 `spec_json` 列做逐字节回转）；`list_schedules` 的
  `ORDER BY created_at, schedule_id`；`get_schedule`/`get_occurrence` 的 NOT_FOUND（消息就是裸 id）；`recover()`/`poll()`
  的**到期选取循环**（按 list_schedules 序、只收 planned 结果、**首个错误即中止整轮**，前面已写入的保留）；`_dispatch`
  的 `max(0, max_concurrency-active)`；`service.board()`（`{schedule_id,enabled,**to_dict(),next_run_at,...}` 合并序、
  `+inf` → JSON null、occurrence 页、`Counter` 首见序计数）；`repository.health()`；`recover_running` 与
  `cancel_missed_queued_side_effects` 的**行选取序**；`list_events` 的 row→envelope DTO。**与 schedulerstore/schedulerlogic
  互补、不重复**：occurrence 状态机（claim/succeed/fail/cancel/waiting/retry/interrupted）、`enqueue_due` 的 G0 判定、
  `list_occurrences` 的排序＋state/limit 守卫、`list_events` 的 rowid 序＋limit 守卫、`mark_events_published` 仍在
  schedulerstore；cron 解析/`next_cron_after`/`initial_next`/`due_plan`/`parse_time`/`iso_time`/`ValidateSpec` 仍在
  schedulerlogic。直接复用：`Error`/`RouterStatus`/`ISOTime`/`ValidateSpec`、`schedulerstore.Occurrence`/`EventRow`/
  `EnqueueDue`/`MarkInterrupted`/`CancelMissedQueued`/`ListOccurrences`、有序 JSON 编码器 `runevents.Obj`+`EncodeJSON`。
  **不移植**：SQLite 查询/事务、uuid、`time.time()`（时钟注入 float64、id 由调用方生成）。探针
  `testdata/probe_schedulerrepo.py`（20 条记录，真实 `SchedulerRepository`＋`SchedulerService.board`，冻结时钟＋确定性
  new_id，双跑字节一致）＋ pins 由 `testdata/gen_test_pins.py` 生成（生成后自动 gofmt）；Go 15 个测试／20 pin。
  已知分歧：`interval_seconds` 为 `*int64`，Python 的 `True`（bool 是 int）与 `1.5` 不可达（探针把这两例标为 Python-only）；
  `once_at="2026-13-01…"` Python 报 `month must be in 1..12`（fromisoformat 先校验日历），Go 报 schedulerlogic 的统一
  invalid-isoformat 文本（两边都抛，文本不同）；payload 按解码后的**有序值**（`runevents.Obj`/`json.Number`）重新序列化，
  属主自写的紧凑 `spec_json` 逐字节回转，外来 payload 的空白/转义写法会被规范化；`recover_running` 的 SELECT 无 ORDER BY，
  pin 的是实测 `occurrences_claim_idx` 扫描序（scheduled_for 升序，属查询计划而非契约，Go 保调用方行序）；
  `cancel_missed_queued` 的 `ORDER BY scheduled_for` 无第二键，并列保调用方（rowid）序；board 的 counts 只统计
  **被 limit 裁剪后的页**；health 的 occurrences 是 SQLite GROUP BY 序（非契约，Go 收调用方有序对）；非字符串字段类型
  （如 `name=5`）的 Python 宽松接受不镜像。
- `internal/employeeroster`：员工**名册投影/移除助手**纯逻辑移植，**镜像 `services/employees/repository.py`＋`cards.py`**
  （`_employee_dict`：`skills_json`/`mcp_json` 解码＋`commands_enabled`/`check_enabled`/`custom` INTEGER→bool，且 Python
  pop 后重插使 `skills`/`mcp` 排到 dict **末尾**（REST 响应体逐字节 pin）；`get_employee`/`list_employees` 的
  NOT_FOUND＋`removed_at` 过滤与 `ORDER BY employee_id`（SQLite BINARY＝字节序＝Go 串序）；`set_employee_status`/
  `update_card_fields`/`remove_employee` 的判定顺序（status ValueError→`get_employee` 的
  `unknown employee_id: …`→custom-only→`WHERE removed_at IS NULL` 的 rowcount 守卫，**后者的消息是裸 id**）；
  `router.remove_card` 的 `{ok,employee_id,removed_folder}` 信封；`health()`（employees 排除已移除、runs 计数、
  replay 窗口/容量）；`seed_fixed_roster` 幂等（`get_employee(include_removed=True)` 探测，软移除的固定员工**不重建**）；
  `cards.py` 未移植的纯助手：`master_name`、`assemble_skills`（4000/8000 与「（后面省略）」，按**码点**计长）、
  `_KEY_FIELD_PATTERN`＋`_strip_key_fields`/`_assert_no_key_fields`、`write_profile` 的纯清洗投影（先**拒绝**后清洗、
  model 只留 provider/model/base_url 且缺省时**追加**在末尾）、`removed_folder_name`（`gmtime` 负小数向 -inf 截断）、
  `restore_employee_folder` 的 id 反解、`resolve_subagent_model`（key 每次现取的 seam）、`compose_helper_prompt`。
  **与 employeelogic/employeechat/employeeloop 互补、不重复**：员工卡校验（`EmployeeCard.__post_init__`）、card patch
  归一化/MCP 名/命令权限/`effective_parallel`/`master_name` 本体仍在 employeelogic；聊天路由/派活超时在 employeechat；
  plan/汇报/finalize 门禁在 employeeloop。直接复用：`Error`（同 code＋HTTPStatus 映射）、`GetEmployee`/
  `RemoveEmployeeDecision`/`ValidateEmployeeStatus`/`NormalizeCardPatch`/`MasterName`/`Assignment` 与 `SchemaVersion`/
  `ReplayWindowSeconds`/`ReplayCapacity`、`Card.Guard()` 转成 employeelogic 的窄视图、`runevents.Obj`+`EncodeJSON`。
  **不移植**：SQLite DDL/事务、uuid、`time.time()`、profile 文件读写（只 pin 有序 dict）、文件夹移动/恢复 IO。
  探针 `testdata/probe_employeeroster.py`（18 条记录，真实 `EmployeeRepository`＋cards 助手，冻结时钟＋确定性 new_id＋
  临时目录，双跑字节一致）＋ pins 由 `testdata/gen_test_pins.py` 生成（生成后自动 gofmt）；Go 17 个测试／18 pin。
  已知分歧：`master_name` 委派 employeelogic（Go 空白判定），CPython `str.strip()` 还剥 U+001C..U+001F，故
  `"\x1c主人\x1e"` Python 得「主人」、Go 保留分隔控制符（已 pin 为分歧；NBSP/U+3000 一致）；`skills_json`/`mcp_json`
  数字化为 `[]string`（Python 原样带任意 JSON）；`profile.model` 非 mapping 时 Python 抛裸 ValueError（`dictionary update
  sequence…`），Go 返回自有错误；`write_profile` 的 indent=2 文件字节属调用方 IO；Go map 无插入序，故清洗/卡片 DTO
  用有序 `Obj` 承载（`ObjFromMap` 是降级近似）。
- `internal/gatewayhealth`：gateway **health/ready 聚合**纯逻辑移植，**镜像 `services/gateway/health.py`**
  （`_probe` 的观测→check 投影：200=ok／其它状态=`HTTP {n}`／抛出的异常=`type(exc).__name__`，latency 为
  `round((time.monotonic()-started)*1000, 2)` 的 CPython 精确舍入（含 half-to-even 平局、NaN/±Inf/-0.0）；
  legacy 404→`/status` 回退判定（**仅** `legacy` 上游、`remaining > 0.01` 严格门、共享同一 ≤500ms 预算，其余上游不回落、
  绝不探测下游 `/health/ready`）；`check_upstreams` 上游集合为空即 `{}`（在读取 `ready_timeout_ms` 之前短路）、
  `config.upstreams()` 序即探测序、`dict(results)` 重名保首位/取末值；`ready_payload` 的状态聚合（config_error 真值→
  not_ready 且**丢弃**探针 checks 换合成 config check、非空全非 ok→not_ready、部分非 ok→degraded、空集合→ok；
  Python 该函数的 config 参数从不读取，故 Go 签名同样省略）；`status_payload` 的 capability 投影（degraded/ok＋
  replay 窗口/容量＋feature_flags＋name→status）；`ready_timeout_ms/1000.0` 预算换算与 service.py 的
  `503 if not_ready else 200`）。返回有序 `runevents.Obj`，ready/status 响应体逐字节可比。**不移植**：httpx 探测/
  asyncio.gather/每探测 client/transport、FastAPI 路由、`time.monotonic`/`datetime.now`（注入 float 秒/ISO 串）、
  配置加载与 `ready_timeout_ms<=500` 校验（仍属 `internal/configlogic`）。探针
  `testdata/probe_gatewayhealth.py`（真实 `_probe`/`check_upstreams`＋httpx MockTransport、脚本化单调时钟、
  冻结 `utc_now_iso`，13 条记录，双跑字节一致）＋ pins 由 `testdata/gen_test_pins.py` 生成；Go 19 个测试／13 pin
  （229 条 latency 采样、12 条状态映射、11 条回退场景、9 份 ready 体、4 份 status 体、7 个时间戳、10 条预算换算）。
  已知分歧：`Check` 自带 status，Python 的 checks 缺 `"status"` 时的 KeyError 不可表示；非 httpx 异常在 Python 会从
  `_probe` 逃逸（Go 无该缝，异常类名由调用方给出）；`UTCTimestamp` 恒四位年份（CPython 的 %Y 交给平台 strftime）。
- `internal/runrepo`：run **仓储投影/聚合**纯逻辑移植，**镜像 `services/run/repository.py`**
  （`_run_dict` 行→DTO：四个 JSON 列解码＋`cancel_requested=bool(int)`，键序是 pop-then-append 的 CPython 序；
  **`error_json` 只读不 pop，故原始列仍留在 DTO 里**、与解码后的 `error` 并存，真值 `error_json="null"` 解出 None；
  `list_runs`/`children_of` 的 workspace_id/parent_run_id 精确过滤与 `ORDER BY created_at`（并列无第二键，Go 保调用方序）；
  `run_counts` 的 state→COUNT 投影与 `health()` 的 `{ok: user_version==1, schema_version}`（sqlite 异常路径与
  version 0 同形）；`latest_checkpoint` 投影（`pending_tool_json` 假值→None、存 `"null"` 也解成 None；写入侧 `{}`/None
  都落 NULL）；`reserve_child_budget` 的 remaining 四名算术（两个 token 上限用 `budget.get` 可选）、首个越界名优先、
  `merged` 的 dict 赋值序与原文 ValueError；`settle_child_budget` 的 `max(0, …)` 释放（缺失键补 0 在末尾）与用量累加；
  `budget_exceeded` 的 422 BUDGET_EXCEEDED 映射）。**互补、不重复**：状态机/`mark_terminal`/`request_cancel`/
  `recover_interrupted` 仍在 `internal/runstate`；事件日志/outbox/重放/prune 仍在 `internal/runevents`；legacy 会话消息
  形状与 `stats()` 的 `{sessions,messages}` 仍在 `internal/legacysessions`；幂等 new/replay/in_flight/reused 与 24h
  惰性 TTL 仍在 `internal/gatewaylogic`（本包不再实现）；`ChildBudget`/`RootBudget`/`RemainingToolBudget`（编排层预算）
  仍在 `internal/runorchestration`。直接复用：`runstate.Terminal`、`runorchestration.NewError`、`runevents.Obj`/
  `EncodeJSON`/`DecodeObj`。**不移植**：SQLite 查询/事务/条件 UPDATE、`json.dumps` 写形状（默认分隔符）、uuid/时钟、
  outbox relay、`ORDER BY seq DESC LIMIT 1` 的行选取。探针 `testdata/probe_runrepo.py`（真实 `RunRepository`＋真实
  SQLite 临时库、冻结时钟到 1767323045.123、id 由 spec 给出，13 条记录，双跑字节一致）＋ pins 由
  `testdata/gen_test_pins.py` 生成；Go 19 个测试／13 pin（2 份完整 DTO 字节＋键序、8 组列表查询、6 组 state 计数、
  3 组 health、2 份 checkpoint＋列形状、14 组预留、4 组结算、1 份错误信封）。已知分歧：int64 边界与 JSON 中超界整数
  降级为 float；NaN/Infinity 字面量与重复键的 `json.loads` 行为不镜像（属主写入列不会产生这两种形状）；`list_runs`
  并列序属查询计划；`run_counts` 分组序属 SQLite 临时排序器（`CountStates` 复现同一序）；`reserved_json` 值取 int64。
- `internal/employeesreview`：员工**核对交回（review handback）**纯逻辑移植，**镜像 `services/employees/review.py`**
  （spec §5.4 R12/R13 与 0x24df93dc）。`read_columns`：栏头只在**基缩进**成立（比当前栏更深的「结论：」/「出处：」是正文，
  所以引用的出处/结论不开新栏；空行不结束栏，非缩进非栏头文本才结束；同一栏**最后写的那遍为准**，后一遍为空即覆盖成 ""）；
  `_indent`（空格 1／tab 4／其余字符停，故 NBSP/U+3000 不算缩进）；`review_columns`（照抄提示「过/不过」「成/部分/没成」＝没写；
  做完没有→done/partial/not_done，其余 nil；findings 逐行 strip 后过滤空行）；`parse_verdict`（发现里 [严重]/［严重］永远不过→
  「发现里有[严重]，算不过。」；没写结论永远不过（有/无发现两套原文）；结论含 不过/不通过/未通过/没通过→不过；含 过/通过→通过
  （「未过」含「过」故**算过**，属主词表如此，已 pin 不修）；其余按没写结论）；`mentions_word`（ASCII 词后不得紧跟字母、
  大小写不敏感；中文词为**大小写敏感**的纯子串）；`truncate_handback`（R13：≤4000 **码点**，3984＋16 码点标记）。
  本包**没有错误码**：review.py 一个异常都不抛（无 `EmployeeError`），所有函数全函数化、无副作用。
  **与 employeeloop/employeelogic/employeechat 互补、不重复**：employeeloop 早前把 `review.parse_verdict` 明确留在属主侧
  （take 的 asyncio 关节），本包补齐这条纯决策；员工卡/run 状态机/聊天路由/flow 门禁仍各自归位。CPython 字符串原语按
  **真实解释器**校验并入 pin：`str.isspace()`（29 个码点，含 U+001C..U+001F／U+0085／U+00A0／U+2000..U+200A，与 re 的 `\s`
  对 str 完全同集）、`str.splitlines()` 的 10 类边界（U+001F 是空白但**不是**行边界；末尾换行不产生空尾行）、`str.strip()`、
  以及 re.IGNORECASE 对 ASCII 词的**简单**大小写折叠（全范围实测只有 U+0130/U+0131→i、U+017F→s、U+212A(KELVIN)→k 四个额外码点，
  它们同时被 `(?![A-Za-z])` 当字母；不存在多字符折叠，ß 不等于 ss）。探针 `testdata/probe_employeesreview.py`
  （238 条记录，真实 review.py＋CPython 原语实测，CPython 3.12.10 win32，双跑字节一致）＋ pins 由
  `testdata/gen_test_pins.py` 生成（BMP 用 `\uXXXX`、辅助平面用 `\UXXXXXXXX` 写 Go 字面量，避免代理对）；Go 16 个测试／
  248 run（232 子例）／238 pin。已知分歧：Go map 无插入序（pin 用 canonical JSON 排序键）；Go 字符串无法承载孤立代理项
  （坏 UTF-8 逐字节解成 U+FFFD）；`text` 为 string，Python 的鸭子类型与 loop.py 的 `str(reply)` 强转留调用方；
  `truncate_handback` 在 limit<16 时照抄 Python 负下标的怪癖（已 pin）；`mentions_word` 用自写扫描（不经 Go regexp，避免
  `(?i)` 折叠集差异），逐例与属主一致。
- `internal/runclients`：run **HTTP 客户端纯决策**移植，**镜像 `services/run/clients.py`（＋`services/run/errors.py`
  的 `upstream_error`）**（`context_headers` 的五个恒有头＋`",".join(sorted(scopes or []))`＋可选头仅真值注入；
  `build_transport` 的注入优先／默认 `retries=2`（**仅连接建立**，已发出的副作用绝不重放）、`trust_env=False`、共享 SSL 上下文；
  base_url `rstrip("/")`＋path 逐字拼接（tool-call/cancel/approval/memories-search/embedding-profiles）；
  `json_request` 的 `>=400→upstream_error`／`204 或空体→None`／解码失败→503「upstream returned a non-JSON response」；
  `upstream_error` 的 KNOWN_CODES＋`[A-Z][A-Z0-9_]+` 门禁（`message` 经 `str()`＋默认＋1024 **码点**截断）、details/run_id 仅
  类型对才采信、状态表回落、`>=500` 折叠成 503、未知状态保状态码而码为 INTERNAL；`transport_failure_error` 的
  timeout→504／其余→503；`ModelClient.catalog` 三形状投影（`{"data":[…]}`→`{"name":id}` 真值过滤／`models` 或裸 list 浅拷贝）；
  `stream_generate` 的两条面：contract 冻结 DTO 键序（request_id/run_id/attempt/model/messages/tools/stream/
  reasoning_content_policy/deadline_at＋可选 reasoning_effort/temperature/max_output_tokens）与 M1 的 OpenAI 化
  messages/tools＋temperature＋可选 model/reasoning_effort；`_openai_messages`（falsy content→""、`call_{index}` 回落、
  `arguments_json` 成员优先、嵌套 function name/arguments 回落）与 `_openai_tools`（`type=="function"` 且含 function 时
  **原样直通、不复制**）；非 200「model service returned HTTP {n}」、超时→504、其它传输失败无状态、畸形 SSE；
  clients.py **自己那套** SSE 行解析（`rstrip("\r\n")`、`event:`→strip、`data:`→lstrip、**仅空行 flush**、纯空白行不 flush、
  末帧未终止即丢弃、contract 模式忽略 `event:` 种类）与 `_normalize_contract_event`（model.output.delta 先 delta 后 reasoning、
  tool_call.delta 的 `int(index, default 0)`＋name/id 均非 None 才发 start、usage `or {}`、completed `or "stop"`、
  failed 抛 `StreamError`）；`stream_with_failover` 的重试集 `{408,409,425,429,500,502,503,504}`＋nil、**出过内容即不再转移**、
  provider_error/provider_failover 信封、`at least one model provider config is required`；`ToolsClient.execute` 的
  202→轮询（**先解码再判 202**，故 202 无 JSON 体是错误；`result.get("call_id") or call["call_id"]`）、`wait_call` 的
  status 判定＋`remaining <= 0.1` 门、cancel 尽力而为吞 RunError/TransportFailure、approval/get_call/search 直通；
  `MemoryClient.count_memories` 的 stats 路径 `memories:int` 与 embedding-profiles 的 `migration.total:int`（首个命中、
  空列 0、bool 因 `isinstance(bool,int)` 记 1/0）。**与 `internal/runbudget` 互补、不重复**：`parse_deadline`/
  `effective_deadline`/`remaining_seconds`/`BaseClient._timeout` 与 httpx.Timeout 仍只在 runbudget，本包只委派
  `(*ModelClient).StreamDeadline`→`runbudget.ClientEffectiveDeadline`、`(*ToolsClient).WaitCallDeadlineExceeded`→
  `runbudget.RemainingSeconds`（0.1 门与 504 文案属 clients.py 本尊）。**与 `internal/modelroute` 互补、不重复**：provider
  选择/`or []` 抽取/float(temperature)/gateway 载荷仍只在 modelroute，`ProviderConfig` 直接复用；本包的 M1/contract 载荷是
  clients.py 的另一套形状。**与 `internal/modelstream` 的关系**：modelstream 移植的是 **model 属主**的 SSE/故障转移
  （openai_stream＋gateway）；clients.py 内含一套**独立更简**的行解析与 failover（不同异常类型、不同 ValueError 文案、
  不同前缀处理），两套在 Python 里都真实存在，故各自在属主包内移植、各自 pin，不合并。**复用**：`Error` 直接别名
  `runstate.Error`（errors.py 只移植一次，本包只补 upstream 构造器）、`runevents.Obj`/`EncodeJSON`/`DecodeObj` 承载有序
  载荷与 CPython 浮点 repr。**不移植**：httpx client/stream/`aiter_lines`、真实 POST、SSL 上下文构造、日志、
  asyncio 轮询 sleep、`request_id` 形参（Python 侧 upstream_error 从不读取）。探针
  `testdata/probe_runclients.py`（真实 clients.py＋errors.py，**内存内**替换 httpx.AsyncClient/AsyncHTTPTransport 并冻结
  时钟到 2026-01-02T03:04:05.123Z，零网络；150 条结构化记录（含 1 条环境横幅不入 pin）＋40 条**逐字节键序**记录，共 190 行，
  双跑字节一致）＋ pins 由 `testdata/gen_test_pins.py` 生成；Go 16 个测试／130 run（114 子例）／189 pin
  （149 结构化＋40 有序，含 `KNOWN_CODES`／`_STATUS_CODE_MAP` 词表，运行期全部命中）。
  已知分歧：JSON 数字模型（`runevents.DecodeObj` 整数为 int64＝Python；`encoding/json` 为 float64 会改变 `str()` 文本与
  `isinstance(x,int)`）、Go 无关键字默认值（`NewModelClient` 补 "model-service"、`NewContextHeaderOptions` 补 "user"；
  零值 struct 的 `PrincipalKind=""` 与 Python 显式传 "" 等价）、`details` 由有序对象转 map 丢插入序、容器 `str()` 在 Go map
  上按键排序（Python 保留插入序）、SSE 里的 NaN/Infinity 字面量按畸形处理（runevents/encoding/json 拒绝，provider 不发）、
  `tool_calls` 为真值非 list 时的错误类型名略有差异。

```bash
go test ./internal/webguard
go test ./internal/memorylogic ./internal/toolslogic
go test ./internal/modelcatalog ./internal/artifactpreview
go test ./internal/modelstream ./internal/memoryrepo
go test ./internal/shellsandbox ./internal/webservices
go test ./internal/emotionstate ./internal/employeechat
go test ./internal/employeeloop ./internal/memoryprofile
go test ./internal/runevents ./internal/configlogic
go test ./internal/legacysessions
go test ./internal/schedulerrepo ./internal/employeeroster
go test ./internal/gatewayhealth ./internal/runrepo
go test ./internal/runclients
go test ./internal/employeesreview
```

```bash
# 重新生成跨语言 pin（改动 Python 属主或探针后）
python internal/emotionstate/testdata/probe_emotionstate.py > internal/emotionstate/testdata/probe_emotionstate.out.jsonl
python internal/emotionstate/testdata/gen_test_pins.py
python internal/employeechat/testdata/probe_employeechat.py > internal/employeechat/testdata/probe_employeechat.out.jsonl
python internal/employeechat/testdata/gen_test_pins.py
python internal/employeechat/testdata/gen_casefold.py   # 仅当 CPython Unicode 版本变化
python internal/employeeloop/testdata/probe_employeeloop.py > internal/employeeloop/testdata/probe_employeeloop.out.jsonl
python internal/employeeloop/testdata/gen_test_pins.py
python internal/memoryprofile/testdata/probe_memoryprofile.py > internal/memoryprofile/testdata/probe_memoryprofile.out.jsonl
python internal/memoryprofile/testdata/gen_test_pins.py
python internal/runevents/testdata/probe_runevents.py > internal/runevents/testdata/probe_runevents.out.jsonl
python internal/configlogic/testdata/probe_configlogic.py > internal/configlogic/testdata/probe_configlogic.out.jsonl
python internal/legacysessions/testdata/probe_legacysessions.py > internal/legacysessions/testdata/probe_legacysessions.out.jsonl
python internal/legacysessions/testdata/gen_test_pins.py
python internal/modelstream/testdata/probe_modelstream.py > internal/modelstream/testdata/probe_modelstream.out.jsonl
python internal/modelstream/testdata/gen_test_pins.py
python internal/memoryrepo/testdata/probe_memoryrepo.py > internal/memoryrepo/testdata/probe_memoryrepo.out.jsonl
python internal/memoryrepo/testdata/gen_test_pins.py
python internal/schedulerrepo/testdata/probe_schedulerrepo.py > internal/schedulerrepo/testdata/probe_schedulerrepo.out.jsonl
python internal/schedulerrepo/testdata/gen_test_pins.py
python internal/employeeroster/testdata/probe_employeeroster.py > internal/employeeroster/testdata/probe_employeeroster.out.jsonl
python internal/employeeroster/testdata/gen_test_pins.py
python internal/gatewayhealth/testdata/probe_gatewayhealth.py > internal/gatewayhealth/testdata/probe_gatewayhealth.out.jsonl
python internal/gatewayhealth/testdata/gen_test_pins.py
python internal/runrepo/testdata/probe_runrepo.py > internal/runrepo/testdata/probe_runrepo.out.jsonl
python internal/runrepo/testdata/gen_test_pins.py
python internal/runclients/testdata/probe_runclients.py > internal/runclients/testdata/probe_runclients.out.jsonl
python internal/runclients/testdata/gen_test_pins.py
python internal/employeesreview/testdata/probe_employeesreview.py > internal/employeesreview/testdata/probe_employeesreview.out.jsonl
python internal/employeesreview/testdata/gen_test_pins.py
```

## 迁移纪律

- 每个 Go 属主替换前：Python/Go 契约对比 → 合成测试 → 真端点 E2E → 只读影子 → 停旧写者 → 备份/迁移/校验 → 新写者 → 回归。
- 副作用禁双跑；unknown outcome 禁盲重放；审批/ACL/幂等语义不退化。
- 界面继续 TypeScript；少量 OS ABI/Office/ML 依赖可保留（非"源码零 Python"硬承诺）。

## 仍待做

- Go gateway/config 已落 `internal/configlogic`（解析/校验），gateway 路由/中间件仍待移植；run/session、模型路由、审批、工件/调度等属主逐步移植。
- 员工 flow 已落 `internal/employeeloop`（plan/汇报门禁/finalize 决策），asyncio 关节（execute_task/test_step/take 的 reviewer 调用、
  SlotPool 排队/waiter）与 workspace 锁仍留 Python；`review.parse_verdict` 已落 `internal/employeesreview`
  （该包只提供纯裁决，take 的 reviewer 调用与超时仍留调用方）。
- 记忆嵌入档案已落 `internal/memoryprofile`（derive_id/不可变注册/投影），SQLite 仓储/DDL 与 Fake/ONNX 适配器仍留 Python。
- run 事件面已落 `internal/runevents`（信封/seq/终态守卫/重放游标/SSE），asyncio 实时订阅与 NATS relay 仍留 Python/基础设施。
- legacy 会话/消息/压缩/统计形状已落 `internal/legacysessions`（投影/聚合/守卫/目标选择），SQL 读取、`set_summary` 写、
  `_summarize` 模型调用、memory 计数 HTTP 与 gateway 逐字节代理仍留 Python/调用方。
- 模型网关 SSE/故障转移决策已落 `internal/modelstream`（帧解析/事件归一/终端门禁/重试矩阵/`_event` 字节），
  httpx 流与真实 POST、async generator、`provider_from_env` 仍留 Python；模型选择/载荷仍只在 `internal/modelroute`。
- 记忆仓储投影已落 `internal/memoryrepo`（行→DTO/ACL/过滤/幂等守卫/写入形状/短语构造），SQLite DDL 与 bm25、
  向量 BLOB 读写、事务、候选状态机（memorycandidates）与 profile 注册（memoryprofile）仍留既有属主/Python。
- 调度读侧投影/选取已落 `internal/schedulerrepo`（行→DTO/spec 字节/排序/NOT_FOUND/到期选取循环/board/health/恢复选取），
  SQLite 查询与事务、poll/worker asyncio 循环、outbox relay 仍留 Python/调用方；occ 状态机与 cron 数学仍在
  `internal/schedulerstore`/`internal/schedulerlogic`（本表早前未列，两者已存在）。
- 员工名册投影/移除助手已落 `internal/employeeroster`（卡片 DTO/排序/状态与移除守卫/seed/health/cards 纯助手），
  SQLite 写与事务、profile 文件读写、文件夹移动/恢复 IO、`create_employee`/`update_card_fields` 的落库仍留调用方；
  卡片校验/host 侧规则仍在 `internal/employeelogic`。
- gateway health/ready 聚合已落 `internal/gatewayhealth`（`_probe` 观测→check 映射/latency 舍入/legacy 404 回退/
  ready+status 状态聚合/≤500ms 预算），真实 httpx 探测（`check_upstreams` 的 client+transport_factory）、
  `/health/live` `/health/ready` `/api/v1/status` FastAPI 路由与 `state.config_error` 的来源仍留 Python/调用方。
- run 仓储投影/聚合已落 `internal/runrepo`（`_run_dict` 行→DTO/`list_runs` 排序过滤/`run_counts`/`health`/
  `latest_checkpoint`/子预算预留与结算/`BUDGET_EXCEEDED` 映射），SQLite 查询与事务、条件 UPDATE、
  `save_checkpoint`/`reserve_child_budget`/`settle_child_budget` 的写回、`idempotency_*` 的持久分类与
  `append_event`/`events`/`prune_events` 仍留 Python 或既有属主（runevents/gatewaylogic）。
- 员工核对交回已落 `internal/employeesreview`（read_columns 栏头/缩进/最后一遍为准、review_columns 清理与 completion 映射、
  parse_verdict 裁决、mentions_word 词边界、truncate_handback 码点截断），loop.py 的 take()/reviewer 调用、`review_timeout`
  超时矩阵（仍在 `internal/employeechat`）、chat/flow 门禁与 workspace.py 的 `review_payload` 文件 IO 仍留 Python/调用方。
- run HTTP 客户端纯决策已落 `internal/runclients`（context 头/URL/两条面的载荷/响应投影/错误映射/SSE 行解析与归一/
  故障转移/工具轮询门/取消吞并/记忆计数），httpx client/stream/`aiter_lines` 与真实 POST、SSL 上下文构造、日志、
  轮询 `asyncio.sleep` 仍留 Python；超时/剩余秒数数学与 httpx.Timeout 仍只在 `internal/runbudget`。
- per-OS 原生适配器（浏览器/桌面/音频）Go 化＋真机验收。
- 与 Python 属主共存期的契约一致性 CI。
