"""memory service composition (loopback 8104).

Recipe: MemoryService(SQLiteMemoryRepository(db), OnnxBgeM3EmbeddingAdapter.
from_model_dir(ATLAS_EMBEDDING_MODEL_DIR)) -> create_router(memory, personality).
Real bge-m3-int8 ONNX is mandatory for deployment (G0 #9: no fake fallback in
the serving profile); a missing model dir fails closed at startup.

uvicorn --factory deploy.compose.memory_app:create_app
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from deploy.compose.common import data_dir, env, iso_now, service_db

from services.memory.embeddings import OnnxBgeM3EmbeddingAdapter
from services.memory.personality import PersonalityService, SQLitePersonalityRepository
from services.memory.repository import SQLiteMemoryRepository
from services.memory.router import create_router
from services.memory.service import MemoryService


def create_app() -> FastAPI:
    db_path = service_db("memory", "memory.db", "ATLAS_MEMORY_DB")
    model_dir = env("ATLAS_EMBEDDING_MODEL_DIR")
    if not model_dir:
        raise RuntimeError("ATLAS_EMBEDDING_MODEL_DIR must point at the bge-m3-int8 directory")
    adapter = OnnxBgeM3EmbeddingAdapter.from_model_dir(model_dir)
    repository = SQLiteMemoryRepository(db_path)
    # Real bge-m3 unrelated-Chinese cosine sits ~0.32–0.42, so the fake-calibrated
    # 0.12 default admits false positives (ADDITIVE-WAVE1 #9). Use a profile-specific
    # gate: 0.5 is a documented provisional starting point pending a larger eval set,
    # overridable via env. The fake/test default (0.12) lives in MemoryService itself.
    semantic_min_score = float(env("ATLAS_MEMORY_SEMANTIC_MIN_SCORE", "0.5"))
    service = MemoryService(repository, adapter, semantic_min_score=semantic_min_score)
    personality_db = env("ATLAS_MEMORY_PERSONALITY_DB", str(data_dir("memory") / "personality.db"))
    personality = PersonalityService(SQLitePersonalityRepository(personality_db))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        repository.close()

    app = FastAPI(title="atlas-memory-service", version="1.0.0",
                  docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.include_router(create_router(service, personality))

    @app.get("/api/v1/status")
    def status() -> dict[str, Any]:
        health = service.health()
        return {"service": "memory", "version": "1.0.0", "time": iso_now(),
                "schema_version": health["schema_version"],
                "embedding_profile_id": health["embedding_profile_id"],
                "vector_index": health["vector_index"]}

    app.state.memory_service = service
    return app