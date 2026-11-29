'use strict';
/* ---------------- interaction ---------------- */
const sub = $('#subtitle'), stateText = $('#stateText'), mState = $('#mState'), badge = $('#badge'), input = $('#cmd');
const STATE_LABEL = { idle: '待命中', listening: '正在聆听…', thinking: '思考中…', speaking: '正在回答', boot: '启动中…' };
function syncMobileState() {
  if (!mState) return;
  if (document.body.classList.contains('web-rec')) mState.textContent = '正在听你说话…';
  else if (document.body.classList.contains('voice-sleep') && window.hudIsWebRec && window.hudIsWebRec()) mState.textContent = '待唤醒 · 说「贾维斯」';
  else if (document.body.classList.contains('web-listen') && state === 'idle') mState.textContent = '持续监听中 · 直接说';
  else mState.textContent = STATE_LABEL[state] || '待命中';
}
window.hudSyncMobileState = syncMobileState;
let closeT = null;
function openTalk() { clearTimeout(closeT); document.body.classList.add('talk'); }
function scheduleClose(ms = 6000) { clearTimeout(closeT); closeT = setTimeout(() => { if (state === 'idle' && document.activeElement !== input && !input.value && !(approvalBox && approvalBox.isConnected)) document.body.classList.remove('talk'); }, ms); }
let dormT = 0, dormAsked = false, dormHold = false;   /* asked: go to standby once Jarvis finishes speaking; hold: stay there until the next "Hey Jarvis" */
function wakeUI() { if (dormHold) return; clearTimeout(dormT); document.body.classList.remove('dormant'); }
function dormNow() { clearTimeout(dormT); dormAsked = false; dormHold = true; holoHide(); document.body.classList.add('dormant'); }
function sleepUI() {                 /* Soma desktop edition stays visible unless explicit standby ("休息吧") is asked */
  clearTimeout(dormT);
}
addEventListener('keydown', e => { if (!e.metaKey && !e.ctrlKey && document.body.classList.contains('dormant')) { dormHold = false; wakeUI(); sleepUI(30000); } }, true);
addEventListener('pointerdown', () => { if (document.body.classList.contains('dormant')) { dormHold = false; wakeUI(); sleepUI(30000); } }, true);
function setState(s) { if (dormAsked && s !== 'speaking' && s !== 'thinking') dormNow(); if (s === 'listening' || s === 'thinking' || s === 'speaking') wakeUI(); else if (s === 'idle' && !document.body.classList.contains('dormant')) sleepUI(); state = s; document.body.dataset.state = s; stateText.textContent = STATE_LABEL[s]; syncMobileState(); badge.textContent = s === 'listening' ? 'LISTENING' : 'THINKING'; if (s === 'listening' || s === 'thinking' || s === 'speaking') openTalk(); else if (s === 'idle') scheduleClose(); }
let typeTimer = null;
