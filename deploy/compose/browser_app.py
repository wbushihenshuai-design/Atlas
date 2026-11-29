"""browser owner composition: ONE loopback process hosting the browser face.

Why a dedicated app module: the browser owner's state is explicitly process-wide
("one browser per process" — ``services/browser/router.py``), so the composition
layer must instantiate exactly one ``BrowserRuntime`` and hand it to the router.
Binding it here (uvicorn ``--factory``) also keeps the owner free of deploy
concerns: the profile root, the mirror cadence and the headless default are
deployment knobs read from the environment, never from the service code.

Environment (all optional):
- ``ATLAS_BROWSER_PROFILE_ROOT``  application-owned profile base (default
  ``data-services/browser/profiles``); every launch gets an isolated
  ``--user-data-dir`` strictly under it — never a personal browser profile.
- ``ATLAS_BROWSER_HEADLESS``     ``1/true/yes/on`` makes ``headless`` the default
  when a launch body omits the field. The product default stays a VISIBLE window
  (a launch body that sets ``headless`` always wins). VM202 has no display, so
  either set this or run under ``DISPLAY=Xvfb``.
- ``ATLAS_BROWSER_MIRROR_INTERVAL`` mirror frame cadence in seconds (default 0.5).

Run: ``uvicorn --factory deploy.compose.browser_app:create_app``
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI

from deploy.compose.common import data_dir, env

from services.browser.router import BrowserRuntime, create_router, default_runtime

__all__ = ["create_app", "headless_default", "mirror_interval"]

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})

TITLE = "atlas-browser-service"
VERSION = "0.2.0"


def headless_default() -> bool:
    """Deployment default for the visible-window product decision (env knob)."""
    return env("ATLAS_BROWSER_HEADLESS", "0").strip().lower() in _TRUE_VALUES


def mirror_interval() -> float:
    try:
        value = float(env("ATLAS_BROWSER_MIRROR_INTERVAL", "0.5"))
    except ValueError:
        raise RuntimeError("ATLAS_BROWSER_MIRROR_INTERVAL must be a number of seconds") from None
    return value if value > 0 else 0.5


def create_app(runtime: BrowserRuntime | None = None) -> FastAPI:
    """Build the browser service app (uvicorn ``--factory``: no arguments needed).

    ``runtime`` is the injection seam for tests/composition: a supplied runtime
    still receives this process's env knobs (headless default, mirror cadence),
    because those are deployment policy rather than owner code.
    """
    profile_base = Path(env("ATLAS_BROWSER_PROFILE_ROOT",
                            str(data_dir("browser") / "profiles")))
    if runtime is None:
        runtime = default_runtime(profile_base)
    runtime.default_headless = headless_default()
    runtime.frame_interval = mirror_interval()

    app = FastAPI(title=TITLE, version=VERSION,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(create_router(runtime))
    app.state.browser_runtime = runtime
    return app