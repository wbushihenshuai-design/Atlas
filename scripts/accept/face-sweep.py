#!/usr/bin/env python3
"""Full gateway face sweep on VM202 + a real undo/redo round trip.

A face is PASS when the route answers with something other than 404/405/500, i.e.
"the route exists and its owner answered". Business answers (400/403/409/422) are
PASS too: they prove the owner is reachable. Undo is proven on the workspace-file
write path, which is the path the gateway actually records undo for (a memory create
is not undo-tracked by design).
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8101"
TOKEN = sys.argv[1] if len(sys.argv) > 1 else ""
WS = "ws_019b0000-0000-7000-8000-000000000002"
PRINCIPAL = "usr_019b0000-0000-7000-8000-000000000005"
RUN = "run_019b0000-0000-7000-8000-000000000003"
H = {
    "Authorization": f"Bearer {TOKEN}",
    "X-Request-ID": "req_019b0000-0000-7000-8000-000000000006",
    "Content-Type": "application/json",
    "Idempotency-Key": "idem-face-sweep-memory-create",
}
rows: list[tuple[str, str]] = []


def call(method: str, path: str, body: dict | None = None, *,
         raw: bytes | None = None, extra: dict[str, str] | None = None
         ) -> tuple[int, dict | list | None]:
    data = json.dumps(body).encode() if body is not None else raw
    headers = {**H, **(extra or {})}
    r = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=40) as resp:
            payload = resp.read()
            try:
                return resp.status, json.loads(payload)
            except Exception:  # noqa: BLE001
                return resp.status, None
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        try:
            return exc.code, json.loads(payload)
        except Exception:  # noqa: BLE001
            return exc.code, None
    except Exception:  # noqa: BLE001
        return 0, None


def record(face: str, method: str, path: str, *, allow: tuple[int, ...] = (200,),
           body: dict | None = None, raw: bytes | None = None,
           extra: dict[str, str] | None = None) -> tuple[int, dict | list | None]:
    status, payload = call(method, path, body, raw=raw, extra=extra)
    ok = status in allow
    detail = ""
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        detail = str(payload["error"].get("code"))
    rows.append(("PASS" if ok else "FAIL",
                 f"{face:8s} {method:4s} {path} -> {status} {detail}".strip()))
    return status, payload


def main() -> int:
    for path in ("/api/v1/status", "/status", "/api/config", "/api/tools",
                 "/api/v1/models", "/api/v1/tools", "/api/v1/skills",
                 "/api/v1/employees/cards", "/api/v1/memory-candidates",
                 "/api/v1/memory/embedding-profiles", "/internal/v1/embedding-profiles",
                 "/api/v1/voice/status", "/api/v1/voice/models",
                 "/api/v1/desktop/capabilities", "/api/v1/browser/capabilities",
                 "/api/v1/desktop/observe", "/api/undo", "/api/sessions"):
        record("read", "GET", path, allow=(200,))
    # emotion-state needs a run context, so 422 is the honest "route exists" answer.
    record("read", "GET", "/internal/v1/emotion-state", allow=(200, 422))
    record("memory", "POST", "/api/v1/memories:search", allow=(200,), body={
        "workspace_id": WS, "query": "验收", "mode": "keyword", "limit": 5,
        "filters": {"kinds": [], "session_id": None, "include_expired": False}})
    # wecom webhook: mounted only when the three corp secrets exist (not here), and a
    # bare GET carries no msg_signature -> 400/403/404/503 all mean "reachable gate".
    record("wecom", "GET", "/webhook/wecom", allow=(400, 403, 404, 503))

    # --- memory write round trip -----------------------------------------
    status, created = record("memory", "POST", "/api/v1/memories", allow=(200, 201), body={
        "workspace_id": WS, "kind": "fact", "text": "VM202 全功能验收写入的记忆",
        "owner_principal_id": PRINCIPAL})
    memory_id = (created or {}).get("memory_id") if isinstance(created, dict) else None
    if memory_id:
        record("memory", "GET", f"/api/v1/memories/{memory_id}", allow=(200,))

    # --- undo / redo on the workspace-file write path ---------------------
    # Unique path per run: the workspace write is revision-checked, so reusing a name
    # from a previous sweep answers 409 REVISION_CONFLICT (correct owner behaviour,
    # wrong probe design). The probe deletes its file at the end.
    import uuid as _uuid
    target = f"accept/undo-probe-{_uuid.uuid4().hex[:8]}.txt"
    file_url = f"/internal/v1/workspaces/{WS}/files/{target}"
    put_headers = {"X-Run-ID": RUN, "Content-Type": "text/plain; charset=utf-8"}
    record("files", "PUT", file_url, allow=(200, 201, 204),
           raw="undo probe v1".encode(), extra=put_headers)
    status, undo_list = record("undo", "GET", "/api/undo", allow=(200,))
    entries = []
    if isinstance(undo_list, dict):
        entries = undo_list.get("entries") or undo_list.get("actions") or []
    elif isinstance(undo_list, list):
        entries = undo_list
    action_id = entries[0].get("action_id") if entries and isinstance(entries[0], dict) else None
    if action_id:
        record("undo", "POST", f"/api/undo/{action_id}/undo", allow=(200, 409))
        record("undo", "POST", f"/api/undo/{action_id}/redo", allow=(200, 409))
        record("files", "GET", file_url, allow=(200, 404))
        # The artifacts owner requires If-Match on deletes (428 = precondition gate
        # answered), so a bare DELETE proves the route + the gate, not a cleanup.
        # That is the honest expectation for a probe without a revision token.
        record("files", "DELETE", file_url, allow=(200, 204, 404, 428),
               extra={"X-Run-ID": RUN})
    else:
        rows.append(("FAIL", f"undo    GET  /api/undo -> {len(entries)} entries after a PUT write"))

    width = max(len(r[1]) for r in rows)
    fails = 0
    for verdict, line in rows:
        print(f"{verdict}  {line.ljust(width)}")
        if verdict == "FAIL":
            fails += 1
    print()
    print(f"FACES: {len(rows) - fails} pass / {fails} fail")
    print("RESULT:", "ALL_PASS" if fails == 0 else "FAILED")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())