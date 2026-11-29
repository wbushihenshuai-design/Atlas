"""True OpenAI-compatible streaming client and incremental SSE parser.

The parser is deliberately independent from HTTP so it can be contract-tested
with golden frames. It separates reasoning_content from content and aggregates
streaming tool_calls by their `index`.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, Iterable, Iterator, List, Optional

import httpx


class ModelGatewayError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None, body: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.body = body[:2000]


@dataclass
class ToolCallBuffer:
    call_id: str = ""
    call_type: str = "function"
    name: str = ""
    arguments: str = ""
    started: bool = False

    def as_tool_call(self) -> Dict[str, Any]:
        return {
            "id": self.call_id,
            "type": self.call_type,
            "function": {"name": self.name, "arguments": self.arguments},
        }


@dataclass
class OpenAIStreamParser:
    """Incrementally converts provider data frames to normalized stream events."""

    tools: Dict[int, ToolCallBuffer] = field(default_factory=dict)
    finish_reason: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None

    def feed_payload(self, payload: str) -> Iterator[Dict[str, Any]]:
        if payload == "[DONE]":
            yield {"type": "provider_done"}
            return
        try:
            frame = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise ModelGatewayError(f"Invalid provider JSON frame: {exc}") from exc

        if frame.get("error"):
            raise ModelGatewayError(str(frame["error"]))
        if frame.get("usage") is not None:
            self.usage = frame["usage"]
            yield {"type": "usage", "usage": self.usage}

        choices = frame.get("choices") or []
        if not choices:
            # Some providers send usage-only frames with no choices.
            return
        choice = choices[0]
        delta = choice.get("delta") or {}

        # One frame may contain several facets; preserve all of them.
        if delta.get("role"):
            yield {"type": "role", "role": delta["role"]}
        reasoning = delta.get("reasoning_content")
        if reasoning:
            yield {"type": "reasoning", "text": reasoning}
        content = delta.get("content")
        if content:
            yield {"type": "delta", "text": content}

        for item in delta.get("tool_calls") or []:
            index = item.get("index", 0)
            buf = self.tools.setdefault(index, ToolCallBuffer())
            fn = item.get("function") or {}
            if item.get("id"):
                buf.call_id = item["id"]
            if item.get("type"):
                buf.call_type = item["type"]
            if fn.get("name"):
                buf.name = fn["name"]
            if "arguments" in fn and fn["arguments"] is not None:
                buf.arguments += str(fn["arguments"])
            if not buf.started and (buf.call_id or buf.name):
                buf.started = True
                yield {
                    "type": "tool_call_start",
                    "index": index,
                    "id": buf.call_id,
                    "name": buf.name,
                }
            if "arguments" in fn and fn["arguments"] is not None:
                yield {"type": "tool_call_delta", "index": index, "arguments": str(fn["arguments"])}

        reason = choice.get("finish_reason")
        if reason:
            self.finish_reason = reason
            yield {"type": "finish", "reason": reason}

    def final_tool_calls(self) -> List[Dict[str, Any]]:
        return [self.tools[index].as_tool_call() for index in sorted(self.tools)]

    def validated_tool_calls(self) -> List[Dict[str, Any]]:
        """Return calls only when every arguments payload is valid JSON."""
        calls = self.final_tool_calls()
        for call in calls:
            try:
                json.loads(call["function"]["arguments"] or "{}")
            except json.JSONDecodeError as exc:
                name = call["function"]["name"] or "<unknown>"
                raise ModelGatewayError(f"Invalid JSON arguments for tool {name}: {exc}") from exc
        return calls


class SSEDecoder:
    """Stateful SSE decoder used one line at a time without buffering a response."""

    def __init__(self) -> None:
        self._data_parts: List[str] = []

    def feed(self, raw: str) -> List[str]:
        line = raw.rstrip("\r\n")
        if not line:
            if not self._data_parts:
                return []
            payload = "\n".join(self._data_parts)
            self._data_parts = []
            return [payload]
        if line.startswith(":"):
            return []
        if line.startswith("data:"):
            self._data_parts.append(line[5:].lstrip())
        # Other SSE fields belong to the run/event layer.
        return []

    def close(self) -> List[str]:
        if not self._data_parts:
            return []
        payload = "\n".join(self._data_parts)
        self._data_parts = []
        return [payload]


def iter_sse_data(lines: Iterable[str]) -> Iterator[str]:
    """Yield logical `data:` payloads from a complete iterable of SSE lines."""
    decoder = SSEDecoder()
    for line in lines:
        yield from decoder.feed(line)
    yield from decoder.close()


async def stream_chat_completions(
    client: httpx.AsyncClient,
    url: str,
    payload: Dict[str, Any],
    headers: Dict[str, str],
) -> AsyncIterator[Dict[str, Any]]:
    """POST a streaming chat request and yield normalized events as they arrive.

    The response context is closed on normal completion, errors, and caller
    cancellation. No full-response buffering or artificial chunking is used.
    """
    request_payload = dict(payload)
    request_payload["stream"] = True
    parser = OpenAIStreamParser()
    decoder = SSEDecoder()
    terminal_seen = False
    try:
        async with client.stream("POST", url, json=request_payload, headers=headers) as response:
            if response.status_code != 200:
                body = await response.aread()
                raise ModelGatewayError(
                    f"Model gateway returned HTTP {response.status_code}",
                    status_code=response.status_code,
                    body=body.decode("utf-8", "replace"),
                )
            async for line in response.aiter_lines():
                for data in decoder.feed(line):
                    for event in parser.feed_payload(data):
                        if event["type"] == "provider_done":
                            terminal_seen = True
                        yield event
            for data in decoder.close():
                for event in parser.feed_payload(data):
                    if event["type"] == "provider_done":
                        terminal_seen = True
                    yield event
    except httpx.HTTPError as exc:
        raise ModelGatewayError(f"Model gateway transport error: {exc}", body=str(exc)) from exc

    if not terminal_seen and parser.finish_reason is None:
        raise ModelGatewayError("Upstream closed before a terminal frame; the answer is truncated")
    yield {"type": "upstream_closed", "finish_reason": parser.finish_reason}
