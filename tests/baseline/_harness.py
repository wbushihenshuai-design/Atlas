"""Isolated public-API harness for the M0/M1 golden baseline."""
import gc
import importlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

# Importing app/tools must not write bytecode beside the frozen production sources.
sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"


def load_json(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def load_jsonl(name):
    return [json.loads(line) for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines() if line]


def parse_sse(text):
    events = []
    for block in text.replace("\r\n", "\n").strip().split("\n\n"):
        kind = None
        data = []
        for line in block.splitlines():
            if line.startswith("event: "):
                kind = line[7:]
            elif line.startswith("data: "):
                data.append(line[6:])
        if kind is not None:
            events.append({"event": kind, "data": json.loads("\n".join(data))})
    return events


def create_legacy_db(path, fixture):
    """Create an M0-shaped DB; app lifespan must migrate and read it."""
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE sessions (
              id TEXT PRIMARY KEY, title TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL
            );
            CREATE TABLE messages (
              id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
              role TEXT NOT NULL, content TEXT NOT NULL, tool_calls TEXT,
              tool_call_id TEXT, name TEXT, created_at REAL NOT NULL
            );
            """
        )
        session = fixture["session"]
        conn.execute(
            "INSERT INTO sessions(id,title,created_at,updated_at) VALUES(?,?,?,?)",
            (session["id"], session["title"], session["created_at"], session["updated_at"]),
        )
        for message in fixture["messages"]:
            conn.execute(
                """INSERT INTO messages(
                     id,session_id,role,content,tool_calls,tool_call_id,name,created_at
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    message["id"], session["id"], message["role"], message["content"],
                    json.dumps(message["tool_calls"], ensure_ascii=False) if message["tool_calls"] else None,
                    message["tool_call_id"], message["name"], message["created_at"],
                ),
            )


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"fake HTTP {self.status_code}")


class FakeAsyncClient:
    """Non-networking OpenAI-compatible response used by known-issue probes."""

    payload = {"choices": [{"message": {"content": "", "tool_calls": []}}]}

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, *args, **kwargs):
        return FakeResponse(self.payload)


class IsolatedAppCase(unittest.TestCase):
    """Reload production modules only after redirecting every writable location."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="atlas-baseline-")
        self.addCleanup(self._temp.cleanup)
        # Finalize wrapped SQLite rows/cursors before Windows unlinks the temporary DB.
        self.addCleanup(gc.collect)
        self.temp_path = Path(self._temp.name).resolve()
        self.workspace = self.temp_path / "workspace"
        self.db_path = self.temp_path / "data" / "atlas.db"

        environment = {
            "ATLAS_DATA": str(self.temp_path / "data"),
            "ATLAS_WORKSPACE": str(self.workspace),
            "ATLAS_SYSTEM": "golden-system",
            "ATLAS_CTX": "1000",
            "ATLAS_RESERVED": "100",
            "ATLAS_HEADROOM": "50",
            "ATLAS_COMPACT_AT": "700",
            "ATLAS_KEEP_RECENT": "2",
            "ATLAS_HTTP_PROXY": "",
            "LLM_BASE_URL": "http://127.0.0.1:9/v1",
            "LLM_MODEL": "golden-fake-model",
            "LLM_API_KEY": "",
            "LLM_REASONING_EFFORT": "",
            "LLM_MOCK": "1",
        }
        patched_environment = mock.patch.dict(os.environ, environment)
        patched_environment.start()
        self.addCleanup(patched_environment.stop)

        self._old_modules = {name: sys.modules.get(name) for name in ("app", "store", "tools")}
        self.addCleanup(self._restore_modules)
        root_string = str(ROOT)
        self._added_root = root_string not in sys.path
        if self._added_root:
            sys.path.insert(0, root_string)
            self.addCleanup(self._remove_root_from_path)

        self.store_module = importlib.reload(importlib.import_module("store"))
        self.tools = importlib.reload(importlib.import_module("tools"))
        self.app = importlib.reload(importlib.import_module("app"))
        self.client = TestClient(self.app.app)

    def _restore_modules(self):
        for name, old_module in self._old_modules.items():
            if old_module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_module

    def _remove_root_from_path(self):
        if str(ROOT) in sys.path:
            sys.path.remove(str(ROOT))

    def seed_messages(self, sid, messages):
        self.app.store.init()
        self.app.store.ensure_session(sid)
        for role, content in messages:
            self.app.store.add_message(sid, role, content)

    def assert_event_catalog(self, events):
        catalog = load_json("events.catalog.json")
        for event in events:
            kind = event["event"]
            self.assertIn(kind, catalog["events"])
            required = catalog["events"][kind]["required"]
            self.assertTrue(set(required).issubset(event["data"]), (kind, event["data"]))
        self.assertEqual(events[0]["event"], "session")
        self.assertEqual(events[-1]["event"], "done")
