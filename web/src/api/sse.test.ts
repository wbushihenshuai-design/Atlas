import { describe, expect, it } from 'vitest';
import { parseSse } from './sse';

function sseResponse(chunks: string[]): Response {
  const encoder = new TextEncoder();
  return new Response(new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

async function collect(response: Response, signal?: AbortSignal) {
  const records = [];
  for await (const record of parseSse(response, signal)) records.push(record);
  return records;
}

describe('parseSse', () => {
  it('解析完整事件：event/data/id', async () => {
    const records = await collect(sseResponse([
      'id: evt_1\nevent: run.output.delta\ndata: {"payload":{"content_delta":"你好"}}\n\n',
    ]));
    expect(records).toEqual([
      { event: 'run.output.delta', data: '{"payload":{"content_delta":"你好"}}', id: 'evt_1' },
    ]);
  });

  it('跨 chunk 拆分与 CRLF 行尾', async () => {
    const records = await collect(sseResponse([
      'id: evt_2\r\nevent: run.star',
      'ted\r\ndata: {"a":1}\r\n\r\nid: evt_3\ndata: second\n\n',
    ]));
    expect(records.map((record) => record.id)).toEqual(['evt_2', 'evt_3']);
    expect(records[0].event).toBe('run.started');
    expect(records[1].event).toBe('message');
  });

  it('多行 data 用换行拼接，注释行忽略', async () => {
    const records = await collect(sseResponse([
      ': heartbeat comment\ndata: line1\ndata: line2\n\n',
    ]));
    expect(records).toHaveLength(1);
    expect(records[0].data).toBe('line1\nline2');
  });

  it('heartbeat 无 id 字段（不推进 Last-Event-ID）', async () => {
    const records = await collect(sseResponse([
      'event: stream.heartbeat\ndata: {"last_committed_seq":4}\n\n',
      'id: evt_9\nevent: run.succeeded\ndata: {}\n\n',
    ]));
    expect(records[0].id).toBeUndefined();
    expect(records[1].id).toBe('evt_9');
  });

  it('流末尾无空行也派发最后一条记录', async () => {
    const records = await collect(sseResponse(['data: tail']));
    expect(records).toEqual([{ event: 'message', data: 'tail' }]);
  });

  it('abort 后停止读取', async () => {
    const controller = new AbortController();
    const encoder = new TextEncoder();
    const response = new Response(new ReadableStream<Uint8Array>({
      start(streamController) {
        streamController.enqueue(encoder.encode('data: first\n\n'));
        // 第二条永不派发：保持流打开，等待 abort。
      },
    }), { status: 200 });
    const records: unknown[] = [];
    const iteration = (async () => {
      for await (const record of parseSse(response, controller.signal)) {
        records.push(record);
        controller.abort();
      }
    })();
    await iteration;
    expect(records).toHaveLength(1);
  });
});