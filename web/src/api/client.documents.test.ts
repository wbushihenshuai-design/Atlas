import { describe, expect, it } from 'vitest';
import { WorkbenchClient, WORKSPACE_ID } from './client';
import type { ApiTransport } from './transport';

function capturingTransport() {
  const calls: { path: string; init?: RequestInit }[] = [];
  const transport: ApiTransport = {
    async request<T>(path: string, init?: RequestInit): Promise<T> {
      calls.push({ path, init });
      return {
        path: 'documents/brief.docx',
        artifact: {
          artifact_id: 'art_019b0000-0000-7000-8000-000000000301',
          workspace_id: WORKSPACE_ID,
          uri: 'artifact://art_019b0000-0000-7000-8000-000000000301',
          media_type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
          size_bytes: 14800, sha256: '1'.repeat(64), revision: 1,
          created_by_run_id: 'run_x', created_at: '2026-01-01T00:00:00Z',
        },
        preview: {
          artifact_id: 'art_019b0000-0000-7000-8000-000000000301',
          workspace_id: WORKSPACE_ID,
          media_type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
          sha256: '1'.repeat(64), revision: 1, size_bytes: 14800, kind: 'docx',
          page_count: null, slide_count: null, sheets: [],
          requires_libreoffice_for_visual_preview: true,
          authorization: 'signed_expiring_single_use_grant_required',
        },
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

describe('generateDocument 写入审计上下文（P15）', () => {
  it('POST 携带 X-Workspace-ID / X-Run-ID / X-Request-ID 与 JSON body', async () => {
    const { transport, calls } = capturingTransport();
    const client = new WorkbenchClient(transport);
    const brief = { title: '发布简报', summary: '检查构建与测试。' };
    const data = { table: { headers: ['检查项', '状态'], rows: [['构建', '通过']] } };
    const result = await client.generateDocument('docx', brief, data, 'documents/release.docx');
    expect(calls[0].path).toBe('/internal/v1/documents/generate');
    const init = calls[0].init!;
    expect(init.method).toBe('POST');
    const headers = init.headers as Record<string, string>;
    expect(headers['Content-Type']).toBe('application/json');
    expect(headers['X-Workspace-ID']).toBe(WORKSPACE_ID);
    expect(headers['X-Run-ID']).toMatch(/^run_/);
    expect(headers['X-Request-ID']).toMatch(/^req_/);
    expect(JSON.parse(String(init.body))).toEqual({ kind: 'docx', brief, data, path: 'documents/release.docx' });
    expect(result.artifact.sha256).toBe('1'.repeat(64));
    expect(result.preview.authorization).toBe('signed_expiring_single_use_grant_required');
  });

  it('path 缺省时不发送 path 字段（服务端默认路径）', async () => {
    const { transport, calls } = capturingTransport();
    const client = new WorkbenchClient(transport);
    await client.generateDocument('xlsx', { title: '数据表', summary: '' }, {});
    const body = JSON.parse(String(calls[0].init!.body)) as Record<string, unknown>;
    expect(body.kind).toBe('xlsx');
    expect('path' in body).toBe(false);
  });
});
