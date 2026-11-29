"""WeCom inbound dedup + principal mapping (P16).

Dedup by (channel, external_message_id): a repeated callback returns the original
receipt and never creates a second run. External users map to a deterministic
``chn_`` principal bound to the server-configured workspace; the callback's
self-reported workspace/scope is never trusted (contracts §企业微信).
"""
from __future__ import annotations

import hashlib
from collections import OrderedDict


class DedupStore:
    """Bounded in-memory dedup for the safety core.

    Production must persist (channel, external_message_id) uniquely across restarts
    (SQLite owner table); this bounded core prevents unbounded growth and models
    the claim semantics. Eviction is FIFO and only bounds memory.
    """

    def __init__(self, max_entries: int = 100_000):
        self._seen: OrderedDict[tuple[str, str], bool] = OrderedDict()
        self._max = max_entries

    def claim(self, channel: str, external_message_id: str) -> bool:
        """Return True the first time a message is seen; False for a duplicate."""
        key = (channel, external_message_id)
        if key in self._seen:
            return False
        self._seen[key] = True
        if len(self._seen) > self._max:
            self._seen.popitem(last=False)
        return True


def map_principal(channel: str, external_user_id: str, workspace_id: str) -> dict:
    """Map an external user to a channel principal with minimal server-bound scope.

    The principal id is deterministic per (channel, external_user); workspace and
    scopes come from server configuration, never from the callback body.
    """
    digest = hashlib.sha256(f"{channel}:{external_user_id}".encode("utf-8")).hexdigest()[:32]
    return {
        "principal_id": f"chn_{digest}",
        "kind": "channel",
        "scopes": ["run:write"],
        "workspace_id": workspace_id,
    }
