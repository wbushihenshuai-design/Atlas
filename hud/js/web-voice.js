'use strict';
/* ---- Full-Duplex Hands-Free Continuous Voice + Noise-Resilient Smart Barge-In + Gapless Streaming TTS ----
   - Tap mic once to turn ON continuous listening (local adaptive VAD + 360ms pre-roll, zero cost while silent);
   - Server streams sentence-by-sentence `tts_audio` chunks while LLM is still writing; each chunk is pre-decoded
     into WebAudio RAM immediately upon arrival and played back-to-back with zero gap;
   - 3-Layer Smart Barge-In: (1) speech-band + ZCR acoustic gate filters coughs / slams / hiss locally,
     (2) suspected speech only SOFT-PAUSES playback (provisional ducking, queue & turn intact) while the
     server verifies voiceprint + SenseVoice transcript + anti-noise mode, (3) `barge_verdict` either seamlessly
     resumes the exact playback position (false alarm) or commits the interruption. Mic click / Escape stay hard. */
(() => {
  let audioCtx = null;
  let ttsAnalyser = null;
  let ttsAnalyserBuf = null;
  let ttsFreqBuf = null;
  let ttsGain = null;
  let liveMicRms = 0;
  let unlocked = false;
  let activeSrc = null;
  let activeHtmlAudio = null;

  let ttsQueue = [];
  let ttsPlaying = false;
  let ttsStreamEnded = true;
  let activeTtsGen = 0;

  /* Provisional soft-pause (ducking): playback position survives while the server verifies a barge-in. */
  let ttsPaused = false;
  let activeBuf = null;
  let activeBufStartTime = 0;
  let activeBufOffset = 0;
  let provisionalBarge = false;
  let provisionalTargetGen = 0;
  let provisionalPrevState = '';
  let provisionalPrevSubHtml = '';
  let provisionalTimer = null;
  let pauseStopTimer = null;

  let continuous = false;
  let recStream = null;
  let recNode = null;
  let recSource = null;
  let recAnalyser = null;
  let recFreqBuf = null;
  let recRate = 48000;

  let preRoll = [];
  let preRollSamples = 0;
  let utteranceChunks = [];
  let utteranceActive = false;
  let onsetMs = 0;
  let bargeOnsetMs = 0;
  let speechMs = 0;
  let silenceMs = 0;
  let utteranceMs = 0;
  let noiseFloor = 0.0045;

  let turnBusy = false;
  let turnBusyTimer = null;
  let cooldownUntil = 0;
  let savedPlaceholder = '';

  const PRE_ROLL_MS = 360;
  const ONSET_CONFIRM_MS = 140;
  const BARGE_IN_SPEAKING_MS = 230;
  const BARGE_IN_THINKING_MS = 180;
  const MIN_SPEECH_MS = 260;
  const SILENCE_CUTOFF_MS = 840;
  const MAX_UTTERANCE_MS = 18000;
  const AUTO_SLEEP_MS = 10000; /* 10s without voice input -> enter Sleep wake-word standby */
  const PROVISIONAL_VERDICT_MS = 4500; /* server lost before barge_verdict -> seamless recovery */

  let voiceSleeping = false;
  let sleepDeadline = performance.now() + AUTO_SLEEP_MS;
  let enrollingVoice = false;
  let userMuted = false;
  let startingMic = false;
  let hostMicFallback = false;
  let wakeLockSentinel = null;

  /* Anti-noise barge-in level: "smart" (default, any verified owner speech) | "strict" (wake word / stop cue). */
  let bargeMode = 'smart';
  try {
    const savedBarge = localStorage.getItem('atlas_barge_mode');
    if (savedBarge === 'strict' || savedBarge === 'smart') bargeMode = savedBarge;
  } catch (_) {}
  function getBargeMode() { return bargeMode; }

  try {
    localStorage.removeItem('jarvis_mic_muted');
  } catch (_) {}

  async function requestScreenWakeLock() {
    if (!('wakeLock' in navigator) || document.hidden) return;
    if (wakeLockSentinel && !wakeLockSentinel.released) return;
    try {
      wakeLockSentinel = await navigator.wakeLock.request('screen');
      wakeLockSentinel.addEventListener('release', () => { wakeLockSentinel = null; });
    } catch (_) {}
  }

  function releaseScreenWakeLock() {
    if (wakeLockSentinel) {
      try { wakeLockSentinel.release(); } catch (_) {}
      wakeLockSentinel = null;
    }
  }

  function ensureCtx() {
    if (!audioCtx) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (Ctx) {
        audioCtx = new Ctx();
        try {
          ttsAnalyser = audioCtx.createAnalyser();
          ttsAnalyser.fftSize = 512;
          ttsAnalyser.smoothingTimeConstant = 0.72;
          ttsAnalyserBuf = new Float32Array(ttsAnalyser.fftSize);
          ttsFreqBuf = new Uint8Array(ttsAnalyser.frequencyBinCount);
          ttsAnalyser.connect(audioCtx.destination);
        } catch (_) {
          ttsAnalyser = null;
        }
        try {
          /* Dedicated TTS gain: provisional barge-in fades to 0 in ~20ms without touching the mic graph. */
          ttsGain = audioCtx.createGain();
          ttsGain.gain.value = 1.0;
          ttsGain.connect(ttsAnalyser || audioCtx.destination);
        } catch (_) {
          ttsGain = null;
        }
        audioCtx.onstatechange = () => {
          if (continuous && audioCtx && audioCtx.state === 'suspended') {
            audioCtx.resume().catch(() => {});
          }
        };
      }
    }
    return audioCtx;
  }

  function currentPlaybackRms() {
    if (!ttsPlaying) return 0;
    if (ttsAnalyser && ttsAnalyserBuf && activeSrc) {
      try {
        ttsAnalyser.getFloatTimeDomainData(ttsAnalyserBuf);
        let sum = 0;
        for (let i = 0; i < ttsAnalyserBuf.length; i++) {
          sum += ttsAnalyserBuf[i] * ttsAnalyserBuf[i];
        }
        return Math.sqrt(sum / ttsAnalyserBuf.length);
      } catch (_) {}
    }
    return activeHtmlAudio ? 0.06 : 0;
  }

  /* Layer-1 acoustic pre-filter: human speech lives at 300–3400Hz (fundamentals + formants) with a
     moderate zero-crossing rate; door thuds / fan rumble are <180Hz, clicks / hiss cross zero constantly.
     Used ONLY to gate barge-in while Jarvis is busy — normal VAD onset stays untouched. */
  function isSpeechLikeFrame(pcmFrame, analyser, sampleRate) {
    let crossings = 0;
    for (let i = 1; i < pcmFrame.length; i++) {
      if ((pcmFrame[i] >= 0) !== (pcmFrame[i - 1] >= 0)) crossings++;
    }
    const zcr = pcmFrame.length > 1 ? crossings / (pcmFrame.length - 1) : 0;
    if (!analyser) return zcr <= 0.32;
    let freqBuf = recFreqBuf;
    try {
      if (!freqBuf || freqBuf.length !== analyser.frequencyBinCount) {
        freqBuf = new Uint8Array(analyser.frequencyBinCount);
        recFreqBuf = freqBuf;
      }
      analyser.getByteFrequencyData(freqBuf);
    } catch (_) {
      return zcr <= 0.32;
    }
    let totalBand = 0;
    for (let i = 0; i < freqBuf.length; i++) totalBand += freqBuf[i] * freqBuf[i];
    /* Headless / mock streams report all zeros: fall back to the ZCR heuristic so tests still work. */
    if (totalBand <= 0) return zcr <= 0.32;
    const binHz = sampleRate / analyser.fftSize;
    let lowBand = 0, speechBand = 0;
    for (let i = 0; i < freqBuf.length; i++) {
      const hz = i * binHz;
      const sq = freqBuf[i] * freqBuf[i];
      if (hz < 180) lowBand += sq;
      if (hz >= 300 && hz <= 3400) speechBand += sq;
    }
    const lowRatio = lowBand / totalBand;
    const speechRatio = speechBand / totalBand;
    if (lowRatio > 0.60 && speechRatio < 0.36) return false;  /* pure low-frequency rumble */
    if (zcr > 0.30 && speechRatio < 0.32) return false;       /* impulsive click / broadband hiss */
    if (speechRatio < 0.36) return false;                     /* weak vocal band */
    return true;
  }

  function unlockAudio() {
    const ctx = ensureCtx();
    if (ctx && ctx.state === 'suspended') {
      ctx.resume().catch(() => {});
    }
    if (ctx && !unlocked) {
      try {
        const b = ctx.createBuffer(1, 1, 22050);
        const s = ctx.createBufferSource();
        s.buffer = b;
        s.connect(ctx.destination);
        s.start(0);
        unlocked = true;
      } catch (_) {}
    }
  }

  function syncUiLabels() {
    document.body.dataset.micArmed = continuous ? '1' : '0';
    document.body.classList.toggle('mic-solo', continuous);
    if (continuous) {
      const pop = document.getElementById('barPop');
      const more = document.getElementById('barMore');
      if (pop && !pop.hidden) pop.hidden = true;
      if (more) more.setAttribute('aria-expanded', 'false');
    }
    document.body.classList.toggle('web-listen', continuous && !utteranceActive && !voiceSleeping);
    document.body.classList.toggle('web-rec', continuous && utteranceActive && !voiceSleeping);
    document.body.classList.toggle('voice-sleep', voiceSleeping);
    ['#mic', '#btnMic'].forEach(sel => {
      const b = document.querySelector(sel);
      if (!b) return;
      b.setAttribute('aria-pressed', String(continuous));
      b.title = continuous
        ? (voiceSleeping
          ? '免提唤醒待命中：直接说「贾维斯」即可唤醒（无需点话筒；点一下切换为静音关闭）'
          : '免提对话开启中：10秒无语音自动沉睡，沉睡后直接喊「贾维斯」即醒（点一下静音关闭）')
        : '已静音：点一下开启免提语音（开启后沉睡无需再点话筒，喊「贾维斯」即醒）';
      b.setAttribute('aria-label', continuous ? '关闭免提麦克风' : '开启免提麦克风');
    });
    const modeLbl = document.getElementById('barModeLabel');
    if (modeLbl) {
      if (typeof voiceOn !== 'undefined' && !voiceOn) {
        modeLbl.textContent = '静音';
      } else if (voiceSleeping) {
        modeLbl.textContent = continuous ? '待唤醒' : '已休眠';
      } else if (continuous && sleepDeadline > 0 && !turnBusy && !ttsPlaying && !utteranceActive && !enrollingVoice) {
        const sec = Math.max(1, Math.ceil((sleepDeadline - performance.now()) / 1000));
        modeLbl.textContent = `聆听 ${sec}s`;
      } else {
        modeLbl.textContent = 'Auto';
      }
    }
    if (input) {
      if (continuous) {
        if (!savedPlaceholder) savedPlaceholder = input.placeholder;
        if (enrollingVoice) {
          input.placeholder = '正在录入声线 · 请读出高亮句子';
        } else if (voiceSleeping) {
          input.placeholder = '说「贾维斯」唤醒，或直接输入…';
        } else {
          input.placeholder = utteranceActive
            ? '正在听你说话… 停顿即发送'
            : (ttsPlaying ? '正在播报 · 开口即可打断' : '聆听中 · 直接说话（10秒无语音沉睡）');
        }
      } else {
        if (!savedPlaceholder) savedPlaceholder = '说「贾维斯」或输入…';
        input.placeholder = userMuted
          ? '已静音 · 点话筒恢复，或直接输入…'
          : window.HUD_GRAPHICS_AVAILABLE === false
            ? '点话筒开启免提，或直接输入…'
            : '说「贾维斯」或输入…';
      }
    }
    if (window.hudSyncMobileState) window.hudSyncMobileState();
  }

  function armAutoSleep(ms = AUTO_SLEEP_MS) {
    voiceSleeping = false;
    sleepDeadline = performance.now() + ms;
    syncUiLabels();
  }

  function enterVoiceSleep() {
    if (enrollingVoice) return;
    voiceSleeping = true;
    sleepDeadline = 0;
    if (state === 'listening') setState('idle');
    syncUiLabels();
  }

  function wakeFromSleep() {
    voiceSleeping = false;
    sleepDeadline = performance.now() + AUTO_SLEEP_MS;
    try { dormHold = false; wakeUI(); } catch (_) {}
    syncUiLabels();
  }

  function resetVadBuffers() {
    preRoll = [];
    preRollSamples = 0;
    utteranceChunks = [];
    utteranceActive = false;
    onsetMs = 0;
    bargeOnsetMs = 0;
    speechMs = 0;
    silenceMs = 0;
    utteranceMs = 0;
  }

  function markTurnBusy() {
    turnBusy = true;
    clearTimeout(turnBusyTimer);
    turnBusyTimer = setTimeout(() => {
      if (!ttsPlaying && ttsQueue.length === 0 && !utteranceActive) {
        turnBusy = false;
        syncUiLabels();
      }
    }, 60000);
  }

  function finishServerTurn(tailMs = 200) {
    if (provisionalBarge) return;   /* a provisional pause must never wipe turnBusy / the captured utterance */
    if (utteranceActive) {
      // User already barged in with a new live utterance — do NOT wipe their active speech buffer!
      clearTimeout(turnBusyTimer);
      turnBusy = false;
      ttsPlaying = false;
      ttsStreamEnded = true;
      syncUiLabels();
      return;
    }
    clearTimeout(turnBusyTimer);
    turnBusy = false;
    ttsPlaying = false;
    ttsStreamEnded = true;
    cooldownUntil = performance.now() + tailMs;
    resetVadBuffers();
    if (state === 'speaking' || state === 'listening' || state === 'thinking') {
      setState('idle');
    }
    if (!voiceSleeping) {
      sleepDeadline = performance.now() + AUTO_SLEEP_MS;
    }
    syncUiLabels();
  }

  function stopTtsPlayback() {
    /* Bump the generation only when audio actually existed: a redundant `stop` broadcast arriving
       right after commitBargeIn() must not push activeTtsGen past the server's next generation. */
    const hadAudio = ttsPlaying || ttsQueue.length > 0 || !!activeSrc || !!activeHtmlAudio || !!activeBuf;
    ttsQueue = [];
    ttsPlaying = false;
    ttsStreamEnded = true;
    ttsPaused = false;
    activeBuf = null;
    activeBufOffset = 0;
    activeBufStartTime = 0;
    clearTimeout(pauseStopTimer);
    pauseStopTimer = null;
    if (hadAudio) activeTtsGen += 1;
    if (activeSrc) {
      try { activeSrc.onended = null; activeSrc.stop(); } catch (_) {}
      activeSrc = null;
    }
    if (activeHtmlAudio) {
      try { activeHtmlAudio.onended = null; activeHtmlAudio.pause(); activeHtmlAudio.src = ''; } catch (_) {}
      activeHtmlAudio = null;
    }
  }

  function clearProvisional() {
    clearTimeout(provisionalTimer);
    provisionalTimer = null;
    provisionalBarge = false;
    provisionalTargetGen = 0;
    provisionalPrevState = '';
    provisionalPrevSubHtml = '';
  }

  function rampTtsGain(target) {
    if (!ttsGain || !audioCtx) return;
    try {
      const t = audioCtx.currentTime;
      ttsGain.gain.cancelScheduledValues(t);
      ttsGain.gain.setValueAtTime(ttsGain.gain.value, t);
      ttsGain.gain.linearRampToValueAtTime(target, t + (target === 0 ? 0.02 : 0.03));
    } catch (_) {}
  }

  /* One shared starter for pump & seamless resume: tracks the exact buffer offset for glitch-free pause. */
  function startBufSource(ctx, audioBuf, offset) {
    const src = ctx.createBufferSource();
    src.buffer = audioBuf;
    src.connect(ttsGain || ttsAnalyser || ctx.destination);
    activeSrc = src;
    activeBuf = audioBuf;
    activeBufOffset = offset;
    activeBufStartTime = ctx.currentTime;
    src.onended = () => {
      if (activeSrc === src) activeSrc = null;
      if (activeBuf === audioBuf) activeBuf = null;
      ttsPlaying = false;
      if (!ttsPaused) pumpTtsQueue();   /* paused: resume/commit owns the queue, never auto-drain */
    };
    src.start(0, offset);
  }

  /* Provisional ducking: silence within ~25ms while KEEPING ttsQueue, activeTtsGen and turnBusy intact. */
  function pauseTtsForBargeIn() {
    if (ttsPaused) return;
    ttsPaused = true;
    if (activeSrc && audioCtx && activeBuf) {
      activeBufOffset += Math.max(0, audioCtx.currentTime - activeBufStartTime);
      const src = activeSrc;
      rampTtsGain(0);
      clearTimeout(pauseStopTimer);
      pauseStopTimer = setTimeout(() => {
        pauseStopTimer = null;
        try { src.onended = null; src.stop(); } catch (_) {}
        if (activeSrc === src) activeSrc = null;
      }, 28);
    } else if (activeHtmlAudio) {
      try { activeHtmlAudio.pause(); } catch (_) {}   /* currentTime preserved */
    }
  }

  /* False alarm (short cough locally, or server verdict accepted=false): resume the EXACT position. */
  function resumeTtsAfterFalseBargeIn(statusText) {
    const wasProvisional = provisionalBarge;
    const prevState = provisionalPrevState;
    clearProvisional();
    clearTimeout(pauseStopTimer);
    pauseStopTimer = null;
    if (typeof meterHeard !== 'undefined' && meterHeard && statusText) meterHeard.textContent = statusText;
    if (!wasProvisional && !ttsPaused) return;
    ttsPaused = false;
    if (utteranceActive) {
      /* Safety-timer recovery mid-capture (server lost): the paused turn is unrecoverable — drop it cleanly. */
      stopTtsPlayback();
      return;
    }
    const ctx = audioCtx;
    if (activeSrc && activeBuf && ctx) {
      /* Resumed inside the fade window: the source never stopped — just ramp the gain back up. */
      rampTtsGain(1.0);
      ttsPlaying = true;
      setState('speaking');
      syncUiLabels();
      return;
    }
    if (activeBuf && ctx && !activeSrc) {
      try {
        if (ctx.state === 'suspended') ctx.resume().catch(() => {});
        rampTtsGain(1.0);
        const off = Math.max(0, Math.min(activeBufOffset, activeBuf.duration - 0.01));
        startBufSource(ctx, activeBuf, off);
        ttsPlaying = true;
        setState('speaking');
        syncUiLabels();
        return;
      } catch (_) {}
    }
    if (activeHtmlAudio) {
      try { activeHtmlAudio.play().catch(() => {}); } catch (_) {}
      ttsPlaying = true;
      setState('speaking');
      syncUiLabels();
      return;
    }
    activeBuf = null;
    activeBufOffset = 0;
    if (prevState === 'speaking' || prevState === 'thinking') setState(prevState);
    pumpTtsQueue();   /* drains any tts_audio buffered while provisional */
    syncUiLabels();
  }

  /* Server accepted the interruption: discard the paused audio + queued chunks for good. */
  function commitBargeIn() {
    clearProvisional();
    stopTtsPlayback();
  }

  async function decodeAudioChunk(b64) {
    const ctx = ensureCtx();
    if (!ctx) return null;
    try {
      if (ctx.state === 'suspended') await ctx.resume();
      const bin = atob(b64);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      return await ctx.decodeAudioData(bytes.buffer.slice(0));
    } catch (_) {
      return null;
    }
  }

  async function pumpTtsQueue() {
    if (ttsPlaying || utteranceActive || ttsPaused) return;
    if (!ttsQueue.length) {
      if (ttsStreamEnded && turnBusy) {
        finishServerTurn(220);
      } else if (ttsStreamEnded && state === 'speaking') {
        setState('idle');
        syncUiLabels();
      }
      return;
    }

    ttsPlaying = true;
    const item = ttsQueue.shift();
    if (item.gen && item.gen < activeTtsGen) {
      ttsPlaying = false;
      pumpTtsQueue();
      return;
    }

    setState('speaking');
    syncUiLabels();

    const audioBuf = await item.bufPromise;
    if (item.gen && item.gen < activeTtsGen) {
      ttsPlaying = false;
      pumpTtsQueue();
      return;
    }
    if (ttsPaused || utteranceActive) {
      ttsPlaying = false;
      /* Provisional pause hit mid-decode: keep the chunk at the queue head for resume (or commit discard). */
      if (ttsPaused) ttsQueue.unshift(item);
      return;
    }

    const ctx = ensureCtx();
    if (ctx && audioBuf) {
      try {
        if (ctx.state === 'suspended') await ctx.resume();
        startBufSource(ctx, audioBuf, 0);
        return;
      } catch (_) {}
    }

    try {
      const a = new Audio(`data:${item.mime};base64,${item.b64}`);
      a.playsInline = true;
      activeHtmlAudio = a;
      a.onended = () => {
        if (activeHtmlAudio === a) activeHtmlAudio = null;
        ttsPlaying = false;
        if (!ttsPaused) pumpTtsQueue();
      };
      a.onerror = () => {
        if (activeHtmlAudio === a) activeHtmlAudio = null;
        ttsPlaying = false;
        if (!ttsPaused) pumpTtsQueue();
      };
      await a.play();
    } catch (_) {
      ttsPlaying = false;
      pumpTtsQueue();
    }
  }

  function playTts(msg) {
    if (typeof voiceOn !== 'undefined' && !voiceOn) return;
    if (utteranceActive && !provisionalBarge) return;
    const b64 = msg && msg.audio_b64;
    const mime = (msg && msg.mime) || 'audio/wav';
    if (!b64) return;

    const gen = Number(msg.generation || 0);
    if (gen && gen < activeTtsGen) return;
    if (gen && gen > activeTtsGen) {
      /* A newer server generation supersedes any provisional pause on the old one. */
      clearProvisional();
      ttsPaused = false;
      activeBuf = null;
      activeBufOffset = 0;
      clearTimeout(pauseStopTimer);
      pauseStopTimer = null;
      ttsQueue = [];
      ttsPlaying = false;
      if (activeSrc) { try { activeSrc.onended = null; activeSrc.stop(); } catch (_) {} activeSrc = null; }
      if (activeHtmlAudio) { try { activeHtmlAudio.onended = null; activeHtmlAudio.pause(); activeHtmlAudio.src = ''; } catch (_) {} activeHtmlAudio = null; }
      activeTtsGen = gen;
      ttsStreamEnded = false;
    } else if (!gen) {
      ttsStreamEnded = false;
    }

    markTurnBusy();
    ttsQueue.push({ gen, b64, mime, bufPromise: decodeAudioChunk(b64) });
    /* While provisional, chunks are buffered but NEVER played: resume drains them, commit discards them. */
    if (!provisionalBarge) pumpTtsQueue();
  }

  function onTtsDone(msg) {
    const gen = Number((msg && msg.generation) || 0);
    if (gen && gen < activeTtsGen) return;
    if (gen && gen > activeTtsGen) activeTtsGen = gen;
    ttsStreamEnded = true;
    if (!ttsPlaying && ttsQueue.length === 0) {
      finishServerTurn(msg && msg.count ? 220 : 120);
    }
  }

  function resampleInt16(floatChunks, fromRate, toRate) {
    let len = 0;
    for (const c of floatChunks) len += c.length;
    const merged = new Float32Array(len);
    let off = 0;
    for (const c of floatChunks) { merged.set(c, off); off += c.length; }
    if (fromRate === toRate) {
      const out = new Int16Array(merged.length);
      for (let i = 0; i < merged.length; i++) {
        out[i] = Math.max(-1, Math.min(1, merged[i])) * 32767;
      }
      return out;
    }
    const outLen = Math.floor(merged.length * toRate / fromRate);
    const out = new Int16Array(outLen);
    for (let i = 0; i < outLen; i++) {
      const pos = i * fromRate / toRate;
      const i0 = Math.floor(pos);
      const i1 = Math.min(i0 + 1, merged.length - 1);
      const frac = pos - i0;
      const sample = merged[i0] * (1 - frac) + merged[i1] * frac;
      out[i] = Math.max(-1, Math.min(1, sample)) * 32767;
    }
    return out;
  }

  function int16ToBase64(int16) {
    const bytes = new Uint8Array(int16.buffer);
    let bin = '';
    const STEP = 8192;
    for (let i = 0; i < bytes.length; i += STEP) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + STEP));
    }
    return btoa(bin);
  }

  function cleanupStream() {
    if (recAnalyser) { try { recAnalyser.disconnect(); } catch (_) {} recAnalyser = null; }
    if (recNode) { try { recNode.disconnect(); } catch (_) {} recNode = null; }
    if (recSource) { try { recSource.disconnect(); } catch (_) {} recSource = null; }
    if (recStream) {
      try { recStream.getTracks().forEach(t => t.stop()); } catch (_) {}
      recStream = null;
    }
  }

  function flushUtterance() {
    const captured = utteranceChunks;
    const voicedMs = speechMs;
    const wasProvisional = provisionalBarge;
    resetVadBuffers();
    if (typeof meter === 'function') meter(0, 0);
    syncUiLabels();

    if (!captured.length || voicedMs < MIN_SPEECH_MS) {
      /* Brief cough / knock during a provisional pause: instant local resume, zero network traffic. */
      if (wasProvisional) {
        resumeTtsAfterFalseBargeIn('已忽略短暂杂音，继续播报');
        return;
      }
      if (state === 'listening') setState('idle');
      syncUiLabels();
      return;
    }
    const pcm16 = resampleInt16(captured, recRate, 16000);
    if (pcm16.length < 2800) {
      if (wasProvisional) {
        resumeTtsAfterFalseBargeIn('已忽略短暂杂音，继续播报');
        return;
      }
      if (state === 'listening') setState('idle');
      syncUiLabels();
      return;
    }
    if (wasProvisional) {
      /* Real suspected speech: ask the server to verify WITHOUT having cancelled anything yet. */
      sleepDeadline = performance.now() + AUTO_SLEEP_MS;
      const sent = liveSend({
        type: 'voice_audio',
        audio_b64: int16ToBase64(pcm16),
        sample_rate: 16000,
        continuous: true,
        sleeping: false,
        provisional_barge: true,
        barge_mode: getBargeMode(),
        target_gen: provisionalTargetGen,
      });
      if (!sent) {
        resumeTtsAfterFalseBargeIn('语音服务未连接，继续播报');
        return;
      }
      clearTimeout(provisionalTimer);
      provisionalTimer = setTimeout(() => {
        if (provisionalBarge) resumeTtsAfterFalseBargeIn('已过滤环境杂音，继续播报');
      }, PROVISIONAL_VERDICT_MS);
      return;
    }
    const sleepingNow = voiceSleeping && !enrollingVoice;
    if (!sleepingNow) {
      sleepDeadline = performance.now() + AUTO_SLEEP_MS;
      markTurnBusy();
      ttsStreamEnded = false;
      if (!enrollingVoice) {
        openTalk();
        sub.innerHTML = '<span class="who you">YOU</span><span style="color:var(--ink-2)">正在识别语音…</span>';
        setState('thinking');
      }
    }
    syncUiLabels();
    if (!liveSend({ type: 'voice_audio', audio_b64: int16ToBase64(pcm16), sample_rate: 16000, continuous: true, sleeping: sleepingNow })) {
      if (!sleepingNow) {
        finishServerTurn(100);
        sub.innerHTML = '<span class="who">JARVIS</span>语音服务暂未连接，请稍候重试。';
      }
    }
  }

  function stopContinuousListen(flushPending = false, manualMute = false) {
    if (manualMute) {
      userMuted = true;
      try { localStorage.setItem('jarvis_mic_muted', '1'); } catch (_) {}
      releaseScreenWakeLock();
    }
    if (!continuous && !recStream && !hostMicFallback) {
      syncUiLabels();
      return;
    }
    if (flushPending && utteranceActive && speechMs >= 380) {
      flushUtterance();
    } else {
      resetVadBuffers();
      if (state === 'listening') setState('idle');
    }
    if (hostMicFallback) {
      hostMicFallback = false;
      try { liveSend({ type: 'host_mic_toggle', enable: false }); } catch (_) {}
    }
    continuous = false;
    utteranceActive = false;
    clearTimeout(turnBusyTimer);
    turnBusy = false;
    if (typeof meter === 'function') meter(0, 0);
    cleanupStream();
    syncUiLabels();
  }

  async function startContinuousListen(opts = {}) {
    if (continuous || startingMic) return;
    startingMic = true;
    const isAuto = !!opts.auto;
    const keepSleep = !!opts.keepSleep;
    unlockAudio();
    if (!isAuto && (ttsPlaying || ttsQueue.length || activeSrc || activeHtmlAudio || provisionalBarge || state === 'speaking')) {
      clearProvisional();
      stopTtsPlayback();
      liveSend({ type: 'voice_barge_in' });
    }
    if (!window.isSecureContext || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      startingMic = false;
      if (!isAuto) {
        openTalk();
        sub.innerHTML = '<div class="sub-box"><span class="sub-en"><span class="who">JARVIS</span>浏览器安全策略要求话筒录音必须使用 <b>HTTPS</b> 或本机 <b>localhost</b>：开源版可开启 <b>ATLAS_TLS_SELF_SIGNED=1</b>（或运行 <b>bash install.sh --https</b>）后用 <b>https://</b> 打开，或使用本机 <b>http://localhost:' + escapeHtml(location.port || '8109') + '/hud/</b>、HTTPS 域名即可录音对话。</span></div>';
        scheduleClose(8000);
      }
      return;
    }
    try {
      try {
        recStream = await navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true }
        });
      } catch (firstErr) {
        const fn = String((firstErr && firstErr.name) || '');
        if (fn === 'OverconstrainedError' || fn === 'NotFoundError' || fn === 'DevicesNotFoundError') {
          recStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        } else {
          throw firstErr;
        }
      }
      hostMicFallback = false;
      delete document.body.dataset.micError;
    } catch (err) {
      startingMic = false;
      const errName = String((err && err.name) || 'err');
      const errMsg = String((err && err.message) || '');
      document.body.dataset.micError = errName;
      const isNoDevice = (
        errName === 'NotFoundError' ||
        errName === 'DevicesNotFoundError' ||
        /device not found|requested device not found/i.test(errMsg)
      );
      if (isNoDevice && !isAuto) {
        /* Browser PC has no local recording device (e.g. RDP without mic redirection):
           still glide smoothly into centered flowing-aurora mic-solo mode AND ask the server
           to listen via its host USB microphone if available! */
        hostMicFallback = true;
        userMuted = false;
        try { localStorage.setItem('jarvis_mic_muted', '0'); } catch (_) {}
        voiceSleeping = false;
        sleepDeadline = 0;
        continuous = true;
        syncUiLabels();
        const sent = liveSend({ type: 'host_mic_toggle', enable: true });
        openTalk();
        sub.innerHTML = sent
          ? '<span class="who">JARVIS</span>当前电脑未检测到麦克风（远程桌面需开启「录制音频」），正在切换主机麦克风监听…'
          : '<span class="who">JARVIS</span>当前电脑未检测到麦克风设备（远程桌面请开启「录制音频」；再点话筒还原输入框）';
        scheduleClose(5200);
        return;
      }
      if (!isAuto) {
        openTalk();
        const friendly = (errName === 'NotAllowedError' || errName === 'PermissionDeniedError')
          ? '浏览器麦克风权限被拒绝，请点击地址栏左侧图标允许麦克风访问'
          : ('麦克风暂时不可用：' + escapeHtml(errMsg || '请检查系统音频输入设备'));
        sub.innerHTML = '<span class="who">JARVIS</span>' + friendly;
        scheduleClose(6000);
      }
      return;
    }
    startingMic = false;
    userMuted = false;
    try { localStorage.setItem('jarvis_mic_muted', '0'); } catch (_) {}
    requestScreenWakeLock();

    recStream.getAudioTracks().forEach(track => {
      track.addEventListener('ended', () => {
        if (continuous) {
          const wasSleeping = voiceSleeping;
          stopContinuousListen(false, false);
          /* On mobile OS interruptions (incoming call / brief background), auto-recover mic when visible! */
          if (!userMuted && !document.hidden) {
            setTimeout(() => {
              if (!userMuted && !continuous && !document.hidden) {
                startContinuousListen({ auto: true, keepSleep: wasSleeping });
              }
            }, 800);
          }
        }
      });
    });

    const ctx = ensureCtx();
    if (ctx.state === 'suspended') { try { await ctx.resume(); } catch (_) {} }
    recRate = ctx.sampleRate || 48000;
    noiseFloor = 0.0045;
    resetVadBuffers();
    turnBusy = false;
    cooldownUntil = performance.now() + 150;
    continuous = true;
    if (keepSleep) {
      enterVoiceSleep();
    } else {
      armAutoSleep(AUTO_SLEEP_MS);
    }

    if (!enrollingVoice && !isAuto) {
      openTalk();
      sub.innerHTML = '<span class="who">JARVIS</span>免提唤醒已开启：沉睡后无需再点话筒，直接喊「贾维斯」即可随时唤醒。';
      scheduleClose(3800);
    }

    const maxPreRollSamples = Math.ceil((recRate * PRE_ROLL_MS) / 1000);
    recSource = ctx.createMediaStreamSource(recStream);
    recNode = ctx.createScriptProcessor(2048, 1, 1);
    recNode.onaudioprocess = e => {
      if (!continuous) return;

      const inputBuf = e.inputBuffer.getChannelData(0);
      const copy = new Float32Array(inputBuf);
      let sum = 0;
      for (let i = 0; i < copy.length; i++) sum += copy[i] * copy[i];
      const rms = Math.sqrt(sum / copy.length);
      liveMicRms = liveMicRms * 0.65 + rms * 0.35;
      const frameMs = (copy.length / recRate) * 1000;

      // Always keep rolling pre-roll so barge-in never clips the first syllable!
      if (!utteranceActive) {
        preRoll.push(copy);
        preRollSamples += copy.length;
        while (preRollSamples > maxPreRollSamples && preRoll.length > 1) {
          preRollSamples -= preRoll.shift().length;
        }
      }

      const jarvisBusyOrSpeaking = (
        turnBusy || ttsPlaying || ttsQueue.length > 0 || activeSrc || activeHtmlAudio || state === 'speaking' || state === 'thinking'
      );

      /* Awaiting the server's barge_verdict: keep pre-roll rolling, never start a second capture. */
      if (!utteranceActive && provisionalBarge) {
        if (typeof meter === 'function') meter(Math.min(0.3, rms * 2), 0.05);
        return;
      }

      // Full-duplex Smart Barge-In while Jarvis is speaking or thinking: acoustic gate + provisional ducking!
      if (!utteranceActive && jarvisBusyOrSpeaking) {
        const speakerPlaying = !!(ttsPlaying || activeSrc || activeHtmlAudio || state === 'speaking');
        const playRms = speakerPlaying ? currentPlaybackRms() : 0;
        const bargeTh = speakerPlaying
          ? Math.max(0.024, noiseFloor * 3.6, playRms * 0.24)
          : Math.max(0.014, noiseFloor * 2.9);
        const needMs = speakerPlaying ? BARGE_IN_SPEAKING_MS : BARGE_IN_THINKING_MS;

        if (rms >= bargeTh && isSpeechLikeFrame(copy, recAnalyser, recRate)) {
          bargeOnsetMs += frameMs;
          if (typeof meter === 'function') meter(Math.min(1, rms * 5), 0.55);
          if (bargeOnsetMs >= needMs) {
            // Provisional Soft-Pause: duck playback instantly but KEEP ttsQueue / activeTtsGen / turnBusy.
            // The server verifies voiceprint + transcript + mode; only barge_verdict(accepted) commits.
            pauseTtsForBargeIn();
            provisionalBarge = true;
            provisionalTargetGen = activeTtsGen;
            provisionalPrevState = state;
            provisionalPrevSubHtml = sub.innerHTML;
            clearTimeout(provisionalTimer);
            provisionalTimer = setTimeout(() => {
              if (provisionalBarge) resumeTtsAfterFalseBargeIn('已过滤环境杂音，继续播报');
            }, PROVISIONAL_VERDICT_MS);

            utteranceActive = true;
            utteranceChunks = preRoll.slice();
            preRoll = [];
            preRollSamples = 0;
            speechMs = bargeOnsetMs;
            bargeOnsetMs = 0;
            onsetMs = 0;
            silenceMs = 0;
            utteranceMs = speechMs;
            /* Subtle non-destructive status: the visible JARVIS caption stays untouched. */
            if (typeof meterHeard !== 'undefined' && meterHeard) meterHeard.textContent = '检测到声音，正在确认…';
            syncUiLabels();
          }
        } else {
          bargeOnsetMs = Math.max(0, bargeOnsetMs - frameMs * 0.6);
          if (typeof meter === 'function') meter(Math.min(0.3, rms * 2), 0.05);
        }
        return;
      }

      if (!utteranceActive && performance.now() < cooldownUntil) {
        if (typeof meter === 'function') meter(0, 0);
        return;
      }

      const startTh = Math.max(0.0115, noiseFloor * 2.7);
      const keepTh = Math.max(0.0085, noiseFloor * 1.9);

      if (!utteranceActive) {
        if (rms >= startTh) {
          onsetMs += frameMs;
          if (typeof meter === 'function') meter(Math.min(1, rms * 6), 0.45);
          if (onsetMs >= ONSET_CONFIRM_MS) {
            utteranceActive = true;
            utteranceChunks = preRoll.slice();
            preRoll = [];
            preRollSamples = 0;
            speechMs = onsetMs;
            silenceMs = 0;
            utteranceMs = speechMs;
            if (!voiceSleeping || enrollingVoice) {
              sleepDeadline = performance.now() + AUTO_SLEEP_MS;
              if (!enrollingVoice) {
                openTalk();
                sub.innerHTML = '<span class="who you">YOU</span><span style="color:var(--ink-2)">正在听你说话…</span>';
                setState('listening');
              }
            }
            syncUiLabels();
          }
        } else {
          onsetMs = Math.max(0, onsetMs - frameMs * 0.5);
          noiseFloor = Math.max(0.002, Math.min(0.022, noiseFloor * 0.96 + rms * 0.04));
          if (typeof meter === 'function') meter(Math.min(1, rms * 4), 0.08);
        }
        return;
      }

      utteranceChunks.push(copy);
      utteranceMs += frameMs;
      if (typeof meter === 'function') meter(Math.min(1, rms * 6), 0.8);

      if (rms >= keepTh) {
        speechMs += frameMs;
        silenceMs = 0;
      } else {
        silenceMs += frameMs;
        if (silenceMs >= SILENCE_CUTOFF_MS) {
          flushUtterance();
          return;
        }
      }
      if (utteranceMs >= MAX_UTTERANCE_MS) {
        flushUtterance();
      }
    };
    recSource.connect(recNode);
    recNode.connect(ctx.destination);
    /* Speech-band analyser branches off the same source; recSource -> recNode stays identical. */
    try {
      recAnalyser = ctx.createAnalyser();
      recAnalyser.fftSize = 512;
      recAnalyser.smoothingTimeConstant = 0.2;
      recFreqBuf = new Uint8Array(recAnalyser.frequencyBinCount);
      recSource.connect(recAnalyser);
    } catch (_) {
      recAnalyser = null;
    }
  }

  function toggleWebMic() {
    unlockAudio();
    if (continuous) {
      if (ttsPlaying || ttsQueue.length > 0 || activeSrc || activeHtmlAudio || provisionalBarge || state === 'speaking') {
        clearProvisional();
        stopTtsPlayback();
        liveSend({ type: 'voice_barge_in' });
      }
      stopContinuousListen(true, true);
      openTalk();
      sub.innerHTML = '<span class="who">JARVIS</span>长监听已关闭，输入框已还原。';
      scheduleClose(2400);
    } else {
      userMuted = false;
      try { localStorage.setItem('jarvis_mic_muted', '0'); } catch (_) {}
      wakeFromSleep();
      startContinuousListen({ auto: false });
    }
  }

  ['#mic', '#btnMic'].forEach(sel => {
    const b = document.querySelector(sel);
    if (!b) return;
    b.addEventListener('click', e => {
      e.preventDefault();
      e.stopImmediatePropagation();
      toggleWebMic();
    }, true);
  });

  function wakeOrArmMic() {
    unlockAudio();
    if (ttsPlaying || ttsQueue.length > 0 || activeSrc || activeHtmlAudio || provisionalBarge || state === 'speaking') {
      clearProvisional();
      stopTtsPlayback();
      liveSend({ type: 'voice_barge_in' });
      finishServerTurn(150);
    }
    wakeFromSleep();
    if (!userMuted && !continuous && !startingMic) {
      startContinuousListen({ auto: true, keepSleep: false });
    }
  }

  // Microphone capture starts only from an explicit voice action.
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && !userMuted) {
      requestScreenWakeLock();
      if (continuous && audioCtx && audioCtx.state === 'suspended') {
        audioCtx.resume().catch(() => {});
      }
    }
  });
  addEventListener('keydown', e => {
    if (e.key === 'Escape') {
      /* Escape = 100% intentional hard interrupt (live.js also sends `interrupt`); never provisional. */
      if (provisionalBarge) clearProvisional();
      if (ttsPlaying || ttsQueue.length > 0 || activeSrc || activeHtmlAudio || ttsPaused) stopTtsPlayback();
    }
  }, true);

  /* 10-Second Voice Inactivity Watchdog + Mobile AudioContext Keepalive */
  setInterval(() => {
    if (continuous && !document.hidden && audioCtx && audioCtx.state === 'suspended') {
      audioCtx.resume().catch(() => {});
    }
    const typingNow = !!(input && document.activeElement === input && input.value.trim().length > 0);
    const modalBusy = !!(window.BW && window.BW.open) || enrollingVoice;
    const activeTurn = utteranceActive || turnBusy || ttsPlaying || ttsQueue.length > 0 || activeSrc || activeHtmlAudio || state === 'thinking' || state === 'speaking';
    if (modalBusy || activeTurn || typingNow) {
      if (!voiceSleeping) sleepDeadline = performance.now() + AUTO_SLEEP_MS;
      syncUiLabels();
      return;
    }
    if (!voiceSleeping && sleepDeadline > 0) {
      if (performance.now() >= sleepDeadline) {
        enterVoiceSleep();
      } else if (continuous) {
        syncUiLabels();
      }
    }
  }, 250);

  if (input) {
    input.addEventListener('input', () => { wakeFromSleep(); });
    input.addEventListener('focus', () => { wakeFromSleep(); });
  }
  const stg = document.getElementById('stage');
  if (stg) {
    stg.addEventListener('click', () => { if (voiceSleeping) wakeFromSleep(); });
  }

  /* Layer-3: compact anti-noise barge-in level toggle inside the + popover (persisted per browser). */
  function syncBargeLabel() {
    const lbl = document.getElementById('barBargeLabel');
    if (lbl) lbl.textContent = bargeMode === 'strict' ? '强抗噪' : '智能防杂音';
    const pill = document.getElementById('barBargeMode');
    if (pill) pill.classList.toggle('strict', bargeMode === 'strict');
  }
  const barBarge = document.getElementById('barBargeMode');
  if (barBarge) barBarge.addEventListener('click', () => {
    bargeMode = bargeMode === 'strict' ? 'smart' : 'strict';
    try { localStorage.setItem('atlas_barge_mode', bargeMode); } catch (_) {}
    syncBargeLabel();
    if (typeof meterHeard !== 'undefined' && meterHeard) {
      meterHeard.textContent = bargeMode === 'strict'
        ? '强抗噪：喊「贾维斯」或说「停一下」才能打断'
        : '智能防杂音：咳嗽、关门等杂音不会打断播报';
    }
  });
  syncBargeLabel();

  syncUiLabels();

  window.hudUnlockAudio = unlockAudio;
  window.hudPlayTts = playTts;
  window.hudOnTtsDone = onTtsDone;
  window.hudStopTts = stopTtsPlayback;
  window.hudGetBargeMode = getBargeMode;
  window.hudOnBargeVerdict = (m) => {
    if (!provisionalBarge) return;   /* stale verdict after safety-timer / manual recovery */
    if (m && m.accepted === false) {
      const reason = String(m.reason || '');
      resumeTtsAfterFalseBargeIn(
        reason === 'not_owner' ? '非主人声音，已忽略并继续播报'
          : reason === 'need_keyword' ? '抗噪模式：喊「贾维斯」或说「停一下」可打断'
            : '已过滤环境杂音，继续播报'
      );
      return;
    }
    if (m && m.accepted === true) {
      commitBargeIn();
      if (m.stop_only) {
        /* Pure stop command: the server already cancelled; settle the UI without a new turn. */
        clearTimeout(turnBusyTimer);
        turnBusy = false;
        ttsStreamEnded = true;
        setState('idle');
        syncUiLabels();
      }
    }
  };
  window.hudToggleWebMic = toggleWebMic;
  window.hudWakeOrArmMic = wakeOrArmMic;
  window.hudStopWebMic = stopContinuousListen;
  window.hudIsWebRec = () => continuous;
  window.hudIsCapturingSpeech = () => utteranceActive;
  window.hudWakeUp = wakeFromSleep;
  window.hudEnterSleep = enterVoiceSleep;
  window.hudSetEnrolling = (on) => {
    enrollingVoice = !!on;
    if (enrollingVoice) wakeFromSleep();
    else armAutoSleep(AUTO_SLEEP_MS);
  };
  window.hudEnsureMicForEnroll = () => {
    wakeFromSleep();
    if (!continuous) startContinuousListen();
  };
  window.hudOnHostMicStatus = (m) => {
    if (!hostMicFallback || !continuous) return;
    openTalk();
    if (m && m.active) {
      sub.innerHTML = '<span class="who">JARVIS</span>当前电脑无麦克风，已启用主机麦克风常驻监听（再点话筒还原输入框）';
    } else {
      sub.innerHTML = '<span class="who">JARVIS</span>当前电脑未接麦克风（远程桌面请在连接设置勾选「录制音频」；再点话筒还原输入框）';
    }
    scheduleClose(4800);
  };
  window.hudOnHostMicLevel = (m) => {
    if (!hostMicFallback || !continuous) return;
    utteranceActive = !!(m && m.speaking);
    liveMicRms = Number((m && m.rms) || 0);
    syncUiLabels();
  };
  window.hudOnWakeAck = (m) => {
    if (m && m.woke) {
      wakeFromSleep();
      markTurnBusy();
      openTalk();
    }
  };
  window.hudVoiceState = () => ({
    continuous,
    sleeping: voiceSleeping,
    enrolling: enrollingVoice,
    sleepLeftMs: voiceSleeping ? 0 : Math.max(0, Math.round(sleepDeadline - performance.now())),
  });
  window.hudGetVoiceBands = () => {
    if (ttsPlaying && ttsAnalyser && ttsFreqBuf && activeSrc) {
      try {
        ttsAnalyser.getByteFrequencyData(ttsFreqBuf);
        let low = 0, mid = 0, high = 0;
        for (let i = 1; i <= 10; i++) low += ttsFreqBuf[i];
        for (let i = 11; i <= 38; i++) mid += ttsFreqBuf[i];
        for (let i = 39; i <= 96; i++) high += ttsFreqBuf[i];
        return {
          low: Math.min(1, low / (10 * 210)),
          mid: Math.min(1, mid / (28 * 185)),
          high: Math.min(1, high / (58 * 150)),
          mic: Math.min(1, liveMicRms * 12),
        };
      } catch (_) {}
    }
    return {
      low: 0,
      mid: 0,
      high: 0,
      mic: continuous ? Math.min(1, liveMicRms * 14) : 0,
    };
  };
  window.hudOnServerIdle = () => {
    if (utteranceActive) return;
    if (!ttsPlaying && ttsQueue.length === 0 && !activeSrc && !activeHtmlAudio && turnBusy) {
      finishServerTurn(150);
    } else if (window.hudSyncMobileState) {
      window.hudSyncMobileState();
    }
  };
})();
