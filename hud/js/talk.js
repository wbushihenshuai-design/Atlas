'use strict';

let voiceOn = true;
function syncBarModeLabel() {
  const lb = document.getElementById('barModeLabel');
  if (lb) lb.textContent = voiceOn ? 'Auto' : '静音';
}
$('#btnVoice').addEventListener('click', e => { voiceOn = !voiceOn; e.currentTarget.setAttribute('aria-pressed', String(voiceOn)); e.currentTarget.querySelector('b').textContent = voiceOn ? '开' : '关'; syncBarModeLabel(); if (!voiceOn) try { speechSynthesis.cancel(); } catch (_) {} });
const barPlus = document.getElementById('barPlus');
if (barPlus) barPlus.addEventListener('click', () => { if (typeof brainOpen === 'function') brainOpen(); });
const barMem = document.getElementById('barMem');
if (barMem) barMem.addEventListener('click', () => { if (window.MEMORY_HUB && typeof window.MEMORY_HUB.open === 'function') window.MEMORY_HUB.open(); else if (typeof brainOpen === 'function') { brainOpen(); if (typeof brainTab === 'function') brainTab('ab'); } });
const barMode = document.getElementById('barMode');
if (barMode) barMode.addEventListener('click', () => { const bv = document.getElementById('btnVoice'); if (bv) bv.click(); });
/* slim capsule: the single + button opens a frosted popover carrying every quick
   control (their original IDs/listeners stay untouched); outside click / Escape /
   picking an item closes it again */
const barMore = document.getElementById('barMore');
const barPop = document.getElementById('barPop');
function barPopSet(on) {
  if (!barMore || !barPop) return;
  barPop.hidden = !on;
  barMore.setAttribute('aria-expanded', String(on));
}
if (barMore) barMore.addEventListener('click', e => { e.stopPropagation(); barPopSet(barPop.hidden); });
if (barPop) barPop.addEventListener('click', e => { if (e.target.closest('button')) barPopSet(false); });
document.addEventListener('click', e => { if (!e.target.closest('.bar-in')) barPopSet(false); });
/* window-capture + stopImmediatePropagation: Escape closes the popover first,
   without also reaching the browser pane's own window-level Escape listener */
window.addEventListener('keydown', e => {
  if (e.key === 'Escape' && barPop && !barPop.hidden) { e.stopImmediatePropagation(); barPopSet(false); barMore.focus(); }
}, true);
const btnMobPanels = $('#btnMobPanels');
const btnPanelsToggle = $('#btnPanelsToggle');
function toggleHudPanels() {
  if (innerWidth <= 900) {
    const on = document.body.classList.toggle('m-panels');
    if (btnMobPanels) { btnMobPanels.setAttribute('aria-pressed', String(on)); btnMobPanels.querySelector('b').textContent = on ? '已展开' : '已收起'; }
    if (btnPanelsToggle) btnPanelsToggle.setAttribute('aria-pressed', String(on));
  } else {
    const clean = document.body.classList.toggle('clean-hud');
    const expanded = !clean;
    if (btnMobPanels) { btnMobPanels.setAttribute('aria-pressed', String(expanded)); btnMobPanels.querySelector('b').textContent = expanded ? '已展开' : '已收起'; }
    if (btnPanelsToggle) btnPanelsToggle.setAttribute('aria-pressed', String(expanded));
  }
  $('#menuPop').hidden = true;
  $('#btnMenu').setAttribute('aria-expanded', 'false');
}
if (btnMobPanels) btnMobPanels.addEventListener('click', toggleHudPanels);
if (btnPanelsToggle) btnPanelsToggle.addEventListener('click', toggleHudPanels);
function speak(text, onEnd) {
  setState('speaking');
  let ended = false; const finish = () => { if (ended) return; ended = true; if (state === 'speaking') setState('idle'); onEnd && onEnd(); };
  typeOut('jarvis', text, 55);
  const fallback = setTimeout(finish, Math.max(2600, text.length * 190));
  if (voiceOn && 'speechSynthesis' in window) {
    try {
      speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(text); u.lang = 'zh-CN'; u.rate = 1.05; u.pitch = 0.85;
      const v = speechSynthesis.getVoices().find(v => /zh/i.test(v.lang)); if (v) u.voice = v;
      u.onend = () => { clearTimeout(fallback); setTimeout(finish, 200); };
      speechSynthesis.speak(u);
    } catch (_) {}
  }
}

const focusTimers = {};
function focusPanel(id) { const el = document.getElementById(id); if (!el) return; el.classList.remove('is-focus'); void el.offsetWidth; el.classList.add('is-focus'); clearTimeout(focusTimers[id]); focusTimers[id] = setTimeout(() => el.classList.remove('is-focus'), 6000); if (innerWidth <= 900 && document.body.classList.contains('m-panels')) el.scrollIntoView({ behavior: 'smooth', block: 'center' }); }

let approvalBox = null;

function respond(q) {
  const { cur, next } = schedInfo();
  if (/安排|日程|会议|今天.*(干|做)|几点/.test(q)) {
    focusPanel('pSched');
    const left = SCHED.filter((s, i) => i >= (cur >= 0 ? cur : next >= 0 ? next : SCHED.length)).length;
    if (cur >= 0) return `现在是${SCHED[cur][2]}，到 ${SCHED[cur][1]} 结束。今天还剩 ${left} 项安排。`;
    if (next >= 0) return `今天还有 ${left} 项安排。下一项是 ${SCHED[next][0]} 的${SCHED[next][2]}，内容是${SCHED[next][3]}。`;
    return '今天的安排都结束了。要我帮你把明天的计划排一下吗？';
  }
  if (/天气|出行|下雨|温度|穿|路况|通勤/.test(q)) { focusPanel('pWeather'); return '上海今天多云，18 度，空气优。明天 16 到 24 度。去张江科学城现在出发大约 32 分钟，路上畅通。'; }
  if (/大脑|任务|学习|复盘|agent/i.test(q)) { focusPanel('pAgents'); return '语音服务没连上，左边的 Agent 面板暂时没有实时数据。'; }
  if (/汇报|总结|进度|工作|完成/.test(q)) {
    focusPanel('pReport');
    const rest = TASKS.filter(t => t[1] < 100).map(t => t[0].replace(/\s*\(.*\)/, '')).join('、');
    return `今天 12 项任务完成了 ${done} 项，进度 ${Math.round(done / 12 * 100)}%。还没做完的是${rest}。`;
  }
  if (/你好|在吗|贾维斯|jarvis/i.test(q)) return '我在。有什么需要？';
  return '我在。语音服务还没连上，现在只能演示日程和天气。';
}

let busy = false;
let handle = function (q) {
  q = q.trim(); if (!q) return;
  try { speechSynthesis.cancel(); } catch (_) {}
  busy = true;
  typeOut('you', q, 18, () => {
    setState('thinking');
    setTimeout(() => { const ans = respond(q); speak(ans, () => { busy = false; }); }, 1100 + Math.random() * 500);
  });
};

const SAMPLES = ['今天 20:00 安排系统复盘', '添加待办：测试贾维斯声纹', '拆解猛禽发动机给我看看', '看看地球此刻'];
$('#chips').innerHTML = SAMPLES.map(s => `<button type="button" class="chip">${s}</button>`).join('');
document.querySelectorAll('.chip').forEach(c => c.addEventListener('click', () => handle(c.textContent)));
$('#form').addEventListener('submit', e => { e.preventDefault(); const v = input.value; input.value = ''; handle(v); });
$('#btnSearch').addEventListener('click', () => { openTalk(); input.focus(); });
$('#knob').addEventListener('click', () => { openTalk(); input.focus(); });
input.addEventListener('focus', openTalk); input.addEventListener('blur', () => scheduleClose(4000));
$('#btnMic').addEventListener('click', () => toggleListen());
$('#btnMenu').addEventListener('click', e => { const pop = $('#menuPop'); pop.hidden = !pop.hidden; e.currentTarget.setAttribute('aria-expanded', String(!pop.hidden)); });
document.addEventListener('click', e => { if (!e.target.closest('.menu-wrap')) { $('#menuPop').hidden = true; $('#btnMenu').setAttribute('aria-expanded', 'false'); } });
// Entries can close the menu themselves; keep its accessibility state in sync.
new MutationObserver(() => $('#btnMenu').setAttribute('aria-expanded', String(!$('#menuPop').hidden)))
  .observe($('#menuPop'), {attributes: true, attributeFilter: ['hidden']});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && !$('#menuPop').hidden) {
    e.stopPropagation(); $('#menuPop').hidden = true; $('#btnMenu').focus();
  }
});

let listenTimer = null, sampleIdx = 0, heard = '';
function startListen() {
  if (state === 'listening') return;
  try { speechSynthesis.cancel(); } catch (_) {}
  clearInterval(typeTimer); setState('listening');
  heard = SAMPLES[sampleIdx++ % SAMPLES.length];
  sub.innerHTML = '<span class="who you">YOU</span><span style="color:var(--ink-3)">正在聆听…</span>';
  let i = 0; clearInterval(listenTimer);
  setTimeout(() => { listenTimer = setInterval(() => { if (state !== 'listening') return clearInterval(listenTimer); i = Math.min(heard.length, i + 1); sub.innerHTML = '<span class="who you">YOU</span>' + escapeHtml(heard.slice(0, i)) + '<span class="caret"></span>'; }, 90); }, 500);
}
function stopListen() {
  if (state !== 'listening') return; clearInterval(listenTimer);
  setState('thinking');
  sub.innerHTML = '<span class="who you">YOU</span>' + escapeHtml(heard);
  setTimeout(() => speak(respond(heard)), 1100);
}
let clickListen = null;
function toggleListen() {
  if (window.hudToggleWebMic) {
    clearTimeout(clickListen);
    return window.hudToggleWebMic();
  }
  if (state === 'listening') { clearTimeout(clickListen); stopListen(); } else { startListen(); clearTimeout(clickListen); clickListen = setTimeout(stopListen, 3200); }
}
$('#mic').addEventListener('click', toggleListen);
addEventListener('keydown', e => {
  const typing = document.activeElement === input;
  if (e.code === 'Space' && !typing && !e.repeat && !(document.activeElement && /BUTTON/.test(document.activeElement.tagName))) { e.preventDefault(); clearTimeout(clickListen); if (window.hudWakeOrArmMic) window.hudWakeOrArmMic(); else startListen(); }
  else if (e.key === 'Escape') { try { speechSynthesis.cancel(); } catch (_) {} clearInterval(typeTimer); clearInterval(listenTimer); clearTimeout(clickListen); if (approvalBox && approvalBox.isConnected) approvalBox.querySelector('.no').click(); setState('idle'); sub.innerHTML = '<span class="who">JARVIS</span>好的，已停止。'; }
  else if ((e.key === 'k' && (e.metaKey || e.ctrlKey)) || (e.key === '/' && !typing)) { e.preventDefault(); openTalk(); input.focus(); }
});
addEventListener('keyup', e => { if (e.code === 'Space' && state === 'listening' && document.activeElement !== input && !(window.hudIsWebRec && window.hudIsWebRec())) stopListen(); });
/* while a machine hologram is live, a click on the core belongs to the hologram (machine.js) */
const machListen = toggleListen;
toggleListen = (...a) => { if (machLive()) return; return machListen(...a); };
