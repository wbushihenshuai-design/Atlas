'use strict';
/* <<browser-phone */
/* ---- Frameless floating browser pane (ultra-rounded glass card) ----
   Whenever Jarvis drives `browser_control`, the real webpage streams into this
   borderless rounded glass pane on the right of the HUD: live frames edge-to-edge,
   tap-to-click with a touch ripple, wheel-to-scroll, one frosted overlay toolbar
   (back/reload/URL/mode/new-tab/minimize/close) doubling as the drag handle —
   all gestures round-trip through `browser_interact` (WS or SSE). */
const BP = {
  el: null, pill: null, open: false, minimized: false,
  mode: 'mobile', viewport: { width: 402, height: 874 },
  url: '', title: '', loading: false, hasFrame: false,
  drag: null, lastWheel: 0, rippleTimer: 0,
};
const BP_VIEWPORTS = { mobile: { width: 402, height: 874 }, desktop: { width: 1280, height: 800 } };

const BP_ICONS = {
  back: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 5l-7 7 7 7"/></svg>',
  reload: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 12a8 8 0 1 1-2.34-5.66"/><path d="M20 4v4h-4"/></svg>',
  phone: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><rect x="7" y="3" width="10" height="18" rx="2.6"/><path d="M10.6 18.4h2.8"/></svg>',
  desktop: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><rect x="3" y="4.5" width="18" height="12.5" rx="2"/><path d="M9.5 20.5h5M12 17v3.5"/></svg>',
  newtab: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M9 5H5.8A1.8 1.8 0 0 0 4 6.8v11.4A1.8 1.8 0 0 0 5.8 20h11.4a1.8 1.8 0 0 0 1.8-1.8V15"/><path d="M14 4h6v6"/><path d="M20 4L11.5 12.5"/></svg>',
  min: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M6 12h12"/></svg>',
  close: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/></svg>',
  globe: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"><circle cx="12" cy="12" r="8.6"/><path d="M3.4 12h17.2M12 3.4c2.5 2.3 3.8 5.3 3.8 8.6s-1.3 6.3-3.8 8.6c-2.5-2.3-3.8-5.3-3.8-8.6s1.3-6.3 3.8-8.6z"/></svg>',
};

function bpDomain(url) {
  try { return new URL(url).hostname.replace(/^www\./, '') || url; } catch (_) { return url || ''; }
}
/* body hooks let the bottom dock reserve room so the pane never covers caption / input */
function bpSyncBody() {
  const on = BP.open && !BP.minimized;
  document.body.classList.toggle('has-browser-phone', on);
  document.body.classList.toggle('has-browser-desktop', on && BP.mode === 'desktop');
}

function bpBuild() {
  if (BP.el) return;
  const el = document.createElement('div');
  el.id = 'browserPhone'; el.className = 'bp'; el.hidden = true;
  el.setAttribute('role', 'dialog'); el.setAttribute('aria-label', '实时浏览器窗口');
  el.innerHTML =
    '<div class="bp-view">' +
      '<img class="bp-shot" alt="实时网页画面" draggable="false" hidden>' +
      '<div class="bp-empty">' + BP_ICONS.globe + '<b>浏览器待命</b><span>让贾维斯打开一个网页，或在上方输入网址回车</span></div>' +
      '<div class="bp-load" aria-hidden="true"><i class="bp-shimmer"></i><i class="bp-prog"></i></div>' +
      '<i class="bp-ripple" aria-hidden="true"></i>' +
    '</div>' +
    '<div class="bp-bar" title="按住拖动，把浏览器窗口放到屏幕任意位置">' +
      '<button class="bp-ic" type="button" data-act="back" aria-label="后退" title="后退">' + BP_ICONS.back + '</button>' +
      '<button class="bp-ic" type="button" data-act="reload" aria-label="刷新" title="刷新">' + BP_ICONS.reload + '</button>' +
      '<input class="bp-url" type="text" spellcheck="false" autocomplete="off" placeholder="输入网址，回车打开" aria-label="网址">' +
      '<button class="bp-ic bp-mode" type="button" data-act="mode" aria-label="切换手机/桌面视口" title="手机 / 桌面视口">' + BP_ICONS.desktop + '</button>' +
      '<button class="bp-ic" type="button" data-act="newtab" aria-label="在新标签页打开" title="在新标签页打开">' + BP_ICONS.newtab + '</button>' +
      '<button class="bp-ic" type="button" data-act="min" aria-label="收起为悬浮胶囊" title="收起">' + BP_ICONS.min + '</button>' +
      '<button class="bp-ic bp-x" type="button" data-act="close" aria-label="关闭浏览器窗口" title="关闭">' + BP_ICONS.close + '</button>' +
    '</div>';
  document.body.appendChild(el);
  BP.el = el;

  const pill = document.createElement('div');
  pill.id = 'browserPhonePill'; pill.className = 'bp-pill'; pill.hidden = true;
  pill.innerHTML =
    '<i class="bp-live" aria-hidden="true"></i>' +
    '<span class="bp-pill-txt"><b class="bp-pill-dom"></b><small class="bp-pill-title"></small></span>' +
    '<button class="bp-pill-expand" type="button">展开</button>' +
    '<button class="bp-pill-x" type="button" aria-label="关闭浏览器窗口" title="关闭">' + BP_ICONS.close + '</button>';
  document.body.appendChild(pill);
  BP.pill = pill;

  /* --- bar controls --- */
  el.querySelector('.bp-bar').addEventListener('click', e => {
    const b = e.target.closest('.bp-ic');
    if (!b) return;
    e.stopPropagation();
    const act = b.dataset.act;
    if (act === 'back') window.liveSend && liveSend({ type: 'browser_interact', action: 'back' });
    else if (act === 'reload') window.liveSend && liveSend({ type: 'browser_interact', action: 'reload' });
    else if (act === 'mode') {
      const next = BP.mode === 'mobile' ? 'desktop' : 'mobile';
      bpSetMode(next);
      window.liveSend && liveSend({ type: 'browser_interact', action: 'set_mode', mode: next });
    }
    else if (act === 'newtab') { if (BP.url) window.open(BP.url, '_blank', 'noopener'); }
    else if (act === 'min') bpMinimize();
    else if (act === 'close') bpClose(true);
  });

  /* --- URL bar: Enter opens (auto https://), Escape just blurs --- */
  const urlIn = el.querySelector('.bp-url');
  urlIn.addEventListener('focus', () => urlIn.select());
  urlIn.addEventListener('keydown', e => {
    e.stopPropagation();
    if (e.key === 'Enter') {
      let u = urlIn.value.trim();
      if (!u) return;
      if (!/^[a-z][a-z0-9+.-]*:/i.test(u)) u = 'https://' + u;
      window.liveSend && liveSend({ type: 'browser_interact', action: 'open', url: u });
      urlIn.blur();
    } else if (e.key === 'Escape') { urlIn.blur(); }
  });

  /* --- drag the phone by its Safari bar --- */
  const bar = el.querySelector('.bp-bar');
  bar.addEventListener('pointerdown', e => {
    if (e.button !== 0 || e.target.closest('.bp-ic') || e.target.closest('.bp-url')) return;
    const r = el.getBoundingClientRect();
    BP.drag = { dx: e.clientX - r.left, dy: e.clientY - r.top };
    el.style.right = 'auto'; el.style.transform = 'none';
    el.style.left = r.left + 'px'; el.style.top = r.top + 'px';
    bar.setPointerCapture(e.pointerId);
    e.preventDefault();
  });
  bar.addEventListener('pointermove', e => {
    if (!BP.drag) return;
    const r = el.getBoundingClientRect();
    const x = Math.min(Math.max(4, e.clientX - BP.drag.dx), Math.max(4, innerWidth - r.width - 4));
    const y = Math.min(Math.max(4, e.clientY - BP.drag.dy), Math.max(4, innerHeight - r.height - 4));
    el.style.left = x + 'px'; el.style.top = y + 'px';
  });
  const dragEnd = () => { BP.drag = null; };
  bar.addEventListener('pointerup', dragEnd);
  bar.addEventListener('pointercancel', dragEnd);

  /* --- live Chrome Mobile viewport: tap, swipe-to-scroll, coalesced wheel, and direct keyboard input --- */
  const view = el.querySelector('.bp-view');
  view.tabIndex = 0;
  let swipe = null, wheelAcc = 0, wheelTimer = 0;

  view.addEventListener('pointerdown', e => {
    if (e.button !== 0 || !BP.hasFrame) return;
    view.focus({ preventScroll: true });
    swipe = { startX: e.clientX, startY: e.clientY, moved: false, id: e.pointerId };
    view.setPointerCapture(e.pointerId);
  });
  view.addEventListener('pointermove', e => {
    if (!swipe || e.pointerId !== swipe.id) return;
    if (Math.hypot(e.clientX - swipe.startX, e.clientY - swipe.startY) > 10) swipe.moved = true;
  });
  view.addEventListener('pointerup', e => {
    if (!swipe || e.pointerId !== swipe.id) return;
    const dy = swipe.startY - e.clientY;
    const wasSwipe = swipe.moved && Math.abs(dy) > 18;
    swipe = null;
    if (!BP.hasFrame) return;
    if (wasSwipe) {
      const scaleY = BP.viewport.height / Math.max(1, view.clientHeight);
      window.liveSend && liveSend({ type: 'browser_interact', action: 'scroll', delta_y: Math.round(dy * scaleY * 1.15) });
      return;
    }
    const r = view.getBoundingClientRect();
    const vw = BP.viewport.width, vh = BP.viewport.height;
    const x = ((e.clientX - r.left) / Math.max(1, r.width)) * vw;
    const y = ((e.clientY - r.top) / Math.max(1, r.height)) * vh;
    if (x < 0 || y < 0 || x > vw || y > vh) return;
    const rip = el.querySelector('.bp-ripple');
    rip.style.left = (e.clientX - r.left) + 'px';
    rip.style.top = (e.clientY - r.top) + 'px';
    rip.classList.remove('on'); void rip.offsetWidth; rip.classList.add('on');
    clearTimeout(BP.rippleTimer);
    BP.rippleTimer = setTimeout(() => rip.classList.remove('on'), 520);
    window.liveSend && liveSend({ type: 'browser_interact', action: 'click_xy', x: Math.round(x * 10) / 10, y: Math.round(y * 10) / 10 });
  });
  view.addEventListener('pointercancel', () => { swipe = null; });

  view.addEventListener('wheel', e => {
    e.preventDefault();
    if (!BP.hasFrame) return;
    wheelAcc += e.deltaY;
    if (wheelTimer) return;
    wheelTimer = setTimeout(() => {
      const dy = Math.max(-900, Math.min(900, Math.round(wheelAcc)));
      wheelAcc = 0;
      wheelTimer = 0;
      if (Math.abs(dy) >= 8) {
        window.liveSend && liveSend({ type: 'browser_interact', action: 'scroll', delta_y: dy });
      }
    }, 110);
  }, { passive: false });

  view.addEventListener('keydown', e => {
    if (!BP.hasFrame || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === 'Escape') return;
    e.stopPropagation();
    if (e.key.length === 1) {
      e.preventDefault();
      window.liveSend && liveSend({ type: 'browser_interact', action: 'type_text', text: e.key });
    } else if (['Enter', 'Backspace', 'Tab', 'ArrowDown', 'ArrowUp'].includes(e.key)) {
      e.preventDefault();
      window.liveSend && liveSend({ type: 'browser_interact', action: 'key_press', key: e.key });
    }
  });

  /* --- pill controls --- */
  pill.querySelector('.bp-pill-expand').addEventListener('click', bpExpand);
  pill.querySelector('.bp-pill-x').addEventListener('click', () => bpClose(true));

  /* --- Escape closes the pane cleanly (URL-bar Escape only blurs) --- */
  addEventListener('keydown', e => {
    if (e.key !== 'Escape' || !BP.open) return;
    if (document.activeElement === urlIn) return;
    bpClose(true);
  }, true);
}

function bpSetMode(mode) {
  BP.mode = mode === 'desktop' ? 'desktop' : 'mobile';
  BP.viewport = BP_VIEWPORTS[BP.mode];
  if (!BP.el) return;
  BP.el.classList.toggle('bp-desktop', BP.mode === 'desktop');
  const mb = BP.el.querySelector('.bp-mode');
  if (mb) {
    mb.innerHTML = BP.mode === 'mobile' ? BP_ICONS.desktop : BP_ICONS.phone;
    mb.title = BP.mode === 'mobile' ? '展开为桌面视口 1280×800' : '切回 Chrome 手机模式 402×874';
    mb.setAttribute('aria-pressed', String(BP.mode === 'desktop'));
  }
  bpSyncBody();
}

function bpPaintUrl() {
  if (!BP.el) return;
  const urlIn = BP.el.querySelector('.bp-url');
  if (urlIn && document.activeElement !== urlIn) urlIn.value = BP.url || '';
  const dom = BP.pill.querySelector('.bp-pill-dom');
  const tit = BP.pill.querySelector('.bp-pill-title');
  if (dom) dom.textContent = bpDomain(BP.url) || '实时浏览器';
  if (tit) tit.textContent = BP.title || BP.url || '';
}

function bpSetLoading(on) {
  BP.loading = !!on;
  if (!BP.el) return;
  BP.el.querySelector('.bp-load').classList.toggle('on', BP.loading);
  BP.el.querySelector('.bp-view').classList.toggle('loading', BP.loading);
}

function bpShow() {
  bpBuild();
  BP.open = true; BP.minimized = false;
  BP.el.hidden = false; BP.pill.hidden = true;
  bpSyncBody();
}
function bpHide() {
  BP.open = false; BP.minimized = false;
  if (BP.el) BP.el.hidden = true;
  if (BP.pill) BP.pill.hidden = true;
  bpSyncBody();
}
function bpMinimize() {
  if (!BP.open) return;
  BP.minimized = true;
  BP.el.hidden = true;
  BP.pill.hidden = false;
  bpPaintUrl();
  bpSyncBody();
}
function bpExpand() {
  if (!BP.open) { bpShow(); return; }
  BP.minimized = false;
  BP.pill.hidden = true;
  BP.el.hidden = false;
  bpSyncBody();
}
function bpClose(send) {
  if (send && window.liveSend) liveSend({ type: 'browser_interact', action: 'close' });
  bpHide();
  BP.hasFrame = false; BP.url = ''; BP.title = '';
  bpSetLoading(false);
  if (BP.el) {
    const img = BP.el.querySelector('.bp-shot');
    img.hidden = true; img.removeAttribute('src');
    BP.el.querySelector('.bp-empty').hidden = false;
    const urlIn = BP.el.querySelector('.bp-url');
    if (urlIn) urlIn.value = '';
    BP.el.style.left = ''; BP.el.style.top = ''; BP.el.style.right = ''; BP.el.style.transform = '';
  }
}

function bpFrame(m) {
  bpBuild();
  BP.url = String(m.url || ''); BP.title = String(m.title || '');
  if (m.viewport && m.viewport.width) BP.viewport = { width: m.viewport.width, height: m.viewport.height };
  bpSetMode(m.mode || BP.mode);
  const img = BP.el.querySelector('.bp-shot');
  if (m.image_url) {
    img.src = m.image_url; img.hidden = false;
    BP.el.querySelector('.bp-empty').hidden = true;
    BP.hasFrame = true;
  }
  bpSetLoading(false);
  bpPaintUrl();
  if (!BP.open) bpShow();
}
function bpLoading(m) {
  bpBuild();
  if (m.url) BP.url = String(m.url);
  bpSetMode(m.mode || BP.mode);
  bpSetLoading(true);
  bpPaintUrl();
  if (!BP.open) bpShow();
  if (BP.minimized) bpExpand();
}

window.HUD_BROWSER_PHONE = {
  msg(m) {
    if (!m || m.type !== 'hud_browser') return;
    if (m.action === 'frame') bpFrame(m);
    else if (m.action === 'loading') bpLoading(m);
    else if (m.action === 'close') bpClose(false);
  },
  open() { bpBuild(); if (!BP.open) bpShow(); else if (BP.minimized) bpExpand(); },
  close() { bpClose(true); },
  minimize: bpMinimize,
  expand: bpExpand,
  isOpen() { return BP.open; },
};