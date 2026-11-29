"""Frozen legacy SSE projection: run.* event envelopes -> old UI events.

Mapping source: contracts/compatibility.md ("/api/chat 请求与 SSE" table).
This is the adapter core for the strangler switch from proxy mode to a
v1-backed legacy mode. Wave 1 wires legacy routes as a reverse proxy to M1;
the projection is implemented and unit-tested here so the switch only needs
the run session/stats internal APIs (proposed in README.md).

Hard rules:
- ``delta`` maps content only; ``reasoning_content_delta`` is never exposed.
- ``tool_result.result`` is the ToolResult.text projection truncated to 3000
  characters to protect the old UI.
- ``error.stage`` is restricted to compact|llm|tool|run; no internal stacks.
- No new required fields are added to legacy events.
"""
from __future__ import annotations

from typing import Any

LEGACY_ERROR_STAGES = ("compact", "llm", "tool", "run")
TOOL_RESULT_MAX_CHARS = 3000


def project_run_event(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    """Project one durable run event envelope to zero or more legacy events.

    Each returned item is ``{"event": <kind>, "data": <dict>}``. Terminal
    events project to ``[]`` here; the caller synthesizes the legacy ``done``
    event (it needs session stats owned by the run service).
    """
    kind = envelope.get("type")
    payload = envelope.get("payload") or {}

    if kind == "run.compacted":
        return [{"event": "compact", "data": {
            "summary": payload.get("summary", ""),
            "compact_at": payload.get("compact_at"),
        }}]

    if kind == "run.output.delta":
        text = payload.get("content_delta") or ""
        if not text:
            return []
        return [{"event": "delta", "data": {"text": text}}]

    if kind == "run.tool.call":
        return [{"event": "tool_call", "data": {
            "name": payload.get("name"),
            "args": payload.get("arguments") or {},
            "id": payload.get("call_id"),
        }}]

    if kind == "run.tool.result":
        result = payload.get("result") or {}
        text = result.get("text") or ""
        return [{"event": "tool_result", "data": {
            "name": payload.get("name"),
            "result": text[:TOOL_RESULT_MAX_CHARS],
            "id": payload.get("call_id"),
        }}]

    if kind == "run.failed":
        error = payload.get("error") or {}
        details = error.get("details") or {}
        stage = details.get("stage")
        if stage not in LEGACY_ERROR_STAGES:
            stage = "run"
        message = error.get("message") or "run failed"
        return [{"event": "error", "data": {"stage": stage, "message": str(message)[:1024]}}]

    # run.queued / run.started / run.message.completed / run.approval.required /
    # run.cancel_requested / run.child.cancel_requested / run.recovered /
    # run.succeeded / run.cancelled / stream.* have no legacy wire equivalent.
    return []


def legacy_done(session_id: str, stats: dict[str, Any]) -> dict[str, Any]:
    """The legacy terminal event; ``stats`` carries sessions/messages/memories counts."""
    return {"event": "done", "data": {
        "session_id": session_id,
        "sessions": stats.get("sessions", 0),
        "messages": stats.get("messages", 0),
        "memories": stats.get("memories", 0),
    }}


def legacy_session(session_id: str) -> dict[str, Any]:
    return {"event": "session", "data": {"session_id": session_id}}