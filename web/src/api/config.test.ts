import { afterEach, describe, expect, it, vi } from 'vitest';
import { createDefaultClient, resolveApiConfig } from './index';
import { WorkbenchClient } from './client';
import { LegacyClient } from './legacy';
import { MockTransport } from './mock/server';
import { HttpTransport } from './transport';

afterEach(() => vi.unstubAllEnvs());

describe('resolveApiConfig', () => {
  it('默认 mock，base 为空', () => {
    expect(resolveApiConfig({})).toEqual({ mode: 'mock', baseUrl: '' });
  });

  it('http 模式读取 VITE_API_BASE_URL 并去掉尾部斜杠', () => {
    expect(resolveApiConfig({ VITE_API_MODE: 'http', VITE_API_BASE_URL: 'http://127.0.0.1:18600/' }))
      .toEqual({ mode: 'http', baseUrl: 'http://127.0.0.1:18600' });
  });

  it('VITE_API_BASE 作为等价别名，VITE_API_BASE_URL 优先', () => {
    expect(resolveApiConfig({ VITE_API_MODE: 'http', VITE_API_BASE: 'http://gw-a' }).baseUrl).toBe('http://gw-a');
    expect(resolveApiConfig({ VITE_API_MODE: 'http', VITE_API_BASE_URL: 'http://gw-b', VITE_API_BASE: 'http://gw-a' }).baseUrl).toBe('http://gw-b');
  });

  it('未知模式回退 mock（不静默连真实后端）', () => {
    expect(resolveApiConfig({ VITE_API_MODE: 'bogus' as 'mock' }).mode).toBe('mock');
  });
});

describe('createDefaultClient', () => {
  it('mock：进程内 MockTransport', () => {
    vi.stubEnv('VITE_API_MODE', 'mock');
    const bundle = createDefaultClient();
    expect(bundle.mode).toBe('mock');
    expect(bundle.client).toBeInstanceOf(WorkbenchClient);
    expect(bundle.mockTransport).toBeInstanceOf(MockTransport);
  });

  it('http：HttpTransport + WorkbenchClient', () => {
    vi.stubEnv('VITE_API_MODE', 'http');
    vi.stubEnv('VITE_API_BASE_URL', 'http://127.0.0.1:18600');
    const bundle = createDefaultClient();
    expect(bundle.mode).toBe('http');
    expect(bundle.client).toBeInstanceOf(WorkbenchClient);
    expect(bundle.client.transport).toBeInstanceOf(HttpTransport);
    expect(bundle.mockTransport).toBeUndefined();
    expect(bundle.baseUrl).toBe('http://127.0.0.1:18600');
  });

  it('legacy：HttpTransport + LegacyClient', () => {
    vi.stubEnv('VITE_API_MODE', 'legacy');
    vi.stubEnv('VITE_API_BASE', 'http://127.0.0.1:18100');
    const bundle = createDefaultClient();
    expect(bundle.mode).toBe('legacy');
    expect(bundle.client).toBeInstanceOf(LegacyClient);
    expect(bundle.baseUrl).toBe('http://127.0.0.1:18100');
  });
});