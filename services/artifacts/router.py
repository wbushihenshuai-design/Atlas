"""FastAPI routes for the artifacts owner; the main agent owns composition (loopback :8105).

WorkspaceFile bytes are always served as attachments (G0 #5: HTML/SVG are never
rendered inline). Preview grants go through the documents owner (byte-sniffed,
HMAC, single-use); download grants use the same authorizer with purpose=download.
The gateway injects the authenticated context headers; deploy only on loopback /
service networks (G0 #14).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from services.artifacts.models import ArtifactError
from services.artifacts.service import ArtifactService
from services.documents.errors import DocumentError
from services.documents.models import ArtifactRef
from services.documents.preview import PreviewAuthorizer
from services.documents.service import DocumentService


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

_ERROR_STATUS = {
    "VALIDATION_FAILED": 400, "UNAUTHENTICATED": 401, "FORBIDDEN": 403, "NOT_FOUND": 404,
    "REVISION_CONFLICT": 409, "CONFLICT": 409, "QUOTA_EXCEEDED": 409,
    "EDIT_NO_MATCH": 409, "EDIT_NOT_UNIQUE": 409, "PRECONDITION_REQUIRED": 428,
    "FILE_TOO_LARGE": 413, "REGEX_TIMEOUT": 504, "SEARCH_FAILED": 500,
    "ARTIFACT_CORRUPT": 500, "ARTIFACT_RECOVERY_FAILED": 500, "INTERNAL": 500,
    "DOCUMENT_VALIDATION_FAILED": 400, "ARTIFACT_REF_INVALID": 400,
    "DOCUMENT_TYPE_MISMATCH": 400, "DOCUMENT_SECURITY_REJECTED": 422,
    "PREVIEW_MEDIA_TYPE_UNSUPPORTED": 403, "PREVIEW_AUTHORIZATION_FAILED": 403,
    "PREVIEW_SIGNING_NOT_CONFIGURED": 503, "DOCUMENT_DEPENDENCY_MISSING": 503,
    "LIBREOFFICE_MISSING": 503, "ARTIFACT_CONTENT_MISMATCH": 500,
}


def _request_id(request: Request) -> str:
    return request.headers.get("x-request-id") or "req_00000000-0000-7000-8000-000000000000"


def _error_response(exc: Exception, request_id: str) -> JSONResponse:
    if isinstance(exc, ArtifactError):
        code, message, retryable, details = exc.code, exc.message, exc.retryable, exc.details
    elif isinstance(exc, DocumentError):
        code, message, retryable, details = exc.code, str(exc), False, {}
    else:
        code, message, retryable, details = "INTERNAL", "artifact request failed", False, {}
    content: dict[str, Any] = {"code": code, "message": message,
                               "retryable": retryable, "request_id": request_id}
    if details:
        content["details"] = details
    return JSONResponse(status_code=_ERROR_STATUS.get(code, 500), content={"error": content})


def _workspace_header(request: Request) -> str:
    value = request.headers.get("x-workspace-id")
    if not value:
        raise ArtifactError("VALIDATION_FAILED", "X-Workspace-ID context header is required")
    return value


def _run_header(request: Request) -> str:
    value = request.headers.get("x-run-id")
    if not value:
        raise ArtifactError("VALIDATION_FAILED", "X-Run-ID context header is required for writes")
    return value


def _principal_header(request: Request) -> str:
    value = request.headers.get("x-principal-id")
    if not value:
        raise ArtifactError("UNAUTHENTICATED", "authenticated principal context is required")
    return value


def _attachment(data: bytes, media_type: str, path: str, etag: str | None = None) -> Response:
    filename = PurePosixPath(path).name or "artifact"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"',
               "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
    if etag:
        headers["ETag"] = etag
    return Response(content=data, media_type=media_type, headers=headers)


def _edit_pair(body: Any) -> tuple[str, str, bool]:
    if not isinstance(body, dict):
        raise ArtifactError("VALIDATION_FAILED", "PATCH body must be a JSON object")
    allowed = {"old_string", "new_string", "old", "new", "replace_all"}
    if set(body) - allowed:
        raise ArtifactError("VALIDATION_FAILED", "PATCH body has unknown fields")
    if "old_string" in body or "new_string" in body:
        if "old" in body or "new" in body:
            raise ArtifactError("VALIDATION_FAILED", "use either old_string/new_string or legacy old/new")
        if "old_string" not in body or "new_string" not in body:
            raise ArtifactError("VALIDATION_FAILED", "old_string and new_string must be provided together")
        old, new = body["old_string"], body["new_string"]
    else:
        if "old" not in body or "new" not in body:
            raise ArtifactError("VALIDATION_FAILED", "edit requires old_string/new_string (or legacy old/new)")
        old, new = body["old"], body["new"]
    replace_all = body.get("replace_all", False)
    if not isinstance(old, str) or not isinstance(new, str) or not isinstance(replace_all, bool):
        raise ArtifactError("VALIDATION_FAILED", "edit fields have wrong types")
    return old, new, replace_all


def create_router(
    artifacts: ArtifactService,
    *,
    documents: DocumentService | None = None,
    download_authorizer: PreviewAuthorizer | None = None,
) -> APIRouter:
    router = APIRouter()

    @router.get("/health/live")
    def live() -> dict[str, Any]:
        return {"ok": True, "service": "artifacts"}

    @router.get("/health/ready")
    def ready() -> Any:
        try:
            with artifacts._db() as db:
                db.execute("SELECT 1").fetchone()
            checks = {"storage": {"status": "pass", "latency_ms": 0}}
            return {"status": "ready", "service": "artifacts", "version": "1.0.0",
                    "schema_version": 1, "time": _now(), "checks": checks}
        except Exception:
            return JSONResponse(status_code=503, content={
                "status": "not_ready", "service": "artifacts", "version": "1.0.0",
                "schema_version": 1, "time": _now(),
                "checks": {"storage": {"status": "fail", "latency_ms": 0, "error": "storage unavailable"}}})

    @router.get("/api/v1/status")
    def status() -> dict[str, Any]:
        return {"service": "artifacts", "version": "1.0.0",
                "max_file_bytes": artifacts.max_file_bytes,
                "workspace_quota_bytes": artifacts.workspace_quota_bytes,
                "preview_configured": documents is not None,
                "download_grants_configured": download_authorizer is not None}

    @router.get("/internal/v1/workspaces/{workspace_id}/files/{file_path:path}")
    def get_file(workspace_id: str, file_path: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            if request.query_params.get("content") == "true":
                source = artifacts.read_file(workspace_id, file_path)
                return _attachment(source["content"], source["file"]["media_type"],
                                   source["file"]["path"], source["file"]["etag"])
            meta = artifacts.stat_path(workspace_id, file_path)
            return JSONResponse(content=meta, headers={"ETag": meta["etag"], "X-Request-ID": rid})
        except (ArtifactError, DocumentError) as exc:
            return _error_response(exc, rid)

    @router.put("/internal/v1/workspaces/{workspace_id}/files/{file_path:path}")
    async def put_file(workspace_id: str, file_path: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            run_id = _run_header(request)
            data = await request.body()
            content_type = request.headers.get("content-type")
            media_type = content_type.split(";")[0].strip().lower() if content_type else None
            if media_type in ("", "*/*"):
                media_type = None
            written = artifacts.put_bytes(
                workspace_id, file_path, data, run_id=run_id,
                if_match=request.headers.get("if-match"),
                if_none_match=request.headers.get("if-none-match"),
                media_type=media_type)
            status_code = 201 if written["file"]["revision"] == 1 else 200
            return JSONResponse(content=written, status_code=status_code,
                                headers={"ETag": written["file"]["etag"], "X-Request-ID": rid})
        except (ArtifactError, DocumentError) as exc:
            return _error_response(exc, rid)

    @router.patch("/internal/v1/workspaces/{workspace_id}/files/{file_path:path}")
    async def patch_file(workspace_id: str, file_path: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            run_id = _run_header(request)
            if_match = request.headers.get("if-match")
            if if_match is None:
                raise ArtifactError("PRECONDITION_REQUIRED", "If-Match is required for text edits")
            try:
                body = json.loads(await request.body() or b"{}")
            except ValueError:
                raise ArtifactError("VALIDATION_FAILED", "PATCH body must be JSON") from None
            old, new, replace_all = _edit_pair(body)
            edited = artifacts.edit_text(workspace_id, file_path, old, new,
                                         replace_all=replace_all, run_id=run_id, if_match=if_match)
            return JSONResponse(content=edited,
                                headers={"ETag": edited["file"]["etag"], "X-Request-ID": rid})
        except (ArtifactError, DocumentError) as exc:
            return _error_response(exc, rid)

    @router.delete("/internal/v1/workspaces/{workspace_id}/files/{file_path:path}")
    def delete_file(workspace_id: str, file_path: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            run_id = _run_header(request)
            if_match = request.headers.get("if-match")
            if if_match is None:
                raise ArtifactError("PRECONDITION_REQUIRED", "If-Match is required for deletion")
            deleted = artifacts.delete_path(workspace_id, file_path, run_id=run_id, if_match=if_match)
            return JSONResponse(content=deleted, headers={"X-Request-ID": rid})
        except (ArtifactError, DocumentError) as exc:
            return _error_response(exc, rid)

    @router.get("/internal/v1/artifacts/{artifact_id}")
    def get_artifact(artifact_id: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            workspace_id = _workspace_header(request)
            content = request.query_params.get("content") == "true"
            result = artifacts.get_artifact(workspace_id, artifact_id, content=content)
            if content:
                return _attachment(result["content"], result["artifact"]["media_type"],
                                   artifact_id, f'"{result["artifact"]["revision"]}-{result["artifact"]["sha256"]}"')
            return JSONResponse(content=result["artifact"], headers={"X-Request-ID": rid})
        except (ArtifactError, DocumentError) as exc:
            return _error_response(exc, rid)

    @router.post("/api/v1/artifacts/{artifact_id}/preview")
    def preview_grant(artifact_id: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            if documents is None:
                raise DocumentError("Preview signing is not configured", code="PREVIEW_SIGNING_NOT_CONFIGURED")
            workspace_id = _workspace_header(request)
            principal_id = _principal_header(request)
            meta = artifacts.get_artifact(workspace_id, artifact_id)["artifact"]
            grant = documents.issue_preview_grant(ArtifactRef.from_value(meta), principal_id=principal_id)
            return JSONResponse(content=grant, headers={"X-Request-ID": rid, "Cache-Control": "no-store"})
        except (ArtifactError, DocumentError) as exc:
            return _error_response(exc, rid)

    @router.post("/api/v1/artifacts/{artifact_id}/download")
    def download_grant(artifact_id: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            if download_authorizer is None:
                raise DocumentError("Download signing is not configured", code="PREVIEW_SIGNING_NOT_CONFIGURED")
            workspace_id = _workspace_header(request)
            principal_id = _principal_header(request)
            meta = artifacts.get_artifact(workspace_id, artifact_id)["artifact"]
            grant = download_authorizer.issue(ArtifactRef.from_value(meta),
                                              principal_id=principal_id, purpose="download")
            return JSONResponse(content=grant, headers={"X-Request-ID": rid, "Cache-Control": "no-store"})
        except (ArtifactError, DocumentError) as exc:
            return _error_response(exc, rid)

    return router
