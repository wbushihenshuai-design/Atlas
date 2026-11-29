# HUD & Hologram Assets Third-Party Attribution

The 3D Holographic HUD under `hud/` and teardown samples under `services/hud/holo_samples/`
are adapted from [`shitoudaidi/GDDXX-Jarvis`](https://github.com/shitoudaidi/GDDXX-Jarvis)
under **GPL-3.0** (matching this repository's `GPL-3.0-or-later` license).

## Bundled Components & Licenses (All Rights-Clean)

| Component | Path | License |
|---|---|---|
| GDDXX-Jarvis HUD scripts, 8 procedural 3D skins & demos | `hud/js/`, `hud/css/`, `hud/demos/` | GPL-3.0 |
| three.js r160 (`three.module.js` + postprocessing/shaders) | `hud/vendor/three/` | MIT (`hud/vendor/three/LICENSE`) |
| Saira, Michroma, JetBrains Mono (woff2 subsets) | `hud/vendor/fonts/` | SIL Open Font License 1.1 |
| Syncopate (woff2 subset) | `hud/vendor/fonts/` | Apache License 2.0 |
| Earth textures (NASA Blue Marble & Black Marble) | `hud/media/earth/` | Public Domain (`hud/media/earth/SOURCE.txt`) |
| Isometric engineering figures & `.holo.json` point clouds | `services/hud/holo_samples/` | MIT (`services/hud/holo_samples/README.md`) |

**Excluded by policy**: Community film-trained Piper voice models (`jarvis-high`) and
`openWakeWord` CC-BY-NC-SA weights are intentionally **not** bundled or downloaded.
