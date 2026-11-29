import { ApiError } from '../transport';
import type { ApiTransport } from '../transport';
import type { LegacyConfig, LegacyMemorySearch, LegacyStatus, LegacyTool } from '../legacy';
import type { LegacyMessage, LegacySession } from '../types';

export type LegacyScenario = 'ok' | 'tool' | 'fail' | 'compact' | 'drop';

const LEGACY_SID = 's_0123456789ab';

function encode(kind: string, data: unknown): Uint8Array {
  return new TextEncoder().encode(`event: ${kind}\ndata: ${JSON.stringify(data)}\n\n`);
}

/**
 * In-process fake of the M1 legacy surface (app.py shapes, contracts/compatibility.md).
 * Emits real SSE bytes for /api/chat; used by vitest and offline legacy dev.
 */
export class FakeLegacyTransport implements ApiTransport {
  scenario: LegacyScenario = 'ok';
  readonly chatRequests: Array<{ session_id?: string; message: string }> = [];
  private readonly messages: LegacyMessage[] = [
    { id: 1, role: 'user', content: 'legacy 历史消息', created_at: 1_784_000_000 },
  ];

  private notFound(path: string): ApiError {
    return new ApiError(404, { code: 'NOT_FOUND', message: `legacy fake 未实现：${path}`, retryable: false, request_id: 'req_00000000-0000-7000-8000-000000000000' });
  }

  async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const method = (init.method ?? 'GET').toUpperCase();
    const [pathname, query = ''] = path.split('?');
    if (method === 'GET' && pathname === '/status') {
      return {
        ok: true, service: 'atlas', version: '0.2.0', uptime_sec: 10,
        model: 'legacy-chat', mock: false, tools: 2, ctx_window: 128000, compact_at: 8000,
        workspace: '/srv/atlas/workspace', sessions: 1, messages: this.messages.length, memories: 2,
      } satisfies LegacyStatus as T;
    }
    if (method === 'GET' && pathname === '/api/config') {
      return {
        base_url: 'http://127.0.0.1:9/v1', model: 'legacy-chat', has_key: true, mock: false,
        reasoning_effort: 'high', ctx_window: 128000, reserved_output: 4096, headroom: 16384,
        compact_at: 8000, tools: ['read_file', 'list_dir'],
      } satisfies LegacyConfig as T;
    }
    if (method === 'GET' && pathname === '/api/sessions') {
      return [{ id: LEGACY_SID, title: 'legacy 会话', updated_at: 1_784_000_000, has_summary: false, compacted_upto: 0 }] satisfies LegacySession[] as T;
    }
    const messageMatch = pathname.match(/^\/api\/sessions\/([^/]+)\/messages$/);
    if (method === 'GET' && messageMatch) {
      return (decodeURIComponent(messageMatch[1]) === LEGACY_SID ? this.messages : []) as T;
    }
    if (method === 'GET' && pathname === '/api/tools') {
      return [
        { name: 'read_file', description: '读取文件' },
        { name: 'list_dir', description: '列出目录' },
      ] satisfies LegacyTool[] as T;
    }
    if (method === 'GET' && pathname === '/api/memory/search') {
      const params = new URLSearchParams(query);
      const q = params.get('q') ?? '';
      const all = ['legacy 记忆：发布前要跑测试', 'legacy 记忆：预览需要授权'];
      const hits = all.filter((text) => !q || text.includes(q));
      return { query: q, hits } satisfies LegacyMemorySearch as T;
    }
    throw this.notFound(`${method} ${pathname}`);
  }

  async requestText(path: string): Promise<string> {
    throw this.notFound(path);
  }

  async stream(path: string, init: RequestInit = {}): Promise<Response> {
    const [pathname] = path.split('?');
    if (pathname !== '/api/chat' || (init.method ?? 'GET') !== 'POST') {
      throw this.notFound(pathname);
    }
    const body = JSON.parse(String(init.body ?? '{}')) as { session_id?: string; message: string };
    this.chatRequests.push(body);
    if (!body.message?.trim()) {
      return new Response(JSON.stringify({ error: 'message 为空' }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }
    const sid = body.session_id ?? LEGACY_SID;
    const scenario = this.scenario;
    const messages = this.messages;
    const signal = init.signal;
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
          const emit = async (kind: string, data: unknown) => {
            await new Promise((resolve) => setTimeout(resolve, 4));
            if (closed || signal?.aborted) return false;
            controller.enqueue(encode(kind, data));
            return true;
          };
          messages.push({ id: messages.length + 1, role: 'user', content: body.message, created_at: Date.now() / 1000 });
          if (!(await emit('session', { session_id: sid }))) return close();
          if (scenario === 'compact') {
            if (!(await emit('compact', { summary: 'legacy 摘要', compact_at: 8000 }))) return close();
          }
          if (scenario === 'fail') {
            await emit('error', { stage: 'llm', message: '上游不可用' });
            await emit('done', { session_id: sid, sessions: 1, messages: messages.length, memories: 2 });
            return close();
          }
          if (scenario === 'tool') {
            if (!(await emit('tool_call', { name: 'list_dir', args: { path: '.' }, id: 'call_legacy_1' }))) return close();
            if (!(await emit('tool_result', { name: 'list_dir', result: 'README.md\nsrc/', id: 'call_legacy_1' }))) return close();
          }
          if (!(await emit('delta', { text: 'legacy 正文第一段。' }))) return close();
          if (scenario === 'drop') return close();
          if (!(await emit('delta', { text: 'legacy 正文第二段。' }))) return close();
          messages.push({ id: messages.length + 1, role: 'assistant', content: 'legacy 正文第一段。legacy 正文第二段。', created_at: Date.now() / 1000 });
          await emit('done', { session_id: sid, sessions: 1, messages: messages.length, memories: 2 });
          close();
        };
        void pump().catch((error: unknown) => {
          if (!closed) controller.error(error);
        });
      },
    }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
  }
}