import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import App from './App';
import { WorkbenchClient } from './api/client';
import { LegacyClient } from './api/legacy';
import { FakeLegacyTransport } from './api/mock/legacy';
import { MockTransport } from './api/mock/server';
import { ApiError } from './api/transport';
import { EventTimeline } from './components/EventTimeline';
import type { ApiTransport } from './api/transport';
import type { RunEvent, RunEventType, RunResult, RunSpec } from './api/types';

/**
 * 会话面板的接线测试：这里断言的是「chat 面板真的把 createRun/事件流/终态说清楚了」，
 * 不是 mock 的内部实现。createRun 的 spec 用录制型 transport 截获，事件仍走真实 SSE 字节。
 */
function harness(options: { failRun?: boolean; blankHistory?: boolean } = {}) {
  const mock = new MockTransport(4);
  const specs: RunSpec[] = [];
  const transport: ApiTransport = {
    async request<T>(path: string, init: RequestInit = {}): Promise<T> {
      const method = (init.method ?? 'GET').toUpperCase();
      if (options.blankHistory && method === 'GET' && /^\/api\/sessions\/[^/]+\/messages$/.test(path)) {
        return [] as T;
      }
      if (method === 'POST' && path === '/api/v1/runs') {
        if (options.failRun) {
          throw new ApiError(503, {
            code: 'UPSTREAM_UNAVAILABLE', message: 'run 属主不可用',
            retryable: true, request_id: 'req_019b0000-0000-7000-8000-0000000000f1',
          });
        }
        specs.push(JSON.parse(String(init.body)) as RunSpec);
      }
      return mock.request<T>(path, init);
    },
    requestText: (path: string, init: RequestInit = {}) => mock.requestText(path, init),
    stream: (path: string, init: RequestInit = {}) => mock.stream(path, init),
  };
  const client = new WorkbenchClient(transport, 10);
  render(<App client={client} mockTransport={mock} mode="mock" />);
  return { mock, specs, client };
}

async function sendChat(text: string) {
  const user = userEvent.setup();
  // 会话标题同时出现在侧栏与顶栏，用 findAllByText 等 bootstrap 落地。
  await screen.findAllByText('发布前检查与简报');
  // 注意：user-event 把 `[` 当物理键描述符，字面量方括号要写成 `[[`（如 [[fail]）。
  await user.type(screen.getByLabelText('给 Atlas 发送任务'), text);
  await user.click(screen.getByRole('button', { name: '发送任务' }));
  return user;
}

function currentReply(): string | null | undefined {
  return document.querySelector('.current-response .message-text')?.textContent;
}

describe('会话面板（/api/v1 runs + durable 事件时间线）', () => {
  it('空态 → 发送 → 流式正文与时间线按 seq 呈现 queued/delta/tool.call', async () => {
    harness();
    // 会话历史先如实渲染（chat 面板本身），再发起新的 run。
    expect(await screen.findByText('帮我检查发布准备情况，并生成一份可以分享的简报。')).toBeInTheDocument();
    expect(screen.getByText('我会先梳理构建、测试与预览产物，再把需要人工确认的高风险操作单独列出。')).toBeInTheDocument();
    await sendChat('生成发布简报');

    // run.queued 先到：状态徽标说「排队中」，时间线说「已进入队列」。
    await screen.findByText('排队中', {}, { timeout: 6000 });
    expect(screen.getByText('已进入队列')).toBeInTheDocument();
    expect(screen.getByText('run.queued')).toBeInTheDocument();

    // 流式正文：同时出现在实时回复气泡与 run.output.delta 的事件详情里。
    const streamed = await screen.findAllByText(/我已收到任务，先检查工作区/, {}, { timeout: 6000 });
    expect(streamed.length).toBeGreaterThan(0);
    expect(streamed.some((node) => node.closest('.current-response'))).toBe(true);
    expect(screen.getByText('run.output.delta')).toBeInTheDocument();

    // 工具调用悬挂在审批上：时间线如实给出 tool.call + approval.required。
    await screen.findByText('run.tool.call', {}, { timeout: 6000 });
    await screen.findByText('run.approval.required', {}, { timeout: 6000 });
    expect(screen.getByText(/call_id call_019b0000/)).toBeInTheDocument();

    // durable/transient 逐事件标注，头部给出两种计数。
    expect(screen.getByText(/\d+ durable · \d+ transient/)).toBeInTheDocument();
    expect(screen.getAllByText('durable').length).toBeGreaterThan(0);
    expect(screen.getByText('#1')).toBeInTheDocument();
  });

  it('空会话：如实显示「从一项具体任务开始」，不伪造历史消息', async () => {
    harness({ blankHistory: true });
    expect(await screen.findByText('从一项具体任务开始')).toBeInTheDocument();
    expect(screen.queryByText('帮我检查发布准备情况，并生成一份可以分享的简报。')).toBeNull();
    expect(screen.queryByText('流式事件时间线')).toBeNull();
    expect(screen.queryByText(/正在读取会话与契约能力/)).toBeNull();
  });

  it('chat sends createRun with context.session_history + context.memory_recall，只带新 user turn', async () => {
    const { specs } = harness();
    await sendChat('继续刚才的话题');
    await waitFor(() => expect(specs).toHaveLength(1));
    const spec = specs[0];
    expect(spec.feature_flags['context.session_history']).toBe(true);
    expect(spec.feature_flags['context.memory_recall']).toBe(true);
    // 历史由 run 属主从会话存储重建；客户端不重发历史，也不伪造 assistant turn。
    expect(spec.messages).toEqual([{ role: 'user', content: '继续刚才的话题' }]);
    expect(spec.session_id).toBeTruthy();
    expect(spec.run_id).toMatch(/^run_/);
  });

  it('mock run 往返：审批 → run.succeeded，气泡正文等于服务端快照，durable seq 单调', async () => {
    const { specs, mock } = harness();
    const user = await sendChat('生成发布简报');
    const dialog = await screen.findByRole('dialog', {}, { timeout: 6000 });
    await user.click(within(dialog).getByRole('button', { name: /批准并继续/ }));

    await screen.findByText('已完成', {}, { timeout: 6000 });
    const snapshot = await mock.request<RunResult>(`/api/v1/runs/${specs[0].run_id}`);
    expect(snapshot.state).toBe('succeeded');

    // 气泡 = 属主提交的最终正文（run.message.completed 自愈过），不是拼出来的副本。
    await waitFor(() => expect(currentReply()).toBe(snapshot.output.content));
    expect(currentReply()).toContain('简报和预览已生成');

    // 终态事件把 state/last_seq 写清楚，且 durable seq 按升序排列。
    expect(screen.getByText(/state=succeeded · last_seq=\d+ · 无错误/)).toBeInTheDocument();
    const seqs = [...document.querySelectorAll('.event-seq')].map((node) => Number(node.textContent?.replace('#', '')));
    expect(seqs.length).toBeGreaterThan(1);
    expect(seqs).toEqual([...seqs].sort((left, right) => left - right));
    for (const type of ['run.queued', 'run.started', 'run.tool.call', 'run.approval.required', 'run.tool.result', 'run.compacted', 'run.succeeded']) {
      expect(screen.getByText(type)).toBeInTheDocument();
    }
  });

  it('错误态：run.failed 原地展示 code：message，不把失败渲染成已完成', async () => {
    harness();
    await sendChat('触发 mock 失败 [[fail]');

    await screen.findByText('失败', {}, { timeout: 6000 });
    expect(await screen.findByText(/run 错误 · UPSTREAM_UNAVAILABLE：mock 上游按场景标记失败/)).toBeInTheDocument();
    expect(screen.getByText('run.failed')).toBeInTheDocument();
    expect(screen.getByText(/state=failed · last_seq=\d+ · UPSTREAM_UNAVAILABLE：/)).toBeInTheDocument();
    expect(screen.queryByText('已完成')).toBeNull();
    expect(screen.queryByText('运行完成')).toBeNull();
  });

  it('错误态：createRun 失败 → 无事件、无假正文，空态文案直说 run 失败', async () => {
    harness({ failRun: true });
    await sendChat('创建失败的 run');

    await screen.findByText('失败', {}, { timeout: 6000 });
    expect(await screen.findByText(/run 错误 · 创建 run 失败：run 属主不可用/)).toBeInTheDocument();
    // 没有事件就不渲染时间线；没有正文就直说没有正文，不写「正在建立 run」。
    expect(screen.queryByText('流式事件时间线')).toBeNull();
    expect(currentReply()).toBe('run 失败，没有产生正文。');
    expect(screen.queryByText(/正在建立 run 与事件流/)).toBeNull();
  });

  it('加载态：会话未返回时只显示读取中，不渲染假消息或空态', () => {
    const pending: ApiTransport = {
      request<T>(): Promise<T> { return new Promise<T>(() => undefined); },
      async requestText(): Promise<string> { return ''; },
      async stream(): Promise<Response> { return new Response(''); },
    };
    render(<App client={new WorkbenchClient(pending)} mode="mock" />);
    expect(screen.getByText('正在读取会话与契约能力…')).toBeInTheDocument();
    expect(screen.queryByText('从一项具体任务开始')).toBeNull();
  });

  it('legacy 态：流中断报错，时间线标注本地投影、不做 durable 声明', async () => {
    const transport = new FakeLegacyTransport();
    transport.scenario = 'drop';
    render(<App client={new LegacyClient(transport)} mode="legacy" />);
    const user = userEvent.setup();
    await screen.findByText('legacy 会话');
    await user.type(screen.getByLabelText('给 Atlas 发送任务'), '触发中断');
    await user.click(screen.getByRole('button', { name: '发送任务' }));

    expect(await screen.findByText(/legacy 事件流错误 · legacy 事件流在 done 前中断/)).toBeInTheDocument();
    expect(screen.getByText('legacy 本地投影 · 无重放')).toBeInTheDocument();
    expect(screen.queryByText(/\d+ durable/)).toBeNull();
    expect(screen.queryByText('已完成')).toBeNull();
  });
});

describe('EventTimeline（durable 事件的诚实渲染）', () => {
  const base = {
    request_id: 'req_019b0000-0000-7000-8000-000000000001',
    workspace_id: 'ws_019b0000-0000-7000-8000-000000000002',
    principal_id: 'usr_019b0000-0000-7000-8000-000000000005',
    run_id: 'run_019b0000-0000-7000-8000-0000000000a1',
    parent_run_id: null,
    schema_version: 1 as const,
    occurred_at: '2026-11-22T10:00:00Z',
    producer: 'run' as const,
  };
  function event(seq: number, type: RunEventType, payload: RunEvent['payload'], persistence: 'durable' | 'transient'): RunEvent {
    return { ...base, event_id: `evt_test_${persistence}_${seq}`, seq, type, payload, persistence };
  }

  it('逐事件标注 durable/transient，头部计数分开', () => {
    render(<EventTimeline events={[
      event(1, 'run.queued', {}, 'durable'),
      event(2, 'stream.heartbeat', { last_committed_seq: 1, server_time: '2026-11-22T10:00:01Z' }, 'transient'),
    ]} />);
    expect(screen.getByText('1 durable · 1 transient')).toBeInTheDocument();
    expect(screen.getByText('durable')).toBeInTheDocument();
    expect(screen.getByText('transient')).toBeInTheDocument();
    // heartbeat 是 transient：详情直说它不推进 Last-Event-ID。
    expect(screen.getByText(/不推进 Last-Event-ID/)).toBeInTheDocument();
  });

  it('durable seq 有缺口时如实标注，不假装连续', () => {
    render(<EventTimeline events={[
      event(1, 'run.queued', {}, 'durable'),
      event(9, 'run.succeeded', { state: 'succeeded', last_seq: 9, error: null }, 'durable'),
    ]} />);
    expect(screen.getByText(/durable seq 缺口：1→9/)).toBeInTheDocument();
    expect(screen.getByText('2 durable · 0 transient')).toBeInTheDocument();
  });

  it('legacy 投影没有重放游标：不渲染 durable 计数与缺口提示', () => {
    render(<EventTimeline legacy events={[
      event(1, 'run.output.delta', { message_id: 'legacy_1', content_delta: '正文', reasoning_content_delta: '', attempt: 1 }, 'transient'),
      event(3, 'run.failed', {
        state: 'failed', last_seq: 3,
        error: { code: 'INTERNAL', message: '上游不可用', retryable: false, request_id: base.request_id },
      }, 'transient'),
    ]} />);
    expect(screen.getByText('legacy 本地投影 · 无重放')).toBeInTheDocument();
    expect(screen.queryByText(/durable seq 缺口/)).toBeNull();
    expect(screen.getByText(/state=failed · last_seq=3 · INTERNAL：上游不可用/)).toBeInTheDocument();
  });
});