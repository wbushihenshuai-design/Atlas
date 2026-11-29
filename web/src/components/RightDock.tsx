import { useEffect, useState } from 'react';
import { AlertCircle, Check, Download, FileText, Image, Monitor, X } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';
import type { PreviewTab } from '../types';

export function RightDock() {
  const { rightOpen, setRightOpen, rightTab, setRightTab, previewTabs, activePreviewId, setActivePreviewId, closePreview } = useWorkbench();
  const active = previewTabs.find((tab) => tab.id === activePreviewId) ?? previewTabs[0];
  if (!rightOpen) return null;
  return (
    <aside className="right-dock" aria-label="预览与运行工作区">
      <div className="dock-header">
        <div className="dock-tabs" role="tablist" aria-label="右栏">
          <button role="tab" aria-selected={rightTab === 'preview'} className={rightTab === 'preview' ? 'active' : ''} onClick={() => setRightTab('preview')}>预览 <span>{previewTabs.length}</span></button>
          <button role="tab" aria-selected={rightTab === 'run'} className={rightTab === 'run' ? 'active' : ''} onClick={() => setRightTab('run')}>运行</button>
        </div>
        <button className="icon-button" aria-label="关闭右栏" onClick={() => setRightOpen(false)}><X size={17} /></button>
      </div>
      {rightTab === 'preview' ? (
        <div className="preview-workspace" role="tabpanel">
          {!!previewTabs.length && <div className="preview-tab-strip" role="tablist" aria-label="已打开预览">
            {previewTabs.map((tab) => <div className={active?.id === tab.id ? 'preview-tab active' : 'preview-tab'} key={tab.id}>
              <button role="tab" aria-selected={active?.id === tab.id} onClick={() => setActivePreviewId(tab.id)}>{tab.kind === 'document' ? <FileText size={14} /> : tab.kind === 'web' ? <Monitor size={14} /> : <Image size={14} />}<span>{tab.title}</span></button>
              <button className="preview-close" aria-label={`关闭 ${tab.title}`} onClick={() => closePreview(tab.id)}><X size={13} /></button>
            </div>)}
          </div>}
          {active ? <PreviewContent tab={active} /> : <div className="dock-empty"><span className="empty-icon"><FileText size={24} /></span><h2>产物预览</h2><p>工具产生的文档、网页和图片会在这里打开。每个版本都有独立 ArtifactRef。</p><div className="security-note">网页使用无脚本 sandbox；预览授权默认 5 分钟。</div></div>}
        </div>
      ) : <RunPanel />}
    </aside>
  );
}

function PreviewContent({ tab }: { tab: PreviewTab }) {
  const [text, setText] = useState('');
  const [error, setError] = useState('');
  useEffect(() => {
    if (tab.kind !== 'document' || !tab.url) return;
    let active = true;
    setText('');
    setError('');
    fetch(tab.url).then((response) => {
      if (!response.ok) throw new Error(`预览下载失败（${response.status}）`);
      return response.text();
    }).then((content) => { if (active) setText(content); }).catch((reason: unknown) => {
      if (active) setError(reason instanceof Error ? reason.message : '预览下载失败');
    });
    return () => { active = false; };
  }, [tab.id, tab.kind, tab.url]);
  return <div className="preview-content">
    <div className="preview-meta"><div><strong>{tab.title}</strong><span>revision {tab.artifact.revision} · {tab.artifact.media_type}</span></div><button className="icon-button" title="下载授权需另接 download API" aria-label="下载预览" disabled><Download size={16} /></button></div>
    <div className={`preview-stage ${tab.kind}`}>
      {(tab.loading || (tab.kind === 'document' && tab.url && !text && !error)) && <div className="preview-loading" role="status">正在获取单用途预览授权…</div>}
      {(tab.error || error) && <div className="inline-error" role="alert"><AlertCircle size={18} /><p>{tab.error || error}</p></div>}
      {tab.kind === 'document' && text && <pre className="document-preview">{text}</pre>}
      {tab.kind === 'web' && tab.url && <iframe src={tab.url} title={tab.title} sandbox="" referrerPolicy="no-referrer" />}
      {tab.kind === 'image' && tab.url && <img src={tab.url} alt="发布检查结果的 mock 图片预览" />}
    </div>
    <div className="preview-footer"><span>SHA-256 {tab.artifact.sha256.slice(0, 12)}…</span><span>{tab.expiresAt ? `授权至 ${new Date(tab.expiresAt).toLocaleTimeString('zh-CN', { hour12: false })}` : '未授权'}</span></div>
  </div>;
}

function RunPanel() {
  const { currentRunId, runState, runResult, connection, events, childRunItems, cancelRun, cancelChildRun, refreshChildRuns, mode } = useWorkbench();
  return <div className="run-panel" role="tabpanel">
    <section className="run-summary">
      <span className={`run-status-dot ${runState}`} /><div><span>当前 Run</span><strong>{stateText(runState)}</strong></div>
      {mode !== 'legacy' && ['queued', 'running', 'waiting_approval', 'recovering'].includes(runState) && <button className="text-button danger" onClick={() => void cancelRun()}>停止</button>}
    </section>
    <dl className="run-facts">
      <div><dt>run_id</dt><dd title={currentRunId ?? ''}>{currentRunId ? `${currentRunId.slice(0, 16)}…` : mode === 'legacy' ? 'legacy 无 run_id' : '尚未创建'}</dd></div>
      <div><dt>last_seq</dt><dd>{connection.last_seq}</dd></div>
      <div><dt>连接</dt><dd>{connection.state}{connection.message ? ` · ${connection.message}` : ''}</dd></div>
      <div><dt>attempt</dt><dd>{runResult?.attempt ?? 1}</dd></div>
    </dl>
    {runResult && <div className="usage-grid"><div><strong>{runResult.usage.input_tokens}</strong><span>输入 tokens</span></div><div><strong>{runResult.usage.output_tokens}</strong><span>输出 tokens</span></div><div><strong>{runResult.tool_calls}</strong><span>工具调用</span></div></div>}
    <section className="child-run-section">
      <div className="panel-section-title"><h2>子员工时间线</h2><button className="button ghost small" onClick={() => void refreshChildRuns()}>刷新快照</button></div>
      <p className="panel-note">子 run 继承父预算与权限交集；子终态不会自动成为父终态。状态来自 GET /api/v1/runs/&#123;id&#125; 快照。</p>
      {!childRunItems.length && <p className="empty-inline">尚无子 run；在员工面板派单后这里显示真实状态。</p>}
      {childRunItems.map((child) => <article className="child-run" key={child.run_id}>
        <div className="child-run-heading"><span className="employee-mini">{child.employee.slice(0, 1)}</span><div><strong>{child.title}</strong><span>{child.employee} · {stateText(child.state)}</span></div><span className={`run-status-dot ${child.state}`} /></div>
        <div className="child-run-facts">
          <code title={child.run_id}>{child.run_id.slice(0, 20)}…</code>
          {child.result && <span>steps {child.result.steps} · tools {child.result.tool_calls} · seq {child.result.last_seq}</span>}
          {child.result?.error && <span className="child-error">{child.result.error.code}</span>}
          {mode !== 'legacy' && ['queued', 'running', 'waiting_approval', 'recovering'].includes(child.state) && <button className="text-button danger" onClick={() => void cancelChildRun(child.run_id)}>停止</button>}
        </div>
        {child.result?.output.content && <p className="child-output">{child.result.output.content.slice(0, 160)}{child.result.output.content.length > 160 ? '…' : ''}</p>}
      </article>)}
    </section>
    <section className="event-receipt"><Check size={15} /><p>已去重 {new Set(events.map((event) => event.event_id)).size} 个 event_id；{mode === 'legacy' ? 'legacy 投影无重放游标。' : 'heartbeat 不推进 Last-Event-ID。'}</p></section>
  </div>;
}

function stateText(state: string) {
  return ({ idle: '空闲', queued: '排队中', running: '执行中', waiting_approval: '等待审批', cancelling: '停止中', recovering: '恢复中', succeeded: '已完成', failed: '失败', cancelled: '已停止' } as Record<string, string>)[state] ?? state;
}
