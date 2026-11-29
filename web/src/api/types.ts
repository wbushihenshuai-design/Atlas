export type RunState =
  | 'queued'
  | 'running'
  | 'waiting_approval'
  | 'cancelling'
  | 'recovering'
  | 'succeeded'
  | 'failed'
  | 'cancelled';

export type ReasoningEffort = 'minimal' | 'low' | 'medium' | 'high';
export type Persistence = 'durable' | 'transient';

export interface ContractError {
  code: string;
  message: string;
  retryable: boolean;
  request_id: string;
  run_id?: string | null;
  details?: Record<string, unknown>;
}

export interface Principal {
  principal_id: string;
  kind: 'user' | 'service' | 'channel';
  scopes: string[];
}

export interface ModelMessage {
  role: 'system' | 'user' | 'assistant' | 'tool';
  content: string;
  reasoning_content?: string;
  tool_calls?: Array<{ id: string; name: string; arguments_json: string }>;
  tool_call_id?: string;
  name?: string;
}

export interface RunSpec {
  spec_version: '1.0';
  request_id: string;
  workspace_id: string;
  principal: Principal;
  run_id: string;
  parent_run_id: string | null;
  session_id: string;
  messages: ModelMessage[];
  model: { name: string; reasoning_effort?: ReasoningEffort; temperature?: number };
  tool_policy: {
    allowed_tools: string[];
    approval_policy: 'default' | 'always' | 'reject_required';
  };
  budget: {
    deadline_at: string;
    max_elapsed_ms: number;
    max_steps: number;
    max_tool_calls: number;
    max_input_tokens?: number;
    max_output_tokens: number;
    max_cost_microusd?: number;
  };
  idempotency_key: string;
  feature_flags: Record<string, boolean>;
  client: { name: string; version: string; channel?: string };
}

export interface ArtifactRef {
  artifact_id: string;
  workspace_id: string;
  uri: string;
  media_type: string;
  size_bytes: number;
  sha256: string;
  revision: number;
  created_by_run_id: string;
  created_at: string;
}

export interface ToolResult {
  call_id: string;
  run_id: string;
  status: 'succeeded' | 'failed' | 'cancelled' | 'approval_required' | 'indeterminate';
  output: unknown;
  text?: string;
  artifacts: ArtifactRef[];
  error: ContractError | null;
  started_at: string;
  finished_at: string;
  attempt: number;
  replayed: boolean;
  effect: { outcome: 'none' | 'committed' | 'unknown'; retry_safe: boolean };
  truncation: null | {
    original_bytes: number;
    returned_bytes: number;
    next_cursor: string | null;
  };
}

export interface OutputDeltaPayload {
  message_id: string;
  content_delta: string;
  reasoning_content_delta: string;
  attempt: number;
}

export interface ToolCallPayload {
  call_id: string;
  name: string;
  arguments: Record<string, unknown>;
  attempt: number;
}

export interface ToolResultPayload {
  call_id: string;
  name: string;
  status: ToolResult['status'];
  result: ToolResult;
}

export interface TerminalPayload {
  state: 'succeeded' | 'failed' | 'cancelled';
  last_seq: number;
  error: ContractError | null;
}

/** ApprovalRef binding per contracts/tools-artifacts.md: hash + 单次批准 + 过期时间。 */
export interface ApprovalRequiredPayload {
  approval_id: string;
  call_id: string;
  name: string;
  arguments: Record<string, unknown>;
  action_sha256: string;
  expires_at: string;
}

export interface RunEventPayloadMap {
  'run.queued': Record<string, never>;
  'run.started': Record<string, never>;
  'run.output.delta': OutputDeltaPayload;
  'run.message.completed': { message_id: string; content: string; reasoning_summary?: string };
  'run.tool.call': ToolCallPayload;
  'run.tool.result': ToolResultPayload;
  'run.compacted': { summary: string; compact_at: string };
  'run.approval.required': ApprovalRequiredPayload;
  'run.cancel_requested': { reason: string; requested_by: string; deadline_at: string };
  'run.child.cancel_requested': { child_run_id: string; reason: string };
  'run.recovered': { checkpoint_seq: number; attempt: number };
  'run.succeeded': TerminalPayload;
  'run.failed': TerminalPayload;
  'run.cancelled': TerminalPayload;
  'stream.heartbeat': { last_committed_seq: number; server_time: string };
  'stream.backpressure': { last_committed_seq: number };
}

export type RunEventType = keyof RunEventPayloadMap;

export interface RunEvent<T extends RunEventType = RunEventType> {
  event_id: string;
  request_id: string;
  workspace_id: string;
  principal_id: string;
  run_id: string;
  parent_run_id: string | null;
  seq: number;
  type: T;
  schema_version: 1;
  occurred_at: string;
  producer: 'run';
  persistence: Persistence;
  payload: RunEventPayloadMap[T];
}

export interface RunResult {
  spec_version: '1.0';
  run_id: string;
  parent_run_id: string | null;
  session_id: string;
  workspace_id: string;
  state: RunState;
  output: {
    content: string;
    reasoning_content?: string;
    reasoning_summary?: string;
    artifacts: ArtifactRef[];
  };
  usage: {
    input_tokens: number;
    output_tokens: number;
    reasoning_tokens: number;
    cost_microusd: number;
  };
  steps: number;
  tool_calls: number;
  attempt: number;
  last_seq: number;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  error: ContractError | null;
  recovery: { resumable: boolean; checkpoint_seq: number; reason: string | null };
  feature_flags: Record<string, boolean>;
}

export interface LegacySession {
  id: string;
  title: string;
  updated_at: number;
  has_summary: boolean;
  compacted_upto: number;
}

export interface LegacyMessage {
  id: number;
  role: 'user' | 'assistant' | 'tool';
  content: string;
  created_at: number;
}

export interface ModelCatalogEntry {
  name: string;
  provider: string;
  display_name: string;
  context_window: number;
  max_output_tokens: number;
  reasoning_efforts: ReasoningEffort[];
  capabilities: Array<'text' | 'tools' | 'vision' | 'reasoning'>;
  available: boolean;
}

/**
 * 开源单机 onboarding：`POST /internal/v1/model/test-connection` 的请求与响应。
 *
 * 请求由调用方自带（BYO）base_url/model/api_key —— 开源形态不依赖托管账号，
 * 任何一台机器填入自己的端点即可验证「接入大脑」是否可用。
 * 响应逐项声明**这次探测的真实结论**（聊天能不能跑、工具能不能跑），
 * 缺失的布尔/数值在 API 边界归一化为 null（属主未声明），面板显示「未声明」；
 * 绝不把缺省当成连接成功，也不替属主补一个 tools_ok=true。
 */
export interface ModelConnectionRequest {
  base_url: string;
  model: string;
  api_key: string;
}

export interface ModelConnectionResult {
  /** null = 属主未返回 ok（面板不把缺省当成连接成功）。 */
  ok: boolean | null;
  chat_ok: boolean | null;
  tools_ok: boolean | null;
  /** '' = 属主未回传 model（面板不用输入值冒充属主确认）。 */
  model: string;
  latency_ms: number | null;
  /** null = 属主没有给出失败原因；有值时按原文展示，不改写成成功文案。 */
  error: string | null;
}

/**
 * 工具条目。契约目标是完整 ToolSpec；真实 tools 属主（/internal/v1/tools）目前
 * 只透传 name/description/parameters/permissions/side_effecting，其余字段可能缺省。
 * 归一化后缺失字段用 'unknown' 哨兵表达「属主未声明」（timeout_ms 用 0 哨兵），
 * 面板据此显示「未声明」，绝不按 risk 推断副作用或补一份看起来完整的策略表。
 */
export interface ToolSpec {
  name: string;
  version: string;
  owner: 'tools' | 'artifacts' | 'memory' | 'web' | 'browser' | 'desktop' | 'unknown';
  description: string;
  input_schema: Record<string, unknown>;
  output_schema: Record<string, unknown>;
  /** 参数 JSON Schema（与 input_schema 同源）；null = 属主未给出 schema。 */
  parameters: Record<string, unknown> | null;
  /** true=会产生副作用；false=只读；null=属主未声明（面板不按 risk 猜）。 */
  side_effecting: boolean | null;
  risk: 'read' | 'write' | 'destructive' | 'privileged' | 'unknown';
  idempotency: 'idempotent' | 'conditional' | 'non_idempotent' | 'unknown';
  /** 0 = 属主未声明超时预算（与 ModelsPanel 的 0=absent 哨兵同约定）。 */
  timeout_ms: { default: number; maximum: number };
  permissions: { required_scopes: string[]; workspace: 'none' | 'read' | 'write' | 'unknown' };
  approval: 'never' | 'policy' | 'always' | 'unknown';
  legacy: null | { name: string; string_result: true };
}

export type MemoryKind = 'fact' | 'preference' | 'task' | 'episode';

export interface MemorySearchRequest {
  workspace_id: string;
  query: string;
  mode: 'keyword' | 'semantic' | 'hybrid';
  limit: number;
  embedding_profile_id?: string;
  filters: {
    kinds: MemoryKind[];
    session_id: string | null;
    include_expired: false;
  };
}

export interface MemorySearchResponse {
  query: string;
  mode: MemorySearchRequest['mode'];
  embedding_profile_id: string | null;
  hits: Array<{
    memory_id: string;
    text: string;
    kind: MemoryKind;
    score: number;
    revision: number;
  }>;
}

/** contracts/memory.md + contracts/schemas/memory-record.schema.json */
export interface EmbeddingProfile {
  profile_id: string;
  model: string;
  model_revision: string;
  tokenizer_revision: string;
  dimensions: number;
  normalization: 'l2' | 'none';
  distance: 'cosine' | 'l2' | 'dot';
}

export interface MemoryRecord {
  memory_id: string;
  workspace_id: string;
  owner_principal_id: string;
  session_id: string | null;
  source_run_id: string | null;
  kind: MemoryKind;
  text: string;
  visibility: 'principal' | 'workspace';
  revision: number;
  embedding: EmbeddingProfile & { content_sha256: string; status: 'pending' | 'ready' | 'failed' };
  created_at: string;
  updated_at: string;
  expires_at?: string | null;
}

/**
 * Candidate DTO from the services/memory M2 surface (/internal/v1/memory-candidates*).
 * Additive to contracts/memory.md (G0: 自动记忆先入候选，支持查看、更正、遗忘).
 */
export interface MemoryCandidate {
  candidate_id: string;
  workspace_id: string;
  owner_principal_id: string;
  session_id: string | null;
  source_run_id: string | null;
  kind: MemoryKind;
  text: string;
  status: 'proposed' | 'promoted' | 'rejected';
  revision: number;
  created_at: string;
  updated_at: string;
}

/**
 * services/employees 员工卡片（M2 面，GET /api/v1/employees/cards）。
 * 属主形状：employee_id/name/role/skills/model_ref/status/current_run_id/
 * experience_summary/kind/avatar/parallel/commands_enabled/check_enabled/custom/
 * mcp/updated_at。缺失字段在 API 边界归一化为 'unknown' / '' / null，面板显示
 * 「未声明」，不替属主补默认模型、不把未声明状态猜成 active。
 */
export type EmployeeCardStatus = 'active' | 'paused' | 'disabled' | 'unknown';

export interface EmployeeCard {
  employee_id: string;
  name: string;
  role: string;
  /** '' = 属主未声明 model_ref（面板显示「模型未声明」，不猜模型）。 */
  model_ref: string;
  status: EmployeeCardStatus;
  skills: string[];
  kind: string;
  current_run_id: string | null;
  experience_summary: string;
  /** null = 属主未声明 custom（固定员工 / 自定义员工都由属主判定）。 */
  custom: boolean | null;
  /** ISO 时间；属主给 epoch 秒时在边界换算；无法解析 = null（更新时间为「未声明」）。 */
  updated_at: string | null;
}

/**
 * memory 属主 emotion-genome 投影（ADDITIVE-WAVE1 §memory）：
 * GET /internal/v1/emotion-state。
 * values = 惰性衰减后的读值（5 激素 + 7 关系维，0..1）；stored_values = 最近一次
 * 显式调整的落盘值，null 表示从未有显式状态（此时 values 全是基线读值）；
 * changed_at 只在存储值真变化时前进。越界/非数值维度在边界丢弃，
 * 面板据维度数量诚实回退，不外推缺失维度。
 */
export interface EmotionState {
  workspace_id: string;
  owner_principal_id: string;
  values: Record<string, number>;
  stored_values: Record<string, number> | null;
  changed_at: string | null;
  seconds_since_change: number | null;
  baseline: number | null;
  decay_half_life_seconds: number | null;
}

export interface WorkspaceFile {
  workspace_id: string;
  path: string;
  media_type: string;
  size_bytes: number;
  sha256: string;
  revision: number;
  etag: string;
  updated_by_run_id: string;
  updated_at: string;
}

export type DocumentKind = 'docx' | 'pptx' | 'xlsx' | 'pdf';

export interface DocumentTable {
  headers: string[];
  rows: Array<Array<string | number>>;
}

/** services/documents（P15）brief：docx/pptx/pdf 要求 title 与 summary；xlsx 只使用 data。 */
export interface DocumentBrief {
  title: string;
  summary: string;
  sections?: Array<{ title: string; paragraphs?: string[]; bullets?: string[] }>;
  bullets?: string[];
  next_steps?: string[];
  table?: DocumentTable;
}

export interface DocumentData {
  table?: DocumentTable;
  chart?: { title?: string; categories: string[]; series: Array<{ name: string; values: number[] }> };
  sheets?: Array<{ name?: string; headers: string[]; rows: Array<Array<string | number>> }>;
}

/** preview_descriptor()：仅安全元数据；可视化预览仍需签名短时单次授权（Office 还需 LibreOffice）。 */
export interface DocumentPreviewDescriptor {
  artifact_id: string;
  workspace_id: string;
  media_type: string;
  sha256: string;
  revision: number;
  size_bytes: number;
  kind: DocumentKind;
  page_count: number | null;
  slide_count: number | null;
  sheets: Array<{ name: string; max_row: number; max_column: number; formula_count: number }>;
  requires_libreoffice_for_visual_preview: boolean;
  authorization: string;
}

export interface GenerateDocumentResponse {
  path: string;
  artifact: ArtifactRef;
  validation?: Record<string, unknown>;
  preview: DocumentPreviewDescriptor;
}

/**
 * services/skills 管理面（G0#13）：GET /api/v1/skills 的条目。
 * 技能清单是 host-global；gateway 注入调用方上下文，不接受匿名调用。
 */
export interface SkillSummary {
  name: string;
  version: string;
  enabled: boolean;
  description: string;
  permissions: string[];
  installed_at: string;
  updated_at: string;
}

/** detail/toggle/confirm 返回 summary + status/commit；属主不回传宿主路径。 */
export interface SkillDetail extends SkillSummary {
  status: 'installed';
  commit: string | null;
}

export interface SkillInventory {
  skills: SkillSummary[];
  installed: number;
  enabled: number;
}

/**
 * services/voice（P08/P09）只读投影：GET /internal/v1/voice/status。
 * 属主只读 VoicePipeline 状态与注入的 manifest；本面从不打开麦克风/扬声器、
 * 不录音/播放、不跑 ASR/TTS/VAD 推理，也不下载模型。缺字段在 API 边界归一化为
 * null（未知）或 fail-closed 的 false，绝不伪造在位/可用/可商用。
 */
export type VoiceState = 'idle' | 'listening' | 'thinking' | 'speaking';

/** 属主 _stage_flags 的四个槽位；只有 asr+tts 决定 available（voice 是可选项）。 */
export type VoiceStage = 'wake' | 'asr' | 'tts' | 'voiceprint';

/** 属主 kind 词表：wake | asr | tts | vad | voiceprint（按 servable 扩展保留 string）。 */
export type VoiceModelKind = 'wake' | 'asr' | 'tts' | 'vad' | 'voiceprint' | (string & {});

export interface VoiceModelEntry {
  id: string;
  kind: VoiceModelKind;
  license: string;
  /** 属主从 license + provenance 派生（fail-closed），不是模型自报字段。 */
  commercial_ok: boolean;
  /** null = 尚未钉住 hash（本阶段不下载模型）。 */
  sha256: string | null;
  /** 只公开溯源 URL；本地路径属于宿主状态，属主会 redact 成 null。 */
  source: string | null;
}

export interface VoiceManifest {
  count: number;
  models: VoiceModelEntry[];
  /** null = 属主未声明 rights_clean（不代替属主断言）。 */
  rights_clean: boolean | null;
}

export interface VoiceMicrophone {
  state: string | null;
  /** true = 设备侧占位（本面从不打开音频）；false = 调用方注入的真实快照。 */
  placeholder: boolean | null;
  open: boolean | null;
  muted: boolean | null;
  source: string | null;
  note: string | null;
}

export interface VoiceAudio {
  real_audio: boolean | null;
  inference: boolean | null;
  mode: string | null;
}

export interface VoiceStatus {
  service: string;
  version: string;
  schema_version: number;
  time: string;
  /** null = 属主返回了词表外的状态；面板显示「未知」而不是猜一个。 */
  state: VoiceState | null;
  enabled: boolean | null;
  available: boolean | null;
  reason: string | null;
  stages: Record<VoiceStage, boolean>;
  manifest: VoiceManifest;
  microphone: VoiceMicrophone;
  audio: VoiceAudio;
}

/** GET /internal/v1/voice/models：rights-clean manifest 投影（不含宿主路径）。 */
export interface VoiceModels {
  service: string;
  version: string;
  schema_version: number;
  time: string;
  count: number;
  rights_clean: boolean | null;
  licenses: string[];
  models: VoiceModelEntry[];
}

/**
 * gateway 撤销日志条目（GET /api/undo，newest-first）。
 * gateway 只登记已应用、且可逆的动作及其 before/after 快照；kind 是属主自由词表
 * （file.write / memory.forget / skills.toggle …），UI 只当标签渲染，不按 kind 猜行为。
 * undone 在 API 边界归一化为 boolean | null：null = 属主未声明，面板按 fail-closed 处理。
 */
export interface UndoEntry {
  action_id: string;
  workspace_id: string;
  run_id: string | null;
  kind: string;
  target: string;
  before: unknown;
  after: unknown;
  applied_at: string;
  undone: boolean | null;
}

/** Exact grant JSON is deployment-specific; the documented fields used by the UI are isolated here. */
export interface PreviewGrant {
  url: string;
  expires_at: string;
  media_type: string;
}

export interface ServiceStatus {
  status: 'ok' | 'degraded';
  service: 'gateway';
  version: string;
  schema_version: string;
  time: string;
  replay_window_seconds: number;
  replay_capacity: number;
  feature_flags: Record<string, boolean>;
}

export interface CreateRunResponse {
  run_id: string;
  events_url?: string;
}

export interface StreamConnection {
  state: 'connecting' | 'open' | 'reconnecting' | 'closed';
  attempt: number;
  last_seq: number;
  message?: string;
}

/**
 * IDE 终端会话面 —— **契约假设**（backend 的 terminal HTTP face 尚未接线，本文件只钉住
 * UI 与 client/mock 共同遵守的路径与 DTO；冻结 contracts/ 里没有这一面，未做任何后端改动）：
 *
 *   POST   /internal/v1/terminal/sessions                  body {workspace_id, shell?}
 *                                                          → TerminalSession
 *   POST   /internal/v1/terminal/sessions/{id}/write       body {data:string}
 *                                                          → 2xx（body 忽略）
 *   GET    /internal/v1/terminal/sessions/{id}/read?cursor=<n>
 *                                                          → TerminalReadResult
 *   DELETE /internal/v1/terminal/sessions/{id}             → 204
 *
 * read 语义（互斥二选一，面板依赖它区分「快照替换」与「增量追加」）：
 *   - 不带 cursor = 返回当前输出尾部**快照**（完整窗口内的文本）；
 *   - 带 cursor=N  = 只返回 N 之后的新增输出，供面板追加。
 * 属主没接线/路由不存在时一律 404，面板据此显示「终端 API 未接线」，
 * **不回退成本地伪造输出**（mock 模式走进程内契约 fake，输出显式带 [mock] 前缀）。
 *
 * 字段诚实约定：缺省字段用 '' / null 表达「属主未声明」，面板显示「未声明」而不是
 * 替属主补 bash、补状态或补退出码。
 */
export interface TerminalSession {
  session_id: string;
  workspace_id: string;
  /** '' = 属主未声明 shell（面板显示「shell 未声明」）。 */
  shell: string;
  /** 词表外的值原样保留，面板如实显示（不猜成 running）。 */
  state: string;
  created_at: string | null;
}

export interface TerminalReadResult {
  session_id: string;
  /** 本次读取的输出；'' 是「暂无新输出」的真实回答，不补提示行。 */
  output: string;
  /** 下次读取携带的游标；null = 属主未声明（下轮不带 cursor，读尾部快照）。 */
  next_cursor: number | null;
  /** 词表外状态原样保留；'' = 属主未声明。 */
  state: string;
  /** null = 属主未声明进程是否已退出。 */
  exited: boolean | null;
  exit_code: number | null;
}
