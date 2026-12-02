/* <<wechat-gate: 「狮宝网络」公众号扫码关注激活门 + 品牌入口。
   首次启动必须微信扫码关注「狮宝网络」（微信认证服务号）才能使用 HUD API / WebSocket；
   激活后解锁云端 3D 全息高精度模型库（方案 C）。门禁不可跳过：无关闭/跳过按钮，
   Escape 与点击遮罩均无效。Soma 磨砂深色玻璃美学，z-index 置顶。 */
(() => {
  'use strict';
  const API = '/api/atlas/wechat';
  const GATE_CODE = 'WECHAT_ACTIVATION_REQUIRED';
  const state = {
    gate_enabled: false, activated: false, openid_masked: '', activated_at: null,
    provider: '', nickname: '', avatar: '',
    official_account: '狮宝网络', website: 'https://lionbao.com',
    miniprogram: '狮子的宝', qr_banner: '/hud/assets/shibao-wechat-qr.png',
  };
  let locked = false, overlay = null, senceId = null, provider = null, deadline = 0;
  let countTimer = null, pollTimer = null, polling = false;
  const inerted = [];

  const css = document.createElement('style');
  css.textContent = `
#wxGate{position:fixed;inset:0;z-index:2147483000;display:grid;place-items:center;padding:18px;
  background:radial-gradient(circle at 30% 22%,rgba(127,219,255,.14),transparent 46%),radial-gradient(circle at 74% 78%,rgba(255,174,107,.12),transparent 48%),rgba(3,7,13,.88);
  backdrop-filter:blur(26px) saturate(150%);-webkit-backdrop-filter:blur(26px) saturate(150%);
  opacity:1;transition:opacity .5s}
#wxGate.off{opacity:0;pointer-events:none}
#wxGate[hidden]{display:none}
#wxGate .wxg-card{width:min(430px,94vw);max-height:92vh;overflow:auto;padding:26px 26px 20px;border-radius:26px;
  background:linear-gradient(150deg,rgba(255,255,255,.13),rgba(255,255,255,.045) 55%,rgba(10,18,28,.5));
  border:1px solid rgba(255,255,255,.24);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.36),0 30px 70px rgba(0,0,0,.6);
  backdrop-filter:blur(30px) saturate(170%);-webkit-backdrop-filter:blur(30px) saturate(170%);
  color:#f2f7fc;font-family:var(--f-cn,-apple-system,BlinkMacSystemFont,'PingFang SC','Segoe UI',sans-serif);text-align:center}
#wxGate .wxg-brand{display:flex;align-items:center;justify-content:center;gap:10px;margin-bottom:14px}
#wxGate .wxg-mark{width:40px;height:40px;border-radius:50%;display:grid;place-items:center;background:#0b121c;border:1px solid rgba(255,255,255,.22);font-size:19px}
#wxGate .wxg-brand b{font-size:16px;letter-spacing:1.5px;display:block;text-align:left}
#wxGate .wxg-brand small{display:block;font-size:10.5px;color:#9fd3ea;margin-top:2px;text-align:left;letter-spacing:.06em}
#wxGate h2{margin:2px 0 8px;font-size:19px;font-weight:600;letter-spacing:.04em}
#wxGate .wxg-sub{margin:0 0 16px;font-size:12.5px;line-height:1.7;color:#b8ccdc}
#wxGate .wxg-qr{position:relative;width:224px;height:224px;margin:0 auto;border-radius:18px;overflow:hidden;
  background:#fff;border:1px solid rgba(255,255,255,.3);box-shadow:0 12px 32px rgba(0,0,0,.45)}
#wxGate .wxg-qr img{width:100%;height:100%;object-fit:contain;display:block}
#wxGate .wxg-qr img[hidden]{display:none}
#wxGate .wxg-spin{position:absolute;inset:0;display:grid;place-items:center;background:rgba(8,14,22,.92)}
#wxGate .wxg-spin[hidden]{display:none}
#wxGate .wxg-spin i{width:38px;height:38px;border-radius:50%;border:3px solid rgba(127,219,255,.25);border-top-color:#7FDBFF;animation:wxgSpin 1s linear infinite}
@keyframes wxgSpin{to{transform:rotate(360deg)}}
#wxGate .wxg-err{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:8px;padding:12px;background:rgba(8,14,22,.96);color:#ffb8b8;font-size:11.5px;line-height:1.5}
#wxGate .wxg-err img{width:118px;height:118px;object-fit:contain;border-radius:10px;background:#fff;padding:3px}
#wxGate .wxg-err[hidden]{display:none}
#wxGate button{border:0;border-radius:999px;cursor:pointer;font-family:inherit}
#wxGate .wxg-retry{padding:8px 18px;background:#7FDBFF;color:#06121c;font-size:12.5px;font-weight:600}
#wxGate .wxg-count{margin:14px 0 4px;font-size:11.5px;color:#8aa2b6}
#wxGate .wxg-count b{color:#7FDBFF;font-size:13px}
#wxGate .wxg-status{font-size:12.5px;color:#9fd3ea;min-height:18px;margin-bottom:10px}
#wxGate .wxg-meta{font-size:11.5px;color:#b8ccdc;line-height:1.8}
#wxGate .wxg-meta a{color:#7FDBFF;text-decoration:none}
#wxGate .wxg-note{margin-top:12px;padding-top:10px;border-top:1px solid rgba(255,255,255,.12);font-size:10.5px;color:#7d93a6;line-height:1.6}
#wxBrandBtn{width:auto;padding:0 12px;border-radius:999px;gap:6px;display:inline-flex;align-items:center;white-space:nowrap;flex-shrink:0;font:500 12px/1 var(--f-cn,system-ui,sans-serif);letter-spacing:.02em;color:var(--ink,#eef6fc);border:1px solid rgba(255,255,255,.22)}
#wxBrandBtn:hover{border-color:rgba(255,255,255,.38);background:rgba(255,255,255,.16)}
#wxBrandBtn i{font-style:normal;font-size:13px}
#wxBrandBtn img{width:18px;height:18px;border-radius:50%;object-fit:cover;display:block;flex-shrink:0}
#wxBrandCard{position:fixed;inset:0;z-index:2147482000;display:grid;place-items:center;padding:18px;background:rgba(6,10,16,.6);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px)}
#wxBrandCard[hidden]{display:none}
#wxBrandCard .wxb-box{width:min(360px,94vw);max-height:90vh;overflow:auto;border-radius:24px;padding:20px 22px;
  background:linear-gradient(150deg,rgba(255,255,255,.13),rgba(255,255,255,.045) 55%,rgba(10,18,28,.5));
  border:1px solid rgba(255,255,255,.24);box-shadow:inset 0 1px 0 rgba(255,255,255,.36),0 26px 60px rgba(0,0,0,.55);
  backdrop-filter:blur(28px) saturate(170%);-webkit-backdrop-filter:blur(28px) saturate(170%);
  color:#f2f7fc;font-family:var(--f-cn,-apple-system,'PingFang SC','Segoe UI',sans-serif)}
#wxBrandCard .wxb-head{display:flex;align-items:center;gap:9px;margin-bottom:12px}
#wxBrandCard .wxb-head b{font-size:15px;letter-spacing:1px;flex:1}
#wxBrandCard .wxb-head small{display:block;font-size:10px;color:#9fd3ea;margin-top:2px}
#wxBrandCard .wxb-x{background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.18);color:#b8ccdc;width:28px;height:28px;border-radius:50%;font-size:14px;line-height:1}
#wxBrandCard img{width:100%;height:auto;display:block;margin:0 auto 14px;border-radius:12px;box-shadow:0 8px 24px rgba(0,0,0,.35)}
#wxBrandCard ul{list-style:none;margin:0 0 12px;padding:0;font-size:12.5px;line-height:2;color:#b8ccdc}
#wxBrandCard ul b{color:#f2f7fc;font-weight:500}
#wxBrandCard ul a{color:#7FDBFF;text-decoration:none}
#wxBrandCard .wxb-id{display:flex;align-items:center;gap:10px;margin:0 0 12px;padding:10px 12px;border-radius:14px;background:rgba(127,219,255,.08);border:1px solid rgba(127,219,255,.22)}
#wxBrandCard .wxb-id[hidden]{display:none}
#wxBrandCard .wxb-id img{width:44px;height:44px;border-radius:50%;object-fit:cover;margin:0;box-shadow:none;flex-shrink:0}
#wxBrandCard .wxb-idmark{width:44px;height:44px;border-radius:50%;display:grid;place-items:center;background:#0b121c;border:1px solid rgba(255,255,255,.22);font-size:20px;flex-shrink:0}
#wxBrandCard .wxb-id b{display:block;font-size:13.5px;color:#f2f7fc;font-weight:600;word-break:break-all}
#wxBrandCard .wxb-id small{display:block;font-size:10px;color:#9fd3ea;margin-top:2px}
#wxBrandCard .wxb-state{padding:9px 12px;border-radius:12px;font-size:11.5px;line-height:1.6;margin-bottom:12px;background:rgba(127,219,255,.1);border:1px solid rgba(127,219,255,.3);color:#9fd3ea;word-break:break-all}
#wxBrandCard .wxb-state.off{background:rgba(255,174,107,.1);border-color:rgba(255,174,107,.35);color:#ffd9a8}
#wxBrandCard .wxb-act{width:100%;padding:11px 0;border-radius:999px;background:#7FDBFF;color:#06121c;font-size:13.5px;font-weight:600}
#wxBrandCard .wxb-act.ghost{background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.2);color:#b8ccdc;font-weight:500;margin-top:8px}
#hudToast{position:fixed;left:50%;bottom:34px;transform:translateX(-50%) translateY(16px);z-index:2147483001;
  max-width:88vw;padding:11px 22px;border-radius:999px;background:rgba(12,20,30,.9);border:1px solid rgba(127,219,255,.4);
  color:#eaf6ff;font:500 13px/1.5 var(--f-cn,-apple-system,'PingFang SC',sans-serif);letter-spacing:.02em;
  box-shadow:0 14px 38px rgba(0,0,0,.5);backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);
  opacity:0;pointer-events:none;transition:opacity .3s,transform .3s}
#hudToast.on{opacity:1;transform:translateX(-50%) translateY(0)}`;
  document.head.appendChild(css);

  const esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  /* 头像仅允许 http(s)；加载失败时移除 img，回退 🦁 标记 */
  const avatarOk = url => /^https?:\/\//i.test(String(url || ''));
  const avatarImg = url => `<img src="${esc(url)}" alt="" referrerpolicy="no-referrer">`;
  function guardAvatar(root) {
    const im = root && root.querySelector('img');
    if (im) im.addEventListener('error', () => im.remove());
  }

  /* ---------- toast ---------- */
  let toastEl = null, toastTimer = null;
  function toast(text) {
    if (!toastEl) { toastEl = document.createElement('div'); toastEl.id = 'hudToast'; document.body.appendChild(toastEl); }
    toastEl.textContent = text;
    toastEl.classList.add('on');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.remove('on'), 3600);
  }
  window.hudToast = toast;

  /* ---------- global fetch hook: any API 403 + WECHAT_ACTIVATION_REQUIRED re-locks the gate ---------- */
  const origFetch = window.fetch.bind(window);
  window.fetch = async (...args) => {
    const resp = await origFetch(...args);
    try {
      if (resp.status === 403) {
        resp.clone().json().then(d => { if (d && d.code === GATE_CODE) lock(); }).catch(() => {});
      }
    } catch (_) { /* never break the original response */ }
    return resp;
  };

  /* ---------- activation state ---------- */
  async function refreshMe() {
    try {
      const r = await origFetch(API + '/me', { cache: 'no-store' });
      const d = await r.json();
      if (d && d.ok) Object.assign(state, d);
    } catch (_) { /* offline: keep last known state */ }
    renderBrand();
    return state;
  }

  /* ---------- full-screen gate (NOT skippable) ---------- */
  function buildOverlay() {
    overlay = document.createElement('div');
    overlay.id = 'wxGate';
    overlay.hidden = true;
    overlay.innerHTML = `<div class="wxg-card" role="dialog" aria-modal="true" aria-label="微信扫码关注激活">
      <div class="wxg-brand"><span class="wxg-mark" aria-hidden="true">🦁</span><span><b>狮宝网络</b><small>微信认证服务号 · 官网 lionbao.com</small></span></div>
      <h2>微信扫码 · 免费激活 Atlas</h2>
      <p class="wxg-sub">首次使用请用微信扫码关注「狮宝网络」公众号，即可免费激活，并解锁云端 3D 全息高精度模型库。</p>
      <div class="wxg-qr">
        <img id="wxgQrImg" alt="狮宝网络 实时带参二维码" hidden>
        <div class="wxg-spin" id="wxgSpin"><i></i></div>
        <div class="wxg-err" id="wxgErr" hidden>
          <span id="wxgErrMsg">实时二维码获取失败</span>
          <img src="${esc(state.qr_banner)}" alt="狮宝网络 公众号二维码">
          <button type="button" class="wxg-retry" id="wxgRetry">重试获取二维码</button>
        </div>
      </div>
      <div class="wxg-count"><b id="wxgCount">110</b> 秒后自动刷新二维码 · 每 2.5 秒检测扫码结果</div>
      <div class="wxg-status" id="wxgStatus">正在获取实时二维码…</div>
      <div class="wxg-meta">官网 <a href="${esc(state.website)}" target="_blank" rel="noopener">lionbao.com</a> · 微信小程序「${esc(state.miniprogram)}」</div>
      <div class="wxg-note">Atlas 个人非商业免费使用（PolyForm Noncommercial 1.0.0）· 激活解锁云端 3D 资产；关注后在小程序「狮子的宝」完成一次点击，可在设置中领取 $1 体验 Key（每微信号限领 1 次）</div>
    </div>`;
    document.body.appendChild(overlay);
    overlay.addEventListener('click', e => { e.stopPropagation(); /* 点击遮罩不关闭 */ });
    overlay.querySelector('#wxgRetry').addEventListener('click', e => { e.stopPropagation(); startQr(); });
    const img = overlay.querySelector('#wxgQrImg');
    img.addEventListener('load', () => { overlay.querySelector('#wxgSpin').hidden = true; img.hidden = false; });
    img.addEventListener('error', () => showQrError('二维码图片加载失败，请重试'));
  }

  function setInert(on) {
    const targets = [document.querySelector('.hud'), document.getElementById('stage'), document.getElementById('statsHolo')];
    if (on) {
      inerted.length = 0;
      targets.forEach(el => { if (el && !el.inert) { el.inert = true; inerted.push(el); } });
      document.body.style.overflow = 'hidden';
    } else {
      inerted.forEach(el => { el.inert = false; });
      inerted.length = 0;
      document.body.style.overflow = '';
    }
  }

  function lock() {
    if (locked) return;
    locked = true;
    if (!overlay) buildOverlay();
    overlay.hidden = false;
    overlay.classList.remove('off');
    setInert(true);
    startQr();
  }

  function stopTimers() {
    clearInterval(countTimer); countTimer = null;
    clearInterval(pollTimer); pollTimer = null;
    polling = false;
  }

  function showQrError(msg) {
    if (!overlay) return;
    overlay.querySelector('#wxgSpin').hidden = true;
    overlay.querySelector('#wxgQrImg').hidden = true;
    const err = overlay.querySelector('#wxgErr');
    err.hidden = false;
    overlay.querySelector('#wxgErrMsg').textContent = msg + '（下方为「狮宝网络」公众号引导图）';
    overlay.querySelector('#wxgStatus').textContent = '可先扫码关注静态公众号码，再点「重试获取二维码」';
  }

  async function startQr() {
    if (!overlay) return;
    stopTimers();
    const spin = overlay.querySelector('#wxgSpin'), img = overlay.querySelector('#wxgQrImg'), err = overlay.querySelector('#wxgErr');
    err.hidden = true; spin.hidden = false; img.hidden = true;
    overlay.querySelector('#wxgStatus').textContent = '正在获取实时二维码…';
    try {
      const r = await origFetch(API + '/qr', { method: 'POST' });
      const d = await r.json().catch(() => ({}));
      if (!r.ok || !d.ok || !d.qrcode) throw new Error(d.message || ('HTTP ' + r.status));
      senceId = d.sence_id;
      provider = d.provider || null;
      deadline = Date.now() + (Number(d.ttl_seconds) || 110) * 1000;
      img.src = d.qrcode;
      overlay.querySelector('#wxgStatus').textContent = '请用微信扫一扫，关注「狮宝网络」';
      countTimer = setInterval(() => {
        const left = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
        const el = overlay && overlay.querySelector('#wxgCount');
        if (el) el.textContent = String(left);
        if (left <= 0) startQr();
      }, 1000);
      pollTimer = setInterval(pollStatus, 2500);
    } catch (e) {
      showQrError('实时二维码获取失败：' + (e && e.message ? e.message : '网络异常'));
    }
  }

  async function pollStatus() {
    if (!locked || !senceId || polling) return;
    polling = true;
    try {
      const r = await origFetch(API + '/status', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(provider ? { sence_id: senceId, provider } : { sence_id: senceId }),
      });
      const d = await r.json().catch(() => ({}));
      if (d && d.ok && d.activated) { onActivated(d.openid_masked); return; }
      const el = overlay && overlay.querySelector('#wxgStatus');
      if (el) el.textContent = r.ok ? '等待扫码关注…（关注后自动解锁）' : '扫码状态查询暂时失败，自动重试中…';
    } catch (_) { /* keep polling */ }
    finally { polling = false; }
  }

  function onActivated(masked) {
    stopTimers();
    locked = false;
    state.activated = true;
    if (masked) state.openid_masked = masked;
    state.activated_at = new Date().toISOString();
    if (overlay) {
      overlay.classList.add('off');
      setTimeout(() => { if (overlay && !locked) overlay.hidden = true; }, 520);
    }
    setInert(false);
    toast('已通过「狮宝网络」激活 Atlas');
    renderBrand();
    refreshMe(); /* 拉取 provider / nickname / avatar 并刷新品牌展示 */
    if (window.hudReconnectLive) window.hudReconnectLive();
  }

  /* Escape 不可关闭门禁（capture 阶段最先注册，stopImmediatePropagation 连同层监听一并拦截） */
  document.addEventListener('keydown', e => {
    if (locked && e.key === 'Escape') { e.preventDefault(); e.stopImmediatePropagation(); }
  }, true);

  /* ---------- 品牌入口：顶栏徽章 + 菜单项 + 卡片 ---------- */
  let brandCard = null;
  function renderBrand() {
    const nick = state.activated ? String(state.nickname || '') : '';
    const ava = state.activated && avatarOk(state.avatar) ? String(state.avatar) : '';
    const st = brandCard && brandCard.querySelector('.wxb-state');
    if (st) {
      st.classList.toggle('off', !state.activated);
      st.innerHTML = state.activated
        ? '✅ 已激活 · 微信 openid <b>' + esc(state.openid_masked || '—') + '</b>' + (state.activated_at ? '<br>激活时间 ' + esc(state.activated_at) : '')
        : '⚠ 未激活 · 扫码关注「狮宝网络」后即可免费使用并解锁云端 3D 模型库';
    }
    const idBox = brandCard && brandCard.querySelector('.wxb-id');
    if (idBox) {
      idBox.hidden = !(nick || ava);
      if (nick || ava) {
        idBox.innerHTML = (ava ? avatarImg(ava) : '<span class="wxb-idmark" aria-hidden="true">🦁</span>')
          + '<span><b>' + esc(nick || '微信用户') + '</b><small>已激活微信身份</small></span>';
        guardAvatar(idBox);
      }
    }
    const act = brandCard && brandCard.querySelector('.wxb-act');
    if (act) {
      act.textContent = state.activated ? '重新扫码 / 查看激活二维码' : '立即扫码激活';
      const ghost = brandCard.querySelector('.wxb-act.ghost');
      if (ghost) ghost.hidden = !state.activated;
    }
    const btn = document.getElementById('wxBrandBtn');
    if (btn) {
      btn.title = state.activated ? '狮宝网络 · 已激活' : '狮宝网络 · 待激活';
      if (nick || ava) {
        btn.innerHTML = (ava ? avatarImg(ava) : '<i aria-hidden="true">🦁</i>')
          + '<span>' + esc(nick || '狮宝网络') + '</span>';
        guardAvatar(btn);
      } else {
        btn.innerHTML = '<i aria-hidden="true">🦁</i><span>狮宝网络</span>';
      }
    }
  }

  function openBrand() {
    if (!brandCard) {
      brandCard = document.createElement('div');
      brandCard.id = 'wxBrandCard';
      brandCard.innerHTML = `<div class="wxb-box" role="dialog" aria-label="狮宝网络 公众号">
        <div class="wxb-head"><span aria-hidden="true" style="font-size:20px">🦁</span><span style="flex:1"><b>狮宝网络</b><small>微信认证服务号</small></span><button type="button" class="wxb-x" aria-label="关闭">×</button></div>
        <img src="${esc(state.qr_banner)}" alt="狮宝网络 公众号二维码">
        <ul>
          <li>公众号 <b>狮宝网络</b>（微信认证服务号）</li>
          <li>官网 <a href="${esc(state.website)}" target="_blank" rel="noopener">https://lionbao.com</a></li>
          <li>微信小程序 <b>${esc(state.miniprogram)}</b></li>
        </ul>
        <div class="wxb-id" hidden></div>
        <div class="wxb-state off"></div>
        <button type="button" class="wxb-act">立即扫码激活</button>
        <button type="button" class="wxb-act ghost" hidden>切换微信号（退出本地激活）</button>
      </div>`;
      document.body.appendChild(brandCard);
      brandCard.addEventListener('click', e => { if (e.target === brandCard) closeBrand(); });
      brandCard.querySelector('.wxb-x').addEventListener('click', closeBrand);
      brandCard.querySelector('.wxb-act:not(.ghost)').addEventListener('click', () => { closeBrand(); lock(); });
      brandCard.querySelector('.wxb-act.ghost').addEventListener('click', async () => {
        try { await origFetch(API + '/logout', { method: 'POST' }); } catch (_) {}
        state.activated = false; state.openid_masked = ''; state.activated_at = null;
        state.provider = ''; state.nickname = ''; state.avatar = '';
        closeBrand(); renderBrand(); lock();
      });
      document.addEventListener('keydown', e => { if (e.key === 'Escape' && !locked && brandCard && !brandCard.hidden) closeBrand(); }, true);
    }
    brandCard.hidden = false;
    refreshMe();
  }
  function closeBrand() { if (brandCard) brandCard.hidden = true; }

  function mountBrandEntry() {
    const icons = document.querySelector('.icons');
    const wrap = icons && icons.querySelector('.menu-wrap');
    if (icons && wrap) {
      const btn = Object.assign(document.createElement('button'), {
        className: 'icon-btn', type: 'button', id: 'wxBrandBtn', title: '狮宝网络 · 公众号',
      });
      btn.setAttribute('aria-label', '狮宝网络 公众号入口');
      btn.innerHTML = '<i aria-hidden="true">🦁</i><span>狮宝网络</span>';
      btn.addEventListener('click', e => { e.stopPropagation(); openBrand(); });
      icons.insertBefore(btn, wrap);
    }
    const pop = document.getElementById('menuPop');
    if (pop) {
      const mb = Object.assign(document.createElement('button'), { type: 'button', textContent: '狮宝网络 · 公众号' });
      mb.addEventListener('click', e => { e.stopPropagation(); pop.hidden = true; openBrand(); });
      pop.appendChild(mb);
    }
  }

  window.hudWechatGate = { lock, refresh: refreshMe, state: () => ({ ...state }) };

  mountBrandEntry();
  refreshMe().then(s => { if (s.require_activation_for_hud && s.gate_enabled && !s.activated) lock(); });
})();
