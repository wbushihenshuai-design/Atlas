import {expect, it} from 'vitest';
import {readFileSync} from 'node:fs';
import {createContext, runInContext} from 'node:vm';
// @ts-expect-error The HUD ships its own untyped Three.js ES module.
import * as THREE from '../../hud/vendor/three/build/three.module.js';

it('keeps a shared, continuous angular phase through repeated state changes after a long session', () => {
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(38, 1, 0.1, 100);
  camera.position.z = 7.2;
  const canvas = document.createElement('canvas');
  const context = createContext({
    THREE, scene, camera, canvas, document, window, SKCORES: {}, small: true,
    U: {uPixel: {value: 1}, uVib: {value: 0}, uGain: {value: 1}},
    rotV: {x: 0, y: 0}, mouse: {x: 0, y: 0}, innerWidth: 800, innerHeight: 800,
    renderer: {setClearColor() {}}, orbits: {}, labelBox: {style: {}}, rainM: {}, rpM: {}, bloom: {},
    state: 'thinking',
  });
  runInContext(readFileSync('../hud/js/cores/kit.js', 'utf8'), context);
  runInContext(readFileSync('../hud/js/cores/halo.js', 'utf8'), context);
  const core = context.SKCORES.halo();
  const materials: Array<{uniforms: Record<string, {value: number}>}> = [];
  scene.traverse((object: {isPoints?: boolean; renderOrder?: number; material: typeof materials[number]}) => {
    if (object.isPoints && (object.renderOrder === 911 || object.renderOrder === 912)) materials.push(object.material);
  });
  expect(materials).toHaveLength(2);
  expect(materials[0].uniforms.uFlowPhase).toBe(materials[1].uniforms.uFlowPhase);
  const flow = materials[0].uniforms.uFlowPhase;
  const tau = Math.PI * 2;
  let last = flow.value;
  let wraps = 0;
  try {
    // 240s of thinking, then repeated transitions including residual speaking morph.
    for (const [state, frames] of [['thinking', 3000], ['idle', 30], ['listening', 30],
      ['speaking', 30], ['thinking', 30], ['idle', 30]] as const) {
      context.state = state;
      for (let i = 0; i < frames; i++) {
        core.frame(0.08);
        const step = (flow.value - last + tau) % tau;
        expect(Number.isFinite(flow.value)).toBe(true);
        expect(step).toBeGreaterThan(0);
        // A state change can change speed, but cannot re-scale accumulated angle.
        expect(step).toBeLessThan(0.084);
        if (flow.value < last) wraps++;
        last = flow.value;
      }
    }
    expect(wraps).toBeGreaterThan(30);
  } finally {
    core.dispose();
    document.getElementById('haloCenterMark')?.remove();
  }
});


it('runs Cosmic Genesis singularity implosion, fires ignition shockwave, and fast-forwards on skip', () => {
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(38, 1, 0.1, 100);
  camera.position.z = 7.2;
  const canvas = document.createElement('canvas');
  const winObj: Record<string, unknown> = { sessionStorage: { getItem: () => null } };
  const context = createContext({
    THREE, scene, camera, canvas, document, window: winObj, SKCORES: {}, small: true,
    U: {uPixel: {value: 1}, uVib: {value: 0}, uGain: {value: 1}},
    rotV: {x: 0, y: 0}, mouse: {x: 0.25, y: -0.15}, innerWidth: 1440, innerHeight: 900,
    renderer: {setClearColor() {}}, orbits: {}, labelBox: {style: {}}, rainM: {}, rpM: {}, bloom: {strength: 0.15},
    state: 'boot',
  });
  runInContext(readFileSync('../hud/js/cores/kit.js', 'utf8'), context);
  runInContext(readFileSync('../hud/js/cores/halo.js', 'utf8'), context);
  const core = context.SKCORES.halo();
  let ribMat: {uniforms: Record<string, {value: unknown}>} | null = null;
  scene.traverse((obj: {isPoints?: boolean; renderOrder?: number; material?: typeof ribMat}) => {
    if (obj.isPoints && obj.renderOrder === 912 && obj.material) ribMat = obj.material;
  });
  expect(ribMat).not.toBeNull();
  try {
    core.frame(0.05);
    const gStart = ribMat!.uniforms.uGenesis.value as number;
    expect(gStart).toBeGreaterThan(0.95);
    expect(ribMat!.uniforms.uPulse.value).toBe(0);

    // Advance past Act I singularity ignition (p >= 0.27 -> genesis <= 0.73)
    for (let i = 0; i < 12; i++) core.frame(0.06);
    const gMid = ribMat!.uniforms.uGenesis.value as number;
    expect(gMid).toBeLessThan(0.73);
    expect(ribMat!.uniforms.uPulse.value as number).toBeGreaterThan(0);
    expect(ribMat!.uniforms.uPulseAmp.value as number).toBeGreaterThan(0.8);

    // Trigger instant boot skip -> completes within ~0.25s
    (winObj.HUD_HALO_SKIP_BOOT as () => void)();
    for (let i = 0; i < 6; i++) core.frame(0.05);
    expect(ribMat!.uniforms.uGenesis.value).toBe(0);
  } finally {
    core.dispose();
    document.getElementById('haloCenterMark')?.remove();
  }
});
