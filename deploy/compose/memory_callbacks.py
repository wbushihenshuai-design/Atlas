"""tools -> memory owner callbacks (INTEGRATION-NOTES #13 wiring).

LegacyAdapter invokes these synchronously inside asyncio.to_thread, so they
use a short-lived sync httpx.Client with trust_env=False (VM202 has no proxy
env; loopback must never be rerouted). Only contract DTOs cross the boundary.

Callback contract (services/tools/README.md):
    callback(*, workspace_id, run_id, principal, **tool_arguments)
    -> str | {"output": ..., "text": ..., "artifacts": [...]}
Any exception maps to UPSTREAM_UNAVAILABLE (memory_save records effect unknown).
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

import httpx

from deploy.compose.common import env

_MEMORY_URL = env("ATLAS_TOOLS_MEMORY_URL", "http://127.0.0.1:8104")
_TIMEOUT = httpx.Timeout(30.0, connect=5.0)


def _headers(workspace_id: str, run_id: str, principal: dict[str, Any], request_id: str) -> dict[str, str]:
    return {
        "X-Request-ID": request_id,
        "X-Workspace-ID": workspace_id,
        "X-Principal-ID": principal.get("principal_id", ""),
        "X-Principal-Kind": principal.get("kind", "user"),
        "X-Scopes": ",".join(sorted(principal.get("scopes", []))),
        "X-Run-ID": run_id,
        "Content-Type": "application/json",
    }


def _post(path: str, *, workspace_id: str, run_id: str, principal: dict[str, Any],
          body: dict[str, Any], extra_headers: dict[str, str] | None = None) -> Any:
    from services.run.ids import new_id

    request_id = new_id("req")
    headers = _headers(workspace_id, run_id, principal, request_id)
    if extra_headers:
        headers.update(extra_headers)
    with httpx.Client(timeout=_TIMEOUT, trust_env=False) as client:
        response = client.post(f"{_MEMORY_URL}{path}", headers=headers, json=body)
    if response.status_code >= 400:
        # Preserve the owner envelope code for diagnostics; never leak bodies
        # into tool text beyond the structured code/message.
        try:
            error = response.json().get("error", {})
            raise RuntimeError(f"memory owner {path} failed: {error.get('code', response.status_code)}")
        except (ValueError, AttributeError):
            raise RuntimeError(f"memory owner {path} failed: HTTP {response.status_code}") from None
    return response.json()


def memory_save(*, workspace_id: str, run_id: str, principal: dict[str, Any],
                text: str, kind: str = "fact") -> dict[str, Any]:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    record = _post(
        "/internal/v1/memories",
        workspace_id=workspace_id, run_id=run_id, principal=principal,
        body={
            "workspace_id": workspace_id,
            "owner_principal_id": principal.get("principal_id", ""),
            "kind": kind,
            "text": text,
            "visibility": "principal",
            "source_run_id": run_id,
        },
        extra_headers={"Idempotency-Key": f"toolsave-{run_id}-{digest}"},
    )
    memory_id = record.get("memory_id", "")
    return {"output": record, "text": f"OK: 已保存记忆 {memory_id}（{kind}）"}


def memory_search(*, workspace_id: str, run_id: str, principal: dict[str, Any],
                  query: str, limit: int = 5) -> dict[str, Any]:
    result = _post(
        "/internal/v1/memories:search",
        workspace_id=workspace_id, run_id=run_id, principal=principal,
        body={"workspace_id": workspace_id, "query": query, "mode": "hybrid", "limit": limit},
    )
    hits = result.get("hits", [])
    lines = []
    for index, hit in enumerate(hits, 1):
        text = hit.get("text", "") if isinstance(hit, dict) else str(hit)
        lines.append(f"{index}. {text}")
    text = "\n".join(lines) if lines else "(无匹配记忆)"
    return {"output": result, "text": text}