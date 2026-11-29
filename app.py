"""atlas / app.py -- Linux 原生 agent 后端（M1：17 工具 + 上下文压缩 + 记忆工具化）。

对应 Atlas OS：
  server.py                     -> 本文件
  core.inference / provider_routes -> call_llm()（OpenAI 兼容；dumate / 任意端点）
  core.stream_engine            -> /api/chat 的 SSE（session/delta/tool_call/tool_result/compact/done）
  core.context_budget/compaction -> estimate_tokens() + compact()（预算公式同 DSH）
  core.memory / memory_retrieval -> store.py + memory_save/memory_search 两个工具
  core.tools / process_safety    -> tools.py（17 个工具）

运行：uvicorn app:app --host 127.0.0.1 --port 8100
零 Key 验证：LLM_MOCK=1 uvicorn app:app --port 8100
"""
import json
import math
import os
import re
import time
import asyncio
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from store import Store
from tools import TOOLS, WORKSPACE, run_tool, set_memory_backend
from services.model.gateway import ModelGateway, ProviderConfig
from services.model.client import RemoteModelGateway
from services.run.events import EventLog
from services.run.orchestrator import AgentOrchestrator, AgentTurnRequest
from services.run.registry import RunRegistry, RunState
from services.run.sink_sqlite import SQLiteRunSink

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("ATLAS_DATA", BASE / "data"))
CFG_PATH = BASE / "config.json"
CFG = json.loads(CFG_PATH.read_text(encoding="utf-8")) if CFG_PATH.exists() else {}

BASE_URL = os.environ.get("LLM_BASE_URL", CFG.get("base_url", "https://api.deepseek.com/v1")).rstrip("/")
MODEL = os.environ.get("LLM_MODEL", CFG.get("model", "deepseek-chat"))
API_KEY = os.environ.get("LLM_API_KEY", CFG.get("api_key", ""))
REASONING = os.environ.get("LLM_REASONING_EFFORT", CFG.get("reasoning_effort", ""))
MOCK = os.environ.get("LLM_MOCK", "0") == "1"
SYSTEM = os.environ.get("ATLAS_SYSTEM",
                        "你是一个在 Linux 上运行的本地助手。回答简洁、诚实；能用工具就用工具；"
                        "改动文件前先读；不确定就说不确定。")

# ---- 上下文预算（与 DSH compaction 同构）----
CTX_WINDOW = int(os.environ.get("ATLAS_CTX", CFG.get("context_window", 1000000)))
RESERVED_OUT = int(os.environ.get("ATLAS_RESERVED", CFG.get("reserved_output", 131072)))
HEADROOM = int(os.environ.get("ATLAS_HEADROOM", CFG.get("headroom", 16384)))
KEEP_RECENT = int(os.environ.get("ATLAS_KEEP_RECENT", 6))
_pressure = max(1, CTX_WINDOW - RESERVED_OUT - HEADROOM)
COMPACT_AT = int(os.environ.get("ATLAS_COMPACT_AT",
                                min(int(0.8 * CTX_WINDOW), _pressure) or 4000))

store = Store(DATA / "atlas.db")
STARTED = time.time()
MAX_STEPS = 6
CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


def estimate_tokens(text: str) -> int:
    """粗估 token：ASCII 约 4 字符/token，CJK 约 1 字/token（对压缩判断足够）。"""
    if not text:
        return 0
    cjk = len(CJK.findall(text))
    other = len(text) - cjk
    return int(cjk + other / 3.5) + 1


@asynccontextmanager
async def lifespan(_app):
    store.init()
    set_memory_backend(lambda text, kind="fact": store.add_memory(text, kind),
                       lambda q, limit=5: store.recall(q, limit))
    yield


app = FastAPI(title="atlas", version="0.2.0", lifespan=lifespan)

RUN_REGISTRY = RunRegistry()
RUN_EVENTS = EventLog()
MODEL_GATEWAY = RemoteModelGateway() if os.environ.get("ATLAS_MODEL_SERVICE_URL") else ModelGateway()


@app.get("/status")
def status():
    return {"ok": True, "service": "atlas", "version": "0.2.0",
            "uptime_sec": int(time.time() - STARTED), "model": MODEL, "mock": MOCK,
            "tools": len(TOOLS), "ctx_window": CTX_WINDOW, "compact_at": COMPACT_AT,
            "workspace": str(WORKSPACE), **store.stats()}


@app.get("/api/config")
def config():
    return {"base_url": BASE_URL, "model": MODEL, "has_key": bool(API_KEY), "mock": MOCK,
            "reasoning_effort": REASONING or None, "ctx_window": CTX_WINDOW,
            "reserved_output": RESERVED_OUT, "headroom": HEADROOM, "compact_at": COMPACT_AT,
            "tools": [t["function"]["name"] for t in TOOLS]}


@app.get("/api/sessions")
def sessions():
    return store.list_sessions()


@app.get("/api/sessions/{sid}/messages")
def messages(sid: str):
    return store.messages(sid)


@app.get("/api/tools")
def tools_list():
    return [{"name": t["function"]["name"], "description": t["function"]["description"]} for t in TOOLS]


@app.post("/api/tools/{name}")
async def tools_invoke(name: str, body: dict):
    """直接调用工具（用于验收，不经过模型）。"""
    return {"name": name, "result": await run_in_threadpool(run_tool, name, body or {})}


@app.get("/api/memory/search")
def memory_search(q: str, limit: int = 5):
    return {"query": q, "hits": store.recall(q, limit)}


@app.get("/", response_class=HTMLResponse)
def index():
    return (BASE / "ui.html").read_text(encoding="utf-8")


# ---------------- 上下文压缩 ----------------
def build_system(user_text: str, sid: str) -> str:
    parts = [SYSTEM]
    meta = store.session_meta(sid)
    if meta.get("summary"):
        parts.append("[早前对话摘要]\n" + meta["summary"])
    mem = store.recall(user_text, 3)
    if mem:
        parts.append("[你可能记得的事]\n" + "\n".join(f"- {m}" for m in mem))
    return "\n\n".join(parts)


async def summarize_history(msgs) -> str:
    convo = "\n".join(
        f"{m.get('role')}: " + (m.get("content") or "")[:1200]
        + (f" [tool_calls: {', '.join(c['function']['name'] for c in m['tool_calls'])}]" if m.get("tool_calls") else "")
        for m in msgs)
    prompt = ("把下面这段对话压缩成要点，用于后续开新上下文时接续。必须保留："
              "①用户的目标与约束 ②已经做过的动作与产物路径 ③结论与未决问题 ④用户的偏好。"
              "用中文，不超过 250 字，不要客套。\n\n" + convo[:20000])
    if MOCK:
        return "[mock-summary] 早前对话：用户让助手在本机做了若干文件与命令操作；产物在 workspace 下；无未决问题。"
    payload = {"model": MODEL, "messages": [{"role": "user", "content": prompt}], "temperature": 0.2}
    if REASONING:
        payload["reasoning_effort"] = REASONING
    async with httpx.AsyncClient(timeout=180) as client:
        r = await client.post(f"{BASE_URL}/chat/completions", json=payload,
                              headers={"Authorization": f"Bearer {API_KEY}"})
        r.raise_for_status()
        return (r.json()["choices"][0]["message"].get("content") or "").strip()


async def maybe_compact(sid: str):
    """返回 (是否压缩, 摘要)。按预算阈值触发，保留最近 KEEP_RECENT 条原文。"""
    msgs = store.history(sid, limit=500)
    used = sum(estimate_tokens(m.get("content") or "") for m in msgs)
    if used <= COMPACT_AT or len(msgs) <= KEEP_RECENT + 1:
        return False, None
    _, ids = store.compactable(sid)
    keep_ids = set(ids[-KEEP_RECENT:]) if KEEP_RECENT else set()
    old = [m for m, mid in zip(msgs, ids) if mid not in keep_ids]
    if not old:
        return False, None
    previous_summary = store.session_meta(sid).get("summary")
    if previous_summary:
        # Feed the previous summary forward as required context; otherwise a
        # second compaction would overwrite and lose the original goals.
        old = [{
            "role": "system",
            "content": "[上一轮摘要：其中的目标、约束、产物路径和未决问题必须保留并合并]\n" + previous_summary,
        }] + old
    summary = await summarize_history(old)
    cutoff = max([mid for mid in ids if mid not in keep_ids], default=0)
    store.set_summary(sid, summary, cutoff)
    return True, summary


async def call_llm(msgs):
    """返回 (text, tool_calls)。"""
    if MOCK:
        last = msgs[-1]
        if last["role"] == "user":
            text = last["content"]
            if any(k in text for k in ("读", "文件", "file", "看", "目录")):
                return "", [{"id": "call_mock", "type": "function",
                             "function": {"name": "list_dir", "arguments": json.dumps({"path": "."})}}]
            return f"[mock] 收到：{text}（LLM_MOCK=1）", []
        tool_msgs = [m for m in msgs if m["role"] == "tool"]
        return f"[mock] 工具返回：{(tool_msgs[-1]['content'][:300] if tool_msgs else '(无)')}", []

    payload = {"model": MODEL, "messages": msgs, "tools": TOOLS, "temperature": 0.3}
    if REASONING:
        payload["reasoning_effort"] = REASONING
    async with httpx.AsyncClient(timeout=300) as client:
        r = await client.post(f"{BASE_URL}/chat/completions", json=payload,
                              headers={"Authorization": f"Bearer {API_KEY}"})
        r.raise_for_status()
        m = r.json()["choices"][0]["message"]
        return (m.get("content") or ""), (m.get("tool_calls") or [])


@app.post("/api/compact")
async def compact(sid: str):
    ok, summary = await maybe_compact(sid or store.ensure_session())
    return {"compacted": ok, "summary": summary, "compact_at": COMPACT_AT}


def _current_provider() -> ProviderConfig:
    service_url = os.environ.get("ATLAS_MODEL_SERVICE_URL")
    if service_url:
        # The model service owns the upstream key; the gateway receives only a
        # service endpoint, never a forwarded provider secret.
        return ProviderConfig("model-service", service_url, MODEL, "", REASONING or None)
    return ProviderConfig("default", BASE_URL, MODEL, API_KEY, REASONING or None)


def _legacy_run_event(event: dict):
    kind = event.get("type")
    data = event.get("payload") or {}
    if kind == "reasoning":
        return _ev("reasoning", {"reasoning_content": data.get("text", "")})
    if kind == "delta":
        return _ev("delta", {"text": data.get("text", "")})
    if kind == "tool_call":
        return _ev("tool_call", {"name": data.get("name"), "args": data.get("args") or {},
                                  "id": data.get("id")})
    if kind == "tool_result":
        return _ev("tool_result", {"name": data.get("name"),
                                    "result": (data.get("result") or "")[:3000], "id": data.get("id")})
    if kind == "provider_error":
        return _ev("error", {"stage": "llm", "message": data.get("message", "provider error")})
    if kind == "error":
        return _ev("error", {"stage": "run", "message": data.get("message", "run error")})
    return None


async def _orchestrated_chat_events(sid: str, msgs: list):
    run_id = f"run_{uuid.uuid4().hex[:20]}"
    # Additive event: legacy clients keep their unchanged session event, while
    # v1-capable clients can attach/cancel by run_id before done arrives.
    yield _ev("run", {"run_id": run_id, "session_id": sid})
    orchestrator = AgentOrchestrator(MODEL_GATEWAY, RUN_EVENTS, RUN_REGISTRY, SQLiteRunSink(store, sid))
    request = AgentTurnRequest(messages=msgs, tools=TOOLS, providers=[_current_provider()], run_id=run_id)

    async def execute_tool(name, args, *, run_id):
        return await run_in_threadpool(run_tool, name, args)

    task = asyncio.create_task(orchestrator.execute(request, execute_tool))
    cursor = 0
    while True:
        pending = RUN_EVENTS.replay(run_id, after_seq=cursor, limit=100)
        if pending:
            for event in pending:
                cursor = event["seq"]
                mapped = _legacy_run_event(event)
                if mapped:
                    yield mapped
            continue
        if task.done():
            break
        await asyncio.sleep(0.01)

    try:
        result = await task
        state = result.state.value
        error = result.error
    except Exception as exc:
        state = RunState.FAILED.value
        error = f"{type(exc).__name__}: {exc}"
        yield _ev("error", {"stage": "run", "message": error})
    yield _ev("done", {"session_id": sid, "run_id": run_id, "state": state,
                       "error": error or None, **store.stats()})


@app.get("/api/v1/runs/{run_id}")
def run_detail(run_id: str):
    record = RUN_REGISTRY.get(run_id)
    return {"run_id": record.run_id, "parent_run_id": record.parent_run_id,
            "state": record.state.value, "created_at": record.created_at,
            "updated_at": record.updated_at, "cancelling": record.cancellation.is_set()}


@app.post("/api/v1/runs/{run_id}/cancel")
async def run_cancel(run_id: str):
    record = await RUN_REGISTRY.cancel(run_id)
    return {"run_id": record.run_id, "state": record.state.value,
            "cancelling": record.cancellation.is_set()}


@app.get("/api/v1/runs/{run_id}/events")
def run_events(run_id: str, after_seq: int = 0, limit: int = 100):
    return RUN_EVENTS.replay(run_id, after_seq=after_seq, limit=limit)


@app.post("/api/chat")
async def chat(body: dict):
    user_text = (body.get("message") or "").strip()
    if not user_text:
        return {"error": "message 为空"}
    sid = store.ensure_session(body.get("session_id"))
    store.add_message(sid, "user", user_text)
    if len(user_text) > 8 and any(k in user_text for k in ("我", "记住", "喜欢")):
        store.add_memory(user_text, kind="fact", session_id=sid)

    async def events():
        yield _ev("session", {"session_id": sid})
        try:
            ok, summary = await maybe_compact(sid)
            if ok:
                yield _ev("compact", {"summary": summary, "compact_at": COMPACT_AT})
        except Exception as e:
            yield _ev("error", {"stage": "compact", "message": f"{type(e).__name__}: {e}"})

        msgs = [{"role": "system", "content": build_system(user_text, sid)}] + store.history(sid)
        if not MOCK:
            async for raw_event in _orchestrated_chat_events(sid, msgs):
                yield raw_event
            return

        # MOCK=1 keeps the frozen M0/M1 baseline behavior for golden tests.
        for _ in range(MAX_STEPS):
            try:
                text, calls = await call_llm(msgs)
            except Exception as e:
                yield _ev("error", {"stage": "llm", "message": f"{type(e).__name__}: {e}"})
                break
            if text:
                for i in range(0, len(text), 24):
                    yield _ev("delta", {"text": text[i:i + 24]})
                store.add_message(sid, "assistant", text)
            if not calls:
                break
            msgs.append({"role": "assistant", "content": text or "", "tool_calls": calls})
            store.add_message(sid, "assistant", text or "", tool_calls=calls)
            for c in calls:
                name = c["function"]["name"]
                try:
                    args = json.loads(c["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                yield _ev("tool_call", {"name": name, "args": args, "id": c.get("id")})
                # 工具是同步阻塞的，必须丢线程池，否则会卡死事件循环（自己请求自己会超时）
                result = await run_in_threadpool(run_tool, name, args)
                yield _ev("tool_result", {"name": name, "result": result[:3000], "id": c.get("id")})
                store.add_message(sid, "tool", result, tool_call_id=c.get("id"), name=name)
                msgs.append({"role": "tool", "tool_call_id": c.get("id"), "name": name, "content": result})
        yield _ev("done", {"session_id": sid, **store.stats()})

    return StreamingResponse(events(), media_type="text/event-stream")


def _ev(kind: str, data: dict) -> str:
    return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"