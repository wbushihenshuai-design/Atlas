import { useEffect, useRef, useState } from 'react';
import { AlertTriangle, Check, FilePenLine, X } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';

export function ApprovalDialog() {
  const { approval, approvalBusy, approvalMinimized, setApprovalMinimized, resolveApproval } = useWorkbench();
  const approveRef = useRef<HTMLButtonElement>(null);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => { if (approval && !approvalMinimized) approveRef.current?.focus(); }, [approval, approvalMinimized]);
  useEffect(() => {
    if (!approval) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [approval]);
  if (!approval || approvalMinimized) return null;
  const expiresAt = Date.parse(approval.expires_at);
  const expired = Number.isFinite(expiresAt) && expiresAt <= now;
  const remainingSec = Math.max(0, Math.ceil((expiresAt - now) / 1000));
  return <div className="modal-backdrop">
    <section className="modal approval-modal" role="dialog" aria-modal="true" aria-labelledby="approval-title" aria-describedby="approval-description">
      <div className="modal-icon warning"><AlertTriangle size={22} /></div>
      <div className="modal-heading"><div><span className="modal-kicker">工具审批 · 真人单次批准</span><h2 id="approval-title">允许执行 {approval.name}？</h2></div><FilePenLine size={22} /></div>
      <p id="approval-description">Atlas 请求执行 <code>{approval.name}</code>。批准只授权与下列参数和动作哈希完全一致的<strong>一次</strong>调用；参数、路径或 workspace 任一变化都会使哈希不匹配（APPROVAL_INVALID），不会开放后续权限。</p>
      <dl className="approval-facts">
        <div><dt>目标</dt><dd>{String(approval.arguments.path ?? '未提供路径')}</dd></div>
        <div><dt>参数</dt><dd><pre>{JSON.stringify(approval.arguments, null, 2)}</pre></dd></div>
        <div><dt>call_id</dt><dd>{approval.call_id}</dd></div>
        <div><dt>action_sha256</dt><dd><code className="approval-hash">{approval.action_sha256}</code></dd></div>
        <div><dt>过期时间</dt><dd>{new Date(approval.expires_at).toLocaleString('zh-CN', { hour12: false })}{expired ? ' · 已过期' : ` · 剩余 ${remainingSec}s`}</dd></div>
      </dl>
      <div className="approval-policy">审批绑定动作哈希与过期时间，仅限本人批准；service principal 不能自审。拒绝后不会执行原调用。</div>
      {expired && <div className="inline-error" role="alert">审批已过期，不能批准；请让 run 重新申请审批。</div>}
      <div className="modal-actions"><button className="button ghost" onClick={() => setApprovalMinimized(true)}>最小化，稍后审批</button><button className="button secondary" disabled={approvalBusy} onClick={() => void resolveApproval('deny')}><X size={16} />拒绝</button><button ref={approveRef} className="button primary" disabled={approvalBusy || expired} onClick={() => void resolveApproval('approve')}><Check size={16} />{approvalBusy ? '正在提交…' : '批准并继续'}</button></div>
    </section>
  </div>;
}