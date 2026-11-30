// Export the shipped materials without constructing a WebGLRenderer.
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import {fileURLToPath} from 'node:url';
import {createContext, runInContext} from 'node:vm';

const root = new URL('../../', import.meta.url);
const require = createRequire(new URL('web/package.json', root));
const {JSDOM} = require('jsdom');
const threeSource = readFileSync(new URL('hud/vendor/three/build/three.module.js', root));
const THREE = await import('data:text/javascript;base64,' + threeSource.toString('base64'));
const dom = new JSDOM('<body><canvas></canvas></body>');
const scene = new THREE.Scene();
const context = createContext({
  THREE, scene, document: dom.window.document, window: dom.window,
  canvas: dom.window.document.querySelector('canvas'), SKCORES: {}, small: false,
  U: {uPixel: {value: 1}},
  renderer: {setClearColor() {}},
});
runInContext(readFileSync(new URL('hud/js/cores/kit.js', root), 'utf8'), context);
runInContext(readFileSync(process.argv[2] || fileURLToPath(new URL('hud/js/cores/halo.js', root)), 'utf8'), context);
const core = context.SKCORES.halo();
const layers = [];
scene.traverse(object => {
  if (![911, 912].includes(object.renderOrder)) return;
  const {vertexShader, uniforms} = object.material;
  layers.push({order: object.renderOrder, vertex: vertexShader, uniforms: Object.fromEntries(
    Object.entries(uniforms).map(([key, {value}]) => [key, value?.toArray ? value.toArray() : value])
  )});
});
process.stdout.write(JSON.stringify(layers));
core.dispose();
