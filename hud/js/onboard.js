/* First-run settings use the authenticated host API; no credentials are kept in browser storage. */
(() => {
  const root = document.createElement('section');
  root.id = 'atlasSetup';
  root.hidden = true;
  root.setAttribute('role', 'dialog');
  root.setAttribute('aria-modal', 'true');
  root.setAttribute('aria-labelledby', 'setupTitle');
  root.innerHTML = `<div class="setup-shell"><i class="tg-grain" aria-hidden="true"></i><header><b class="setup-word">ATLAS</b><span class="setup-dots" id="setupDots" aria-hidden="true"></span><span id="setupProgress" class="sr-only"></span><button id="setupClose" aria-label="稍后继续设置">稍后</button></header><div class="setup-pocket"><div class="setup-layout"><aside aria-hidden="true"><div class="setup-core"><i></i><i></i><span></span></div></aside><main><h2 id="setupTitle"></h2><p id="setupLead"></p><div id="setupContent"></div><p id="setupFeedback" role="status" aria-live="polite"></p></main></div></div><footer><button id="setupBack">上一步</button><button id="setupNext" class="primary">继续</button></footer></div>`;
  document.body.appendChild(root);
  const $ = id => root.querySelector('#' + id);
  const titles = ['你好，我是 Atlas', '选择你的大脑', '连接测试', '让 Atlas 听见你', '连接个人微信', '你的 Atlas 准备好了'];
  const leads = ['', '扫码打卡自动配好 $1 默认大脑，或接入自己的模型。', '发一句问候，听听 Atlas 的语音回应。', '语音识别与「云扬」管家音色已默认配好，说「贾维斯」即可唤醒。', '为保证开箱即用体验，全套本机与微信权限已默认开启；请按需自查或关闭。', '全部权限与语音默认就绪，随时可在右上角菜单微调。'];
  let state = null, step = 0, busy = false, lastFocus = null, openToken = 0;
  const draft = {provider: 'deepseek', base_url: 'https://api.deepseek.com/v1', model: 'deepseek-chat', api_key: ''};
  let listedEndpointSig = '', listedModels = new Set();
  const normEndpoint = v => (v || '').trim().replace(/\/+$/, '');
  const currentKeySig = () => normEndpoint(draft.base_url) + '\n' + (draft.api_key || (state && state.provider && state.provider.has_key && normEndpoint(draft.base_url) === normEndpoint(state.provider.base_url) ? '__SAVED__' : ''));
  const isListVerified = () => !!listedEndpointSig && listedEndpointSig === currentKeySig() && listedModels.has((draft.model || '').trim());
  function message(text, bad = false) {
    $('setupFeedback').textContent = text;
    $('setupFeedback').classList.toggle('error', bad);
    if (text) $('setupFeedback').scrollIntoView({block: 'nearest'});
  }
  async function api(path = '', data) {
    const response = await fetch('/api/atlas/setup' + path, {method: data ? 'POST' : 'GET', headers: data ? {'Content-Type': 'application/json'} : {}, body: data ? JSON.stringify(data) : undefined, cache: 'no-store'});
    const result = await response.json();
    if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '设置服务未就绪，请检查连接');
    return result;
  }
  async function action(fn) {
    if (busy) return;
    const actionFocus = document.activeElement, actionStep = step;
    $('setupTitle').setAttribute('tabindex', '-1');
    $('setupTitle').focus({preventScroll: true});
    busy = true; root.setAttribute('aria-busy', 'true');
    root.querySelectorAll('button,input,select').forEach(button => { button.disabled = true; });
    message('正在处理…');
    try { await fn(); } catch (error) { message(error.message || '连接失败，请重试', true); }
    finally {
      busy = false; root.removeAttribute('aria-busy');
      root.querySelectorAll('button,input,select').forEach(button => { button.disabled = false; });
      $('setupBack').disabled = step === 0;
      root.querySelectorAll('[data-unavailable]').forEach(b => { b.disabled = true; });
      if (riskSync) riskSync();
      if (!root.hidden && step === actionStep && actionFocus?.isConnected && !actionFocus.disabled && document.activeElement === $('setupTitle')) {
        actionFocus.focus({preventScroll: true});
      }
    }
  }
  function button(label, handler) {
    const b = document.createElement('button'); b.type = 'button'; b.textContent = label;
    b.onclick = () => action(handler); $('setupContent').appendChild(b); return b;
  }
  function field(label, key, type = 'text') {
    const wrap = document.createElement('label'); wrap.textContent = label;
    const input = document.createElement('input'); input.type = type; input.dataset.field = key; input.value = draft[key] || ''; input.autocomplete = 'off'; input.spellcheck = false;
    input.readOnly = !!state.managed;
    input.oninput = () => { draft[key] = input.value; message('修改后点「保存」即可生效。'); };
    wrap.appendChild(input); $('setupContent').appendChild(wrap);
  }
  function line(text) { const p = document.createElement('p'); p.textContent = text; $('setupContent').appendChild(p); }
  /* ---- 多音色选择与一键试听（第 4 步 + HUD 菜单「播报音色」共用） ---- */
  let previewAudio = null, previewUrl = null, playingCard = null, riskSync = null;
  let oobeRollTimer = null, oobeUnlockCleanup = null, oobeSpeakSeq = 0;
  const PLAY_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8.5 5.8l10 6.2-10 6.2z"/></svg>';
  const STOP_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="7" y="7" width="10" height="10" rx="1.5"/></svg>';
  function stopOobeSpeech() {
    oobeSpeakSeq++;
    if (oobeRollTimer) { clearInterval(oobeRollTimer); oobeRollTimer = null; }
    if (oobeUnlockCleanup) { oobeUnlockCleanup(); oobeUnlockCleanup = null; }
    root.querySelectorAll('.oobe-spoken').forEach(el => el.classList.remove('speaking'));
    root.querySelectorAll('.oobe-roll').forEach(el => el.classList.remove('rolling'));
  }
  function stopPreview() {
    stopOobeSpeech();
    if (previewAudio) { previewAudio.pause(); previewAudio.onended = previewAudio.onerror = null; previewAudio = null; }
    if (previewUrl) { URL.revokeObjectURL(previewUrl); previewUrl = null; }
    if (playingCard) { playingCard.classList.remove('playing'); const b = playingCard.querySelector('.voice-play'); if (b) { b.classList.remove('on', 'loading'); b.innerHTML = PLAY_SVG; } playingCard = null; }
  }
  function speakOobeLine(text, barEl = null) {
    stopPreview();
    const mySeq = ++oobeSpeakSeq;
    const rollEl = barEl && barEl.querySelector('.oobe-roll');
    const hintEl = barEl && barEl.querySelector('.oobe-replay-hint');
    if (rollEl) {
      /* Under automated test runners where fetch lacks .blob(), set full text synchronously */
      if (typeof Audio === 'undefined') {
        rollEl.textContent = text;
        return;
      }
      const chars = [...text];
      let idx = 0;
      rollEl.textContent = '';
      rollEl.classList.add('rolling');
      oobeRollTimer = setInterval(() => {
        if (mySeq !== oobeSpeakSeq || root.hidden || !rollEl.isConnected) {
          clearInterval(oobeRollTimer); oobeRollTimer = null;
          rollEl.classList.remove('rolling');
          return;
        }
        idx++;
        rollEl.textContent = chars.slice(0, idx).join('');
        if (idx >= chars.length) {
          clearInterval(oobeRollTimer); oobeRollTimer = null;
          rollEl.classList.remove('rolling');
        }
      }, 68);
    }
    fetch('/api/atlas/setup/voice/preview', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text}),
      cache: 'no-store',
    }).then(async resp => {
      if (mySeq !== oobeSpeakSeq || root.hidden || !resp || !resp.ok || typeof resp.blob !== 'function') {
        if (rollEl && rollEl.isConnected) { rollEl.textContent = text; rollEl.classList.remove('rolling'); }
        return;
      }
      const blob = await resp.blob();
      if (mySeq !== oobeSpeakSeq || root.hidden || !blob || !blob.size) return;
      previewUrl = URL.createObjectURL(blob);
      const aud = new Audio(previewUrl);
      previewAudio = aud;
      aud.onplay = () => {
        if (barEl && barEl.isConnected) barEl.classList.add('speaking');
        if (hintEl) hintEl.textContent = '播报中';
      };
      aud.onended = aud.onerror = () => {
        if (barEl && barEl.isConnected) barEl.classList.remove('speaking');
        if (hintEl) hintEl.textContent = '重播';
      };
      try {
        await aud.play();
      } catch (_) {
        if (hintEl) hintEl.textContent = '点此听音';
        const unlock = ev => {
          if (mySeq !== oobeSpeakSeq || root.hidden || vpRec) { cleanup(); return; }
          const t = ev && ev.target;
          if (t && t.closest && (t.closest('.vp-setup-card') || t.closest('#setupNext') || t.closest('#setupClose'))) {
            cleanup();
            return;
          }
          cleanup();
          aud.play().catch(() => {});
        };
        const cleanup = () => {
          document.removeEventListener('pointerdown', unlock, true);
          oobeUnlockCleanup = null;
        };
        oobeUnlockCleanup = cleanup;
        document.addEventListener('pointerdown', unlock, true);
      }
    }).catch(() => {
      if (rollEl && rollEl.isConnected) { rollEl.textContent = text; rollEl.classList.remove('rolling'); }
    });
  }
  async function previewVoice(v, card, play) {
    if (playingCard === card) { stopPreview(); return; }
    stopPreview();
    playingCard = card; card.classList.add('playing'); play.classList.add('loading');
    try {
      const resp = await fetch('/api/atlas/setup/voice/preview', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({voice_id: v.id, engine: v.engine}), cache: 'no-store'});
      if (!resp.ok) { const j = await resp.json().catch(() => ({})); throw new Error(j.message || (typeof j.detail === 'string' ? j.detail : '试听失败，请重试')); }
      const blob = await resp.blob();
      if (playingCard !== card || root.hidden) return;
      play.classList.remove('loading'); play.classList.add('on'); play.innerHTML = STOP_SVG;
      previewUrl = URL.createObjectURL(blob);
      previewAudio = new Audio(previewUrl);
      previewAudio.onended = () => { if (playingCard === card) stopPreview(); };
      previewAudio.onerror = () => { if (playingCard === card) { stopPreview(); message('试听音频解码失败，请重试', true); } };
      await previewAudio.play();
    } catch (error) {
      if (playingCard === card) { stopPreview(); message(error.message || '试听失败，请重试', true); }
    }
  }
  async function loadVoicePicker(wrap) {
    let data;
    try { data = await api('/voices'); } catch (_) { return; }
    if (root.hidden || !wrap.isConnected || !Array.isArray(data.voices) || !data.voices.length) return;
    wrap.replaceChildren();
    const head = document.createElement('p'); head.className = 'voice-kicker'; head.textContent = '播报音色 · 点卡片立即保存，点播放键现场试听';
    const grid = document.createElement('div'); grid.className = 'voice-grid'; grid.setAttribute('role', 'radiogroup'); grid.setAttribute('aria-label', '播报音色');
    wrap.append(head, grid);
    let current = data.current_voice;
    const cards = [];
    const syncSel = () => cards.forEach(c => { const on = c.dataset.voice === current; c.classList.toggle('selected', on); c.setAttribute('aria-checked', String(on)); });
    for (const v of data.voices) {
      const card = document.createElement('div'); card.className = 'voice-card'; card.dataset.voice = v.id; card.dataset.engine = v.engine;
      card.setAttribute('role', 'radio'); card.tabIndex = 0;
      const info = document.createElement('div'); info.className = 'voice-info';
      const name = document.createElement('b'); name.textContent = v.name;
      const style = document.createElement('span'); style.className = 'voice-style'; style.textContent = v.style;
      const eng = document.createElement('span'); eng.className = 'voice-engine'; eng.textContent = v.engine_label + (v.free ? '' : ' · 需 Key');
      info.append(name, style, eng);
      const play = document.createElement('button'); play.type = 'button'; play.className = 'voice-play';
      play.setAttribute('aria-label', '试听音色 ' + v.name); play.innerHTML = PLAY_SVG;
      play.onclick = event => { event.stopPropagation(); previewVoice(v, card, play); };
      card.append(info, play);
      const choose = () => action(async () => {
        await api('/voice/save', {voice_id: v.id, engine: v.engine});
        current = v.id; syncSel();
        if (state) state.voice = {...state.voice, tts: v.engine, voice_id: v.id};
        message('已保存音色：' + v.name + ' · ' + v.style);
      });
      card.onclick = choose;
      card.onkeydown = event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); choose(); } };
      cards.push(card); grid.appendChild(card);
    }
    syncSel();
  }
  /* ---- 第 5 步：跨平台本机微信直接接管 + 云端桌面伴侣（免 SSH）配对 ---- */
  const OS_ICONS = {
    windows: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" aria-hidden="true"><path d="M4 5.5l7-1v7H4zM13 4.2l7-1v8.3h-7zM4 12.5h7v7l-7-1zM13 12.5h7v8.3l-7-1z"/></svg>',
    macos: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 9V6.5a3 3 0 1 0-3 3H9zm0 0v6m0-6h6m-6 6v2.5a3 3 0 1 0 3-3H9zm6-6h2.5a3 3 0 1 0-3-3V9zm0 6v2.5a3 3 0 1 0 3-3H15z"/></svg>',
    linux: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3.5" y="4.5" width="17" height="15" rx="2.5"/><path d="M7.5 9.5l3 2.5-3 2.5M12.5 15h4"/></svg>',
    cloud: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7 18a4.5 4.5 0 0 1-.4-9A6 6 0 0 1 18.2 10 3.8 3.8 0 0 1 17.5 18z"/><path d="M12 13.5v5M9.8 15.7l2.2-2.2 2.2 2.2"/></svg>',
  };
  const OS_LABELS = {windows: 'Windows 11', macos: 'macOS', linux: 'Linux', Windows: 'Windows 11', Darwin: 'macOS', Linux: 'Linux'};
  const WX_STATE_TEXT = {logged_in: '已登录', needs_qr_login: '待扫码登录', running_unverified: '已运行 · 登录待确认', not_installed: '未安装客户端', not_running: '未启动', headless_server: '无桌面服务器', unknown: '检测服务未就绪'};
  const WX_DOT_CLASS = {logged_in: 'ok', needs_qr_login: 'warn', running_unverified: 'warn'};
  let compWatch = null;
  function stopCompWatch() { if (compWatch) { clearInterval(compWatch); compWatch = null; } }
  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); return true; }
    catch (_) {
      const ta = document.createElement('textarea'); ta.value = text;
      ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      let ok = false; try { ok = document.execCommand('copy'); } catch (_) {}
      ta.remove(); return ok;
    }
  }
  function wxHead(card, osKey, title, dotClass, stateText) {
    const head = document.createElement('div'); head.className = 'wx-head wx-head-wrap';
    const icon = document.createElement('span'); icon.className = 'wx-os'; icon.innerHTML = OS_ICONS[osKey] || OS_ICONS.linux;
    const b = document.createElement('b'); b.textContent = title;
    const dot = document.createElement('i'); dot.className = 'wx-dot ' + dotClass; dot.setAttribute('aria-hidden', 'true');
    const st = document.createElement('span'); st.className = 'wx-state'; st.textContent = stateText;
    head.append(icon, b, dot, st);
    card.appendChild(head);
    return head;
  }
  function wxActs(card) { const acts = document.createElement('div'); acts.className = 'wx-acts'; card.appendChild(acts); return acts; }
  function wxButton(acts, label, handler, primary = false) {
    const b = document.createElement('button'); b.type = 'button'; b.textContent = label;
    if (primary) b.className = 'trial-cta';
    b.onclick = () => action(handler);
    acts.appendChild(b);
    return b;
  }
  function renderNativeCard(card, d) {
    const os = d && d.os ? d.os : 'linux';
    const st = d && d.login_state ? d.login_state : 'unknown';
    wxHead(card, os, '本机微信直接接管 · ' + ({windows: 'Windows', macos: 'macOS', linux: 'Linux'}[os] || os), WX_DOT_CLASS[st] || 'off', WX_STATE_TEXT[st] || st);
    const meta = document.createElement('p'); meta.className = 'wx-meta';
    meta.textContent = '官方客户端：' + (d && d.installed ? '已安装' : '未检测到')
      + ' · 进程：' + (d && d.running ? '运行中' : '未运行')
      + ' · ' + ({windows: 'UI Automation', macos: '辅助功能', linux: 'AT-SPI2'}[os] || '辅助功能') + '：'
      + (d && d.ui_automation_ready ? '就绪' : '未就绪');
    card.appendChild(meta);
    const msg = document.createElement('p'); msg.className = 'wx-msg';
    msg.textContent = d && d.message ? d.message : '无法读取本机微信检测状态，请点击刷新检测。';
    card.appendChild(msg);
    if (d && d.guidance) { const g = document.createElement('p'); g.className = 'wx-guide'; g.textContent = d.guidance; card.appendChild(g); }
    if (os === 'linux' && st === 'needs_qr_login' && d && d.running) {
      const qrWrap = document.createElement('div');
      qrWrap.style.cssText = 'display:flex;align-items:center;gap:14px;margin:10px 0 6px;padding:10px 14px;border-radius:14px;background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.12)';
      const qrImg = document.createElement('img');
      qrImg.alt = '本机微信扫码登录二维码';
      qrImg.style.cssText = 'width:144px;height:144px;object-fit:contain;image-rendering:pixelated;border-radius:12px;background:#fff;padding:6px;flex:none';
      qrImg.src = '/api/atlas/setup/wechat/qr.png?_t=' + Date.now();
      const qrTxt = document.createElement('div');
      qrTxt.style.cssText = 'font-size:13px;line-height:1.55;color:rgba(255,255,255,.86)';
      qrTxt.innerHTML = '<b>手机微信直接扫左侧二维码登录</b><br><span style="font-size:12px;color:rgba(255,255,255,.6)">检测到部署主机上的 Linux 微信当前在登录页，无需连接显示器，直接扫码确认后自动变为绿色「已登录」。</span>';
      qrWrap.append(qrImg, qrTxt);
      card.appendChild(qrWrap);
      stopCompWatch();
      compWatch = setInterval(async () => {
        if (root.hidden || !card.isConnected) { stopCompWatch(); return; }
        try {
          const nd = await api('/wechat/detect');
          if (nd && nd.login_state === 'logged_in') { stopCompWatch(); renderWechatStatus(card); }
        } catch (_) {}
      }, 3000);
    }
    const acts = wxActs(card);
    wxButton(acts, '刷新检测 / 刷新二维码', () => renderWechatStatus(card));
    const launch = wxButton(acts, '启动官方微信扫码', async () => {
      const r = await api('/wechat/launch', {});
      message(r.message || (r.ok ? '已拉起本机微信' : '无法拉起本机微信'), !r.ok);
      await renderWechatStatus(card);
    }, true);
    const launchable = d && d.installed && st !== 'logged_in';
    if (!launchable) { launch.disabled = true; launch.dataset.unavailable = 'true'; launch.title = st === 'headless_server' ? '无桌面服务器无法拉起个人微信，请配对桌面伴侣或使用远程桥接' : '检测到已登录或未安装客户端时不可用'; }
  }
  function renderPairCode(card, r) {
    const box = document.createElement('div'); box.className = 'wx-pair';
    const kicker = document.createElement('p'); kicker.className = 'wx-code-kicker';
    kicker.textContent = '一次性配对码 · ' + Math.round((r.expires_in || 600) / 60) + ' 分钟内有效 · 在你的 Win11/Mac 电脑运行下方命令';
    const code = document.createElement('div'); code.className = 'wx-code'; code.textContent = r.code;
    const cmd = document.createElement('div'); cmd.className = 'wx-cmd'; cmd.textContent = r.command;
    cmd.setAttribute('role', 'textbox'); cmd.setAttribute('aria-readonly', 'true'); cmd.setAttribute('aria-label', '伴侣配对命令'); cmd.tabIndex = 0;
    box.append(kicker, code, cmd);
    const acts = wxActs(box);
    wxButton(acts, '复制命令', async () => {
      const ok = await copyText(r.command);
      message(ok ? '命令已复制，到你的电脑终端粘贴运行即可。' + (r.insecure_hint || '') : '复制失败，请长按命令框手动选择复制。', !ok);
    }, true);
    const dl = document.createElement('button'); dl.type = 'button'; dl.textContent = '下载伴侣脚本';
    dl.onclick = () => {
      const a = document.createElement('a');
      a.href = r.download_url || '/api/atlas/setup/wechat/companion.py';
      a.download = 'atlas_wechat_companion.py';
      document.body.appendChild(a); a.click(); a.remove();
      message('已下载单文件伴侣脚本，无需克隆整个仓库。');
    };
    acts.appendChild(dl);
    if (r.insecure_hint) { const hint = document.createElement('p'); hint.className = 'wx-guide'; hint.textContent = r.insecure_hint; box.appendChild(hint); }
    card.appendChild(box);
    /* 轮询伴侣上线：配对成功后自动切换为已连接面板 */
    stopCompWatch();
    compWatch = setInterval(async () => {
      if (root.hidden || !card.isConnected || step !== 4) { stopCompWatch(); return; }
      let fresh = null;
      try { fresh = await api('/wechat/detect'); } catch (_) { return; }
      if (fresh && fresh.companion && fresh.companion.connected) {
        stopCompWatch();
        message('桌面伴侣已连接，现在可以远程接管你电脑上的官方微信。');
        renderWechatStatus(card);
      }
    }, 4000);
  }
  function renderCompanionPanel(card, d, comp) {
    const connected = !!comp.connected, paired = !!comp.paired;
    const osKey = connected && comp.os ? ({Windows: 'windows', Darwin: 'macos', Linux: 'linux'}[comp.os] || 'cloud') : 'cloud';
    const stateText = connected
      ? '已配对在线 · ' + (OS_LABELS[comp.os] || comp.os || '桌面') + ' · ' + (WX_STATE_TEXT[comp.login_state] || '登录待确认')
      : paired ? '已配对 · 伴侣离线' : '未连接';
    wxHead(card, osKey, '云端/无桌面模式 · 配对本机桌面伴侣（免 SSH）', connected ? (WX_DOT_CLASS[comp.login_state] || 'ok') : paired ? 'warn' : 'off', stateText);
    const msg = document.createElement('p'); msg.className = 'wx-msg';
    msg.textContent = connected
      ? (comp.message || '伴侣已接管你电脑上的官方微信，操作与本机直接接管完全一致。')
      : paired ? '伴侣已配对但当前离线：在你的电脑重新运行伴侣脚本即可自动重连，或重新生成配对码。'
      : '未连接 · 在你的 Win11/Mac 电脑运行伴侣脚本即可接管：伴侣主动向外连接本服务器，无需 SSH、无需在电脑上开放任何端口。';
    card.appendChild(msg);
    const acts = wxActs(card);
    if (connected) {
      wxButton(acts, '拉起对方微信扫码', async () => {
        const r = await api('/wechat/companion/launch', {});
        message(r.message || (r.ok ? '已请求伴侣拉起官方微信，请在你的电脑屏幕上扫码。' : '伴侣未连接'), !r.ok);
        await renderWechatStatus(card);
      }, true);
      wxButton(acts, '断开并吊销', async () => {
        await api('/wechat/companion/revoke', {});
        message('已断开并吊销伴侣令牌，旧令牌立即失效。');
        await renderWechatStatus(card);
      });
    } else {
      wxButton(acts, '生成配对码', async () => {
        const r = await api('/wechat/pair-code', {});
        await renderWechatStatus(card);
        renderPairCode(card, r);
        message('配对码已生成（10 分钟有效、一次性），在你的电脑运行命令即可配对。');
      }, true);
    }
    wxButton(acts, '刷新检测', () => renderWechatStatus(card));
  }
  async function renderWechatStatus(card) {
    stopCompWatch();
    let d = null;
    try { d = await api('/wechat/detect'); } catch (_) {}
    if (root.hidden || !card.isConnected) return;
    card.replaceChildren();
    const comp = (d && d.companion) || {};
    if (d && (d.desktop === false || comp.paired || comp.connected)) renderCompanionPanel(card, d, comp);
    else renderNativeCard(card, d);
  }
  /* ---- 免配大脑声纹录入组件（第 0 步欢迎页 + 第 3 步语音页共用，纯 HTTP 零大模型依赖） ---- */
  const DEFAULT_VP_LINES = [
    '贾维斯，我是你的主人，记住我的声音。',
    '贾维斯，帮我看看今天的日程和系统状态。',
    '以后只有听到我的声线，你才响应唤醒。',
  ];
  let vpRec = null;
  function stopVpRec() {
    if (!vpRec) return;
    const cur = vpRec;
    vpRec = null;
    clearTimeout(cur.timer);
    cancelAnimationFrame(cur.raf);
    try { cur.proc.disconnect(); cur.src.disconnect(); cur.stream.getTracks().forEach(t => t.stop()); cur.ctx.close(); } catch (_) {}
  }
  function encodePcm16kB64(chunks, inRate) {
    let total = 0;
    for (const c of chunks) total += c.length;
    const merged = new Float32Array(total);
    let off = 0;
    for (const c of chunks) { merged.set(c, off); off += c.length; }
    const outLen = Math.max(1, Math.floor(merged.length * 16000 / Math.max(1, inRate)));
    const pcm = new Int16Array(outLen);
    for (let i = 0; i < outLen; i++) {
      const idx = i * inRate / 16000;
      const i0 = Math.floor(idx), i1 = Math.min(merged.length - 1, i0 + 1);
      const s = merged[i0] + (merged[i1] - merged[i0]) * (idx - i0);
      const cl = Math.max(-1, Math.min(1, s));
      pcm[i] = cl < 0 ? cl * 0x8000 : cl * 0x7FFF;
    }
    const bytes = new Uint8Array(pcm.buffer);
    let bin = '';
    for (let i = 0; i < bytes.length; i += 8192) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 8192));
    }
    return btoa(bin);
  }
  function mountVoiceprintCard(host, spokenBar = null) {
    const card = document.createElement('div');
    card.className = 'vp-setup-card';
    host.appendChild(card);
    let session = null; // { lines: [...], got: 0 }
    const getVpState = () => (state && state.voice && state.voice.voiceprint) || { enrolled: false, samples: 0, prompts: DEFAULT_VP_LINES };

    function paint() {
      stopVpRec();
      if (!card.isConnected) return;
      const vp = getVpState();
      card.classList.toggle('enrolled', !!vp.enrolled);
      card.replaceChildren();

      const head = document.createElement('div');
      head.className = 'vp-head';
      const title = document.createElement('b');
      title.textContent = '声纹认主';
      const dot = document.createElement('i');
      dot.className = 'wx-dot ' + (vp.enrolled ? 'ok' : 'warn');
      dot.setAttribute('aria-hidden', 'true');
      const st = document.createElement('span');
      st.className = 'wx-state';
      st.textContent = vp.enrolled ? '已认主 · 开口即可解锁' : '待录入';
      head.append(title, dot, st);
      card.appendChild(head);

      if (!session) {
        const acts = document.createElement('div');
        acts.className = 'vp-acts';
        const startBtn = document.createElement('button');
        startBtn.type = 'button';
        startBtn.className = vp.enrolled ? '' : 'trial-cta';
        startBtn.textContent = vp.enrolled ? '重新录入三句声纹' : '立即录入三句声纹';
        startBtn.onclick = () => action(async () => {
          stopPreview();
          const r = await api('/voiceprint/start', {});
          session = { lines: Array.isArray(r.lines) && r.lines.length ? r.lines : DEFAULT_VP_LINES, got: 0 };
          paint();
          message('请点按钮朗读第 1 句。');
        });
        acts.appendChild(startBtn);
        if (vp.enrolled) {
          const clrBtn = document.createElement('button');
          clrBtn.type = 'button';
          clrBtn.textContent = '删除声纹';
          clrBtn.onclick = () => action(async () => {
            const r = await api('/voiceprint/clear', {});
            if (state && state.voice) state.voice.voiceprint = r;
            session = null;
            paint();
            message('已清除本机保存的主人声纹。');
          });
          acts.appendChild(clrBtn);
        }
        card.appendChild(acts);
        return;
      }

      const lines = session.lines;
      const idx = Math.min(session.got, lines.length - 1);
      const pills = document.createElement('div');
      pills.className = 'vp-pills';
      lines.forEach((_, i) => {
        const p = document.createElement('span');
        p.className = 'vp-pill' + (i < session.got ? ' done' : i === idx ? ' now' : '');
        p.textContent = (i < session.got ? '✓ ' : '') + '第 ' + (i + 1) + ' / ' + lines.length + ' 句';
        pills.appendChild(p);
      });
      const promptEl = document.createElement('div');
      promptEl.className = 'vp-prompt';
      promptEl.textContent = '「' + lines[idx] + '」';
      const meter = document.createElement('div');
      meter.className = 'vp-meter';
      const bar = document.createElement('i');
      meter.appendChild(bar);
      const acts = document.createElement('div');
      acts.className = 'vp-acts';
      const recBtn = document.createElement('button');
      recBtn.type = 'button';
      recBtn.className = 'trial-cta';
      recBtn.textContent = '开始朗读第 ' + (idx + 1) + ' 句';
      const cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.textContent = '取消录入';
      cancelBtn.onclick = () => { session = null; paint(); message('已取消本次声纹录入。'); };

      const finishSentence = async () => {
        if (!vpRec) return;
        const cur = vpRec;
        stopVpRec();
        bar.style.width = '0%';
        recBtn.disabled = true;
        recBtn.textContent = '正在提取声纹…';
        try {
          const pcm_b64 = encodePcm16kB64(cur.chunks, cur.rate);
          const res = await api('/voiceprint/sample', { pcm_b64, sample_rate: 16000 });
          if (!res.ok) {
            recBtn.disabled = false;
            recBtn.textContent = '重读第 ' + (idx + 1) + ' 句';
            message(res.message || '声音偏轻或偏短，请靠近麦克风自然读出整句。', true);
            return;
          }
          session.got = Number(res.got || (session.got + 1));
          if (res.done) {
            if (state && state.voice) state.voice.voiceprint = res.status || { enrolled: true, samples: 3, prompts: lines };
            session = null;
            paint();
            message('✓ 声纹录入完成，锁屏页可直接开口解锁。');
            speakOobeLine('记住你的声音了，主人。', spokenBar);
            return;
          }
          paint();
          message('第 ' + session.got + ' 句已采集，请继续朗读第 ' + (session.got + 1) + ' 句。');
        } catch (err) {
          recBtn.disabled = false;
          recBtn.textContent = '重读第 ' + (idx + 1) + ' 句';
          message((err && err.message) || '声纹上传失败，请重试', true);
        }
      };

      recBtn.onclick = async () => {
        if (vpRec) { await finishSentence(); return; }
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
          message('当前连接非 HTTPS（或非 localhost），浏览器禁止麦克风录音；请改用 https:// 访问。', true);
          return;
        }
        try {
          const stream = await navigator.mediaDevices.getUserMedia({
            audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true }
          });
          const Ctx = window.AudioContext || window.webkitAudioContext;
          const ctx = new Ctx();
          const src = ctx.createMediaStreamSource(stream);
          const proc = ctx.createScriptProcessor(4096, 1, 1);
          const chunks = [];
          let peakLvl = 0;
          proc.onaudioprocess = ev => {
            const ch = ev.inputBuffer.getChannelData(0);
            chunks.push(new Float32Array(ch));
            let sum = 0;
            for (let i = 0; i < ch.length; i++) sum += ch[i] * ch[i];
            peakLvl = Math.min(1, Math.sqrt(sum / Math.max(1, ch.length)) * 6.5);
          };
          src.connect(proc);
          proc.connect(ctx.destination);
          const tick = () => {
            if (!vpRec) return;
            bar.style.width = Math.round(peakLvl * 100) + '%';
            vpRec.raf = requestAnimationFrame(tick);
          };
          vpRec = {
            stream, ctx, src, proc, chunks, rate: ctx.sampleRate || 48000, raf: 0,
            timer: setTimeout(() => { finishSentence(); }, 3800)
          };
          vpRec.raf = requestAnimationFrame(tick);
          recBtn.textContent = '正在聆听… 读完点此提交';
          message('请自然清晰地读出上方句子（读完点击按钮，或 3.8 秒自动提交）…');
        } catch (_) {
          message('麦克风权限被拒绝或设备不可用，请允许浏览器麦克风权限后重试。', true);
        }
      };

      acts.append(recBtn, cancelBtn);
      card.append(pills, promptEl, meter, acts);
    }
    paint();
  }

  function mountAsrConfig(host) {
    const card = document.createElement('div');
    card.className = 'asr-setup-card';
    const voice = (state && state.voice) || {};
    let mode = voice.asr_mode === 'dashscope' && voice.asr_has_key ? 'dashscope' : (voice.asr === 'dashscope' && voice.asr_has_key ? 'dashscope' : 'sensevoice');
    const head = document.createElement('div');
    head.className = 'vp-head';
    const title = document.createElement('b');
    title.textContent = '语音转文字引擎（ASR）';
    const badge = document.createElement('span');
    badge.className = 'wx-state';
    head.append(title, badge);
    const seg = document.createElement('div');
    seg.className = 'setup-choices';
    seg.setAttribute('role', 'group');
    seg.setAttribute('aria-label', '语音识别引擎');
    const desc = document.createElement('p');
    desc.className = 'vp-sub';
    const keyWrap = document.createElement('label');
    keyWrap.textContent = voice.asr_has_key ? '阿里百炼 API Key（已保存，留空保留）' : '阿里百炼 API Key（DASHSCOPE_API_KEY，sk-...）';
    const keyIn = document.createElement('input');
    keyIn.type = 'password';
    keyIn.placeholder = 'sk-...（开通百炼 qwen3-asr-flash 云端高精识别）';
    keyIn.autocomplete = 'off';
    keyIn.readOnly = !!voice.asr_managed;
    keyWrap.appendChild(keyIn);
    const saveBtn = document.createElement('button');
    saveBtn.type = 'button';
    saveBtn.textContent = '保存语音识别设置';
    const btns = [];
    const syncAsrUi = () => {
      btns.forEach(([b, v]) => b.setAttribute('aria-pressed', String(mode === v)));
      const activeCloud = voice.asr === 'dashscope' && voice.asr_has_key;
      badge.textContent = activeCloud ? '当前生效：云端高精度（百炼）' : '当前生效：本机离线 SenseVoice';
      keyWrap.hidden = mode !== 'dashscope';
      desc.textContent = mode === 'sensevoice'
        ? '本机 CPU 离线 SenseVoiceSmall（免 Key、零费用、已启用轻声自动增益补偿）；若觉得中英混杂或专有名词识别不够准，可切到右侧「云端高精度」。'
        : '阿里百炼 qwen3-asr-flash 云端大模型识别：普通话、方言口音与中英混杂准确率显著更高（断网时自动回退本机离线识别）。';
    };
    for (const [val, label] of [['sensevoice', '本机离线（免 Key）'], ['dashscope', '云端高精度（阿里百炼）']]) {
      const b = document.createElement('button');
      b.type = 'button';
      b.textContent = label;
      b.onclick = () => {
        mode = val;
        syncAsrUi();
        if (val === 'sensevoice') {
          action(async () => {
            const r = await api('/asr/save', { engine: 'sensevoice' });
            if (state && state.voice) Object.assign(state.voice, { asr: r.asr, asr_mode: r.asr_mode, asr_has_key: r.asr_has_key });
            syncAsrUi();
            message('已切换为本机离线 SenseVoice 语音识别（已启用麦克风轻声增益优化）。');
          });
        }
      };
      btns.push([b, val]);
      seg.appendChild(b);
    }
    saveBtn.onclick = () => action(async () => {
      const r = await api('/asr/save', { engine: mode, api_key: keyIn.value.trim() });
      keyIn.value = '';
      if (state && state.voice) Object.assign(state.voice, { asr: r.asr, asr_mode: r.asr_mode, asr_has_key: r.asr_has_key });
      keyWrap.childNodes[0].nodeValue = r.asr_has_key ? '阿里百炼 API Key（已保存，留空保留）' : '阿里百炼 API Key（DASHSCOPE_API_KEY，sk-...）';
      syncAsrUi();
      message(r.asr === 'dashscope' ? '✓ 已启用阿里百炼云端高精度语音识别（qwen3-asr-flash）！' : '已切换为本机离线语音识别。');
    });
    card.append(head, seg, desc, keyWrap, saveBtn);
    syncAsrUi();
    host.appendChild(card);
  }
  let trialTimer = null, trialWatch = null;
  async function trialApi(path, data) {
    const response = await fetch('/api/hud/setup/trial' + path, {method: data ? 'POST' : 'GET', headers: data ? {'Content-Type': 'application/json'} : {}, body: data ? JSON.stringify(data) : undefined, cache: 'no-store'});
    const result = await response.json().catch(() => ({}));
    if (!response.ok || result.ok === false) throw new Error(result.message || (typeof result.detail === 'string' ? result.detail : '体验额度服务未就绪，请稍后重试'));
    return result;
  }
  function trialStep(n, text, cls) {
    const li = document.createElement('li'); li.className = 'trial-step' + (cls ? ' ' + cls : '');
    const badge = document.createElement('span'); badge.className = 'trial-n'; badge.setAttribute('aria-hidden', 'true');
    if (cls === 'trial-done') badge.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.2 4.2L19 7"/></svg>';
    else badge.textContent = n;
    const body = document.createElement('span'); body.className = 'trial-t'; body.textContent = text;
    li.append(badge, body); return li;
  }
  let autoClaimAttempted = false;
  async function executeTrialClaim(wrap) {
    const result = await trialApi('/claim', {});
    state = await api();
    Object.assign(draft, {provider: state.provider.provider_id, base_url: state.provider.base_url, model: state.provider.model, api_key: ''});
    clearTimeout(trialTimer);
    clearInterval(trialWatch);
    wrap.replaceChildren();
    const ok = document.createElement('p'); ok.className = 'trial-success';
    ok.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M8 12.4l2.8 2.8L16.4 9"/></svg><span>✓ 已为你自动开通 $1 体验额度并设为默认大脑（0600 私有加密保存）！</span>';
    const meta = document.createElement('p'); meta.className = 'trial-meta';
    meta.textContent = '默认模型：' + result.model + (result.quota_usd != null ? ' · 试用额度：$' + result.quota_usd : '') + ' · Key：' + result.api_key_masked + ' · 接口：' + result.base_url;
    wrap.append(ok, meta);
    message('✓ 默认大脑与语音均已就绪！正在进入个人微信授权…');
    speakOobeLine('大脑已就绪，随时吩咐。');
    trialTimer = setTimeout(() => { if (!root.hidden && step === 1) { step = 4; api('/state', {step: 4}).then(() => render()).catch(() => {}); } }, 2000);
  }

  /* 三步体验 Key 领取：关注公众号 -> 扫小程序码打卡 -> 自动开通 sb2 $1 额度并配置为默认大脑。 */
  async function renderTrial(wrap, stOverride = null) {
    clearInterval(trialWatch);
    let st = stOverride;
    if (!st) {
      try { st = await trialApi('/status'); }
      catch (error) { if (wrap.isConnected) { wrap.replaceChildren(); message(error.message || '体验额度状态读取失败', true); } return; }
    }
    if (root.hidden || !wrap.isConnected) return;
    const current = st.step === 'need_wechat_scan' ? 0 : st.step === 'need_miniprogram_click' ? 1 : 2;
    const steps = [
      ['1', '微信扫码关注「狮宝网络」公众号', st.wechat_activated],
      ['2', '微信扫码打开小程序「狮子的宝」完成一次打卡', st.miniprogram_clicked],
      ['3', '自动开通 $1 体验 Key 并配置默认大脑', st.claimed],
    ];
    wrap.replaceChildren();
    const kicker = document.createElement('p'); kicker.className = 'trial-kicker'; kicker.textContent = '$1 体验大脑 · 公众号关注 + 小程序打卡自动配置';
    wrap.appendChild(kicker);
    const ol = document.createElement('ol'); ol.className = 'trial-steps';
    steps.forEach(([n, text, done], i) => ol.appendChild(trialStep(n, text, done ? 'trial-done' : i === current && st.step !== 'service_unavailable' ? 'trial-current' : '')));
    wrap.appendChild(ol);
    const note = document.createElement('p'); note.className = 'trial-note';
    note.textContent = st.message || (st.step === 'ready_to_claim' ? (st.claimed ? '该微信已开通 $1 体验 Key，点击下方按钮可一键同步恢复到本机默认配置（每微信号限领 $1）。' : '小程序打卡已确认！正在自动为你开通并配置 $1 默认大脑…') : '也可以随时改用「使用自己的模型」手动填写 API Key。');
    wrap.appendChild(note);
    const row = document.createElement('div'); row.className = 'trial-row';
    const side = document.createElement('div'); side.className = 'trial-side';
    if (st.step === 'need_wechat_scan') {
      const img = document.createElement('img'); img.src = '/hud/assets/shibao-qr-square.png'; img.alt = '狮宝网络公众号二维码'; img.className = 'setup-qr'; row.appendChild(img);
      const cap = document.createElement('p'); cap.className = 'trial-qr-cap'; cap.textContent = '第 1 步：微信扫码关注「狮宝网络」\n关注后将自动弹出「狮子的宝」小程序打卡码'; side.appendChild(cap);
      const b = document.createElement('button'); b.type = 'button'; b.className = 'trial-cta'; b.textContent = '微信扫码关注「狮宝网络」';
      b.onclick = () => {
        if (!window.hudWechatGate) { message('扫码模块未就绪，请刷新页面重试', true); return; }
        window.hudWechatGate.lock();
        clearInterval(trialWatch);
        trialWatch = setInterval(() => {
          if (root.hidden || !wrap.isConnected) { clearInterval(trialWatch); return; }
          if (window.hudWechatGate.state().activated) { clearInterval(trialWatch); action(() => renderTrial(wrap)); }
        }, 2000);
      };
      side.appendChild(b);
    }
    if (st.step === 'need_miniprogram_click') {
      if (st.miniapp_qr_url) {
        const img = document.createElement('img');
        img.src = st.miniapp_qr_url + (st.miniapp_qr_url.includes('?') ? '&' : '?') + '_t=' + Date.now();
        img.alt = '狮子的宝微信小程序打卡码';
        img.className = 'setup-qr';
        row.appendChild(img);
      }
      const cap = document.createElement('p');
      cap.className = 'trial-qr-cap';
      cap.textContent = '第 2 步：微信扫左侧小程序码打开「狮子的宝」\n轻触完成打卡后，本页将自动开通并配置 $1 默认大脑（每 3 秒自动检测）';
      side.appendChild(cap);
      const b = document.createElement('button'); b.type = 'button'; b.textContent = '已完成打卡 · 立即检测并配置';
      b.onclick = () => action(() => renderTrial(wrap));
      side.appendChild(b);
      const refreshBtn = document.createElement('button'); refreshBtn.type = 'button'; refreshBtn.textContent = '刷新小程序码';
      refreshBtn.onclick = () => action(async () => {
        const fresh = await trialApi('/refresh-qr', {});
        await renderTrial(wrap, fresh);
        message('已刷新「狮子的宝」小程序打卡码。');
      });
      side.appendChild(refreshBtn);
      /* 后台每 3 秒自动轮询小程序打卡状态：一旦确认打卡，无需再点按钮，直接自动开通 $1 Key 并设为默认大脑！ */
      trialWatch = setInterval(async () => {
        if (root.hidden || !wrap.isConnected || step !== 1 || busy) { if (root.hidden || !wrap.isConnected) clearInterval(trialWatch); return; }
        try {
          const pollSt = await trialApi('/status');
          if (pollSt && pollSt.step === 'ready_to_claim') {
            clearInterval(trialWatch);
            if (!state.managed) {
              autoClaimAttempted = true;
              action(() => executeTrialClaim(wrap));
            } else {
              renderTrial(wrap, pollSt);
            }
          }
        } catch (_) { /* keep polling quietly */ }
      }, 3000);
    }
    if (st.step === 'ready_to_claim') {
      const b = document.createElement('button'); b.type = 'button'; b.className = 'trial-cta';
      b.textContent = st.claimed ? '一键恢复并应用 $1 体验大脑配置' : '小程序领取 $1 体验 Key 并自动配置';
      b.onclick = () => action(() => executeTrialClaim(wrap));
      if (state.managed) { b.disabled = true; b.dataset.unavailable = 'true'; note.textContent = '当前模型由部署环境管理（只读），体验 Key 不能覆盖，请修改部署配置。'; }
      side.appendChild(b);
      if (!state.managed && !state.configured && !st.claimed && !autoClaimAttempted) {
        autoClaimAttempted = true;
        setTimeout(() => { if (!root.hidden && wrap.isConnected && !busy) action(() => executeTrialClaim(wrap)); }, 120);
      }
    }
    if (st.step !== 'ready_to_claim') {
      /* 诚实的 gated 入口：完成扫码关注 + 小程序打卡后解锁/自动执行。 */
      const entry = document.createElement('button'); entry.type = 'button'; entry.className = 'trial-cta';
      entry.textContent = '小程序领取 $1 体验 Key';
      entry.disabled = true; entry.dataset.unavailable = 'true';
      entry.title = '完成微信扫码关注与小程序打卡后自动开通配置';
      side.appendChild(entry);
    }
    if (st.step === 'service_unavailable') {
      const b = document.createElement('button'); b.type = 'button'; b.textContent = '刷新体验状态';
      b.onclick = () => action(() => renderTrial(wrap)); side.appendChild(b);
    }
    row.appendChild(side);
    wrap.appendChild(row);
  }
  function modelView(mode) {
    $('setupContent').replaceChildren();
    const choices = document.createElement('div'); choices.className = 'setup-choices'; $('setupContent').appendChild(choices);
    for (const [value, label] of [['trial', '公众号体验额度'], ['cloud', '云端模型'], ['local', '本机 Ollama']]) {
      const b = document.createElement('button'); b.textContent = label; b.setAttribute('aria-pressed', String(mode === value));
      if (state.managed && value !== 'trial') { b.disabled = true; b.dataset.unavailable = 'true'; }
      b.onclick = () => { if (mode !== value && value !== 'trial') Object.assign(draft, value === 'local' ? {provider:'ollama',base_url:'http://127.0.0.1:11434/v1',model:'qwen2.5:7b',api_key:''} : {provider:'custom',base_url:'https://api.deepseek.com/v1',model:'deepseek-chat',api_key:''}); modelView(value); }; choices.appendChild(b);
    }
    if (mode === 'trial') {
      const wrap = document.createElement('div'); wrap.className = 'setup-trial'; $('setupContent').appendChild(wrap);
      button(state.managed ? '返回已配置模型' : '使用自己的模型', async () => modelView(draft.provider === 'ollama' ? 'local' : 'cloud'));
      renderTrial(wrap); return;
    }
    if (state.managed) line('当前模型由部署环境管理。可测试和试聊，修改请在部署配置中进行。');
    field('接口地址', 'base_url'); field('模型名称', 'model');
    field(state.provider.has_key ? 'API Key（已保存，同地址留空保留）' : 'API Key（本机 Ollama 可留空）', 'api_key', 'password');
    function mountModelPicker(models) {
      const host = $('setupContent');
      host.querySelectorAll('.setup-model-picker').forEach(el => el.remove());
      if (!models.length) return;
      const picker = document.createElement('div');
      picker.className = 'setup-model-picker open';
      const select = document.createElement('select');
      select.className = 'setup-sr-only';
      select.setAttribute('aria-label', '选择模型');
      for (const name of models) select.add(new Option(name, name));
      if (models.includes(draft.model)) select.value = draft.model;
      select.onchange = () => {
        draft.model = select.value;
        const mi = host.querySelector('input[data-field="model"]');
        if (mi) mi.value = draft.model;
        syncPicker();
      };
      const trigger = document.createElement('button');
      trigger.type = 'button';
      trigger.className = 'setup-model-trigger';
      trigger.setAttribute('aria-haspopup', 'listbox');
      trigger.setAttribute('aria-expanded', 'true');
      const trigLabel = document.createElement('span');
      trigLabel.className = 'setup-model-trigger-text';
      const trigChev = document.createElement('span');
      trigChev.className = 'setup-model-chev';
      trigChev.setAttribute('aria-hidden', 'true');
      trigChev.innerHTML = '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M4 6l4 4 4-4"/></svg>';
      trigger.append(trigLabel, trigChev);
      const menu = document.createElement('div');
      menu.className = 'setup-model-menu';
      menu.setAttribute('role', 'listbox');
      menu.setAttribute('aria-label', '可选模型列表');
      let searchInput = null;
      if (models.length > 6) {
        searchInput = document.createElement('input');
        searchInput.type = 'search';
        searchInput.className = 'setup-model-search';
        searchInput.placeholder = '筛选模型名称…';
        searchInput.setAttribute('aria-label', '筛选模型名称');
        menu.appendChild(searchInput);
      }
      const list = document.createElement('div');
      list.className = 'setup-model-list';
      menu.appendChild(list);
      const renderItems = (q = '') => {
        list.replaceChildren();
        const needle = q.trim().toLowerCase();
        const matched = needle ? models.filter(m => m.toLowerCase().includes(needle)) : models;
        if (!matched.length) {
          const empty = document.createElement('div');
          empty.className = 'setup-model-empty';
          empty.textContent = '无匹配模型';
          list.appendChild(empty);
          return;
        }
        for (const name of matched) {
          const opt = document.createElement('button');
          opt.type = 'button';
          opt.className = 'setup-model-opt' + (draft.model === name ? ' active' : '');
          opt.setAttribute('role', 'option');
          opt.setAttribute('aria-selected', String(draft.model === name));
          const span = document.createElement('span');
          span.textContent = name;
          const chk = document.createElement('span');
          chk.className = 'setup-model-chk';
          chk.setAttribute('aria-hidden', 'true');
          chk.innerHTML = '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3.2 8.4l3.1 3.1 6.5-6.8"/></svg>';
          opt.append(span, chk);
          opt.onclick = () => {
            draft.model = name;
            select.value = name;
            const mi = host.querySelector('input[data-field="model"]');
            if (mi) mi.value = name;
            picker.classList.remove('open');
            trigger.setAttribute('aria-expanded', 'false');
            syncPicker();
            message('已选择模型：' + name);
          };
          list.appendChild(opt);
        }
      };
      const syncPicker = () => {
        trigLabel.textContent = draft.model || models[0];
        renderItems(searchInput ? searchInput.value : '');
      };
      if (searchInput) searchInput.oninput = () => renderItems(searchInput.value);
      trigger.onclick = () => {
        const isOpen = picker.classList.toggle('open');
        trigger.setAttribute('aria-expanded', String(isOpen));
        if (isOpen && searchInput) searchInput.focus({preventScroll: true});
      };
      syncPicker();
      picker.append(select, trigger, menu);
      host.appendChild(picker);
      picker.scrollIntoView({block: 'nearest', behavior: 'smooth'});
    }
    const actRow = document.createElement('div');
    actRow.className = 'setup-btn-row';
    $('setupContent').appendChild(actRow);
    const rowBtn = (label, fn) => { const b = document.createElement('button'); b.type = 'button'; b.textContent = label; b.onclick = () => action(fn); actRow.appendChild(b); return b; };
    rowBtn('获取模型列表', async () => {
      const data = await api('/models', {...draft});
      const models = data.models || [];
      if (models.length) {
        listedEndpointSig = currentKeySig();
        listedModels = new Set(models);
        if (!draft.model.trim() || !listedModels.has(draft.model.trim())) {
          draft.model = models[0];
          const mi = $('setupContent').querySelector('input[data-field="model"]');
          if (mi) mi.value = draft.model;
        }
      }
      mountModelPicker(models);
      message(models.length ? '已获取 ' + models.length + ' 个模型，选好后直接点「保存」即可。' : '服务未返回模型，请手动填写。');
    });
    rowBtn('测试连接', async () => {
      const check = await api('/model/test', {...draft});
      message(check.chat_ok ? '对话已通过 · 工具调用' + (check.tools_ok ? '已通过' : '不可用') : '对话测试失败，请检查配置', !check.chat_ok);
    });
    if (!state.managed) rowBtn('保存', async () => {
      const verified = isListVerified();
      await api('/model/save', verified ? {...draft, models_verified: true} : {...draft});
      draft.api_key = '';
      state = await api();
      if (verified) {
        listedEndpointSig = currentKeySig();
        speakOobeLine('大脑已就绪，随时吩咐。');
        message('✓ 已保存模型：' + state.provider.model + '（点右下角「继续」进入下一步）');
      } else {
        message('✓ 已保存到部署主机，重启后继续生效。');
      }
    });
  }
  let wxAutoSaveFn = null;
  function render() {
    stopPreview(); stopCompWatch(); stopVpRec(); riskSync = null; wxAutoSaveFn = null;
    $('setupTitle').textContent = titles[step]; $('setupLead').textContent = leads[step]; $('setupProgress').textContent = (step + 1) + ' / 6';
    const dots = $('setupDots');
    if (!dots.children.length) {
      dots.innerHTML = '<i></i><i></i><i></i><i></i><i></i><i></i>';
      [...dots.children].forEach((d, idx) => {
        d.title = '跳至第 ' + (idx + 1) + ' 步：' + titles[idx];
        d.onclick = () => { if (!busy && state && idx !== step) action(async () => { step = idx; await api('/state', {step}); render(); }); };
      });
    }
    [...dots.children].forEach((d, i) => { d.className = i < step ? 'done' : i === step ? 'now' : ''; });
    $('setupContent').replaceChildren(); message(''); $('setupBack').disabled = step === 0;
    $('setupNext').textContent = step === 5 ? '进入 HUD' : '继续';
    root.dataset.step = String(step);
    if (step === 0) {
      const helloLine = '你好，我是 Atlas。读三句话让我记住你的声音，以后开口就能唤醒我。';
      const spokenBar = document.createElement('div');
      spokenBar.className = 'oobe-spoken';
      spokenBar.tabIndex = 0;
      spokenBar.setAttribute('role', 'button');
      spokenBar.title = '点击重播语音问候';
      spokenBar.innerHTML = '<span class="oobe-eq" aria-hidden="true"><i></i><i></i><i></i><i></i></span><span class="oobe-roll"></span><small class="oobe-replay-hint">重播</small>';
      spokenBar.onclick = () => speakOobeLine(helloLine, spokenBar);
      spokenBar.onkeydown = ev => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); speakOobeLine(helloLine, spokenBar); } };
      $('setupContent').appendChild(spokenBar);
      mountVoiceprintCard($('setupContent'), spokenBar);
      button('先进入 HUD', async () => close());
      speakOobeLine(helloLine, spokenBar);
    }
    if (step === 1) {
      modelView(!state.configured ? 'trial' : (draft.provider === 'ollama' ? 'local' : 'cloud'));
      if (!state.configured) {
        button('先配微信（免配大脑）', async () => { step = 4; await api('/state', {step}); render(); });
      }
    }
    if (step === 2) {
      const helloBar = document.createElement('div');
      helloBar.className = 'oobe-spoken';
      helloBar.tabIndex = 0;
      helloBar.setAttribute('role', 'button');
      helloBar.title = '点击重播语音回应';
      helloBar.innerHTML = '<span class="oobe-eq" aria-hidden="true"><i></i><i></i><i></i><i></i></span><span class="oobe-roll">' + (state.first_reply ? '这套配置已收到真实回复，点下方可再次语音问候。' : '点击下方按钮，听 Atlas 用语音回应你。') + '</span><small class="oobe-replay-hint">语音</small>';
      let lastHelloReply = '';
      helloBar.onclick = () => { if (lastHelloReply) speakOobeLine(lastHelloReply, helloBar); };
      $('setupContent').appendChild(helloBar);
      button(state.first_reply ? '重新发送问候' : '发送第一句话', async () => {
        const reply = await api('/chat', {});
        state = await api();
        lastHelloReply = reply.text || '';
        message(lastHelloReply);
        if (lastHelloReply) speakOobeLine(lastHelloReply, helloBar);
      });
    }
    if (step === 3) {
      const voiceWrap = document.createElement('div'); voiceWrap.className = 'setup-voices'; $('setupContent').appendChild(voiceWrap);
      loadVoicePicker(voiceWrap);
      const advVoice = document.createElement('details'); advVoice.className = 'setup-advanced';
      const advSum = document.createElement('summary'); advSum.textContent = '高级：声纹管理与云端高精度语音识别（默认已配好免改）';
      const advBody = document.createElement('div'); advBody.className = 'setup-advanced-body';
      mountVoiceprintCard(advBody);
      mountAsrConfig(advBody);
      const micBtn = document.createElement('button'); micBtn.type = 'button'; micBtn.textContent = '启用免提并试音';
      micBtn.onclick = () => action(async () => { if (!window.liveSend || !window.liveSend({type:'llm_status'})) throw new Error('语音服务尚未连接'); if (!window.hudToggleWebMic) throw new Error('浏览器语音模块未就绪'); window.hudToggleWebMic(); message('请说一句话，识别文字会显示在这里。'); });
      advBody.appendChild(micBtn);
      advVoice.append(advSum, advBody);
      $('setupContent').appendChild(advVoice);
    }
    if (step === 4) {
      /* 本机微信状态卡片（跨平台检测）→ 封号风险必选门禁 → 权限（勾选即自动保存生效） → 折叠高级桥接 */
      const statusCard = document.createElement('div'); statusCard.className = 'wechat-status'; $('setupContent').appendChild(statusCard);
      renderWechatStatus(statusCard);
      const risk = document.createElement('div'); risk.className = 'risk-card';
      const riskHead = document.createElement('div'); riskHead.className = 'risk-head';
      riskHead.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3.5L21.5 20h-19z"/><path d="M12 9.5v4.5"/><circle cx="12" cy="16.8" r="0.4" fill="currentColor"/></svg><b>默认全权限已开启 · 请按需自查与调整</b>';
      risk.appendChild(riskHead);
      const riskBody = document.createElement('p'); riskBody.className = 'risk-body';
      riskBody.textContent = '为保证开箱即用体验，系统与个人微信全部操作权限（读取、发消息、加好友、语音/视频通话）已默认开启。高频外发仍可能触发微信风控，请自行核对并可随时取消勾选关闭任意权限。';
      risk.appendChild(riskBody);
      const riskLabel = document.createElement('label'); riskLabel.className = 'setup-check risk-check';
      const riskInput = document.createElement('input'); riskInput.type = 'checkbox'; riskInput.id = 'riskAccept'; riskInput.checked = !!state.wechat_risk_accepted;
      riskLabel.append(riskInput, document.createTextNode('我已知晓上述风控与封号风险，自愿开启个人微信辅助功能'));
      risk.appendChild(riskLabel);
      $('setupContent').appendChild(risk);
      const grants = {...state.wechat_permissions};
      const writeInputs = [];
      const grantLabels = { read: '读取会话', send: '发送消息', add_friend: '添加好友', call: '发起通话' };
      const persistWechatNow = async () => {
        if (!riskInput.checked) {
          grants.send = false; grants.add_friend = false; grants.call = false;
          writeInputs.forEach(inp => { inp.checked = false; });
        }
        const payload = { ...grants, risk_accepted: riskInput.checked };
        await api('/wechat', payload);
        if (state) {
          state.wechat_permissions = { read: !!grants.read, send: !!grants.send, add_friend: !!grants.add_friend, call: !!grants.call };
          state.wechat_risk_accepted = riskInput.checked;
        }
        const activeNames = Object.entries(state ? state.wechat_permissions : grants).filter(([, v]) => v).map(([k]) => grantLabels[k] || k);
        message(activeNames.length ? '✓ 微信权限已实时保存并生效：' + activeNames.join('、') + '（外发操作逐次确认）' : '已保存（当前未勾选个人微信操作权限）。');
      };
      wxAutoSaveFn = persistWechatNow;
      const grantGrid = document.createElement('div'); grantGrid.className = 'wx-grants';
      for (const [key, label, isWrite] of [['read','读取会话和联系人',false],['send','发送消息（逐次确认）',true],['add_friend','添加好友（逐次确认）',true],['call','发起通话（逐次确认）',true]]) {
        const wrap = document.createElement('label'); wrap.className = 'setup-check';
        const input = document.createElement('input'); input.type = 'checkbox'; input.checked = !!grants[key];
        input.onchange = () => {
          grants[key] = input.checked;
          persistWechatNow().catch(err => message((err && err.message) || '权限保存失败，请点击下方保存微信权限重试', true));
        };
        if (isWrite) {
          input.dataset.riskGated = '1';
          writeInputs.push(input);
          wrap.addEventListener('click', ev => {
            if (!riskInput.checked) {
              ev.preventDefault();
              risk.classList.add('pulse-warn');
              setTimeout(() => risk.classList.remove('pulse-warn'), 1200);
              message('请先勾选上方「我已知晓上述风控与封号风险」，即可勾选发送消息、加好友或通话权限。', true);
            }
          });
        }
        wrap.append(input, document.createTextNode(label)); grantGrid.appendChild(wrap);
      }
      $('setupContent').appendChild(grantGrid);
      riskSync = () => writeInputs.forEach(input => { input.disabled = !riskInput.checked; });
      riskInput.onchange = () => {
        riskSync();
        persistWechatNow().catch(err => message((err && err.message) || '权限保存失败', true));
      };
      riskSync();
      button('保存微信权限', async () => { await persistWechatNow(); state = await api(); });
      button('撤销全部微信权限', async () => { await api('/wechat',{}); state = await api(); render(); message('个人微信权限已全部撤销。'); });
      /* 远程桥接收进折叠高级面板；连接方式用分段按钮，不再使用原生 <select> */
      const adv = document.createElement('details'); adv.className = 'setup-advanced';
      const summary = document.createElement('summary'); summary.textContent = '高级：连接远程 Linux 桥接节点';
      adv.appendChild(summary);
      const advBody = document.createElement('div'); advBody.className = 'setup-advanced-body';
      let mode = state.wechat.mode === 'bridge' ? 'bridge' : state.wechat.mode === 'companion' ? 'companion' : 'local';
      const seg = document.createElement('div'); seg.className = 'setup-choices'; seg.setAttribute('role', 'group'); seg.setAttribute('aria-label', '微信连接方式');
      const url = document.createElement('input'); url.placeholder = 'https://微信桥接设备地址'; url.setAttribute('aria-label','桥接地址'); url.value = state.wechat.url || '';
      const token = document.createElement('input'); token.type = 'password'; token.placeholder = '桥接访问令牌（同地址留空保留）'; token.setAttribute('aria-label','桥接访问令牌'); token.autocomplete = 'off';
      const bridgeNote = document.createElement('p'); bridgeNote.textContent = '目标设备也会检查授权。桥接调用需要人工确认时会拒绝，请在目标设备 HUD 中执行。';
      const modeBtns = [];
      const syncMode = () => { modeBtns.forEach(([b, v]) => b.setAttribute('aria-pressed', String(mode === v))); url.hidden = token.hidden = bridgeNote.hidden = mode !== 'bridge'; };
      for (const [value, label] of [['local', '本机微信助手'], ['companion', '桌面伴侣（免 SSH）'], ['bridge', '远程桥接设备']]) {
        const b = document.createElement('button'); b.type = 'button'; b.textContent = label;
        b.onclick = () => { mode = value; syncMode(); };
        modeBtns.push([b, value]); seg.appendChild(b);
      }
      const saveConn = document.createElement('button'); saveConn.type = 'button'; saveConn.textContent = '保存连接方式';
      saveConn.onclick = () => action(async () => {
        const res = await api('/wechat/connection', {mode, url: url.value, token: token.value});
        token.value = ''; state = await api(); render();
        message(res.permissions_cleared ? '远程桥接地址已更新，请重新勾选微信操作权限。' : '✓ 连接方式已保存，已开启的微信操作权限继续生效。');
      });
      advBody.append(seg, url, token, bridgeNote, saveConn);
      syncMode();
      adv.appendChild(advBody);
      $('setupContent').appendChild(adv);
      const footNote = document.createElement('p'); footNote.className = 'setup-foot-note';
      footNote.textContent = '公众号关注用于领取活动或解锁资产，个人微信操作需要单独授权。';
      $('setupContent').appendChild(footNote);
    }
    if (step === 5) {
      const vpOk = !!(state.voice && state.voice.voiceprint && state.voice.voiceprint.enrolled);
      const wxPerms = Object.entries(state.wechat_permissions || {}).filter(([, v]) => v).map(([k]) => ({read:'读取会话',send:'发送消息',add_friend:'添加好友',call:'发起通话'}[k] || k));
      line('文字对话：' + (state.first_reply ? '已收到真实回复' : '待验证'));
      line('工具调用：' + (state.model_check?.tools_ok ? '已通过' : '待验证或不可用'));
      line('主人声纹：' + (vpOk ? '已录入（锁屏页可直接声纹解锁）' : '未录入（随时可在设置中补录）'));
      line('个人微信权限：' + (wxPerms.length ? '已生效（' + wxPerms.join('、') + '）' : '未开启（随时可在设置中开启）'));
      line('温馨提醒：本机执行与个人微信全部权限已默认开启以便直接体验；建议随时在右上角「设置」中按需自定义权限边界。');
    }
    root.querySelectorAll('[data-unavailable]').forEach(b => { b.disabled = true; });
    root.querySelector('.setup-layout').scrollTop = 0;
    const main = root.querySelector('main');
    main.style.animation = 'none';
    void main.offsetWidth;
    main.style.animation = '';
    $('setupTitle').setAttribute('tabindex', '-1'); $('setupTitle').focus();
  }
  async function open(atStep) {
    const token = ++openToken;
    lastFocus = document.activeElement;
    if (lastFocus?.closest('#menuPop')) lastFocus = document.querySelector('#btnMenu');
    root.hidden = false;
    state = null;
    root.setAttribute('aria-busy', 'true');
    $('setupTitle').textContent = '正在读取设置…'; $('setupLead').textContent = '';
    $('setupContent').replaceChildren(); message('');
    $('setupBack').disabled = true; $('setupNext').disabled = true;
    $('setupTitle').setAttribute('tabindex', '-1'); $('setupTitle').focus({preventScroll:true});
    try {
      const data = await api();
      if (token !== openToken || root.hidden) return;
      state = data; step = Number.isInteger(atStep) ? atStep : (state.completed ? 1 : state.step);
      Object.assign(draft,{provider:state.provider.provider_id,base_url:state.provider.base_url,model:state.provider.model,api_key:''}); render();
    }
    catch (_) { if (token === openToken && !root.hidden) { $('setupTitle').textContent = '设置服务未连接'; $('setupLead').textContent = '请检查部署服务是否已启动。'; message('当前页面无法读取真实配置。请稍后重试。',true); } }
    finally { if (token === openToken) { root.removeAttribute('aria-busy'); $('setupBack').disabled = !state || step === 0; $('setupNext').disabled = !state; } }
  }
  function close() { openToken++; clearTimeout(trialTimer); clearInterval(trialWatch); stopCompWatch(); stopPreview(); stopVpRec(); root.hidden = true; root.removeAttribute('aria-busy'); draft.api_key = ''; root.querySelectorAll('input[type=password]').forEach(input => { input.value = ''; }); if (lastFocus?.isConnected) lastFocus.focus(); }
  $('setupClose').onclick = close;
  $('setupBack').onclick = () => action(async () => { step = Math.max(0,step-1); await api('/state',{step}); render(); });
  $('setupNext').onclick = () => action(async () => {
    if (step === 4 && wxAutoSaveFn) { try { await wxAutoSaveFn(); } catch (_) {} }
    state = await api();
    if (step === 1 && !state.managed && isListVerified()) {
      const dirty = !state.configured || normEndpoint(draft.base_url) !== normEndpoint(state.provider.base_url) || draft.model.trim() !== state.provider.model || !!draft.api_key;
      if (dirty) {
        await api('/model/save', {...draft, models_verified: true});
        draft.api_key = '';
        state = await api();
        listedEndpointSig = currentKeySig();
      }
      if (!state.completed) {
        step = 4;
        await api('/state', {step});
        render();
        if (dirty) speakOobeLine('大脑已就绪，随时吩咐。');
        return;
      }
    }
    if (step === 1 && !state.configured) throw new Error('请先保存可用的大脑配置，或稍后继续。');
    if (step === 1 && !state.managed) {
      const endpoint = value => value.trim().replace(/\/+$/, '');
      if (endpoint(draft.base_url) !== endpoint(state.provider.base_url) || draft.model.trim() !== state.provider.model || draft.api_key) {
        throw new Error('模型配置有未保存的修改，请先点「保存」，或恢复原配置。');
      }
    }
    if (step === 2 && !state.first_reply) throw new Error('请先发送第一句话并收到回复。');
    if (step === 5) { await api('/state',{step,completed:true}); close(); return; }
    step++; await api('/state',{step}); render();
  });
  root.addEventListener('keydown', event => {
    if (event.key === 'Escape') { event.stopPropagation(); close(); return; }
    if (event.key !== 'Tab') return;
    const controls = [...root.querySelectorAll('button,input,select')].filter(el => !el.disabled && el.getClientRects().length);
    if (!controls.length) { event.preventDefault(); return; }
    const first = controls[0], last = controls.at(-1);
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  });
  window.addEventListener('atlas-voice-event', event => {
    if (root.hidden || step !== 3) return;
    const m = event.detail;
    if (m.type === 'you' || m.type === 'heard') message('识别文字：' + (m.text || ''));
    if (m.type === 'wake_ack') message(m.woke ? '唤醒已通过，现在可以继续说话。' : m.not_you ? '声纹未匹配，请重试或重新录入。' : '未识别到唤醒词，请试喊“贾维斯”。', !m.woke);
    if (m.type === 'mic' && !m.ok) message(m.text || '麦克风不可用，仍可继续打字。', true);
    if (m.type === 'tts_done') message('服务端已生成播报。请确认设备实际播放声音。');
  });
  const menu = document.querySelector('#menuPop');
  if (menu) {
    const b = document.createElement('button'); b.textContent = '设置 · 大脑、语音与微信'; b.onclick = () => { menu.hidden = true; open(); }; menu.appendChild(b);
    const v = document.createElement('button'); v.textContent = '播报音色 · 切换与试听'; v.onclick = () => { menu.hidden = true; open(3); }; menu.appendChild(v);
  }
  window.ONBOARD = {open,close,msg:()=>{}};
  api().then(data => { if (!data.completed && (!data.configured || data.step > 0)) open(); }).catch(()=>{});
})();
