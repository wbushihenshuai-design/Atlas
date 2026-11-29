import { describe, expect, it } from 'vitest';
import { WorkbenchClient } from './client';
import { APPROVAL_ID, SESSION_ID } from './mock/fixtures';
import { createMockClient } from './mock/server';
import { ApiError } from './transport';
import type { ApiTransport } from './transport';
import type { RunEvent, RunResult, StreamConnection, TerminalPayload } from './types';

function collector() {
  const events: RunEvent[] = [];
  const connections: StreamConnection[] = [];
  const snapshots: RunResult[] = [];
  const errors: Error[] = [];
  return {
    events, connections, snapshots, errors,
    handlers: {
      onEvent: (event: RunEvent) => { events.push(event); },
      onSnapshot: (snapshot: RunResult) => { snapshots.push(snapshot); },
      onConnection: (connection: StreamConnection) => { connections.push(connection); },
      onError: (error: Error) => { errors.push(error); },
    },
  };
}

async function waitFor(predicate: () => boolean, timeoutMs = 6000): Promise<void> {
  const start = Date.now();
  while (!predicate()) {
    if (Date.now() - start > timeoutMs) throw new Error('waitFor 超时');
    await new Promise((resolve) => setTimeout(resolve, 8));
  }
}

const input = { sessionId: SESSION_ID, message: '生成发布简报', model: 'fake-chat', reasoning: 'medium' as const };

describe('WorkbenchClient + MockTransport（契约 SSE）', () => {
  it('全链路：创建 run → 审批 → 批准 → 终态；断线按 Last-Event-ID 重连且去重', async () => {
    const { client, transport } = createMockClient(4, 10);
    const c = collector();
    const created = await client.createRun(input);
    const controller = new AbortController();
    const streaming = client.streamRunEvents(created.run_id, c.handlers, controller.signal);
    await waitFor(() => c.events.some((event) => event.type === 'run.approval.required'));
    await client.approve(APPROVAL_ID);
    await streaming;

    const types = c.events.map((event) => event.type);
    expect(types).toContain('run.tool.call');
    expect(types).toContain('run.tool.result');
    expect(types).toContain('run.compacted');
    expect(types.at(-1)).toBe('run.succeeded');
    expect(c.errors).toHaveLength(0);

    // durable seq 连续递增，event_id 去重（重连不重复投递）。
    const durable = c.events.filter((event) => event.persistence === 'durable');
    expect(durable.map((event) => event.seq)).toEqual(Array.from({ length: durable.length }, (_, index) => index + 1));
    expect(new Set(c.events.map((event) => event.event_id)).size).toBe(c.events.length);

    // mock 在 seq3 后模拟断线：第二次连接必须带 Last-Event-ID 与一致的 after_seq。
    expect(transport.eventRequests.length).toBeGreaterThanOrEqual(2);
    expect(transport.eventRequests[1].lastEventId).toBe(durable[2].event_id);
    expect(transport.eventRequests[1].afterSeq).toBe('3');
    expect(c.connections.at(-1)?.state).toBe('closed');
    controller.abort();
  });

  it('410 REPLAY_EXPIRED：读快照后按 after_seq=last_seq 恢复，不从 0 盲放', async () => {
    const { client, transport } = createMockClient(4, 10);
    const c = collector();
    const created = await client.createRun(input);
    transport.expireReplayBefore(created.run_id, 5);
    const controller = new AbortController();
    const streaming = client.streamRunEvents(created.run_id, c.handlers, controller.signal);
    await waitFor(() => c.snapshots.length > 0);
    expect(c.snapshots[0].last_seq).toBe(5);
    expect(c.snapshots[0].state).toBe('waiting_approval');
    await waitFor(() => transport.eventRequests.length >= 2);
    expect(transport.eventRequests[1].afterSeq).toBe('5');
    expect(transport.eventRequests[1].lastEventId).toBeNull();
    await client.approve(APPROVAL_ID);
    await streaming;
    expect(c.events.every((event) => event.seq > 5)).toBe(true);
    expect(c.events.at(-1)?.type).toBe('run.succeeded');
    controller.abort();
  });

  it('stream.backpressure：立即按 Last-Event-ID 重连，不重复事件', async () => {
    const { client, transport } = createMockClient(4, 10);
    const c = collector();
    const created = await client.createRun(input);
    transport.simulateBackpressure(created.run_id);
    const controller = new AbortController();
    const streaming = client.streamRunEvents(created.run_id, c.handlers, controller.signal);
    await waitFor(() => c.events.some((event) => event.type === 'stream.backpressure'));
    await waitFor(() => c.events.some((event) => event.type === 'run.approval.required'));
    const seq2 = c.events.find((event) => event.seq === 2);
    expect(transport.eventRequests[1].lastEventId).toBe(seq2?.event_id);
    expect(c.connections.some((connection) => connection.message?.includes('背压'))).toBe(true);
    await client.approve(APPROVAL_ID);
    await streaming;
    expect(c.events.filter((event) => event.type === 'stream.backpressure')).toHaveLength(1);
    expect(new Set(c.events.map((event) => event.event_id)).size).toBe(c.events.length);
    expect(c.events.at(-1)?.type).toBe('run.succeeded');
    controller.abort();
  });

  it('取消：cancel_requested → cancelled；终态后再取消返回 409 RUN_NOT_CANCELLABLE', async () => {
    const { client } = createMockClient(4, 10);
    const c = collector();
    const created = await client.createRun(input);
    const controller = new AbortController();
    const streaming = client.streamRunEvents(created.run_id, c.handlers, controller.signal);
    await waitFor(() => c.events.some((event) => event.type === 'run.approval.required'));
    await client.cancelRun(created.run_id, '测试停止');
    await streaming;
    expect(c.events.map((event) => event.type)).toContain('run.cancel_requested');
    expect(c.events.at(-1)?.type).toBe('run.cancelled');
    const error = await client.cancelRun(created.run_id).catch((reason: unknown) => reason);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).contract.code).toBe('RUN_NOT_CANCELLABLE');
    controller.abort();
  });

  it('heartbeat 是 transient：不推进 last_seq，也不写 Last-Event-ID', async () => {
    const { client } = createMockClient(4, 10);
    const c = collector();
    const created = await client.createRun(input);
    const controller = new AbortController();
    const streaming = client.streamRunEvents(created.run_id, c.handlers, controller.signal);
    await waitFor(() => c.events.some((event) => event.type === 'stream.heartbeat'), 5000);
    const heartbeats = c.events.filter((event) => event.type === 'stream.heartbeat');
    expect(heartbeats.every((event) => event.persistence === 'transient')).toBe(true);
    // heartbeat 携带的游标 = 最后 durable seq（5），且不触发新的重连。
    expect(heartbeats.every((event) => (event.payload as { last_committed_seq: number }).last_committed_seq === 5)).toBe(true);
    const durable = c.events.filter((event) => event.persistence === 'durable');
    expect(durable.at(-1)?.seq).toBe(5);
    controller.abort();
    await streaming;
    expect(c.connections.at(-1)?.state).toBe('closed');
    expect(c.connections.at(-1)?.last_seq).toBe(5);
  });

  it('[fail] 场景：run.failed 携带结构化错误', async () => {
    const { client } = createMockClient(4, 10);
    const c = collector();
    const created = await client.createRun({ ...input, message: '[fail] 上游故障' });
    const controller = new AbortController();
    await client.streamRunEvents(created.run_id, c.handlers, controller.signal);
    const terminal = c.events.at(-1);
    expect(terminal?.type).toBe('run.failed');
    expect((terminal?.payload as TerminalPayload).error?.code).toBe('UPSTREAM_UNAVAILABLE');
    controller.abort();
  });

  it('子 run：POST children 保留 parent_run_id，快照可读', async () => {
    const { client } = createMockClient(4, 10);
    const parent = await client.createRun(input);
    const child = await client.createRun({ ...input, message: '核对发布清单', parentRunId: parent.run_id });
    const result = await client.getRun(child.run_id);
    expect(result.parent_run_id).toBe(parent.run_id);
    expect(result.session_id).toBe(SESSION_ID);
  });

  it('拒绝更高 schema_version（SCHEMA_VERSION_UNSUPPORTED，不重试）', async () => {
    const badEvent = {
      event_id: 'evt_x', request_id: 'req_x', workspace_id: 'ws_x', principal_id: 'usr_x',
      run_id: 'run_x', parent_run_id: null, seq: 1, type: 'run.started', schema_version: 2,
      occurred_at: new Date().toISOString(), producer: 'run', persistence: 'durable', payload: {},
    };
    let streamCalls = 0;
    const transport: ApiTransport = {
      request: async () => { throw new Error('不应调用'); },
      requestText: async () => { throw new Error('不应调用'); },
      stream: async () => {
        streamCalls += 1;
        return new Response(`id: evt_x\nevent: run.started\ndata: ${JSON.stringify(badEvent)}\n\n`, {
          status: 200, headers: { 'Content-Type': 'text/event-stream' },
        });
      },
    };
    const client = new WorkbenchClient(transport, 10);
    const c = collector();
    await client.streamRunEvents('run_x', c.handlers, new AbortController().signal);
    expect(c.errors).toHaveLength(1);
    expect((c.errors[0] as ApiError).contract.code).toBe('SCHEMA_VERSION_UNSUPPORTED');
    expect(streamCalls).toBe(1);
  });
});