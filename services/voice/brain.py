"""Brain seam: transcript -> frozen RunSpec -> gateway run -> reply text.

Reuses the exact proven E2E path (deploy/vm202-e2e-dumate.py): POST /api/v1/runs
then poll GET /api/v1/runs/{id} to a terminal state and read output.content.
This is the frozen gateway HTTP contract; a Go rewrite keeps these calls.

Zero cost: the gateway's model owner routes to the dumate endpoint only.
The gateway token is read from env (ATLAS_GATEWAY_TOKEN) or a gitignored local
stash; it is never logged.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

# Same seeded workspace/principal the accepted E2E used.
WS = "ws_019b0000-0000-7000-8000-000000000002"
USR = "usr_019b0000-0000-7000-8000-000000000005"
# One stable session so the run store keeps the conversation (legacy projection);
# short-term context itself is carried by the messages we send (the run owner
# only persists the last user turn), so a restart keeps the transcript in the DB
# while the model's in-context window is rebuilt from HISTORY below.
SESSION_ID = "ses_019b0000-0000-7000-8000-0000000000a1"
HISTORY_TURNS = 8
SYSTEM_PROMPT = (
    "你是贾维斯，主人家里的语音助手。主人是用说的，你的回答也会被直接念出来，所以："
    "①默认中文口语，一句话到两句话说完，60 字以内；"
    "②不要列清单、不要代码块、不要念网址和长串编号；"
    "③拿不准的就直说拿不准，不要编；"
    "④主人要你详细时再展开。"
)
SCOPES = ["run:write", "run:read", "tools:execute", "memory:read", "memory:write",
          "artifacts:read", "artifacts:write", "approval:write"]


def _uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4()}"


def _rfc3339(seconds_from_now: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds_from_now)).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def load_token(root: str) -> str:
    tok = os.environ.get("ATLAS_GATEWAY_TOKEN", "").strip()
    if tok:
        return tok
    stash = os.path.join(root, "tmp", "gw-token.txt")
    if os.path.exists(stash):
        with open(stash, "r", encoding="ascii") as fh:
            return fh.read().strip()
    return ""


class Brain:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.token = token
        # In-process rolling window: (user, assistant) exchanges in order.
        self._history: list[dict] = []

    def remember(self, user_text: str, reply: str) -> None:
        if not user_text or not reply:
            return  # cancelled / failed turns never enter the context
        self._history.append({"role": "user", "content": user_text})
        self._history.append({"role": "assistant", "content": reply})
        limit = HISTORY_TURNS * 2
        if len(self._history) > limit:
            self._history = self._history[-limit:]

    def clear_history(self) -> None:
        self._history = []

    def _req(self, method: str, path: str, body=None, extra_headers=None, timeout=30):
        url = self.base_url + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(raw)
            except Exception:
                return exc.code, {"error": {"message": raw[:500]}}

    def create_run(self, transcript: str, *, allowed_tools=None, model: str | None = None,
                   reasoning_effort="high", timeout_sec=120) -> dict:
        """POST the frozen RunSpec; return {run_id, error}. run_id is available
        immediately so a barge-in can cancel it while wait_reply polls."""
        effective_model = (model or os.environ.get("LLM_MODEL") or "deepseek-v4.1-flash").strip()
        run_id = _uid("run")
        key = f"voice-{uuid.uuid4().hex[:12]}"
        spec = {
            "spec_version": "1.0",
            "request_id": _uid("req"),
            "workspace_id": WS,
            "principal": {"principal_id": USR, "kind": "user", "scopes": list(SCOPES)},
            "run_id": run_id,
            "parent_run_id": None,
            "session_id": SESSION_ID,
            "messages": ([{"role": "system", "content": SYSTEM_PROMPT}]
                         + [dict(m) for m in self._history]
                         + [{"role": "user", "content": transcript}]),
            "model": {"name": effective_model, "reasoning_effort": reasoning_effort},
            "tool_policy": {"allowed_tools": list(allowed_tools or []), "approval_policy": "default"},
            "budget": {"deadline_at": _rfc3339(timeout_sec), "max_elapsed_ms": timeout_sec * 1000,
                       "max_steps": 8, "max_tool_calls": 6,
                       "max_input_tokens": 100000, "max_output_tokens": 8000},
            "idempotency_key": key,
            # Opt-in restart-durable continuity: a run owner that supports
            # `context.session_history` rebuilds context from the session store
            # (prior turns survive restarts). The in-process `_history` above is
            # kept as a fallback so an OLDER run owner that ignores the flag still
            # receives the rolling window — backward compatible, no double count
            # (the new owner takes only the system message from spec + store).
            "feature_flags": {"context.session_history": True},
            "client": {"name": "atlas-voice", "version": "0.1"},
        }
        status, created = self._req("POST", "/api/v1/runs", spec, {"Idempotency-Key": key})
        if status not in (200, 201, 202):
            return {"run_id": run_id, "error": created.get("error") or {"message": f"HTTP {status}"}}
        return {"run_id": run_id, "error": None}

    def wait_reply(self, run_id: str, timeout_sec: int = 120, should_stop=None) -> dict:
        """Poll the run snapshot to a terminal state; read output.content.
        should_stop() lets a barge-in abort the wait early."""
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if should_stop is not None and should_stop():
                return {"run_id": run_id, "state": "interrupted", "reply": "", "error": None}
            st, snap = self._req("GET", f"/api/v1/runs/{run_id}")
            state = snap.get("state")
            if state in ("succeeded", "failed", "cancelled"):
                content = (snap.get("output") or {}).get("content") or ""
                return {"run_id": run_id, "state": state, "reply": content.strip(),
                        "error": snap.get("error")}
            time.sleep(0.4)
        return {"run_id": run_id, "state": "timeout", "reply": "", "error": None}

    def ask(self, transcript: str, **kw) -> dict:
        timeout_sec = kw.get("timeout_sec", 120)
        created = self.create_run(transcript, **kw)
        if created["error"]:
            return {"run_id": created["run_id"], "state": "create_failed", "reply": "",
                    "error": created["error"]}
        return self.wait_reply(created["run_id"], timeout_sec)

    def cancel(self, run_id: str) -> None:
        if not run_id:
            return
        try:
            self._req("POST", f"/api/v1/runs/{run_id}/cancel", {"reason": "user_barge_in"}, timeout=8)
        except Exception:
            pass  # best-effort; barge-in local stop already happened client-side