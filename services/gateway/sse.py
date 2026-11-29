"""Incremental SSE parsing/serialization for the v1 run-event stream.

The legacy proxy passes upstream bytes through untouched (zero re-encoding);
this module is only used where the gateway must inspect envelopes (reasoning
filtering, run/workspace binding checks) on ``/api/v1/runs/{id}/events``.
Events are yielded as soon as a complete block arrives — never buffered to
the end of the stream.
"""
from __future__ import annotations

import codecs
import json
from dataclasses import dataclass


@dataclass
class SseEvent:
    data: str
    event: str | None = None
    id: str | None = None
    retry: int | None = None


class SseParser:
    """Feed raw bytes, get complete SSE events. Handles split UTF-8 and CRLF."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buffer = ""
        self._pending_cr = False

    def feed(self, chunk: bytes) -> list[SseEvent]:
        text = self._decoder.decode(chunk)
        if self._pending_cr:
            text = "\r" + text
            self._pending_cr = False
        # A trailing CR may be the first half of a CRLF split across chunks;
        # hold it back instead of normalizing it to a line break prematurely.
        if text.endswith("\r"):
            text = text[:-1]
            self._pending_cr = True
        self._buffer += text.replace("\r\n", "\n").replace("\r", "\n")
        events: list[SseEvent] = []
        while True:
            index = self._buffer.find("\n\n")
            if index < 0:
                break
            block = self._buffer[:index]
            self._buffer = self._buffer[index + 2:]
            event = _parse_block(block)
            if event is not None:
                events.append(event)
        return events


def _parse_block(block: str) -> SseEvent | None:
    data_lines: list[str] = []
    event_name: str | None = None
    event_id: str | None = None
    retry: int | None = None
    for line in block.split("\n"):
        if not line or line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            data_lines.append(value)
        elif field == "event":
            event_name = value
        elif field == "id":
            event_id = value
        elif field == "retry" and value.isdigit():
            retry = int(value)
    if not data_lines and event_name is None and event_id is None:
        return None
    return SseEvent(data="\n".join(data_lines), event=event_name, id=event_id, retry=retry)


def serialize(event: SseEvent) -> str:
    lines: list[str] = []
    if event.id is not None:
        lines.append(f"id: {event.id}")
    if event.event is not None:
        lines.append(f"event: {event.event}")
    if event.retry is not None:
        lines.append(f"retry: {event.retry}")
    for data_line in event.data.split("\n"):
        lines.append(f"data: {data_line}")
    return "\n".join(lines) + "\n\n"


def format_legacy_event(kind: str, data: dict) -> str:
    """Legacy wire format: ``event: <kind>\\ndata: <single-json-object>\\n\\n``."""
    return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"