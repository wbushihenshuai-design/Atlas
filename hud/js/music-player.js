'use strict';
/* ---- Cosmic Liquid-Glass HUD Music Player ----
   Plays real streamed tracks (or ambient synth fallback if offline) directly inside
   the owner's browser when Jarvis invokes `music_player`, automatically ducking
   volume while Jarvis speaks or listens. */
(() => {
  const MP = {
    el: null,
    audio: null,
    queue: [],
    idx: 0,
    playing: false,
    userVolume: 0.78,
    ducked: false,
    synthCtx: null,
    synthTimer: null,
    synthGain: null,
  };

  function ensurePlayerUi() {
    if (MP.el) return MP.el;
    const style = document.createElement('style');
    style.textContent = `
      #hudMusicPill {
        position: fixed;
        right: max(20px, 2.2vw);
        top: 68px;
        z-index: 58;
        display: flex;
        align-items: center;
        gap: 10px;
        max-width: min(350px, calc(100vw - 32px));
        padding: 8px 11px 8px 13px;
        border-radius: 999px;
        background: linear-gradient(145deg, rgba(255,255,255,.12) 0%, rgba(14,17,26,.78) 100%);
        backdrop-filter: blur(24px) saturate(180%);
        -webkit-backdrop-filter: blur(24px) saturate(180%);
        border: 1px solid rgba(255,255,255,.18);
        box-shadow: inset 0 1px 0 rgba(255,255,255,.26), 0 16px 40px rgba(0,0,0,.55);
        color: #F5F5F7;
        font: 12px/1.35 -apple-system, BlinkMacSystemFont, 'PingFang SC', sans-serif;
        transition: opacity .25s ease, transform .25s ease, border-color .25s ease;
      }
      #hudMusicPill[hidden] { display: none; }
      #hudMusicPill.playing { border-color: rgba(125,211,252,.44); }
      .hmp-eq { display: inline-flex; align-items: flex-end; gap: 2px; height: 14px; flex: none; }
      .hmp-eq i { display: block; width: 2.5px; height: 4px; border-radius: 99px; background: linear-gradient(180deg, #7DD3FC, #FDE68A); opacity: .55; }
      #hudMusicPill.playing .hmp-eq i { opacity: 1; animation: hmpWave .85s ease-in-out infinite; }
      #hudMusicPill.playing .hmp-eq i:nth-child(2) { animation-delay: .16s; }
      #hudMusicPill.playing .hmp-eq i:nth-child(3) { animation-delay: .32s; }
      @keyframes hmpWave { 0%,100% { height: 4px; } 50% { height: 14px; } }
      .hmp-meta { display: flex; flex-direction: column; min-width: 0; flex: 1; }
      .hmp-title { font-weight: 600; font-size: 12px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .hmp-artist { font-size: 10.5px; color: rgba(255,255,255,.62); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .hmp-btn {
        flex: none; width: 26px; height: 26px; border: 0; border-radius: 50%;
        display: grid; place-items: center; cursor: pointer;
        background: rgba(255,255,255,.09); color: #F5F5F7; padding: 0;
        transition: background .18s ease;
      }
      .hmp-btn:hover { background: rgba(255,255,255,.20); }
      .hmp-btn svg { width: 12px; height: 12px; display: block; }
      .hmp-close:hover { background: rgba(239,68,68,.25); color: #FCA5A5; }
    `;
    document.head.appendChild(style);

    const el = document.createElement('div');
    el.id = 'hudMusicPill';
    el.hidden = true;
    el.setAttribute('role', 'region');
    el.setAttribute('aria-label', '音乐播放器');
    el.innerHTML = `
      <span class="hmp-eq" aria-hidden="true"><i></i><i></i><i></i></span>
      <span class="hmp-meta"><b class="hmp-title">未播放</b><small class="hmp-artist"></small></span>
      <button type="button" class="hmp-btn hmp-toggle" aria-label="播放/暂停" title="播放 / 暂停"></button>
      <button type="button" class="hmp-btn hmp-next" aria-label="下一首" title="下一首">
        <svg viewBox="0 0 24 24" fill="currentColor"><path d="M6 18l8.5-6L6 6v12zM16 6v12h2V6h-2z"/></svg>
      </button>
      <button type="button" class="hmp-btn hmp-close" aria-label="关闭音乐" title="停止并关闭">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/></svg>
      </button>
    `;
    document.body.appendChild(el);
    MP.el = el;

    MP.audio = new Audio();
    MP.audio.preload = 'auto';
    MP.audio.playsInline = true;
    MP.audio.addEventListener('play', () => { MP.playing = true; syncUi(); });
    MP.audio.addEventListener('pause', () => { if (!MP.synthTimer) MP.playing = false; syncUi(); });
    MP.audio.addEventListener('ended', () => playNext());
    MP.audio.addEventListener('error', () => {
      if (MP.queue.length > 1 && MP.idx + 1 < MP.queue.length) {
        playNext();
      } else {
        startAmbientFallback();
      }
    });

    el.querySelector('.hmp-toggle').addEventListener('click', () => {
      if (MP.playing) pauseMusic();
      else resumeMusic();
    });
    el.querySelector('.hmp-next').addEventListener('click', () => playNext());
    el.querySelector('.hmp-close').addEventListener('click', () => stopMusic());

    /* Auto-duck music volume while Jarvis is speaking TTS or actively recording user speech */
    setInterval(() => {
      if (!MP.playing) return;
      const body = document.body;
      const shouldDuck = (typeof state !== 'undefined' && (state === 'speaking' || state === 'listening')) ||
                         body.classList.contains('web-rec');
      if (shouldDuck !== MP.ducked) {
        MP.ducked = shouldDuck;
        applyEffectiveVolume();
      }
    }, 220);

    return el;
  }

  function applyEffectiveVolume() {
    const v = MP.ducked ? Math.min(MP.userVolume, 0.16) : MP.userVolume;
    if (MP.audio) MP.audio.volume = Math.max(0, Math.min(1, v));
    if (MP.synthGain && MP.synthCtx) {
      MP.synthGain.gain.setTargetAtTime(v * 0.22, MP.synthCtx.currentTime, 0.08);
    }
  }

  function stopSynth() {
    if (MP.synthTimer) { clearInterval(MP.synthTimer); MP.synthTimer = null; }
    if (MP.synthCtx) { try { MP.synthCtx.close(); } catch (_) {} MP.synthCtx = null; MP.synthGain = null; }
  }

  function startAmbientFallback(titleHint) {
    stopSynth();
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      const ctx = new Ctx();
      const master = ctx.createGain();
      master.gain.value = (MP.ducked ? 0.16 : MP.userVolume) * 0.22;
      master.connect(ctx.destination);
      MP.synthCtx = ctx;
      MP.synthGain = master;
      const chords = [
        [261.63, 329.63, 392.00, 493.88],
        [220.00, 261.63, 329.63, 392.00],
        [174.61, 220.00, 261.63, 349.23],
        [196.00, 246.94, 293.66, 392.00],
      ];
      let step = 0;
      const playChord = () => {
        if (!MP.synthCtx) return;
        const now = ctx.currentTime;
        const notes = chords[step % chords.length];
        step++;
        notes.forEach((freq, i) => {
          const osc = ctx.createOscillator();
          const g = ctx.createGain();
          osc.type = i === 0 ? 'sine' : 'triangle';
          osc.frequency.value = freq * (i === 3 ? 2 : 1);
          g.gain.setValueAtTime(0.0001, now + i * 0.18);
          g.gain.exponentialRampToValueAtTime(0.18 / (i + 1), now + i * 0.18 + 0.35);
          g.gain.exponentialRampToValueAtTime(0.0008, now + 3.4);
          osc.connect(g);
          g.connect(master);
          osc.start(now + i * 0.18);
          osc.stop(now + 3.5);
        });
      };
      playChord();
      MP.synthTimer = setInterval(playChord, 3200);
      MP.playing = true;
      if (!MP.queue.length) {
        MP.queue = [{ title: titleHint || '星空舒缓纯音乐', artist: 'Atlas 实时合成环境乐' }];
        MP.idx = 0;
      }
      syncUi();
    } catch (_) {}
  }

  function syncUi() {
    const el = ensurePlayerUi();
    const cur = MP.queue[MP.idx] || { title: '音乐播放中', artist: 'Atlas' };
    el.querySelector('.hmp-title').textContent = cur.title || '音乐播放中';
    el.querySelector('.hmp-artist').textContent = cur.artist || 'Atlas 音乐';
    el.classList.toggle('playing', MP.playing);
    el.querySelector('.hmp-toggle').innerHTML = MP.playing
      ? '<svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/></svg>'
      : '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>';
  }

  async function playCurrent() {
    ensurePlayerUi();
    stopSynth();
    MP.el.hidden = false;
    const cur = MP.queue[MP.idx];
    if (!cur || !cur.stream_url) {
      startAmbientFallback(cur && cur.title);
      return;
    }
    applyEffectiveVolume();
    MP.audio.src = cur.stream_url;
    MP.playing = true;
    syncUi();
    try {
      await MP.audio.play();
    } catch (_) {
      MP.playing = false;
      syncUi();
      const unlockOnce = () => {
        document.removeEventListener('pointerdown', unlockOnce, true);
        if (!MP.el.hidden && !MP.playing) resumeMusic();
      };
      document.addEventListener('pointerdown', unlockOnce, true);
    }
  }

  function pauseMusic() {
    stopSynth();
    if (MP.audio) { try { MP.audio.pause(); } catch (_) {} }
    MP.playing = false;
    syncUi();
  }

  async function resumeMusic() {
    ensurePlayerUi();
    const cur = MP.queue[MP.idx];
    if (cur && cur.stream_url && MP.audio && MP.audio.src) {
      applyEffectiveVolume();
      try { await MP.audio.play(); MP.playing = true; } catch (_) {}
    } else {
      startAmbientFallback(cur && cur.title);
    }
    syncUi();
  }

  function stopMusic() {
    pauseMusic();
    if (MP.audio) { try { MP.audio.removeAttribute('src'); MP.audio.load(); } catch (_) {} }
    if (MP.el) MP.el.hidden = true;
  }

  function playNext() {
    if (!MP.queue.length) return;
    MP.idx = (MP.idx + 1) % MP.queue.length;
    playCurrent();
  }

  window.HUD_MUSIC_PLAYER = {
    msg(m) {
      if (!m || m.type !== 'hud_music') return;
      ensurePlayerUi();
      const act = String(m.action || 'play').toLowerCase();
      if (act === 'play') {
        const tracks = Array.isArray(m.queue) && m.queue.length ? m.queue : (m.track ? [m.track] : []);
        MP.queue = tracks.length ? tracks : [{ title: m.query || '星空舒缓轻音乐', artist: 'Atlas 环境乐', stream_url: '' }];
        MP.idx = 0;
        playCurrent();
      } else if (act === 'pause') {
        pauseMusic();
      } else if (act === 'resume') {
        resumeMusic();
      } else if (act === 'stop') {
        stopMusic();
      } else if (act === 'next') {
        playNext();
      } else if (act === 'volume' && typeof m.volume === 'number') {
        MP.userVolume = Math.max(0.05, Math.min(1, m.volume / 100));
        applyEffectiveVolume();
      }
    },
    isPlaying: () => MP.playing,
    stop: stopMusic,
  };
})();
