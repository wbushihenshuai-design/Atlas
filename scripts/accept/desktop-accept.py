#!/usr/bin/env python3
"""Real desktop acceptance on VM202 (Xvfb :98 + GTK fixture + AT-SPI).

Drives the desktop owner over HTTP exactly like the gateway would:

1. capabilities -> backend atspi_xtest, backend_available true
2. observe      -> finds the GTK fixture window and its Entry/Button nodes
3. click without an approval_ref -> 403 APPROVAL_REQUIRED (never silently executes)
4. type (Unicode text) with a correctly bound approval_ref -> succeeded
5. click the button with a correctly bound approval_ref -> succeeded
6. observe again -> the Label now reads "结果: <typed text>"  (real proof)
7. key (ctrl+a) + wait + screenshot -> all succeed, PNG written

Everything here is the product's own code path: canonical hash comes from
``services.desktop.action``, so the approval binding is not re-implemented.
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

BASE = "http://127.0.0.1:8110"
WS = "ws_00000000-0000-7000-8000-000000000001"
PRINCIPAL = "usr_00000000-0000-7000-8000-000000000001"
SESSION = "dsk_00000000-0000-7000-8000-000000000001"
HEADERS = {
    "X-Principal-ID": PRINCIPAL,
    "X-Workspace-ID": WS,
    "X-Request-ID": "req_00000000-0000-7000-8000-000000000002",
    "Content-Type": "application/json",
}

from services.desktop.action import canonical_action_sha256  # noqa: E402

fails: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + ((" :: " + detail) if detail else ""))
    if not ok:
        fails.append(name)


def req(method: str, path: str, body: dict | None = None) -> tuple[int, bytes, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, headers=HEADERS, method=method)
    try:
        with urllib.request.urlopen(r, timeout=40) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers or {})


def now_iso(offset_s: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_s)).strftime("%Y-%m-%dT%H:%M:%SZ")


def build(action_id: str, kind: str, target: dict, arguments: dict, *,
          approve: bool) -> tuple[dict, dict | None]:
    sha = canonical_action_sha256(
        desktop_session_id=SESSION, target=target, kind=kind,
        arguments=arguments, workspace_id=WS)
    action = {
        "action_id": action_id, "request_id": HEADERS["X-Request-ID"],
        "run_id": "run_00000000-0000-7000-8000-000000000001", "workspace_id": WS,
        "principal": {"principal_id": PRINCIPAL, "kind": "user",
                      "scopes": ["run:read", "run:write"]},
        "desktop_session_id": SESSION, "target": target, "kind": kind,
        "arguments": arguments, "action_sha256": sha, "approval_ref": None,
        "idempotency_key": "idem-" + uuid.uuid4().hex, "deadline_at": now_iso(120),
    }
    approval = None
    if approve:
        approval = {
            "approval_id": "apr_" + str(uuid.uuid4()), "workspace_id": WS,
            "action_sha256": sha, "approved_by": PRINCIPAL,
            "approved_at": now_iso(-10), "expires_at": now_iso(300),
        }
    return action, approval


def act(action: dict, approval: dict | None) -> tuple[int, dict]:
    status, raw, _ = req("POST", "/internal/v1/desktop/actions",
                         {"action": action, "approval_ref": approval})
    try:
        return status, json.loads(raw)
    except Exception:  # noqa: BLE001
        return status, {"raw": raw[:200].decode("utf-8", "replace")}


def main() -> int:
    print("== 1. capabilities ==")
    status, raw, _ = req("GET", "/internal/v1/desktop/capabilities")
    caps = json.loads(raw)
    check("capabilities 200 + backend atspi_xtest + available",
          status == 200 and caps.get("backend") == "atspi_xtest"
          and caps.get("backend_available") is True, json.dumps(caps)[:160])

    print("== 2. observe ==")
    status, raw, _ = req("GET", "/internal/v1/desktop/observe")
    obs = json.loads(raw)
    windows = obs.get("windows") or []
    win = next((w for w in windows if w.get("source") == "atspi"
                and "ATLAS Desktop Fixture" in (w.get("name") or "")), None)
    check("observe finds the GTK fixture window", win is not None,
          "windows=" + str([w.get("name") for w in windows])[:200])
    if win is None:
        return 1
    # Nodes live on the top-level `controls` list (filtered by window_id); the window
    # record itself carries no children — that is the enumerate contract.
    nodes = [c for c in (obs.get("controls") or []) if c.get("window_id") == win.get("window_id")]
    print("   nodes:", [(n.get("role"), n.get("name"), n.get("editable")) for n in nodes][:8])
    entry_node = next((n for n in nodes if n.get("role") in ("entry text", "text", "entry")), None) \
        or next((n for n in nodes if n.get("editable")), None)
    button_node = next((n for n in nodes if "button" in (n.get("role") or "")), None)
    label_node = next((n for n in nodes if n.get("role") == "label"), None)
    check("entry node found", entry_node is not None, str(entry_node)[:160])
    check("button node found", button_node is not None, str(button_node)[:160])
    check("label node found", label_node is not None, str(label_node)[:160])
    if not (entry_node and button_node and label_node):
        return 1
    window_id = win.get("window_id") or ""
    target = {"backend": "atspi_xtest", "window_id": window_id, "element_id": None}

    print("== 3. click without approval -> 403 ==")
    action, _ = build("act_" + str(uuid.uuid4()), "click",
                      {**target, "element_id": button_node["node_id"]}, {"intent": "click"},
                      approve=False)
    status, body = act(action, None)
    check("unapproved click is refused with APPROVAL_REQUIRED",
          status == 403 and (body.get("error") or {}).get("code") == "APPROVAL_REQUIRED",
          f"status={status} body={json.dumps(body)[:160]}")

    print("== 4. type Unicode text with approval ==")
    text = "你好 ATLAS 桌面 OK"
    action, approval = build("act_" + str(uuid.uuid4()), "type",
                             {**target, "element_id": entry_node["node_id"]},
                             {"text": text}, approve=True)
    status, body = act(action, approval)
    check("type succeeded", status == 200 and body.get("status") == "succeeded",
          f"status={status} body={json.dumps(body, ensure_ascii=False)[:220]}")

    print("== 5. click confirm button with approval ==")
    action, approval = build("act_" + str(uuid.uuid4()), "click",
                             {**target, "element_id": button_node["node_id"]},
                             {"intent": "click"}, approve=True)
    status, body = act(action, approval)
    check("button click succeeded", status == 200 and body.get("status") == "succeeded",
          f"status={status} body={json.dumps(body)[:220]}")

    print("== 6. observe again: label must echo the typed text ==")
    time.sleep(0.4)
    status, raw, _ = req("GET", "/internal/v1/desktop/observe")
    obs2 = json.loads(raw)
    win2 = next((w for w in (obs2.get("windows") or []) if w.get("source") == "atspi"
                  and "ATLAS Desktop Fixture" in (w.get("name") or "")), None)
    labels = [c.get("name") for c in (obs2.get("controls") or [])
              if c.get("window_id") == (win2 or {}).get("window_id") and c.get("role") == "label"]
    check("label echoes typed text (real input injection)",
          any(text in (name or "") for name in labels), str(labels)[:200])

    print("== 7. key / wait / screenshot ==")
    action, approval = build("act_" + str(uuid.uuid4()), "key",
                             {**target, "element_id": entry_node["node_id"]},
                             {"keys": ["ctrl+a"]}, approve=True)
    status, body = act(action, approval)
    check("key ctrl+a succeeded", status == 200 and body.get("status") == "succeeded",
          f"status={status} body={json.dumps(body)[:160]}")

    action, _ = build("act_" + str(uuid.uuid4()), "wait", target, {"ms": 50}, approve=False)
    status, body = act(action, None)
    check("wait succeeded without approval", status == 200 and body.get("status") == "succeeded",
          f"status={status} body={json.dumps(body)[:160]}")

    action, _ = build("act_" + str(uuid.uuid4()), "screenshot", target, {}, approve=False)
    status, body = act(action, None)
    shot_obs = (body.get("observation") or {})
    check("screenshot succeeded", status == 200 and body.get("status") == "succeeded"
          and shot_obs.get("sha256"), f"status={status} obs={json.dumps(shot_obs)[:200]}")

    status, raw, hdrs = req("GET", "/internal/v1/desktop/screenshot")
    ok_png = raw[:8] == b"\x89PNG\r\n\x1a\n"
    check("GET /screenshot returns PNG bytes", status == 200 and ok_png,
          f"status={status} bytes={len(raw)} sha={hashlib.sha256(raw).hexdigest()[:16]}")
    if ok_png:
        open("/tmp/desktop-accept.png", "wb").write(raw)
        print("   saved /tmp/desktop-accept.png", len(raw), "bytes")

    print()
    print("RESULT:", "ALL_PASS" if not fails else ("FAILED: " + ", ".join(fails)))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())