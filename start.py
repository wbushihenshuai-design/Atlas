#!/usr/bin/env python3
"""Atlas — cross-platform one-command launcher (Windows 11 / macOS / Linux).

1. Re-executes under the project `.venv` interpreter when present;
2. Ensures `~/.config/jarvis/jarvis.env` exists (auto-generated 0600 gateway token,
   so a bare `python start.py` never crashes on a missing ATLAS_GATEWAY_TOKEN);
3. Loads that env file without clobbering explicit process env vars;
4. Opens the HUD in the desktop browser once `/health/live` answers;
5. Runs `deploy/compose/serve_workbench.py` in-process.
"""
from __future__ import annotations

import argparse
import os
import runpy
import ssl
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent


def _reexec_in_venv() -> None:
    venv = REPO_ROOT / ".venv"
    py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if py.is_file() and Path(sys.prefix).resolve() != venv.resolve():
        os.execv(str(py), [str(py), str(Path(__file__).resolve()), *sys.argv[1:]])


def _load_env_file(env_path: Path) -> None:
    """Explicit process env vars always win over the private config file."""
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, _, v = s.partition("=")
        os.environ.setdefault(k.strip(), v.strip())


def _tls_enabled() -> bool:
    if os.environ.get("ATLAS_TLS_CERT", "").strip() and os.environ.get("ATLAS_TLS_KEY", "").strip():
        return True
    return os.environ.get("ATLAS_TLS_SELF_SIGNED", "").strip().lower() in ("1", "true", "yes", "on")


def _open_browser_when_live(url: str, port: int, https: bool) -> None:
    probe = f"{'https' if https else 'http'}://localhost:{port}/health/live"
    ctx = None
    if https:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(probe, timeout=2, context=ctx) as resp:
                if resp.status == 200:
                    webbrowser.open(url)
                    return
        except Exception:
            pass
        time.sleep(0.5)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Atlas one-command launcher (holographic HUD on :8109)")
    parser.add_argument("--host", default=os.environ.get("ATLAS_WORKBENCH_BIND_HOST", "0.0.0.0"),
                        help="bind host (default: env ATLAS_WORKBENCH_BIND_HOST or 0.0.0.0)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("ATLAS_WORKBENCH_PORT", "8109")),
                        help="listen port (default: env ATLAS_WORKBENCH_PORT or 8109)")
    parser.add_argument("--https", action="store_true",
                        help="enable one-command self-signed HTTPS (ATLAS_TLS_SELF_SIGNED=1) for LAN mic recording")
    parser.add_argument("--no-browser", action="store_true", help="skip auto-opening the desktop browser")
    args = parser.parse_args(argv)

    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    from jarvis_bootstrap import ensure_env_file

    env_file = ensure_env_file()
    _load_env_file(env_file)
    os.environ["ATLAS_WORKBENCH_BIND_HOST"] = args.host
    os.environ["ATLAS_WORKBENCH_PORT"] = str(args.port)
    if args.https:
        os.environ["ATLAS_TLS_SELF_SIGNED"] = "1"
    os.environ.setdefault("ATLAS_SLIM_MODE", "1")

    https = _tls_enabled()
    url = f"{'https' if https else 'http'}://localhost:{args.port}/hud/"
    has_gui = (os.name == "nt" or sys.platform == "darwin"
               or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")))
    if not args.no_browser and has_gui:
        threading.Thread(target=_open_browser_when_live, args=(url, args.port, https), daemon=True).start()
    print(f"[start] Atlas HUD: {url} (Ctrl+C to stop)", flush=True)
    try:
        runpy.run_path(str(REPO_ROOT / "deploy/compose/serve_workbench.py"), run_name="__main__")
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    _reexec_in_venv()
    raise SystemExit(main())