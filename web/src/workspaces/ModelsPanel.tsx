import { Check, Cpu, Eye, FileText, KeyRound, Wrench } from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';
import type { ModelCatalogEntry, ReasoningEffort } from '../api/types';

/** 属主未声明（normalizeModelCatalog 的诚实哨兵）就显示 unknown，不猜测真实供应商。 */
const UNKNOWN_PROVIDER = 'unknown';
const REASONING_FALLBACK: ReasoningEffort[] = ['minimal', 'low', 'medium', 'high'];

const CAPABILITY_ICONS: Record<ModelCatalogEntry['capabilities'][number], LucideIcon> = {
  text: FileText, tools: Wrench, vision: Eye, reasoning: Cpu,
};

/** 缺失/零值一律显示「未知」：0 是归一化后的 absent，不是真实 0 token 窗口。 */
function limitText(value: number): string {
  return value > 0 ? value.toLocaleString() : '未知';
}

function providerText(provider: string): string {
  return !provider || provider === UNKNOWN_PROVIDER ? `provider ${UNKNOWN_PROVIDER}` : `provider ${provider}`;
}

/**
 * 模型目录卡片（ADDITIVE-WAVE1 §5 裁决：UI 兼容完整与最小两种形状）。
 * 只投影属主返回的字段；provider/窗口/上限/能力/efforts 缺失时逐项显示
 * unknown / 「未知」，绝不用默认值补出一份看起来完整的能力表。
 */
function ModelCard({ model, selected, onSelect }: {
  model: ModelCatalogEntry;
  selected: boolean;
  onSelect: () => void;
}) {
  return <button className={selected ? 'model-card selected' : 'model-card'} disabled={!model.available} onClick={onSelect}>
    <span className="model-radio">{selected && <Check size={13} />}</span>
    <div className="model-card-main">
      <div><h3>{model.display_name}</h3><span>{providerText(model.provider)}</span></div>
      <p className="model-id">模型 id <code>{model.name}</code></p>
      <p className="model-limits">
        <span>上下文窗口 <strong>{limitText(model.context_window)}</strong></span>
        <span>输出上限 <strong>{limitText(model.max_output_tokens)}</strong></span>
        <span>reasoning efforts <strong>{model.reasoning_efforts.length ? model.reasoning_efforts.join(' / ') : '未知'}</strong></span>
      </p>
      <div className="capability-list">
        {model.capabilities.length
          ? model.capabilities.map((capability) => {
            const Icon = CAPABILITY_ICONS[capability];
            return <span key={capability}><Icon size={12} />{capability}</span>;
          })
          : <span className="capability-unknown">能力未知（属主未声明）</span>}
      </div>
    </div>
    {!model.available && <span className="unavailable">不可用</span>}
  </button>;
}

export function ModelsPanel() {
  const { models, settings, updateSettings, status, mode } = useWorkbench();
  const selected = models.find((model) => model.name === settings.model);
  const providers = [...new Set(models.map((model) => model.provider))];
  const efforts = selected?.reasoning_efforts?.length ? selected.reasoning_efforts : REASONING_FALLBACK;
  const declaredEfforts = Boolean(selected?.reasoning_efforts?.length);
  const selectModel = (model: ModelCatalogEntry) => updateSettings({
    model: model.name,
    reasoning: model.reasoning_efforts.includes(settings.reasoning) ? settings.reasoning
      : model.reasoning_efforts[0] ?? settings.reasoning,
  });
  return <div className="workspace-page">
    <div className="model-layout"><section>
      <div className="panel-section-title"><h2>模型目录</h2><span>{mode === 'legacy' ? 'GET /api/config · legacy 单模型投影' : 'GET /internal/v1/models'}</span></div>
      <p className="model-catalog-note">
        {models.length} 个模型 · {providers.length} 个 provider。目录按属主返回逐项投影：provider、上下文窗口、输出上限、能力与 reasoning efforts 缺失时显示 unknown / 未知，不推测、不补默认能力。
      </p>
      {providers.map((provider) => <div className="provider-group" key={provider}>
        <h3 className="provider-heading">{provider}<span>{models.filter((model) => model.provider === provider).length} 个模型</span></h3>
        <div className="model-list">{models.filter((model) => model.provider === provider).map((model) => <ModelCard
          key={model.name}
          model={model}
          selected={settings.model === model.name}
          onSelect={() => selectModel(model)}
        />)}</div>
      </div>)}
      {!models.length && <div className="empty-state subtle"><Cpu size={20} /><h3>目录为空</h3><p>gateway 未返回模型目录；检查连接与认证。</p></div>}
    </section><aside className="reasoning-panel"><h2>Reasoning 策略</h2><p>effort 是上游请求参数，不是要求模型暴露隐式思维链。</p><label className="field-label">当前 effort<select value={settings.reasoning} onChange={(event) => updateSettings({ reasoning: event.target.value as ReasoningEffort })}>{efforts.map((effort) => <option key={effort} value={effort}>{effort}</option>)}</select></label>
      {!declaredEfforts && <p className="reasoning-undeclared">目录未声明该模型的 reasoning efforts；上面取值只是请求参数，不代表模型承诺支持。</p>}
      <dl className="reasoning-facts"><div><dt>正文</dt><dd>content_delta</dd></div><div><dt>内部增量</dt><dd>reasoning_content_delta</dd></div><div><dt>对外摘要</dt><dd>仅显式 reasoning_summary</dd></div><div><dt>raw_internal</dt><dd>{status?.feature_flags?.['reasoning.raw_internal'] ? '开启' : '关闭'}</dd></div></dl><div className="secret-note"><KeyRound size={16} /><p>模型密钥由 SecretRef 属主解析。浏览器不读取、不显示、不保存。</p></div></aside></div>
  </div>;
}