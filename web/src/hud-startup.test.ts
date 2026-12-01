import {expect, it, vi} from 'vitest';
import {readFileSync} from 'node:fs';
import {createContext, runInContext} from 'node:vm';
// @ts-expect-error The HUD vendors Three.js without TypeScript declarations.
import * as THREE from '../../hud/vendor/three/build/three.module.js';

function boot(graphics: boolean) {
  const html = readFileSync('../hud/index.html', 'utf8');
  document.body.className = 'clean-hud';
  document.body.innerHTML = html.split('<body class="clean-hud">')[1].split('</body>')[0];
  const stage = document.querySelector('canvas')!;
  Object.defineProperties(stage, {clientWidth: {value: 1000}, clientHeight: {value: 700}});
  const composerCreated = vi.fn();
  class Renderer {
    constructor() { if (!graphics) throw new Error('WebGL unavailable'); }
    setPixelRatio() {}
    setClearColor() {}
    setSize() {}
  }
  class Composer {
    constructor() { composerCreated(); }
    addPass() {}
    setSize() {}
  }
  const context = createContext({
    THREE: {...THREE, WebGLRenderer: Renderer}, window: {}, document,
    innerWidth: 1000, innerHeight: 700, devicePixelRatio: 1,
    matchMedia: () => ({matches: false}), addEventListener() {},
    EffectComposer: Composer, RenderPass: class {}, OutputPass: class {},
    UnrealBloomPass: class {strength = 0.4;},
    setTimeout() { return 0; }, setInterval() { return 0; }, liveSend() { return false; },
    console: {warn: vi.fn()},
  });
  for (const file of ['core.js', 'render.js']) {
    runInContext(readFileSync('../hud/js/' + file, 'utf8'), context);
  }
  return {context, composerCreated};
}

it.each([true, false])('initializes the shared UI when WebGL availability is %s', graphics => {
  const {context, composerCreated} = boot(graphics);
  expect(context.window.HUD_GRAPHICS_AVAILABLE).toBe(graphics);
  expect(runInContext('U.uGain.value', context)).toBe(1);
  expect(composerCreated).toHaveBeenCalledTimes(graphics ? 1 : 0);
  expect(document.querySelector<HTMLElement>('#graphicsFallback')!.hidden).toBe(graphics);
  expect(document.body.classList.contains('graphics-limited')).toBe(!graphics);
});

it('excludes a closed brain window from interaction and restores the opener on close', () => {
  const {context} = boot(false);
  runInContext(readFileSync('../hud/js/brain-window.js', 'utf8'), context);
  const brain = document.querySelector<HTMLElement>('#brainWin')!;
  const dock = document.querySelector<HTMLElement>('.bottom')!;
  const opener = document.querySelector<HTMLButtonElement>('#btnBrain')!;
  expect(brain.inert).toBe(true);
  opener.focus();
  runInContext('brainOpen()', context);
  expect(brain.inert).toBe(false);
  expect(dock.inert).toBe(true);
  expect(document.activeElement?.id).toBe('bwIn');
  runInContext('brainClose()', context);
  expect(brain.inert).toBe(true);
  expect(dock.inert).toBe(false);
  expect(document.activeElement).toBe(opener);
});
