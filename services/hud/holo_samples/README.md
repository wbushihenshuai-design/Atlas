# Machines that ship with Jarvis

Jarvis can take these apart as holograms ("拆解一台离心泵", "show me the centrifugal pump").
Each machine is a figure page (`.html`, parts and teardown order) plus its 3D point cloud (`.holo.json`).
Jarvis also looks in `~/.jarvis/holo/` and in the cloud-asset cache `data/holo_cache/`, so you can add
your own the same way; a file there with the same name wins over the one here.

The public repo bundles **one lightweight demo model** out of the box. The six high-precision models
are listed in `../holo_catalog.json` (`bundled: false`) and unlock for free after WeChat activation:
scan the live QR code in `/hud/` and follow the 「狮宝网络」 verified service account, then download
them per `openid` from `ATLAS_ASSET_HUB_URL` (sha256-verified, cached under `data/holo_cache/`).

| File | Machine | Source |
|---|---|---|
| `centrifugal-pump.*` | centrifugal pump (bundled demo) | made for Jarvis |
| `raptor-engine` (cloud) | Raptor 2 rocket engine | figure from the [anatomy](https://github.com/wheresryan22/anatomy) examples (MIT, © 2026 Ryan); point cloud made for Jarvis |
| `car-engine` (cloud) | inline-four turbo car engine | made for Jarvis |
| `gearbox` (cloud) | six-speed manual gearbox | made for Jarvis |
| `electric-motor` (cloud) | permanent-magnet motor | made for Jarvis |
| `gas-turbine` (cloud) | heavy-duty gas turbine | made for Jarvis |
| `aircraft-turbofan` (cloud) | high-bypass turbofan | made for Jarvis |
