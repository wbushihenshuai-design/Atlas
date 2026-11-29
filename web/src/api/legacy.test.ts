import { describe, expect, it } from 'vitest';
import { LegacyClient } from './legacy';
import type { LegacyDoneStats } from './legacy';
import { FakeLegacyTransport } from './mock/legacy';
import type { LegacyScenario } from './mock/legacy';
import type { ApiTransport } from './transport';
import type { OutputDeltaPayload, RunEvent, StreamConnection, TerminalPayload, ToolCallPayload, ToolResultPayload } from './types';

function collector() {
  const sessions: string[] = [];
  const events: RunEvent[] = [];
  const connections: StreamConnection[] = [];
  const errors: Error[] = [];
  const dones: LegacyDoneStats[] = [];
  return {
    sessions, events, connections, errors, dones,
    handlers: {
      onSession: (sid: string) => { sessions.push(sid); },
      onEvent: (event: RunEvent) => { events.push(event); },
      onConnection: (connection: StreamConnection) => { connections.push(connection); },
      onError: (error: Error) => { errors.push(error); },
      onDone: (stats: LegacyDoneStats) => { dones.push(stats); },
    },
  };
}

function setup(scenario: LegacyScenario = 'ok') {
  const transport = new FakeLegacyTransport();
  transport.scenario = scenario;
  const client = new LegacyClient(transport);
  const c = collector();
  const controller = new AbortController();
  return { transport, client, c, controller };
}

const text = (events: RunEvent[]) => events
  .filter((event) => event.type === 'run.output.delta')
  .map((event) => (event.payload as OutputDeltaPayload).content_delta)
  .join('');

describe('LegacyClient（/api/chat 兼容模式）', () => {
  it('ok：session/delta/done 映射为本地投影，done 后服务端历史为准', async () => {
    const { transport, client, c, controller } = setup();
    await client.streamChat({ sessionId: 's_0123456789ab', message: '你好 legacy' }, c.handlers, controller.signal);
    expect(c.sessions).toEqual(['s_0123456789ab']);
    expect(text(c.events)).toBe('legacy 正文第一段。legacy 正文第二段。');
    expect(c.events.at(-1)?.type).toBe('run.succeeded');
    expect(c.dones).toHaveLength(1);
    expect(c.errors).toHaveLength(0);
    expect(transport.chatRequests).toHaveLength(1);
    expect(c.connections.map((connection) => connection.state)).toEqual(['connecting', 'open', 'closed']);
    // 投影信封：transient + evt_legacy 前缀，不冒充服务端 durable 事件。
    expect(c.events.every((event) => event.persistence === 'transient')).toBe(true);
    expect(c.events.every((event) => event.event_id.startsWith('evt_legacy_'))).toBe(true);
  });

  it('tool：tool_call/tool_result 投影保留 call_id 配对与 text，effect=unknown', async () => {
    const { client, c, controller } = setup('tool');
    await client.streamChat({ message: '列目录' }, c.handlers, controller.signal);
    const call = c.events.find((event) => event.type === 'run.tool.call');
    const result = c.events.find((event) => event.type === 'run.tool.result');
    expect((call?.payload as ToolCallPayload).call_id).toBe('call_legacy_1');
    expect((call?.payload as ToolCallPayload).arguments).toEqual({ path: '.' });
    const resultPayload = result?.payload as ToolResultPayload;
    expect(resultPayload.call_id).toBe('call_legacy_1');
    expect(resultPayload.result.text).toBe('README.md\nsrc/');
    expect(resultPayload.result.effect.outcome).toBe('unknown');
    expect(resultPayload.result.artifacts).toEqual([]);
  });

  it('fail：error 先到 → run.failed；随后的 done 不复制 succeeded 含混语义', async () => {
    const { client, c, controller } = setup('fail');
    await client.streamChat({ message: '触发失败' }, c.handlers, controller.signal);
    const terminal = c.events.at(-1);
    expect(terminal?.type).toBe('run.failed');
    expect((terminal?.payload as TerminalPayload).error?.message).toBe('[llm] 上游不可用');
    expect(c.events.some((event) => event.type === 'run.succeeded')).toBe(false);
    expect(c.dones).toHaveLength(1);
  });

  it('compact：映射 run.compacted 摘要', async () => {
    const { client, c, controller } = setup('compact');
    await client.streamChat({ message: '长会话' }, c.handlers, controller.signal);
    const compact = c.events.find((event) => event.type === 'run.compacted');
    expect((compact?.payload as { summary: string }).summary).toBe('legacy 摘要');
  });

  it('drop：done 前中断 → 报错且不自动重连（POST 非幂等）', async () => {
    const { transport, client, c, controller } = setup('drop');
    await client.streamChat({ message: '中断场景' }, c.handlers, controller.signal);
    expect(c.errors).toHaveLength(1);
    expect(c.errors[0].message).toContain('不自动重连');
    expect(transport.chatRequests).toHaveLength(1);
    expect(c.events.some((event) => event.type === 'run.succeeded')).toBe(false);
  });

  it('空 message：legacy 返回 200 JSON {error}，原样透出', async () => {
    const { client, c, controller } = setup();
    await client.streamChat({ message: '  ' }, c.handlers, controller.signal);
    expect(c.errors).toHaveLength(1);
    expect(c.errors[0].message).toBe('message 为空');
  });

  it('忽略 reasoning/run 等非契约事件，reasoning 永不外显', async () => {
    const encoder = new TextEncoder();
    const transport: ApiTransport = {
      request: async () => { throw new Error('unused'); },
      requestText: async () => { throw new Error('unused'); },
      stream: async () => new Response(new ReadableStream<Uint8Array>({
        start(streamController) {
          streamController.enqueue(encoder.encode('event: session\ndata: {"session_id":"s_0123456789ab"}\n\n'));
          streamController.enqueue(encoder.encode('event: reasoning\ndata: {"reasoning_content":"内部思维"}\n\n'));
          streamController.enqueue(encoder.encode('event: run\ndata: {"run_id":"run_m1"}\n\n'));
          streamController.enqueue(encoder.encode('event: delta\ndata: {"text":"正文"}\n\n'));
          streamController.enqueue(encoder.encode('event: done\ndata: {"session_id":"s_0123456789ab"}\n\n'));
          streamController.close();
        },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } }),
    };
    const client = new LegacyClient(transport);
    const c = collector();
    await client.streamChat({ message: 'hi' }, c.handlers, new AbortController().signal);
    expect(c.events.map((event) => event.type)).toEqual(['run.output.delta', 'run.succeeded']);
    expect(JSON.stringify(c.events)).not.toContain('内部思维');
  });

  it('legacy 投影：/status、/api/config、/api/tools、/api/memory/search', async () => {
    const { client } = setup();
    const status = await client.getStatus();
    expect(status.schema_version).toBe('legacy');
    expect(status.replay_window_seconds).toBe(0);
    expect(status.feature_flags['reasoning.raw_internal']).toBe(false);
    const models = await client.listModels();
    expect(models).toHaveLength(1);
    expect(models[0]).toMatchObject({ name: 'legacy-chat', provider: 'legacy', available: true, reasoning_efforts: ['high'] });
    const tools = await client.listTools();
    expect(tools.map((tool) => tool.name)).toEqual(['read_file', 'list_dir']);
    const memory = await client.searchMemory('发布');
    expect(memory.hits).toEqual(['legacy 记忆：发布前要跑测试']);
  });
});