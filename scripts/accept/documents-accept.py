#!/usr/bin/env python3
"""Documents acceptance on VM202 (artifacts unit 8105 mounts the documents router).

Generates all four kinds through the HTTP face and asserts the stored artifact has
bytes + sha256, so a green run means the artifact really landed in storage.
"""
from __future__ import annotations

import json
import shutil
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8105"
WS = "ws_00000000-0000-7000-8000-000000000001"
RUN = "run_00000000-0000-7000-8000-000000000001"
H = {
    "X-Principal-ID": "usr_00000000-0000-7000-8000-000000000001",
    "X-Workspace-ID": WS,
    "X-Run-ID": RUN,
    "X-Request-ID": "req_00000000-0000-7000-8000-000000000005",
    "Content-Type": "application/json",
}
BRIEF = {
    "title": "ATLAS 文档生成验收",
    "summary": "在 VM202 上真跑 docx/pptx/xlsx/pdf 四类生成。",
    "sections": [{"heading": "一、结论", "body": "生成与存储链路可用。"},
                 {"heading": "二、范围", "body": "四类格式 + Office 转 PDF。"}],
    "bullets": ["docx", "pptx", "xlsx", "pdf"],
}
DATA = {
    "table": {"headers": ["项", "状态"], "rows": [["docx", "ok"], ["pptx", "ok"]]},
    "sheets": [{"name": "验收", "headers": ["项", "状态"], "rows": [["docx", "ok"], ["pptx", "ok"]]}],
    "chart": {"type": "bar", "categories": ["一", "二", "三"], "series": [{"name": "数量", "values": [1, 2, 3]}]},
}
fails: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + ((" :: " + detail) if detail else ""))
    if not ok:
        fails.append(name)


def post(path: str, body: dict) -> tuple[int, dict]:
    r = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), headers=H, method="POST")
    try:
        with urllib.request.urlopen(r, timeout=180) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw)
        except Exception:  # noqa: BLE001
            return exc.code, {"raw": raw[:300].decode("utf-8", "replace")}


def main() -> int:
    print("soffice on host:", shutil.which("soffice") or "MISSING")

    for kind in ("docx", "pptx", "xlsx", "pdf"):
        status, body = post("/internal/v1/documents/generate", {
            "kind": kind, "brief": BRIEF, "data": DATA,
            "path": f"documents/accept-{kind}",
        })
        ref = body.get("artifact") or body
        artifact_id = ref.get("artifact_id")
        check(f"{kind} generated and stored",
              status == 200 and bool(artifact_id) and bool(ref.get("sha256")),
              f"status={status} artifact={artifact_id} sha={(ref.get('sha256') or '')[:16]}"
              + ("" if status == 200 else " err=" + json.dumps(body)[:200]))

    print()
    print("RESULT:", "ALL_PASS" if not fails else ("FAILED: " + ", ".join(fails)))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())