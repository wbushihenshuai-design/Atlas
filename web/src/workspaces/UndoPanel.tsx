import { useEffect } from 'react';
import { History, RefreshCw, RotateCcw, ShieldCheck, Undo2 } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';
import type { UndoEntry } from '../api/types';

/** 三态徽章：null = 属主未声明 undone，显示「未声明」而不是猜一个布尔值。 */
function undoneBadge(entry: UndoEntry): { className: string; text: string } {
  if (entry.undone === null) return { className: 'voice-flag unknown', text: 'undone 未声明' };
  return entry.undone
    ? { className: 'voice-flag bad', text: '已撤销' }
    : { className: 'voice-flag ok', text: '未撤销' };
}

/** before/after 只做形状摘要：快照内容可能很大，面板不整段打印 payload。 */
function summarize(value: unknown): string {
  if (value === null || value === undefined) return 'null';
  if (Array.isArray(value)) return `[${value.length} 项]`;
  if (typeof value === 'object') {
    const keys = Object.keys(value as Record<string, unknown>);
    return keys.length ? `{${keys.join(', ')}}` : '{}';
  }
  return String(value);
}

export function UndoPanel() {
  const {
    mode, undoEntries, undoLoading, undoError, undoBusy, refreshUndo, applyUndo, applyRedo,
  } = useWorkbench();
  useEffect(() => { void refreshUndo(); }, []);
  if (mode === 'legacy') {
    return <div className="workspace-page"><div className="empty-state"><Undo2 size={24} /><h3>legacy 模式不提供撤销面</h3><p>GET /api/undo 由 gateway 提供，只在 /api/v1 模式可用；legacy 的 /api/chat 没有动作日志，不能凭空造一条 before 快照。切换到 http 或 mock 模式后可用。</p></div></div>;
  }
  const undoable = undoEntries.filter((entry) => entry.undone === false).length;
  const redoable = undoEntries.filter((entry) => entry.undone === true).length;
  const busyFirstRead = undoLoading && !undoEntries.length;
  return <div className="workspace-page undo-page">
    <div className="workspace-toolbar">
      <div><span className="local-only-badge">gateway 撤销日志</span><p>GET /api/undo · POST /api/undo/{'{action_id}'}/undo|redo · 只列 gateway 登记过的已应用动作。</p></div>
      <button className="button ghost small" type="button" disabled={undoLoading || undoBusy !== null} onClick={() => void refreshUndo()}><RefreshCw size={14} />{undoLoading ? '读取中…' : '刷新'}</button>
    </div>
    {undoError && <div className="inline-error" role="alert">{undoError}</div>}
    {busyFirstRead && <div className="loading-block">正在读取撤销日志…</div>}
    {!busyFirstRead && !undoError && !undoEntries.length && <div className="empty-state subtle"><History size={20} /><h3>撤销日志为空</h3><p>gateway 返回空清单：当前工作区没有登记可逆动作，这里不补假条目，也不把历史 run 反推成可撤销。</p></div>}
    {!!undoEntries.length && <section className="extension-section">
      <div className="panel-section-title"><h2>可逆动作</h2><span>{undoEntries.length} 条 · {undoable} 条可撤销 · {redoable} 条可重做</span></div>
      <div className="extension-list">
        {undoEntries.map((entry) => {
          const badge = undoneBadge(entry);
          const busy = undoBusy === entry.action_id;
          // 方向由属主的 undone 决定：已应用才可 undo，已撤销才可 redo；未声明则两个方向都关闭。
          const canUndo = entry.undone === false;
          const canRedo = entry.undone === true;
          return <article className="extension-row" key={entry.action_id}>
            <span className="extension-icon"><Undo2 size={19} /></span>
            <div className="extension-main">
              <div>
                <h3>{entry.target || '（属主未声明 target）'}</h3>
                <span className="kind-badge">{entry.kind || '未声明'}</span>
                <span className={badge.className}>{badge.text}</span>
              </div>
              <p>{`before ${summarize(entry.before)} → after ${summarize(entry.after)}`}</p>
              <small>applied_at {entry.applied_at || '未声明'} · run {entry.run_id ?? '无 run 上下文'} · {entry.action_id}</small>
            </div>
            <div className="undo-row-actions">
              <button
                className="button ghost small" type="button"
                aria-label={`撤销 ${entry.action_id}`}
                title={canUndo ? '把 target 恢复成 before 快照' : entry.undone === null ? '属主未声明 undone，失败关闭，先刷新' : '已撤销，无需重复撤销'}
                disabled={!canUndo || busy}
                onClick={() => void applyUndo(entry.action_id)}
              ><Undo2 size={14} />{busy ? '撤销中…' : '撤销'}</button>
              <button
                className="button ghost small" type="button"
                aria-label={`重做 ${entry.action_id}`}
                title={canRedo ? '把同一动作重新应用到 after 快照' : entry.undone === null ? '属主未声明 undone，失败关闭，先刷新' : '未撤销，没有可重做的动作'}
                disabled={!canRedo || busy}
                onClick={() => void applyRedo(entry.action_id)}
              ><RotateCcw size={14} />{busy ? '重做中…' : '重做'}</button>
            </div>
          </article>;
        })}
      </div>
      <p className="panel-note">undone 由属主声明：未声明时按 fail-closed 关闭两个方向，避免把已撤销的动作再撤一次。</p>
    </section>}
    <aside className="embedding-note"><ShieldCheck size={18} /><div><strong>撤销语义（诚实边界）</strong><p>undo 只把 target 写回日志里记下的 before 快照，不重放当时的 run、不重新执行工具、不回滚 after 之外的其他副作用；redo 把同一动作重新应用到 after 快照。若 target 在 applied_at 之后被别的会话改过，属主以冲突拒绝而不是静默覆盖——此时必须重读现状、人工判断后再决定，本面板不会替你合并。</p></div></aside>
  </div>;
}