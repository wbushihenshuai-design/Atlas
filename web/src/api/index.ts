import { WorkbenchClient } from './client';
import { LegacyClient } from './legacy';
import { MockTransport } from './mock/server';
import { HttpTransport } from './transport';

export type ApiMode = 'mock' | 'http' | 'legacy';

export interface ClientBundle {
  client: WorkbenchClient | LegacyClient;
  mockTransport?: MockTransport;
  mode: ApiMode;
  baseUrl: string;
}

/** VITE_API_MODE: mock（默认，浏览器内契约 fake）| http（/api/v1）| legacy（/api/chat 兼容）。 */
export function resolveApiConfig(env: Partial<ImportMetaEnv>): { mode: ApiMode; baseUrl: string } {
  const mode: ApiMode = env.VITE_API_MODE === 'http' ? 'http' : env.VITE_API_MODE === 'legacy' ? 'legacy' : 'mock';
  const baseUrl = (env.VITE_API_BASE_URL || env.VITE_API_BASE || '').replace(/\/+$/, '');
  return { mode, baseUrl };
}

export function createDefaultClient(): ClientBundle {
  const { mode, baseUrl } = resolveApiConfig(import.meta.env);
  if (mode === 'mock') {
    const transport = new MockTransport();
    return { client: new WorkbenchClient(transport), mockTransport: transport, mode, baseUrl: '' };
  }
  const transport = new HttpTransport(baseUrl);
  if (mode === 'legacy') {
    return { client: new LegacyClient(transport), mode, baseUrl };
  }
  return { client: new WorkbenchClient(transport), mode, baseUrl };
}