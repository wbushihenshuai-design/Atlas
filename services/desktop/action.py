"""DesktopAction canonical hashing + approval classification (P06).

Aligns with contracts/channel-audio-desktop.md §计算机动作与 ApprovalRef and
schemas/desktop-action.schema.json. The action hash binds the ApprovalRef to the
exact canonical fields; any change to session/target/kind/arguments/workspace
invalidates a prior approval. The assistant prepares actions but never approves.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

READ_ONLY_KINDS = {"screenshot", "wait"}
SIDE_EFFECT_KINDS = {"click", "double_click", "type", "key", "scroll", "launch"}
# Intent that must always be approved by the user personally (never auto/policy).
ALWAYS_INTENTS = {"submit", "send", "delete", "payment", "credential", "pay", "transfer"}


def canonical_action_sha256(*, desktop_session_id: str, target: dict[str, Any], kind: str,
                            arguments: dict[str, Any], workspace_id: str) -> str:
    payload = {
        "desktop_session_id": desktop_session_id,
        "target": target,
        "kind": kind,
        "arguments": arguments,
        "workspace_id": workspace_id,
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def approval_requirement(kind: str, arguments: dict[str, Any] | None) -> str:
    """Return 'never' | 'policy' | 'always' for an action kind + arguments.

    Read-only actions need no approval; side-effect actions need at least policy;
    submit/send/delete/payment/credential intent forces 'always' (user personally).
    """
    if kind in READ_ONLY_KINDS:
        return "never"
    args = arguments if isinstance(arguments, dict) else {}
    intent = str(args.get("intent", "")).lower()
    if intent in ALWAYS_INTENTS:
        return "always"
    for key, value in args.items():
        if str(key).lower() in ALWAYS_INTENTS and value:
            return "always"
    if kind in SIDE_EFFECT_KINDS:
        return "policy"
    return "policy"
