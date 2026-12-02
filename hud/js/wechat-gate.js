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
  background:rgba(6,6,8,.58);
  backdrop-filter:blur(22px) saturate(150%);-webkit-backdrop-filter:blur(22px) saturate(150%);
  opacity:1;transition:opacity .5s}
#wxGate::before,#wxGate::after{content:"";position:absolute;width:56vmax;height:56vmax;border-radius:50%;pointer-events:none;filter:blur(10px)}
#wxGate::before{left:-18vmax;top:-20vmax;background:radial-gradient(circle,rgba(216,134,68,.20) 0%,rgba(216,134,68,.06) 44%,transparent 70%)}
#wxGate::after{right:-20vmax;bottom:-22vmax;background:radial-gradient(circle,rgba(66,146,184,.18) 0%,rgba(66,146,184,.05) 46%,transparent 72%)}
#wxGate.off{opacity:0;pointer-events:none}
#wxGate[hidden]{display:none}
#wxGate .wxg-card{position:relative;width:min(430px,94vw);max-height:92vh;overflow:auto;padding:10px;border-radius:30px;
  background:linear-gradient(150deg,rgba(255,255,255,.085) 0%,rgba(255,255,255,.028) 42%,rgba(18,18,22,.50) 100%);
  border:0;
  box-shadow:0 30px 70px rgba(0,0,0,.62);
  backdrop-filter:blur(30px) saturate(165%);-webkit-backdrop-filter:blur(30px) saturate(165%);
  color:#F5F5F7;font-family:var(--f-cn,-apple-system,BlinkMacSystemFont,'PingFang SC','Segoe UI',sans-serif);text-align:center}
#wxGate .wxg-card::before{content:"";position:absolute;inset:0;border-radius:inherit;padding:1px;
  background:linear-gradient(135deg,rgba(255,255,255,.42) 0%,rgba(255,255,255,.14) 26%,rgba(255,255,255,.04) 56%,rgba(255,255,255,.10) 100%);
  -webkit-mask:linear-gradient(#fff 0 0) content-box,linear-gradient(#fff 0 0);-webkit-mask-composite:xor;mask-composite:exclude;pointer-events:none}
#wxGate .wxg-card::after{content:"";position:absolute;inset:0;border-radius:inherit;
  background:radial-gradient(200px 110px at 88% -6%,rgba(232,196,138,.14) 0%,rgba(216,224,116,.05) 46%,transparent 74%);pointer-events:none}
#wxGate .tg-grain,#wxBrandCard .tg-grain{position:absolute;inset:0;border-radius:inherit;pointer-events:none;z-index:1;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='160' height='160'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.85' numOctaves='2' stitchTiles='stitch'/%3E%3CfeColorMatrix type='saturate' values='0'/%3E%3CfeComponentTransfer%3E%3CfeFuncA type='linear' slope='0' intercept='1'/%3E%3C/feComponentTransfer%3E%3C/filter%3E%3Crect width='160' height='160' filter='url(%23n)'/%3E%3C/svg%3E");
  background-size:160px 160px;mix-blend-mode:overlay;opacity:.035}
#wxGate .wxg-pocket{position:relative;z-index:2;border-radius:22px;padding:24px 22px 18px;background:rgba(255,255,255,.042);box-shadow:inset 0 1px 0 rgba(255,255,255,.07)}
#wxGate .wxg-brand{display:flex;align-items:center;justify-content:center;gap:10px;margin-bottom:14px}
#wxGate .wxg-mark{width:40px;height:40px;border-radius:50%;display:grid;place-items:center;background:rgba(8,8,10,.72);border:1px solid rgba(255,255,255,.14);color:rgba(255,255,255,.86)}
#wxGate .wxg-mark svg{width:20px;height:20px}
#wxGate .wxg-brand b{font-size:15px;font-weight:400;letter-spacing:1.2px;display:block;text-align:left}
#wxGate .wxg-brand small{display:flex;align-items:center;gap:6px;font-size:10.5px;color:rgba(255,255,255,.48);margin-top:2px;text-align:left;letter-spacing:.06em}
#wxGate h2{margin:2px 0 8px;font-size:20px;font-weight:300;letter-spacing:-.01em}
#wxGate .wxg-sub{margin:0 0 16px;font-size:12.5px;line-height:1.7;color:rgba(255,255,255,.52)}
#wxGate .wxg-qr{position:relative;width:224px;height:224px;margin:0 auto;border-radius:18px;overflow:hidden;
  background:#fff;padding:10px;border:0;box-shadow:0 0 0 1px rgba(255,255,255,.16),0 14px 34px rgba(0,0,0,.52),0 0 26px rgba(216,224,116,.10)}
#wxGate .wxg-qr img{width:100%;height:100%;object-fit:contain;display:block}
#wxGate .wxg-qr img[hidden]{display:none}
#wxGate .wxg-spin{position:absolute;inset:0;display:grid;place-items:center;background:rgba(246,246,248,.94)}
#wxGate .wxg-spin[hidden]{display:none}
#wxGate .wxg-spin i{width:38px;height:38px;border-radius:50%;border:2px solid rgba(10,10,13,.15);border-top-color:#0A0A0C;animation:wxgSpin 1s linear infinite}
@keyframes wxgSpin{to{transform:rotate(360deg)}}
#wxGate .wxg-err{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:8px;padding:12px;background:rgba(246,246,248,.96);color:#A8443A;font-size:11.5px;line-height:1.5}
#wxGate .wxg-err img{width:118px;height:118px;object-fit:contain;border-radius:10px;background:#fff;padding:0}
#wxGate .wxg-err[hidden]{display:none}
#wxGate button{border:0;border-radius:999px;cursor:pointer;font-family:inherit}
#wxGate .wxg-retry{padding:8px 18px;background:#0A0A0C;color:#FFFFFF;font-size:12.5px;font-weight:500}
#wxGate .wxg-count{margin:14px 0 4px;font-size:11.5px;color:rgba(255,255,255,.44)}
#wxGate .wxg-count b{color:#FFFFFF;font-size:13px;font-weight:400;font-variant-numeric:tabular-nums}
#wxGate .wxg-status{font-size:12.5px;color:rgba(255,255,255,.62);min-height:18px;margin-bottom:10px}
#wxGate .wxg-meta{font-size:11.5px;color:rgba(255,255,255,.52);line-height:1.8}
#wxGate .wxg-meta a{color:rgba(255,255,255,.78);text-decoration:none}
#wxGate .wxg-note{margin-top:12px;padding-top:10px;border-top:1px solid rgba(255,255,255,.08);font-size:10.5px;color:rgba(255,255,255,.38);line-height:1.6}
#wxBrandBtn{width:auto;padding:0 12px;border-radius:999px;gap:7px;display:inline-flex;align-items:center;white-space:nowrap;flex-shrink:0;font:500 12px/1 var(--f-cn,system-ui,sans-serif);letter-spacing:.02em;color:var(--ink,#F5F5F7);border:1px solid rgba(255,255,255,.08)}
#wxBrandBtn:hover{border-color:rgba(255,255,255,.18);background:rgba(255,255,255,.10)}
#wxBrandBtn svg{width:16px;height:16px;color:rgba(255,255,255,.86);flex:none}
#wxBrandBtn .wx-dot{width:5px;height:5px;border-radius:50%;background:#D8E074;box-shadow:0 0 8px rgba(216,224,116,.7);flex:none}
#wxBrandBtn .wx-dot.off{background:rgba(216,134,68,.9);box-shadow:0 0 8px rgba(216,134,68,.55)}
#wxBrandBtn img{width:18px;height:18px;border-radius:50%;object-fit:cover;display:block;flex-shrink:0}
#wxBrandCard{position:fixed;inset:0;z-index:2147482000;display:grid;place-items:center;padding:18px;background:rgba(6,6,8,.6);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px)}
#wxBrandCard[hidden]{display:none}
#wxBrandCard .wxb-box{position:relative;width:min(360px,94vw);max-height:90vh;overflow:auto;border-radius:26px;padding:10px;
  background:linear-gradient(150deg,rgba(255,255,255,.085) 0%,rgba(255,255,255,.028) 42%,rgba(18,18,22,.50) 100%);
  border:0;box-shadow:0 26px 60px rgba(0,0,0,.58);
  backdrop-filter:blur(28px) saturate(165%);-webkit-backdrop-filter:blur(28px) saturate(165%);
  color:#F5F5F7;font-family:var(--f-cn,-apple-system,'PingFang SC','Segoe UI',sans-serif)}
#wxBrandCard .wxb-box::before{content:"";position:absolute;inset:0;border-radius:inherit;padding:1px;
  background:linear-gradient(135deg,rgba(255,255,255,.42) 0%,rgba(255,255,255,.14) 26%,rgba(255,255,255,.04) 56%,rgba(255,255,255,.10) 100%);
  -webkit-mask:linear-gradient(#fff 0 0) content-box,linear-gradient(#fff 0 0);-webkit-mask-composite:xor;mask-composite:exclude;pointer-events:none}
#wxBrandCard .wxb-box::after{content:"";position:absolute;inset:0;border-radius:inherit;
  background:radial-gradient(180px 100px at 88% -6%,rgba(232,196,138,.13) 0%,rgba(216,224,116,.05) 46%,transparent 74%);pointer-events:none}
#wxBrandCard .wxb-pocket{position:relative;z-index:2;border-radius:20px;padding:18px 20px;background:rgba(255,255,255,.042);box-shadow:inset 0 1px 0 rgba(255,255,255,.07)}
#wxBrandCard .wxb-head{display:flex;align-items:center;gap:9px;margin-bottom:12px}
#wxBrandCard .wxb-head b{font-size:15px;font-weight:400;letter-spacing:1px;flex:1}
#wxBrandCard .wxb-head small{display:block;font-size:10px;color:rgba(255,255,255,.48);margin-top:2px}
#wxBrandCard .wxb-seal{width:32px;height:32px;border-radius:50%;display:grid;place-items:center;background:rgba(8,8,10,.72);border:1px solid rgba(255,255,255,.14);color:rgba(255,255,255,.86);flex:none}
#wxBrandCard .wxb-seal svg{width:17px;height:17px}
#wxBrandCard .wxb-x{background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.10);color:rgba(255,255,255,.62);width:28px;height:28px;border-radius:50%;font-size:14px;line-height:1}
#wxBrandCard .wxb-qr{width:min(236px,100%);height:auto;display:block;margin:0 auto 14px;border-radius:16px;background:#fff;padding:9px;box-shadow:0 0 0 1px rgba(255,255,255,.16),0 12px 30px rgba(0,0,0,.5),0 0 22px rgba(216,224,116,.08)}
#wxBrandCard ul{list-style:none;margin:0 0 12px;padding:0;font-size:12.5px;line-height:2;color:rgba(255,255,255,.62)}
#wxBrandCard ul b{color:#F5F5F7;font-weight:500}
#wxBrandCard ul a{color:rgba(255,255,255,.78);text-decoration:none}
#wxBrandCard .wxb-id{display:flex;align-items:center;gap:10px;margin:0 0 12px;padding:10px 12px;border-radius:14px;background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.08)}
#wxBrandCard .wxb-id[hidden]{display:none}
#wxBrandCard .wxb-id img{width:44px;height:44px;border-radius:50%;object-fit:cover;margin:0;box-shadow:none;flex-shrink:0}
#wxBrandCard .wxb-idmark{width:44px;height:44px;border-radius:50%;display:grid;place-items:center;background:rgba(8,8,10,.72);border:1px solid rgba(255,255,255,.14);color:rgba(255,255,255,.86);flex-shrink:0}
#wxBrandCard .wxb-idmark svg{width:22px;height:22px}
#wxBrandCard .wxb-id b{display:block;font-size:13.5px;color:#F5F5F7;font-weight:500;word-break:break-all}
#wxBrandCard .wxb-id small{display:block;font-size:10px;color:rgba(255,255,255,.48);margin-top:2px}
#wxBrandCard .wxb-state{display:flex;align-items:flex-start;gap:8px;padding:9px 12px;border-radius:12px;font-size:11.5px;line-height:1.6;margin-bottom:12px;background:rgba(216,224,116,.08);border:1px solid rgba(216,224,116,.22);color:#E4EBA8;word-break:break-all}
#wxBrandCard .wxb-state svg{width:14px;height:14px;flex:none;margin-top:2px}
#wxBrandCard .wxb-state.off{background:rgba(216,134,68,.10);border-color:rgba(216,134,68,.30);color:#ffd9a8}
#wxBrandCard .wxb-act{width:100%;padding:11px 0;border-radius:999px;background:#FFFFFF;color:#0A0A0C;font-size:13.5px;font-weight:500;box-shadow:0 2px 12px rgba(255,255,255,.16),inset 0 1px 0 #FFFFFF}
#wxBrandCard .wxb-act.ghost{background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.10);color:rgba(255,255,255,.62);font-weight:400;margin-top:8px;box-shadow:none}
#hudToast{position:fixed;left:50%;bottom:34px;transform:translateX(-50%) translateY(16px);z-index:2147483001;
  max-width:88vw;padding:11px 22px;border-radius:999px;background:rgba(14,14,17,.92);border:1px solid rgba(255,255,255,.10);
  color:#F5F5F7;font:500 13px/1.5 var(--f-cn,-apple-system,'PingFang SC',sans-serif);letter-spacing:.02em;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.14),0 14px 38px rgba(0,0,0,.5);backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);
  opacity:0;pointer-events:none;transition:opacity .3s,transform .3s}
#hudToast.on{opacity:1;transform:translateX(-50%) translateY(0)}`;
  document.head.appendChild(css);

  const esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  /* 1.5px 单色细线 SVG 徽标 / 状态图标：零原生 Emoji */
  const SEAL = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="8.6"/><path d="M12 7.6l1.4 3 3 1.4-3 1.4-1.4 3-1.4-3-3-1.4 3-1.4z"/></svg>';
  const CHECK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M8 12.4l2.8 2.8L16.4 9"/></svg>';
  const WARN = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7.6v5.2"/><path d="M12 16.4h.01"/></svg>';
  const QR_SQUARE = '/hud/assets/shibao-qr-square.png';
  const dot = on => '<i class="wx-dot' + (on ? '' : ' off') + '" aria-hidden="true"></i>';
  /* 头像仅允许 http(s)；加载失败时移除 img，回退单色徽标 */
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
    overlay.innerHTML = `<div class="wxg-card" role="dialog" aria-modal="true" aria-label="微信扫码关注激活"><i class="tg-grain" aria-hidden="true"></i><div class="wxg-pocket">
      <div class="wxg-brand"><span class="wxg-mark" aria-hidden="true">${SEAL}</span><span><b>狮宝网络</b><small>微信认证服务号 · 官网 lionbao.com</small></span></div>
      <h2>微信扫码 · 免费激活 Atlas</h2>
      <p class="wxg-sub">首次使用请用微信扫码关注「狮宝网络」公众号，即可免费激活，并解锁云端 3D 全息高精度模型库。</p>
      <div class="wxg-qr">
        <img id="wxgQrImg" alt="狮宝网络 实时带参二维码" hidden>
        <div class="wxg-spin" id="wxgSpin"><i></i></div>
        <div class="wxg-err" id="wxgErr" hidden>
          <span id="wxgErrMsg">实时二维码获取失败</span>
          <img src="${QR_SQUARE}" alt="狮宝网络 公众号二维码">
          <button type="button" class="wxg-retry" id="wxgRetry">重试获取二维码</button>
        </div>
      </div>
      <div class="wxg-count"><b id="wxgCount">110</b> 秒后自动刷新二维码 · 每 2.5 秒检测扫码结果</div>
      <div class="wxg-status" id="wxgStatus">正在获取实时二维码…</div>
      <div class="wxg-meta">官网 <a href="${esc(state.website)}" target="_blank" rel="noopener">lionbao.com</a> · 微信小程序「${esc(state.miniprogram)}」</div>
      <div class="wxg-note">Atlas 个人非商业免费使用（PolyForm Noncommercial 1.0.0）· 激活解锁云端 3D 资产；关注后在小程序「狮子的宝」完成一次点击，可在设置中领取 $1 体验 Key（每微信号限领 1 次）</div>
    </div></div>`;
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
        ? CHECK + '<span>已激活 · 微信 openid <b>' + esc(state.openid_masked || '—') + '</b>' + (state.activated_at ? '<br>激活时间 ' + esc(state.activated_at) : '') + '</span>'
        : WARN + '<span>未激活 · 扫码关注「狮宝网络」后即可免费使用并解锁云端 3D 模型库</span>';
    }
    const idBox = brandCard && brandCard.querySelector('.wxb-id');
    if (idBox) {
      idBox.hidden = !(nick || ava);
      if (nick || ava) {
        idBox.innerHTML = (ava ? avatarImg(ava) : '<span class="wxb-idmark" aria-hidden="true">' + SEAL + '</span>')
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
        btn.innerHTML = (ava ? avatarImg(ava) : SEAL) + dot(state.activated)
          + '<span>' + esc(nick || '狮宝网络') + '</span>';
        guardAvatar(btn);
      } else {
        btn.innerHTML = SEAL + dot(state.activated) + '<span>狮宝网络</span>';
      }
    }
  }

  function openBrand() {
    if (!brandCard) {
      brandCard = document.createElement('div');
      brandCard.id = 'wxBrandCard';
      brandCard.innerHTML = `<div class="wxb-box" role="dialog" aria-label="狮宝网络 公众号"><i class="tg-grain" aria-hidden="true"></i><div class="wxb-pocket">
        <div class="wxb-head"><span class="wxb-seal" aria-hidden="true">${SEAL}</span><span style="flex:1"><b>狮宝网络</b><small>微信认证服务号</small></span><button type="button" class="wxb-x" aria-label="关闭">×</button></div>
        <img class="wxb-qr" src="${QR_SQUARE}" alt="狮宝网络 公众号二维码">
        <ul>
          <li>公众号 <b>狮宝网络</b>（微信认证服务号）</li>
          <li>官网 <a href="${esc(state.website)}" target="_blank" rel="noopener">https://lionbao.com</a></li>
          <li>微信小程序 <b>${esc(state.miniprogram)}</b></li>
        </ul>
        <div class="wxb-id" hidden></div>
        <div class="wxb-state off"></div>
        <button type="button" class="wxb-act">立即扫码激活</button>
        <button type="button" class="wxb-act ghost" hidden>切换微信号（退出本地激活）</button>
      </div></div>`;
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
      btn.innerHTML = SEAL + dot(false) + '<span>狮宝网络</span>';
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
