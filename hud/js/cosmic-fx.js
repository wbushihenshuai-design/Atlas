'use strict';
/* Cosmic Genesis UI Crystallization, 1px Specular Rim Glints & Zero-Asset WebAudio Harmonics */
(() => {
  const isReduced = typeof reduced !== 'undefined' ? reduced : matchMedia('(prefers-reduced-motion: reduce)').matches;
  const hasWebGL = !!(window.HUD_GRAPHICS_AVAILABLE !== false && !document.body.classList.contains('graphics-limited'));

  /* ---- 1. Zero-Asset WebAudio Cosmic Harmonics (pure synthesis, 0 KB audio files) ---- */
  let sfxEnabled = true;
  try {
    const saved = localStorage.getItem('atlas_cosmic_sfx');
    if (saved === 'off') sfxEnabled = false;
  } catch (_) {}

  let audioCtx = null;
  let audioUnlocked = false;
  let lastChimeAt = 0;

  function ensureAudio() {
    if (!audioUnlocked) return null;
    if (!audioCtx) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return null;
      try { audioCtx = new Ctx(); } catch (_) { return null; }
    }
    if (audioCtx.state === 'suspended') {
      audioCtx.resume().catch(() => {});
    }
    return audioCtx;
  }

  function playCosmicChime(kind = 'wake', force = false) {
    if ((!sfxEnabled && !force) || isReduced) return;
    /* Auto-yield during TTS speech so harmonics never compete with voice output or barge-in */
    if (!force && typeof state === 'string' && state === 'speaking') return;
    const nowMs = performance.now();
    if (!force && nowMs - lastChimeAt < 220) return;
    const ctx = ensureAudio();
    if (!ctx || ctx.state !== 'running') return;
    lastChimeAt = nowMs;

    try {
      const t0 = ctx.currentTime + 0.005;
      const master = ctx.createGain();
      const filter = ctx.createBiquadFilter();
      filter.type = 'lowpass';
      filter.frequency.setValueAtTime(kind === 'think' ? 980 : 2100, t0);
      filter.Q.setValueAtTime(0.7, t0);
      filter.connect(master);
      master.connect(ctx.destination);

      if (kind === 'wake') {
        /* Crystalline fifth harmonic (528 Hz + 792 Hz + soft 1056 Hz shimmer) */
        master.gain.setValueAtTime(0.0001, t0);
        master.gain.linearRampToValueAtTime(0.032, t0 + 0.012);
        master.gain.exponentialRampToValueAtTime(0.0001, t0 + 0.24);
        [[528, 'sine', 1.0, 0], [792, 'sine', 0.58, 0.018], [1056, 'sine', 0.22, 0.032]].forEach(([freq, type, amp, delay]) => {
          const osc = ctx.createOscillator();
          const g = ctx.createGain();
          osc.type = type;
          osc.frequency.setValueAtTime(freq, t0 + delay);
          g.gain.setValueAtTime(amp, t0 + delay);
          osc.connect(g);
          g.connect(filter);
          osc.start(t0 + delay);
          osc.stop(t0 + 0.26);
        });
      } else if (kind === 'think') {
        /* Deep-space sub-orbital pulse (220 Hz + 330 Hz warm resonance) */
        master.gain.setValueAtTime(0.0001, t0);
        master.gain.linearRampToValueAtTime(0.025, t0 + 0.016);
        master.gain.exponentialRampToValueAtTime(0.0001, t0 + 0.20);
        [[220, 'triangle', 0.85], [330, 'sine', 0.45]].forEach(([freq, type, amp]) => {
          const osc = ctx.createOscillator();
          const g = ctx.createGain();
          osc.type = type;
          osc.frequency.setValueAtTime(freq, t0);
          osc.frequency.exponentialRampToValueAtTime(freq * 1.04, t0 + 0.18);
          g.gain.setValueAtTime(amp, t0);
          osc.connect(g);
          g.connect(filter);
          osc.start(t0);
          osc.stop(t0 + 0.22);
        });
      } else {
        /* 'panel': Ethereal ascending glass harmonic (440 Hz -> 660 Hz) */
        master.gain.setValueAtTime(0.0001, t0);
        master.gain.linearRampToValueAtTime(0.026, t0 + 0.010);
        master.gain.exponentialRampToValueAtTime(0.0001, t0 + 0.20);
        [[440, 0, 0.8], [660, 0.036, 0.55]].forEach(([freq, delay, amp]) => {
          const osc = ctx.createOscillator();
          const g = ctx.createGain();
          osc.type = 'sine';
          osc.frequency.setValueAtTime(freq, t0 + delay);
          g.gain.setValueAtTime(amp, t0 + delay);
          osc.connect(g);
          g.connect(filter);
          osc.start(t0 + delay);
          osc.stop(t0 + 0.22);
        });
      }
    } catch (_) {}
  }

  /* ---- 2. 1px Specular Refractive Rim Glint ---- */
  const glintTimers = new WeakMap();
  function sweepRim(el) {
    if (!el || isReduced) return;
    el.classList.remove('rim-glint');
    void el.offsetWidth;
    el.classList.add('rim-glint');
    clearTimeout(glintTimers.get(el));
    glintTimers.set(el, setTimeout(() => el.classList.remove('rim-glint'), 780));
  }

  function triggerCosmicPulse(kind = 'wake') {
    const bar = document.getElementById('form');
    const brand = document.querySelector('.brand');
    sweepRim(bar);
    if (kind === 'boot') sweepRim(brand);
    if (typeof window.HUD_HALO_PULSE === 'function' && kind !== 'boot') {
      window.HUD_HALO_PULSE(kind === 'panel' ? 0.46 : 0.56);
    }
    if (kind !== 'boot') {
      playCosmicChime(kind);
    }
  }

  /* ---- 3. Cosmic Genesis 3-Act UI Crystallization & Zero-Friction Skip ---- */
  let bootSeen = false;
  try { bootSeen = sessionStorage.getItem('atlas_boot_seen') === '1'; } catch (_) {}
  try { sessionStorage.setItem('atlas_boot_seen', '1'); } catch (_) {}

  const bootMs = (!hasWebGL || isReduced) ? 0 : (bootSeen ? 900 : 2150);
  const crystallizeAt = bootSeen ? 220 : 1360;
  window.HUD_BOOT_MS = bootMs || 400;

  let bootDone = bootMs === 0;
  let crystTimer = 0, finishTimer = 0;

  function finishBoot(immediate = false) {
    if (bootDone) return;
    bootDone = true;
    clearTimeout(crystTimer);
    clearTimeout(finishTimer);
    if (immediate && typeof window.HUD_HALO_SKIP_BOOT === 'function') {
      window.HUD_HALO_SKIP_BOOT();
    }
    document.body.classList.add('cosmic-crystallize');
    triggerCosmicPulse('boot');
    setTimeout(() => {
      document.body.classList.remove('cosmic-boot', 'cosmic-boot-full', 'cosmic-boot-quick', 'cosmic-crystallize');
    }, immediate ? 260 : 760);
  }

  if (!bootDone) {
    document.body.classList.add('cosmic-boot', bootSeen ? 'cosmic-boot-quick' : 'cosmic-boot-full');
    crystTimer = setTimeout(() => {
      document.body.classList.add('cosmic-crystallize');
      triggerCosmicPulse('boot');
    }, crystallizeAt);
    finishTimer = setTimeout(() => finishBoot(false), bootMs);
  }

  /* First user gesture unlocks WebAudio & fast-forwards boot so interaction is 0ms-instant */
  const onFirstGesture = (e) => {
    if (e.type === 'keydown' && (e.key === 'Shift' || e.key === 'Control' || e.key === 'Alt' || e.key === 'Meta')) return;
    const wasLocked = !audioUnlocked;
    audioUnlocked = true;
    ensureAudio();
    if (!bootDone) {
      finishBoot(true);
      if (wasLocked) playCosmicChime('wake');
    }
  };
  document.addEventListener('pointerdown', onFirstGesture, { passive: true, capture: true });
  document.addEventListener('keydown', onFirstGesture, { passive: true, capture: true });

  /* ---- 4. State Transition & Floating Panel Hooks ---- */
  if (typeof window.setState === 'function') {
    const origSetState = window.setState;
    let lastSt = typeof state === 'string' ? state : 'boot';
    window.setState = function (next) {
      const prev = lastSt;
      lastSt = next;
      const res = origSetState.apply(this, arguments);
      if (bootDone && next !== prev) {
        if (next === 'listening' && (prev === 'idle' || prev === 'boot')) {
          sweepRim(document.getElementById('form'));
          playCosmicChime('wake');
        } else if (next === 'thinking' && prev !== 'thinking') {
          sweepRim(document.getElementById('form'));
          playCosmicChime('think');
        }
      }
      return res;
    };
    setState = window.setState;
  }

  /* Observe Live Browser Card (#browserPhone), Memory Hub (#memHubPanel), and Brain Window (#brainWin) */
  function attachGlassPanelGlints() {
    const bp = document.getElementById('browserPhone');
    if (bp) {
      let wasHidden = bp.hidden;
      new MutationObserver(() => {
        if (wasHidden && !bp.hidden) {
          sweepRim(bp);
          triggerCosmicPulse('panel');
        }
        wasHidden = bp.hidden;
      }).observe(bp, { attributes: true, attributeFilter: ['hidden'] });
    }
    const mh = document.getElementById('memHubPanel');
    if (mh) {
      let wasHidden = mh.hidden;
      new MutationObserver(() => {
        if (wasHidden && !mh.hidden) {
          const box = mh.querySelector('.box');
          sweepRim(box);
          triggerCosmicPulse('panel');
        }
        wasHidden = mh.hidden;
      }).observe(mh, { attributes: true, attributeFilter: ['hidden'] });
    }
    const bw = document.getElementById('brainWin');
    if (bw) {
      let wasOpen = bw.classList.contains('on');
      new MutationObserver(() => {
        const nowOpen = bw.classList.contains('on');
        if (!wasOpen && nowOpen) {
          playCosmicChime('panel');
        }
        wasOpen = nowOpen;
      }).observe(bw, { attributes: true, attributeFilter: ['class'] });
    }
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', attachGlassPanelGlints, { once: true });
  } else {
    setTimeout(attachGlassPanelGlints, 60);
  }

  /* ---- 5. `+` Popover Toggle (#barCosmicSfx) ---- */
  const sfxBtn = document.getElementById('barCosmicSfx');
  const sfxLbl = document.getElementById('barSfxLabel');
  function syncSfxLabel() {
    if (sfxLbl) sfxLbl.textContent = sfxEnabled ? '开启' : '静音';
    if (sfxBtn) sfxBtn.classList.toggle('muted', !sfxEnabled);
  }
  if (sfxBtn) {
    sfxBtn.addEventListener('click', () => {
      audioUnlocked = true;
      sfxEnabled = !sfxEnabled;
      try { localStorage.setItem('atlas_cosmic_sfx', sfxEnabled ? 'on' : 'off'); } catch (_) {}
      syncSfxLabel();
      if (sfxEnabled) playCosmicChime('wake', true);
    });
  }
  syncSfxLabel();

  window.HUD_COSMIC = {
    chime: playCosmicChime,
    pulse: triggerCosmicPulse,
    sweepRim,
    skipBoot: () => finishBoot(true),
  };
})();
