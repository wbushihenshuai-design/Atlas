from __future__ import annotations

from services.memory.embeddings import FakeEmbeddingAdapter
from services.memory.models import Principal, RequestContext
from services.memory.repository import SQLiteMemoryRepository
from services.memory.service import MemoryService

WORKSPACE = "ws_00000000-0000-4000-8000-000000000001"
OTHER_WORKSPACE = "ws_00000000-0000-4000-8000-000000000002"
OWNER = "usr_00000000-0000-4000-8000-000000000001"
OTHER_OWNER = "usr_00000000-0000-4000-8000-000000000002"
RUN = "run_00000000-0000-4000-8000-000000000001"
SESSION = "ses_00000000-0000-4000-8000-000000000001"


def context(
    workspace=WORKSPACE,
    owner=OWNER,
    scopes=("memory:read", "memory:write"),
    run_id=RUN,
):
    return RequestContext(
        workspace_id=workspace,
        principal=Principal(owner, "user", frozenset(scopes)),
        run_id=run_id,
    )


def service(synonyms=None, database=":memory:"):
    return MemoryService(SQLiteMemoryRepository(database), FakeEmbeddingAdapter(synonyms=synonyms))


def create(service_instance, ctx=None, **overrides):
    values = {
        "workspace_id": WORKSPACE,
        "owner_principal_id": OWNER,
        "kind": "fact",
        "text": "用户喜欢简洁的回答",
        "visibility": "principal",
        "session_id": SESSION,
        "source_run_id": RUN,
    }
    values.update(overrides)
    return service_instance.create_memory(ctx or context(), **values)
