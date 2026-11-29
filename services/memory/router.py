"""FastAPI routes for the memory module; the main agent owns composition."""
from __future__ import annotations

from functools import wraps
from typing import Literal

from fastapi import APIRouter, FastAPI, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from services.memory.errors import MemoryError, ValidationFailed
from services.memory.models import MemoryFilters, MemoryQuery, RequestContext
from services.memory.personality import PersonalityService
from services.memory.service import MemoryService


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MemoryCreateBody(Body):
    workspace_id: str
    owner_principal_id: str
    kind: Literal["fact", "preference", "task", "episode"]
    text: str = Field(min_length=1, max_length=32768)
    visibility: Literal["principal", "workspace"] = "principal"
    session_id: str | None = None
    source_run_id: str | None = None
    expires_at: str | None = None


class MemoryPatchBody(Body):
    kind: Literal["fact", "preference", "task", "episode"] | None = None
    text: str | None = Field(default=None, min_length=1, max_length=32768)
    visibility: Literal["principal", "workspace"] | None = None
    expires_at: str | None = None


class FiltersBody(Body):
    kinds: frozenset[Literal["fact", "preference", "task", "episode"]] = frozenset()
    session_id: str | None = None
    include_expired: Literal[False] = False


class MemorySearchBody(Body):
    workspace_id: str
    query: str = Field(min_length=1, max_length=4096)
    mode: Literal["keyword", "semantic", "hybrid"] = "hybrid"
    limit: int = Field(default=5, ge=1, le=50)
    embedding_profile_id: str | None = None
    filters: FiltersBody = FiltersBody()


class CandidateCreateBody(Body):
    workspace_id: str
    kind: Literal["fact", "preference", "task", "episode"]
    text: str = Field(min_length=1, max_length=32768)
    session_id: str | None = None
    source_run_id: str | None = None


class CandidateCorrectBody(Body):
    text: str = Field(min_length=1, max_length=32768)


class CandidateApproveBody(Body):
    visibility: Literal["principal", "workspace"] = "principal"


class PersonalityCreateBody(Body):
    workspace_id: str
    scope: Literal["workspace", "principal", "session"]
    content: str = Field(min_length=1, max_length=16384)
    variables: dict[str, str] = {}
    session_id: str | None = None


class PersonalityEditBody(Body):
    content: str = Field(min_length=1, max_length=16384)
    variables: dict[str, str] = {}


class PersonalityRollbackBody(Body):
    target_revision: int = Field(ge=1)


class EmotionSetBody(Body):
    workspace_id: str
    # Range/vocabulary validation lives in the service so failures use the
    # contract's 400 VALIDATION_FAILED envelope, not FastAPI's 422 detail.
    name: str
    value: float


class InternalCallsBody(Body):
    workspace_id: str
    text: str
    session_id: str | None = None


def _context(request: Request, workspace_id: str | None = None) -> RequestContext:
    from services.memory.models import Principal

    headers = request.headers
    principal = Principal(
        principal_id=headers.get("x-principal-id", ""),
        kind=headers.get("x-principal-kind", "user"),  # type: ignore[arg-type]
        scopes=frozenset(scope.strip() for scope in headers.get("x-scopes", "").split(",") if scope.strip()),
    )
    return RequestContext(
        workspace_id=workspace_id or headers.get("x-workspace-id", ""),
        principal=principal,
        request_id=headers.get("x-request-id") or RequestContext(workspace_id="", principal=principal).request_id,
        run_id=headers.get("x-run-id"),
        parent_run_id=headers.get("x-parent-run-id"),
        deadline_at=headers.get("x-deadline-at"),
    )


def _revision(value: str | None, *, required: bool = True) -> int | None:
    if value is None:
        if required:
            raise ValidationFailed("If-Match revision is required")
        return None
    value = value.strip().strip('"')
    if not value.isdigit() or int(value) < 1:
        raise ValidationFailed("If-Match must contain a positive integer revision")
    return int(value)


def _errors(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        request = next((value for value in args + tuple(kwargs.values()) if isinstance(value, Request)), None)
        request_id = request.headers.get("x-request-id", "") if request else ""
        try:
            return function(*args, **kwargs)
        except ValueError as exc:
            error = ValidationFailed(str(exc))
        except MemoryError as exc:
            error = exc
        content = {
            "code": error.code, "message": error.message, "retryable": error.retryable,
            "request_id": request_id,
            **({"details": error.details} if error.details else {}),
        }
        return JSONResponse(status_code=error.status_code, content={"error": content})
    return wrapped


def create_router(memory: MemoryService, personality: PersonalityService | None = None) -> APIRouter:
    router = APIRouter()

    @router.get("/health/live")
    @_errors
    def live():
        return {"ok": True, "service": "memory"}

    @router.get("/health/ready")
    @_errors
    def ready():
        health = memory.health()
        if not health["ok"]:
            return JSONResponse(status_code=503, content=health)
        return health

    @router.post("/internal/v1/memories", status_code=201)
    @_errors
    def create_memory(
        body: MemoryCreateBody, request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        context = _context(request, body.workspace_id)
        return memory.create_memory(context, idempotency_key=idempotency_key, **body.model_dump()).to_dict()

    @router.post("/internal/v1/memories:search")
    @_errors
    def search_memories(body: MemorySearchBody, request: Request):
        filters = MemoryFilters(
            kinds=body.filters.kinds, session_id=body.filters.session_id,
            include_expired=body.filters.include_expired,
        )
        query = MemoryQuery(
            workspace_id=body.workspace_id, query=body.query, mode=body.mode,
            limit=body.limit, embedding_profile_id=body.embedding_profile_id, filters=filters,
        )
        return memory.search(_context(request, body.workspace_id), query).to_dict()

    @router.get("/internal/v1/memories/{memory_id}")
    @_errors
    def get_memory(memory_id: str, request: Request):
        return memory.get_memory(_context(request), memory_id).to_dict()

    @router.patch("/internal/v1/memories/{memory_id}")
    @_errors
    def patch_memory(
        memory_id: str, body: MemoryPatchBody, request: Request,
        if_match: str | None = Header(default=None, alias="If-Match"),
    ):
        return memory.update_memory(
            _context(request), memory_id, expected_revision=_revision(if_match),
            **body.model_dump(exclude_unset=True),
        ).to_dict()

    @router.delete("/internal/v1/memories/{memory_id}", status_code=204)
    @_errors
    def delete_memory(
        memory_id: str, request: Request,
        if_match: str | None = Header(default=None, alias="If-Match"),
    ):
        memory.delete_memory(
            _context(request), memory_id, expected_revision=_revision(if_match, required=False),
        )
        return Response(status_code=204)

    @router.post("/internal/v1/memories/{memory_id}:forget", status_code=204)
    @_errors
    def forget_memory(memory_id: str, request: Request):
        memory.forget_memory(_context(request), memory_id)
        return Response(status_code=204)

    @router.get("/internal/v1/embedding-profiles")
    @_errors
    def embedding_profiles(request: Request, workspace_id: str = Query()):
        return {"profiles": memory.embedding_profiles(_context(request, workspace_id), workspace_id)}

    @router.post("/internal/v1/memory-candidates", status_code=201)
    @_errors
    def propose_candidate(body: CandidateCreateBody, request: Request):
        return memory.propose_candidate(_context(request, body.workspace_id), **body.model_dump()).to_dict()

    @router.get("/internal/v1/memory-candidates")
    @_errors
    def list_candidates(request: Request, workspace_id: str = Query()):
        return {
            "candidates": [
                item.to_dict() for item in memory.list_candidates(_context(request, workspace_id), workspace_id)
            ]
        }

    @router.patch("/internal/v1/memory-candidates/{candidate_id}")
    @_errors
    def correct_candidate(
        candidate_id: str, body: CandidateCorrectBody, request: Request,
        if_match: str | None = Header(default=None, alias="If-Match"),
    ):
        return memory.correct_candidate(
            _context(request), candidate_id, text=body.text, expected_revision=_revision(if_match),
        ).to_dict()

    @router.post("/internal/v1/memory-candidates/{candidate_id}:approve", status_code=201)
    @_errors
    def approve_candidate(
        candidate_id: str, body: CandidateApproveBody, request: Request,
        if_match: str | None = Header(default=None, alias="If-Match"),
    ):
        return memory.approve_candidate(
            _context(request), candidate_id, expected_revision=_revision(if_match), visibility=body.visibility,
        ).to_dict()

    @router.post("/internal/v1/memory-candidates/{candidate_id}:reject", status_code=204)
    @_errors
    def reject_candidate(
        candidate_id: str, request: Request,
        if_match: str | None = Header(default=None, alias="If-Match"),
    ):
        memory.reject_candidate(_context(request), candidate_id, expected_revision=_revision(if_match))
        return Response(status_code=204)

    @router.delete("/internal/v1/memory-candidates/{candidate_id}", status_code=204)
    @_errors
    def forget_candidate(candidate_id: str, request: Request):
        memory.forget_candidate(_context(request), candidate_id)
        return Response(status_code=204)

    if personality is not None:
        @router.post("/internal/v1/personality-documents", status_code=201)
        @_errors
        def create_personality(body: PersonalityCreateBody, request: Request):
            return personality.create_document(_context(request, body.workspace_id), **body.model_dump()).to_dict()

        @router.get("/internal/v1/personality-documents/effective")
        @_errors
        def effective_personality(
            request: Request, workspace_id: str = Query(), session_id: str = Query(),
        ):
            return {
                "messages": personality.session_messages(
                    _context(request, workspace_id), workspace_id=workspace_id, session_id=session_id,
                )
            }

        @router.get("/internal/v1/personality-documents/genome")
        @_errors
        def genome_personality(request: Request, workspace_id: str = Query()):
            version = personality.genome(_context(request, workspace_id), workspace_id)
            return {"genome": version.to_dict() if version is not None else None, "placeholder": True}

        @router.get("/internal/v1/emotion-state")
        @_errors
        def get_emotion_state(request: Request, workspace_id: str = Query()):
            return personality.emotion_state(_context(request, workspace_id), workspace_id=workspace_id)

        @router.post("/internal/v1/emotion-state")
        @_errors
        def set_emotion_state(body: EmotionSetBody, request: Request):
            return personality.set_emotion(
                _context(request, body.workspace_id), workspace_id=body.workspace_id,
                name=body.name, value=body.value,
            ).to_dict()

        @router.post("/internal/v1/internal-calls")
        @_errors
        def apply_internal_calls(body: InternalCallsBody, request: Request):
            return {
                "results": personality.apply_internal_calls(
                    _context(request, body.workspace_id), body.text,
                    workspace_id=body.workspace_id, session_id=body.session_id, memory=memory,
                )
            }

        @router.get("/internal/v1/personality-documents/{document_id}")
        @_errors
        def get_personality(document_id: str, request: Request, revision: int | None = Query(default=None, ge=1)):
            return personality.get_document(_context(request), document_id, revision).to_dict()

        @router.get("/internal/v1/personality-documents/{document_id}/revisions")
        @_errors
        def personality_history(document_id: str, request: Request):
            return {"revisions": [item.to_dict() for item in personality.history(_context(request), document_id)]}

        @router.patch("/internal/v1/personality-documents/{document_id}")
        @_errors
        def edit_personality(
            document_id: str, body: PersonalityEditBody, request: Request,
            if_match: str | None = Header(default=None, alias="If-Match"),
        ):
            return personality.edit_document(
                _context(request), document_id, expected_revision=_revision(if_match), **body.model_dump(),
            ).to_dict()

        @router.post("/internal/v1/personality-documents/{document_id}:rollback")
        @_errors
        def rollback_personality(
            document_id: str, body: PersonalityRollbackBody, request: Request,
            if_match: str | None = Header(default=None, alias="If-Match"),
        ):
            return personality.rollback_document(
                _context(request), document_id, target_revision=body.target_revision,
                expected_revision=_revision(if_match),
            ).to_dict()

    return router


def create_memory_app(memory: MemoryService, personality: PersonalityService | None = None) -> FastAPI:
    """Isolated ASGI app for module tests; production composition remains external."""
    app = FastAPI(title="atlas-memory-module")
    app.include_router(create_router(memory, personality))
    return app
