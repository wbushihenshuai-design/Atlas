import { useState } from 'react';
import { AlertCircle, Check, ChevronDown, FileClock, GitBranch, ShieldCheck, Wrench } from 'lucide-react';
import type { RunEvent, TerminalPayload, ToolCallPayload, ToolResultPayload } from '../api/types';

const labels: Record<string, string> = {
  'run.queued': '已进入队列', 'run.started': 'Run 已启动', 'run.output.delta': '正文增量',
  'run.message.completed': '消息已提交', 'run.tool.call': '调用工具', 'run.tool.result': '工具返回',
  'run.compacted': '上下文已压缩', 'run.approval.required': '等待人工审批',
  'run.cancel_requested': '已请求停止', 'run.child.cancel_requested': '子 Run 停止请求',
  'run.recovered': '从检查点恢复', 'run.succeeded': '运行完成', 'run.failed': '运行失败',
  'run.cancelled': '运行已停止', 'stream.heartbeat': '链路心跳', 'stream.backpressure': '流式背压',
};

type Filter = 'all' | 'output' | 'tool' | 'system';

/**
 * durable seq 缺口：客户端断线/410 后按 GET /api/v1/runs/&#123;id&#125; 快照追赶，
 * 中间那段事件永远拿不到。缺口必须如实标出，不能靠「看起来连续」糊过去。
 */
function durableGaps(events: RunEvent[]): string[] {
  const gaps: string[] = [];
  for (let index = 1; index < events.length; index += 1) {
    const previous = events[index - 1].seq;
    const current = events[index].seq;
    if (current !== previous + 1) gaps.push(`${previous}→${current}`);
  }
  return gaps;
}

export function EventTimeline({ events, legacy = false }: { events: RunEvent[]; legacy?: boolean }) {
  const [filter, setFilter] = useState<Filter>('all');
  const visible = events.filter((event) => {
    if (filter === 'all') return true;
    if (filter === 'output') return event.type.includes('output') || event.type === 'run.message.completed';
    if (filter === 'tool') return event.type.includes('tool') || event.type === 'run.approval.required';
    return !event.type.includes('output') && !event.type.includes('tool') && event.type !== 'run.message.completed' && event.type !== 'run.approval.required';
  });
  const durable = events.filter((event) => event.persistence === 'durable');
  const transient = events.length - durable.length;
  const gaps = legacy ? [] : durableGaps(durable);
  return (
    <section className="timeline-section" aria-labelledby="timeline-title">
      <div className="timeline-header">
        <div><GitBranch size={16} /><h2 id="timeline-title">流式事件时间线</h2><span>{legacy ? 'legacy 本地投影 · 无重放' : `${durable.length} durable · ${transient} transient`}</span></div>
        <div className="segmented" aria-label="筛选事件">
          {([['all', '全部'], ['output', '正文'], ['tool', '工具'], ['system', '系统']] as const).map(([id, label]) => (
            <button key={id} className={filter === id ? 'active' : ''} aria-pressed={filter === id} onClick={() => setFilter(id)}>{label}</button>
          ))}
        </div>
      </div>
      {!!gaps.length && <p className="timeline-gap" role="status">durable seq 缺口：{gaps.join('、')}。重放窗口过期后客户端以快照恢复，缺失区间如实显示，不补造事件。</p>}
      <ol className="event-timeline">
        {visible.map((event) => <EventItem key={event.event_id} event={event} />)}
      </ol>
      {!visible.length && <p className="empty-inline">当前筛选下还没有事件。</p>}
    </section>
  );
}

function EventItem({ event }: { event: RunEvent }) {
  const isTool = event.type.includes('tool');
  const isApproval = event.type === 'run.approval.required';
  const isError = event.type === 'run.failed';
  const isDone = event.type === 'run.succeeded';
  const Icon = isError ? AlertCircle : isDone ? Check : isApproval ? ShieldCheck : isTool ? Wrench : event.type === 'run.compacted' ? FileClock : GitBranch;
  const detail = detailOf(event);
  return (
    <li className={`event-item ${isError ? 'error' : ''} ${isDone ? 'done' : ''}`}>
      <div className="event-spine" aria-hidden="true"><span><Icon size={13} /></span></div>
      <div className="event-content">
        <div className="event-title">
          <strong>{labels[event.type] ?? event.type}</strong>
          <code>{event.type}</code>
          <span className={`event-persistence ${event.persistence}`} title={event.persistence === 'durable' ? 'durable：已落盘，可按 seq/Last-Event-ID 重放' : 'transient：不落盘，不参与重放'}>{event.persistence}</span>
          <time dateTime={event.occurred_at}>{new Date(event.occurred_at).toLocaleTimeString('zh-CN', { hour12: false })}</time>
        </div>
        {detail && <p>{detail}</p>}
        {(event.type === 'run.tool.call' || event.type === 'run.tool.result') && <ToolDetail event={event} />}
      </div>
      <span className="event-seq" title={event.event_id}>#{event.seq}</span>
    </li>
  );
}

/**
 * 逐事件详情：只复述信封里的字段，不从相邻事件推断没发生的事
 * （例如 run.queued 的 payload 为空就直说 payload 为空）。
 */
function detailOf(event: RunEvent): string {
  const payload = event.payload as Record<string, unknown>;
  switch (event.type) {
    case 'run.output.delta':
      return String(payload.content_delta || (payload.reasoning_content_delta ? '收到内部 reasoning 增量（按策略不外显）' : '空增量'));
    case 'run.tool.call':
      return `${String(payload.name)} · call_id ${String(payload.call_id)}`;
    case 'run.tool.result':
      return `${String(payload.name)} · status=${String(payload.status)}`;
    case 'run.compacted':
      return String(payload.summary);
    case 'run.approval.required':
      return `${String(payload.name)} · 需要本人单次批准 · 到期 ${String(payload.expires_at)}`;
    case 'run.message.completed':
      return String(payload.reasoning_summary ?? '正文与审计字段已分别提交');
    case 'run.queued':
      return '已入队，payload 为空；等待 run.started';
    case 'run.succeeded':
    case 'run.failed':
    case 'run.cancelled':
      return terminalDetail(payload as unknown as TerminalPayload);
    case 'stream.heartbeat':
      return `last_committed_seq=${String(payload.last_committed_seq)} · transient，不推进 Last-Event-ID`;
    case 'stream.backpressure':
      return `last_committed_seq=${String(payload.last_committed_seq)} · 按 Last-Event-ID 重连`;
    case 'run.cancel_requested':
      return String(payload.reason);
    case 'run.recovered':
      return `checkpoint_seq=${String(payload.checkpoint_seq)} · attempt=${String(payload.attempt)}`;
    default:
      return '';
  }
}

function terminalDetail(payload: TerminalPayload): string {
  const error = payload.error ? `${payload.error.code}：${payload.error.message}` : '无错误';
  return `state=${payload.state} · last_seq=${payload.last_seq} · ${error}`;
}

function ToolDetail({ event }: { event: RunEvent }) {
  if (event.type === 'run.tool.call') {
    const payload = event.payload as ToolCallPayload;
    return <details className="payload-details"><summary>参数与 call_id <ChevronDown size={13} /></summary><pre>{JSON.stringify({ call_id: payload.call_id, arguments: payload.arguments }, null, 2)}</pre></details>;
  }
  const payload = event.payload as ToolResultPayload;
  return <details className="payload-details"><summary>结构化结果 · {payload.status} <ChevronDown size={13} /></summary><pre>{JSON.stringify({ call_id: payload.call_id, output: payload.result.output, effect: payload.result.effect, artifacts: payload.result.artifacts.map((item) => item.uri) }, null, 2)}</pre></details>;
}