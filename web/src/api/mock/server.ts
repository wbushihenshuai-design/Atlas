import { WorkbenchClient } from '../client';
import { ApiError } from '../transport';
import type { ApiTransport } from '../transport';
import type {
  ArtifactRef,
  ContractError,
  DocumentKind,
  DocumentPreviewDescriptor,
  GenerateDocumentResponse,
  LegacyMessage,
  MemoryCandidate,
  MemoryRecord,
  MemorySearchRequest,
  OutputDeltaPayload,
  PreviewGrant,
  RunEvent,
  RunEventType,
  RunResult,
  RunSpec,
  SkillDetail,
  SkillSummary,
  TerminalPayload,
  ToolResultPayload,
  UndoEntry,
  WorkspaceFile,
} from '../types';
import {
  APPROVAL_ID,
  CALL_ID,
  REQUEST_ID,
  SESSION_ID,
  embeddingProfiles,
  employeeCardsPayload,
  emotionState,
  fileContents,
  makeArtifacts,
  makeFile,
  memoryCandidates,
  memoryRecords,
  messages,
  modelCatalogPayload,
  sessions,
  skillInventory,
  toolsPayload,
  undoLog,
  voiceModels,
  voiceStatus,
} from './fixtures';

const WORKSPACE_ID = 'ws_019b0000-0000-7000-8000-000000000002';
const PRINCIPAL_ID = 'usr_019b0000-0000-7000-8000-000000000005';
// G0#13：confirm 只接受 usr_ 用户 principal（与 skills 属主同一条正则）。
const USER_PRINCIPAL = /^usr_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const terminalTypes = new Set<RunEventType>(['run.succeeded', 'run.failed', 'run.cancelled']);
const documentMediaTypes: Record<DocumentKind, string> = {
  docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  pptx: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
  xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  pdf: 'application/pdf',
};

interface MockRun {
  index: number;
  spec: RunSpec;
  events: RunEvent[];
  result: RunResult;
  droppedOnce: boolean;
  backpressureOnce: boolean;
  decision: 'pending' | 'approved' | 'denied';
  replayFloor: number;
}

/**
 * 终端契约假会话：buffer 是服务端输出流（属主视角），cursor 就是 buffer 的字节/字符偏移。
 * 这里**从不 spawn 进程**；写入只会回显一条 `$ <input>` 加一行 `[mock] …` 说明，
 * 绝不输出像真实 shell 的结果（面板同时在 UI 上标注「不执行 shell」）。
 */
interface MockTerminal {
  session_id: string;
  workspace_id: string;
  shell: string;
  state: string;
  created_at: string;
  buffer: string;
  exited: boolean;
  exit_code: number | null;
}

export interface MockEventRequest {
  lastEventId: string | null;
  afterSeq: string | null;
}

function contractError(runId: string | null, code: string, message: string, retryable = false): ContractError {
  return { code, message, retryable, request_id: REQUEST_ID, run_id: runId };
}

function encodeEvent(event: RunEvent): Uint8Array {
  const id = event.persistence === 'durable' ? `id: ${event.event_id}\n` : '';
  return new TextEncoder().encode(`${id}event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`);
}

/** list 只回 summary 字段；status/commit 属于 detail/toggle/confirm。 */
function skillSummary(skill: SkillDetail): SkillSummary {
  const { name, version, enabled, description, permissions, installed_at, updated_at } = skill;
  return { name, version, enabled, description, permissions, installed_at, updated_at };
}

/**
 * In-process contract fake. It exposes only documented routes and emits actual SSE bytes.
 * Product areas without G0 routes (tasks, employees, skills) stay as local fixtures.
 */
export class MockTransport implements ApiTransport {
  readonly eventRequests: MockEventRequest[] = [];
  private readonly runs = new Map<string, MockRun>();
  private readonly artifacts = new Map<string, ArtifactRef>();
  private readonly files = new Map<string, { content: string; metadata: WorkspaceFile }>();
  private readonly memories = new Map<string, MemoryRecord>();
  private readonly candidates = new Map<string, MemoryCandidate>();
  private readonly documents = new Map<string, ArtifactRef>();
  private readonly skills = new Map<string, SkillDetail>();
  /** gateway 撤销日志的进程内副本：undo/redo 只翻 undone，不改 applied_at、不改顺序。 */
  private readonly undoEntries: UndoEntry[] = [];
  /** IDE 终端契约假会话（见 types.ts TerminalSession）：只做形状与游标，不执行 shell。 */
  private readonly terminals = new Map<string, MockTerminal>();
  private runCounter = 0;
  private memoryCounter = 0;
  private documentCounter = 0;
  private terminalCounter = 0;

  constructor(private readonly tickMs = 24) {
    for (const [path, content] of Object.entries(fileContents)) {
      this.files.set(path, { content, metadata: makeFile(path) });
    }
    for (const record of memoryRecords) this.memories.set(record.memory_id, { ...record });
    for (const candidate of memoryCandidates) this.candidates.set(candidate.candidate_id, { ...candidate });
    for (const skill of skillInventory) {
      this.skills.set(skill.name, { ...skill, status: 'installed', commit: '9'.repeat(40) });
    }
    for (const entry of undoLog) this.undoEntries.push({ ...entry });
  }

  private error(status: number, runId: string | null, code: string, message: string, retryable = false): ApiError {
    return new ApiError(status, contractError(runId, code, message, retryable));
  }

  private parseBody<T>(init?: RequestInit): T {
    return JSON.parse(String(init?.body ?? '{}')) as T;
  }

  async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const method = (init.method ?? 'GET').toUpperCase();
    const [pathname, query = ''] = path.split('?');

    if (method === 'GET' && pathname === '/api/sessions') return sessions as T;
    const messageMatch = pathname.match(/^\/api\/sessions\/([^/]+)\/messages$/);
    if (method === 'GET' && messageMatch) {
      if (decodeURIComponent(messageMatch[1]) !== SESSION_ID) return [] as T;
      return messages as LegacyMessage[] as T;
    }
    if (method === 'GET' && pathname === '/api/v1/status') {
      return {
        status: 'ok', service: 'gateway', version: '0.1.0-mock', schema_version: '1',
        time: new Date().toISOString(), replay_window_seconds: 3600, replay_capacity: 10000,
        feature_flags: { 'reasoning.raw_internal': false, 'voice.realtime': false, 'desktop.control': false },
      } as T;
    }
    // 模型目录：属主真实形状（完整条目 + 最小 {id} 条目混排的信封）；归一化在客户端边界。
    if (method === 'GET' && pathname === '/internal/v1/models') return modelCatalogPayload as T;
    // 开源单机 onboarding：POST /internal/v1/model/test-connection。
    // 契约 {base_url,api_key,model} → {ok,chat_ok,tools_ok,model,latency_ms,error?}。
    // 这里只做形状与确定性场景，从不真的出网、不记录/回显 api_key：
    //   base_url 含 `no-tools`   → 可聊天，工具调用不支持（tools_ok=false）
    //   base_url 含 `unreachable`→ 连接失败（ok=false + error 原文）
    //   其余                     → 全部通过（ok/chat_ok/tools_ok=true）
    if (method === 'POST' && pathname === '/internal/v1/model/test-connection') {
      const body = this.parseBody<{ base_url?: unknown; api_key?: unknown; model?: unknown }>(init);
      const baseUrl = typeof body.base_url === 'string' ? body.base_url.trim() : '';
      const apiKey = typeof body.api_key === 'string' ? body.api_key.trim() : '';
      const model = typeof body.model === 'string' ? body.model.trim() : '';
      if (!baseUrl || !apiKey || !model) {
        throw this.error(400, null, 'VALIDATION_FAILED', 'base_url, api_key and model are required');
      }
      const startedAt = Date.now();
      const lowercaseBase = baseUrl.toLowerCase();
      if (lowercaseBase.includes('unreachable')) {
        return {
          ok: false, chat_ok: false, tools_ok: false, model,
          latency_ms: Math.max(1, Date.now() - startedAt),
          error: `connect failed: ${baseUrl} is unreachable（mock 场景）`,
        } as T;
      }
      const toolsOk = !lowercaseBase.includes('no-tools');
      return {
        ok: true, chat_ok: true, tools_ok: toolsOk, model,
        latency_ms: Math.max(1, Date.now() - startedAt),
      } as T;
    }
    // tools 属主真实形状（{"tools":[…]} 信封）：完整条目与最小条目混排；归一化在客户端边界。
    if (method === 'GET' && pathname === '/internal/v1/tools') return toolsPayload as T;
    // voice 属主（P08/P09）只读投影：状态与 rights-clean manifest，均不含宿主路径。
    if (method === 'GET' && pathname === '/internal/v1/voice/status') return voiceStatus as T;
    if (method === 'GET' && pathname === '/internal/v1/voice/models') return voiceModels as T;
    // skills 管理面（G0#13）：list 只回 summary；toggle/confirm 严格校验 body 形状。
    if (method === 'GET' && pathname === '/api/v1/skills') {
      const list = [...this.skills.values()];
      return {
        skills: list.map(skillSummary),
        installed: list.length,
        enabled: list.filter((skill) => skill.enabled).length,
      } as T;
    }
    const skillActionMatch = pathname.match(/^\/api\/v1\/skills\/(.+)\/(toggle|confirm)$/);
    if (method === 'POST' && skillActionMatch) {
      const name = decodeURIComponent(skillActionMatch[1]);
      const skill = this.skills.get(name);
      if (!skill) throw this.error(404, null, 'NOT_FOUND', 'skill is not installed');
      const body = this.parseBody<Record<string, unknown>>(init);
      const action = skillActionMatch[2];
      if (action === 'toggle') {
        const enabled = body.enabled;
        if (Object.keys(body).length !== 1 || typeof enabled !== 'boolean') {
          throw this.error(400, null, 'VALIDATION_FAILED', 'toggle body must be a JSON object with exactly the enabled field');
        }
        const updated: SkillDetail = { ...skill, enabled, updated_at: new Date().toISOString() };
        this.skills.set(name, updated);
        return updated as T;
      }
      // G0#13：首次启用确认必须绑定 usr_ 用户 principal，svc_/chn_ 不能自审。
      const approver = body.approver;
      if (Object.keys(body).length !== 1 || typeof approver !== 'string' || !USER_PRINCIPAL.test(approver)) {
        throw this.error(400, null, 'VALIDATION_FAILED', 'approver must be a usr_ user principal');
      }
      const updated: SkillDetail = { ...skill, enabled: true, updated_at: new Date().toISOString() };
      this.skills.set(name, updated);
      return updated as T;
    }
    const skillDetailMatch = pathname.match(/^\/api\/v1\/skills\/(.+)$/);
    if (method === 'GET' && skillDetailMatch) {
      const skill = this.skills.get(decodeURIComponent(skillDetailMatch[1]));
      if (!skill) throw this.error(404, null, 'NOT_FOUND', 'skill is not installed');
      return skill as T;
    }
    // gateway 撤销日志：GET 回 newest-first 清单（applied_at 不变，排序不动）。
    if (method === 'GET' && pathname === '/api/undo') {
      return { entries: this.undoEntries.map((entry) => ({ ...entry })) } as T;
    }
    const undoMatch = pathname.match(/^\/api\/undo\/([^/]+)\/(undo|redo)$/);
    if (method === 'POST' && undoMatch) {
      const actionId = decodeURIComponent(undoMatch[1]);
      const entry = this.undoEntries.find((item) => item.action_id === actionId);
      if (!entry) throw this.error(404, null, 'NOT_FOUND', '撤销条目不存在或不可见');
      const undo = undoMatch[2] === 'undo';
      // 方向重复：不幂等伪造，按冲突拒绝（真实属主同语义）。
      if (undo && entry.undone === true) throw this.error(409, null, 'CONFLICT', '该动作已撤销，无需重复撤销');
      if (!undo && entry.undone === false) throw this.error(409, null, 'CONFLICT', '该动作未被撤销，没有可重做的动作');
      entry.undone = undo;
      return { ...entry } as T;
    }
    if (method === 'POST' && pathname === '/internal/v1/memories:search') {
      const body = this.parseBody<MemorySearchRequest>(init);
      const query = body.query.trim().toLowerCase();
      const hits = [...this.memories.values()]
        .filter((record) => !query || `${record.text}${record.kind}`.toLowerCase().includes(query) || query === '发布')
        .map((record) => ({ memory_id: record.memory_id, text: record.text, kind: record.kind, score: 0.9, revision: record.revision }));
      return { query: body.query, mode: body.mode, embedding_profile_id: body.mode === 'keyword' ? null : 'emb_fake_v1', hits: hits.slice(0, body.limit) } as T;
    }
    if (method === 'GET' && pathname === '/internal/v1/embedding-profiles') {
      return { profiles: embeddingProfiles } as T;
    }
    // services/employees 卡片面（M2）：属主回裸数组（GET /cards 直接返回 list）。
    // gateway 尚未代理该前缀；mock 按属主形状供数，供面板与其错误分支测试。
    if (method === 'GET' && pathname === '/api/v1/employees/cards') {
      return employeeCardsPayload as T;
    }
    // memory 属主 emotion-genome 只读投影（ADDITIVE-WAVE1 §memory）：GET /internal/v1/emotion-state。
    if (method === 'GET' && pathname === '/internal/v1/emotion-state') {
      return emotionState as T;
    }
    const memoryMatch = pathname.match(/^\/internal\/v1\/memories\/([^/]+)$/);
    if (memoryMatch) {
      const memoryId = decodeURIComponent(memoryMatch[1]);
      const record = this.memories.get(memoryId);
      if (!record) throw this.error(404, null, 'NOT_FOUND', '记忆不存在或不可见');
      if (method === 'GET') return record as T;
      if (method === 'DELETE') {
        const ifMatch = new Headers(init.headers).get('If-Match');
        if (ifMatch !== null && Number(ifMatch.replaceAll('"', '')) !== record.revision) {
          throw this.error(409, null, 'REVISION_CONFLICT', 'If-Match 与记忆 revision 不一致');
        }
        this.memories.delete(memoryId);
        return undefined as T;
      }
    }
    if (pathname === '/internal/v1/memory-candidates') {
      if (method === 'GET') return { candidates: [...this.candidates.values()] } as T;
      if (method === 'POST') {
        const body = this.parseBody<{ workspace_id: string; kind: MemoryCandidate['kind']; text: string; session_id?: string | null; source_run_id?: string | null }>(init);
        this.memoryCounter += 1;
        const now = new Date().toISOString();
        const candidate: MemoryCandidate = {
          candidate_id: `cand_019b0000-0000-7000-8000-${(0x50 + this.memoryCounter).toString(16).padStart(12, '0')}`,
          workspace_id: body.workspace_id, owner_principal_id: PRINCIPAL_ID,
          session_id: body.session_id ?? null, source_run_id: body.source_run_id ?? null,
          kind: body.kind, text: body.text, status: 'proposed', revision: 1, created_at: now, updated_at: now,
        };
        this.candidates.set(candidate.candidate_id, candidate);
        return candidate as T;
      }
    }
    const candidateMatch = pathname.match(/^\/internal\/v1\/memory-candidates\/([^/:]+)(?::(approve|reject))?$/);
    if (candidateMatch) {
      const candidateId = decodeURIComponent(candidateMatch[1]);
      const candidate = this.candidates.get(candidateId);
      if (!candidate) throw this.error(404, null, 'NOT_FOUND', '候选不存在或不可见');
      const action = candidateMatch[2];
      if (method === 'DELETE' && !action) {
        this.candidates.delete(candidateId);
        return undefined as T;
      }
      const ifMatch = new Headers(init.headers).get('If-Match');
      const expected = ifMatch === null ? NaN : Number(ifMatch.replaceAll('"', ''));
      if (expected !== candidate.revision) throw this.error(409, null, 'REVISION_CONFLICT', 'If-Match 与候选 revision 不一致');
      if (candidate.status !== 'proposed') throw this.error(409, null, 'CONFLICT', '候选已处理，不能重复操作');
      const now = new Date().toISOString();
      if (method === 'PATCH' && !action) {
        const body = this.parseBody<{ text: string }>(init);
        const updated = { ...candidate, text: body.text, revision: candidate.revision + 1, updated_at: now };
        this.candidates.set(candidateId, updated);
        return updated as T;
      }
      if (method === 'POST' && action === 'reject') {
        this.candidates.set(candidateId, { ...candidate, status: 'rejected', updated_at: now });
        return undefined as T;
      }
      if (method === 'POST' && action === 'approve') {
        const body = this.parseBody<{ visibility?: MemoryRecord['visibility'] }>(init);
        this.memoryCounter += 1;
        const record: MemoryRecord = {
          memory_id: `mem_019b0000-0000-7000-8000-${(0x60 + this.memoryCounter).toString(16).padStart(12, '0')}`,
          workspace_id: candidate.workspace_id, owner_principal_id: candidate.owner_principal_id,
          session_id: candidate.session_id, source_run_id: candidate.source_run_id,
          kind: candidate.kind, text: candidate.text, visibility: body.visibility ?? 'principal',
          revision: 1, embedding: { ...embeddingProfiles[0], content_sha256: 'e'.repeat(64), status: 'ready' },
          created_at: now, updated_at: now, expires_at: null,
        };
        this.memories.set(record.memory_id, record);
        this.candidates.set(candidateId, { ...candidate, status: 'promoted', updated_at: now });
        return record as T;
      }
    }
    if (method === 'POST' && pathname === '/api/v1/runs') {
      return { run_id: this.createRun(this.parseBody<RunSpec>(init)), events_url: undefined } as T;
    }
    const childMatch = pathname.match(/^\/api\/v1\/runs\/([^/]+)\/children$/);
    if (method === 'POST' && childMatch) {
      const parentId = decodeURIComponent(childMatch[1]);
      if (!this.runs.has(parentId)) throw this.error(404, parentId, 'NOT_FOUND', '父 run 不存在');
      return { run_id: this.createRun(this.parseBody<RunSpec>(init)) } as T;
    }
    const runMatch = pathname.match(/^\/api\/v1\/runs\/([^/]+)$/);
    if (method === 'GET' && runMatch) {
      const run = this.runs.get(decodeURIComponent(runMatch[1]));
      if (!run) throw this.error(404, null, 'NOT_FOUND', 'run 不存在或不可见');
      return run.result as T;
    }
    const cancelMatch = pathname.match(/^\/api\/v1\/runs\/([^/]+)\/cancel$/);
    if (method === 'POST' && cancelMatch) {
      const runId = decodeURIComponent(cancelMatch[1]);
      const run = this.requireRun(runId);
      if (['succeeded', 'failed', 'cancelled'].includes(run.result.state)) {
        throw this.error(409, runId, 'RUN_NOT_CANCELLABLE', 'run 已进入终态，不能取消');
      }
      const body = this.parseBody<{ reason: string; deadline_at: string }>(init);
      this.append(run, 'run.cancel_requested', { reason: body.reason, requested_by: PRINCIPAL_ID, deadline_at: body.deadline_at });
      this.append(run, 'run.cancelled', this.terminalPayload(run, 'cancelled', null));
      return undefined as T;
    }
    const recoverMatch = pathname.match(/^\/api\/v1\/runs\/([^/]+)\/recover$/);
    if (method === 'POST' && recoverMatch) {
      const runId = decodeURIComponent(recoverMatch[1]);
      const run = this.requireRun(runId);
      const expected = Number((new Headers(init.headers).get('If-Match') ?? '').replaceAll('"', ''));
      if (expected !== run.result.last_seq) throw this.error(409, runId, 'CONFLICT', 'If-Match 与 last_seq 不一致');
      throw this.error(409, runId, 'CONFLICT', 'mock 仅保留终态，不能从终态恢复');
    }
    const approvalMatch = pathname.match(/^\/api\/v1\/tool-approvals\/([^/]+):(approve|deny)$/);
    if (method === 'POST' && approvalMatch) {
      if (decodeURIComponent(approvalMatch[1]) !== APPROVAL_ID) throw this.error(404, null, 'NOT_FOUND', '审批不存在');
      const run = [...this.runs.values()].find((item) => item.result.state === 'waiting_approval');
      if (!run) throw this.error(409, null, 'CONFLICT', '没有等待中的审批');
      if (approvalMatch[2] === 'deny') {
        run.decision = 'denied';
        this.append(run, 'run.cancel_requested', { reason: '用户拒绝工具审批', requested_by: PRINCIPAL_ID, deadline_at: new Date(Date.now() + 5000).toISOString() });
        this.append(run, 'run.cancelled', this.terminalPayload(run, 'cancelled', null));
      } else {
        run.decision = 'approved';
        this.completeApprovedRun(run);
      }
      return undefined as T;
    }
    const previewMatch = pathname.match(/^\/api\/v1\/artifacts\/([^/]+)\/preview$/);
    if (method === 'POST' && previewMatch) {
      const artifact = this.artifacts.get(decodeURIComponent(previewMatch[1]));
      if (!artifact) throw this.error(404, null, 'NOT_FOUND', 'Artifact 不存在或不可见');
      const url = artifact.media_type === 'text/html'
        ? '/fixtures/web-preview.html'
        : artifact.media_type === 'image/png' ? '/fixtures/preview.png' : '/fixtures/report.md';
      return { url, expires_at: new Date(Date.now() + 300_000).toISOString(), media_type: artifact.media_type } as PreviewGrant as T;
    }
    if (method === 'POST' && pathname === '/internal/v1/documents/generate') {
      const contextHeaders = new Headers(init.headers);
      const workspaceId = contextHeaders.get('X-Workspace-ID');
      const runId = contextHeaders.get('X-Run-ID');
      if (!workspaceId || !runId) {
        throw this.error(400, null, 'VALIDATION_FAILED', 'X-Workspace-ID and X-Run-ID context headers are required');
      }
      const body = this.parseBody<{ kind: string; brief?: { title?: string; summary?: string }; path?: string }>(init);
      const mediaType = documentMediaTypes[body.kind as DocumentKind];
      if (!mediaType) throw this.error(400, null, 'VALIDATION_FAILED', 'kind must be one of docx, pdf, pptx, xlsx');
      const kind = body.kind as DocumentKind;
      const brief = body.brief ?? {};
      if (kind !== 'xlsx' && (!brief.title?.trim() || !brief.summary?.trim())) {
        throw this.error(400, null, 'BRIEF_INVALID', 'Brief title and summary are required');
      }
      this.documentCounter += 1;
      const documentPath = body.path || `documents/brief.${kind}`;
      const revision = (this.documents.get(documentPath)?.revision ?? 0) + 1;
      const artifactId = `art_019b0000-0000-7000-8000-${(0x300 + this.documentCounter).toString(16).padStart(12, '0')}`;
      const sizeBytes = { docx: 14800, pptx: 32600, xlsx: 8120, pdf: 21400 }[kind];
      const artifact: ArtifactRef = {
        artifact_id: artifactId, workspace_id: workspaceId, uri: `artifact://${artifactId}`,
        media_type: mediaType, size_bytes: sizeBytes,
        sha256: this.documentCounter.toString(16).repeat(64).slice(0, 64),
        revision, created_by_run_id: runId, created_at: new Date().toISOString(),
      };
      this.documents.set(documentPath, artifact);
      this.artifacts.set(artifactId, artifact);
      const sheets = kind === 'xlsx'
        ? [{ name: 'Data', max_row: 3, max_column: 2, formula_count: 1 }, { name: 'Summary', max_row: 3, max_column: 5, formula_count: 2 }]
        : [];
      const validation: Record<string, unknown> = kind === 'pptx' ? { kind, slide_count: 6, chart_count: 1, chart_series: 1 }
        : kind === 'xlsx' ? { kind, sheet_count: sheets.length, sheets, formula_count: 3, formula_results: 'not_recalculated' }
        : kind === 'pdf' ? { kind, page_count: 2 }
        : { kind, title: brief.title ?? '', paragraph_count: 3, table_count: 1 };
      const preview: DocumentPreviewDescriptor = {
        artifact_id: artifactId, workspace_id: workspaceId, media_type: mediaType,
        sha256: artifact.sha256, revision, size_bytes: sizeBytes, kind,
        page_count: kind === 'pdf' ? 2 : null,
        slide_count: kind === 'pptx' ? 6 : null,
        sheets,
        requires_libreoffice_for_visual_preview: kind !== 'pdf',
        authorization: 'signed_expiring_single_use_grant_required',
      };
      return { path: documentPath, artifact, validation, preview } as GenerateDocumentResponse as T;
    }
    const fileMatch = pathname.match(/^\/internal\/v1\/workspaces\/[^/]+\/files\/(.+)$/);
    if (fileMatch) {
      const filePath = fileMatch[1].split('/').map(decodeURIComponent).join('/');
      const file = this.files.get(filePath);
      if (!file) throw this.error(404, null, 'NOT_FOUND', '文件不存在或不可见');
      if (method === 'GET') return file.metadata as T;
      if (method === 'PUT') {
        const etag = new Headers(init.headers).get('If-Match');
        if (etag !== file.metadata.etag) {
          throw new ApiError(409, {
            ...contractError(null, 'REVISION_CONFLICT', '文件已被其他会话修改，请重读并合并', false),
            details: { latest: file.metadata } as unknown as Record<string, unknown>,
          });
        }
        const content = String(init.body ?? '');
        const revision = file.metadata.revision + 1;
        file.content = content;
        file.metadata = { ...makeFile(filePath, revision), size_bytes: new TextEncoder().encode(content).byteLength };
        return file.metadata as T;
      }
    }
    // IDE 终端会话面（契约假设，见 types.ts TerminalSession）：mock 只做形状与游标，
    // 从不 spawn 进程。写入只回显 `$ <input>` + 一行 [mock] 说明，输出动作全部显式标注 mock。
    if (method === 'POST' && pathname === '/internal/v1/terminal/sessions') {
      const body = this.parseBody<{ workspace_id?: string; shell?: string }>(init);
      this.terminalCounter += 1;
      const sessionId = `term_019b0000-0000-7000-8000-${(0x400 + this.terminalCounter).toString(16).padStart(12, '0')}`;
      const session: MockTerminal = {
        session_id: sessionId,
        workspace_id: typeof body.workspace_id === 'string' ? body.workspace_id : WORKSPACE_ID,
        shell: typeof body.shell === 'string' && body.shell ? body.shell : 'mock-shell',
        state: 'running',
        created_at: new Date().toISOString(),
        buffer: '[mock] 终端会话已创建 · 不执行真实 shell\n',
        exited: false,
        exit_code: null,
      };
      this.terminals.set(sessionId, session);
      return {
        session_id: session.session_id, workspace_id: session.workspace_id,
        shell: session.shell, state: session.state, created_at: session.created_at,
      } as T;
    }
    const terminalWriteMatch = pathname.match(/^\/internal\/v1\/terminal\/sessions\/([^/]+)\/write$/);
    if (method === 'POST' && terminalWriteMatch) {
      const session = this.terminals.get(decodeURIComponent(terminalWriteMatch[1]));
      if (!session) throw this.error(404, null, 'NOT_FOUND', '终端会话不存在或不可见');
      if (session.state !== 'running') throw this.error(409, null, 'CONFLICT', '终端会话已结束，不能再写入');
      const body = this.parseBody<{ data?: unknown }>(init);
      if (typeof body.data !== 'string' || !body.data) {
        throw this.error(400, null, 'VALIDATION_FAILED', 'write body must carry a non-empty data string');
      }
      const command = body.data.replace(/[\r\n]+$/, '');
      session.buffer += `$ ${command}\n`;
      if (command.trim() === 'exit') {
        session.state = 'exited';
        session.exited = true;
        session.exit_code = 0;
        session.buffer += '[mock] 会话已退出（mock，不执行 shell）\n';
      } else if (command.trim() === 'help') {
        session.buffer += '[mock] 可用命令：help / exit；其余输入只回显，不执行。\n';
      } else {
        session.buffer += `[mock] 未执行真实 shell：${command}\n`;
      }
      return {
        session_id: session.session_id, written: command.length,
        state: session.state, cursor: session.buffer.length,
      } as T;
    }
    const terminalReadMatch = pathname.match(/^\/internal\/v1\/terminal\/sessions\/([^/]+)\/read$/);
    if (method === 'GET' && terminalReadMatch) {
      const session = this.terminals.get(decodeURIComponent(terminalReadMatch[1]));
      if (!session) throw this.error(404, null, 'NOT_FOUND', '终端会话不存在或不可见');
      const cursorParam = new URLSearchParams(query).get('cursor');
      const cursor = cursorParam === null ? 0 : Number(cursorParam);
      if (!Number.isInteger(cursor) || cursor < 0 || cursor > session.buffer.length) {
        throw this.error(400, null, 'VALIDATION_FAILED', 'cursor must be an integer within the output window');
      }
      return {
        session_id: session.session_id,
        output: session.buffer.slice(cursor),
        next_cursor: session.buffer.length,
        state: session.state,
        exited: session.exited,
        exit_code: session.exit_code,
      } as T;
    }
    const terminalSessionMatch = pathname.match(/^\/internal\/v1\/terminal\/sessions\/([^/]+)$/);
    if (method === 'DELETE' && terminalSessionMatch) {
      const sessionId = decodeURIComponent(terminalSessionMatch[1]);
      if (!this.terminals.delete(sessionId)) throw this.error(404, null, 'NOT_FOUND', '终端会话不存在或不可见');
      return undefined as T;
    }
    throw this.error(404, null, 'NOT_FOUND', `Mock 未实现该契约路径：${method} ${pathname}`);
  }

  async requestText(path: string, init: RequestInit = {}): Promise<string> {
    const [pathname, query] = path.split('?');
    const match = pathname.match(/^\/internal\/v1\/workspaces\/[^/]+\/files\/(.+)$/);
    if ((init.method ?? 'GET') === 'GET' && match && query === 'content=true') {
      const filePath = match[1].split('/').map(decodeURIComponent).join('/');
      const file = this.files.get(filePath);
      if (!file) throw this.error(404, null, 'NOT_FOUND', '文件不存在或不可见');
      return file.content;
    }
    throw this.error(404, null, 'NOT_FOUND', 'Mock 未实现该文本下载路径');
  }

  async stream(path: string, init: RequestInit = {}): Promise<Response> {
    const [pathname, query = ''] = path.split('?');
    const match = pathname.match(/^\/api\/v1\/runs\/([^/]+)\/events$/);
    if (!match) return this.streamError(404, null, 'NOT_FOUND', '事件路径不存在');
    const runId = decodeURIComponent(match[1]);
    const run = this.runs.get(runId);
    if (!run) return this.streamError(404, runId, 'NOT_FOUND', 'run 不存在');
    const headers = new Headers(init.headers);
    const lastEventId = headers.get('Last-Event-ID');
    const afterSeq = new URLSearchParams(query).get('after_seq');
    this.eventRequests.push({ lastEventId, afterSeq });
    let cursor = afterSeq ? Number(afterSeq) : 0;
    if (lastEventId) {
      const event = run.events.find((item) => item.event_id === lastEventId);
      if (!event) return this.streamError(409, runId, 'CONFLICT', 'Last-Event-ID 与当前 run 不匹配');
      if (afterSeq && Number(afterSeq) !== event.seq) return this.streamError(409, runId, 'CONFLICT', 'Header 与 after_seq 位置不一致');
      cursor = event.seq;
    }
    if (cursor < run.replayFloor) {
      return this.streamError(410, runId, 'REPLAY_EXPIRED', '请求的事件已超出重放窗口', {
        oldest_available_seq: run.replayFloor + 1,
        latest_seq: run.result.last_seq,
      });
    }

    const signal = init.signal;
    const tickMs = this.tickMs;
    const encoder = new TextEncoder();
    let heartbeatCount = 0;
    let lastHeartbeat = Date.now();
    return new Response(new ReadableStream<Uint8Array>({
      start: (controller) => {
        let closed = false;
        const close = () => {
          if (!closed) {
            closed = true;
            try { controller.close(); } catch { /* already cancelled */ }
          }
        };
        signal?.addEventListener('abort', close, { once: true });
        const pump = async () => {
          while (!closed && !signal?.aborted) {
            const next = run.events.find((event) => event.seq > cursor);
            if (next) {
              await new Promise((resolve) => setTimeout(resolve, tickMs));
              if (closed || signal?.aborted) break;
              controller.enqueue(encodeEvent(next));
              cursor = next.seq;
              if (run.backpressureOnce && cursor >= 2) {
                run.backpressureOnce = false;
                const backpressure: RunEvent = {
                  event_id: `evt_${run.index.toString(16).padStart(8, '0')}-0000-7000-8000-b${cursor.toString(16).padStart(11, '0')}`,
                  request_id: run.spec.request_id, workspace_id: WORKSPACE_ID, principal_id: PRINCIPAL_ID,
                  run_id: run.spec.run_id, parent_run_id: run.spec.parent_run_id, seq: cursor,
                  type: 'stream.backpressure', schema_version: 1, occurred_at: new Date().toISOString(),
                  producer: 'run', persistence: 'transient',
                  payload: { last_committed_seq: cursor },
                };
                controller.enqueue(encoder.encode(`event: stream.backpressure\ndata: ${JSON.stringify(backpressure)}\n\n`));
                close();
                break;
              }
              if (!run.droppedOnce && cursor >= 3) {
                run.droppedOnce = true;
                close();
                break;
              }
              if (terminalTypes.has(next.type)) {
                close();
                break;
              }
              continue;
            }
            if (['succeeded', 'failed', 'cancelled'].includes(run.result.state)) {
              close();
              break;
            }
            if (Date.now() - lastHeartbeat >= 1000) {
              heartbeatCount += 1;
              const heartbeat: RunEvent = {
                event_id: `evt_${run.index.toString(16).padStart(8, '0')}-0000-7000-8000-f${heartbeatCount.toString(16).padStart(11, '0')}`,
                request_id: run.spec.request_id, workspace_id: WORKSPACE_ID, principal_id: PRINCIPAL_ID,
                run_id: run.spec.run_id, parent_run_id: run.spec.parent_run_id, seq: cursor,
                type: 'stream.heartbeat', schema_version: 1, occurred_at: new Date().toISOString(),
                producer: 'run', persistence: 'transient',
                payload: { last_committed_seq: cursor, server_time: new Date().toISOString() },
              };
              controller.enqueue(encoder.encode(`event: stream.heartbeat\ndata: ${JSON.stringify(heartbeat)}\n\n`));
              lastHeartbeat = Date.now();
            }
            await new Promise((resolve) => setTimeout(resolve, Math.max(tickMs * 2, 10)));
          }
          signal?.removeEventListener('abort', close);
        };
        void pump().catch((error: unknown) => {
          if (!closed) controller.error(error);
        });
      },
    }), { status: 200, headers: { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' } });
  }

  /** Mock-only control used by the IDE to demonstrate an ETag conflict without a custom endpoint. */
  simulateExternalWrite(path: string): void {
    const file = this.files.get(path);
    if (!file) return;
    const content = `${file.content}\n<!-- 外部会话在 ${new Date().toISOString()} 写入的修改 -->\n`;
    const revision = file.metadata.revision + 1;
    file.content = content;
    file.metadata = { ...makeFile(path, revision), size_bytes: new TextEncoder().encode(content).byteLength };
  }

  expireReplayBefore(runId: string, oldestSeq: number): void {
    const run = this.requireRun(runId);
    run.replayFloor = oldestSeq - 1;
  }

  /** Mock-only control: emit stream.backpressure once, then close (client must reconnect by Last-Event-ID). */
  simulateBackpressure(runId: string): void {
    const run = this.requireRun(runId);
    run.backpressureOnce = true;
    run.droppedOnce = true;
  }

  private streamError(status: number, runId: string | null, code: string, message: string, details?: Record<string, unknown>): Response {
    return new Response(JSON.stringify({ error: { ...contractError(runId, code, message), details } }), {
      status, headers: { 'Content-Type': 'application/json' },
    });
  }

  private requireRun(runId: string): MockRun {
    const run = this.runs.get(runId);
    if (!run) throw this.error(404, runId, 'NOT_FOUND', 'run 不存在或不可见');
    return run;
  }

  private createRun(spec: RunSpec): string {
    this.runCounter += 1;
    const index = this.runCounter;
    const now = new Date().toISOString();
    const run: MockRun = {
      index, spec, events: [], droppedOnce: false, backpressureOnce: false, decision: 'pending', replayFloor: 0,
      result: {
        spec_version: '1.0', run_id: spec.run_id, parent_run_id: spec.parent_run_id,
        session_id: spec.session_id, workspace_id: spec.workspace_id, state: 'queued',
        output: { content: '', artifacts: [] },
        usage: { input_tokens: 32, output_tokens: 0, reasoning_tokens: 0, cost_microusd: 0 },
        steps: 0, tool_calls: 0, attempt: 1, last_seq: 0, created_at: now, started_at: null,
        finished_at: null, error: null,
        recovery: { resumable: false, checkpoint_seq: 0, reason: null }, feature_flags: spec.feature_flags,
      },
    };
    this.runs.set(spec.run_id, run);
    this.append(run, 'run.queued', {});
    this.append(run, 'run.started', {});
    this.append(run, 'run.output.delta', {
      message_id: `msg_${index}_1`, content_delta: '我已收到任务，先检查工作区并准备生成发布简报。\n\n',
      reasoning_content_delta: '', attempt: 1,
    });
    if (spec.messages.at(-1)?.content.includes('[fail]')) {
      this.append(run, 'run.failed', this.terminalPayload(run, 'failed', contractError(spec.run_id, 'UPSTREAM_UNAVAILABLE', 'mock 上游按场景标记失败', true)));
      return spec.run_id;
    }
    this.append(run, 'run.tool.call', {
      call_id: CALL_ID, name: 'write_file', attempt: 1,
      arguments: { path: 'reports/release-brief.md', content: '# 发布简报\n\n生成文档、网页与图片预览。', expected_revision: null },
    });
    this.append(run, 'run.approval.required', {
      approval_id: APPROVAL_ID, call_id: CALL_ID, name: 'write_file',
      arguments: { path: 'reports/release-brief.md', bytes: 58 },
      action_sha256: 'd'.repeat(64), expires_at: new Date(Date.now() + 300_000).toISOString(),
    });
    return spec.run_id;
  }

  private completeApprovedRun(run: MockRun): void {
    const artifacts = makeArtifacts(run.spec.run_id);
    for (const artifact of artifacts) this.artifacts.set(artifact.artifact_id, artifact);
    const now = new Date().toISOString();
    this.append(run, 'run.tool.result', {
      call_id: CALL_ID, name: 'write_file', status: 'succeeded',
      result: {
        call_id: CALL_ID, run_id: run.spec.run_id, status: 'succeeded',
        output: { path: 'reports/release-brief.md', revision: 1 },
        text: '已创建 reports/release-brief.md（revision 1）', artifacts, error: null,
        started_at: now, finished_at: now, attempt: 1, replayed: false,
        effect: { outcome: 'committed', retry_safe: false }, truncation: null,
      },
    });
    this.append(run, 'run.compacted', { summary: '已保留发布目标、审批记录与三个产物引用。', compact_at: now });
    this.append(run, 'run.output.delta', {
      message_id: `msg_${run.index}_1`, content_delta: '简报和预览已生成。文档记录检查结果，网页用于分享，图片用于快速浏览；所有产物都保留不可变 revision。',
      reasoning_content_delta: '', attempt: 1,
    });
    const content = run.result.output.content;
    this.append(run, 'run.message.completed', { message_id: `msg_${run.index}_1`, content, reasoning_summary: '已完成条件写与预览授权准备。' });
    this.append(run, 'run.succeeded', this.terminalPayload(run, 'succeeded', null));
  }

  private terminalPayload(run: MockRun, state: 'succeeded' | 'failed' | 'cancelled', error: ContractError | null): TerminalPayload {
    return { state, last_seq: run.events.length + 1, error };
  }

  private append(run: MockRun, type: RunEventType, payload: RunEvent['payload']): void {
    const seq = run.events.length + 1;
    const event: RunEvent = {
      event_id: `evt_${run.index.toString(16).padStart(8, '0')}-0000-7000-8000-${seq.toString(16).padStart(12, '0')}`,
      request_id: run.spec.request_id, workspace_id: run.spec.workspace_id, principal_id: run.spec.principal.principal_id,
      run_id: run.spec.run_id, parent_run_id: run.spec.parent_run_id, seq, type, schema_version: 1,
      occurred_at: new Date().toISOString(), producer: 'run',
      persistence: type.startsWith('stream.') ? 'transient' : 'durable', payload,
    };
    run.events.push(event);
    run.result.last_seq = seq;
    run.result.recovery.checkpoint_seq = seq;
    if (type === 'run.started') {
      run.result.state = 'running';
      run.result.started_at = event.occurred_at;
      run.result.steps = 1;
    } else if (type === 'run.output.delta') {
      const delta = payload as OutputDeltaPayload;
      run.result.output.content += delta.content_delta;
      run.result.usage.output_tokens += Math.max(1, delta.content_delta.length);
    } else if (type === 'run.tool.call') {
      run.result.tool_calls += 1;
    } else if (type === 'run.approval.required') {
      run.result.state = 'waiting_approval';
    } else if (type === 'run.tool.result') {
      run.result.state = 'running';
      const result = (payload as ToolResultPayload).result;
      run.result.output.artifacts = result.artifacts;
    } else if (type === 'run.cancel_requested') {
      run.result.state = 'cancelling';
    } else if (terminalTypes.has(type)) {
      const terminal = payload as TerminalPayload;
      run.result.state = terminal.state;
      run.result.error = terminal.error;
      run.result.finished_at = event.occurred_at;
    }
  }
}

export function createMockClient(tickMs = 24, retryBaseDelayMs = 100) {
  const transport = new MockTransport(tickMs);
  return { client: new WorkbenchClient(transport, retryBaseDelayMs), transport };
}
