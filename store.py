"""atlas / store.py -- SQLite 持久层：会话、消息、记忆、压缩摘要。
对应 Atlas OS 的 core.memory / core.memory_retrieval / core.context_archive（简化版）。

新增（M1）：会话级摘要 + 压缩水位（compacted_upto），供上下文压缩使用。
"""
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  title TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  summary TEXT DEFAULT NULL,          -- 压缩后的历史摘要
  compacted_upto INTEGER DEFAULT 0    -- 已被摘要覆盖的最大 message id
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  role TEXT NOT NULL,
  content TEXT NOT NULL,
  tool_calls TEXT,
  tool_call_id TEXT,
  name TEXT,
  reasoning_content TEXT,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_session ON messages(session_id, id);
CREATE TABLE IF NOT EXISTS memories (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT,
  kind TEXT NOT NULL,          -- fact | preference | task
  text TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(text, content='memories', content_rowid='id');
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _conn(self):
        # sqlite3's own context manager only commits/rolls back; it does not
        # close the handle. Always close so temp DBs and backups can be moved.
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    def init(self):
        with self._conn() as c:
            c.executescript(SCHEMA)
            # 老库平滑迁移（M0 建的库没有这两列）
            cols = {r["name"] for r in c.execute("PRAGMA table_info(sessions)")}
            for name, ddl in (("summary", "ALTER TABLE sessions ADD COLUMN summary TEXT"),
                              ("compacted_upto", "ALTER TABLE sessions ADD COLUMN compacted_upto INTEGER DEFAULT 0")):
                if name not in cols:
                    c.execute(ddl)
            message_cols = {r["name"] for r in c.execute("PRAGMA table_info(messages)")}
            if "reasoning_content" not in message_cols:
                c.execute("ALTER TABLE messages ADD COLUMN reasoning_content TEXT")
        self.last_recall_error = None

    # ---- sessions ----
    def ensure_session(self, sid=None, title="新会话"):
        sid = sid or f"s_{uuid.uuid4().hex[:12]}"
        now = time.time()
        with self._conn() as c:
            row = c.execute("SELECT id FROM sessions WHERE id=?", (sid,)).fetchone()
            if not row:
                c.execute("INSERT INTO sessions(id,title,created_at,updated_at) VALUES(?,?,?,?)",
                          (sid, title, now, now))
            else:
                c.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, sid))
        return sid

    def list_sessions(self, limit=50):
        with self._conn() as c:
            rows = c.execute("""SELECT id,title,updated_at,summary IS NOT NULL AS has_summary,
                                       compacted_upto FROM sessions ORDER BY updated_at DESC LIMIT ?""",
                             (limit,)).fetchall()
        return [dict(r) for r in rows]

    def session_meta(self, sid):
        with self._conn() as c:
            r = c.execute("SELECT summary, compacted_upto FROM sessions WHERE id=?", (sid,)).fetchone()
        return dict(r) if r else {"summary": None, "compacted_upto": 0}

    # ---- messages ----
    def add_message(self, sid, role, content, tool_calls=None, tool_call_id=None, name=None,
                    reasoning_content=None):
        with self._conn() as c:
            cur = c.execute("""INSERT INTO messages(session_id,role,content,tool_calls,tool_call_id,name,
                                                     reasoning_content,created_at)
                               VALUES(?,?,?,?,?,?,?,?)""",
                            (sid, role, content or "", json.dumps(tool_calls) if tool_calls else None,
                             tool_call_id, name, reasoning_content, time.time()))
            return cur.lastrowid

    def history(self, sid, limit=60):
        """返回 OpenAI 兼容 messages；只取压缩水位之后的部分。"""
        upto = self.session_meta(sid)["compacted_upto"] or 0
        with self._conn() as c:
            rows = c.execute("""SELECT role,content,tool_calls,tool_call_id,name FROM messages
                                WHERE session_id=? AND id>? ORDER BY id DESC LIMIT ?""",
                             (sid, upto, limit)).fetchall()
        out = []
        for r in reversed(rows):
            m = {"role": r["role"], "content": r["content"]}
            if r["tool_calls"]:
                m["tool_calls"] = json.loads(r["tool_calls"])
            if r["tool_call_id"]:
                m["tool_call_id"] = r["tool_call_id"]
            if r["name"]:
                m["name"] = r["name"]
            out.append(m)
        return out

    def messages(self, sid):
        """Legacy message projection: no reasoning field is added."""
        with self._conn() as c:
            rows = c.execute("SELECT id,role,content,created_at FROM messages WHERE session_id=? ORDER BY id",
                             (sid,)).fetchall()
        return [dict(r) for r in rows]

    def messages_full(self, sid):
        """v1 audit projection, including separately stored reasoning content."""
        with self._conn() as c:
            rows = c.execute("""SELECT id,role,content,tool_calls,tool_call_id,name,reasoning_content,created_at
                                FROM messages WHERE session_id=? ORDER BY id""", (sid,)).fetchall()
        return [dict(r) for r in rows]

    def count_messages(self, sid):
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) n FROM messages WHERE session_id=?", (sid,)).fetchone()["n"]

    def compactable(self, sid):
        """返回 (水位, 可压缩条数, 最后一条待压缩消息 id)。保留最近 KEEP 条不动。"""
        upto = self.session_meta(sid)["compacted_upto"] or 0
        with self._conn() as c:
            rows = c.execute("SELECT id FROM messages WHERE session_id=? AND id>? ORDER BY id",
                             (sid, upto)).fetchall()
        return upto, [r["id"] for r in rows]

    def set_summary(self, sid, summary, upto_id):
        with self._conn() as c:
            c.execute("UPDATE sessions SET summary=?, compacted_upto=? WHERE id=?", (summary, upto_id, sid))

    # ---- memories ----
    def add_memory(self, text, kind="fact", session_id=None):
        with self._conn() as c:
            cur = c.execute("INSERT INTO memories(session_id,kind,text,created_at) VALUES(?,?,?,?)",
                            (session_id, kind, text, time.time()))
            mid = cur.lastrowid
            c.execute("INSERT INTO memories_fts(rowid,text) VALUES(?,?)", (mid, text))
        return mid

    def recall(self, query, limit=3):
        query = (query or "").strip()
        if not query:
            with self._conn() as c:
                rows = c.execute("SELECT text FROM memories ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [r["text"] for r in rows]
        self.last_recall_error = None
        with self._conn() as c:
            try:
                rows = c.execute("""SELECT m.text AS text FROM memories_fts f
                                    JOIN memories m ON m.id=f.rowid
                                    WHERE memories_fts MATCH ? ORDER BY rank LIMIT ?""",
                                 (query, limit)).fetchall()
                # No hit means no hit. Returning the newest unrelated memory
                # would poison the next model context with a false recollection.
                return [r["text"] for r in rows]
            except sqlite3.Error as exc:
                self.last_recall_error = f"{type(exc).__name__}: {exc}"
                return []

    def stats(self):
        with self._conn() as c:
            return {
                "sessions": c.execute("SELECT COUNT(*) n FROM sessions").fetchone()["n"],
                "messages": c.execute("SELECT COUNT(*) n FROM messages").fetchone()["n"],
                "memories": c.execute("SELECT COUNT(*) n FROM memories").fetchone()["n"],
            }