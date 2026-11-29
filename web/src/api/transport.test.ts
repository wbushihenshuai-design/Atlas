import { describe, expect, it, vi } from 'vitest';
import { ApiError, HttpTransport, toApiError } from './transport';

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json', ...headers } });
}

describe('HttpTransport', () => {
  it('拼接 base URL 并带 Accept/credentials', async () => {
    const fetchImpl = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => jsonResponse({ ok: true }));
    const transport = new HttpTransport('http://127.0.0.1:18600', fetchImpl as unknown as typeof fetch);
    const result = await transport.request<{ ok: boolean }>('/api/v1/status');
    expect(result.ok).toBe(true);
    const [url, init] = fetchImpl.mock.calls[0];
    expect(url).toBe('http://127.0.0.1:18600/api/v1/status');
    expect(init?.credentials).toBe('include');
    expect(new Headers(init?.headers).get('Accept')).toBe('application/json');
  });

  it('204 返回 undefined', async () => {
    const fetchImpl = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(null, { status: 204 }));
    const transport = new HttpTransport('', fetchImpl as unknown as typeof fetch);
    expect(await transport.request('/api/v1/runs/run_x/cancel', { method: 'POST' })).toBeUndefined();
  });

  it('错误包络解析为 ApiError（code/retryable/Retry-After）', async () => {
    const fetchImpl = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => jsonResponse({
      error: { code: 'RATE_LIMITED', message: '限流', retryable: true, request_id: 'req_00000000-0000-7000-8000-000000000001' },
    }, 429, { 'Retry-After': '2' }));
    const transport = new HttpTransport('', fetchImpl as unknown as typeof fetch);
    const error = await transport.request('/api/v1/runs').catch((reason: unknown) => reason);
    expect(error).toBeInstanceOf(ApiError);
    const apiError = error as ApiError;
    expect(apiError.status).toBe(429);
    expect(apiError.contract.code).toBe('RATE_LIMITED');
    expect(apiError.contract.retryable).toBe(true);
    expect(apiError.retryAfterMs).toBe(2000);
  });

  it('非 JSON 错误响应回退为 INTERNAL 包络', async () => {
    const response = new Response('bad gateway', { status: 502 });
    const error = await toApiError(response);
    expect(error.contract.code).toBe('INTERNAL');
    expect(error.contract.retryable).toBe(true);
    expect(error.message).toContain('502');
  });

  it('requestText 返回原始文本；stream 带 SSE Accept', async () => {
    const fetchImpl = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response('file body', { status: 200 }));
    const transport = new HttpTransport('http://gw', fetchImpl as unknown as typeof fetch);
    expect(await transport.requestText('/internal/v1/workspaces/ws_x/files/a.md?content=true')).toBe('file body');
    await transport.stream('/api/v1/runs/run_x/events');
    const [, init] = fetchImpl.mock.calls[1];
    expect(new Headers(init?.headers).get('Accept')).toBe('text/event-stream');
    expect(init?.cache).toBe('no-store');
  });

  it('默认 fetchImpl 的 this 绑定：request/requestText/stream 均须自由调用（真实浏览器 Illegal invocation 回归）', async () => {
    // 浏览器原生 fetch 要求 this===window/undefined；以 this.fetchImpl() 方法形式调用会把 this 绑到
    // transport 实例上 → "Failed to execute 'fetch' on 'Window': Illegal invocation"。
    // 注入 vi.fn() 的旧测试不校验 this，故用校验 this 的 guard 作默认 fetch 钉住绑定。
    const guard = function (this: unknown, _input: RequestInfo | URL, _init?: RequestInit): Promise<Response> {
      if (this !== undefined && this !== globalThis) {
        throw new TypeError("Failed to execute 'fetch' on 'Window': Illegal invocation");
      }
      return Promise.resolve(new Response('{"ok":true}', { status: 200, headers: { 'Content-Type': 'application/json' } }));
    };
    vi.stubGlobal('fetch', guard);
    try {
      const transport = new HttpTransport('http://gw'); // 不注入 fetchImpl，走默认参数
      expect(await transport.request<{ ok: boolean }>('/api/v1/status')).toEqual({ ok: true });
      expect(await transport.requestText('/internal/v1/workspaces/ws_x/files/a.md?content=true')).toBe('{"ok":true}');
      const response = await transport.stream('/api/v1/runs/run_x/events');
      expect(response.status).toBe(200);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});