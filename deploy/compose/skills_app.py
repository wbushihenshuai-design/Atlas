"""Skills owner service (port 8113): immutable skill versions + confirm/toggle face.

Why this app exists: ``services/gateway/skills.py`` is only a *proxy* to
``ATLAS_GATEWAY_SKILLS_URL``. On VM202 that URL was never set and no skills owner
process existed, so ``/api/v1/skills`` answered 503 UPSTREAM_UNAVAILABLE — the face
looked implemented in tests (the gateway+owner are tested in-process) but was not
deployed. This module is the missing owner entrypoint.

State lives in its own SQLite DB (``data-services/skills/skills.db``) and the
installed skill packages live under ``data-services/skills/installed``. An empty
store is a legitimate state: the list is empty until a skill is installed, and the
readiness probe still proves the store answers.

Run: ``uvicorn deploy.compose.skills_app:create_app --factory --host 127.0.0.1 --port 8113``
"""
from __future__ import annotations

from fastapi import FastAPI

from deploy.compose.common import data_dir, env

from services.skills.manager import SkillManager
from services.skills.router import create_router as create_skills_router
from services.skills.store import SQLiteSkillStore


def create_app() -> FastAPI:
    root = data_dir("skills")
    database = env("ATLAS_SKILLS_DB", str(root / "skills.db"))
    install_root = env("ATLAS_SKILLS_INSTALL_ROOT", str(root / "installed"))

    store = SQLiteSkillStore(database)
    manager = SkillManager(install_root, store=store)

    app = FastAPI(title="atlas-skills-service", version="1.0.0",
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(create_skills_router(manager))
    return app