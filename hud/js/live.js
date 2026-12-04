'use strict';
/* ---- live link to the local voice service (ws://127.0.0.1:8765) ----
   When the service is running, the HUD shows what Jarvis really hears and says;
   typed input goes to the same brain. Without it, the demo replies above keep working. */
let live = null;
/* Same-origin SSE fallback: on self-signed HTTPS, Chrome/Edge/Safari kill wss:// with 1006
   before the Upgrade even leaves the browser, while https:// fetch + EventSource still work
   after "Proceed (unsafe)". /api/hud/stream + /api/hud/send mirror /ws/hud 1:1. */
let sse = null, sseClientId = null, sseActive = false;
function connectVoice() {
  if (sseActive) return;   /* SSE fallback already carries the session */
  if (window.ATLAS_FORCE_SSE === true) { connectSseFallback(); return; }   /* test override */
  let ws;
  const wsProto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const wsUrl = window.JARVIS_WS_URL || (location.host ? `${wsProto}//${location.host}/ws/hud` : 'ws://127.0.0.1:8765');
  try { ws = new WebSocket(wsUrl); } catch (_) { return setTimeout(connectVoice, 3000); }
  let opened = false;
  ws.onopen = () => {
    opened = true; live = ws;
    if (sseActive) teardownSse();   /* WSS recovered (e.g. cert installed): upgrade back */
    document.body.dataset.live = '1'; document.body.dataset.transport = 'ws';
    input.placeholder = '说「贾维斯」或输入…'; if (state === 'idle') stateText.textContent = '待命中 · 说「贾维斯」';
  };
  ws.onclose = ev => {
    if (live === ws) { live = null; if (!sseActive) { delete document.body.dataset.live; delete document.body.dataset.transport; } }
    if (sseActive) return;
    /* Pre-open 1006 on HTTPS = the browser rejected the self-signed cert for WSS only.
       Switch to same-origin SSE immediately (no 6s wait) unless the WeChat gate locks us. */
    if (!opened && ev && ev.code === 1006 && (location.protocol === 'https:' || window.ATLAS_FORCE_SSE === true)) {
      const fallback = () => { if (!sseActive) connectSseFallback(); };
      if (window.hudWechatGate) {
        window.hudWechatGate.refresh().then(s => {
          if (s.require_activation_for_hud && s.gate_enabled && !s.activated) { window.hudWechatGate.lock(); setTimeout(connectVoice, 15000); }
          else fallback();
        }).catch(fallback);
      } else fallback();
      return;
    }
    if (ev && (ev.code === 4403 || ev.code === 1006)) {
      /* 4403 = gate close code (TestClient/direct ASGI); 1006 = browser handshake rejected
         by the server (uvicorn turns a pre-accept close into HTTP 403). Re-check activation. */
      if (window.hudWechatGate) {
        window.hudWechatGate.refresh().then(s => { if (s.require_activation_for_hud && s.gate_enabled && !s.activated) window.hudWechatGate.lock(); });
      }
      setTimeout(connectVoice, ev.code === 4403 ? 15000 : 3000);
      return;
    }
    setTimeout(connectVoice, 3000);
  };
  ws.onerror = () => { try { ws.close(); } catch (_) {} };
  ws.onmessage = ev => { let m; try { m = JSON.parse(ev.data); } catch (_) { return; } handleLiveMessage(m); };
}
function connectSseFallback() {
  if (sse) { try { sse.close(); } catch (_) {} sse = null; }
  sseActive = false; sseClientId = null;
  let es;
  try { es = new EventSource('/api/hud/stream'); } catch (_) { return setTimeout(connectVoice, 3000); }
  sse = es;
  es.onmessage = ev => { let m; try { m = JSON.parse(ev.data); } catch (_) { return; } handleLiveMessage(m); };
  es.onerror = () => {
    /* CONNECTING(0): EventSource auto-reconnects and a fresh sse_ready re-arms the client_id.
       CLOSED(2): fatal (auth/gate/404) — tear down and let connectVoice retry WS first. */
    if (es.readyState === 2) { teardownSse(); setTimeout(connectVoice, 3000); }
  };
}
function teardownSse() {
  if (sse) { try { sse.onmessage = null; sse.onerror = null; sse.close(); } catch (_) {} sse = null; }
  sseActive = false; sseClientId = null;
  if (!live) { delete document.body.dataset.live; delete document.body.dataset.transport; }
}
function handleLiveMessage(m) {
    if (m.type === 'sse_ready') {
      sseClientId = m.client_id; sseActive = true;
      document.body.dataset.live = '1'; document.body.dataset.transport = 'sse';
      input.placeholder = '说「贾维斯」或输入…'; if (state === 'idle') stateText.textContent = '待命中 · 说「贾维斯」';
      return;
    }
    window.dispatchEvent(new CustomEvent('atlas-voice-event', {detail: m}));
    if (SK.core && SK.core.msg) try { SK.core.msg(m); } catch (_) {}   /* skins: the core reacts to what Jarvis is doing */
    if (EW && EW.live() && ['machine', 'starship', 'roadster', 'optimus'].includes(m.type) && !['hide', 'pause', 'resume'].includes(m.action || 'show')) EW.hide();   /* earth: another hologram takes the stage */
    if (m.type === 'state') {
      if (m.state === 'idle' && window.hudIsCapturingSpeech && window.hudIsCapturingSpeech()) {
        return;
      }
      const s = m.state === 'listening' ? 'listening' : m.state === 'thinking' ? 'thinking' : m.state === 'speaking' ? 'speaking' : 'idle';
      setState(s);
      if (s === 'listening' && !sub.textContent.trim()) sub.innerHTML = '<span class="who you">YOU</span><span style="color:var(--ink-3)">正在聆听…</span>';
      if (s === 'idle') {
        stateText.textContent = listening ? '待命中 · 说「贾维斯」' : '已暂停聆听 · 可以打字';
        if (window.hudOnServerIdle) window.hudOnServerIdle();
      }
    }
    else if (m.type === 'screen') { if (m.mode === 'awake') { dormHold = false; dormAsked = false; wakeUI(); sleepUI(30000); } else if (state === 'speaking' || state === 'thinking') dormAsked = true; else dormNow(); }
    else if (m.type === 'wake') { dormHold = false; wakeUI(); clearInterval(typeTimer); openTalk(); sub.innerHTML = '<span class="who you">YOU</span><span style="color:var(--ink-3)">正在聆听…</span>'; }
    else if (m.type === 'you') typeOut('you', m.text, 12);
    else if (m.type === 'jarvis') typeOut('jarvis', m.text, 40, null, m.zh);
    else if (m.type === 'jarvis_stream') subsStream(m.id, m.delta, !!m.done);
    else if (m.type === 'tts_done') { if (window.hudOnTtsDone) window.hudOnTtsDone(m); }
    else if (m.type === 'stop' || m.type === 'barge_in') { clearInterval(typeTimer); if (window.hudStopTts && !(window.hudIsCapturingSpeech && window.hudIsCapturingSpeech())) window.hudStopTts(); }
    else if (m.type === 'level') meter(m.mic, m.wake);
    else if (m.type === 'sys') sysUpdate(m);
    else if (m.type === 'schedule') applySchedule(m.items || []);
    else if (m.type === 'weather') wxUpdate(m);
    else if (m.type === 'trip') tripUpdate(m);
    else if (m.type === 'stats') statsShow(m);
    else if (m.type === 'enroll') enrollUpdate(m);
    else if (m.type === 'not_you') notYou(m);
    else if (m.type === 'brain') brainEvent(m);
    else if (m.type === 'history') subsHistory(m.items);
    else if (m.type === 'machine') { if ((m.action || 'show') === 'show') { if (SHIP) SHIP.hide(); if (OP && OP.state.on) OP.hide(); } machineCommand(m); }
    else if (m.type === 'starship') shipCommand(m);
    else if (m.type === 'skin') skinCommand(m);
    else if (m.type === 'roadster') roadsterCommand(m);
    else if (m.type === 'optimus') optimusCommand(m);
    else if (m.type === 'earth') earthCommand(m);
    else if (m.type === 'earth_data') { if (EW) EW.data(m); }
    else if (m.type === 'holo_list') { if (window.holoLibData) holoLibData(m); }
    else if (m.type === 'holo_locked') { if (window.holoLibLocked) holoLibLocked(m); }
    else if (m.type === 'em') { if (window.emMsg) emMsg(m); }
    else if (m.type === 'hand') handMsg(m);
    else if (m.type === 'hand_frame') handFrame(m);
    else if (m.type === 'heard') { meterHeard.textContent = '听到：' + (m.text || '…'); }
    else if (m.type === 'rejected') { meterHeard.textContent += '（不是唤醒词）'; }
    else if (m.type === 'listen') { document.body.dataset.listen = '1'; listenShow(m.on !== false); }   /* the service supports 暂停聆听 */
    else if (m.type === 'mic') { meterHeard.textContent = m.ok ? '' : m.text; meterHeard.classList.toggle('warn', !m.ok); }
    else if (m.type === 'agents') agentsUpdate(m);
    else if (m.type === 'tts_audio') { if (window.hudPlayTts) window.hudPlayTts(m); }
    else if (m.type === 'wake_ack') { if (window.hudOnWakeAck) window.hudOnWakeAck(m); }
    else if (m.type === 'host_mic_status') { if (window.hudOnHostMicStatus) window.hudOnHostMicStatus(m); }
    else if (m.type === 'host_mic_level') { if (window.hudOnHostMicLevel) window.hudOnHostMicLevel(m); }
    else if (m.type === 'barge_verdict') { if (window.hudOnBargeVerdict) window.hudOnBargeVerdict(m); }
    else if (m.type === 'voiceprint_status') { if (window.VOICEPRINT) window.VOICEPRINT.status(m); }
    else if (m.type === 'hud_ui') {
      const act = m.action || '';
      if (act === 'open_memory_card' && window.MEMORY_HUB) window.MEMORY_HUB.open();
      else if (act === 'close_memory_card' && window.MEMORY_HUB) window.MEMORY_HUB.close();
      else if (act === 'expand_panels') { document.body.classList.remove('clean-hud'); document.body.classList.add('m-panels'); }
      else if (act === 'collapse_panels') { document.body.classList.add('clean-hud'); document.body.classList.remove('m-panels'); }
      else if (act === 'open_brain' && typeof brainOpen === 'function') brainOpen();
      else if (act === 'close_brain' && typeof brainClose === 'function') brainClose();
      else if (act === 'start_voiceprint' && window.VOICEPRINT) window.VOICEPRINT.start();
      else if (act === 'open_browser_view' && window.HUD_BROWSER_PHONE) window.HUD_BROWSER_PHONE.open();
      else if (act === 'close_browser_view' && window.HUD_BROWSER_PHONE) window.HUD_BROWSER_PHONE.close();
      else if (act === 'sleep' && window.hudEnterSleep) window.hudEnterSleep();
    }
    else if (m.type === 'hud_browser') { if (window.HUD_BROWSER_PHONE) HUD_BROWSER_PHONE.msg(m); }
    else if (m.type === 'hud_music') { if (window.HUD_MUSIC_PLAYER) HUD_MUSIC_PLAYER.msg(m); }
    else if (m.type === 'hud_wechat_qr') { if (window.HUD_WECHAT_QR_FLOW) HUD_WECHAT_QR_FLOW.msg(m); }
    else if (m.type === 'memory_hub') { if (window.MEMORY_HUB) MEMORY_HUB.msg(m); }
    else if (m.type === 'llm') { if (m.name) window.JV_NAME = m.name === 'sir' ? '' : m.name; if (m.model) { window.JV_MODEL = m.model; if (typeof bwUpdateHeader === 'function') bwUpdateHeader(); } if (window.ONBOARD) ONBOARD.msg(m); }
}
/* small live meter: shows the mic is picking up sound and how close it came to "Hey Jarvis" */
const meterBox = document.createElement('div');
meterBox.id = 'voiceMeter';
meterBox.innerHTML = '<span class="ml">MIC</span><span class="mbar"><i id="micBar"></i></span><span class="ml">WAKE</span><span class="mbar"><i id="wakeBar"></i></span><span id="meterHeard"></span>';
document.body.appendChild(meterBox);
const micBar = meterBox.querySelector('#micBar'), wakeBar = meterBox.querySelector('#wakeBar'), meterHeard = meterBox.querySelector('#meterHeard');
let wakeHold = 0;
function meter(mic, wake) {
  micBar.style.width = Math.min(100, Math.sqrt(mic || 0) * 140) + '%';
  wakeHold = Math.max(wake || 0, wakeHold * 0.85);
  wakeBar.style.width = Math.min(100, wakeHold * 100) + '%';
  wakeBar.classList.toggle('hot', wakeHold >= 0.25);
}
function liveSend(obj) {
  if (live && live.readyState === 1) { live.send(JSON.stringify(obj)); return true; }
  if (sseActive && sseClientId) {
    /* keepalive has a 64KB browser cap; PCM16 voice_audio base64 can exceed it. */
    fetch('/api/hud/send', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_id: sseClientId, payload: obj }),
      keepalive: obj.type !== 'voice_audio',
    }).catch(() => {});
    return true;
  }
  return false;
}
window.liveSend = liveSend;
/* Immediate reconnect after WeChat activation (the previous socket may have been closed with 4403). */
window.hudReconnectLive = () => {
  const old = live; live = null;
  if (old) { try { old.onclose = null; old.close(); } catch (_) {} }
  teardownSse();
  connectVoice();
};
const demoHandle = handle;
handle = q => { q = q.trim(); if (!q) return; if (window.hudWakeUp) window.hudWakeUp(); if (window.hudUnlockAudio) window.hudUnlockAudio(); if (window.hudStopTts) window.hudStopTts(); if (liveSend({ type: 'text', text: q, tts: typeof voiceOn !== 'undefined' ? !!voiceOn : false })) { openTalk(); typeOut('you', q, 12); } else demoHandle(q); };
addEventListener('keydown', e => { if (e.key === 'Escape') { if (window.HUD_BROWSER_PHONE && HUD_BROWSER_PHONE.isOpen()) return; liveSend({ type: 'interrupt' }); } }, true);
const demoStart = startListen, demoStop = stopListen;
/* 暂停聆听: one button (and the M key) stops Jarvis hearing anything, wake word included, until it is
   pressed again. For live streams and meetings where other people talk. Typing still works. */
const listenBtn = document.createElement('button');
listenBtn.id = 'listenToggle'; listenBtn.type = 'button';
document.body.appendChild(listenBtn);
let listening = true;
function listenShow(on) {
  listening = on;
  document.body.classList.toggle('muted', !on);
  listenBtn.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><rect x="9" y="3" width="6" height="11" rx="3"></rect><path d="M5 11a7 7 0 0 0 14 0"></path><path d="M12 18v3"></path>' + (on ? '' : '<path d="M4 4l16 16"></path>') + '</svg><span>' + (on ? '聆听中' : '已暂停聆听') + '</span>';
  listenBtn.title = on ? '点一下（或按 M）暂停聆听：贾维斯不再听任何声音' : '点一下（或按 M）恢复聆听';
  listenBtn.setAttribute('aria-pressed', String(!on));
  ['#mic', '#btnMic'].forEach(q => { const b = document.querySelector(q); if (b) b.setAttribute('aria-label', on ? '暂停聆听' : '恢复聆听'); });
  meterHeard.classList.remove('warn');
  meterHeard.textContent = on ? '' : '已暂停聆听，再按一次恢复';
  if (state === 'idle') stateText.textContent = on ? '待命中 · 说「贾维斯」' : '已暂停聆听 · 可以打字';
  if (!on) micBar.style.width = wakeBar.style.width = '0%';
}
function listenToggle() { if (window.hudToggleWebMic) return window.hudToggleWebMic(); liveSend({ type: 'listen', on: !listening }); }
window.listenToggle = listenToggle;
listenBtn.addEventListener('click', e => { e.stopPropagation(); listenToggle(); });
addEventListener('keydown', e => {
  const t = document.activeElement;
  if ((e.key === 'm' || e.key === 'M') && !e.metaKey && !e.ctrlKey && !e.altKey && !e.repeat && (live || sseActive)
      && !(t && (/INPUT|TEXTAREA|SELECT/.test(t.tagName) || t.isContentEditable))) { e.preventDefault(); listenToggle(); }
});
listenShow(true);
startListen = () => { if (window.hudToggleWebMic) return window.hudToggleWebMic(); if (!live && !sseActive) return demoStart(); openTalk(); clearInterval(typeTimer); sub.innerHTML = '<span class="who">JARVIS</span>直接说「贾维斯」，我一直在听。'; };
stopListen = () => { if (window.hudStopWebMic && window.hudIsWebRec && window.hudIsWebRec()) return window.hudStopWebMic(true); if (!live && !sseActive) demoStop(); };
connectVoice();
