"""Legacy SQLite RunSink used by the gateway compatibility adapter.

It is deliberately owned by the run layer. Other services must not import the
legacy Store or touch its database directly.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from services.run.registry import RunState
from store import Store


class SQLiteRunSink:
    def __init__(self, store: Store, session_id: str):
        self.store = store
        self.session_id = session_id

    async def assistant_message(self, run_id: str, content: str, *, reasoning: str = "",
                                tool_calls: Optional[List[Dict[str, Any]]] = None) -> None:
        self.store.add_message(
            self.session_id,
            "assistant",
            content,
            tool_calls=tool_calls,
            reasoning_content=reasoning or None,
        )

    async def tool_message(self, run_id: str, name: str, result: str, *, tool_call_id: str = "") -> None:
        self.store.add_message(
            self.session_id,
            "tool",
            result,
            tool_call_id=tool_call_id or None,
            name=name,
        )

    async def finish_run(self, run_id: str, state: RunState, *, error: str = "") -> None:
        # The legacy schema has no runs table. Touch only the session timestamp;
        # the v1 run registry persists the authoritative run state separately.
        self.store.ensure_session(self.session_id)
