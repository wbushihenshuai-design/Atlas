"""Employee-card chat from spec §5.4 R6/R7 (0x24dd4ad7/0x24dd5113/0x24dd534b).

Chat is conversation ONLY: her own model (default when unset), no tools, no model call
when idle, no files outside her own workspace, no dispatching, no supervisor memory or
keys. [告诉主管:…] is surfaced to the supervisor; [记住:…] stores non-conflicting rules.
Card fields can never be changed from the conversation path (R4).
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from pathlib import Path
from typing import Any, Callable

from services.employees.cards import (
    SYSTEM_BLOCKED_REPLY,
    read_profile,
    remember_rule,
    write_profile,
)
from services.employees.models import EmployeeError

CHAT_TIMEOUT_SECONDS = 90
CHAT_TIMEOUT_REPLY = "她这次没回上来，过一会儿再试"
AUTH_REFUSAL_PREFIX = "没认证、锁着屏或不在这台电脑上，"
AUTH_VERBS = {"view": "看不了", "clear": "清不了", "chat": "聊不了", "edit": "改不了", "avatar": "换不了头像"}
HISTORY_LIMIT = 40

_SUPERVISOR_TAG = re.compile(r"\[告诉主管\s*[:：]\s*([^\]]+)\]")
_REMEMBER_TAG = re.compile(r"\[记住\s*[:：]\s*([^\]]+)\]")

CHAT_SYSTEM_PROMPT = (
    "你现在是在员工卡里跟老板聊天，这里不干活、不碰文件、不派活；能做什么、不能做什么由系统卡着"
    "（不删不移文件、只写自己的工作间、碰不到主管的记忆和钥匙、查看型改不了文件），"
    "老板让你做系统不让的，就说这是系统卡着的、做不了；要干活的事请老板跟主管说，或者你告诉主管。"
    "要让主管知道一件事，在回复末尾写 [告诉主管:一句话]；老板教的不冲突的规矩写 [记住:一句话]，"
    "冲突的不写、直接说做不了。"
)


def auth_refusal(session: dict[str, Any] | None, action: str = "view") -> str | None:
    """spec §5.4 0x24a35211 family: unauthenticated / locked screen / not on this machine."""
    verb = AUTH_VERBS.get(action, AUTH_VERBS["view"])
    if not session or not session.get("authenticated") or session.get("locked") or not session.get("local"):
        return AUTH_REFUSAL_PREFIX + verb
    return None


def parse_chat_tags(reply: str) -> dict[str, list[str]]:
    return {
        "supervisor_messages": [item.strip() for item in _SUPERVISOR_TAG.findall(reply or "")],
        "remember_requests": [item.strip() for item in _REMEMBER_TAG.findall(reply or "")],
    }


class EmployeeCardChat:
    def __init__(
        self,
        repository: Any,
        model: Any,
        models: Any,
        *,
        default_model_ref: str = "",
        key_resolver: Callable[[str, str], str] | None = None,
        workspace_root: str | Path | None = None,
        chat_timeout: float = CHAT_TIMEOUT_SECONDS,
    ):
        self.repository = repository
        self.model = model
        self.models = models
        self.default_model_ref = default_model_ref
        self.key_resolver = key_resolver
        self.workspace_root = Path(workspace_root) if workspace_root else None
        self.chat_timeout = chat_timeout
        self._history: dict[str, list[dict[str, Any]]] = {}

    async def send(self, employee_id: str, user_text: str, *, session: dict[str, Any] | None = None) -> dict[str, Any]:
        refusal = auth_refusal(session, "chat")
        if refusal:
            return {"reply": refusal, "model_called": False, "supervisor_messages": [], "remembered": [], "refused_rules": []}
        # Removed employees stay removed: this lookup never recreates their folder.
        card = self.repository.get_employee(employee_id)
        if not user_text or not user_text.strip():
            return {"reply": "", "model_called": False, "supervisor_messages": [], "remembered": [], "refused_rules": []}

        model_ref = (card.get("model_ref") or "").strip() or self.default_model_ref
        if not model_ref:
            raise EmployeeError("MODEL_NOT_CONFIGURED", f"{card['name']}的模型没配好（没有可用的默认模型）")
        configs = list(self.models.configs(model_ref))
        if self.key_resolver is not None:
            # R3: the key is fetched fresh for every conversation turn, never stored.
            configs = [dataclasses.replace(config, api_key=self.key_resolver(config.provider_id, config.model))
                       for config in configs]

        profile = read_profile(self.workspace_root, employee_id) if self.workspace_root else {}
        rules = profile.get("remembered_rules") or []
        system = CHAT_SYSTEM_PROMPT + ("\n老板教过的规矩：" + "；".join(rules) if rules else "")
        history = self._history.setdefault(employee_id, [])
        messages = [{"role": "system", "content": system}, *history, {"role": "user", "content": user_text}]

        async def collect() -> str:
            parts: list[str] = []
            stream = self.model.stream_with_failover(configs, messages, [], temperature=0.7)
            try:
                async for event in stream:
                    if event.get("type") == "delta":
                        parts.append(event.get("text", ""))
            finally:
                close = getattr(stream, "aclose", None)
                if close:
                    await close()
            return "".join(parts)

        try:
            reply = await asyncio.wait_for(collect(), self.chat_timeout)
        except (TimeoutError, asyncio.TimeoutError):
            return {"reply": CHAT_TIMEOUT_REPLY, "model_called": True, "supervisor_messages": [],
                    "remembered": [], "refused_rules": []}

        tags = parse_chat_tags(reply)
        remembered: list[str] = []
        refused: list[str] = []
        if tags["remember_requests"] and self.workspace_root is not None:
            profile = dict(profile)
            changed = False
            for rule in tags["remember_requests"]:
                ok, reason = remember_rule(profile, rule)
                if ok:
                    remembered.append(rule)
                    changed = True
                else:
                    refused.append(reason or SYSTEM_BLOCKED_REPLY)
            if changed:
                write_profile(self.workspace_root, employee_id, profile)

        history.append({"role": "user", "content": user_text})
        history.append({"role": "assistant", "content": reply})
        del history[:-HISTORY_LIMIT]
        if self.workspace_root is not None:
            self._append_chat_log(employee_id, user_text, reply)
        return {"reply": reply, "model_called": True, "supervisor_messages": tags["supervisor_messages"],
                "remembered": remembered, "refused_rules": refused}

    def _append_chat_log(self, employee_id: str, user_text: str, reply: str) -> None:
        # Chat only ever writes inside her own workspace folder.
        path = self.workspace_root / "employees" / employee_id / "chat.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"user": user_text, "assistant": reply}, ensure_ascii=False) + "\n")