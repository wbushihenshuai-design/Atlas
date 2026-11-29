import { describe, expect, it } from 'vitest';
import { WorkbenchClient } from './client';
import { createMockClient } from './mock/server';
import { normalizeTerminalRead, normalizeTerminalSession } from './normalize';
import type { ApiTransport } from './transport';

/**
 * 终端面是**契约假设**（backend terminal HTTP face 尚未接线；路径/DTO 见 types.ts
 * TerminalSession 与 web/README.md「终端（契约假设）」）。这里用进程内 MockTransport
 * 钉住 client 与 mock 对同一份契约的理解：游标语义、增量/快照二选一、关闭后 404。
 */
describe('终端契约面（WorkbenchClient ⇄ MockTransport，契约假设）', () => {
  it('新建 → 尾部快照 → 写入后按游标增量读取 → 关闭后读取 404', async () => {
    const { client } = createMockClient(4, 10);
    const session = await client.terminalCreate();
    expect(session.session_id).toMatch(/^term_/);
    expect(session.shell).toBe('mock-shell');
    expect(session.state).toBe('running');

    // cursor 缺省 = 尾部快照（完整窗口内文本），next_cursor 指向快照末尾。
    const snapshot = await client.terminalRead(session.session_id);
    expect(snapshot.output).toContain('[mock] 终端会话已创建');
    expect(snapshot.next_cursor).toBe(snapshot.output.length);

    await client.terminalWrite(session.session_id, 'echo hello\n');
    // cursor=N 只返回新增输出：面板据此追加，而不是把整段快照再接一遍。
    const delta = await client.terminalRead(session.session_id, snapshot.next_cursor);
    expect(delta.output).toContain('$ echo hello');
    expect(delta.output).toContain('[mock] 未执行真实 shell：echo hello');
    expect(delta.output).not.toContain('终端会话已创建');
    expect(delta.next_cursor).toBe((snapshot.next_cursor ?? 0) + delta.output.length);

    await client.terminalClose(session.session_id);
    await expect(client.terminalRead(session.session_id)).rejects.toMatchObject({
      status: 404,
      contract: { code: 'NOT_FOUND' },
    });
  });

  it('write 语义：exit 结束后会话状态 exited + 退出码；再写入 409', async () => {
    const { client } = createMockClient(4, 10);
    const session = await client.terminalCreate();
    await client.terminalWrite(session.session_id, 'exit');

    const tail = await client.terminalRead(session.session_id);
    expect(tail.state).toBe('exited');
    expect(tail.exited).toBe(true);
    expect(tail.exit_code).toBe(0);

    await expect(client.terminalWrite(session.session_id, 'ls')).rejects.toMatchObject({
      status: 409,
      contract: { code: 'CONFLICT' },
    });
  });

  it('新建响应缺 session_id = 契约不符：client 拒绝，不拿空 id 拼后续路径', async () => {
    const transport: ApiTransport = {
      request: async <T,>() => ({ state: 'running' }) as T,
      requestText: async () => '',
      stream: async () => new Response(null),
    };
    const client = new WorkbenchClient(transport);
    await expect(client.terminalCreate()).rejects.toThrow(/session_id/);
  });

  it('normalize：缺字段一律落空/null，不伪造 session_id、游标或退出码', () => {
    expect(normalizeTerminalSession({ state: 'running' })).toEqual({
      session_id: '', workspace_id: '', shell: '', state: 'running', created_at: null,
    });
    expect(normalizeTerminalSession('非对象 payload')).toEqual({
      session_id: '', workspace_id: '', shell: '', state: '', created_at: null,
    });

    const read = normalizeTerminalRead({ output: 42, next_cursor: 'nope', exited: 'yes', exit_code: Number.NaN });
    expect(read.output).toBe('');
    expect(read.next_cursor).toBeNull();
    expect(read.exited).toBeNull();
    expect(read.exit_code).toBeNull();
  });
});