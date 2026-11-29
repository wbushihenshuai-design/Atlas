import { useState } from 'react';
import { ArrowUp, AudioLines, MonitorUp, Square } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';
import type { KeyboardEvent } from 'react';

const activeStates = ['queued', 'running', 'waiting_approval', 'cancelling', 'recovering'];

export function Composer() {
  const { sendMessage, cancelRun, runState, settings, updateSettings, models, mode } = useWorkbench();
  const [value, setValue] = useState('');
  const active = activeStates.includes(runState);
  const send = () => {
    if (!value.trim() || active) return;
    void sendMessage(value);
    setValue('');
  };
  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      send();
    }
  };
  return (
    <div className="composer-wrap">
      <div className="composer">
        <label className="sr-only" htmlFor="message-input">给 Atlas 发送任务</label>
        <textarea id="message-input" rows={3} value={value} onChange={(event) => setValue(event.target.value)} onKeyDown={onKeyDown}
          placeholder={mode === 'mock' ? '描述任务；输入 [fail] 可查看 mock 失败态' : '描述任务，经 gateway 创建 run'} disabled={active} />
        <div className="composer-toolbar">
          <div className="composer-options">
            <label className="compact-select"><span className="sr-only">模型</span><select value={settings.model} onChange={(event) => updateSettings({ model: event.target.value })}>
              {models.map((model) => <option key={model.name} value={model.name} disabled={!model.available}>{model.display_name}</option>)}
              {!models.length && <option value="fake-chat">Atlas Mock</option>}
            </select></label>
            <label className="compact-select reasoning-select"><span>推理</span><select value={settings.reasoning} onChange={(event) => updateSettings({ reasoning: event.target.value as typeof settings.reasoning })}>
              <option value="minimal">最少</option><option value="low">低</option><option value="medium">中</option><option value="high">高</option>
            </select></label>
            <button className="icon-button feature-off" disabled title="voice.realtime=false · 语音入口尚未开放" aria-label="语音（功能未开放）"><AudioLines size={17} /><span>语音</span></button>
            <button className="icon-button feature-off" disabled title="desktop.control=false · 桌面入口尚未开放" aria-label="桌面（功能未开放）"><MonitorUp size={17} /><span>桌面</span></button>
          </div>
          {active && mode !== 'legacy' ? <button className="stop-button" onClick={() => void cancelRun()} disabled={runState === 'cancelling'}><Square size={14} fill="currentColor" />{runState === 'cancelling' ? '正在停止' : '停止'}</button>
            : active ? <span className="composer-legacy-note">legacy 无取消协议</span>
            : <button className="send-button" aria-label="发送任务" title="发送（Enter）" disabled={!value.trim()} onClick={send}><ArrowUp size={19} /></button>}
        </div>
      </div>
      <p className="composer-note">Enter 发送 · Shift+Enter 换行。{mode === 'legacy' ? 'legacy /api/chat 兼容模式：无 run_id/重放/审批。' : '工具审批与停止不会被客户端断连代替。'}</p>
    </div>
  );
}
