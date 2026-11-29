import { normalizeEmployeeCards, normalizeEmotionState, normalizeModelCatalog, normalizeModelConnection, normalizeTerminalRead, normalizeTerminalSession, normalizeTools, normalizeUndoEntries, unwrapList } from './normalize';
import { normalizeVoiceModels, normalizeVoiceStatus } from './normalize.voice';
import { parseSse } from './sse';
import { ApiError, toApiError } from './transport';
import type { ApiTransport } from './transport';
import type {
  ArtifactRef,
  CreateRunResponse,
  DocumentBrief,
  DocumentData,
  DocumentKind,
  EmbeddingProfile,
  EmployeeCard,
  EmotionState,
  GenerateDocumentResponse,
  LegacyMessage,
  LegacySession,
  MemoryCandidate,
  MemoryRecord,
  MemorySearchRequest,
  MemorySearchResponse,
  ModelCatalogEntry,
  ModelConnectionRequest,
  ModelConnectionResult,
  PreviewGrant,
  ReasoningEffort,
  RunEvent,
  RunResult,
  RunSpec,
  ServiceStatus,
  SkillDetail,
  SkillInventory,
  SkillSummary,
  StreamConnection,
  TerminalReadResult,
  TerminalSession,
  ToolSpec,
  UndoEntry,
  VoiceModels,
  VoiceStatus,
  WorkspaceFile,
} from './types';

export const WORKSPACE_ID = 'ws_019b0000-0000-7000-8000-000000000002';
export const PRINCIPAL = {
  principal_id: 'usr_019b0000-0000-7000-8000-000000000005',
  kind: 'user',
  scopes: [
    'run:write',
    'run:read',
    'tools:execute',
    'memory:read',
    'memory:write',
    'artifacts:read',
    'artifacts:write',
    'approval:write',
  ],
} as const;

const TERMINAL = new Set(['run.succeeded', 'run.failed', 'run.cancelled']);
const jsonHeaders = { 'Content-Type': 'application/json' };
const wait = (ms: number, signal: AbortSignal) =>
  new Promise<void>((resolve, reject) => {
    const timer = window.setTimeout(resolve, ms);
    signal.addEventListener('abort', () => {
      window.clearTimeout(timer);
      reject(new DOMException('Aborted', 'AbortError'));
    }, { once: true });
  });

function uuid(): string {
  return globalThis.crypto?.randomUUID?.() ?? '00000000-0000-7000-8000-000000000001';
}

// R7 限定名 `<plugin>/<skill>`：保留路径分隔符，只逐段编码，gateway 原样转发给 skills 属主。
const skillPath = (name: string) => name.split('/').map(encodeURIComponent).join('/');

export interface RunStreamHandlers {
  onEvent: (event: RunEvent) => void;
  onSnapshot: (snapshot: RunResult) => void;
  onConnection: (connection: StreamConnection) => void;
  onError: (error: Error) => void;
}

export class WorkbenchClient {
  readonly kind = 'v1' as const;

  constructor(
    public readonly transport: ApiTransport,
    private readonly retryBaseDelayMs = 100,
  ) {}

  async listSessions(): Promise<LegacySession[]> {
    // legacy 代理逐字透传 M1 裸数组；信封/非法形状在边界归一化，渲染层 .map 不接触非数组。
    return unwrapList<LegacySession>(await this.transport.request<unknown>('/api/sessions'), 'sessions');
  }

  async listMessages(sessionId: string): Promise<LegacyMessage[]> {
    return unwrapList<LegacyMessage>(
      await this.transport.request<unknown>(`/api/sessions/${encodeURIComponent(sessionId)}/messages`),
      'messages',
    );
  }

  getStatus() {
    return this.transport.request<ServiceStatus>('/api/v1/status');
  }

  async listModels(): Promise<ModelCatalogEntry[]> {
    // 真实 model 属主返回 {"data":[{"id":"…"}]} 信封（最小条目）；契约目标是裸目录数组。两者都兼容。
    return normalizeModelCatalog(await this.transport.request<unknown>('/internal/v1/models'));
  }

  /**
   * 开源单机 onboarding：`POST /internal/v1/model/test-connection`。
   * 请求体恰为 {base_url, api_key, model}，由调用方自带（BYO）端点与密钥；
   * 面板据此判断这条机器能不能「接入大脑」。
   *
   * 响应 {ok,chat_ok,tools_ok,model,latency_ms,error?} 在 API 边界归一化：
   * 缺失字段落 null（未声明），本方法不做任何本地伪造——没测到就是没测到，
   * 也不把 api_key 回写到结果或日志。
   */
  async testModelConnection(input: ModelConnectionRequest): Promise<ModelConnectionResult> {
    return normalizeModelConnection(await this.transport.request<unknown>('/internal/v1/model/test-connection', {
      method: 'POST',
      headers: jsonHeaders,
      body: JSON.stringify({ base_url: input.base_url, api_key: input.api_key, model: input.model }),
    }));
  }

  async listTools(): Promise<ToolSpec[]> {
    // 真实 tools 属主返回 {"tools":[ToolSpec…]} 信封（最小条目）；契约目标是裸数组。
    // 两种形状与逐字段缺失在边界归一化，渲染层不接触未定义形状（side_effecting 未声明 = null）。
    return normalizeTools(await this.transport.request<unknown>('/internal/v1/tools'));
  }

  /**
   * services/employees 卡片面（M2）：GET /api/v1/employees/cards。
   * gateway 目前**未代理** employees 前缀（services/gateway/v1.py 无该路由，
   * web/README.md「已知缺口 1」），所以真实 HTTP 模式会收到 404；面板据此
   * 单独降级成「卡片 API 未接线」，不把失败当成空 roster，也不伪造员工卡。
   * 属主形状在 API 边界归一化（裸数组 / {cards:[…]} 都兼容）。
   */
  async listEmployeeCards(): Promise<EmployeeCard[]> {
    return normalizeEmployeeCards(await this.transport.request<unknown>('/api/v1/employees/cards'));
  }

  async searchMemories(request: MemorySearchRequest): Promise<MemorySearchResponse> {
    const response = await this.transport.request<MemorySearchResponse>('/internal/v1/memories:search', {
      method: 'POST',
      headers: jsonHeaders,
      body: JSON.stringify(request),
    });
    return { ...response, hits: Array.isArray(response.hits) ? response.hits : [] };
  }

  getMemory(memoryId: string) {
    return this.transport.request<MemoryRecord>(`/internal/v1/memories/${encodeURIComponent(memoryId)}`);
  }

  /** contracts/memory.md: DELETE 覆盖记录、FTS 与所有向量版本；If-Match 携带 revision。 */
  forgetMemory(memoryId: string, revision?: number) {
    return this.transport.request<void>(`/internal/v1/memories/${encodeURIComponent(memoryId)}`, {
      method: 'DELETE',
      ...(revision === undefined ? {} : { headers: { 'If-Match': `"${revision}"` } }),
    });
  }

  async listEmbeddingProfiles(workspaceId = WORKSPACE_ID): Promise<{ profiles: EmbeddingProfile[] }> {
    return { profiles: unwrapList<EmbeddingProfile>(
      await this.transport.request<unknown>(`/internal/v1/embedding-profiles?workspace_id=${encodeURIComponent(workspaceId)}`),
      'profiles',
    ) };
  }

  async listMemoryCandidates(workspaceId = WORKSPACE_ID): Promise<{ candidates: MemoryCandidate[] }> {
    return { candidates: unwrapList<MemoryCandidate>(
      await this.transport.request<unknown>(`/internal/v1/memory-candidates?workspace_id=${encodeURIComponent(workspaceId)}`),
      'candidates',
    ) };
  }

  /**
   * memory 属主 emotion-genome 只读投影：GET /internal/v1/emotion-state（ADDITIVE-WAVE1）。
   * 与 candidates 一样属 memory 扩展面：gateway 尚未代理时单独降级（面板显示
   * 「情绪状态不可用」），绝不回退成本地编造的激素数值。所有维度在边界归一化。
   */
  async emotionState(workspaceId = WORKSPACE_ID): Promise<EmotionState> {
    return normalizeEmotionState(
      await this.transport.request<unknown>(`/internal/v1/emotion-state?workspace_id=${encodeURIComponent(workspaceId)}`),
    );
  }

  correctCandidate(candidateId: string, text: string, revision: number) {
    return this.transport.request<MemoryCandidate>(`/internal/v1/memory-candidates/${encodeURIComponent(candidateId)}`, {
      method: 'PATCH',
      headers: { ...jsonHeaders, 'If-Match': `"${revision}"` },
      body: JSON.stringify({ text }),
    });
  }

  approveCandidate(candidateId: string, revision: number, visibility: MemoryRecord['visibility'] = 'principal') {
    return this.transport.request<MemoryRecord>(`/internal/v1/memory-candidates/${encodeURIComponent(candidateId)}:approve`, {
      method: 'POST',
      headers: { ...jsonHeaders, 'If-Match': `"${revision}"` },
      body: JSON.stringify({ visibility }),
    });
  }

  rejectCandidate(candidateId: string, revision: number) {
    return this.transport.request<void>(`/internal/v1/memory-candidates/${encodeURIComponent(candidateId)}:reject`, {
      method: 'POST',
      headers: { 'If-Match': `"${revision}"` },
    });
  }

  forgetCandidate(candidateId: string) {
    return this.transport.request<void>(`/internal/v1/memory-candidates/${encodeURIComponent(candidateId)}`, {
      method: 'DELETE',
    });
  }

  createRun(input: {
    sessionId: string;
    message: string;
    model: string;
    reasoning: ReasoningEffort;
    parentRunId?: string;
  }) {
    const requestId = `req_${uuid()}`;
    const runId = `run_${uuid()}`;
    const idempotencyKey = `web.${uuid()}`;
    const spec: RunSpec = {
      spec_version: '1.0',
      request_id: requestId,
      workspace_id: WORKSPACE_ID,
      principal: { ...PRINCIPAL, scopes: [...PRINCIPAL.scopes] },
      run_id: runId,
      parent_run_id: input.parentRunId ?? null,
      session_id: input.sessionId,
      messages: [{ role: 'user', content: input.message }],
      model: { name: input.model, reasoning_effort: input.reasoning, temperature: 0.2 },
      tool_policy: {
        allowed_tools: ['read_file', 'write_file', 'edit_file', 'list_dir', 'search_files'],
        approval_policy: 'default',
      },
      budget: {
        deadline_at: new Date(Date.now() + 10 * 60_000).toISOString(),
        max_elapsed_ms: 600_000,
        max_steps: 8,
        max_tool_calls: 12,
        max_input_tokens: 64_000,
        max_output_tokens: 4_096,
      },
      idempotency_key: idempotencyKey,
      feature_flags: {
        'reasoning.raw_internal': false, 'voice.realtime': false, 'desktop.control': false,
        // Standalone continuity: we send only the new user turn; the run owner
        // rebuilds prior context from the session store (survives restarts) and
        // may inject recalled long-term memory. Both are opt-in owner capabilities.
        'context.session_history': true, 'context.memory_recall': true,
      },
      client: { name: 'atlas-web', version: '0.1.0', channel: 'browser' },
    };
    const path = input.parentRunId
      ? `/api/v1/runs/${encodeURIComponent(input.parentRunId)}/children`
      : '/api/v1/runs';
    return this.transport.request<CreateRunResponse>(path, {
      method: 'POST',
      headers: { ...jsonHeaders, 'Idempotency-Key': idempotencyKey, 'X-Request-ID': requestId },
      body: JSON.stringify(spec),
    });
  }

  getRun(runId: string) {
    return this.transport.request<RunResult>(`/api/v1/runs/${encodeURIComponent(runId)}`);
  }

  cancelRun(runId: string, reason = '用户从工作台停止') {
    return this.transport.request<void>(`/api/v1/runs/${encodeURIComponent(runId)}/cancel`, {
      method: 'POST',
      headers: jsonHeaders,
      body: JSON.stringify({ reason, deadline_at: new Date(Date.now() + 5_000).toISOString() }),
    });
  }

  recoverRun(runId: string, lastSeq: number) {
    return this.transport.request<void>(`/api/v1/runs/${encodeURIComponent(runId)}/recover`, {
      method: 'POST',
      headers: { ...jsonHeaders, 'If-Match': `"${lastSeq}"` },
      body: '{}',
    });
  }

  approve(approvalId: string) {
    return this.transport.request<void>(`/api/v1/tool-approvals/${encodeURIComponent(approvalId)}:approve`, {
      method: 'POST', headers: jsonHeaders, body: '{}',
    });
  }

  deny(approvalId: string) {
    return this.transport.request<void>(`/api/v1/tool-approvals/${encodeURIComponent(approvalId)}:deny`, {
      method: 'POST', headers: jsonHeaders, body: '{}',
    });
  }

  previewArtifact(artifact: ArtifactRef) {
    return this.transport.request<PreviewGrant>(`/api/v1/artifacts/${encodeURIComponent(artifact.artifact_id)}/preview`, {
      method: 'POST', headers: jsonHeaders, body: '{}',
    });
  }

  getWorkspaceFile(path: string) {
    return this.transport.request<WorkspaceFile>(
      `/internal/v1/workspaces/${WORKSPACE_ID}/files/${path.split('/').map(encodeURIComponent).join('/')}`,
    );
  }

  readWorkspaceFile(path: string) {
    return this.transport.requestText(
      `/internal/v1/workspaces/${WORKSPACE_ID}/files/${path.split('/').map(encodeURIComponent).join('/')}?content=true`,
    );
  }

  saveWorkspaceFile(path: string, content: string, etag: string) {
    return this.transport.request<WorkspaceFile>(
      `/internal/v1/workspaces/${WORKSPACE_ID}/files/${path.split('/').map(encodeURIComponent).join('/')}`,
      {
        method: 'PUT',
        // artifacts requires X-Run-ID for writes; a direct IDE edit uses a
        // write-audit run id (the gateway forwards it to the artifacts owner).
        headers: {
          'Content-Type': 'text/plain; charset=utf-8',
          'If-Match': etag,
          'X-Run-ID': `run_${uuid()}`,
        },
        body: content,
      },
    );
  }

  /**
   * IDE 终端会话面（**契约假设**，backend terminal HTTP face 尚未接线；DTO 与路径见
   * types.ts TerminalSession 注释和 web/README.md「终端（契约假设）」）：
   *   POST /internal/v1/terminal/sessions · POST {id}/write · GET {id}/read · DELETE {id}
   * 真实 gateway 未代理该前缀时这里收到 404（ApiError），面板据此显示「终端 API 未接线」；
   * 本方法不做任何本地伪造输出，也不把失败吞成空 session。
   */
  async terminalCreate(shell?: string): Promise<TerminalSession> {
    const session = normalizeTerminalSession(await this.transport.request<unknown>('/internal/v1/terminal/sessions', {
      method: 'POST',
      headers: {
        ...jsonHeaders,
        'X-Workspace-ID': WORKSPACE_ID,
        'X-Request-ID': `req_${uuid()}`,
      },
      body: JSON.stringify({ workspace_id: WORKSPACE_ID, ...(shell ? { shell } : {}) }),
    }));
    // 没有 session_id 就无法拼 write/read/close 路径；报契约不符，不编造 id。
    if (!session.session_id) throw new Error('终端 API 未返回 session_id（契约不符或路由未接线）');
    return session;
  }

  terminalWrite(sessionId: string, data: string) {
    return this.transport.request<unknown>(`/internal/v1/terminal/sessions/${encodeURIComponent(sessionId)}/write`, {
      method: 'POST',
      headers: jsonHeaders,
      body: JSON.stringify({ data }),
    });
  }

  /** cursor=null 读尾部快照；cursor=N 只读 N 之后的新增输出（契约语义见 types.ts）。 */
  async terminalRead(sessionId: string, cursor: number | null = null): Promise<TerminalReadResult> {
    const suffix = cursor === null ? '' : `?cursor=${encodeURIComponent(String(cursor))}`;
    return normalizeTerminalRead(await this.transport.request<unknown>(
      `/internal/v1/terminal/sessions/${encodeURIComponent(sessionId)}/read${suffix}`,
    ));
  }

  terminalClose(sessionId: string) {
    return this.transport.request<void>(`/internal/v1/terminal/sessions/${encodeURIComponent(sessionId)}`, {
      method: 'DELETE',
    });
  }

  /** services/documents（P15）：生成不可变 Office/PDF 产物，返回 ArtifactRef 与预览描述符。 */
  generateDocument(kind: DocumentKind, brief: DocumentBrief, data: DocumentData, path?: string) {
    return this.transport.request<GenerateDocumentResponse>('/internal/v1/documents/generate', {
      method: 'POST',
      // documents 属主与 artifacts 一样要求写入上下文头；面板直接生成没有
      // 会话 run，使用 write-audit run id（gateway 转发给 documents 属主）。
      headers: {
        ...jsonHeaders,
        'X-Workspace-ID': WORKSPACE_ID,
        'X-Run-ID': `run_${uuid()}`,
        'X-Request-ID': `req_${uuid()}`,
      },
      body: JSON.stringify({ kind, brief, data, ...(path === undefined ? {} : { path }) }),
    });
  }

  /**
   * skills 属主管理面（G0#13）：GET /api/v1/skills（list）。
   * 属主返回 {"skills":[…],"installed":n,"enabled":n}；计数缺失时按数组诚实回填。
   */
  async listSkills(): Promise<SkillInventory> {
    const payload = await this.transport.request<unknown>('/api/v1/skills');
    const skills = unwrapList<SkillSummary>(payload, 'skills');
    const counts = (payload && typeof payload === 'object' ? payload : {}) as Partial<SkillInventory>;
    return {
      skills,
      installed: typeof counts.installed === 'number' ? counts.installed : skills.length,
      enabled: typeof counts.enabled === 'number' ? counts.enabled : skills.filter((skill) => skill.enabled).length,
    };
  }

  getSkill(name: string) {
    return this.transport.request<SkillDetail>(`/api/v1/skills/${skillPath(name)}`);
  }

  /** 管理原语 set_enabled：body 恰为 {"enabled":bool}，属主负责审计。 */
  toggleSkill(name: string, enabled: boolean) {
    return this.transport.request<SkillDetail>(`/api/v1/skills/${skillPath(name)}/toggle`, {
      method: 'POST',
      headers: jsonHeaders,
      body: JSON.stringify({ enabled }),
    });
  }

  /** 首次启用确认（G0#13）：approver 必须是 usr_ 用户 principal，service/channel 不能自审。 */
  confirmSkill(name: string, approver: string) {
    return this.transport.request<SkillDetail>(`/api/v1/skills/${skillPath(name)}/confirm`, {
      method: 'POST',
      headers: jsonHeaders,
      body: JSON.stringify({ approver }),
    });
  }

  /**
   * gateway 撤销日志（GET /api/undo）：返回 newest-first 的已应用动作清单。
   * 属主只回 before/after 快照与 undone 标记；形状在边界归一化，异形条目丢弃。
   */
  async listUndo(): Promise<UndoEntry[]> {
    return normalizeUndoEntries(await this.transport.request<unknown>('/api/undo'));
  }

  /**
   * 撤销一条已应用动作：gateway 把 target 恢复成记录里的 before 快照。
   * 目标在 applied_at 之后被改过时属主以冲突拒绝（不静默覆盖），调用方必须重读现状。
   * 响应体形状未约定：面板以 listUndo 为唯一真源，不复用响应猜新状态。
   */
  undoAction(actionId: string) {
    return this.transport.request<void>(`/api/undo/${encodeURIComponent(actionId)}/undo`, {
      method: 'POST',
      headers: jsonHeaders,
      body: '{}',
    });
  }

  /** 重做一条已撤销动作：把同一动作重新应用到 after 快照（同样受冲突保护）。 */
  redoAction(actionId: string) {
    return this.transport.request<void>(`/api/undo/${encodeURIComponent(actionId)}/redo`, {
      method: 'POST',
      headers: jsonHeaders,
      body: '{}',
    });
  }

  /**
   * services/voice（P08/P09）只读投影：pipeline 状态 + 阶段/清单可用性。
   * 属主路由在 /internal/v1 面要求 gateway 注入的调用方上下文（gateway 的外部
   * 别名是 /api/v1/voice/status，由父部署装配）。本方法只读，不打开设备、
   * 不触发推理；异形 payload 在边界归一化，渲染层不接触未定义形状。
   */
  async voiceStatus(): Promise<VoiceStatus> {
    return normalizeVoiceStatus(await this.transport.request<unknown>('/internal/v1/voice/status'));
  }

  /** rights-clean manifest 投影（GET /internal/v1/voice/models）：只含 id/kind/license/commercial_ok/来源 URL。 */
  async voiceModels(): Promise<VoiceModels> {
    return normalizeVoiceModels(await this.transport.request<unknown>('/internal/v1/voice/models'));
  }

  async streamRunEvents(runId: string, handlers: RunStreamHandlers, signal: AbortSignal, initialSeq = 0): Promise<void> {
    let lastSeq = initialSeq;
    let lastEventId: string | undefined;
    let retries = 0;
    let terminal = false;
    const seen = new Set<string>();

    while (!signal.aborted && !terminal) {
      const headers = new Headers();
      if (lastEventId) headers.set('Last-Event-ID', lastEventId);
      const suffix = lastSeq > 0 ? `?after_seq=${lastSeq}` : '';
      handlers.onConnection({ state: retries ? 'reconnecting' : 'connecting', attempt: retries + 1, last_seq: lastSeq });
      try {
        const response = await this.transport.stream(`/api/v1/runs/${encodeURIComponent(runId)}/events${suffix}`, {
          headers,
          signal,
        });
        if (response.status === 410) {
          const snapshot = await this.getRun(runId);
          lastSeq = snapshot.last_seq;
          lastEventId = undefined;
          handlers.onSnapshot(snapshot);
          if (TERMINAL.has(`run.${snapshot.state}`)) {
            terminal = true;
            break;
          }
          retries += 1;
          if (retries > 3) throw new Error('事件重放窗口已过期，且快照恢复重试次数已用尽');
          continue;
        }
        if (!response.ok) throw await toApiError(response);
        handlers.onConnection({ state: 'open', attempt: retries + 1, last_seq: lastSeq });
        let backpressure = false;
        for await (const record of parseSse(response, signal)) {
          const event = JSON.parse(record.data) as RunEvent;
          if (event.schema_version !== 1) {
            throw new ApiError(400, {
              code: 'SCHEMA_VERSION_UNSUPPORTED',
              message: `不支持的事件 schema_version: ${String(event.schema_version)}`,
              retryable: false,
              request_id: event.request_id,
              run_id: runId,
            });
          }
          if (event.run_id !== runId) throw new Error('收到不属于当前 run 的事件');
          if (record.id && record.id !== event.event_id) throw new Error('SSE id 与事件信封 event_id 不一致');
          if (event.persistence === 'durable') {
            if (seen.has(event.event_id) || event.seq <= lastSeq) continue;
            seen.add(event.event_id);
            lastSeq = event.seq;
            lastEventId = event.event_id;
          }
          handlers.onEvent(event);
          if (TERMINAL.has(event.type)) {
            terminal = true;
            break;
          }
          // contracts/events.md: 背压后服务端关闭连接，客户端按 Last-Event-ID 立即重连。
          if (event.type === 'stream.backpressure') {
            backpressure = true;
            break;
          }
        }
        if (terminal) break;
        if (backpressure) {
          retries += 1;
          if (retries > 3) {
            handlers.onError(new Error('stream.backpressure 重连次数已用尽'));
            break;
          }
          handlers.onConnection({
            state: 'reconnecting', attempt: retries + 1, last_seq: lastSeq,
            message: '背压：按 Last-Event-ID 重连',
          });
          continue;
        }
        if (!terminal) throw new Error('事件流在终态前断开');
      } catch (error) {
        if (signal.aborted) break;
        if (error instanceof ApiError && !error.contract.retryable) {
          handlers.onError(error);
          break;
        }
        retries += 1;
        if (retries > 3) {
          handlers.onError(error instanceof Error ? error : new Error('事件流连接失败'));
          break;
        }
        const jitter = Math.floor(Math.random() * (this.retryBaseDelayMs + 1));
        const delay = error instanceof ApiError && error.retryAfterMs !== undefined
          ? error.retryAfterMs
          : this.retryBaseDelayMs * 2 ** (retries - 1) + jitter;
        handlers.onConnection({
          state: 'reconnecting', attempt: retries + 1, last_seq: lastSeq,
          message: `${Math.round(delay)}ms 后重连`,
        });
        await wait(delay, signal);
      }
    }
    handlers.onConnection({ state: 'closed', attempt: retries + 1, last_seq: lastSeq });
  }
}
