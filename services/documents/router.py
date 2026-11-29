"""Documents generation HTTP face (P15 foundation).

Exposes the DocumentService generators behind the same workspace/run context
headers as the artifacts owner. The gateway proxies these routes; the web
workbench documents panel is the UI layer on top. Generation persists through
ArtifactStorage and returns the immutable ArtifactRef + preview descriptor.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .errors import DocumentError
from .service import DocumentService

_KINDS = {"docx", "pptx", "xlsx", "pdf"}
_DEFAULT_REQUEST_ID = "req_00000000-0000-7000-8000-000000000000"


def create_router(service: DocumentService) -> APIRouter:
    router = APIRouter()

    def _error(code: str, message: str, rid: str, status: int = 400) -> JSONResponse:
        return JSONResponse(status_code=status,
                            content={"error": {"code": code, "message": message, "request_id": rid}})

    @router.get("/health/live")
    def live() -> dict:
        return {"status": "ok", "service": "documents"}

    @router.post("/internal/v1/documents/generate")
    async def generate(request: Request) -> JSONResponse:
        rid = request.headers.get("x-request-id") or _DEFAULT_REQUEST_ID
        workspace_id = request.headers.get("x-workspace-id")
        run_id = request.headers.get("x-run-id")
        if not workspace_id or not run_id:
            return _error("VALIDATION_FAILED", "X-Workspace-ID and X-Run-ID context headers are required", rid)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed body is a validation error
            return _error("VALIDATION_FAILED", "request body must be a JSON object", rid)
        if not isinstance(body, dict):
            return _error("VALIDATION_FAILED", "request body must be a JSON object", rid)
        kind = body.get("kind")
        if kind not in _KINDS:
            return _error("VALIDATION_FAILED", f"kind must be one of {sorted(_KINDS)}", rid)
        brief = body.get("brief") or {}
        data = body.get("data") or {}
        path = body.get("path")
        kwargs = {"workspace_id": workspace_id, "run_id": run_id}
        if path:
            kwargs["path"] = path
        try:
            if kind == "xlsx":
                result = service.generate_xlsx(data, **kwargs)
            elif kind == "docx":
                result = service.generate_docx(brief, data, **kwargs)
            elif kind == "pptx":
                result = service.generate_pptx(brief, data, **kwargs)
            else:
                result = service.generate_pdf(brief, data, **kwargs)
        except DocumentError as exc:
            return _error(getattr(exc, "code", "DOCUMENT_ERROR"), str(exc), rid)
        return JSONResponse(content=result.to_dict(), headers={"X-Request-ID": rid})

    return router
