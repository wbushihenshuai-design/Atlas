#!/usr/bin/env python3
"""Real browser acceptance on VM202: visible Chromium on Xvfb :98 via the owner API.

Proves the product's own path end to end: launch (real process, DevTools port from
DevToolsActivePort) -> observe (url/title/screenshot hash) -> screenshot bytes ->
actions (navigate/type/screenshot) -> close (only its own pid, nothing left behind).
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8114"
H = {
    "X-Principal-ID": "usr_00000000-0000-7000-8000-000000000001",
    "X-Workspace-ID": "ws_00000000-0000-7000-8000-000000000001",
    "X-Request-ID": "req_00000000-0000-7000-8000-000000000004",
    "Content-Type": "application/json",
}
fails: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + ((" :: " + detail) if detail else ""))
    if not ok:
        fails.append(name)


def req(method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, headers=H, method=method)
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def j(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    status, raw = req(method, path, body)
    try:
        return status, json.loads(raw)
    except Exception:  # noqa: BLE001
        return status, {"raw": raw[:300].decode("utf-8", "replace")}


def chrome_count() -> int:
    out = subprocess.run(["pgrep", "-c", "-f", "atlas-browser-profile"],
                         capture_output=True, text=True)
    try:
        return int((out.stdout or "0").strip() or 0)
    except ValueError:
        return 0


def main() -> int:
    page = "http://127.0.0.1:8899/"

    print("== 1. capabilities ==")
    status, caps = j("GET", "/internal/v1/browser/capabilities")
    check("capabilities 200 + chromium executable found",
          status == 200 and caps.get("executable"), json.dumps(caps)[:160])

    print("== 2. launch (visible window on Xvfb) ==")
    status, launch = j("POST", "/internal/v1/browser/launch",
                       {"url": page, "headless": False})
    check("launch 200 with pid/debug_port/ws_endpoint",
          status == 200 and launch.get("pid") and launch.get("debug_port")
          and launch.get("ws_endpoint"), f"status={status} {json.dumps(launch)[:220]}")
    if status != 200:
        return 1
    pid = launch["pid"]
    check("debug port is not the 9222 default", int(launch["debug_port"]) != 9222,
          str(launch.get("debug_port")))
    time.sleep(1.0)

    print("== 3. observe ==")
    status, obs = j("GET", "/internal/v1/browser/observe")
    check("observe bound target with url/title",
          status == 200 and obs.get("bound") is True and "127.0.0.1:8899" in (obs.get("url") or ""),
          f"status={status} {json.dumps(obs)[:220]}")

    print("== 4. screenshot bytes ==")
    status, raw = req("GET", "/internal/v1/browser/screenshot")
    is_png = raw[:8] == b"\x89PNG\r\n\x1a\n"
    check("GET /screenshot returns real PNG", status == 200 and is_png,
          f"status={status} bytes={len(raw)}")
    if is_png:
        open("/tmp/browser-accept.png", "wb").write(raw)

    print("== 5. actions: navigate + type + screenshot ==")
    status, body = j("POST", "/internal/v1/browser/actions", {"actions": [
        {"kind": "navigate", "url": "http://127.0.0.1:8899/second.html"},
        {"kind": "type", "text": "ATLAS-BROWSER-TYPE-OK"},
        {"kind": "screenshot"},
    ]})
    results = body.get("results") or []
    check("three actions all ok, stopped_at null",
          status == 200 and body.get("stopped_at") is None
          and len(results) == 3 and all(r.get("ok") for r in results),
          json.dumps(body)[:260])

    print("== 6. close only our own process ==")
    status, closed = j("POST", "/internal/v1/browser/close", {"pid": pid})
    check("close reports closed", status == 200 and closed.get("closed") is True,
          json.dumps(closed)[:160])
    time.sleep(1.0)
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                           capture_output=True, text=True)
    raw_state = (state.stdout or "").strip()
    # A zombie (`Z`) is already dead: close killed it and the OS holds the entry
    # only until the parent reaps. Anything else still running is a real leak.
    gone = state.returncode != 0 or raw_state == "" or raw_state.startswith("Z")
    check("launched chromium is gone (no live process)", gone,
          f"ps stat={raw_state or '<none>'} rc={state.returncode}")

    print()
    print("RESULT:", "ALL_PASS" if not fails else ("FAILED: " + ", ".join(fails)))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())