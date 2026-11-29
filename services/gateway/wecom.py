"""WeCom channel gateway routes (P16 integration).

GET /webhook/wecom  -> URL verification (signature-first echostr decrypt).
POST /webhook/wecom -> inbound: signature -> decrypt -> normalize -> dedup ->
create a run via the injected ``create_run`` (the channel adapter calls the run
owner API; it never writes the run schema directly). A duplicate callback returns
the original acknowledgement and does NOT create a second run.

Config (token/EncodingAESKey/corpId) is supplied by the deployment via SecretRef;
when unset the routes are disabled (fail-closed). The router is mounted by the
gateway only when WeCom is configured.
"""
from __future__ import annotations

import uuid
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from services.wecom.callback import handle_inbound, parse_wecom_xml
from services.wecom.crypto import verify_echostr
from services.wecom.inbound import DedupStore
from services.wecom.security import WecomError


def _error(exc: WecomError, status: int = 400) -> JSONResponse:
    return JSONResponse(status_code=status,
                        content={"error": {"code": exc.code, "message": exc.message}})


def create_wecom_router(*, token: str, encoding_aes_key: str, corp_id: str,
                        workspace_id: str, create_run: Callable[[dict], Awaitable[Any]],
                        dedup: DedupStore | None = None) -> APIRouter:
    router = APIRouter()
    store = dedup if dedup is not None else DedupStore()

    @router.get("/webhook/wecom")
    async def verify(request: Request):
        params = request.query_params
        try:
            plaintext = verify_echostr(
                token, params.get("timestamp", ""), params.get("nonce", ""),
                params.get("echostr", ""), params.get("msg_signature", ""),
                encoding_aes_key, corp_id)
        except WecomError as exc:
            return _error(exc)
        return PlainTextResponse(plaintext)

    @router.post("/webhook/wecom")
    async def inbound(request: Request):
        params = request.query_params
        raw = (await request.body()).decode("utf-8", errors="replace")
        try:
            encrypt = parse_wecom_xml(raw).get("Encrypt", "")
            result = handle_inbound(
                encrypt=encrypt, msg_signature=params.get("msg_signature", ""),
                timestamp=params.get("timestamp", ""), nonce=params.get("nonce", ""),
                token=token, encoding_aes_key=encoding_aes_key, corp_id=corp_id,
                workspace_id=workspace_id, request_id=f"req_{uuid.uuid4()}", dedup=store)
        except WecomError as exc:
            return _error(exc)
        if result["duplicate"]:
            return {"success": True, "duplicate": True}
        message = result["message"]
        principal = result["principal"]
        run_spec = {
            "spec_version": "1.0",
            "request_id": message["correlation"]["request_id"],
            "workspace_id": workspace_id,
            "principal": {"principal_id": principal["principal_id"], "kind": "channel",
                          "scopes": ["run:write", "run:read"]},
            "run_id": f"run_{uuid.uuid4()}",
            "parent_run_id": None,
            "session_id": f"ses_{uuid.uuid4()}",
            "messages": [{"role": "user", "content": message["text"]}],
            "model": {"name": "deepseek-v4.1-flash", "reasoning_effort": "medium", "temperature": 0.2},
            "tool_policy": {"allowed_tools": [], "approval_policy": "default"},
            "budget": {"deadline_at": "2030-01-01T00:00:00Z", "max_elapsed_ms": 600000,
                       "max_steps": 8, "max_tool_calls": 12, "max_input_tokens": 64000,
                       "max_output_tokens": 4096},
            "idempotency_key": f"wecom-{message['external_message_id']}",
            "feature_flags": {},
            "client": {"name": "atlas-wecom", "version": "0.1", "channel": "wecom"},
        }
        try:
            await create_run(run_spec)
        except Exception:  # noqa: BLE001 - run creation failure is a channel error
            return JSONResponse(status_code=502, content={"error": {
                "code": "RUN_CREATE_FAILED", "message": "wecom inbound could not create a run"}})
        return {"success": True, "duplicate": False, "run_id": run_spec["run_id"]}

    return router
