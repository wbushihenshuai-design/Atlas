import { ArrowRight, Check, CircleDashed, Clock3, RotateCcw, Square } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';
import type { TaskItem } from '../types';
import type { RunState } from '../api/types';

const lanes = [
  { id: 'queued', title: '待处理', description: '已拆解，尚未占用 run 预算', icon: CircleDashed },
  { id: 'running', title: '进行中', description: '包含等待审批的 run', icon: Clock3 },
  { id: 'done', title: '已完成', description: '保留执行来源与产物', icon: Check },
] as const;

const ACTIVE: RunState[] = ['queued', 'running', 'waiting_approval', 'cancelling', 'recovering'];

function laneFor(state: RunState | 'idle'): 'queued' | 'running' | 'done' {
  if (state === 'queued') return 'queued';
  if (state === 'idle' || ACTIVE.includes(state)) return 'running';
  return 'done';
}

const stateText: Record<string, string> = {
  idle: '空闲', queued: '排队中', running: '执行中', waiting_approval: '等待审批', cancelling: '停止中',
  recovering: '恢复中', succeeded: '已完成', failed: '失败', cancelled: '已停止',
};

interface RunCard {
  id: string;
  title: string;
  owner: string;
  state: RunState | 'idle';
  cancellable: boolean;
  cancel: () => void;
}

export function TaskBoard() {
  const { tasks, moveTask, mode, currentRunId, runState, connection, childRunItems, cancelRun, cancelChildRun, setView, setRightOpen, setRightTab } = useWorkbench();
  const openRun = () => { setView('chat'); setRightOpen(true); setRightTab('run'); };
  const runCards: RunCard[] = [
    ...(currentRunId ? [{
      id: currentRunId, title: '当前对话 run', owner: '主员工', state: runState,
      cancellable: mode !== 'legacy' && ACTIVE.includes(runState as RunState), cancel: () => void cancelRun(),
    }] : []),
    ...childRunItems.map((child) => ({
      id: child.run_id, title: child.title, owner: child.employee, state: child.state,
      cancellable: mode !== 'legacy' && ACTIVE.includes(child.state), cancel: () => void cancelChildRun(child.run_id),
    })),
  ];
  const waitingApproval = runCards.filter((card) => card.state === 'waiting_approval').length;
  return <div className="workspace-page">
    <div className="workspace-toolbar"><div><span className="local-only-badge">任务卡 fixture · run 卡真实接线</span><p>任务 CRUD 无冻结契约（deferred）；run 卡状态来自 GET /api/v1/runs/&#123;id&#125;，取消走 POST …/cancel。</p></div><button className="button secondary" onClick={openRun}>查看当前 Run</button></div>
    <div className="task-metrics"><div><span>活跃 run</span><strong>{runCards.filter((card) => ACTIVE.includes(card.state as RunState)).length}</strong><small>{waitingApproval} 项等待审批</small></div><div><span>子 run</span><strong>{childRunItems.length}</strong><small>派单来自员工面板</small></div><div><span>durable seq</span><strong>{mode === 'legacy' ? '—' : connection.last_seq}</strong><small>当前 run 事件游标</small></div></div>
    <div className="kanban-board">
      {lanes.map((lane) => {
        const Icon = lane.icon;
        const items = tasks.filter((task) => task.lane === lane.id);
        const cards = runCards.filter((card) => laneFor(card.state) === lane.id);
        return <section className="kanban-lane" key={lane.id} aria-labelledby={`lane-${lane.id}`}>
          <div className="lane-heading"><Icon size={16} /><div><h2 id={`lane-${lane.id}`}>{lane.title}</h2><p>{lane.description}</p></div><span>{items.length + cards.length}</span></div>
          <div className="lane-cards">
            {cards.map((card) => <article className="task-card run-card" key={card.id}>
              <div className="task-card-top"><span className="priority high">run</span><span>{card.owner}</span></div>
              <h3>{card.title}</h3>
              <p><span className={`run-state-text ${card.state}`}>{stateText[card.state] ?? card.state}</span> · <code>{card.id.slice(0, 16)}…</code></p>
              <div className="run-card-actions">
                <button className="task-run-link" onClick={openRun}>时间线</button>
                {card.cancellable && <button className="button danger small" onClick={card.cancel}><Square size={12} fill="currentColor" />停止</button>}
              </div>
            </article>)}
            {items.map((task) => <TaskCard key={task.id} task={task} onMove={() => moveTask(task.id)} />)}
          </div>
        </section>;
      })}
    </div>
  </div>;
}

function TaskCard({ task, onMove }: { task: TaskItem; onMove: () => void }) {
  return <article className="task-card"><div className="task-card-top"><span className={task.priority === '优先' ? 'priority high' : 'priority'}>{task.priority}</span><span>{task.owner}</span></div><h3>{task.title}</h3><p>{task.detail}</p><button className="task-move" onClick={onMove}>{task.lane === 'done' ? <><RotateCcw size={14} />重新打开</> : <>{task.lane === 'queued' ? '开始任务' : '标记完成'}<ArrowRight size={14} /></>}</button></article>;
}