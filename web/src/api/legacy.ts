import { PRINCIPAL, WORKSPACE_ID } from './client';
import { unwrapList } from './normalize';
import { parseSse } from './sse';
import { toApiError } from './transport';
import type { ApiTransport } from './transport';
import type {
  LegacyMessage,
  LegacySession,
  ModelCatalogEntry,
  ReasoningEffort,
  RunEvent,
  RunEventType,
  ServiceStatus,
  StreamConnection,
  ToolResult,
} from './types';

/** GET /status 的 legacy 投影形状（app.py，逐字保留）。 */
export interface LegacyStatus {
  ok: boolean;
  service: string;
  version: string;
  uptime_sec: number;
  model: string;
  mock: boolean;
  tools: number;
  ctx_window: number;
  compact_at: number;
  workspace: string;
  sessions: number;
  messages: number;
  memories: number;
}

/** GET /api/config 的 legacy 形状；base_url 属内部信息，UI 不显示。 */
export interface LegacyConfig {
  base_url?: string;
  model: string;
  has_key: boolean;
  mock: boolean;
  reasoning_effort: ReasoningEffort | null;
  ctx_window: number;
  reserved_output: number;
  headroom: number;
  compact_at: number;
  tools: string[];
}

export interface LegacyTool {
  name: string;
  description: string;
}

export interface LegacyMemorySearch {
  query: string;
  hits: string[];
}

export interface LegacyDoneStats {
  sessions?: number;
  messages?: number;
  memories?: number;
}

export interface LegacyChatHandlers {
  onSession: (sessionId: string) => void;
  onEvent: (event: RunEvent) => void;
  onConnection: (connection: StreamConnection) => void;
  onError: (error: Error) => void;
  onDone: (stats: LegacyDoneStats) => void;
}

const LEGACY_REQUEST_ID = 'req_00000000-0000-7000-8000-000000000000';

/**
 * legacy /api/chat 兼容客户端（contracts/compatibility.md）。
 * 只消费 legacy 路由；无 run_id/Last-Event-ID/取消/恢复/审批——这些只在 /api/v1 提供。
 * 时间线事件是**本地投影**（evt_legacy_*、transient），不是服务端 durable 信封。
 */
export class LegacyClient {
  readonly kind = 'legacy' as const;

  constructor(public readonly transport: ApiTransport) {}

  async listSessions(): Promise<LegacySession[]> {
    return unwrapList<LegacySession>(await this.transport.request<unknown>('/api/sessions'), 'sessions');
  }

  async listMessages(sessionId: string): Promise<LegacyMessage[]> {
    return unwrapList<LegacyMessage>(
      await this.transport.request<unknown>(`/api/sessions/${encodeURIComponent(sessionId)}/messages`),
      'messages',
    );
  }

  async getStatus(): Promise<ServiceStatus> {
    const status = await this.transport.request<LegacyStatus>('/status');
    return {
      status: status.ok ? 'ok' : 'degraded',
      service: 'gateway',
      version: status.version,
      schema_version: 'legacy',
      time: new Date().toISOString(),
      // legacy 无事件重放窗口；0 表示不可重放，不是服务端承诺。
      replay_window_seconds: 0,
      replay_capacity: 0,
      feature_flags: { 'reasoning.raw_internal': false, 'voice.realtime': false, 'desktop.control': false },
    };
  }

  async listModels(): Promise<ModelCatalogEntry[]> {
    const config = await this.transport.request<LegacyConfig>('/api/config');
    return [{
      name: config.model,
      provider: 'legacy',
      display_name: config.model,
      context_window: config.ctx_window,
      max_output_tokens: config.reserved_output,
      reasoning_efforts: config.reasoning_effort ? [config.reasoning_effort] : ['medium'],
      capabilities: Array.isArray(config.tools) && config.tools.length ? ['text', 'tools'] : ['text'],
      available: config.has_key || config.mock,
    }];
  }

  async listTools(): Promise<LegacyTool[]> {
    return unwrapList<LegacyTool>(await this.transport.request<unknown>('/api/tools'), 'tools');
  }

  async searchMemory(query: string, limit = 5): Promise<LegacyMemorySearch> {
    const response = await this.transport.request<LegacyMemorySearch>(
      `/api/memory/search?q=${encodeURIComponent(query)}&limit=${limit}`,
    );
    return { ...response, hits: Array.isArray(response.hits) ? response.hits : [] };
  }

  async streamChat(
    input: { sessionId?: string; message: string },
    handlers: LegacyChatHandlers,
    signal: AbortSignal,
  ): Promise<void> {
    let seq = 0;
    let sessionId = input.sessionId ?? '';
    let failed = false;
    let done = false;
    let lastCallId = '';

    const project = (type: RunEventType, payload: RunEvent['payload']): RunEvent => {
      seq += 1;
      return {
        event_id: `evt_legacy_${seq}`,
        request_id: LEGACY_REQUEST_ID,
        workspace_id: WORKSPACE_ID,
        principal_id: PRINCIPAL.principal_id,
        run_id: `legacy_${sessionId}`,
        parent_run_id: null,
        seq,
        type,
        schema_version: 1,
        occurred_at: new Date().toISOString(),
        producer: 'run',
        persistence: 'transient',
        payload,
      };
    };

    const legacyToolResult = (callId: string, text: string, at: string): ToolResult => ({
      call_id: callId,
      run_id: `legacy_${sessionId}`,
      // compatibility.md：旧字符串结果存 text，不解析 ERROR: 前缀；effect 语义 legacy 未提供。
      status: 'succeeded',
      output: null,
      text,
      artifacts: [],
      error: null,
      started_at: at,
      finished_at: at,
      attempt: 1,
      replayed: false,
      effect: { outcome: 'unknown', retry_safe: false },
      truncation: null,
    });

    handlers.onConnection({ state: 'connecting', attempt: 1, last_seq: 0 });
    try {
      const response = await this.transport.stream('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: input.sessionId, message: input.message }),
        signal,
      });
      if (!response.ok) throw await toApiError(response);
      const contentType = response.headers.get('Content-Type') ?? '';
      if (!contentType.includes('text/event-stream')) {
        // 空 message 等场景 legacy 返回 HTTP 200 JSON {error}。
        const body = (await response.json()) as { error?: string };
        throw new Error(body.error ?? 'legacy /api/chat 未返回事件流');
      }
      handlers.onConnection({ state: 'open', attempt: 1, last_seq: 0 });
      for await (const record of parseSse(response, signal)) {
        const data = JSON.parse(record.data) as Record<string, unknown>;
        const at = new Date().toISOString();
        switch (record.event) {
          case 'session':
            sessionId = String(data.session_id ?? sessionId);
            handlers.onSession(sessionId);
            break;
          case 'compact':
            // legacy compact_at 是 token 阈值；投影用接收时间仅供显示。
            handlers.onEvent(project('run.compacted', { summary: String(data.summary ?? ''), compact_at: at }));
            break;
          case 'delta':
            handlers.onEvent(project('run.output.delta', {
              message_id: `legacy_${sessionId}`,
              content_delta: String(data.text ?? ''),
              reasoning_content_delta: '',
              attempt: 1,
            }));
            break;
          case 'tool_call': {
            lastCallId = String(data.id ?? `legacy_call_${seq + 1}`);
            handlers.onEvent(project('run.tool.call', {
              call_id: lastCallId,
              name: String(data.name ?? ''),
              arguments: (data.args ?? {}) as Record<string, unknown>,
              attempt: 1,
            }));
            break;
          }
          case 'tool_result': {
            const callId = String(data.id ?? (lastCallId || `legacy_call_${seq + 1}`));
            handlers.onEvent(project('run.tool.result', {
              call_id: callId,
              name: String(data.name ?? ''),
              status: 'succeeded',
              result: legacyToolResult(callId, String(data.result ?? ''), at),
            }));
            break;
          }
          case 'error': {
            failed = true;
            const stage = String(data.stage ?? 'run');
            handlers.onEvent(project('run.failed', {
              state: 'failed',
              last_seq: seq + 1,
              error: {
                code: 'INTERNAL',
                message: `[${stage}] ${String(data.message ?? 'legacy 错误')}`,
                retryable: false,
                request_id: LEGACY_REQUEST_ID,
              },
            }));
            break;
          }
          case 'done': {
            done = true;
            // compatibility.md：失败流程也可能 done。error 先到则保持 failed，不复制含混语义。
            if (!failed) {
              const state = data.state === 'failed' || data.state === 'cancelled' ? data.state : 'succeeded';
              handlers.onEvent(project(state === 'succeeded' ? 'run.succeeded' : state === 'failed' ? 'run.failed' : 'run.cancelled', {
                state,
                last_seq: seq + 1,
                error: state === 'succeeded' ? null : {
                  code: 'INTERNAL',
                  message: String(data.error ?? 'legacy run 失败'),
                  retryable: false,
                  request_id: LEGACY_REQUEST_ID,
                },
              }));
            }
            handlers.onDone({
              sessions: typeof data.sessions === 'number' ? data.sessions : undefined,
              messages: typeof data.messages === 'number' ? data.messages : undefined,
              memories: typeof data.memories === 'number' ? data.memories : undefined,
            });
            break;
          }
          default:
            // run/reasoning 等 M1 additive 事件不在冻结 legacy 契约内；reasoning 永不外显。
            break;
        }
        if (signal.aborted) break;
      }
      if (!done && !failed && !signal.aborted) {
        throw new Error('legacy 事件流在 done 前中断；POST /api/chat 非幂等，不自动重连');
      }
    } catch (error) {
      if (!signal.aborted) {
        handlers.onError(error instanceof Error ? error : new Error('legacy 事件流失败'));
      }
    }
    handlers.onConnection({ state: 'closed', attempt: 1, last_seq: seq });
  }
}