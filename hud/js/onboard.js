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
  const titles = ['你好，我是 Atlas。', '选择你的大脑', '收到第一条真实回复', '让 Atlas 听见你', '连接个人微信', '你的 Atlas 准备好了'];
  const leads = ['几步设置，让这台设备上的 Atlas 为你工作。', '使用本机模型、自己的云端账号，或了解体验额度。', '从已保存的配置发送一句问候，确认真正可用。', '语音可稍后配置。启用后先试音，再试喊“贾维斯”。', '按需选择微信能力，也可以稍后配置。', '完成的项目可以使用，其余项目随时继续配置。'];
  let state = null, step = 0, busy = false, lastFocus = null, openToken = 0;
  const draft = {provider: 'deepseek', base_url: 'https://api.deepseek.com/v1', model: 'deepseek-chat', api_key: ''};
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
    input.oninput = () => { draft[key] = input.value; message('修改后需要重新测试和保存。'); };
    wrap.appendChild(input); $('setupContent').appendChild(wrap);
  }
  function line(text) { const p = document.createElement('p'); p.textContent = text; $('setupContent').appendChild(p); }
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
  /* 三步体验 Key 领取：状态全部来自服务端 /trial/status，浏览器不提交任何身份或密钥。 */
  async function renderTrial(wrap) {
    let st;
    try { st = await trialApi('/status'); }
    catch (error) { if (wrap.isConnected) { wrap.replaceChildren(); message(error.message || '体验额度状态读取失败', true); } return; }
    if (root.hidden || !wrap.isConnected) return;
    const current = st.step === 'need_wechat_scan' ? 0 : st.step === 'need_miniprogram_click' ? 1 : 2;
    const steps = [
      ['1', '微信扫码关注「狮宝网络」公众号', st.wechat_activated],
      ['2', '打开微信小程序「狮子的宝」完成一次点击', st.miniprogram_clicked],
      ['3', '领取 $1 体验 Key 并自动配置', st.claimed],
    ];
    wrap.replaceChildren();
    const kicker = document.createElement('p'); kicker.className = 'trial-kicker'; kicker.textContent = '$1 体验 Key · 三步领取';
    wrap.appendChild(kicker);
    const ol = document.createElement('ol'); ol.className = 'trial-steps';
    steps.forEach(([n, text, done], i) => ol.appendChild(trialStep(n, text, done ? 'trial-done' : i === current && st.step !== 'service_unavailable' ? 'trial-current' : '')));
    wrap.appendChild(ol);
    const note = document.createElement('p'); note.className = 'trial-note';
    note.textContent = st.message || (st.step === 'ready_to_claim' ? (st.claimed ? '该微信已领取过体验 Key，可再次点击领取重新测连并自动配置（每号限领 1 次）。' : '已就绪。领取后自动测试连接并保存到本机，无需手动填写。') : '也可以随时改用「使用自己的模型」手动填写 API Key。');
    wrap.appendChild(note);
    /* 二维码小卡与操作列并排：纯白主 CTA 始终在首屏可见（Payrix 嵌套构图） */
    const row = document.createElement('div'); row.className = 'trial-row';
    const side = document.createElement('div'); side.className = 'trial-side';
    if (st.step === 'need_wechat_scan') {
      const img = document.createElement('img'); img.src = '/hud/assets/shibao-qr-square.png'; img.alt = '狮宝网络公众号二维码'; img.className = 'setup-qr'; row.appendChild(img);
      const cap = document.createElement('p'); cap.className = 'trial-qr-cap'; cap.textContent = '微信扫码关注 · 狮宝网络\n官网 lionbao.com · 小程序 狮子的宝'; side.appendChild(cap);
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
      const b = document.createElement('button'); b.type = 'button'; b.textContent = '已点击小程序 · 刷新状态';
      b.onclick = () => action(() => renderTrial(wrap)); side.appendChild(b);
    }
    if (st.step === 'ready_to_claim') {
      const b = document.createElement('button'); b.type = 'button'; b.className = 'trial-cta'; b.textContent = '小程序领取 $1 体验 Key 并自动配置';
      b.onclick = () => action(async () => {
        const result = await trialApi('/claim', {});
        state = await api();
        Object.assign(draft, {provider: state.provider.provider_id, base_url: state.provider.base_url, model: state.provider.model, api_key: ''});
        clearTimeout(trialTimer);
        wrap.replaceChildren();
        const ok = document.createElement('p'); ok.className = 'trial-success';
        ok.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M8 12.4l2.8 2.8L16.4 9"/></svg><span>领取成功，已自动测试连接并保存到本机（0600 私有文件）。</span>';
        const meta = document.createElement('p'); meta.className = 'trial-meta';
        meta.textContent = 'Key：' + result.api_key_masked + ' · 模型：' + result.model + (result.quota_usd != null ? ' · 额度：$' + result.quota_usd : '') + ' · 地址：' + result.base_url;
        wrap.append(ok, meta);
        message('体验 Key 已配置，正在进入「首条真实回复验证」，请发送第一句话。');
        trialTimer = setTimeout(() => { if (!root.hidden && step === 1) { step = 2; api('/state', {step: 2}).then(() => render()).catch(() => {}); } }, 2600);
      });
      if (state.managed) { b.disabled = true; b.dataset.unavailable = 'true'; note.textContent = '当前模型由部署环境管理（只读），体验 Key 不能覆盖，请修改部署配置。'; }
      side.appendChild(b);
    }
    if (st.step !== 'ready_to_claim') {
      /* 诚实的 gated 入口：完成扫码关注 + 小程序点击后才解锁，处理中锁定后仍保持禁用。 */
      const entry = document.createElement('button'); entry.type = 'button'; entry.className = 'trial-cta';
      entry.textContent = '小程序领取 $1 体验 Key';
      entry.disabled = true; entry.dataset.unavailable = 'true';
      entry.title = '完成微信扫码关注与小程序点击后解锁';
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
    for (const [value, label] of [['local', '本机 Ollama'], ['cloud', '云端模型'], ['trial', '公众号体验额度']]) {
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
    button('获取模型列表', async () => { const data = await api('/models', {...draft}); mountModelPicker(data.models || []); message((data.models || []).length ? '已获取 ' + data.models.length + ' 个模型，点击即可选用。' : '服务未返回模型，请手动填写。'); });
    button('测试连接', async () => { const check = await api('/model/test', {...draft}); message(check.chat_ok ? '对话已通过 · 工具调用' + (check.tools_ok ? '已通过' : '不可用') : '对话测试失败，请检查配置', !check.chat_ok); });
    if (!state.managed) button('保存并重新验证', async () => { await api('/model/save', {...draft}); draft.api_key = ''; state = await api(); message('已保存到部署主机，重启后继续生效。'); });
  }
  function render() {
    $('setupTitle').textContent = titles[step]; $('setupLead').textContent = leads[step]; $('setupProgress').textContent = (step + 1) + ' / 6';
    const dots = $('setupDots');
    if (!dots.children.length) dots.innerHTML = '<i></i><i></i><i></i><i></i><i></i><i></i>';
    [...dots.children].forEach((d, i) => { d.className = i < step ? 'done' : i === step ? 'now' : ''; });
    $('setupContent').replaceChildren(); message(''); $('setupBack').disabled = step === 0;
    $('setupNext').textContent = step === 5 ? '进入 HUD' : '继续';
    root.dataset.step = String(step);
    if (step === 0) { line('先接入大脑并收到回复。语音与个人微信按需开启。'); button('先看看 HUD', async () => close()); }
    if (step === 1) modelView(draft.provider === 'ollama' ? 'local' : 'cloud');
    if (step === 2) {
      line(state.first_reply ? '这套配置已收到真实回复。可以继续，也可以重新发送问候。' : '点击发送「你好 Atlas，请用一句话介绍你自己。」');
      button(state.first_reply ? '重新发送问候' : '发送第一句话', async () => { const reply = await api('/chat', {}); state = await api(); message(reply.text); });
    }
    if (step === 3) {
      line('唤醒词为“贾维斯 / Jarvis”。语音识别服务：' + state.voice.asr + '；播报服务：' + state.voice.tts + '。云端服务会处理录音。');
      line('请在 HTTPS 或本机 localhost 打开。启用后看 HUD 字幕确认识别文字，听一句回复，再试喊唤醒词。');
      button('启用免提并试音', async () => { if (!window.liveSend || !window.liveSend({type:'llm_status'})) throw new Error('语音服务尚未连接'); if (!window.hudToggleWebMic) throw new Error('浏览器语音模块未就绪'); window.hudToggleWebMic(); message('请说一句话，识别文字和唤醒结果会显示在这里。'); });
      button('录入三句声纹', async () => { if (!window.liveSend || !window.liveSend({type:'voiceprint_start'})) throw new Error('语音服务尚未连接'); close(); if (window.hudEnsureMicForEnroll) window.hudEnsureMicForEnroll(); });
      button('删除声纹', async () => { if (!window.liveSend || !window.liveSend({type:'voiceprint_clear'})) throw new Error('语音服务尚未连接'); message('已发送删除请求，请查看 HUD 回执。'); });
    }
    if (step === 4) {
      line(state.wechat.local_helpers ? '已检测到本机助手，微信登录及账号仍需核验。' : state.wechat.bridge_configured ? '已配置桥接地址，设备和微信账号仍需核验。' : '未检测到本机微信助手或桥接配置。请先在部署环境配置设备。');
      const connection = document.createElement('select'); connection.setAttribute('aria-label', '微信连接方式');
      connection.add(new Option('本机微信助手', 'local')); connection.add(new Option('远程桥接设备', 'bridge')); connection.value = state.wechat.mode;
      $('setupContent').appendChild(connection);
      const url = document.createElement('input'); url.placeholder = 'https://微信桥接设备地址'; url.setAttribute('aria-label','桥接地址'); url.value = state.wechat.url || '';
      const token = document.createElement('input'); token.type = 'password'; token.placeholder = '桥接访问令牌（同地址留空保留）'; token.setAttribute('aria-label','桥接访问令牌'); token.autocomplete = 'off';
      $('setupContent').append(url,token);
      function showConnection() { url.hidden = token.hidden = connection.value !== 'bridge'; }
      connection.onchange = showConnection; showConnection();
      button('保存连接方式', async () => { await api('/wechat/connection', {mode:connection.value,url:url.value,token:token.value}); token.value = ''; state = await api(); render(); message('连接方式已保存，旧权限已撤销，请重新选择授权。账号尚未核验。'); });
      if (state.wechat.mode === 'bridge') line('目标设备也会检查授权。桥接调用需要人工确认时会拒绝，请在目标设备 HUD 中执行。');
      const grants = {...state.wechat_permissions};
      for (const [key,label] of [['read','读取会话和联系人'],['send','发送消息（逐次确认）'],['add_friend','添加好友（逐次确认）'],['call','发起通话（逐次确认）']]) {
        const wrap = document.createElement('label'); wrap.className = 'setup-check'; const input = document.createElement('input'); input.type = 'checkbox'; input.checked = !!grants[key]; input.onchange = () => { grants[key] = input.checked; }; wrap.append(input, document.createTextNode(label)); $('setupContent').appendChild(wrap);
      }
      button('保存微信权限', async () => { await api('/wechat',grants); state = await api(); message('权限已保存。外发操作仍需逐次确认。'); });
      button('撤销全部微信权限', async () => { await api('/wechat',{}); state = await api(); render(); message('个人微信权限已全部撤销。'); });
      line('公众号关注用于领取活动或解锁资产，个人微信操作需要单独授权。');
    }
    if (step === 5) {
      line('文字对话：' + (state.first_reply ? '已收到真实回复' : '待验证'));
      line('工具调用：' + (state.model_check?.tools_ok ? '已通过' : '待验证或不可用'));
      line('语音：请以实际试音和唤醒回执为准；微信账号：待核验。');
      line('从 HUD 菜单的“设置”可重新检查和修改授权。');
    }
    root.querySelectorAll('[data-unavailable]').forEach(b => { b.disabled = true; });
    root.querySelector('.setup-layout').scrollTop = 0;
    const main = root.querySelector('main');
    main.style.animation = 'none';
    void main.offsetWidth;
    main.style.animation = '';
    $('setupTitle').setAttribute('tabindex', '-1'); $('setupTitle').focus();
  }
  async function open() {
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
      state = data; step = state.completed ? 1 : state.step;
      Object.assign(draft,{provider:state.provider.provider_id,base_url:state.provider.base_url,model:state.provider.model,api_key:''}); render();
    }
    catch (_) { if (token === openToken && !root.hidden) { $('setupTitle').textContent = '设置服务未连接'; $('setupLead').textContent = '请检查部署服务是否已启动。'; message('当前页面无法读取真实配置。请稍后重试。',true); } }
    finally { if (token === openToken) { root.removeAttribute('aria-busy'); $('setupBack').disabled = !state || step === 0; $('setupNext').disabled = !state; } }
  }
  function close() { openToken++; clearTimeout(trialTimer); clearInterval(trialWatch); root.hidden = true; root.removeAttribute('aria-busy'); draft.api_key = ''; root.querySelectorAll('input[type=password]').forEach(input => { input.value = ''; }); if (lastFocus?.isConnected) lastFocus.focus(); }
  $('setupClose').onclick = close;
  $('setupBack').onclick = () => action(async () => { step = Math.max(0,step-1); await api('/state',{step}); render(); });
  $('setupNext').onclick = () => action(async () => {
    state = await api();
    if (step === 1 && !state.configured) throw new Error('请先保存可用的大脑配置，或稍后继续。');
    if (step === 1 && !state.managed) {
      const endpoint = value => value.trim().replace(/\/+$/, '');
      if (endpoint(draft.base_url) !== endpoint(state.provider.base_url) || draft.model.trim() !== state.provider.model || draft.api_key) {
        throw new Error('模型配置有未保存的修改，请先保存并重新验证，或恢复原配置。');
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
  if (menu) { const b = document.createElement('button'); b.textContent = '设置 · 大脑、语音与微信'; b.onclick = () => { menu.hidden = true; open(); }; menu.appendChild(b); }
  window.ONBOARD = {open,close,msg:()=>{}};
  api().then(data => { if (!data.completed && (!data.configured || data.step > 0)) open(); }).catch(()=>{});
})();
