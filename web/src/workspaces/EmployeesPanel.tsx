import { useEffect, useState } from 'react';
import { ArrowUpRight, Bot, IdCard, LockKeyhole, RefreshCw, Send, Users } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';
import type { EmployeeCardStatus } from '../api/types';

// 属主 status 词表 active/paused/disabled；'unknown' = 属主未声明（不猜成 active）。
const cardStatusNames: Record<EmployeeCardStatus, string> = {
  active: '在岗', paused: '暂停', disabled: '停用', unknown: '未知',
};

export function EmployeesPanel() {
  const {
    employeeItems, childRunItems, dispatchChild, mode, runState, currentRunId, setView, setRightOpen, setRightTab,
    employeeCards, employeeCardsLoading, employeeCardsError, refreshEmployeeCards,
  } = useWorkbench();
  const [employee, setEmployee] = useState(employeeItems[0]?.name ?? '');
  const [task, setTask] = useState('');
  const openTimeline = () => { setView('chat'); setRightOpen(true); setRightTab('run'); };
  const canDispatch = mode !== 'legacy' && !!currentRunId && ['queued', 'running', 'waiting_approval', 'recovering'].includes(runState);
  // 卡片属主面只在 /api/v1 模式存在；legacy 连协议都没有，不发请求。
  useEffect(() => { void refreshEmployeeCards(); }, []);
  const activeCards = employeeCards.filter((card) => card.status === 'active').length;
  return <div className="workspace-page">
    <div className="workspace-toolbar"><div><span className="local-only-badge">卡片 GET /api/v1/employees/cards · 派单真实接线</span><p>员工卡片来自 services/employees 属主（gateway 未代理时面板显示「未接线」，不拿 fixture 冒充）；派单走契约路由 POST /api/v1/runs/&#123;parent&#125;/children。</p></div><button className="button secondary" onClick={openTimeline}>查看父子 Run <ArrowUpRight size={15} /></button></div>
    <div className="employee-policy"><Users size={19} /><div><strong>协作边界</strong><p>子员工只能继承父级预算与权限交集，不能换 workspace、提权或自行批准工具；父终态后不能创建子 run。</p></div></div>
    <form className="dispatch-form" onSubmit={(event) => { event.preventDefault(); void dispatchChild(employee, task).then(() => setTask('')); }}>
      <label className="field-label">派单给
        <select value={employee} onChange={(event) => setEmployee(event.target.value)} disabled={!canDispatch}>
          {employeeItems.map((item) => <option key={item.id} value={item.name}>{item.name} · {item.role}</option>)}
        </select>
      </label>
      <label className="field-label dispatch-task">子任务
        <input value={task} onChange={(event) => setTask(event.target.value)} placeholder={canDispatch ? '描述子任务（继承父 run 预算与权限交集）' : '先在对话中发起一个根 run'} disabled={!canDispatch} />
      </label>
      <button className="button primary" type="submit" disabled={!canDispatch || !task.trim()}><Send size={15} />派单</button>
    </form>
    {mode === 'legacy' && <p className="panel-note">legacy 模式没有子 run 协议，也没有员工卡片协议；派单与卡片都需要 /api/v1 模式。</p>}
    <section className="extension-section">
      <div className="panel-section-title">
        <h2>员工卡片（属主 roster）</h2>
        <span>{mode === 'legacy' ? 'legacy 无卡片协议' : `${employeeCards.length} 张 · ${activeCards} 张在岗`}</span>
        <button className="button ghost small" type="button" disabled={employeeCardsLoading || mode === 'legacy'} onClick={() => void refreshEmployeeCards()}><RefreshCw size={14} />{employeeCardsLoading ? '读取中…' : '刷新'}</button>
      </div>
      {mode === 'legacy'
        ? <div className="empty-state subtle"><IdCard size={20} /><h3>legacy 模式没有员工卡片协议</h3><p>GET /api/v1/employees/cards 由 services/employees 属主提供，只在 /api/v1 模式可用；卡片字段不在这里伪造。</p></div>
        : <>
          {employeeCardsError && <div className="inline-error" role="alert">员工卡片 API 未接线：{employeeCardsError}</div>}
          {employeeCardsLoading && <div className="loading-block">正在读取员工卡片…</div>}
          {!employeeCardsLoading && !employeeCardsError && !employeeCards.length && <div className="empty-state subtle"><IdCard size={20} /><h3>属主返回空 roster</h3><p>卡片清单为空是属主的真实回答；面板不会用本地 fixture 冒充实属主员工。</p></div>}
          {!!employeeCards.length && <div className="extension-list">
            {employeeCards.map((card) => <article className="extension-row" key={card.employee_id}>
              <span className="extension-icon"><IdCard size={19} /></span>
              <div className="extension-main">
                <div>
                  <h3>{card.name}</h3>
                  <span className={`card-status ${card.status}`}>{cardStatusNames[card.status]}</span>
                  <span className="kind-badge">{card.model_ref || '模型未声明'}</span>
                  {card.custom !== null && <span className="kind-badge">{card.custom ? '自定义员工' : '固定员工'}</span>}
                </div>
                <p>{card.role || '角色未声明'}{card.experience_summary ? ` · ${card.experience_summary}` : ''}</p>
                <small>{card.skills.length ? `技能 ${card.skills.join(' / ')}` : '技能未声明'}
                  {` · kind ${card.kind}`}
                  {card.current_run_id ? ` · 当前 run ${card.current_run_id}` : ' · 无进行中 run'}
                  {card.updated_at ? ` · 更新 ${card.updated_at}` : ' · 更新时间未声明'}</small>
              </div>
              <code>{card.employee_id}</code>
            </article>)}
          </div>}
          {employeeCardsError && <p className="panel-note">gateway 当前路由清单里没有 employees 前缀（services/gateway/v1.py），因此 HTTP 模式会 404；面板如实报错，不降级成假卡片。</p>}
        </>}
    </section>
    <div className="panel-section-title"><h2>本地编排 roster（fixture）</h2><span>{employeeItems.length} 人 · 状态由真实子 run 快照推导</span></div>
    <div className="employee-grid">{employeeItems.map((item) => <article className="employee-card" key={item.id}>
      <div className="employee-card-header"><span className="employee-avatar" style={{ background: item.color }}>{item.name.slice(0, 1)}</span><div><h2>{item.name}</h2><p>{item.role}</p></div><span className={`employee-state ${item.state === '执行中' ? 'running' : item.state === '等待审批' ? 'waiting' : ''}`}>{item.state}</span></div>
      <p className="employee-description">{item.description}</p>
      <div className="skill-tags">{item.skills.map((skill) => <span key={skill}>{skill}</span>)}</div>
      <div className="employee-card-footer"><span><LockKeyhole size={13} />最小权限</span><span>{childRunItems.filter((child) => child.employee === item.name).length} 个子 run</span><button onClick={openTimeline}>时间线 <ArrowUpRight size={13} /></button></div>
    </article>)}</div>
    <div className="empty-state subtle"><Bot size={22} /><h3>fixture roster 只用于派单 UI，不是属主员工</h3><p>这 {employeeItems.length} 张卡的姓名/技能是本地面板示例（src/api/mock/fixtures.ts）；真实员工以属主 roster 为准，派单仍走契约 children 路由。卡片写入（POST/PATCH/DELETE /api/v1/employees/cards）gateway 未代理，标记 deferred。</p></div>
  </div>;
}