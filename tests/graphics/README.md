# Optional HUD graphics regression

These checks compile the actual shipped halo vertex shaders and read their output
through OpenGL transform feedback. They catch a locally collapsed ribbon or a
reversed lobe even when the angular seam is continuous. They do not test browser
WebGL, postprocessing, or device performance.

Requirements: Node, `npm ci` in `web/`, Mesa EGL, and Python packages `pytest`,
`numpy`, `moderngl`. Missing graphics dependencies skip these optional tests.

```sh
python -m pytest tests/graphics/test_halo_morph.py
```

For a regression comparison, `ATLAS_HALO_SOURCE=/absolute/path/to/old-halo.js`
selects an older source file for the same checks.
