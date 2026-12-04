'use strict';
/* 「长期记忆与多 Agent 记忆接入中心」
   - 自动展示本机检测到的其它 Agent 记忆源（OpenViking / DSH / Claude Code / Codex / HomeHub 等），
     首次发现未决记忆源时以轻量磨砂提示卡征询主人是否允许接入（绝不未经同意静默读取）；
   - 若本机无其它 Agent 或主人选择不接入，自动展示内置开源轻量混合记忆引擎状态
     （SQLite FTS5 + sqlite-vec RRF + 本地 Markdown 记忆库）。 */
(() => {
  const css = `
#memHubToast{position:fixed;right:20px;bottom:88px;z-index:1850;width:min(390px,calc(100vw - 28px));background:linear-gradient(150deg,rgba(255,255,255,.075) 0%,rgba(255,255,255,.028) 42%,rgba(18,18,22,.90) 100%);backdrop-filter:blur(28px) saturate(165%);-webkit-backdrop-filter:blur(28px) saturate(165%);border:0;border-radius:22px;padding:16px 18px;box-shadow:0 20px 48px rgba(0,0,0,.5);color:var(--ink);font-family:var(--f-cn)}
#memHubToast::before{content:"";position:absolute;inset:0;border-radius:inherit;padding:1px;background:linear-gradient(135deg,rgba(255,255,255,.42) 0%,rgba(255,255,255,.14) 26%,rgba(255,255,255,.04) 56%,rgba(255,255,255,.10) 100%);-webkit-mask:linear-gradient(#fff 0 0) content-box,linear-gradient(#fff 0 0);-webkit-mask-composite:xor;mask-composite:exclude;pointer-events:none}
#memHubToast[hidden],#memHubPanel[hidden]{display:none}
body.brain-open #memHubToast{right:auto;left:12px;width:min(360px,calc(100vw - 24px))}
#memHubToast h3{margin:0 0 6px;font-size:14.5px;font-weight:500;display:flex;align-items:center;gap:8px}
#memHubToast h3 i{width:6px;height:6px;border-radius:50%;background:#D8E074;box-shadow:0 0 10px rgba(216,224,116,.7)}
#memHubToast p{margin:0 0 10px;font-size:12.5px;line-height:1.55;color:var(--ink-2)}
#memHubToast .tags{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px}
#memHubToast .tags span{font-size:11.5px;padding:3px 9px;border-radius:999px;background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.08);color:var(--ink)}
#memHubToast .acts,#memHubPanel .acts{display:flex;justify-content:flex-end;gap:8px;flex-wrap:wrap}
#memHubToast button,#memHubPanel button{border-radius:999px;padding:6px 14px;font:inherit;font-size:12px;cursor:pointer;border:1px solid rgba(255,255,255,.10);background:rgba(255,255,255,.06);color:var(--ink)}
#memHubToast .go,#memHubPanel .go{border-color:transparent;background:#FFFFFF;color:#0A0A0C;font-weight:500;box-shadow:0 2px 12px rgba(255,255,255,.16)}
#memHubPanel{position:fixed;inset:0;z-index:2005;display:flex;align-items:center;justify-content:center;background:rgba(6,6,8,.62);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px)}
#memHubPanel .box{position:relative;width:min(600px,calc(100vw - 32px));max-height:calc(100vh - 48px);overflow:auto;background:linear-gradient(150deg,rgba(255,255,255,.075) 0%,rgba(255,255,255,.028) 42%,rgba(18,18,22,.92) 100%);backdrop-filter:blur(36px) saturate(165%);border:0;border-radius:26px;padding:22px 24px;box-shadow:0 28px 64px rgba(0,0,0,.55);color:var(--ink);font-family:var(--f-cn)}
#memHubPanel .box::before{content:"";position:absolute;inset:0;border-radius:inherit;padding:1px;background:linear-gradient(135deg,rgba(255,255,255,.42) 0%,rgba(255,255,255,.14) 26%,rgba(255,255,255,.04) 56%,rgba(255,255,255,.10) 100%);-webkit-mask:linear-gradient(#fff 0 0) content-box,linear-gradient(#fff 0 0);-webkit-mask-composite:xor;mask-composite:exclude;pointer-events:none}
#memHubPanel h2{margin:0 0 6px;font-weight:400;font-size:18px}
#memHubPanel h2 small{font-family:var(--f-latin);font-size:10px;letter-spacing:.18em;color:rgba(255,255,255,.44);margin-left:10px}
#memHubPanel .engine-card{background:rgba(255,255,255,.035);border:1px solid rgba(255,255,255,.07);border-radius:14px;padding:12px 14px;margin:12px 0 16px;font-size:12.5px;line-height:1.65;color:var(--ink-2)}
#memHubPanel .engine-card b{color:var(--ink)}
#memHubPanel .src-list{display:flex;flex-direction:column;gap:9px;margin-bottom:16px}
#memHubPanel .src-item{display:flex;align-items:center;justify-content:space-between;gap:12px;background:rgba(255,255,255,.04);border:1px solid rgba(255,255,255,.07);border-radius:14px;padding:11px 14px}
#memHubPanel .src-meta{flex:1;min-width:0}
#memHubPanel .src-meta b{display:block;font-size:13.5px;margin-bottom:2px}
#memHubPanel .src-meta small{display:block;font-size:12px;color:var(--ink-2);line-height:1.45}
#memHubPanel .pill{font-size:11px;padding:2px 8px;border-radius:999px;margin-left:6px;vertical-align:middle}
#memHubPanel .pill.connected{background:rgba(155,224,180,.12);color:#9BE0B4;border:1px solid rgba(155,224,180,.28)}
#memHubPanel .pill.pending{background:rgba(216,134,68,.12);color:#ffd9a8;border:1px solid rgba(216,134,68,.30)}
#memHubPanel .pill.ignored{background:rgba(255,255,255,.06);color:var(--ink-2)}`;
  const st = document.createElement('style');
  st.textContent = css;
  document.head.appendChild(st);

  const toast = document.createElement('div');
  toast.id = 'memHubToast';
  toast.hidden = true;
  document.body.appendChild(toast);

  const panel = document.createElement('div');
  panel.id = 'memHubPanel';
  panel.hidden = true;
  panel.innerHTML = `<div class="box" role="dialog" aria-labelledby="memHubTitle"><i class="tg-grain" aria-hidden="true"></i>
    <h2 id="memHubTitle">长期记忆与多 Agent 协同<small>HYBRID MEMORY HUB</small></h2>
    <div class="engine-card" id="memEngineBox">正在同步记忆引擎状态…</div>
    <div id="memItemsBox" style="margin-bottom:14px"></div>
    <div class="src-list" id="memSrcList"></div>
    <div class="acts">
      <button type="button" id="memDreamNow">🌙 立即做梦整理</button>
      <button type="button" id="memRescan">重新扫描本机 Agent</button>
      <button type="button" class="go" id="memClose">完成</button>
    </div>
  </div>`;
  document.body.appendChild(panel);

  const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const send = o => (window.liveSend ? window.liveSend(o) : false);
  let snap = null;
  let toastDismissed = false;

  function renderToast() {
    const pending = (snap && Array.isArray(snap.sources)) ? snap.sources.filter(s => s.status === 'pending') : [];
    if (!pending.length || toastDismissed || !panel.hidden) {
      toast.hidden = true;
      return;
    }
    toast.hidden = false;
    toast.innerHTML = `
      <i class="tg-grain" aria-hidden="true"></i>
      <h3><i></i>发现本机已有 ${pending.length} 个 Agent 记忆源</h3>
      <p>是否允许贾维斯自动接入并融合检索这些外部记忆？（未经你允许不会读取任何内容）</p>
      <div class="tags">${pending.map(s => `<span>${esc(s.name)}</span>`).join('')}</div>
      <div class="acts">
        <button type="button" data-act="ignore">暂不接入</button>
        <button type="button" data-act="pick">逐项选择</button>
        <button type="button" class="go" data-act="allow">一键允许接入</button>
      </div>`;
    toast.querySelector('[data-act="ignore"]').onclick = () => {
      toastDismissed = true;
      toast.hidden = true;
      send({ type: 'memory_hub_consent', source_ids: pending.map(s => s.source_id), allow: false });
    };
    toast.querySelector('[data-act="pick"]').onclick = () => {
      toast.hidden = true;
      openPanel();
    };
    toast.querySelector('[data-act="allow"]').onclick = () => {
      toastDismissed = true;
      toast.hidden = true;
      send({ type: 'memory_hub_consent', source_ids: pending.map(s => s.source_id), allow: true });
    };
  }

  function renderPanel() {
    if (!snap) return;
    const eng = snap.engine || {};
    const emb = eng.embedder || {};
    const vecLabel = eng.sqlite_vec && eng.sqlite_vec !== 'unavailable'
      ? `sqlite-vec ${esc(eng.sqlite_vec)} + FTS5 (${esc(eng.fts5 || 'trigram')}) RRF 混合检索`
      : `SQLite FTS5 (${esc(eng.fts5 || 'trigram')}) 极速检索`;
    const embLabel = emb.active
      ? `${esc(emb.provider)} · ${esc(emb.model)} (${emb.dimension || 'auto'} 维语义向量)`
      : '纯本地零依赖词元模式（安装 Ollama bge-m3 可自动升级稠密向量）';
    const drm = eng.dream || {};
    const drmInfo = drm.dream_runs
      ? `已做梦 ${drm.dream_runs} 次 · 时间纪要 ${drm.episodes_total || 0} 条 · 消解重复/冲突 ${drm.superseded_total || 0} 处（${esc(drm.last_note || '已同步')}）`
      : `待命（空闲 25 分钟自动整理，待升华对话 ${drm.pending_dialogues || 0} 条 · 永久冷归档 ${drm.archive_turns_total || 0} 句）`;
    panel.querySelector('#memEngineBox').innerHTML =
      `<b>内置金字塔记忆引擎：</b>${vecLabel}<br>` +
      `<b>本地向量模型：</b>${embLabel}<br>` +
      `<b>有效长期记忆：</b>${Number(eng.memories_count || 0)} 条（向量索引 ${Number(eng.vectors_count || 0)} 条 · 双写 <code>MEMORY.md</code>）<br>` +
      `<b>🌙 仿生做梦巩固：</b>${drmInfo}`;

    const itemsBox = panel.querySelector('#memItemsBox');
    const memItems = Array.isArray(snap.recent_memories) ? snap.recent_memories : [];
    if (itemsBox) {
      if (memItems.length) {
        itemsBox.innerHTML = `<div style="font-size:12px;color:var(--ink-2);margin-bottom:7px">最近沉淀记忆卡片（${memItems.length}）</div>` +
          `<div style="display:flex;flex-direction:column;gap:7px;max-height:190px;overflow:auto">` +
          memItems.slice(0, 8).map(it => `<div style="background:rgba(255,255,255,.045);border:1px solid rgba(255,255,255,.08);border-radius:12px;padding:8px 12px;font-size:12.5px;line-height:1.5"><span style="font-size:10.5px;padding:1px 7px;border-radius:999px;background:rgba(255,255,255,.08);color:rgba(255,255,255,.62);margin-right:7px">${esc(it.kind || 'fact')}</span>${esc(String(it.text || '').slice(0, 140))}</div>`).join('') +
          `</div>`;
      } else {
        itemsBox.innerHTML = '';
      }
    }

    const listEl = panel.querySelector('#memSrcList');
    const sources = Array.isArray(snap.sources) ? snap.sources : [];
    if (!sources.length) {
      listEl.innerHTML = `<div class="src-item"><div class="src-meta"><b>本机暂未检测到其它 Agent 记忆源</b><small>贾维斯已自动使用内置开源轻量混合记忆库（SQLite FTS5 + sqlite-vec + MEMORY.md）为你持久保存全部对话记忆。</small></div></div>`;
      return;
    }
    const statusZh = { connected: '已接入', pending: '待确认', ignored: '未接入' };
    listEl.innerHTML = sources.map(s => {
      const stKey = s.status || 'pending';
      const btnTxt = stKey === 'connected' ? '断开' : '允许接入';
      const btnCls = stKey === 'connected' ? '' : 'go';
      const extra = stKey === 'connected' && s.item_count ? ` · 已同步 ${s.item_count} 条` : '';
      return `<div class="src-item">
        <div class="src-meta">
          <b>${esc(s.name)}<span class="pill ${esc(stKey)}">${statusZh[stKey] || esc(stKey)}${esc(extra)}</span></b>
          <small>${esc(s.description || '')}</small>
        </div>
        <button type="button" class="${btnCls}" data-sid="${esc(s.source_id)}" data-next="${stKey !== 'connected'}">${btnTxt}</button>
      </div>`;
    }).join('');
    listEl.querySelectorAll('button[data-sid]').forEach(btn => {
      btn.onclick = () => {
        btn.disabled = true;
        send({ type: 'memory_hub_consent', source_ids: [btn.dataset.sid], allow: btn.dataset.next === 'true' });
      };
    });
  }

  function openPanel() {
    panel.hidden = false;
    toast.hidden = true;
    send({ type: 'memory_hub_status', rescan: false });
    renderPanel();
  }

  function closePanel() {
    panel.hidden = true;
  }

  const dreamBtn = panel.querySelector('#memDreamNow');
  if (dreamBtn) dreamBtn.onclick = () => {
    dreamBtn.disabled = true;
    dreamBtn.textContent = '🌙 正在做梦整理记忆…';
    send({ type: 'memory_dream_now' });
    setTimeout(() => { dreamBtn.disabled = false; dreamBtn.textContent = '🌙 立即做梦整理'; }, 2500);
  };
  panel.querySelector('#memRescan').onclick = () => send({ type: 'memory_hub_status', rescan: true });
  panel.querySelector('#memClose').onclick = closePanel;
  panel.addEventListener('keydown', e => { if (e.key === 'Escape') { e.stopPropagation(); closePanel(); } });

  const pop = document.querySelector('#menuPop');
  if (pop) {
    const b = document.createElement('button');
    b.type = 'button';
    b.innerHTML = '记忆<b>长期库</b>';
    b.onclick = e => { e.stopPropagation(); pop.hidden = true; openPanel(); };
    pop.insertBefore(b, pop.lastElementChild);
  }

  window.MEMORY_HUB = {
    msg(m) {
      if (m && m.status) snap = m.status;
      renderPanel();
      if (m && m.open) {
        panel.hidden = false;
        toast.hidden = true;
      } else {
        renderToast();
      }
    },
    open: openPanel,
    close: closePanel,
  };
})();
