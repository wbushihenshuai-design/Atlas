import type {
  EmotionState,
  EmployeeCard,
  ModelCatalogEntry,
  ModelConnectionResult,
  ReasoningEffort,
  TerminalReadResult,
  TerminalSession,
  ToolSpec,
  UndoEntry,
} from './types';

/**
 * 列表信封解包：裸数组直通；{<envelopeKey>:[…]} 取信封值；非法形状回退空数组。
 * 真实 gateway 属主形状不统一（models={data:[…]}、tools={tools:[…]}、sessions=裸数组），
 * UI 在 API 边界统一归一化，渲染层 .map 永不接触非数组（真实浏览器白屏回归）。
 */
export function unwrapList<T>(payload: unknown, envelopeKey: string): T[] {
  if (Array.isArray(payload)) return payload as T[];
  if (payload && typeof payload === 'object') {
    const value = (payload as Record<string, unknown>)[envelopeKey];
    if (Array.isArray(value)) return value as T[];
  }
  return [];
}

const EFFORTS: ReasoningEffort[] = ['minimal', 'low', 'medium', 'high'];
const CAPABILITIES = ['text', 'tools', 'vision', 'reasoning'] as const;

/**
 * 模型目录归一化：兼容契约目标形状（裸 ModelCatalogEntry[]）与真实 model 属主信封
 * {"data":[{"id":"…"}]}（最小条目）。未知字段诚实留空（capabilities/efforts=[]、窗口=0，
 * 面板显示「未知」），不伪造能力；available 缺省 true（目录已列出的模型视为可选）。
 */
export function normalizeModelCatalog(payload: unknown): ModelCatalogEntry[] {
  return unwrapList<Record<string, unknown>>(payload, 'data')
    .map((entry): ModelCatalogEntry | null => {
      const name = typeof entry.name === 'string' ? entry.name : typeof entry.id === 'string' ? entry.id : '';
      if (!name) return null;
      return {
        name,
        provider: typeof entry.provider === 'string' ? entry.provider : 'unknown',
        display_name: typeof entry.display_name === 'string' ? entry.display_name : name,
        context_window: typeof entry.context_window === 'number' ? entry.context_window : 0,
        max_output_tokens: typeof entry.max_output_tokens === 'number' ? entry.max_output_tokens : 0,
        reasoning_efforts: Array.isArray(entry.reasoning_efforts)
          ? entry.reasoning_efforts.filter((effort): effort is ReasoningEffort => EFFORTS.includes(effort as ReasoningEffort))
          : [],
        capabilities: Array.isArray(entry.capabilities)
          ? entry.capabilities.filter((capability): capability is typeof CAPABILITIES[number] => CAPABILITIES.includes(capability as typeof CAPABILITIES[number]))
          : [],
        available: typeof entry.available === 'boolean' ? entry.available : true,
      };
    })
    .filter((entry): entry is ModelCatalogEntry => entry !== null);
}

/**
 * POST /internal/v1/model/test-connection 归一化：只投影属主真实声明的字段。
 * 缺失的 ok/chat_ok/tools_ok 落 null（「未声明」），不是 false 也不是 true；
 * 缺失的 latency_ms 落 null，缺 model 落 ''。非对象 payload（属主未接线却回了
 * HTML/字符串）→ 全字段未声明，面板据此提示「契约不符」，而不是渲染一张假成功表。
 */
export function normalizeModelConnection(payload: unknown): ModelConnectionResult {
  const record = asRecord(payload);
  if (!record) {
    return { ok: null, chat_ok: null, tools_ok: null, model: '', latency_ms: null, error: null };
  }
  return {
    ok: typeof record.ok === 'boolean' ? record.ok : null,
    chat_ok: typeof record.chat_ok === 'boolean' ? record.chat_ok : null,
    tools_ok: typeof record.tools_ok === 'boolean' ? record.tools_ok : null,
    model: typeof record.model === 'string' ? record.model : '',
    latency_ms: typeof record.latency_ms === 'number' && Number.isFinite(record.latency_ms) ? record.latency_ms : null,
    error: typeof record.error === 'string' && record.error ? record.error : null,
  };
}

const TOOL_OWNERS = ['tools', 'artifacts', 'memory', 'web', 'browser', 'desktop'] as const;
const TOOL_RISKS = ['read', 'write', 'destructive', 'privileged'] as const;
const TOOL_IDEMPOTENCIES = ['idempotent', 'conditional', 'non_idempotent'] as const;
const TOOL_WORKSPACES = ['none', 'read', 'write'] as const;
const TOOL_APPROVALS = ['never', 'policy', 'always'] as const;

function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

function oneOf<T extends string>(value: unknown, allowed: readonly T[]): T | null {
  return typeof value === 'string' && (allowed as readonly string[]).includes(value) ? value as T : null;
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];
}

/**
 * permissions 有两种真实形状：契约对象 {required_scopes,workspace} 与属主透传的 scope 数组。
 * 数组形状下 workspace 不可知，归一化为 'unknown'（面板显示「未声明」），不拿 none/read 猜。
 */
function normalizeToolPermissions(value: unknown): ToolSpec['permissions'] {
  if (Array.isArray(value)) return { required_scopes: stringList(value), workspace: 'unknown' };
  const object = asRecord(value);
  if (!object) return { required_scopes: [], workspace: 'unknown' };
  return {
    required_scopes: stringList(object.required_scopes),
    workspace: oneOf(object.workspace, TOOL_WORKSPACES) ?? 'unknown',
  };
}

/**
 * GET /internal/v1/tools 归一化：兼容裸数组、{tools:[…]} 信封、契约完整 ToolSpec 与
 * 真实属主当前透传的最小条目（name/description/parameters/permissions/side_effecting）。
 * 缺失字段诚实归一化为 'unknown' 哨兵 / null / 0，绝不按 risk 猜 side_effecting，
 * 也不补一份看起来完整的策略表。缺 name 的条目丢弃（渲染 key 依赖它，不伪造 id）。
 */
export function normalizeTools(payload: unknown): ToolSpec[] {
  return unwrapList<Record<string, unknown>>(payload, 'tools')
    .map((entry): ToolSpec | null => {
      if (!entry || typeof entry !== 'object') return null;
      const name = typeof entry.name === 'string' ? entry.name : typeof entry.id === 'string' ? entry.id : '';
      if (!name) return null;
      // parameters 是属主字段，input_schema 是契约字段；同一份 JSON Schema，任一存在即取用。
      const parameters = asRecord(entry.parameters) ?? asRecord(entry.input_schema);
      const timeout = asRecord(entry.timeout_ms);
      const legacy = asRecord(entry.legacy);
      return {
        name,
        version: typeof entry.version === 'string' ? entry.version : '',
        owner: oneOf(entry.owner, TOOL_OWNERS) ?? 'unknown',
        description: typeof entry.description === 'string' ? entry.description : '',
        input_schema: parameters ?? {},
        output_schema: asRecord(entry.output_schema) ?? {},
        parameters: parameters ?? null,
        side_effecting: typeof entry.side_effecting === 'boolean' ? entry.side_effecting : null,
        risk: oneOf(entry.risk, TOOL_RISKS) ?? 'unknown',
        idempotency: oneOf(entry.idempotency, TOOL_IDEMPOTENCIES) ?? 'unknown',
        timeout_ms: {
          default: typeof timeout?.default === 'number' ? timeout.default : 0,
          maximum: typeof timeout?.maximum === 'number' ? timeout.maximum : 0,
        },
        permissions: normalizeToolPermissions(entry.permissions),
        approval: oneOf(entry.approval, TOOL_APPROVALS) ?? 'unknown',
        legacy: legacy && typeof legacy.name === 'string'
          ? { name: legacy.name, string_result: true }
          : null,
      };
    })
    .filter((tool): tool is ToolSpec => tool !== null);
}

const EMPLOYEE_CARD_STATUSES = ['active', 'paused', 'disabled'] as const;

/**
 * GET /api/v1/employees/cards 归一化：兼容属主裸数组与 {cards:[…]} 信封。
 * 缺 employee_id 的条目丢弃（渲染 key 与派单目标都依赖它，绝不伪造 id）；
 * 缺 name 时用 employee_id 作为身份回填（属主自己的标识，不是编造的名字）；
 * role/model_ref 缺失留空串、status 缺失落 'unknown'、custom 缺失落 null，
 * 面板据此显示「未声明/未知」，不按 kind 猜状态或补默认模型。
 */
export function normalizeEmployeeCards(payload: unknown): EmployeeCard[] {
  return unwrapList<Record<string, unknown>>(payload, 'cards')
    .map((entry): EmployeeCard | null => {
      if (!entry || typeof entry !== 'object') return null;
      const employeeId = typeof entry.employee_id === 'string' ? entry.employee_id : '';
      if (!employeeId) return null;
      const name = typeof entry.name === 'string' && entry.name.trim() ? entry.name : employeeId;
      return {
        employee_id: employeeId,
        name,
        role: typeof entry.role === 'string' ? entry.role : '',
        model_ref: typeof entry.model_ref === 'string' ? entry.model_ref : '',
        status: oneOf(entry.status, EMPLOYEE_CARD_STATUSES) ?? 'unknown',
        skills: stringList(entry.skills),
        kind: typeof entry.kind === 'string' ? entry.kind : 'unknown',
        current_run_id: typeof entry.current_run_id === 'string' ? entry.current_run_id : null,
        experience_summary: typeof entry.experience_summary === 'string' ? entry.experience_summary : '',
        custom: typeof entry.custom === 'boolean' ? entry.custom : null,
        updated_at: normalizeEpochOrIso(entry.updated_at),
      };
    })
    .filter((card): card is EmployeeCard => card !== null);
}

/** 属主用 epoch 秒（time.time()）落库；契约面有时直接给 ISO。两种都接受，其余 = null。 */
function normalizeEpochOrIso(value: unknown): string | null {
  if (typeof value === 'string') return value || null;
  if (typeof value !== 'number' || !Number.isFinite(value)) return null;
  const date = new Date(value * 1000);
  // 超出 Date 范围的 epoch 不换算（换算失败即「未声明」，不写一个假时间）。
  return Number.isNaN(date.getTime()) ? null : date.toISOString();
}

/**
 * GET /internal/v1/emotion-state 归一化：values/stored_values 只保留 0..1 的有限数值维度，
 * 越界或非数值维度丢弃（不夹取、不补基线，面板显示维度数量）。baseline/半衰期/
 * seconds_since_change 缺失时为 null；changed_at 只在属主给了字符串时保留。
 * 非对象 payload（属主未接线却回了 HTML/字符串）→ 全字段空，面板显示「未返回维度」。
 */
export function normalizeEmotionState(payload: unknown): EmotionState {
  const record = asRecord(payload);
  if (!record) {
    return {
      workspace_id: '', owner_principal_id: '', values: {}, stored_values: null,
      changed_at: null, seconds_since_change: null, baseline: null, decay_half_life_seconds: null,
    };
  }
  return {
    workspace_id: typeof record.workspace_id === 'string' ? record.workspace_id : '',
    owner_principal_id: typeof record.owner_principal_id === 'string' ? record.owner_principal_id : '',
    values: emotionValues(record.values),
    stored_values: record.stored_values === null || record.stored_values === undefined
      ? null
      : emotionValues(record.stored_values),
    changed_at: typeof record.changed_at === 'string' ? record.changed_at : null,
    seconds_since_change: typeof record.seconds_since_change === 'number' && Number.isFinite(record.seconds_since_change)
      ? record.seconds_since_change
      : null,
    baseline: typeof record.baseline === 'number' && Number.isFinite(record.baseline) ? record.baseline : null,
    decay_half_life_seconds: typeof record.decay_half_life_seconds === 'number' && Number.isFinite(record.decay_half_life_seconds)
      ? record.decay_half_life_seconds
      : null,
  };
}

function emotionValues(value: unknown): Record<string, number> {
  const record = asRecord(value);
  if (!record) return {};
  const values: Record<string, number> = {};
  for (const [key, raw] of Object.entries(record)) {
    // 属主契约：每个维度都在 [0,1]；越界说明上游坏了，丢弃而不是夹取成看似合法的值。
    if (typeof raw === 'number' && Number.isFinite(raw) && raw >= 0 && raw <= 1) values[key] = raw;
  }
  return values;
}

/**
 * POST /internal/v1/terminal/sessions 归一化（终端面是**契约假设**，见 types.ts TerminalSession）。
 * missing session_id 用 '' 表达（客户端据此报「契约不符」，不伪造一个 id 去拼后续路径）；
 * 缺 shell/state 落 ''，面板显示「未声明」；created_at 只接受字符串。
 */
export function normalizeTerminalSession(payload: unknown): TerminalSession {
  const record = asRecord(payload);
  if (!record) {
    return { session_id: '', workspace_id: '', shell: '', state: '', created_at: null };
  }
  return {
    session_id: typeof record.session_id === 'string' ? record.session_id : '',
    workspace_id: typeof record.workspace_id === 'string' ? record.workspace_id : '',
    shell: typeof record.shell === 'string' ? record.shell : '',
    state: typeof record.state === 'string' ? record.state : '',
    created_at: typeof record.created_at === 'string' ? record.created_at : null,
  };
}

/**
 * GET /internal/v1/terminal/sessions/{id}/read 归一化：
 * output 只接受字符串（非字符串视为属主未给出输出，落 '' —— 面板不把 JSON 对象
 * 渲染成终端文本）；next_cursor 必须是有限数字，否则 null（下轮不带 cursor）。
 * exited 缺省 = null（未声明），不按 exit_code 推断进程已退出。
 */
export function normalizeTerminalRead(payload: unknown): TerminalReadResult {
  const record = asRecord(payload);
  if (!record) {
    return { session_id: '', output: '', next_cursor: null, state: '', exited: null, exit_code: null };
  }
  return {
    session_id: typeof record.session_id === 'string' ? record.session_id : '',
    output: typeof record.output === 'string' ? record.output : '',
    next_cursor: typeof record.next_cursor === 'number' && Number.isFinite(record.next_cursor)
      ? record.next_cursor
      : null,
    state: typeof record.state === 'string' ? record.state : '',
    exited: typeof record.exited === 'boolean' ? record.exited : null,
    exit_code: typeof record.exit_code === 'number' && Number.isFinite(record.exit_code) ? record.exit_code : null,
  };
}

/**
 * GET /api/undo 归一化：裸数组与 {entries:[…]} 信封都兼容（真实 gateway 属主形状不统一）。
 * 缺 action_id 的条目丢弃——渲染层 key 与 undo/redo 请求路径都依赖它，绝不伪造 id。
 * undone 缺省/非布尔归一化为 null（属主未声明），面板据此 fail-closed 关闭按钮，
 * 而不是把「未声明」当成 false 去发一次可能重复应用的撤销。
 */
export function normalizeUndoEntries(payload: unknown): UndoEntry[] {
  return unwrapList<Record<string, unknown>>(payload, 'entries')
    .map((entry): UndoEntry | null => {
      if (!entry || typeof entry !== 'object') return null;
      const actionId = typeof entry.action_id === 'string' ? entry.action_id : '';
      if (!actionId) return null;
      return {
        action_id: actionId,
        workspace_id: typeof entry.workspace_id === 'string' ? entry.workspace_id : '',
        run_id: typeof entry.run_id === 'string' ? entry.run_id : null,
        kind: typeof entry.kind === 'string' ? entry.kind : '',
        target: typeof entry.target === 'string' ? entry.target : '',
        before: entry.before ?? null,
        after: entry.after ?? null,
        applied_at: typeof entry.applied_at === 'string' ? entry.applied_at : '',
        undone: typeof entry.undone === 'boolean' ? entry.undone : null,
      };
    })
    .filter((entry): entry is UndoEntry => entry !== null);
}