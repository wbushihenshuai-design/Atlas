"""Cross-language probe for internal/legacysessions (frozen M1 session/stats shapes).

Run from the repo root:  python internal/legacysessions/testdata/probe_legacysessions.py

Executes the REAL owner code that produces the frozen M1 legacy projections:

  - ``store.Store`` (the monolith file imported read-only by the run owner):
    ``list_sessions`` / ``messages`` / ``history`` / ``compactable`` /
    ``session_meta`` / ``set_summary`` / ``ensure_session`` against a throwaway
    SQLite file under this testdata directory;
  - ``services.run.repository.RunRepository.stats`` (the two-key projection that
    deliberately drops the store's ``memories`` count);
  - ``services.run.service.RunService.compact`` end-to-end (real service, real
    repository, real ``store.history``/``compactable``/``set_summary``) with a
    fake ``model.stream_generate`` seam that records the summarization prompt and
    a second fresh-database run whose ``_summarize`` is replaced by a recorder so
    the exact ``old`` message list handed to the model is pinned;
  - ``services.run.service.RunService.sessions`` / ``messages`` / ``stats``
    (the aggregation quartet delegation) with a fake memory-client seam;
  - ``services.run.execution.estimate_tokens`` (the compaction budget heuristic);
  - ``services.run.ids.SESSION_ID_RE`` plus the real inline session-id guard of
    ``services/run/router.py`` (endpoint functions called directly with a fake
    request: no FastAPI server, no socket);
  - ``services.gateway.legacy._sessions_url`` (P01 opt-in target selection) with
    a duck-typed state/request, and the real ``create_legacy_router`` route table;
  - the real ``services.run.router.create_router`` route table (session quartet
    paths + methods).

Only the JSON config/db files are real I/O and they live in a TemporaryDirectory
under this testdata directory (auto-cleaned; nothing outside internal/ is
touched). ``uuid4`` and the clock-derived fields that would make the output
non-reproducible are either patched (uuid) or never printed (``updated_at`` of a
freshly ensured session); two runs are byte-identical.

Each case prints one JSON line {"case", "out"}; the literal outputs are the
alignment pins hardcoded in internal/legacysessions/*_test.go.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import platform
import sys
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
TESTDATA = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import services.gateway.legacy as legacy_mod  # noqa: E402
from services.gateway.errors import GatewayError  # noqa: E402
from services.run.config import RunConfig  # noqa: E402
from services.run.context import RequestContext  # noqa: E402
from services.run.errors import RunError  # noqa: E402
from services.run.execution import estimate_tokens  # noqa: E402
from services.run.ids import SESSION_ID_RE  # noqa: E402
from services.run.repository import RunRepository  # noqa: E402
from services.run.router import create_router  # noqa: E402
from services.run.service import RunService  # noqa: E402
from store import Store  # noqa: E402

WS = "ws_019b0000-0000-7000-8000-000000000002"
USR = "usr_019b0000-0000-7000-8000-000000000005"
CTX = RequestContext(
    request_id="req_019b0000-0000-7000-8000-0000000000aa",
    workspace_id=WS, principal_id=USR, scopes=["run:read", "run:write"],
)

TMP = Path(tempfile.mkdtemp(prefix="probe_legacysessions_", dir=TESTDATA))


def dump(value):
    """json.dumps(ensure_ascii=False, separators=(",",":")) — the wire projection."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False, sort_keys=True))


def raised(fn):
    """Contract-error snapshot: class + status/code/message/retryable/details."""
    try:
        return {"raised": False, "value": fn()}
    except RunError as exc:
        return {
            "raised": True, "kind": "RunError", "status_code": exc.status_code,
            "code": exc.code, "message": exc.message, "retryable": exc.retryable,
        }
    except GatewayError as exc:
        return {
            "raised": True, "kind": "GatewayError", "status_code": exc.status_code,
            "code": exc.code, "message": exc.message, "retryable": exc.retryable,
        }


# --------------------------------------------------------------------------- db
def make_store(name):
    path = TMP / f"{name}.db"
    store = Store(path)
    store.init()
    return store, path


def insert_session(store, sid, *, title, updated_at, summary=None, upto=None, created_at=1000.0):
    with store._conn() as conn:
        conn.execute(
            "INSERT INTO sessions(id,title,created_at,updated_at,summary,compacted_upto) VALUES(?,?,?,?,?,?)",
            (sid, title, created_at, updated_at, summary, upto),
        )


def insert_message(store, sid, role, content, *, created_at=1000.0, tool_calls=None,
                   tool_call_id=None, name=None, reasoning=None):
    with store._conn() as conn:
        conn.execute(
            """INSERT INTO messages(session_id,role,content,tool_calls,tool_call_id,name,
                                    reasoning_content,created_at) VALUES(?,?,?,?,?,?,?,?)""",
            (sid, role, content, json.dumps(tool_calls) if tool_calls else None, tool_call_id,
             name, reasoning, created_at),
        )


# ------------------------------------------------------------------ 0. banner
emit("python", {"platform": sys.platform, "version": platform.python_version(),
                "implementation": platform.python_implementation()})

# ------------------------------------------------------------- 1. constants
# RunConfig() defaults for the compaction budget (__post_init__ derives compact_at
# when it is <= 0: min(int(0.8*ctx_window), ctx_window-reserved_output-headroom)).
default_config = RunConfig()
emit("config_defaults", {
    "ctx_window": default_config.ctx_window,
    "reserved_output": default_config.reserved_output,
    "headroom": default_config.headroom,
    "compact_at": default_config.compact_at,
    "keep_recent": default_config.keep_recent,
})

# ------------------------------------------------------- 2. token heuristic
token_texts = [
    "", "hello", "你好", "a你b", "😀", "line\nbreak", "   ",
    "\u3400", "\u33ff", "\u9fff", "\ua000", "\uf8ff", "\uf900", "\ufaff", "\uffff",
    "中文中文中文中文", "abc中文def", "x" * 100,
]
emit("estimate_tokens", [
    {"text": t, "tokens": estimate_tokens(t)} for t in token_texts
])

# -------------------------------------------------------- 3. session shapes
shape_store, shape_path = make_store("shapes")
SID_A = "s_aaaaaaaaaaaa"
SID_B = "s_bbbbbbbbbbbb"
SID_C = "s_cccccccccccc"
for index in range(55):
    insert_session(shape_store, f"s_{index:012x}", title=f"title-{index}",
                   updated_at=2000.0 + index)
# NULLable columns: title NULL, summary NULL, compacted_upto NULL vs a summarized row.
insert_session(shape_store, SID_A, title=None, updated_at=3000.5, summary=None, upto=None)
insert_session(shape_store, SID_B, title="有摘要", updated_at=3000.25, summary="SUM", upto=7)
insert_session(shape_store, SID_C, title="t", updated_at=3000.25, summary=None, upto=0)
# Empty-string title/summary: `summary IS NOT NULL` is TRUE for '', so has_summary
# is 1 even though Python truthiness of '' is false.
SID_E = "s_121212121212"
insert_session(shape_store, SID_E, title="", updated_at=3100.0, summary="", upto=0)

default_sessions = shape_store.list_sessions()
emit("sessions_default", {
    "count": len(default_sessions),
    "ids": [row["id"] for row in default_sessions],
    "keys": list(default_sessions[0].keys()),
})
for limit in (4, 0, -1):
    rows = shape_store.list_sessions(limit=limit)
    emit(f"sessions_limit[{limit}]", {"count": len(rows), "json": dump(rows)})
emit("sessions_empty_title_summary", {"json": dump(shape_store.list_sessions(limit=1))})

# ORDER BY updated_at DESC ties: SQLite keeps the scan (rowid) order for equal
# keys; observed here, pinned, and documented as not guaranteed by SQL.
ties_store, _ = make_store("ties")
insert_session(ties_store, "s_ttttttttttt1", title="first", updated_at=4000.5)
insert_session(ties_store, "s_ttttttttttt2", title="second", updated_at=4000.5)
insert_session(ties_store, "s_ttttttttttt3", title="third", updated_at=4000.5)
insert_session(ties_store, "s_ttttttttttt0", title="early", updated_at=4000.25)
emit("sessions_ties", {
    "all": [row["id"] for row in ties_store.list_sessions()],
    "limited": [row["id"] for row in ties_store.list_sessions(limit=2)],
})

# -------------------------------------------------------- 4. message shapes
SID_MSG = "s_dddddddddddd"
insert_message(shape_store, SID_MSG, "user", "hi", created_at=1100.5)
insert_message(
    shape_store, SID_MSG, "assistant", "call", created_at=1100.75,
    tool_calls=[{"id": "call_1", "type": "function",
                 "function": {"name": "ls", "arguments": "{\"path\":\".\"}"}}],
    reasoning="思考",
)
insert_message(shape_store, SID_MSG, "tool", "out", created_at=1101.0,
               tool_call_id="call_1", name="ls")
insert_message(shape_store, "s_eeeeeeeeeeee", "user", "other", created_at=1102.0)
emit("messages_full", {
    "json": dump(shape_store.messages(SID_MSG)),
    "keys": list(shape_store.messages(SID_MSG)[0].keys()),
    "history": dump(shape_store.history(SID_MSG, limit=500)),
})
emit("messages_empty", {"json": dump(shape_store.messages("s_ffffffffffff"))})
emit("session_meta_missing", {"value": shape_store.session_meta("s_ffffffffffff")})
emit("compactable", {
    "a": {"meta": shape_store.session_meta(SID_A),
          "compactable": {"upto": shape_store.compactable(SID_A)[0],
                          "ids": shape_store.compactable(SID_A)[1]}},
    "b": {"meta": shape_store.session_meta(SID_B),
          "compactable": {"upto": shape_store.compactable(SID_B)[0],
                          "ids": shape_store.compactable(SID_B)[1]}},
    "msg": {"meta": shape_store.session_meta(SID_MSG),
            "compactable": {"upto": shape_store.compactable(SID_MSG)[0],
                            "ids": shape_store.compactable(SID_MSG)[1]}},
})

# ------------------------------------------------------------- 5. sid format
class FakeUUID4:
    hex = "0123456789abcdef" * 2


sid_store, _ = make_store("sids")
real_uuid4 = uuid.uuid4
uuid.uuid4 = lambda: FakeUUID4()
try:
    generated = sid_store.ensure_session()
    generated_empty = sid_store.ensure_session(sid="")
finally:
    uuid.uuid4 = real_uuid4
explicit = sid_store.ensure_session(sid="s_0123456789ab")
explicit_again = sid_store.ensure_session(sid="s_0123456789ab")
emit("ensure_session", {
    "generated": generated,
    "generated_empty": generated_empty,
    "explicit": explicit,
    "explicit_again": explicit_again,
    "rows": [row["id"] for row in sid_store.list_sessions()],
})

sid_candidates = [
    "s_0123456789ab",
    "ses_01234567-89ab-cdef-0123-456789abcdef",
    "s_0123456789AB",
    "s_0123456789ab\n",
    "s_0123456789ab ",
    "s_0123456789a",
    "s_0123456789abc",
    "s_",
    "",
    "ses_01234567-89AB-cdef-0123-456789abcdef",
    "S_0123456789ab",
    "ses_0123456789abcdef0123456789abcdef",
]
emit("session_id_re", [
    {"sid": sid, "valid": SESSION_ID_RE.fullmatch(sid) is not None} for sid in sid_candidates
])


# ------------------------------------------------------ 6. compact aggregation
class FakeModel:
    """Records the summarization prompt; yields pinned deltas."""

    def __init__(self, deltas=("[PINNED-SUMMARY", " OK]")):
        self.deltas = list(deltas)
        self.prompts: list[str] = []

    async def stream_generate(self, **kwargs):
        self.prompts.append(kwargs["messages"][0]["content"])
        for text in self.deltas:
            yield {"type": "delta", "text": text}


def make_service(db_path, *, compact_at, keep_recent):
    config = RunConfig(db_path=str(db_path), compact_at=compact_at, keep_recent=keep_recent)
    return RunService(config, repository=RunRepository(config.db_path))


def populate_plain(store, count=6, *, session=True):
    sid = "s_0123456789ab"
    if session:
        insert_session(store, sid, title="新会话", updated_at=1000.0)
    for index in range(1, count + 1):
        role = "user" if index % 2 else "assistant"
        insert_message(store, sid, role, f"u{index}", created_at=1000.0 + index)
    return sid


def populate_tool_calls(store):
    sid = "s_0123456789ab"
    insert_session(store, sid, title="新会话", updated_at=1000.0)
    content = [("user", "hi"), ("assistant", "call"), ("tool", "out"),
               ("user", "again"), ("assistant", "ok"), ("user", "last")]
    for index, (role, text) in enumerate(content, start=1):
        tool_calls = None
        tool_call_id = None
        name = None
        if role == "assistant" and index == 2:
            tool_calls = [{"id": "call_1", "type": "function",
                           "function": {"name": "ls", "arguments": "{}"}}]
        if role == "tool":
            tool_call_id, name = "call_1", "ls"
        insert_message(store, sid, role, text, created_at=1000.0 + index,
                       tool_calls=tool_calls, tool_call_id=tool_call_id, name=name)
    return sid


def populate_window(store, count=502):
    sid = "s_0123456789ab"
    insert_session(store, sid, title="新会话", updated_at=1000.0)
    for index in range(1, count + 1):
        insert_message(store, sid, "user", f"m{index}", created_at=1000.0 + index)
    return sid


def compact_case(name, populate, *, compact_at, keep_recent, previous_summary=None, digest=False):
    """Runs the REAL RunService.compact twice: once with the real _summarize
    (fake model seam records the prompt) and once on a fresh identical database
    with _summarize replaced by a recorder (the exact `old` list becomes visible).

    digest=True keeps the pin line small for the 500-message window case: message
    lists are pinned as a sha256 over "role: content" lines plus first/last items.
    """
    def convo_digest(messages):
        lines = "\n".join(f"{m.get('role')}: {m.get('content')}" for m in messages)
        return hashlib.sha256(lines.encode("utf-8")).hexdigest()

    def ids_digest(ids):
        return hashlib.sha256(",".join(str(i) for i in ids).encode("utf-8")).hexdigest()

    sid = "s_0123456789ab"
    # run A: real _summarize (real prompt construction) with a fake model seam.
    store_a, path_a = make_store(f"{name}_a")
    populate(store_a)
    if previous_summary is not None:
        store_a.set_summary(sid, previous_summary[0], previous_summary[1])
    history_before = store_a.history(sid, limit=500)
    compactable = store_a.compactable(sid)
    meta_before = store_a.session_meta(sid)
    used = sum(estimate_tokens(m.get("content") or "") for m in history_before)
    service_a = make_service(path_a, compact_at=compact_at, keep_recent=keep_recent)
    model_a = FakeModel()
    service_a.model = model_a
    payload = asyncio.run(service_a.compact(sid, CTX))

    # run B: fresh identical database, _summarize replaced by a recorder → the
    # exact `old` list (which messages are fed) is observable.
    store_b, path_b = make_store(f"{name}_b")
    populate(store_b)
    if previous_summary is not None:
        store_b.set_summary(sid, previous_summary[0], previous_summary[1])
    service_b = make_service(path_b, compact_at=compact_at, keep_recent=keep_recent)
    captured = {}

    async def record(messages, ctx):
        captured["old"] = messages
        return "[PINNED-SUMMARY]"

    service_b._summarize = record
    payload_b = asyncio.run(service_b.compact(sid, CTX))

    old = captured.get("old")
    after = store_b.history(sid, limit=500)
    out = {
        "compactable": {"upto": compactable[0], "ids": compactable[1]},
        "meta_before": meta_before,
        "used": used,
        "payload": dump(payload),
        "prompt": model_a.prompts[0] if model_a.prompts else None,
        "payload_recorded": dump(payload_b),
        "meta_after": store_b.session_meta(sid),
    }
    if digest:
        out.pop("prompt", None)  # kept as prompt_digest/prompt_chars below
        out["compactable"] = {"upto": compactable[0], "count": len(compactable[1]),
                             "first": compactable[1][0] if compactable[1] else None,
                             "last": compactable[1][-1] if compactable[1] else None,
                             "digest": ids_digest(compactable[1])}
        out["history_before"] = {
            "count": len(history_before), "digest": convo_digest(history_before),
            "first": history_before[0] if history_before else None,
            "last": history_before[-1] if history_before else None,
        }
        out["old"] = {"count": len(old) if old is not None else None,
                      "digest": convo_digest(old) if old is not None else None,
                      "first": old[0] if old else None,
                      "last": old[-1] if old else None}
        out["history_after"] = {
            "count": len(after), "digest": convo_digest(after),
            "contents": [m.get("content") for m in after],
        }
        out["prompt_digest"] = (hashlib.sha256(model_a.prompts[0].encode("utf-8")).hexdigest()
                                if model_a.prompts else None)
        out["prompt_chars"] = len(model_a.prompts[0]) if model_a.prompts else None
    else:
        out["history_before"] = dump(history_before)
        out["old"] = dump(old) if old is not None else None
        out["history_after"] = dump(after)
    emit(f"compact:{name}", out)


compact_case("tokens_gate", populate_plain, compact_at=100, keep_recent=2)
compact_case("count_gate", populate_plain, compact_at=1, keep_recent=10)
compact_case("happy", populate_plain, compact_at=3, keep_recent=2)
compact_case("keep_zero", lambda store: populate_plain(store, count=4), compact_at=1, keep_recent=0)
compact_case("keep_negative", lambda store: populate_plain(store, count=4), compact_at=1, keep_recent=-1)
compact_case("previous_summary", populate_plain, compact_at=3, keep_recent=2,
             previous_summary=("PREV-SUMMARY", 2))
compact_case("tool_calls", populate_tool_calls, compact_at=3, keep_recent=2)
compact_case("missing_session", lambda store: populate_plain(store, count=0, session=False),
             compact_at=1, keep_recent=2)
compact_case("window_500", populate_window, compact_at=1, keep_recent=2, digest=True)
compact_case("window_500_keep_zero", populate_window, compact_at=1, keep_recent=0, digest=True)

# A compaction always writes through store.set_summary; the run owner never deletes
# the original rows (compatibility.md: 摘要只是模型上下文索引，原文不删).
summary_store, summary_path = make_store("summary_write")
sid = populate_plain(summary_store)
summary_service = make_service(summary_path, compact_at=3, keep_recent=2)
summary_service.model = FakeModel()
asyncio.run(summary_service.compact(sid, CTX))
emit("summary_write", {
    "messages_rows": dump(summary_store.messages(sid)),
    "meta": summary_store.session_meta(sid),
    "history": dump(summary_store.history(sid, limit=500)),
    "second_compact": dump(asyncio.run(summary_service.compact(sid, CTX))),
})

# --------------------------------------------------------------- 7. stats face
stats_store, stats_path = make_store("stats")
STATS_SID = "s_000000000000"
insert_session(stats_store, STATS_SID, title="t0", updated_at=2000.0)
for index in range(2):
    insert_session(stats_store, f"s_{0x100 + index:012x}", title=f"t{index}", updated_at=3000.0 + index)
for index in range(5):
    insert_message(stats_store, STATS_SID, "user", f"m{index}")
repository = RunRepository(stats_path)
repository.init()
emit("repository_stats", {"json": dump(repository.stats()), "keys": list(repository.stats().keys())})
emit("store_stats", {"json": dump(stats_store.stats())})


class FakeMemory:
    def __init__(self, count):
        self.count = count

    async def count_memories(self, workspace_id, headers, *, stats_path="", request_id=""):
        return self.count


stats_service = RunService(RunConfig(db_path=str(stats_path)), repository=repository)
stats_service.memory = FakeMemory(7)
emit("service_stats", {"json": dump(asyncio.run(stats_service.stats(CTX)))})
emit("service_sessions", {"json": dump(stats_service.sessions(CTX))})
emit("service_messages", {"json": dump(stats_service.messages(STATS_SID, CTX))})

# ------------------------------------------- 8. run router: session id guard
class FakeRunService:
    def __init__(self):
        self.config = SimpleNamespace(
            feature_flags={}, workspace_id=WS, principal_id=USR,
        )
        self.seen: list = []

    def sessions(self, ctx):
        return ["<sessions>"]

    def messages(self, sid, ctx):
        self.seen.append(("messages", sid))
        return []

    async def compact(self, sid, ctx):
        self.seen.append(("compact", sid))
        return {"compacted": False}

    async def stats(self, ctx):
        return {"sessions": 0}


class FakeRequest:
    def __init__(self, query=None):
        self.headers = {}
        self.query_params = query or {}
        self.client = None

    async def body(self):
        return b""


fake_service = FakeRunService()
run_router = create_router(fake_service)
emit("run_router_sessions_routes", [
    {"path": route.path, "methods": sorted(route.methods or [])}
    for route in run_router.routes
    if "sessions" in route.path or route.path.endswith("/stats")
])


def call_endpoint(path, sid):
    route = next(route for route in run_router.routes if route.path == path)
    fake_service.seen.clear()
    outcome = raised(lambda: asyncio.run(route.endpoint(sid, FakeRequest())))
    if not outcome["raised"]:
        outcome = {"raised": False, "seen": list(fake_service.seen)}
    return outcome


sid_guard = {}
for candidate in ("s_0123456789ab", "ses_01234567-89ab-cdef-0123-456789abcdef",
                  "s_0123456789AB", "s_0123456789ab\n", "s_0123456789a",
                  "s_0123456789abc", "", "bad"):
    sid_guard[candidate] = call_endpoint("/internal/v1/sessions/{sid}/messages", candidate)
emit("run_router_sid_guard", sid_guard)
emit("run_router_sid_guard_compact", {
    "invalid": call_endpoint("/internal/v1/sessions/{sid}/compact", "s_0123456789AB"),
    "valid": call_endpoint("/internal/v1/sessions/{sid}/compact", "s_0123456789ab"),
})

# --------------------------------------- 9. gateway legacy target selection
class FakeState:
    def __init__(self, sessions_v1, run_url):
        self.config = SimpleNamespace(legacy_sessions_v1=sessions_v1, run_url=run_url)


class FakeGatewayRequest:
    def __init__(self, query):
        self.url = SimpleNamespace(query=query)


def sessions_url(sessions_v1, run_url, internal_path, query):
    state = FakeState(sessions_v1, run_url)
    request = FakeGatewayRequest(query)
    return raised(lambda: legacy_mod._sessions_url(state, request, internal_path))


emit("sessions_url", {
    "disabled": sessions_url(False, "http://127.0.0.1:8102", "/internal/v1/sessions", "limit=5"),
    "no_query": sessions_url(True, "http://127.0.0.1:8102", "/internal/v1/sessions", ""),
    "with_query": sessions_url(True, "http://127.0.0.1:8102", "/internal/v1/sessions", "a=1&b=2"),
    "trailing_slash": sessions_url(True, "http://127.0.0.1:8102/", "/internal/v1/sessions/", "x=1"),
    "messages": sessions_url(True, "http://run:8102", "/internal/v1/sessions/s_0123456789ab/messages", ""),
    "missing_upstream": sessions_url(True, "", "/internal/v1/sessions", ""),
})

legacy_router = legacy_mod.create_legacy_router(
    SimpleNamespace(config=SimpleNamespace(legacy_tools_enabled=True, workspace_id=WS,
                                           ui_path="ui.html")),
    SimpleNamespace(),
)
emit("legacy_router_routes", [
    {"path": route.path, "methods": sorted(route.methods or [])}
    for route in legacy_router.routes
])

print(f"# probe dir: {TMP.name}", file=sys.stderr)
import shutil  # noqa: E402

shutil.rmtree(TMP, ignore_errors=True)