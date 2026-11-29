import { RefreshCw, ShieldAlert, ShieldCheck, Wrench } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';
import type { ToolSpec } from '../api/types';

/**
 * 工具面板（GET /internal/v1/tools）。
 *
 * 只投影属主声明的字段：name / description / 参数 schema / permissions / side_effecting，
 * 以及契约完整条目才有的 owner / risk / approval / idempotency / timeout。
 * 缺失字段由 API 边界归一化成 'unknown' / null / 0 哨兵，这里统一显示「未声明」——
 * 不按 risk 反推 side_effecting，不替属主补一份看起来完整的策略表。
 */

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** 副作用三态：true/false 是属主声明，null = 未声明（fail-closed 呈现，不猜）。 */
function sideEffectBadge(tool: ToolSpec): { className: string; text: string; title: string } {
  if (tool.side_effecting === true) {
    return {
      className: 'voice-flag bad',
      text: '有副作用',
      title: '属主声明 side_effecting=true：调用会改变工作区或外部状态，可能触发审批',
    };
  }
  if (tool.side_effecting === false) {
    return {
      className: 'voice-flag ok',
      text: '只读',
      title: '属主声明 side_effecting=false：调用不产生副作用',
    };
  }
  return {
    className: 'voice-flag unknown',
    text: '副作用未声明',
    title: '属主未声明 side_effecting；本面板不按 risk 推断副作用',
  };
}

function isUndeclared(value: string): boolean {
  return !value || value === 'unknown';
}

/** 参数摘要：只读 properties / required，不解释 schema 语义、不校验调用参数。 */
function summarizeParameters(tool: ToolSpec): string {
  const schema = tool.parameters ?? (Object.keys(tool.input_schema).length ? tool.input_schema : null);
  if (!schema) return '参数 schema 未声明（属主未给出 parameters / input_schema）';
  const properties = isRecord(schema.properties) ? schema.properties : null;
  const required = Array.isArray(schema.required)
    ? schema.required.filter((item): item is string => typeof item === 'string')
    : [];
  const fields = properties ? Object.keys(properties) : [];
  if (!fields.length) {
    const type = typeof schema.type === 'string' ? schema.type : '对象';
    return `参数 schema ${type} · 属主未给出 properties`;
  }
  const labelled = fields.map((field) => (required.includes(field) ? `${field}*` : field));
  return `${labelled.join('、')}（* 必填）`;
}

function permissionScopes(tool: ToolSpec): string[] {
  return Array.isArray(tool.permissions?.required_scopes) ? tool.permissions.required_scopes : [];
}

function ToolRow({ tool }: { tool: ToolSpec }) {
  const badge = sideEffectBadge(tool);
  const scopes = permissionScopes(tool);
  const workspace = tool.permissions?.workspace ?? 'unknown';
  return <article className="extension-row tool-row" data-tool={tool.name}>
    <span className="extension-icon"><Wrench size={19} /></span>
    <div className="extension-main">
      <div>
        <h3>{tool.name}</h3>
        {tool.version && <span className="kind-badge">v{tool.version}</span>}
        <span className="kind-badge">{isUndeclared(tool.owner) ? 'owner 未声明' : tool.owner}</span>
        <span className={badge.className} title={badge.title}>{badge.text}</span>
      </div>
      <p>{tool.description || '（属主未提供描述）'}</p>
      <p className="tool-permissions">
        <span>权限</span>
        {scopes.length
          ? scopes.map((scope) => <span className="voice-flag" key={scope}>{scope}</span>)
          : <span className="voice-flag unknown">未声明</span>}
        <span className={workspace === 'unknown' ? 'voice-flag unknown' : 'voice-flag'}>
          {workspace === 'unknown' ? 'workspace 未声明' : `workspace ${workspace}`}
        </span>
        <span className={isUndeclared(tool.risk) ? 'voice-flag unknown' : 'voice-flag'}>
          {isUndeclared(tool.risk) ? 'risk 未声明' : `risk ${tool.risk}`}
        </span>
        <span className={isUndeclared(tool.approval) ? 'voice-flag unknown' : 'voice-flag'}>
          {isUndeclared(tool.approval) ? '审批 未声明' : `审批 ${tool.approval}`}
        </span>
        <span className={isUndeclared(tool.idempotency) ? 'voice-flag unknown' : 'voice-flag'}>
          {isUndeclared(tool.idempotency) ? '幂等 未声明' : `幂等 ${tool.idempotency}`}
        </span>
        <span className={tool.timeout_ms.default > 0 ? 'voice-flag' : 'voice-flag unknown'}>
          {tool.timeout_ms.default > 0
            ? `超时 ${tool.timeout_ms.default / 1000}s${tool.timeout_ms.maximum > 0 ? `（上限 ${tool.timeout_ms.maximum / 1000}s）` : ''}`
            : '超时 未声明'}
        </span>
      </p>
      <small>参数 {summarizeParameters(tool)}</small>
      {tool.legacy && <small>legacy 别名 {tool.legacy.name} · 返回字符串结果</small>}
    </div>
  </article>;
}

export function ToolsPanel() {
  const { mode, tools, legacyTools, toolsLoading, toolsError, refreshTools } = useWorkbench();

  if (mode === 'legacy') {
    return <div className="workspace-page tools-page">
      <div className="workspace-toolbar">
        <div>
          <span className="local-only-badge">legacy 投影 · GET /api/tools</span>
          <p>legacy 只投影 name/description；参数 schema、permissions、side_effecting、risk、审批、幂等与超时都不可知，本面板不替它补字段。切到 /api/v1 或 mock 模式可看完整 ToolSpec。</p>
        </div>
      </div>
      {legacyTools === null
        ? <div className="loading-block">正在读取 legacy 工具列表…</div>
        : legacyTools.length
          ? <section className="extension-section">
            <div className="panel-section-title"><h2>工具列表（legacy 投影）</h2><span>{legacyTools.length} 个</span></div>
            <div className="extension-list">
              {legacyTools.map((tool) => <article className="extension-row tool-row" key={tool.name} data-tool={tool.name}>
                <span className="extension-icon"><Wrench size={19} /></span>
                <div className="extension-main">
                  <div>
                    <h3>{tool.name}</h3>
                    <span className="voice-flag unknown" title="legacy 应答没有 side_effecting">副作用未声明</span>
                  </div>
                  <p>{tool.description || '（legacy 应答未提供描述）'}</p>
                  <small>legacy 应答不含参数 schema / permissions / risk / 审批；这里只显示 name 与 description。</small>
                </div>
              </article>)}
            </div>
          </section>
          : <div className="empty-state subtle"><Wrench size={20} /><h3>legacy 工具列表为空</h3><p>GET /api/tools 返回空清单：这里不补假条目，也不凭空造 ToolSpec 字段。</p></div>}
    </div>;
  }

  const sideEffecting = tools.filter((tool) => tool.side_effecting === true).length;
  const readOnly = tools.filter((tool) => tool.side_effecting === false).length;
  const undeclared = tools.filter((tool) => tool.side_effecting === null).length;
  const busyFirstRead = toolsLoading && !tools.length;

  return <div className="workspace-page tools-page">
    <div className="workspace-toolbar">
      <div>
        <span className="local-only-badge">tools 属主 · /internal/v1/tools</span>
        <p>只投影属主声明的字段：name、description、参数 schema、permissions、side_effecting；owner/risk/审批/幂等/超时缺失时显示「未声明」，不按 risk 猜副作用。</p>
      </div>
      <button className="button ghost small" type="button" disabled={toolsLoading} onClick={() => void refreshTools()}>
        <RefreshCw size={14} />{toolsLoading ? '读取中…' : '刷新'}
      </button>
    </div>
    {toolsError && <div className="inline-error" role="alert">{toolsError}</div>}
    {busyFirstRead && <div className="loading-block">正在读取工具清单…</div>}
    {!busyFirstRead && !toolsError && !tools.length && <div className="empty-state subtle">
      <Wrench size={20} />
      <h3>工具清单为空</h3>
      <p>tools 属主返回空数组：当前工作区没有注册工具，这里不补假条目，也不把 legacy 列表混进来。</p>
    </div>}
    {!!tools.length && <section className="extension-section tool-registry-page">
      <div className="panel-section-title">
        <h2>工具注册表</h2>
        <span>{tools.length} 个 · {readOnly} 个只读 · {sideEffecting} 个有副作用 · {undeclared} 个副作用未声明</span>
      </div>
      <div className="extension-list">{tools.map((tool) => <ToolRow key={tool.name} tool={tool} />)}</div>
      <p className="panel-note">副作用徽章只看属主声明的 side_effecting；未声明时按「未知」呈现，不根据 risk=read 推断无副作用。</p>
    </section>}
    <aside className="embedding-note"><ShieldAlert size={18} /><div>
      <strong>工具面板的诚实边界</strong>
      <p>本面板只读注册表：不执行工具、不发起审批、不替属主做权限判定。参数摘要是 schema 形状摘要，不是调用校验；真实执行仍由 run 内的 tool_policy、side_effecting 与 tool-approvals 单次批准决定。列表读取失败时清空而不保留旧快照，避免把过期注册表当成当前可用工具。</p>
    </div></aside>
    {toolsLoading && !!tools.length && <p className="panel-note"><ShieldCheck size={12} /> 正在重新读取注册表，当前显示的是上一次成功的快照。</p>}
  </div>;
}