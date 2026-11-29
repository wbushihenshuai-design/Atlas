'use strict';
/* <<voiceprint */
/* ---- Owner Voiceprint Enrollment & Management (Liquid-Glass Squircle Modal) ----
   1. 3 short Mandarin lines; automatically activates Web Mic so user just speaks naturally;
   2. Persists 96-dim speaker timbre template on server (`owner_voiceprint.json`);
   3. Accessible via bottom composer `声线` pill, top-right menu, or saying "录入声线". */
(() => {
  const ENR = { el: null, lines: [], got: 0, enrolled: false, samples: 0, open: false, startedMicHere: false };

  function ensureCard() {
    if (ENR.el) return ENR.el;
    const css = document.createElement('style');
    css.textContent = `
#enrollCard{position:fixed;left:50%;top:50%;transform:translate(-50%,-50%) scale(.96);z-index:75;width:min(560px,calc(100vw - 28px));padding:22px 24px 18px;
  border-radius:26px;border:1px solid rgba(255,255,255,.22);
  background:radial-gradient(200px 60px at 50% -6px,rgba(255,208,154,.20),rgba(92,158,255,.14) 52%,transparent 100%),linear-gradient(180deg,rgba(24,26,33,.86),rgba(11,12,16,.94));
  backdrop-filter:blur(42px) saturate(190%);-webkit-backdrop-filter:blur(42px) saturate(190%);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.28),0 28px 72px rgba(0,0,0,.72);
  opacity:0;pointer-events:none;transition:opacity .28s ease,transform .32s cubic-bezier(.2,.8,.2,1);color:var(--ink)}
#enrollCard.on{opacity:1;transform:translate(-50%,-50%) scale(1);pointer-events:auto}
#enrollCard .eh{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:6px}
#enrollCard h3{margin:0;font-weight:500;font-size:16px;letter-spacing:.04em;display:flex;align-items:center;gap:8px}
#enrollCard h3 .pip{width:8px;height:8px;border-radius:50%;background:#60DCB4;box-shadow:0 0 10px rgba(96,220,180,.7)}
#enrollCard .x{width:28px;height:28px;border-radius:50%;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.07);color:var(--ink-2);cursor:pointer;display:grid;place-items:center;font-size:15px}
#enrollCard .x:hover{background:rgba(255,255,255,.15);color:#fff}
#enrollCard p.s{margin:0 0 14px;color:var(--ink-2);font-size:12.5px;line-height:1.55}
#enrollCard ol{margin:0;padding:0;list-style:none;display:flex;flex-direction:column;gap:9px}
#enrollCard li{padding:11px 14px;border:1px solid rgba(255,255,255,.10);border-radius:14px;background:rgba(255,255,255,.035);color:var(--ink-3);font-size:14.5px;transition:all .26s;display:flex;gap:10px;align-items:center}
#enrollCard li i{font-style:normal;font-family:var(--f-latin);font-size:11px;width:18px;height:18px;border-radius:50%;background:rgba(255,255,255,.07);display:grid;place-items:center;color:var(--ink-3);flex:none}
#enrollCard li.en-now{color:#F6F8FC;border-color:rgba(140,195,255,.45);background:rgba(92,158,255,.10);box-shadow:0 0 22px rgba(92,158,255,.16);font-size:15.5px}
#enrollCard li.en-now i{background:#F6F8FC;color:#0B0D11;font-weight:600}
#enrollCard li.en-done{color:#9CF5DA;border-color:rgba(96,220,180,.35);background:rgba(60,224,181,.08)}
#enrollCard li.en-done i{background:#60DCB4;color:#081C15;font-weight:600}
#enrollCard .f{margin-top:14px;font-size:12px;color:var(--ink-2);display:flex;align-items:center;justify-content:space-between;gap:10px}
#enrollCard .acts{display:flex;gap:8px;align-items:center}
#enrollCard .btn-sm{border-radius:999px;padding:5px 12px;font-size:11.5px;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.07);color:var(--ink-2);cursor:pointer}
#enrollCard .btn-sm:hover{background:rgba(255,255,255,.14);color:#fff}`;
    document.head.appendChild(css);
    ENR.el = document.createElement('div');
    ENR.el.id = 'enrollCard';
    document.body.appendChild(ENR.el);
    return ENR.el;
  }

  function syncBadges() {
    const pill = document.getElementById('barVoiceprint');
    const lbl = document.getElementById('barVpLabel');
    if (pill && lbl) {
      pill.classList.toggle('enrolled', !!ENR.enrolled);
      lbl.textContent = ENR.enrolled ? '声纹 ✓' : '声线';
      pill.title = ENR.enrolled
        ? '主人声纹已绑定（仅回应您的「贾维斯」唤醒；点击可重录或清除）'
        : '点击录入主人专属声线（唤醒词：贾维斯）';
    }
    const menuBtn = document.getElementById('btnMenuVoiceprint');
    if (menuBtn) {
      menuBtn.innerHTML = '主人声线<b>' + (ENR.enrolled ? '已绑定' : '未录入') + '</b>';
    }
  }

  function closeCard(notifyServer = true) {
    if (!ENR.el) return;
    ENR.open = false;
    ENR.el.classList.remove('on');
    if (window.hudSetEnrolling) window.hudSetEnrolling(false);
    if (notifyServer && ENR.startedMicHere && window.hudStopWebMic) {
      window.hudStopWebMic(false);
    }
    ENR.startedMicHere = false;
    if (notifyServer && window.liveSend) window.liveSend({ type: 'voiceprint_cancel' });
  }

  function startEnrollFlow() {
    ensureCard();
    ENR.startedMicHere = !(window.hudIsWebRec && window.hudIsWebRec());
    if (window.hudSetEnrolling) window.hudSetEnrolling(true);
    if (window.hudEnsureMicForEnroll) window.hudEnsureMicForEnroll();
    if (window.liveSend && window.liveSend({ type: 'voiceprint_start', tts: true })) {
      return;
    }
    enrollUpdate({
      start: true,
      lines: [
        '贾维斯，我是你的主人，记住我的声音。',
        '贾维斯，帮我看看今天的日程和系统状态。',
        '以后只有听到我的声线，你才响应唤醒。',
      ],
      got: 0,
    });
  }

  function enrollUpdate(m) {
    if (!m) return;
    if (m.cancelled) {
      closeCard(false);
      return;
    }
    if (m.status) {
      ENR.enrolled = !!m.status.enrolled;
      ENR.samples = Number(m.status.samples || 0);
      syncBadges();
    }
    const el = ensureCard();
    if (m.start) {
      ENR.lines = m.lines || [];
      ENR.got = 0;
      ENR.open = true;
      if (window.hudSetEnrolling) window.hudSetEnrolling(true);
      if (window.hudEnsureMicForEnroll) window.hudEnsureMicForEnroll();
      el.innerHTML = `
        <div class="eh">
          <h3><span class="pip"></span>录入主人专属声线</h3>
          <button type="button" class="x" id="enrClose" aria-label="关闭">×</button>
        </div>
        <p class="s">麦克风已就绪：请用自然音量依次读出高亮句子，每读完一句停顿半秒会自动跳到下一句。完成后唤醒词「贾维斯」将绑定您的声纹。</p>
        <ol>${ENR.lines.map((l, i) => `<li><i>${i + 1}</i><span>${escapeHtml(l)}</span></li>`).join('')}</ol>
        <div class="f">
          <span id="enrollMsg">正在听第 1 句…</span>
          <div class="acts">
            ${ENR.enrolled ? '<button type="button" class="btn-sm" id="enrClear">清除已存声纹</button>' : ''}
            <span id="enrollCount">0 / ${ENR.lines.length}</span>
          </div>
        </div>`;
      el.querySelector('#enrClose').onclick = () => closeCard(true);
      const clr = el.querySelector('#enrClear');
      if (clr) {
        clr.onclick = () => {
          if (window.liveSend) window.liveSend({ type: 'voiceprint_clear' });
          ENR.enrolled = false;
          syncBadges();
          closeCard(false);
        };
      }
      el.classList.add('on');
    }
    if (!el.classList.contains('on')) return;
    if (m.got != null) ENR.got = m.got;
    if (m.done) ENR.got = ENR.lines.length;
    el.querySelectorAll('li').forEach((li, i) => {
      li.classList.toggle('en-done', i < ENR.got);
      li.classList.toggle('en-now', i === ENR.got && !m.done);
      const ic = li.querySelector('i');
      if (ic) ic.textContent = i < ENR.got ? '✓' : String(i + 1);
    });
    const msg = el.querySelector('#enrollMsg');
    const cnt = el.querySelector('#enrollCount');
    if (cnt) cnt.textContent = `${ENR.got} / ${ENR.lines.length}`;
    if (m.short && msg) msg.textContent = '刚才那句声音偏短或偏轻，请完整读出当前高亮句子…';
    else if (m.ok && msg && !m.done) msg.textContent = `已采集第 ${ENR.got} 句，请读第 ${ENR.got + 1} 句…`;
    if (m.done) {
      ENR.enrolled = true;
      syncBadges();
      if (window.hudSetEnrolling) window.hudSetEnrolling(false);
      if (msg) msg.textContent = '✓ 声线绑定完成！今后只有您的声音说「贾维斯」才会唤醒。';
      setTimeout(() => closeCard(false), 2600);
    }
    if (m.error) {
      if (window.hudSetEnrolling) window.hudSetEnrolling(false);
      if (msg) msg.textContent = '录入未完成：' + m.error;
      setTimeout(() => closeCard(false), 3800);
    }
  }

  function notYou(m) {
    try {
      if (typeof meterHeard !== 'undefined' && meterHeard) meterHeard.textContent = '声纹不匹配，已忽略';
      openTalk();
      sub.innerHTML = '<span class="who">JARVIS</span>检测到非主人声线，已保持待命。';
      scheduleClose(2400);
    } catch (_) {}
  }

  const barVp = document.getElementById('barVoiceprint');
  if (barVp) barVp.addEventListener('click', startEnrollFlow);

  const pop = document.getElementById('menuPop');
  if (pop) {
    const mb = document.createElement('button');
    mb.type = 'button';
    mb.id = 'btnMenuVoiceprint';
    mb.innerHTML = '主人声线<b>未录入</b>';
    mb.onclick = e => { e.stopPropagation(); pop.hidden = true; startEnrollFlow(); };
    pop.insertBefore(mb, pop.firstElementChild);
  }

  window.enrollUpdate = enrollUpdate;
  window.notYou = notYou;
  window.VOICEPRINT = {
    start: startEnrollFlow,
    close: closeCard,
    status(st) {
      if (!st) return;
      ENR.enrolled = !!st.enrolled;
      ENR.samples = Number(st.samples || 0);
      syncBadges();
    },
    isEnrolled: () => ENR.enrolled,
  };
})();
/* voiceprint>> */