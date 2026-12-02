/* 3D 拆解 library. Header button (and menu entry) opens a wall of every stored teardown; a click
   projects it straight away (no voice round trip). The list comes from the voice service ({type:'holo_list'}). */
(() => {
  const css = document.createElement('style');
  css.textContent = `
#holoLibBtn{width:auto;padding:0 13px;border-radius:999px;gap:6px;display:inline-flex;align-items:center;white-space:nowrap;flex-shrink:0;font:500 12px/1 var(--f-cn,system-ui,sans-serif);letter-spacing:.02em;color:var(--ink);border:1px solid rgba(255,255,255,.08)}
#holoLibBtn svg{width:15px;height:15px;color:rgb(var(--sk-pri,216,224,116))}
#holoLibBtn:hover{color:var(--ink);border-color:rgba(255,255,255,.18);background:rgba(255,255,255,.10)}
#holoLib{position:fixed;inset:0;z-index:9000;display:grid;place-items:center;background:rgba(6,6,8,.62);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);opacity:0;transition:opacity .35s}
#holoLib.on{opacity:1}
#holoLib[hidden]{display:none}
#holoLib .hl-box{width:min(1160px,92vw);height:min(750px,86vh);display:flex;flex-direction:column;border-radius:28px;border:0;background:linear-gradient(150deg,rgba(255,255,255,.075) 0%,rgba(255,255,255,.028) 42%,rgba(18,18,22,.88) 100%);backdrop-filter:blur(36px) saturate(165%);-webkit-backdrop-filter:blur(36px) saturate(165%);box-shadow:0 30px 70px rgba(0,0,0,.55);position:relative;overflow:hidden}
#holoLib .hl-box::before{content:"";position:absolute;inset:0;border-radius:inherit;padding:1px;background:linear-gradient(135deg,rgba(255,255,255,.42) 0%,rgba(255,255,255,.14) 26%,rgba(255,255,255,.04) 56%,rgba(255,255,255,.10) 100%);-webkit-mask:linear-gradient(#fff 0 0) content-box,linear-gradient(#fff 0 0);-webkit-mask-composite:xor;mask-composite:exclude;pointer-events:none;z-index:3}
#holoLib .hl-box::after{content:"";position:absolute;inset:0;border-radius:inherit;background:radial-gradient(320px 150px at 90% -6%,rgba(232,196,138,.12) 0%,rgba(216,224,116,.05) 46%,transparent 74%);pointer-events:none;z-index:0}
#holoLib .hl-head{display:flex;align-items:center;gap:14px;padding:18px 24px 14px;border-bottom:1px solid rgba(255,255,255,.08);position:relative;z-index:2}
#holoLib h2{margin:0;font:400 18px/1.1 var(--f-cn,sans-serif);letter-spacing:.02em;color:var(--ink)}
#holoLib h2 small{display:block;margin-top:5px;font:500 9.5px/1 var(--f-latin,sans-serif);letter-spacing:.18em;color:var(--ink-3)}
#holoLib .hl-grow{flex:1}
#holoLib .hl-chips{display:flex;gap:2px;padding:3px;border-radius:999px;background:rgba(0,0,0,.34);border:1px solid rgba(255,255,255,.07)}
#holoLib .hl-chips button{background:none;border:0;border-radius:999px;color:rgba(255,255,255,.56);font:500 11.5px/1 var(--f-cn,sans-serif);padding:7px 13px;cursor:pointer;white-space:nowrap;transition:all .18s}
#holoLib .hl-x{background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.10);border-radius:999px;color:var(--ink-2);font:500 11.5px/1 var(--f-cn,sans-serif);padding:8px 14px;cursor:pointer;white-space:nowrap;transition:all .18s}
#holoLib .hl-chips button:hover{background:rgba(255,255,255,.07);color:var(--ink)}
#holoLib .hl-x:hover{background:rgba(255,255,255,.12);color:var(--ink)}
#holoLib .hl-chips button[aria-pressed="true"]{color:#0B0B0D;background:#FFFFFF;font-weight:500}
#holoLib input{background:rgba(255,255,255,.035);border:1px solid rgba(255,255,255,.12);border-radius:999px;color:var(--ink);font:12px/1 var(--f-cn,sans-serif);padding:8px 14px;width:196px;outline:none;transition:border-color .2s,box-shadow .2s}
#holoLib input:focus{border-color:rgba(255,255,255,.45);box-shadow:0 0 0 3px rgba(255,255,255,.08)}
#holoLib .hl-grid{flex:1;overflow:auto;padding:18px 24px 24px;display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:16px;align-content:start;grid-auto-rows:max-content;min-height:0;position:relative;z-index:2}
#holoLib .hl-card{position:relative;display:flex;flex-direction:column;text-align:left;cursor:pointer;border-radius:22px;background:rgba(255,255,255,.045);border:1px solid rgba(255,255,255,.08);color:var(--ink-2);padding:0;overflow:hidden;transition:border-color .2s,transform .2s,box-shadow .2s,background .2s;animation:hlIn .5s both}
#holoLib .hl-card:hover{border-color:rgba(255,255,255,.20);background:rgba(255,255,255,.08);transform:translateY(-2px);box-shadow:0 16px 32px rgba(0,0,0,.32)}
#holoLib .hl-card svg{flex:none;display:block;width:100%;height:164px;color:rgb(var(--sk-pri,216,224,116));background:radial-gradient(circle at 50% 55%,rgba(var(--sk-pri,216,224,116),.10),transparent 65%);transition:transform .6s}
#holoLib .hl-card:hover svg{transform:scale(1.05)}
#holoLib .hl-card path{filter:drop-shadow(0 0 2px rgba(var(--sk-pri,216,224,116),.45))}
#holoLib .hl-card::after{display:none}
#holoLib .hl-meta{flex:none;display:block;padding:12px 14px 14px;border-top:1px solid rgba(255,255,255,.08)}
#holoLib .hl-meta b{display:block;color:var(--ink);font-size:14px;font-weight:500;margin-bottom:5px}
#holoLib .hl-meta em{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-style:normal;font:11px/1.2 var(--f-cn,sans-serif);color:var(--ink-2)}
#holoLib .hl-meta em i{font-style:normal;color:rgb(var(--sk-pri,216,224,116));margin-right:8px}
#holoLib .hl-meta p{display:-webkit-box;margin:6px 0 0;font-size:11.5px;line-height:1.5;color:var(--ink-3);-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
#holoLib .hl-tag{position:absolute;top:10px;right:10px;font:500 10px/1 var(--f-cn,sans-serif);padding:4px 9px;border-radius:999px;border:1px solid rgba(255,255,255,.10);color:var(--ink);background:rgba(14,14,17,.58);backdrop-filter:blur(8px)}
#holoLib .hl-lock{position:absolute;top:10px;left:10px;display:inline-flex;align-items:center;gap:5px;font:500 10px/1 var(--f-cn,sans-serif);padding:4px 9px;border-radius:999px;border:1px solid rgba(216,134,68,.35);color:#ffd9a8;background:rgba(20,16,12,.62);backdrop-filter:blur(8px)}
#holoLib .hl-lock svg{width:11px;height:11px;flex:none}
#holoLib .hl-card.busy{opacity:.65;pointer-events:none}
#holoLib .hl-card .hl-busy{position:absolute;inset:0;display:grid;place-items:center;background:rgba(10,10,13,.55);font:500 12px/1 var(--f-cn,sans-serif);color:#ffd9a8;letter-spacing:.05em}
#holoLib .hl-empty{grid-column:1/-1;text-align:center;padding:80px 0;color:var(--ink-2);font:13px/1.8 var(--f-cn,sans-serif)}
#holoLib .hl-foot{padding:10px 24px;font:11px/1 var(--f-cn,sans-serif);color:var(--ink-3);border-top:1px solid rgba(255,255,255,.08);display:flex;gap:18px;align-items:center;position:relative;z-index:2}
#holoLib .hl-foot svg{width:12px;height:12px;vertical-align:-2px;margin-right:4px}
@keyframes hlIn{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
@keyframes hlScan{from{background-position:0 100%}to{background-position:0 -100%}}`;
  document.head.appendChild(css);
  const icon = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"><path d="M12 3l7 4v4"/><path d="M12 3L5 7v4"/><path d="M5 13v4l7 4 7-4v-4"/><path d="M12 13v8"/><path d="M5 7l7 4 7-4"/><path d="M14.5 9.5l3-1.7"/></svg>';
  const btn = Object.assign(document.createElement('button'), { className: 'icon-btn', type: 'button', id: 'holoLibBtn', title: '3D 拆解库' });
  btn.setAttribute('aria-label', '3D 拆解库');
  btn.innerHTML = icon + '<span>3D 拆解</span>';
  const wrap = document.querySelector('.icons .menu-wrap');
  if (wrap) wrap.parentNode.insertBefore(btn, wrap);
  const mb = Object.assign(document.createElement('button'), { type: 'button', textContent: '3D 拆解库' });
  const pop = document.getElementById('menuPop'); if (pop) pop.appendChild(mb);
  const box = document.createElement('div');
  box.id = 'holoLib'; box.hidden = true;
  box.innerHTML = `<div class="hl-box" role="dialog" aria-label="3D 拆解库"><i class="tg-grain" aria-hidden="true"></i>
    <div class="hl-head"><h2>3D 拆解库<small>HOLOGRAPHIC TEARDOWN ARCHIVE</small></h2><span class="hl-grow"></span>
      <div class="hl-chips"><button type="button" data-f="" aria-pressed="true">全部</button><button type="button" data-f="内置">内置</button><button type="button" data-f="云端">云端</button><button type="button" data-f="Anatomy">Anatomy</button><button type="button" data-f="SimReady">SimReady</button></div>
      <input type="search" placeholder="搜索 发动机 / 机械臂 …" aria-label="搜索拆解资产">
      <button type="button" class="hl-x" aria-label="关闭">关闭 ESC</button></div>
    <div class="hl-grid"></div>
    <div class="hl-foot"><span class="hl-count">--</span><span>点卡片直接投影 · <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><rect x="5" y="10.5" width="14" height="9.5" rx="2.4"/><path d="M8 10.5V8a4 4 0 0 1 8 0v2.5"/></svg>云端模型关注「狮宝网络」激活后免费解锁 · 也可以说「拆解 ×××」</span></div></div>`;
  document.body.appendChild(box);
  const grid = box.querySelector('.hl-grid'), q = box.querySelector('input');
  let items = null, filt = '';
  const esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const LOCK_PH = 'M28 58a13 13 0 0 1 3-25 17 17 0 0 1 33-4 11 11 0 0 1 5 21l-1 8H29z M42 58v-7a8 8 0 0 1 16 0v7 M39 58h22v16H39z M50 63v6';
  const lockIcon = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><rect x="5" y="10.5" width="14" height="9.5" rx="2.4"/><path d="M8 10.5V8a4 4 0 0 1 8 0v2.5"/></svg>';
  function draw() {
    if (!items) { grid.innerHTML = '<div class="hl-empty">正在读取全息资产 …</div>'; return; }
    const w = q.value.trim().toLowerCase();
    const L = items.filter(i => (!filt || i.src === filt) && (!w || (i.title + ' ' + i.file + ' ' + (i.names || []).join(' ') + ' ' + i.desc).toLowerCase().includes(w)));
    box.querySelector('.hl-count').textContent = `${L.length} / ${items.length} 件资产`;
    grid.innerHTML = L.length ? L.map((i, k) => `<div class="hl-card${i.locked ? ' locked' : ''}" role="button" tabindex="0" data-file="${esc(i.file)}" data-locked="${i.locked ? 1 : ''}" style="animation-delay:${Math.min(k, 16) * 40}ms">
      <svg viewBox="-6 -6 112 112" aria-hidden="true"><path d="${esc(i.thumb || LOCK_PH)}" stroke="currentColor" stroke-width=".75" opacity="${i.thumb ? '.85' : '.4'}" stroke-linecap="round" fill="none"/></svg>
      ${i.locked ? `<span class="hl-lock">${lockIcon}待解锁</span>` : ''}
      <span class="hl-tag">${esc(i.src)}</span>
      <span class="hl-meta"><b>${esc(i.title)}</b><em><i>${i.parts} 个部件</i>${esc((i.names || []).slice(0, 3).join(' · '))}</em>${i.desc ? `<p>${esc(i.desc)}</p>` : ''}</span></div>`).join('')
      : '<div class="hl-empty">没有找到。新的拆解资产放进 ~/.jarvis/holo 就会出现在这里。</div>';
  }
  function open() {
    box.hidden = false; requestAnimationFrame(() => box.classList.add('on'));
    if (pop) pop.hidden = true;
    draw();
    const asked = Date.now(); window.holoLibAsked = asked;
    setTimeout(() => { if (!items && window.holoLibAsked === asked && !box.hidden) grid.innerHTML = '<div class="hl-empty">语音服务没有回应，稍后再打开。</div>'; }, 5000);
    if (!liveSend({ type: 'holo_list' })) {
      /* WebSocket 未连接（例如刚被 4403 门禁拦截）：直接走目录 API 兜底 */
      fetch('/api/atlas/holo/catalog').then(r => r.json()).then(d => {
        if (d && d.ok && Array.isArray(d.models)) {
          items = d.models.map(m => ({ file: m.model_id, title: m.title, parts: m.parts, names: m.names || [], desc: m.desc, src: m.bundled ? '内置' : '云端', thumb: '', locked: !!m.locked }));
          if (!box.hidden) draw();
        }
      }).catch(() => {});
      if (!items) { items = []; draw(); grid.innerHTML = '<div class="hl-empty">还没连上贾维斯的语音服务，正在读取资产目录…</div>'; }
    }
  }
  async function unlockModel(card) {
    const id = card.dataset.file;
    const item = (items || []).find(i => i.file === id) || {};
    card.classList.add('busy');
    const busy = document.createElement('span'); busy.className = 'hl-busy'; busy.textContent = '云端解锁中…';
    card.appendChild(busy);
    try {
      const r = await fetch('/api/atlas/holo/unlock', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ model_id: id }) });
      const d = await r.json().catch(() => ({}));
      if (!r.ok || !d.ok) {
        if (d.code === 'WECHAT_ACTIVATION_REQUIRED' && window.hudWechatGate) window.hudWechatGate.lock();
        else if (window.hudToast) window.hudToast('解锁失败：' + (d.message || ('HTTP ' + r.status)));
        return;
      }
      item.locked = false;
      card.dataset.locked = '';
      const badge = card.querySelector('.hl-lock'); if (badge) badge.remove();
      if (window.hudToast) window.hudToast('已解锁「' + (item.title || id) + '」，正在投影…');
      if (liveSend({ type: 'holo_show', file: id })) close();
      else { draw(); if (window.hudToast) window.hudToast('已解锁并缓存到本机，连上语音服务后即可投影'); }
    } catch (_) {
      if (window.hudToast) window.hudToast('解锁请求失败，请稍后重试');
    } finally {
      card.classList.remove('busy'); busy.remove();
    }
  }
  function close() { box.classList.remove('on'); setTimeout(() => { box.hidden = true; }, 300); }
  window.holoLibOpen = open; window.holoLibClose = close;
  window.holoLibData = m => { items = m.items || []; if (!box.hidden) draw(); };
  window.holoLibLocked = m => {
    if (window.hudToast) window.hudToast('「' + (m.title || m.file || '该模型') + '」是云端高精度模型，扫码关注「狮宝网络」激活后可免费解锁');
    open();
  };
  btn.addEventListener('click', e => { e.stopPropagation(); open(); });
  mb.addEventListener('click', e => { e.stopPropagation(); open(); });
  box.addEventListener('click', e => {
    if (e.target === box || e.target.closest('.hl-x')) return close();
    const c = e.target.closest('.hl-chips button');
    if (c) { filt = c.dataset.f; box.querySelectorAll('.hl-chips button').forEach(b => b.setAttribute('aria-pressed', String(b === c))); return draw(); }
    const card = e.target.closest('.hl-card');
    if (card) {
      if (card.dataset.locked) { unlockModel(card); return; }
      liveSend({ type: 'holo_show', file: card.dataset.file }); close();
    }
  });
  q.addEventListener('input', draw);
  grid.addEventListener('keydown', e => { const card = e.target.closest('.hl-card'); if (card && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); card.click(); } });
  addEventListener('keydown', e => { if (e.key === 'Escape' && !box.hidden) { e.stopPropagation(); close(); } }, true);
})();
