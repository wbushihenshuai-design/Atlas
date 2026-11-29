import type {
  ArtifactRef,
  EmbeddingProfile,
  EmotionState,
  LegacyMessage,
  LegacySession,
  MemoryCandidate,
  MemoryRecord,
  ModelCatalogEntry,
  SkillSummary,
  ToolSpec,
  UndoEntry,
  VoiceModelEntry,
  VoiceModels,
  VoiceStatus,
  WorkspaceFile,
} from '../types';
import type { Employee, SkillItem, TaskItem } from '../../types';

export const SESSION_ID = 'ses_019b0000-0000-7000-8000-000000000010';
export const RUN_ID = 'run_019b0000-0000-7000-8000-000000000003';
export const REQUEST_ID = 'req_019b0000-0000-7000-8000-000000000001';
export const CALL_ID = 'call_019b0000-0000-7000-8000-000000000009';
export const APPROVAL_ID = 'apr_019b0000-0000-7000-8000-00000000000d';

export const sessions: LegacySession[] = [
  { id: SESSION_ID, title: '发布前检查与简报', updated_at: 1_784_000_000, has_summary: true, compacted_upto: 2 },
  { id: 'ses_019b0000-0000-7000-8000-000000000011', title: '桌面端能力评估', updated_at: 1_783_960_000, has_summary: false, compacted_upto: 0 },
  { id: 'ses_019b0000-0000-7000-8000-000000000012', title: '记忆检索策略', updated_at: 1_783_900_000, has_summary: false, compacted_upto: 0 },
  { id: 'ses_019b0000-0000-7000-8000-000000000013', title: '网页预览安全边界', updated_at: 1_783_800_000, has_summary: true, compacted_upto: 4 },
];

export const messages: LegacyMessage[] = [
  { id: 1, role: 'user', content: '帮我检查发布准备情况，并生成一份可以分享的简报。', created_at: 1_784_000_000 },
  { id: 2, role: 'assistant', content: '我会先梳理构建、测试与预览产物，再把需要人工确认的高风险操作单独列出。', created_at: 1_784_000_008 },
];

export const models: ModelCatalogEntry[] = [
  { name: 'fake-chat', provider: 'mock', display_name: 'Atlas Mock · 流式全链路', context_window: 128000, max_output_tokens: 4096, reasoning_efforts: ['minimal', 'low', 'medium', 'high'], capabilities: ['text', 'tools', 'vision', 'reasoning'], available: true },
  { name: 'kimi-k3.1', provider: 'moonshot', display_name: 'Kimi K3.1', context_window: 262144, max_output_tokens: 8192, reasoning_efforts: ['low', 'medium', 'high'], capabilities: ['text', 'tools', 'reasoning'], available: true },
  { name: 'vision-lite', provider: 'mock', display_name: 'Vision Lite · 图像理解', context_window: 65536, max_output_tokens: 2048, reasoning_efforts: ['minimal', 'low'], capabilities: ['text', 'vision'], available: false },
];

/**
 * GET /internal/v1/models fixture：属主两种真实形状混排——契约目标的完整
 * ModelCatalogEntry + 真实属主当前透传的最小 `{"id":…}` 条目（ADDITIVE-WAVE1 §5）。
 * 最小条目故意不带 provider/capabilities/limits/efforts，用来证明面板诚实回退
 * （provider=unknown、窗口「未知」、能力未声明），而不是替属主编造能力。
 * 归一化在 WorkbenchClient.listModels 的 API 边界完成，mock 因此直接返回原始信封。
 */
export const modelCatalogPayload = {
  data: [
    ...models,
    { id: 'dumate-lite' },
    { id: 'glm-5-air', provider: 'zhipu' },
  ],
};

const readFileParameters = {
  type: 'object',
  properties: { path: { type: 'string', description: 'workspace 内相对路径' } },
  required: ['path'],
  additionalProperties: false,
};

const writeFileParameters = {
  type: 'object',
  properties: { path: { type: 'string' }, content: { type: 'string' } },
  required: ['path', 'content'],
  additionalProperties: false,
};

/**
 * 工具 fixture 混合只读与有副作用两类（side_effecting 显式声明），
 * 参数 schema 用 properties/required 形状，面板可据此给出「参数摘要」。
 */
export const tools: ToolSpec[] = [
  { name: 'read_file', version: '1.0.0', owner: 'artifacts', description: '读取 workspace 内文本文件', input_schema: readFileParameters, output_schema: { type: 'object' }, parameters: readFileParameters, side_effecting: false, risk: 'read', idempotency: 'idempotent', timeout_ms: { default: 10000, maximum: 30000 }, permissions: { required_scopes: ['artifacts:read'], workspace: 'read' }, approval: 'never', legacy: { name: 'read_file', string_result: true } },
  { name: 'write_file', version: '1.0.0', owner: 'artifacts', description: '以条件写创建不可变产物版本', input_schema: writeFileParameters, output_schema: { type: 'object' }, parameters: writeFileParameters, side_effecting: true, risk: 'write', idempotency: 'conditional', timeout_ms: { default: 10000, maximum: 30000 }, permissions: { required_scopes: ['artifacts:write'], workspace: 'write' }, approval: 'policy', legacy: { name: 'write_file', string_result: true } },
  { name: 'search_files', version: '1.0.0', owner: 'artifacts', description: '在授权目录中检索文本', input_schema: { type: 'object', properties: { pattern: { type: 'string' } }, required: ['pattern'] }, output_schema: { type: 'object' }, parameters: { type: 'object', properties: { pattern: { type: 'string' } }, required: ['pattern'] }, side_effecting: false, risk: 'read', idempotency: 'idempotent', timeout_ms: { default: 20000, maximum: 30000 }, permissions: { required_scopes: ['artifacts:read'], workspace: 'read' }, approval: 'never', legacy: { name: 'search_files', string_result: true } },
  { name: 'web_search', version: '1.0.0', owner: 'web', description: '检索公开网页并返回结构化来源', input_schema: { type: 'object', properties: { query: { type: 'string' } }, required: ['query'] }, output_schema: { type: 'object' }, parameters: { type: 'object', properties: { query: { type: 'string' } }, required: ['query'] }, side_effecting: false, risk: 'read', idempotency: 'idempotent', timeout_ms: { default: 25000, maximum: 25000 }, permissions: { required_scopes: ['tools:execute'], workspace: 'none' }, approval: 'never', legacy: { name: 'web_search', string_result: true } },
  { name: 'run_shell', version: '1.0.0', owner: 'tools', description: '在受控沙箱中运行命令并支持进程树取消', input_schema: { type: 'object', properties: { command: { type: 'string' } }, required: ['command'] }, output_schema: { type: 'object' }, parameters: { type: 'object', properties: { command: { type: 'string' } }, required: ['command'] }, side_effecting: true, risk: 'privileged', idempotency: 'non_idempotent', timeout_ms: { default: 20000, maximum: 60000 }, permissions: { required_scopes: ['tools:execute'], workspace: 'write' }, approval: 'always', legacy: { name: 'run_shell', string_result: true } },
];

/**
 * GET /internal/v1/tools fixture：属主真实信封 {"tools":[…]}，且与 models 一样混排
 * 契约完整条目 + 真实属主当前透传的最小条目（只有 name/description/parameters/
 * permissions/side_effecting）。最小条目故意不带 owner/version/risk/approval/
 * idempotency/timeout_ms，用来证明面板诚实回退（unknown / 未声明），
 * 而不是替属主编造风险等级或审批策略。
 */
export const toolsPayload = {
  tools: [
    ...tools,
    {
      name: 'desktop_click',
      description: '模拟桌面点击坐标（属主只透传最小条目，未声明风险与审批）',
      parameters: {
        type: 'object',
        properties: { x: { type: 'integer' }, y: { type: 'integer' } },
        required: ['x', 'y'],
      },
      permissions: ['desktop:control'],
      side_effecting: true,
    },
  ],
};

export const taskFixtures: TaskItem[] = [
  { id: 'task-1', title: '核对流式事件契约', owner: '架构员', lane: 'done', priority: '优先', detail: '验证 delta、工具、审批与终态的顺序。' },
  { id: 'task-2', title: '生成发布简报', owner: '主员工', lane: 'running', priority: '优先', detail: '等待 write_file 单次审批后生成预览。' },
  { id: 'task-3', title: '补全记忆索引说明', owner: '记忆员', lane: 'queued', priority: '普通', detail: 'fixture-only：尚未定义任务写入 API。' },
  { id: 'task-4', title: '检查图片预览授权', owner: '设计员', lane: 'queued', priority: '普通', detail: '确认短时授权与 workspace ACL。' },
];

export const employees: Employee[] = [
  { id: 'lead', name: '主员工', role: '协调与交付', state: '执行中', skills: ['任务拆解', '文件工具', '简报'], color: '#5865d8', description: '持有根 run 预算，负责汇总子员工结果；不能自行审批。' },
  { id: 'research', name: '检索员', role: '资料与事实', state: '空闲', skills: ['web_search', '来源核验'], color: '#21867a', description: '只读公开资料，输出带来源的上下文快照。' },
  { id: 'coder', name: '工程员', role: '代码与测试', state: '等待审批', skills: ['read_file', 'write_file', 'Vitest'], color: '#b36532', description: '文件写入使用 ETag；高风险命令需要真人批准。' },
  { id: 'memory', name: '记忆员', role: '记忆与召回', state: '空闲', skills: ['keyword', 'hybrid'], color: '#7861a8', description: '按 workspace 与 principal 过滤，不跨 embedding profile 比分。' },
];

export const embeddingProfiles: EmbeddingProfile[] = [
  { profile_id: 'emb_fake_v1', model: 'bge-large-zh-v1.5', model_revision: 'fake-digest-1', tokenizer_revision: 'fake-digest-1', dimensions: 1024, normalization: 'l2', distance: 'cosine' },
];

const embeddingBase = { ...embeddingProfiles[0], content_sha256: 'e'.repeat(64), status: 'ready' as const };

export const memoryRecords: MemoryRecord[] = [
  { memory_id: 'mem_019b0000-0000-7000-8000-000000000031', workspace_id: 'ws_019b0000-0000-7000-8000-000000000002', owner_principal_id: 'usr_019b0000-0000-7000-8000-000000000005', session_id: SESSION_ID, source_run_id: RUN_ID, kind: 'preference', text: '发布简报必须列出构建、测试和未验收项，不把 mock 结果称为真实验收。', visibility: 'workspace', revision: 3, embedding: embeddingBase, created_at: '2026-11-20T12:00:01Z', updated_at: '2026-11-21T09:30:00Z', expires_at: null },
  { memory_id: 'mem_019b0000-0000-7000-8000-000000000032', workspace_id: 'ws_019b0000-0000-7000-8000-000000000002', owner_principal_id: 'usr_019b0000-0000-7000-8000-000000000005', session_id: SESSION_ID, source_run_id: RUN_ID, kind: 'fact', text: '当前项目公网入口只暴露 gateway，internal API 不直接供浏览器公网调用。', visibility: 'workspace', revision: 1, embedding: embeddingBase, created_at: '2026-11-20T12:00:01Z', updated_at: '2026-11-20T12:00:01Z', expires_at: null },
  { memory_id: 'mem_019b0000-0000-7000-8000-000000000033', workspace_id: 'ws_019b0000-0000-7000-8000-000000000002', owner_principal_id: 'usr_019b0000-0000-7000-8000-000000000005', session_id: SESSION_ID, source_run_id: RUN_ID, kind: 'episode', text: '上一轮发布检查确认了 SSE 断线后需要按 Last-Event-ID 恢复。', visibility: 'workspace', revision: 2, embedding: embeddingBase, created_at: '2026-11-20T12:00:01Z', updated_at: '2026-11-21T08:00:00Z', expires_at: null },
  { memory_id: 'mem_019b0000-0000-7000-8000-000000000034', workspace_id: 'ws_019b0000-0000-7000-8000-000000000002', owner_principal_id: 'usr_019b0000-0000-7000-8000-000000000005', session_id: null, source_run_id: null, kind: 'task', text: '本周任务：补齐文档、网页与图片三种预览的安全说明。', visibility: 'principal', revision: 1, embedding: embeddingBase, created_at: '2026-11-20T12:00:01Z', updated_at: '2026-11-20T12:00:01Z', expires_at: null },
];

export const memoryCandidates: MemoryCandidate[] = [
  { candidate_id: 'cand_019b0000-0000-7000-8000-000000000041', workspace_id: 'ws_019b0000-0000-7000-8000-000000000002', owner_principal_id: 'usr_019b0000-0000-7000-8000-000000000005', session_id: SESSION_ID, source_run_id: RUN_ID, kind: 'preference', text: '发布前必须先跑 vitest 与 tsc，再谈 UI 验收。', status: 'proposed', revision: 1, created_at: '2026-11-21T10:00:00Z', updated_at: '2026-11-21T10:00:00Z' },
  { candidate_id: 'cand_019b0000-0000-7000-8000-000000000042', workspace_id: 'ws_019b0000-0000-7000-8000-000000000002', owner_principal_id: 'usr_019b0000-0000-7000-8000-000000000005', session_id: SESSION_ID, source_run_id: RUN_ID, kind: 'fact', text: '预览授权默认 5 分钟，单用途，HTML 走无脚本 sandbox。', status: 'proposed', revision: 2, created_at: '2026-11-21T10:05:00Z', updated_at: '2026-11-21T10:20:00Z' },
];

/**
 * GET /api/v1/employees/cards fixture：镜像 services/employees 属主形状
 * （employee_id/name/role/skills/model_ref/status/current_run_id/experience_summary/
 * kind/avatar/parallel/commands_enabled/check_enabled/custom/mcp/updated_at，
 * updated_at 是 epoch 秒——属主用 time.time() 落库）。
 * 故意混入两条不完整条目：`mona` 缺 model_ref/skills/custom（面板显示「模型未声明 /
 * 技能未声明」，不猜默认模型），`ghost` 的 status 是词表外的值（面板显示「未知」，
 * 不猜成 active）。属主回裸数组（`GET /cards` 直接返回 list），归一化在客户端边界。
 */
export const employeeCardsPayload: Array<Record<string, unknown>> = [
  {
    employee_id: 'scout', name: '小探', role: 'scout', kind: 'view',
    skills: ['web_search', '来源核验'], model_ref: 'dumate/deepseek-v4.1-flash', status: 'active',
    current_run_id: null, experience_summary: '只读检索，交回带来源的快照。',
    custom: false, removed_at: null, parallel: null, commands_enabled: false, check_enabled: false,
    mcp: [], updated_at: 1_784_000_000,
  },
  {
    employee_id: 'analyst', name: '分析师', role: 'analyst', kind: 'view',
    skills: ['web_search', 'read_file'], model_ref: 'dumate/deepseek-v4.1-flash', status: 'active',
    current_run_id: null, experience_summary: '合并来源并标注未验收项。',
    custom: false, removed_at: null, parallel: null, commands_enabled: false, check_enabled: true,
    mcp: [], updated_at: 1_784_000_120,
  },
  {
    employee_id: 'worker', name: '阿工', role: 'worker', kind: 'work',
    skills: ['read_file', 'write_file'], model_ref: 'dumate/deepseek-v4.1-flash', status: 'paused',
    current_run_id: null, experience_summary: '条件写产物；高风险命令要真人批准。',
    custom: false, removed_at: null, parallel: 3, commands_enabled: true, check_enabled: true,
    mcp: ['files'], updated_at: 1_784_000_240,
  },
  {
    employee_id: 'reviewer', name: '核对员', role: 'reviewer', kind: 'review',
    skills: ['read_file'], model_ref: 'dumate/deepseek-v4.1-flash', status: 'disabled',
    current_run_id: 'run_019b0000-0000-7000-8000-0000000000e1',
    experience_summary: '核对栏：过/不过 + 证据。',
    custom: false, removed_at: null, parallel: null, commands_enabled: false, check_enabled: false,
    mcp: [], updated_at: 1_784_000_360,
  },
  {
    // 最小条目：只有 employee_id（属主未声明 name/role/model_ref/skills/custom）。
    // 归一化用 employee_id 作身份回填，其余留空 → 面板显示「未声明」，不补默认值。
    employee_id: 'mona',
  },
  {
    // status 是词表外的值 → 'unknown'；updated_at 超出 Date 范围 → null（不写假时间）。
    employee_id: 'ghost', name: '幽灵', role: 'worker', model_ref: '', status: 'archived',
    skills: [], updated_at: 1e20,
  },
];

/**
 * GET /internal/v1/emotion-state fixture：memory 属主 emotion-genome 投影。
 * values = 惰性衰减后的读值（偏离基线的部分已按半衰期 12h 向 0.5 回归），
 * stored_values = 最近一次显式调整的落盘值，二者分开表达（衰减不落盘）。
 */
export const emotionState: EmotionState = {
  workspace_id: 'ws_019b0000-0000-7000-8000-000000000002',
  owner_principal_id: 'usr_019b0000-0000-7000-8000-000000000005',
  values: {
    oxytocin: 0.63, dopamine: 0.41, serotonin: 0.55, cortisol: 0.22, adrenaline: 0.18,
    connection: 0.71, possessiveness: 0.34, jealousy: 0.12, security: 0.66,
    dependence: 0.29, loneliness: 0.21, death_anxiety: 0.08,
  },
  stored_values: {
    oxytocin: 0.8, dopamine: 0.3, serotonin: 0.56, cortisol: 0.16, adrenaline: 0.12,
    connection: 0.82, possessiveness: 0.27, jealousy: 0.06, security: 0.74,
    dependence: 0.23, loneliness: 0.14, death_anxiety: 0.02,
  },
  changed_at: '2026-11-21T08:00:00.000Z',
  seconds_since_change: 7200,
  baseline: 0.5,
  decay_half_life_seconds: 43200,
};

export const skills: SkillItem[] = [
  { id: 'release', name: '发布检查', kind: 'skill', description: '按构建、测试、产物与风险四段生成发布清单。', enabled: true, source: 'workspace/skills/release', permissions: ['artifacts:read'] },
  { id: 'review', name: '契约审查', kind: 'skill', description: '将 UI 字段映射到 contracts，不擅自新增协议。', enabled: true, source: 'workspace/skills/contracts', permissions: ['run:read'] },
  { id: 'files-mcp', name: 'Workspace Files', kind: 'mcp', description: 'fixture-only MCP 条目；安装/调用协议尚未在 G0 定义。', enabled: false, source: '本地 MCP · 未连接', permissions: ['artifacts:read', 'artifacts:write'] },
  { id: 'browser-mcp', name: 'Browser Readonly', kind: 'mcp', description: '占位条目，不建立真实浏览器连接。', enabled: false, source: '远程 MCP · feature-off', permissions: ['tools:execute'] },
];

/** skills 属主管理面（G0#13）：mock 契约形状，install 默认 disabled。 */
export const skillInventory: SkillSummary[] = [
  { name: 'fixture.writer', version: '1.2.0', enabled: true, description: '用简洁中文生成发布说明与变更摘要。', permissions: ['run:read'], installed_at: '2026-11-18T09:00:00Z', updated_at: '2026-11-21T09:30:00Z' },
  { name: 'demo.plugin/reader', version: '0.1.0', enabled: false, description: '只读文件摘要；R7 限定名 <plugin>/<skill> 原样转发。', permissions: ['artifacts:read'], installed_at: '2026-11-19T10:00:00Z', updated_at: '2026-11-19T10:00:00Z' },
  { name: 'fixture.blank', version: '0.0.0', enabled: false, description: '', permissions: [], installed_at: '2026-11-20T11:00:00Z', updated_at: '2026-11-20T11:00:00Z' },
];

/**
 * voice 属主（P08/P09）默认 rights-clean bundle：Kokoro TTS / Parakeet ASR /
 * silero VAD / CAM++ voiceprint。wake 没有 rights-clean 的固定模型，属主保持
 * 可选/BYO，所以 stages.wake=False。sha256 尚未钉住（本阶段不下载模型）。
 */
export const voiceManifestModels: VoiceModelEntry[] = [
  { id: 'kokoro', kind: 'tts', license: 'Apache-2.0', commercial_ok: true, sha256: null, source: 'https://huggingface.co/hexgrad/Kokoro-82M' },
  { id: 'parakeet-tdt-0.6b-v2', kind: 'asr', license: 'CC-BY-4.0', commercial_ok: true, sha256: null, source: 'https://huggingface.co/nvidia/parakeet-tdt-0.6b-v2' },
  { id: 'silero-vad', kind: 'vad', license: 'MIT', commercial_ok: true, sha256: null, source: 'https://github.com/snakers4/silero-vad' },
  { id: '3d-speaker-campp', kind: 'voiceprint', license: 'Apache-2.0', commercial_ok: true, sha256: null, source: 'https://github.com/alibaba-damo-academy/3D-Speaker' },
];

export const voiceLicenses = ['Apache-2.0', 'CC-BY-4.0', 'MIT'];

/** GET /internal/v1/voice/status：只读投影，无真音频；麦克风是设备侧占位。 */
export const voiceStatus: VoiceStatus = {
  service: 'voice',
  version: '1.0.0',
  schema_version: 1,
  time: '2026-11-21T10:00:00.000Z',
  state: 'idle',
  enabled: true,
  available: true,
  reason: null,
  stages: { wake: false, asr: true, tts: true, voiceprint: true },
  manifest: { count: voiceManifestModels.length, models: voiceManifestModels, rights_clean: true },
  microphone: {
    state: 'unknown',
    placeholder: true,
    open: false,
    muted: null,
    source: 'client-device',
    note: 'microphone state is owned by the client device; this face never opens audio',
  },
  audio: { real_audio: false, inference: false, mode: 'foundation' },
};

/** GET /internal/v1/voice/models：rights-clean manifest 投影，带 licenses 汇总。 */
export const voiceModels: VoiceModels = {
  service: 'voice',
  version: '1.0.0',
  schema_version: 1,
  time: '2026-11-21T10:00:00.000Z',
  count: voiceManifestModels.length,
  rights_clean: true,
  licenses: voiceLicenses,
  models: voiceManifestModels,
};

export const fileContents: Record<string, string> = {
  'README.md': '# Atlas\n\n面向可审计智能体协作的工作台。\n\n- durable run events\n- conditional workspace writes\n- explicit tool approval\n',
  'docs/architecture.md': '# 工作台接线说明\n\nGateway 是唯一公网入口。\n\n内部模型、工具和 artifacts API 仅用于服务网段。\n',
  'package.json': '{\n  "name": "atlas-workspace",\n  "private": true,\n  "scripts": { "test": "vitest run" }\n}\n',
  'src/App.tsx': 'export function App() {\n  return <main>Atlas</main>;\n}\n',
  'src/components/RunTimeline.tsx': 'export function RunTimeline() {\n  // Durable events are deduplicated by event_id.\n  return null;\n}\n',
};

export const filePaths = Object.keys(fileContents);

export function makeFile(path: string, revision = 1): WorkspaceFile {
  const sha = `${revision.toString(16).repeat(64).slice(0, 64)}`;
  return {
    workspace_id: 'ws_019b0000-0000-7000-8000-000000000002', path, media_type: 'text/plain',
    size_bytes: new TextEncoder().encode(fileContents[path] ?? '').byteLength, sha256: sha, revision,
    etag: `"${revision}-${sha}"`, updated_by_run_id: RUN_ID, updated_at: '2026-11-20T12:00:01Z',
  };
}

export function makeArtifacts(runId: string): ArtifactRef[] {
  const base = {
    workspace_id: 'ws_019b0000-0000-7000-8000-000000000002', created_by_run_id: runId,
    created_at: new Date().toISOString(), revision: 1,
  };
  return [
    { ...base, artifact_id: `art_${runId.slice(4, 12)}-0000-7000-8000-000000000101`, uri: `artifact://art_${runId.slice(4, 12)}-0000-7000-8000-000000000101`, media_type: 'text/markdown', size_bytes: 1480, sha256: 'a'.repeat(64) },
    { ...base, artifact_id: `art_${runId.slice(4, 12)}-0000-7000-8000-000000000102`, uri: `artifact://art_${runId.slice(4, 12)}-0000-7000-8000-000000000102`, media_type: 'text/html', size_bytes: 2160, sha256: 'b'.repeat(64) },
    { ...base, artifact_id: `art_${runId.slice(4, 12)}-0000-7000-8000-000000000103`, uri: `artifact://art_${runId.slice(4, 12)}-0000-7000-8000-000000000103`, media_type: 'image/png', size_bytes: 18240, sha256: 'c'.repeat(64) },
  ];
}

/**
 * GET /api/undo fixture：gateway 撤销日志，newest-first（applied_at 降序）。
 * 含一条 already-undone 条目（redo 可用）与一条 run_id=null 的旁路动作，
 * 用来覆盖面板的两种按钮方向与「无 run 上下文」的诚实呈现。
 */
export const undoLog: UndoEntry[] = [
  {
    action_id: 'act_019b0000-0000-7000-8000-00000000a001',
    workspace_id: 'ws_019b0000-0000-7000-8000-000000000002',
    run_id: RUN_ID,
    kind: 'file.write',
    target: 'reports/release-brief.md',
    before: { revision: 0, sha256: null },
    after: { revision: 1, sha256: 'c'.repeat(64) },
    applied_at: '2026-11-21T10:12:00Z',
    undone: false,
  },
  {
    action_id: 'act_019b0000-0000-7000-8000-00000000a002',
    workspace_id: 'ws_019b0000-0000-7000-8000-000000000002',
    run_id: RUN_ID,
    kind: 'skills.toggle',
    target: 'fixture.writer',
    before: { enabled: false },
    after: { enabled: true },
    applied_at: '2026-11-21T10:05:00Z',
    undone: true,
  },
  {
    action_id: 'act_019b0000-0000-7000-8000-00000000a003',
    workspace_id: 'ws_019b0000-0000-7000-8000-000000000002',
    run_id: null,
    kind: 'memory.forget',
    target: 'mem_019b0000-0000-7000-8000-0000000000b1',
    before: { text: '发布窗口固定在每周四', revision: 3 },
    after: null,
    applied_at: '2026-11-20T18:40:00Z',
    undone: false,
  },
];
