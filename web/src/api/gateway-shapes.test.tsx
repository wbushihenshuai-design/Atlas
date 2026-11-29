import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import App from '../App';
import { WorkbenchClient } from './client';
import { normalizeModelCatalog, unwrapList } from './normalize';
import { tools as toolSpecs } from './mock/fixtures';
import type { ApiTransport } from './transport';
import type { RunResult } from './types';

/**
 * 真实 gateway 形状 fake（2026-11-22 经 8109 代理 curl 实测 + services/gateway/v1.py 核对）：
 * - models 属主返回信封 {"data":[{"id":"…"}]}（最小条目，无 capabilities/limits）
 * - tools 属主返回信封 {"tools":[ToolSpec…]}
 * - sessions/messages 是裸数组（legacy 代理逐字透传 M1）
 * - runs 快照/搜索/候选/profiles 是契约对象形状
 * mock fixtures 返回裸数组，故 vitest 曾全绿但真实浏览器白屏（b.map is not a function）。
 */
class RealShapeTransport implements ApiTransport {
  readonly runId = 'run_019b0000-0000-7000-8000-0000000000a1';
  private snapshot: RunResult = {
    spec_version: '1.0', run_id: this.runId, parent_run_id: null,
    session_id: 'ses_019b0000-0000-7000-8000-000000000010',
    workspace_id: 'ws_019b0000-0000-7000-8000-000000000002',
    state: 'succeeded',
    output: { content: '真实形状流式正文。', artifacts: [] },
    usage: { input_tokens: 12, output_tokens: 8, reasoning_tokens: 0, cost_microusd: 0 },
    steps: 1, tool_calls: 0, attempt: 1, last_seq: 4,
    created_at: '2026-11-22T10:00:00Z', started_at: '2026-11-22T10:00:01Z', finished_at: '2026-11-22T10:00:02Z',
    error: null, recovery: { resumable: false, checkpoint_seq: 4, reason: null }, feature_flags: {},
  };

  async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const method = (init.method ?? 'GET').toUpperCase();
    const [pathname] = path.split('?');
    if (method === 'GET' && pathname === '/internal/v1/models') {
      return { data: [{ id: 'dumate-lite' }, { id: 'deepseek-v4.1-flash' }] } as T;
    }
    if (method === 'GET' && pathname === '/internal/v1/tools') {
      return { tools: toolSpecs } as T;
    }
    if (method === 'GET' && pathname === '/api/sessions') {
      return [{ id: 'ses_019b0000-0000-7000-8000-000000000010', title: '真实会话', updated_at: 1784000000, has_summary: false, compacted_upto: 0 }] as T;
    }
    if (method === 'GET' && /^\/api\/sessions\/[^/]+\/messages$/.test(pathname)) {
      return [{ id: 1, role: 'user', content: '历史消息', created_at: 1784000000 }] as T;
    }
    if (method === 'GET' && pathname === '/api/v1/status') {
      return {
        status: 'ok', service: 'gateway', version: '0.1.0', schema_version: '1',
        time: '2026-11-22T10:00:00Z', replay_window_seconds: 3600, replay_capacity: 10000,
        feature_flags: { 'reasoning.raw_internal': false }, upstreams: { run: 'ok', model: 'ok' },
      } as T;
    }
    if (method === 'POST' && pathname === '/internal/v1/memories:search') {
      return { query: '发布', mode: 'hybrid', embedding_profile_id: null, hits: [{ memory_id: 'mem_019b0000-0000-7000-8000-0000000000b1', text: '真实记忆文本', kind: 'fact', score: 0.9, revision: 1 }] } as T;
    }
    if (method === 'GET' && pathname === '/internal/v1/memory-candidates') {
      return { candidates: [{ candidate_id: 'cand_019b0000-0000-7000-8000-0000000000c1', workspace_id: 'ws_019b0000-0000-7000-8000-000000000002', owner_principal_id: 'usr_019b0000-0000-7000-8000-000000000005', session_id: null, source_run_id: null, kind: 'fact', text: '真实候选文本', status: 'proposed', revision: 1, created_at: '2026-11-22T10:00:00Z', updated_at: '2026-11-22T10:00:00Z' }] } as T;
    }
    if (method === 'GET' && pathname === '/internal/v1/embedding-profiles') {
      return { profiles: [{ profile_id: 'emb_fake_v1', model: 'bge-m3-int8', model_revision: 'r1', tokenizer_revision: 'r1', dimensions: 1024, normalization: 'l2', distance: 'cosine' }] } as T;
    }
    if (method === 'POST' && pathname === '/api/v1/runs') {
      return { run_id: this.runId, events_url: `/api/v1/runs/${this.runId}/events` } as T;
    }
    if (method === 'GET' && pathname === `/api/v1/runs/${this.runId}`) {
      return this.snapshot as T;
    }
    throw new Error(`RealShapeTransport 未实现：${method} ${pathname}`);
  }

  async requestText(path: string): Promise<string> {
    throw new Error(`RealShapeTransport 未实现文本路径：${path}`);
  }

  async stream(path: string): Promise<Response> {
    if (!path.startsWith(`/api/v1/runs/${this.runId}/events`)) {
      throw new Error(`RealShapeTransport 未实现流路径：${path}`);
    }
    const encoder = new TextEncoder();
    const envelope = (seq: number, type: string, payload: unknown) => encoder.encode(
      `id: evt_019b0000-0000-7000-8000-${seq.toString(16).padStart(12, '0')}\nevent: ${type}\ndata: ${JSON.stringify({
        event_id: `evt_019b0000-0000-7000-8000-${seq.toString(16).padStart(12, '0')}`,
        request_id: 'req_019b0000-0000-7000-8000-000000000001',
        workspace_id: 'ws_019b0000-0000-7000-8000-000000000002',
        principal_id: 'usr_019b0000-0000-7000-8000-000000000005',
        run_id: this.runId, parent_run_id: null, seq, type, schema_version: 1,
        occurred_at: '2026-11-22T10:00:01Z', producer: 'run', persistence: 'durable', payload,
      })}\n\n`,
    );
    return new Response(new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(envelope(1, 'run.queued', {}));
        controller.enqueue(envelope(2, 'run.started', {}));
        controller.enqueue(envelope(3, 'run.output.delta', { message_id: 'msg_1', content_delta: '真实形状流式正文。', reasoning_content_delta: '', attempt: 1 }));
        controller.enqueue(envelope(4, 'run.succeeded', { state: 'succeeded', last_seq: 4, error: null }));
        controller.close();
      },
    }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
  }
}

describe('unwrapList / normalizeModelCatalog（真实信封形状）', () => {
  it('裸数组直通；{data}/{tools} 信封解包；非法形状回退空数组', () => {
    const bare = [{ name: 'a' }];
    expect(unwrapList(bare, 'data')).toBe(bare);
    expect(unwrapList({ data: bare }, 'data')).toBe(bare);
    expect(unwrapList({ tools: bare }, 'tools')).toBe(bare);
    expect(unwrapList(null, 'data')).toEqual([]);
    expect(unwrapList({ data: 'not-array' }, 'data')).toEqual([]);
    expect(unwrapList({}, 'data')).toEqual([]);
  });

  it('models 信封 {data:[{id}]} 归一化为可渲染目录（未知字段诚实留空，不伪造能力）', () => {
    const catalog = normalizeModelCatalog({ data: [{ id: 'dumate-lite' }, { id: 'deepseek-v4.1-flash' }] });
    expect(catalog.map((model) => model.name)).toEqual(['dumate-lite', 'deepseek-v4.1-flash']);
    expect(catalog[0].display_name).toBe('dumate-lite');
    expect(catalog[0].capabilities).toEqual([]);
    expect(catalog[0].reasoning_efforts).toEqual([]);
    expect(catalog[0].context_window).toBe(0);
    expect(catalog[0].available).toBe(true);
  });

  it('完整 ModelCatalogEntry（mock/契约目标形状）原样保留', () => {
    const full = [{ name: 'fake-chat', provider: 'mock', display_name: 'Atlas Mock', context_window: 128000, max_output_tokens: 4096, reasoning_efforts: ['medium'], capabilities: ['text'], available: true }];
    expect(normalizeModelCatalog(full)).toEqual(full);
    expect(normalizeModelCatalog({ data: full })).toEqual(full);
  });
});

describe('WorkbenchClient + 真实 gateway 形状（白屏回归）', () => {
  it('listModels/listTools 解包信封为数组；sessions 裸数组直通', async () => {
    const client = new WorkbenchClient(new RealShapeTransport());
    const models = await client.listModels();
    expect(Array.isArray(models)).toBe(true);
    expect(models.map((model) => model.name)).toContain('dumate-lite');
    const tools = await client.listTools();
    expect(Array.isArray(tools)).toBe(true);
    expect(tools.map((tool) => tool.name)).toContain('read_file');
    const sessions = await client.listSessions();
    expect(Array.isArray(sessions)).toBe(true);
    const candidates = await client.listMemoryCandidates();
    expect(Array.isArray(candidates.candidates)).toBe(true);
    const profiles = await client.listEmbeddingProfiles();
    expect(Array.isArray(profiles.profiles)).toBe(true);
  });

  it('http 模式 App 用真实形状渲染不白屏：模型选择器/工具表/记忆面板可用', async () => {
    const client = new WorkbenchClient(new RealShapeTransport());
    const { container } = render(<App client={client} mode="http" />);
    await screen.findByText('真实会话');
    expect(container.children.length).toBeGreaterThan(0);
    // 模型选择器加载真实 catalog（不再回落 "Atlas Mock"）
    const select = screen.getByLabelText('模型') as HTMLSelectElement;
    expect([...select.options].map((option) => option.value)).toContain('dumate-lite');
    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: '技能与 MCP' }));
    expect(screen.getByText('read_file')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '记忆' }));
    await screen.findByText('真实记忆文本', {}, { timeout: 6000 });
    await screen.findByText('真实候选文本', {}, { timeout: 6000 });
  });

  it('http 模式发任务：真实信封 SSE 流式正文到终态', async () => {
    const client = new WorkbenchClient(new RealShapeTransport(), 10);
    render(<App client={client} mode="http" />);
    const user = userEvent.setup();
    await screen.findByText('真实会话');
    await user.type(screen.getByLabelText('给 Atlas 发送任务'), '真实形状任务');
    await user.click(screen.getByRole('button', { name: '发送任务' }));
    // 正文同时出现在实时回复与时间线 delta 详情里，用 findAllByText。
    const matches = await screen.findAllByText('真实形状流式正文。', {}, { timeout: 6000 });
    expect(matches.length).toBeGreaterThan(0);
    await screen.findByText('已完成', {}, { timeout: 6000 });
  });
});