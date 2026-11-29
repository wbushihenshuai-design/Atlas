import { useEffect, useRef } from 'react';
import { AudioLines, MonitorUp, RotateCcw, X } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';

export function SettingsDrawer() {
  const { settingsOpen, setSettingsOpen, settings, updateSettings, models, status, mode } = useWorkbench();
  const closeRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!settingsOpen) return;
    closeRef.current?.focus();
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') setSettingsOpen(false); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [settingsOpen, setSettingsOpen]);
  if (!settingsOpen) return null;
  return <div className="drawer-layer">
    <button className="drawer-scrim" aria-label="关闭设置" onClick={() => setSettingsOpen(false)} />
    <aside className="settings-drawer" role="dialog" aria-modal="true" aria-labelledby="settings-title">
      <div className="drawer-header"><div><span>工作台</span><h2 id="settings-title">设置</h2></div><button ref={closeRef} className="icon-button" aria-label="关闭设置" onClick={() => setSettingsOpen(false)}><X size={19} /></button></div>
      <div className="drawer-body">
        <section className="settings-section"><h3>默认运行</h3>
          <label className="field-label">模型<select value={settings.model} onChange={(event) => updateSettings({ model: event.target.value })}>{models.map((model) => <option key={model.name} value={model.name} disabled={!model.available}>{model.display_name}</option>)}</select></label>
          <label className="field-label">Reasoning effort<select value={settings.reasoning} onChange={(event) => updateSettings({ reasoning: event.target.value as typeof settings.reasoning })}><option value="minimal">Minimal</option><option value="low">Low</option><option value="medium">Medium</option><option value="high">High</option></select><small>只请求供应商显式能力，不要求生成或还原隐式 CoT。</small></label>
          <label className="switch-row"><span><strong>自动打开产物预览</strong><small>工具返回 ArtifactRef 后申请短时授权</small></span><input type="checkbox" checked={settings.autoOpenPreview} onChange={(event) => updateSettings({ autoOpenPreview: event.target.checked })} /></label>
        </section>
        <section className="settings-section"><h3>显示</h3>
          <label className="field-label">主题<select value={settings.theme} onChange={(event) => updateSettings({ theme: event.target.value as 'light' | 'dark' })}><option value="light">浅色</option><option value="dark">深色</option></select></label>
          <label className="switch-row"><span><strong>减少动态效果</strong><small>关闭流式光标与面板过渡</small></span><input type="checkbox" checked={settings.reduceMotion} onChange={(event) => updateSettings({ reduceMotion: event.target.checked })} /></label>
        </section>
        <section className="settings-section"><h3>边缘能力</h3>
          <div className="disabled-feature"><AudioLines size={18} /><div><strong>实时语音</strong><span>voice.realtime = false</span></div><button disabled>未开放</button></div>
          <div className="disabled-feature"><MonitorUp size={18} /><div><strong>桌面控制</strong><span>desktop.control = false</span></div><button disabled>未开放</button></div>
          <p className="settings-note">入口仅作信息架构占位，不采集麦克风、不截屏，也不创建桌面会话。</p>
        </section>
        <section className="settings-section"><h3>连接与重放</h3><dl className="settings-facts"><div><dt>模式</dt><dd>{mode}</dd></div><div><dt>Gateway</dt><dd>{status?.version ?? '读取中'}</dd></div><div><dt>重放窗口</dt><dd>{status ? `${status.replay_window_seconds}s / ${status.replay_capacity} 条` : '—'}</dd></div><div><dt>原始 reasoning</dt><dd>关闭</dd></div></dl><button className="button secondary full" disabled title="真实重连由 run recover + If-Match 触发；当前无可恢复检查点"><RotateCcw size={15} />从检查点恢复</button></section>
      </div>
      <div className="drawer-footer">设置仅保存在当前 React 会话 · 不写入密钥</div>
    </aside>
  </div>;
}
