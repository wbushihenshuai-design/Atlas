import { useState } from 'react';
import type { ChangeEvent, FormEvent } from 'react';
import { KeyRound, PlugZap, Settings, ShieldCheck } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';

type TriState = boolean | null;

/** 三态文案：null = 属主未声明该字段，显示「未声明」而不是猜一个布尔值。 */
const capabilityLabel = (value: TriState) => (value === null ? '未声明' : value ? '支持' : '不支持');
const capabilityTone = (value: TriState) => (value === null ? 'unknown' : value ? 'supported' : 'unsupported');
const overallLabel = (value: TriState) => (value === null ? '未声明' : value ? '连通' : '未连通');

/** base_url 只接受完整 http(s) URL：本页不替用户补协议，也不把裸域名当合法端点发出去。 */
function isHttpUrl(value: string): boolean {
  try {
    const parsed = new URL(value);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch {
    return false;
  }
}

/**
 * 设置 / Onboarding（开源「每台机器都可配置」）。
 *
 * 本面板做一件事：让任何一台机器用自己的（BYO）LLM 端点验证「接入大脑」。
 * 端点契约 POST /internal/v1/model/test-connection → {ok,chat_ok,tools_ok,model,
 * latency_ms,error?}；UI 逐项按属主原值渲染，缺失即「未声明」——绝不把缺省当成功，
 * 也绝不在 tools_ok=false 时伪造工具支持。api_key 只随本次请求发出：不落盘、
 * 不写 localStorage、不回显（输入框类型是 password，结果里也没有回写）。
 */
export function SettingsPanel() {
  const {
    mode, modelConnection, modelConnectionLoading, modelConnectionError, testModelConnection, setSettingsOpen,
  } = useWorkbench();
  const [baseUrl, setBaseUrl] = useState('');
  const [model, setModel] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [formError, setFormError] = useState('');

  if (mode === 'legacy') {
    return <div className="workspace-page"><div className="empty-state"><PlugZap size={24} /><h3>legacy 模式不提供模型连接测试</h3><p>POST /internal/v1/model/test-connection 由 model 属主提供，只在 http 或 mock 模式可用；legacy 客户端没有该端点，所以这里不给入口，也不假装能测出结果。</p></div></div>;
  }

  const filled = Boolean(baseUrl.trim() && model.trim() && apiKey.trim());
  const canTest = filled && !modelConnectionLoading;

  const change = (setter: (value: string) => void) => (event: ChangeEvent<HTMLInputElement>) => {
    setter(event.target.value);
    if (formError) setFormError('');
  };

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!canTest) return;
    const trimmedBase = baseUrl.trim();
    if (!isHttpUrl(trimmedBase)) {
      setFormError('base_url 必须是带 http:// 或 https:// 的完整 URL');
      return;
    }
    setFormError('');
    void testModelConnection({ base_url: trimmedBase, model: model.trim(), api_key: apiKey.trim() });
  };

  return <div className="workspace-page settings-page">
    <div className="workspace-toolbar">
      <div><span className="local-only-badge">onboarding · BYO</span><p>POST /internal/v1/model/test-connection · 用这台机器自己的 base_url / model / api_key 验证能不能接入大脑。</p></div>
      <button className="button ghost small" type="button" onClick={() => setSettingsOpen(true)}><Settings size={14} />工作台偏好</button>
    </div>

    <div className="settings-onboarding-layout">
      <section className="extension-section">
        <div className="panel-section-title"><h2>接入大脑</h2><span>{modelConnectionLoading ? '测试中…' : 'LLM onboarding'}</span></div>
        <form className="onboarding-form" onSubmit={submit}>
          <label className="field-label">Provider base_url<input
            value={baseUrl}
            onChange={change(setBaseUrl)}
            placeholder="https://api.deepseek.com/v1"
            inputMode="url"
            autoComplete="off"
            spellCheck={false}
          /></label>
          <label className="field-label">模型 id<input
            value={model}
            onChange={change(setModel)}
            placeholder="deepseek-chat"
            autoComplete="off"
            spellCheck={false}
          /></label>
          <label className="field-label">API key<input
            type="password"
            aria-label="API key"
            value={apiKey}
            onChange={change(setApiKey)}
            placeholder="sk-…"
            autoComplete="off"
            spellCheck={false}
          /><small>只用于本次测试请求；不写入 localStorage、不写文件、不回显。</small></label>
          <button className="button primary" type="submit" disabled={!canTest}><PlugZap size={15} />{modelConnectionLoading ? '测试中…' : '测试连接'}</button>
        </form>

        {formError && <div className="inline-error" role="alert">{formError}</div>}
        {modelConnectionError && <div className="inline-error" role="alert">{modelConnectionError}</div>}
        {modelConnectionLoading && <div className="loading-block">正在向上游端点发起探测（chat + tools）…</div>}
        {!modelConnection && !modelConnectionLoading && !modelConnectionError && <p className="panel-note">还没有测试结果。填好三项后点「测试连接」；本页只展示属主真实返回的 chat / tools 结论。</p>}

        {modelConnection && <section className="connection-result" aria-live="polite">
          <div className="panel-section-title"><h2>测试结果</h2><span className={`capability-badge ${capabilityTone(modelConnection.ok)}`}>连接 {overallLabel(modelConnection.ok)}</span></div>
          <dl className="connection-facts">
            <div><dt>聊天 chat</dt><dd><span className={`capability-badge ${capabilityTone(modelConnection.chat_ok)}`}>{capabilityLabel(modelConnection.chat_ok)}</span></dd></div>
            <div><dt>工具 tools</dt><dd><span className={`capability-badge ${capabilityTone(modelConnection.tools_ok)}`}>{capabilityLabel(modelConnection.tools_ok)}</span></dd></div>
            <div><dt>model</dt><dd>{modelConnection.model ? <code>{modelConnection.model}</code> : '属主未返回'}</dd></div>
            <div><dt>latency</dt><dd>{modelConnection.latency_ms === null ? '未声明' : `${modelConnection.latency_ms} ms`}</dd></div>
          </dl>
          {modelConnection.error && <div className="inline-error" role="alert">属主返回错误：{modelConnection.error}</div>}
          {modelConnection.ok === null && <p className="panel-note">属主没有返回 ok：显示「未声明」，不把缺省当成连接成功。</p>}
          {modelConnection.tools_ok === false && <p className="panel-note">tools_ok=false：上游不支持工具调用，接入后只能纯对话；这里如实标注，不伪造工具支持。</p>}
          <p className="panel-note">chat / tools 徽章只按属主返回的 chat_ok / tools_ok 原值渲染，缺失即「未声明」。</p>
        </section>}
      </section>

      <aside className="onboarding-notes">
        <div className="onboarding-note" role="note">
          <KeyRound size={17} />
          <div><strong>密钥只保存在本机（BYO）</strong><span>base_url / model / api_key 是这台机器自己的配置，不经由托管服务代管。本页输入只用于这次测试，留在当前页面内存里：不写入 localStorage、不写文件、不回显 api_key，也不会发给该 base_url 之外的地方。</span></div>
        </div>
        <div className="onboarding-note" role="note">
          <ShieldCheck size={17} />
          <div><strong>语音是可选项</strong><span>不接语音也能完成「接入大脑」；voice.realtime 关闭时文字面、工具与记忆都不受影响，语音属主只做只读投影、不打开麦克风。</span></div>
        </div>
        <div className="onboarding-note">
          <PlugZap size={17} />
          <div><strong>能力以探测为准</strong><span>工具环需要端点支持 tool_calls；只有探测返回 tools_ok=true 才显示「支持」，其余情况按事实显示「不支持 / 未声明」。</span></div>
        </div>
      </aside>
    </div>
  </div>;
}