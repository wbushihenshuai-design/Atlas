'use strict';
/* ---- Interactive WeChat QR Login & Auto-Takeover Center Card ----
   3-stage closed loop when local WeChat is logged out:
   1) 'ask':    Asks the owner whether to scan QR now (voice '好/现在扫' or click [现在扫码])
   2) 'qr':     Pops the live auto-refreshing host WeChat QR code in the center of HUD
   3) 'taking_over' -> 'done': Shows live loading/takeover progress, then auto-closes as
      Jarvis automatically resumes and finishes the owner's original WeChat command! */
(() => {
  const WQF = {
    el: null,
    stage: 'hidden',
    refreshTimer: 0,
    closeTimer: 0,
  };

  function ensureCard() {
    if (WQF.el) return WQF.el;
    const style = document.createElement('style');
    style.textContent = `
      #wxQrFlowCard {
        position: fixed;
        left: 50%;
        top: 44%;
        transform: translate(-50%, -50%);
        z-index: 62;
        width: min(410px, calc(100vw - 32px));
        max-height: calc(100dvh - 230px);
        padding: 22px 24px 20px;
        border-radius: 28px;
        background: linear-gradient(155deg, rgba(255,255,255,.14) 0%, rgba(255,255,255,.04) 38%, rgba(8,12,22,.82) 100%);
        backdrop-filter: blur(40px) saturate(190%);
        -webkit-backdrop-filter: blur(40px) saturate(190%);
        border: 1px solid rgba(255,255,255,.22);
        box-shadow:
          inset 0 1.5px 0 rgba(255,255,255,.38),
          0 32px 84px rgba(0,0,0,.78),
          0 0 42px -10px rgba(34,197,94,.22);
        color: #F5F5F7;
        font: 14px/1.55 -apple-system, BlinkMacSystemFont, 'PingFang SC', 'Noto Sans SC', sans-serif;
        text-align: center;
        display: flex;
        flex-direction: column;
        align-items: center;
        gap: 12px;
        animation: wqfIn .28s cubic-bezier(.2,.75,.2,1);
      }
      #wxQrFlowCard[hidden] { display: none; }
      @keyframes wqfIn {
        from { opacity: 0; transform: translate(-50%, -47%) scale(.96); }
        to   { opacity: 1; transform: translate(-50%, -50%) scale(1); }
      }
      .wqf-badge {
        display: inline-flex;
        align-items: center;
        gap: 7px;
        padding: 4px 12px;
        border-radius: 999px;
        font-size: 11.5px;
        font-weight: 500;
        background: rgba(251,191,36,.14);
        border: 1px solid rgba(251,191,36,.36);
        color: #FDE68A;
      }
      #wxQrFlowCard[data-stage="taking_over"] .wqf-badge,
      #wxQrFlowCard[data-stage="done"] .wqf-badge {
        background: rgba(34,197,94,.16);
        border-color: rgba(34,197,94,.42);
        color: #86EFAC;
      }
      .wqf-dot {
        width: 7px; height: 7px; border-radius: 50%;
        background: currentColor;
        box-shadow: 0 0 8px currentColor;
      }
      .wqf-title {
        margin: 0;
        font-size: 18px;
        font-weight: 600;
        letter-spacing: -.01em;
      }
      .wqf-desc {
        margin: 0;
        font-size: 13px;
        color: rgba(255,255,255,.74);
        max-width: 340px;
      }
      .wqf-pending {
        width: 100%;
        padding: 8px 12px;
        border-radius: 12px;
        background: rgba(255,255,255,.055);
        border: 1px solid rgba(255,255,255,.09);
        font-size: 12px;
        color: rgba(255,255,255,.84);
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
      }
      .wqf-qr-box {
        position: relative;
        padding: 10px;
        border-radius: 18px;
        background: #FFFFFF;
        box-shadow: 0 14px 36px rgba(0,0,0,.48);
      }
      .wqf-qr-box img {
        display: block;
        width: 210px;
        height: 285px;
        object-fit: contain;
        border-radius: 10px;
      }
      .wqf-btns {
        display: flex;
        align-items: center;
        justify-content: center;
        gap: 10px;
        width: 100%;
        margin-top: 4px;
      }
      .wqf-btn {
        min-height: 38px;
        padding: 0 20px;
        border-radius: 999px;
        border: 1px solid rgba(255,255,255,.16);
        background: rgba(255,255,255,.08);
        color: #F5F5F7;
        font: inherit;
        font-size: 13.5px;
        font-weight: 500;
        cursor: pointer;
        transition: transform .15s ease, background .18s ease;
      }
      .wqf-btn:hover { background: rgba(255,255,255,.15); }
      .wqf-btn.primary {
        background: #FFFFFF;
        color: #0A0A0C;
        border-color: #FFFFFF;
        font-weight: 600;
      }
      .wqf-btn.primary:hover { background: rgba(255,255,255,.90); }
    `;
    document.head.appendChild(style);

    const el = document.createElement('section');
    el.id = 'wxQrFlowCard';
    el.hidden = true;
    el.setAttribute('role', 'dialog');
    el.setAttribute('aria-label', '微信扫码登录与自动接管');
    document.body.appendChild(el);
    WQF.el = el;
    return el;
  }

  function clearTimers() {
    if (WQF.refreshTimer) { clearInterval(WQF.refreshTimer); WQF.refreshTimer = 0; }
    if (WQF.closeTimer) { clearTimeout(WQF.closeTimer); WQF.closeTimer = 0; }
  }

  function hideCard(notifyCancel) {
    clearTimers();
    WQF.stage = 'hidden';
    if (WQF.el) WQF.el.hidden = true;
    document.body.classList.remove('has-browser-phone');
    if (notifyCancel && window.liveSend) {
      liveSend({ type: 'wechat_qr_confirm', confirm: false });
    }
  }

  function renderStage(m) {
    const el = ensureCard();
    clearTimers();
    const stage = String(m.stage || 'ask');
    WQF.stage = stage;
    el.dataset.stage = stage;

    if (stage === 'cancel' || stage === 'hide') {
      hideCard(false);
      return;
    }

    el.hidden = false;
    document.body.classList.add('has-browser-phone');
    const pendingHtml = m.pending_desc
      ? `<div class="wqf-pending">待续办任务：${String(m.pending_desc).replace(/[<>&]/g, '')}</div>`
      : '';

    if (stage === 'ask') {
      el.innerHTML = `
        <span class="wqf-badge"><i class="wqf-dot"></i>微信掉线待重连</span>
        <h3 class="wqf-title">是否现在扫码登录微信？</h3>
        <p class="wqf-desc">服务器上的微信当前退回了登录页。点击「现在扫码」或直接说<strong>「现在扫」</strong>，二维码将弹出在正中央，扫完自动加载接管并继续执行！</p>
        ${pendingHtml}
        <div class="wqf-btns">
          <button type="button" class="wqf-btn" data-act="no">稍后</button>
          <button type="button" class="wqf-btn primary" data-act="yes">现在扫码</button>
        </div>
      `;
      el.querySelector('[data-act="yes"]').onclick = () => {
        if (window.hudUnlockAudio) window.hudUnlockAudio();
        if (window.liveSend) liveSend({ type: 'wechat_qr_confirm', confirm: true });
      };
      el.querySelector('[data-act="no"]').onclick = () => hideCard(true);
      return;
    }

    if (stage === 'qr') {
      const qrSrc = (m.qr_url || '/api/atlas/setup/wechat/qr.png') + (String(m.qr_url || '').includes('?') ? '&' : '?') + '_t=' + Date.now();
      el.innerHTML = `
        <span class="wqf-badge"><i class="wqf-dot"></i>实时监听扫码状态中</span>
        <h3 class="wqf-title">请用手机微信扫码登录</h3>
        <div class="wqf-qr-box"><img alt="微信扫码登录二维码" src="${qrSrc}"></div>
        <p class="wqf-desc">手机扫码并在手机上点「登录」后，Jarvis 会自动加载会话库、接管窗口并继续完成刚才的操作。</p>
        ${pendingHtml}
        <div class="wqf-btns">
          <button type="button" class="wqf-btn" data-act="refresh">刷新二维码</button>
          <button type="button" class="wqf-btn" data-act="no">取消</button>
        </div>
      `;
      const img = el.querySelector('img');
      const refreshImg = () => {
        if (el.hidden || WQF.stage !== 'qr') return;
        img.src = '/api/atlas/setup/wechat/qr.png?_t=' + Date.now();
      };
      WQF.refreshTimer = setInterval(refreshImg, 2400);
      el.querySelector('[data-act="refresh"]').onclick = refreshImg;
      el.querySelector('[data-act="no"]').onclick = () => hideCard(true);
      return;
    }

    if (stage === 'taking_over') {
      el.innerHTML = `
        <span class="wqf-badge"><i class="wqf-dot"></i>扫码成功 · 正在接管</span>
        <h3 class="wqf-title">正在加载微信并接管窗口…</h3>
        <p class="wqf-desc">${String(m.text || '正在同步微信数据库密钥与主窗口状态，马上继续执行刚才的任务…').replace(/[<>&]/g, '')}</p>
        ${pendingHtml}
      `;
      return;
    }

    if (stage === 'done') {
      el.innerHTML = `
        <span class="wqf-badge"><i class="wqf-dot"></i>已连接并接管</span>
        <h3 class="wqf-title">✓ 微信已就绪，正在继续执行</h3>
        <p class="wqf-desc">${String(m.text || '微信主窗口已成功接管！').replace(/[<>&]/g, '')}</p>
      `;
      WQF.closeTimer = setTimeout(() => hideCard(false), 1600);
    }
  }

  window.HUD_WECHAT_QR_FLOW = {
    msg(m) {
      if (!m || m.type !== 'hud_wechat_qr') return;
      renderStage(m);
    },
    isOpen: () => WQF.stage !== 'hidden',
    close: () => hideCard(true),
  };
})();
