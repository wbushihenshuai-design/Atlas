"""Memory service: explicit memories, candidates, embeddings, and personality."""

from services.memory.embeddings import EmbeddingAdapter, FakeEmbeddingAdapter, OnnxBgeM3EmbeddingAdapter
from services.memory.models import MemoryFilters, MemoryHit, MemoryQuery, MemoryRecord, Principal, RequestContext
from services.memory.personality import PersonalityService, SQLitePersonalityRepository
from services.memory.repository import SQLiteMemoryRepository
from services.memory.router import create_memory_app, create_router
from services.memory.service import MemoryService

__all__ = [
    "EmbeddingAdapter",
    "FakeEmbeddingAdapter",
    "MemoryFilters",
    "MemoryHit",
    "MemoryQuery",
    "MemoryRecord",
    "MemoryService",
    "OnnxBgeM3EmbeddingAdapter",
    "PersonalityService",
    "Principal",
    "RequestContext",
    "SQLiteMemoryRepository",
    "SQLitePersonalityRepository",
    "create_memory_app",
    "create_router",
]
