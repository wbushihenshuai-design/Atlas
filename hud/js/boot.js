// Loads three.js as a module, hands it to the HUD scripts on window, then runs them in order.
// The HUD scripts are classic scripts on purpose: they share one global scope, so each file can use what the
// files before it declared (the scene, the core, the skins...) without a bundler. Order matters.
import * as THREE from 'three';
import { EffectComposer } from 'three/addons/postprocessing/EffectComposer.js';
import { RenderPass } from 'three/addons/postprocessing/RenderPass.js';
import { UnrealBloomPass } from 'three/addons/postprocessing/UnrealBloomPass.js';
import { OutputPass } from 'three/addons/postprocessing/OutputPass.js';
Object.assign(window, { THREE, EffectComposer, RenderPass, UnrealBloomPass, OutputPass });
try {
  if (!matchMedia('(prefers-reduced-motion: reduce)').matches) {
    document.body.classList.add('cosmic-boot');
  }
} catch (_) {}
const PARTS = ['wechat-gate.js', 'core.js', 'nav.js', 'machine.js', 'render.js', 'hand.js', 'skins.js', 'cores/kit.js', 'cores/halo.js', 'cores/neural.js', 'cores/nebula.js', 'cores/ion.js', 'cores/works.js', 'cores/factory.js', 'cores/spider.js', 'cores/ops.js', 'skin-picker.js', 'demos.js', 'demo-mode.js', 'loop.js', 'panels.js', 'creator.js', 'interaction.js', 'subtitles.js', 'talk.js', 'live.js', 'web-voice.js', 'holo-lib.js', 'earth-migration.js', 'tour.js', 'brain-window.js', 'voiceprint.js', 'cosmic-fx.js', 'start.js'];
const CACHE_VER = '?v=tactile23';
for (const p of [...PARTS, 'onboard.js', 'memory-hub.js', 'browser-phone.js', 'music-player.js', 'wechat-qr-flow.js']) {
  const s = document.createElement('script');
  s.src = 'js/' + p + CACHE_VER; s.async = false;
  document.body.appendChild(s);
}
