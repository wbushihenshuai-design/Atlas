"""Voice owner composition: media edge + read projection on ONE loopback port.

``services.voice.service.create_app`` is the media edge (``/ws/voice-media`` + the
health routes) and ``services.voice.router.create_router`` is the read face
(``/internal/v1/voice/{status,models}`` with the rights-clean model manifest).
Neither mounts the other: the media app predates the projection router and
``create_voice_app`` in the router module intentionally builds a read-only app for
module tests. Production needs both behind one port so the gateway's
``ATLAS_GATEWAY_VOICE_URL`` proxy has a single upstream to talk to.

Run: ``uvicorn deploy.compose.voice_app:create_app --factory --host 127.0.0.1 --port 8120``

Voice stays optional: an absent pipeline/engine configuration degrades the
projection (``enabled=false`` / ``available=false`` with a reason) instead of
taking the unit down — the gateway then relays that honest state to the UI.
"""
from __future__ import annotations

from fastapi import FastAPI

from services.voice.router import create_router as create_voice_read_router
from services.voice.service import create_app as create_voice_media_app


def create_app() -> FastAPI:
    app = create_voice_media_app()
    app.include_router(create_voice_read_router())
    return app