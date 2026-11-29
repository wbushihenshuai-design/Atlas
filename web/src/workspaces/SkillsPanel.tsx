import { useEffect, useRef, useState } from 'react';
import { Blocks, Check, RefreshCw, ShieldCheck, UserCheck } from 'lucide-react';
import { PRINCIPAL } from '../api/client';
import { useWorkbench } from '../state/WorkbenchContext';
import type { SkillSummary } from '../api/types';

// 与 skills 属主同一条 G0#13 正则：只有 usr_ 用户 principal 能首次确认启用。
const USER_PRINCIPAL = /^usr_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

export function SkillsPanel() {
  const {
    mode, installedSkills, skillsLoading, skillsError, refreshSkills, setSkillEnabled, confirmSkill,
  } = useWorkbench();
  const [pendingEnable, setPendingEnable] = useState<SkillSummary | null>(null);
  const [approver, setApprover] = useState<string>(PRINCIPAL.principal_id);
  const [confirming, setConfirming] = useState(false);
  const [busyName, setBusyName] = useState<string | null>(null);
  const approverRef = useRef<HTMLInputElement>(null);
  useEffect(() => { void refreshSkills(); }, []);
  useEffect(() => { if (pendingEnable) approverRef.current?.focus(); }, [pendingEnable]);
  if (mode === 'legacy') {
    return <div className="workspace-page"><div className="empty-state"><Blocks size={24} /><h3>legacy 模式不提供技能管理面</h3><p>GET /api/v1/skills 由 gateway 代理 skills 属主，只在 /api/v1 模式可用；切换到 http 或 mock 模式后可用。</p></div></div>;
  }
  const enabledCount = installedSkills.filter((skill) => skill.enabled).length;
  const validApprover = USER_PRINCIPAL.test(approver.trim());
  const openConfirm = (skill: SkillSummary) => {
    setApprover(PRINCIPAL.principal_id);
    setPendingEnable(skill);
  };
  const changeSkill = async (skill: SkillSummary, enabled: boolean) => {
    // 首次启用必须走 confirm（G0#13）；停用走管理原语 toggle。
    if (enabled) { openConfirm(skill); return; }
    setBusyName(skill.name);
    await setSkillEnabled(skill.name, false);
    setBusyName(null);
  };
  const submitConfirm = async () => {
    if (!pendingEnable || !validApprover || confirming) return;
    setConfirming(true);
    const enabled = await confirmSkill(pendingEnable.name, approver.trim());
    setConfirming(false);
    if (enabled) setPendingEnable(null);
  };
  return <div className="workspace-page skills-page">
    <div className="workspace-toolbar">
      <div><span className="local-only-badge">skills 属主 · G0#13</span><p>GET /api/v1/skills · toggle 走管理原语；首次启用必须由 usr_ 用户 principal confirm。</p></div>
      <button className="button ghost small" type="button" disabled={skillsLoading} onClick={() => void refreshSkills()}><RefreshCw size={14} />{skillsLoading ? '读取中…' : '刷新'}</button>
    </div>
    <section className="extension-section">
      <div className="panel-section-title"><h2>已安装技能</h2><span>{installedSkills.length} 个 · {enabledCount} 个已启用</span></div>
      {skillsError && <div className="inline-error" role="alert">{skillsError}</div>}
      {skillsLoading && <div className="loading-block">正在读取已安装技能…</div>}
      {!skillsLoading && !skillsError && !installedSkills.length && <div className="empty-state subtle"><Blocks size={20} /><h3>未安装技能</h3><p>skills 属主返回空清单；安装/升级在 HTTP 面仍为 FEATURE_DISABLED，不伪造网关外注册。</p></div>}
      {!!installedSkills.length && <div className="extension-list">
        {installedSkills.map((skill) => <article className="extension-row" key={skill.name}>
          <span className="extension-icon"><Blocks size={19} /></span>
          <div className="extension-main">
            <div>
              <h3>{skill.name}</h3>
              <span className="kind-badge">v{skill.version}</span>
              <span className={`status-light ${skill.enabled ? 'on' : 'off'}`} aria-hidden="true" />
              <span>{skill.enabled ? '已启用' : '已停用'}</span>
            </div>
            <p>{skill.description || '（SKILL.md 未提供描述）'}</p>
            <small>权限 {skill.permissions.length ? skill.permissions.join(' / ') : '未声明'} · 更新 {skill.updated_at}</small>
          </div>
          <label className="switch-control"><span className="sr-only">启用 {skill.name}</span><input type="checkbox" checked={skill.enabled} disabled={busyName === skill.name} onChange={(event) => void changeSkill(skill, event.target.checked)} /></label>
        </article>)}
      </div>}
    </section>
    <aside className="embedding-note"><ShieldCheck size={18} /><div><strong>首次启用确认（G0#13）</strong><p>install 默认 disabled，启用前必须绑定 usr_ 用户 principal；service/channel principal 会被属主以 400 拒绝。确认只开放技能声明的权限，不执行技能代码，也不授予未声明的 ACL。</p></div></aside>
    {pendingEnable && <div className="modal-backdrop">
      <section className="modal" role="dialog" aria-modal="true" aria-labelledby="skill-confirm-title" aria-describedby="skill-confirm-description">
        <div className="modal-heading"><div><span className="modal-kicker">G0#13 · 首次启用确认</span><h2 id="skill-confirm-title">确认启用 {pendingEnable.name}</h2></div><UserCheck size={22} /></div>
        <p id="skill-confirm-description">技能以 disabled 安装。启用 <code>{pendingEnable.name}</code> 需要 user principal 显式确认；确认人与当前 principal 都会留痕，svc_/chn_ 不能自审。</p>
        <label className="field-label">确认人 approver<input ref={approverRef} value={approver} aria-label="确认人 approver" placeholder="usr_…" onChange={(event) => setApprover(event.target.value)} /><small>必须匹配 usr_ 用户 principal；默认填当前工作区 principal。</small></label>
        {approver.trim() && !validApprover && <div className="inline-error" role="alert">approver 必须是 usr_ 用户 principal（service/channel principal 会被服务端拒绝）。</div>}
        <div className="modal-actions">
          <button className="button ghost" type="button" onClick={() => setPendingEnable(null)}>取消</button>
          <button className="button primary" type="button" disabled={!validApprover || confirming} onClick={() => void submitConfirm()}><Check size={15} />{confirming ? '确认中…' : '确认启用'}</button>
        </div>
      </section>
    </div>}
  </div>;
}