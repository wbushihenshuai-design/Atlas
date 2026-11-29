import { describe, expect, it } from 'vitest';
import { WorkbenchClient } from './client';
import type { ApiTransport } from './transport';

function capturingTransport() {
  const calls: { path: string; init?: RequestInit }[] = [];
  const transport: ApiTransport = {
    async request<T>(path: string, init?: RequestInit): Promise<T> {
      calls.push({ path, init });
      return {
        path: 'hello.txt', revision: 2, etag: '"2-def"', sha256: '0'.repeat(64),
        size_bytes: 5, media_type: 'text/plain', updated_by_run_id: 'run_x',
        updated_at: '2026-01-01T00:00:00Z',
      } as T;
    },
    async requestText(): Promise<string> {
      return '';
    },
    async stream(): Promise<Response> {
      return new Response('');
    },
  };
  return { transport, calls };
}

describe('saveWorkspaceFile 写入审计 run 上下文（P10）', () => {
  it('PUT 携带 X-Run-ID 与 If-Match', async () => {
    const { transport, calls } = capturingTransport();
    const client = new WorkbenchClient(transport);
    await client.saveWorkspaceFile('hello.txt', 'hello', '"1-abc"');
    const init = calls[0].init!;
    expect(init.method).toBe('PUT');
    const headers = init.headers as Record<string, string>;
    expect(headers['X-Run-ID']).toMatch(/^run_/);
    expect(headers['If-Match']).toBe('"1-abc"');
  });
});
