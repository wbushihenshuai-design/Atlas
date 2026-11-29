import { useEffect } from 'react';
import { AudioLines, Info, MicOff, RefreshCw, ShieldCheck, VolumeX, Waves } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';
import type { VoiceStage, VoiceState } from '../api/types';

const STATE_LABELS: Record<VoiceState, string> = {
  idle: '待机',
  listening: '收音中',
  thinking: '思考中',
  speaking: '播报中',
};

// 与 voice 属主 _REQUIRED_STAGES 同源：一个语音回合需要耳朵和嘴；wake 可选/BYO，
// voiceprint 是可选的说话人校验，所以这两项不影响 available。
const STAGE_ROWS: Array<{ name: VoiceStage; label: string; required: boolean }> = [
  { name: 'wake', label: '唤醒词', required: false },
  { name: 'asr', label: '语音识别', required: true },
  { name: 'tts', label: '语音合成', required: true },
  { name: 'voiceprint', label: '声纹校验', required: false },
];

/** 三态文案：null = 属主未投影该字段，显示「未知」而不是猜一个布尔值。 */
const triState = (value: boolean | null, yes: string, no: string) =>
  value === null ? '未知' : value ? yes : no;

const rawBool = (value: boolean | null) => (value === null ? '未知' : String(value));

export function VoicePanel() {
  const { mode, voiceStatus, voiceModels, voiceLoading, voiceError, refreshVoice } = useWorkbench();
  useEffect(() => { void refreshVoice(); }, []);
  if (mode === 'legacy') {
    return <div className="workspace-page"><div className="empty-state"><MicOff size={24} /><h3>legacy 模式不提供语音状态面</h3><p>GET /internal/v1/voice/status 由 voice 属主提供，只在 /api/v1 模式可用；切换到 http 或 mock 模式后可用。</p></div></div>;
  }
  const status = voiceStatus;
  const manifest = status?.manifest ?? null;
  const models = manifest?.models ?? [];
  const licenses = voiceModels?.licenses.length
    ? voiceModels.licenses
    : [...new Set(models.map((model) => model.license).filter(Boolean))];
  const presentStages = STAGE_ROWS.filter((row) => status?.stages[row.name]).length;
  const busy = voiceLoading && !status;
  return <div className="workspace-page voice-page">
    <div className="workspace-toolbar">
      <div><span className="local-only-badge">voice 属主 · P08/P09</span><p>GET /internal/v1/voice/status + /models · 只读投影：读 pipeline 状态与 rights-clean 清单，不打开麦克风/扬声器，不跑 ASR/TTS 推理。</p></div>
      <button className="button ghost small" type="button" disabled={voiceLoading} onClick={() => void refreshVoice()}><RefreshCw size={14} />{voiceLoading ? '读取中…' : '刷新'}</button>
    </div>
    {voiceError && <div className="inline-error" role="alert">{voiceError}</div>}
    {busy && <div className="loading-block">正在读取 voice 状态与模型清单…</div>}
    {!busy && !voiceError && !status && <div className="empty-state subtle"><AudioLines size={20} /><h3>尚未读取 voice 投影</h3><p>点击「刷新」重试；voice 是可选项，不可用时文字面仍然完整。</p></div>}
    {status && <>
      <div className="voice-audio-notice" role="note">
        <VolumeX size={16} />
        <div><strong>foundation mode / 无真音频</strong><span>real_audio={rawBool(status.audio.real_audio)} · inference={rawBool(status.audio.inference)} · mode={status.audio.mode ?? '未声明'} · 本面不录音、不播放、不做设备 I/O</span></div>
      </div>
      <section className="voice-hero">
        <div>
          <span className="voice-kicker">pipeline 状态</span>
          <h3>{status.state ? STATE_LABELS[status.state] : '未知'} <code>{status.state ?? 'unknown'}</code></h3>
          <p className="panel-note">service {status.service}{status.version ? ` v${status.version}` : ''} · schema {status.schema_version || '未声明'} · 投影时间 {status.time || '未声明'}</p>
        </div>
        <div className="voice-flags">
          <span className={`voice-flag ${status.enabled === true ? 'ok' : status.enabled === false ? 'bad' : 'unknown'}`}>enabled {triState(status.enabled, '开启', '关闭')}</span>
          <span className={`voice-flag ${status.available === true ? 'ok' : status.available === false ? 'bad' : 'unknown'}`}>available {triState(status.available, '可用', '不可用')}</span>
        </div>
      </section>
      {status.reason && <div className="voice-reason" role="status"><Info size={15} /><span>{status.available === true ? '属主说明' : '不可用原因'}：{status.reason}</span></div>}
      <section className="extension-section">
        <div className="panel-section-title"><h2>阶段接线</h2><span>{presentStages} / {STAGE_ROWS.length} 个阶段在位</span></div>
        <div className="status-lights">{STAGE_ROWS.map((row) => <div className="status-light-row" key={row.name}>
          <span className={`status-light ${status.stages[row.name] ? 'on' : 'off'}`} aria-hidden="true" />
          <strong>{row.name} · {row.label}</strong>
          <span>{status.stages[row.name] ? '在位' : '未接线'}</span>
          <small>{row.required ? '语音回合必需（asr+tts 决定 available）' : '可选 / BYO（不在位不影响 available）'}</small>
        </div>)}</div>
      </section>
      <section className="extension-section">
        <div className="panel-section-title"><h2>模型清单与授权</h2><span>{(manifest?.count ?? models.length)} 个{(manifest?.count ?? models.length) !== models.length ? `（投影 ${models.length} 条）` : ''} · rights_clean {triState(manifest?.rights_clean ?? null, '是', '否')}{licenses.length ? ` · ${licenses.join(' / ')}` : ''}</span></div>
        {models.length ? <div className="extension-list">{models.map((model) => <article className="extension-row" key={model.id}>
          <span className="extension-icon">{model.kind === 'tts' ? <Waves size={19} /> : <AudioLines size={19} />}</span>
          <div className="extension-main">
            <div>
              <h3>{model.id}</h3>
              <span className="kind-badge">{model.kind}</span>
              <span className={`voice-flag ${model.commercial_ok ? 'ok' : 'bad'}`}>commercial_ok {String(model.commercial_ok)} · {model.commercial_ok ? '可商用' : '不可商用'}</span>
            </div>
            <p className="voice-license">license {model.license || '未声明'}</p>
            <small>
              {model.sha256 ? `sha256 ${model.sha256}` : '未钉 hash（本阶段不下载模型）'}
              {model.source ? <> · <a href={model.source} target="_blank" rel="noreferrer">{model.source}</a></> : ' · 无公开来源 URL'}
            </small>
          </div>
        </article>)}</div>
        : <div className="empty-state subtle"><AudioLines size={20} /><h3>清单为空</h3><p>属主投影没有条目（rights-clean 门禁后无可分发模型），这里不补假条目。</p></div>}
        <p className="panel-note">wake 阶段没有 rights-clean 的固定模型（openWakeWord 权重是 CC-BY-NC-SA），属主保持可选/BYO；commercial_ok 由属主从 license + 出处派生，未声明就按不可商用呈现。</p>
      </section>
      <section className="extension-section">
        <div className="panel-section-title"><h2>麦克风</h2><span>{status.microphone.placeholder === false ? '设备上报快照' : '设备侧占位'}</span></div>
        <div className="voice-mic" role="group" aria-label="麦克风占位状态">
          <span className={`status-light ${status.microphone.open === true ? 'on' : 'off'}`} aria-hidden="true" />
          <strong>{status.microphone.placeholder === false ? '设备上报快照（本面未开音频）' : '设备侧占位，未开音频'}</strong>
          <span>state {status.microphone.state ?? '未知'} · open {triState(status.microphone.open, '是', '否')} · muted {triState(status.microphone.muted, '是', '否')}</span>
          <small>source {status.microphone.source ?? '未声明'}{status.microphone.note ? ` · ${status.microphone.note}` : ''}</small>
        </div>
        <p className="panel-note">麦克风状态归客户端设备所有；此面从不打开音频设备，也不读取设备权限状态。</p>
      </section>
    </>}
    <aside className="embedding-note"><ShieldCheck size={18} /><div><strong>只读边界</strong><p>voice 属主只投影状态与清单：不打开麦克风/扬声器、不录音、不播放、不跑 VAD/ASR/TTS/声纹推理、不下载模型，也不回传宿主路径（本地 source 会被 redact 成 null）。真音频接线、设备授权与 streaming 仍是后续工作，这里不伪造实时字幕、波形或音色样本。</p></div></aside>
  </div>;
}