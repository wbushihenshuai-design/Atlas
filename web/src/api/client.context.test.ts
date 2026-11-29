import { describe, expect, it } from 'vitest';
import { WorkbenchClient } from './client';
import type { ApiTransport } from './transport';
import type { RunSpec } from './types';

function recordingTransport() {
  const bodies: { path: string; body: unknown }[] = [];
  const transport: ApiTransport = {
    async request<T>(path: string, init?: RequestInit): Promise<T> {
      bodies.push({ path, body: init?.body ? JSON.parse(String(init.body)) : null });
      return { run_id: 'run_x', events_url: '/api/v1/runs/run_x/events' } as T;
    },
    async requestText(): Promise<string> {
      return '';
    },
    async stream(): Promise<Response> {
      return new Response('');
    },
  };
  return { transport, bodies };
}

describe('createRun 上下文开关（P01/P03 调用方接线）', () => {
  it('启用 session_history 与 memory_recall，且只发新 user turn', async () => {
    const { transport, bodies } = recordingTransport();
    const client = new WorkbenchClient(transport);
    await client.createRun({
      sessionId: 'ses_019b0000-0000-7000-8000-000000000010',
      message: '继续刚才的话题',
      model: 'fake-chat',
      reasoning: 'medium',
    });
    const spec = bodies[0].body as RunSpec;
    expect(spec.feature_flags['context.session_history']).toBe(true);
    expect(spec.feature_flags['context.memory_recall']).toBe(true);
    // Only the new turn is sent; the run owner rebuilds prior context from the store.
    expect(spec.messages).toEqual([{ role: 'user', content: '继续刚才的话题' }]);
  });
});
