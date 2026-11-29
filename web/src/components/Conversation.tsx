import { Bot, UserRound } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';
import { Composer } from './Composer';
import { EventTimeline } from './EventTimeline';

/** 流式光标只在服务端还在跑时出现；终态/等待审批一律不显示「还在打字」。 */
const STREAMING_STATES = ['queued', 'running', 'recovering'];

export function Conversation() {
  const { messages, activeUserMessage, runOutput, runState, runError, events, loading, mode } = useWorkbench();
  const live = activeUserMessage !== null;
  const streaming = live && STREAMING_STATES.includes(runState);
  return (
    <div className="conversation-layout">
      <div className="conversation-scroll">
        <div className="conversation-column">
          <div className="conversation-intro">
            <span className="intro-kicker">可审计协作</span>
            <h2>把一次任务，变成一条看得见的执行轨迹。</h2>
            <p>正文、工具、审批、压缩与终态按 durable seq 排列；断线只恢复事件，不重复执行副作用。</p>
          </div>
          {loading && <div className="loading-block" role="status">正在读取会话与契约能力…</div>}
          <section className="message-list" aria-label="会话消息" aria-live="polite">
            {messages.map((message) => <Message key={message.id} role={message.role} content={message.content} />)}
            {live && <Message role="user" content={activeUserMessage.content} />}
            {live && (
              <article className="message assistant current-response">
                <div className="message-avatar"><Bot size={17} /></div>
                <div className="message-body">
                  <div className="message-meta">
                    <strong>Atlas</strong>
                    <span className={`run-state-text ${runState}`}>{stateLabel(runState)}</span>
                  </div>
                  {/* 有正文就渲染流式正文；没有正文时按真实状态给空态文案，
                      绝不在 failed/cancelled 之后继续写「正在建立 run」。 */}
                  <p className={`message-text${runOutput ? '' : ' placeholder'}`}>
                    {runOutput || placeholder(mode, runState)}
                    {streaming && <span className="stream-caret" aria-hidden="true" />}
                  </p>
                  {runError && (
                    <p className="conversation-error" role="alert">
                      {mode === 'legacy' ? 'legacy 事件流错误' : 'run 错误'} · {runError}
                    </p>
                  )}
                </div>
              </article>
            )}
          </section>
          {!!events.length && <EventTimeline events={events} legacy={mode === 'legacy'} />}
          {!messages.length && !live && !loading && !events.length && <div className="empty-conversation"><Bot size={24} /><h3>从一项具体任务开始</h3><p>例如：“检查发布准备情况，并生成文档、网页和图片预览。”</p></div>}
        </div>
      </div>
      <Composer />
    </div>
  );
}

function Message({ role, content }: { role: string; content: string }) {
  return <article className={`message ${role}`}>
    <div className="message-avatar">{role === 'user' ? <UserRound size={17} /> : <Bot size={17} />}</div>
    <div className="message-body"><div className="message-meta"><strong>{role === 'user' ? '你' : role === 'tool' ? '工具' : 'Atlas'}</strong></div><p className="message-text">{content}</p></div>
  </article>;
}

function stateLabel(state: string) {
  return ({ queued: '排队中', running: '正在执行', waiting_approval: '等待你的审批', cancelling: '正在停止', recovering: '正在恢复', succeeded: '已完成', failed: '失败', cancelled: '已停止', idle: '' } as Record<string, string>)[state] ?? state;
}

/**
 * 实时回复气泡的空态文案。按 run 状态说真话：
 * - 进行中只说「等待下一段」，不假装已成稿；
 * - 终态没正文就直说没有正文，不写「正在建立 run」；
 * - legacy 没有 run_id/durable seq，措辞与 /api/v1 分开。
 */
function placeholder(mode: string, state: string) {
  if (mode === 'legacy') {
    return state === 'failed' ? 'legacy 事件流失败，没有产生正文。'
      : state === 'cancelled' ? 'legacy 流已中断，没有产生正文。'
      : state === 'succeeded' ? 'legacy run 已完成，但没有产生正文。'
      : '正在接收 legacy /api/chat 事件…';
  }
  switch (state) {
    case 'queued': return '已进入队列，等待 run 启动…';
    case 'running': return 'run 已启动，等待首个正文增量…';
    case 'waiting_approval': return '等待你批准工具调用后继续输出。';
    case 'cancelling': return '正在停止 run；已产生的正文与事件保留在下方时间线。';
    case 'recovering': return '正在从检查点恢复，恢复后继续输出。';
    case 'failed': return 'run 失败，没有产生正文。';
    case 'cancelled': return 'run 已停止，没有产生正文。';
    case 'succeeded': return 'run 已完成，但没有产生正文。';
    default: return '正在建立 run 与事件流…';
  }
}