import { Blocks, Plug, ShieldAlert, Wrench } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';

/** 归一化后的 'unknown' 哨兵 = 属主未声明；总览表如实显示「未声明」，不补默认策略。 */
function declared(value: string): string {
  return value && value !== 'unknown' ? value : '未声明';
}

export function ExtensionsPanel() {
  const { skills, toggleSkill, tools, legacyTools, models, status, mode, setView } = useWorkbench();
  const lights = [
    { name: 'Gateway', on: status?.status === 'ok', detail: status ? `${status.service} · ${status.version}（${mode}）` : '未连接' },
    { name: '模型目录', on: models.length > 0, detail: `${models.length} 个模型` },
    { name: '工具注册表', on: legacyTools ? legacyTools.length > 0 : tools.length > 0, detail: legacyTools ? `${legacyTools.length} 个 legacy 投影` : `${tools.length} 个 ToolSpec` },
    { name: 'reasoning.raw_internal', on: !!status?.feature_flags?.['reasoning.raw_internal'], detail: '默认关闭；原始 reasoning 不外发' },
  ];
  return <div className="workspace-page">
    <div className="workspace-toolbar"><div><span className="local-only-badge">技能/MCP fixture · 状态灯真实接线</span><p>这里的技能开关只影响本地 fixture；真实技能清单/开关/首次确认在「技能库」面板（已接线 /api/v1/skills），MCP 连接状态仍无契约路由，不伪造连接。</p></div></div>
    <section className="extension-section">
      <div className="panel-section-title"><h2>连接状态</h2><span>来自 GET /api/v1/status 与启动探测</span></div>
      <div className="status-lights">{lights.map((light) => <div className="status-light-row" key={light.name}>
        <span className={`status-light ${light.on ? 'on' : 'off'}`} aria-hidden="true" />
        <strong>{light.name}</strong>
        <span>{light.on ? '正常' : '关闭/未接线'}</span>
        <small>{light.detail}</small>
      </div>)}</div>
    </section>
    <section className="extension-section"><div className="panel-section-title"><h2>技能与 MCP</h2><span>{skills.filter((skill) => skill.enabled).length} 个本地启用</span></div>
      <div className="extension-list">{skills.map((skill) => <article className="extension-row" key={skill.id}>
        <span className="extension-icon">{skill.kind === 'skill' ? <Blocks size={19} /> : <Plug size={19} />}</span>
        <div className="extension-main">
          <div><h3>{skill.name}</h3><span className={`kind-badge ${skill.kind}`}>{skill.kind === 'skill' ? '技能' : 'MCP'}</span><span className={`status-light ${skill.kind === 'mcp' ? 'off' : skill.enabled ? 'local' : 'off'}`} title={skill.kind === 'mcp' ? 'MCP 连接状态无契约路由' : '本地开关'} /></div>
          <p>{skill.description}</p>
          <small>{skill.source} · {skill.permissions.join(' / ')}</small>
        </div>
        <label className="switch-control"><span className="sr-only">启用 {skill.name}</span><input type="checkbox" checked={skill.enabled} disabled={skill.source.includes('feature-off')} onChange={() => toggleSkill(skill.id)} /></label>
      </article>)}</div>
    </section>
    <section className="extension-section tool-registry"><div className="panel-section-title"><h2>{legacyTools ? '工具列表（legacy 投影）' : 'ToolSpec 注册表'}</h2><span>{legacyTools ? '来自 GET /api/tools' : '来自 GET /internal/v1/tools'}</span></div>
      <div className="registry-notice"><ShieldAlert size={16} />执行政策由服务端校验；UI 不展示 SecretRef 或内部 ACL。{legacyTools && 'legacy 只投影 name/description，风险/审批/幂等字段不可知，不伪造。'}</div>
      {legacyTools ? (
        <div className="tool-table-wrap"><table><thead><tr><th>工具</th><th>描述</th></tr></thead><tbody>{legacyTools.map((tool) => <tr key={tool.name}><td><span className="tool-name"><Wrench size={14} />{tool.name}</span></td><td>{tool.description}</td></tr>)}</tbody></table></div>
      ) : (
        <div className="tool-table-wrap"><table><thead><tr><th>工具</th><th>属主</th><th>风险</th><th>审批</th><th>幂等</th><th>超时</th></tr></thead><tbody>{tools.map((tool) => <tr key={tool.name}><td><span className="tool-name"><Wrench size={14} />{tool.name}</span><small>{tool.description}</small></td><td>{declared(tool.owner)}</td><td><span className={`risk-badge ${tool.risk}`}>{declared(tool.risk)}</span></td><td>{declared(tool.approval)}</td><td>{declared(tool.idempotency)}</td><td>{tool.timeout_ms.default > 0 ? `${tool.timeout_ms.default / 1000}s` : '未声明'}</td></tr>)}</tbody></table></div>
      )}
      <button className="button ghost small" type="button" onClick={() => setView('tools')}>打开工具面板（副作用与参数摘要）</button>
    </section>
  </div>;
}