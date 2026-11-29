import { describe, expect, it } from 'vitest';
import { WorkbenchClient } from './client';
import { undoLog } from './mock/fixtures';
import { createMockClient } from './mock/server';
import { normalizeUndoEntries } from './normalize';
import type { ApiTransport } from './transport';

const ENTRY = {
  action_id: 'act_019b0000-0000-7000-8000-00000000a009',
  workspace_id: 'ws_019b0000-0000-7000-8000-000000000002',
  run_id: 'run_019b0000-0000-7000-8000-000000000003',
  kind: 'file.write',
  target: 'reports/release-brief.md',
  before: { revision: 0, sha256: null },
  after: { revision: 1, sha256: 'c'.repeat(64) },
  applied_at: '2026-11-21T10:12:00Z',
  undone: false,
};

function capturingTransport(payload: unknown = {}) {
  const calls: { path: string; init?: RequestInit }[] = [];
  const transport: ApiTransport = {
    async request<T>(path: string, init?: RequestInit): Promise<T> {
      calls.push({ path, init });
      return payload as T;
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

describe('undo 日志 client 方法', () => {
  it('listUndo GET /api/undo，解包 {entries} 信封并保留 newest-first 顺序与快照字段', async () => {
    const { transport, calls } = capturingTransport({ entries: [ENTRY] });
    const client = new WorkbenchClient(transport);
    const entries = await client.listUndo();
    expect(calls[0].path).toBe('/api/undo');
    expect(calls[0].init).toBeUndefined();
    expect(entries).toHaveLength(1);
    expect(entries[0]).toMatchObject({
      action_id: ENTRY.action_id, workspace_id: ENTRY.workspace_id, run_id: ENTRY.run_id,
      kind: 'file.write', target: 'reports/release-brief.md',
      before: { revision: 0, sha256: null },
      after: { revision: 1, sha256: 'c'.repeat(64) },
      applied_at: '2026-11-21T10:12:00Z', undone: false,
    });
  });

  it('裸数组直通，沿用 gateway 给的顺序（不在客户端重排）', async () => {
    const second = { ...ENTRY, action_id: 'act_019b0000-0000-7000-8000-00000000a008', undone: true };
    const { transport } = capturingTransport([ENTRY, second]);
    const client = new WorkbenchClient(transport);
    const entries = await client.listUndo();
    expect(entries.map((entry) => entry.action_id)).toEqual([ENTRY.action_id, second.action_id]);
    expect(entries.map((entry) => entry.undone)).toEqual([false, true]);
  });

  it('异形条目：缺 action_id 丢弃；undone 非布尔→null；缺 kind/target/applied_at 诚实留空', () => {
    const entries = normalizeUndoEntries({
      entries: [
        { kind: 'file.write', target: 'orphan', undone: false },
        { action_id: 'act_1', undone: 'yes', kind: 42, target: null, applied_at: undefined, before: undefined },
        null,
        { action_id: 'act_2' },
      ],
    });
    expect(entries.map((entry) => entry.action_id)).toEqual(['act_1', 'act_2']);
    expect(entries[0]).toMatchObject({
      workspace_id: '', run_id: null, kind: '', target: '', applied_at: '', before: null, after: null, undone: null,
    });
    // 属主未声明 undone 时不能当 false：面板据此 fail-closed 关闭两个方向。
    expect(entries[1].undone).toBeNull();
    expect(normalizeUndoEntries(null)).toEqual([]);
    expect(normalizeUndoEntries({ entries: 'not-array' })).toEqual([]);
  });

  it('undoAction POST /api/undo/{id}/undo，逐段编码 id 且 body 恰为 {}', async () => {
    const { transport, calls } = capturingTransport({});
    const client = new WorkbenchClient(transport);
    await client.undoAction('act/019b a001');
    expect(calls[0].path).toBe('/api/undo/act%2F019b%20a001/undo');
    const init = calls[0].init!;
    expect(init.method).toBe('POST');
    expect((init.headers as Record<string, string>)['Content-Type']).toBe('application/json');
    expect(JSON.parse(String(init.body))).toEqual({});
  });

  it('redoAction POST /api/undo/{id}/redo', async () => {
    const { transport, calls } = capturingTransport({});
    const client = new WorkbenchClient(transport);
    await client.redoAction(ENTRY.action_id);
    expect(calls[0].path).toBe(`/api/undo/${ENTRY.action_id}/redo`);
    expect(calls[0].init!.method).toBe('POST');
  });
});

describe('undo mock 传输路由', () => {
  it('GET /api/undo 回 fixture 的 newest-first 清单', async () => {
    const { client } = createMockClient(4, 10);
    const entries = await client.listUndo();
    expect(entries.map((entry) => entry.action_id)).toEqual(undoLog.map((entry) => entry.action_id));
    expect(entries.map((entry) => entry.undone)).toEqual(undoLog.map((entry) => entry.undone));
    // applied_at 降序（真实 gateway 的排序约定）
    const times = entries.map((entry) => entry.applied_at);
    expect([...times].sort().reverse()).toEqual(times);
  });

  it('undo 翻转 undone 但不改写 applied_at / 顺序；redo 再翻回来', async () => {
    const { client } = createMockClient(4, 10);
    const target = undoLog[0];
    expect(target.undone).toBe(false);

    await client.undoAction(target.action_id);
    const undone = await client.listUndo();
    expect(undone[0]).toMatchObject({ action_id: target.action_id, undone: true, applied_at: target.applied_at });
    expect(undone.map((entry) => entry.action_id)).toEqual(undoLog.map((entry) => entry.action_id));

    await client.redoAction(target.action_id);
    const redone = await client.listUndo();
    expect(redone[0]).toMatchObject({ action_id: target.action_id, undone: false, applied_at: target.applied_at });
  });

  it('方向重复按冲突拒绝（409），未知 action_id 404', async () => {
    const { client } = createMockClient(4, 10);
    const undoneEntry = undoLog.find((entry) => entry.undone === true)!;
    const appliedEntry = undoLog.find((entry) => entry.undone === false)!;

    await expect(client.undoAction(undoneEntry.action_id))
      .rejects.toMatchObject({ status: 409, contract: { code: 'CONFLICT' } });
    await expect(client.redoAction(appliedEntry.action_id))
      .rejects.toMatchObject({ status: 409, contract: { code: 'CONFLICT' } });
    await expect(client.undoAction('act_missing'))
      .rejects.toMatchObject({ status: 404, contract: { code: 'NOT_FOUND' } });
    await expect(client.redoAction('act_missing'))
      .rejects.toMatchObject({ status: 404, contract: { code: 'NOT_FOUND' } });
  });
});