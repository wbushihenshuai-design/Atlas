# Cross-platform lightweight feasibility

Research date: 2026-11-24. Scope: official documentation/source review, not implementation or hardware acceptance. This is a proposal supplement to [G0](G0.md), not an amendment to its frozen contracts. No source/runtime changes, installations, browser launches, paid services, or remote operations were performed. Context7 was not exposed in this session; official pages and pinned source were read directly instead.

## Single recommendation

**Most recommended: a Go local core plus separate native desktop adapters, an optional pinned stable Wails shell reusing the React frontend, and an on-demand existing Chrome/Edge process controlled through CDP.** This avoids distributing Electron's additional Chromium/Node runtime and does not force browser automation or large speech models to stay resident. Keep existing HTTP/event contracts during incremental Go replacement; do not rewrite working capabilities in one cutover.

Use one local application with logical modules, not a mandatory fleet of always-running processes. Isolate untrusted execution and optional ML workers where a real trust boundary requires it. Remote orchestration should call an explicitly enrolled local agent; approval, microphone, capture, and desktop permissions belong to the device actually executing the action.

### What this saves—and what it does not

| Choice | Evidence | Consequence |
|---|---|---|
| Go + Wails + installed Chromium | Wails uses platform WebViews; chromedp is a Go CDP client. [Wails architecture](https://wails.io/concepts/architecture/), [chromedp](https://github.com/chromedp/chromedp) | Avoid shipping another general browser; still requires WebView runtimes, renderers, GPU resources, and a browser process when used. |
| Electron distribution | Electron embeds Chromium and Node.js. [Electron introduction](https://www.electronjs.org/docs/latest/) | Consistent bundled rendering and mature shell tooling, but a larger runtime/update surface; not the lightweight default. |
| Bundled Playwright runtime | Playwright normally requires version-matched browser binaries; it can also use installed Chrome/Edge channels. [Browser requirements](https://playwright.dev/docs/browsers) | Excellent optional test/compatibility worker, not inherently equivalent to shipping Electron. It need not ship all browsers, but its runtime/browser lifecycle still needs packaging. |

No numerical RAM, installer-size, or idle-power claim is justified by this review. Measure the whole process tree—including WebView, Chromium, GPU and voice workers—in identical idle, browser-active, and voice-active scenarios. Go does not make web rendering or inference free.

## Pin the actual stable Wails release

**The old “v2 stable, v3 alpha” assumption is now wrong.** Official [v3.0.0 announcement](https://wails.io/blog/wails-v3-released/) dates the release to 2026-10-26. The official [release API](https://api.github.com/repos/wailsapp/wails/releases/latest) returned `tag_name: v3.1.0`, `prerelease: false`, published `2026-11-01T11:57:27Z`; [v3.1.0 release](https://github.com/wailsapp/wails/releases/tag/v3.1.0) distinguishes stable weekly releases from `-nightly` previews and labels CGO-free macOS/Linux backends experimental. Pin `v3.1.0`, not `latest`, and avoid experimental backends for the initial baseline.

The pinned [installation documentation](https://github.com/wailsapp/wails/blob/v3.1.0/docs/mpress/content/quick-start/installation.md) requires Go 1.26+ for builds. Provision an isolated, pinned build toolchain only after approval; never overwrite a live/global runtime. Default Linux builds require GTK4/WebKitGTK 6.0; older supported distributions need the documented GTK3 opt-in. “Go binary” does not mean dependency-free GUI deployment or effortless cross-compilation.

### Tray, windows, transparency, click-through

Stable v3 provides [multiple windows](https://wails.io/features/windows/multiple/) and [system tray APIs](https://wails.io/features/menus/systray/), making it a viable optional shell rather than a reason to adopt Electron.

Important limits in the pinned [tray source documentation](https://github.com/wailsapp/wails/blob/v3.1.0/docs/mpress/content/features/menus/systray.md): Linux uses StatusNotifierItem; GNOME needs an extension, KDE/XFCE have their own integration, and double-click/hover support varies. A tray may simply not appear. Always retain an accessible ordinary window and quit/microphone-off controls.

The pinned [window options](https://github.com/wailsapp/wails/blob/v3.1.0/docs/mpress/content/features/windows/options.md) are more restrictive than generic feature advertising:

- `IgnoreMouseEvents` exists, but transparent pixels do not automatically mean click-through. Test the explicit input-region behaviour and an always-available recovery hotkey.
- Cross-platform `BackgroundType`: Windows transparent/translucent support is documented for Windows 11+; Linux is documented as solid-only. Separate Linux `WindowIsTranslucent` requires compositor support.
- macOS WebView transparency requires the `private_mac_apis` build opt-in; without it the WebView remains opaque. See [private-API disclosure](https://wails.io/guides/build/private-macos-apis/). Do not quietly depend on this for a public-API-only/App Store deliverable.
- Linux always-on-top depends on the window manager. A frameless window is not proof of floating-ball/desktop-overlay parity, especially on Wayland.

Therefore tray, floating ball, transparency, and input pass-through remain separate per-platform acceptance gates. Budget a small native overlay adapter where necessary; do not claim that vanilla Wails alone already satisfies them.

## Browser automation without profile damage

Use an application-owned persistent user-data directory; let the user log in there. **Never import, copy, share, unlock, or attach to a live personal browser profile.** Chrome's [official security change](https://developer.chrome.com/blog/remote-debugging-port) says Chrome 136+ ignores remote-debugging port/pipe flags against the default data directory; a non-standard `--user-data-dir` is required. This is a security boundary, not an obstacle to bypass.

Keep debugging local, do not expose unauthenticated CDP to the network, protect profile files as credentials, serialize profile ownership, and avoid terminating unrelated browser processes. Detect installed executable/version/policies and return actionable errors; do not silently install or replace the user's browser. Chrome is the reference target; validate Edge separately. Firefox/Safari integration is not necessary for this recommendation.

A separate visible, controllable Chrome window is the first milestone. A shell may later mirror the **same target/session** using [CDP Page screencast](https://chromedevtools.github.io/devtools-protocol/tot/Page/) and relay input, but this is not a truly embedded browser. IME, focus, popups, dialogs, downloads/uploads, scaling and accessibility need functional and visual proof before equivalence is counted. Playwright's [CDP attachment documentation](https://playwright.dev/docs/api/class-browsertype#browser-type-connect-over-cdp) explicitly calls it lower-fidelity than Playwright's own protocol; do not promise every Playwright feature through generic CDP.

## Native desktop capabilities and hard boundaries

| Platform | Viable adapter | Security and parity boundary |
|---|---|---|
| Windows | UI Automation for semantic controls; SendInput fallback; Windows.Graphics.Capture/DXGI for images | [SendInput](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-sendinput) can inject only into equal/lower-integrity applications. [UIAccess](https://learn.microsoft.com/en-us/windows/win32/winauto/uiauto-securityoverview) has signing, protected-install and assistive-technology restrictions; it is not a general assistant elevation workaround. Normal automation must not claim UAC/login/secure-desktop control. |
| macOS | AXUIElement Accessibility actions; native input where permitted; ScreenCaptureKit capture | [AX trust](https://developer.apple.com/documentation/applicationservices/1459186-axisprocesstrustedwithoptions) requires user authorization; prompting is asynchronous, not permission success. [Screen Recording](https://developer.apple.com/documentation/screencapturekit/capturing-screen-content-in-macos) is a separate permission; Apple's sample requires restart after granting it. Neither permission implies the other. |
| Linux X11 | AT-SPI semantic controls plus XTEST input and X11 capture | [AT-SPI](https://gnome.pages.gitlab.gnome.org/at-spi2-core/libatspi/index.html) depends on accessible application providers; [XTEST](https://xorg.freedesktop.org/releases/X11R7.7/doc/xextproto/xtest.html) supplies synthetic input, not robust semantic automation. Existing isolated Xvfb/desktop tests do not certify the user's physical desktop or Wayland. |
| Linux Wayland | xdg-desktop-portal RemoteDesktop + ScreenCast; PipeWire video; supported input/EIS path | [RemoteDesktop](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.RemoteDesktop.html) and [ScreenCast](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.ScreenCast.html) are session/consent-mediated and backend-dependent. Probe supported device/source types and versions. Restore tokens are not a universal permanent silent grant. X11 tools cannot be assumed to control native Wayland applications. |

Windows [capture picker](https://learn.microsoft.com/en-us/windows/apps/develop/media-authoring-processing/screen-capture) supplies secure selection UI and capture indicators. [DXGI duplication](https://learn.microsoft.com/en-us/windows/win32/api/dxgi1_2/nf-dxgi1_2-idxgioutput1-duplicateoutput) can return access-denied for secure desktops and session-disconnected errors. Treat refusal, protected/empty frames, lock, display changes and permission revocation as expected states, not reasons to weaken OS policy.

For macOS distribution, [Apple notarization requirements](https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution) include Developer ID signing, valid signatures for distributed executables, hardened runtime and timestamps. Sign native helpers consistently; plan signing resources explicitly, with no purchase assumed. Source review or CI compilation is not real-Mac permission, microphone, overlay, sleep/resume or signed-update acceptance.

## Shell, MCP and skills: isolation is not portable by declaration

A workspace path, command allowlist, approval dialog, process timeout, or Job Object is not by itself an OS sandbox. Windows [AppContainer](https://learn.microsoft.com/en-us/windows/win32/secauthz/appcontainer-isolation), Linux [Landlock](https://docs.kernel.org/userspace-api/landlock.html), and macOS [App Sandbox](https://developer.apple.com/documentation/security/app-sandbox) expose different resource models and restrictions; kernel versions, entitlements and application compatibility matter.

Implement a common policy vocabulary, but report the **actual backend and enforced guarantees**. Keep a narrow trusted desktop broker outside untrusted shell/skill workers. Require explicit grants for arbitrary shell, MCP subprocesses, external sends, credentials and host changes. Fail closed when requested isolation is unavailable; never relabel unsandboxed execution “safe mode.” Run negative filesystem/network/process-escape tests on each OS. Existing API contracts, approval UI and audit evidence should precede Go replacement.

## Small wake worker, not a language/license promise

Use an opt-in local wake/VAD worker with visible microphone state, immediate mute and pause-on-lock policy; load ASR/TTS only when requested. Keep wake detection distinct from full-duplex conversation and echo/barge-in testing in [voice notes](VOICE.md).

The author's [openWakeWord README](https://github.com/dscripka/openWakeWord#license) states code is Apache-2.0, but **all included pretrained models are CC-BY-NC-SA-4.0** because of training-data restrictions. It also says currently supported pretrained models are English. ONNX is a model format, not a redistribution license: code, weights, training data, voices and notices need separate review. Do not promise arbitrary Chinese “贾维斯” wake detection out of the box or commercially redistribute those weights without resolving rights.

The release gate is a small Chinese-capable model with documented redistribution rights, plus measured false accepts/rejects across speakers, distance, background speech and speaker playback. No particular model, accuracy, memory footprint or always-listening acoustic reliability is validated here.

## Evidence → finding → implementation path

**Evidence:** official stable-release metadata, pinned Wails caveats, OS security documentation, portal specifications and model-author licensing above. **Finding:** lightweight cross-platform delivery is feasible, but transparent overlays, desktop authorization and shell isolation do not have automatic parity. **Path:** freeze capabilities/policy → build one local Go slice behind existing contracts → prove installed-Chromium automation → gate Windows/macOS/X11/Wayland separately → add optional Wails/voice workers → measure full-process resource use → validate signed install/update/rollback and real-device UI/audio. Unimplemented or unsupported capabilities must remain explicitly labelled, not silently removed from completion criteria.

## Reference implementation: GDDXX-Jarvis (GPL-3.0) — voice stack & reusable patterns

Review date: 2026-11-24. Source: [github.com/shitoudaidi/GDDXX-Jarvis](https://github.com/shitoudaidi/GDDXX-Jarvis) (贾维斯 2.0, v2.0.4), its [NOTICE.md](https://github.com/shitoudaidi/GDDXX-Jarvis/blob/main/NOTICE.md) and [docs/extend.md](https://github.com/shitoudaidi/GDDXX-Jarvis/blob/main/docs/extend.md). Read-only review; no code copied. A same-category local-first desktop assistant (offline wake/ASR/voiceprint/TTS, BYO LLM, macOS+Windows), **GPL-3.0** — studied read-only for architectural comparison only: Atlas itself is licensed **PolyForm-Noncommercial-1.0.0**, and zero GPL code is copied into Atlas. It validates the sherpa-onnx voice stack cross-platform and several patterns atlas already plans.

### Voice model license comparison (the redistribution landmines)

Jarvis downloads models at install (not bundled) and documents each license. For Atlas's **PolyForm-Noncommercial-1.0.0 distribution**, classify before adopting:

| Component | License | Atlas (PolyForm-Noncommercial) distribution verdict |
|---|---|---|
| sherpa-onnx / onnxruntime / silero VAD | MIT | OK |
| Kokoro multilingual TTS | Apache-2.0 | OK (attribution) |
| Parakeet TDT 0.6B v2 ASR | CC-BY-4.0 | OK (attribution) |
| 3D-Speaker CAM++ voiceprint | Apache-2.0 | OK |
| piper-tts (package) | GPL-3.0 | OK |
| **openWakeWord pretrained weights** | **CC-BY-NC-SA-4.0** | **NOT redistributable commercially / license-incompatible** — confirms the wake-word section above. Use a rights-clean Chinese wake model or make wake optional BYO. |
| **SenseVoice small ASR** | FunASR model license | **Review required** — model-card restrictions; do not assume Apache. |
| **"jarvis-high" default voice** | community Piper trained on film audio | **Personal non-commercial only, do NOT redistribute** — character voice belongs to rights holders. Never ship in atlas. |
| Piper "alan" fallback voice | see MODEL_CARD | Per-voice review (Piper voices vary). |
| three.js / fonts (HUD) | MIT / OFL / Apache | OK |

**Rule for atlas P08/P09:** default to **Kokoro (Apache) TTS + Parakeet (CC-BY) ASR + a rights-clean wake model**; treat openWakeWord weights and any film-character voice as optional, user-supplied, non-commercial — never bundled. Voice is optional and text-complete per the approved decision; BYO key/local engine.

### Reusable patterns (architecture, not assets)

- **Skill trial→confirm→install**: Jarvis records unmet requests to a learning list; on user approval the brain writes `skills-trial/` (`SKILL.md` + `tool.py` + `test.json`); tests pass + user clicks install → `skills/`. This is exactly atlas's G0#13 skills-confirm flow; the `test.json` gate is a concrete addition to adopt.
- **"接入大脑" LLM onboarding**: pick provider → paste key → **test connection (chat AND tool-calling)** → save. atlas's model owner should add this test-before-save gate (a model without function calling can only chat).
- **Platform isolation**: all OS differences confined to `jarvis/platforms/{mac,win,generic}.py` behind `open_path/open_camera/hand_detector/ocr/autostart`; the rest never branches on OS. Mirrors atlas's per-OS adapter approach.
- **Model manifest + sha256 + mirror install**: `app/models.json` pins each model's source/sha256; install prefers China mirrors, verifies every file. Directly relevant to atlas P17 signed delivery (pairs with `delivery/signing.py`).
- **Voice-state animation**: HUD core animation follows `idle/listening/thinking/speaking`. A clean state machine for atlas's optional voice UI indicator.
- **Plugin `provide()` entry**: a capability = a tool module returning `(TOOL, fn)` + optional system-prompt `HINT`; auto-discovered, toggleable in config. Simple pattern for atlas skills/tools.

### UI reuse assessment

The HUD is **GPL-3.0 vanilla HTML/CSS/JS** (three.js holographic overlay, 8 skins, WebSocket `ws://127.0.0.1:8765` type-dispatch, `boot.js` ordered PARTS). Only architectural patterns are reusable (zero GPL code copied into Atlas's PolyForm-Noncommercial package), BUT:
1. **Different paradigm** — a voice-first holographic overlay, not atlas's React/Vite/TS panel workbench. The whole HUD does not fit the workbench architecture.
2. **Non-commercial assets** — the bundled/downloaded wake weights (CC-NC-SA) and jarvis-high film voice cannot ship in atlas's open-source package (see table).
3. The 8 skins only borrow the *visual language* of a PolyForm-Noncommercial project; no code/assets copied (skins are own GPL code) — ideas, not expression.

**Most recommended:** do NOT wholesale reuse the HUD. Borrow the **voice pipeline architecture with rights-clean models**, the **skill trial→confirm gate**, the **LLM test-connection onboarding**, the **platform isolation**, and the **model-manifest sha256 packaging**. The voice-state animation (idle/listening/thinking/speaking) can be reimplemented as a small original component for atlas's optional voice UI (architecture only, no GPL code copied), separate from the React workbench.
