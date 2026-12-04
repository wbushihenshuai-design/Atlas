"""Zero-RAM-overhead SQLite WAL + FTS5 memory & conversation store for Jarvis Slim Core.

Replaces the 1.12 GiB ONNX `memory` microservice (:8104) and `run.db` (:8102)
with a fast embedded SQLite database supporting:
1. Long-term memories (`memory_save` / `memory_search`) via FTS5 trigram/BM25 +
   substring fallback so both English tokens and short Chinese phrases match;
2. One-time non-destructive import from legacy `data-services/memory/memory.db`;
3. Per-session rolling conversation history (`turns`) surviving service restarts.
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
def _default_data_root() -> Path:
    return Path(os.environ.get("ATLAS_DATA_SERVICES_ROOT", str(REPO_ROOT / "data-services")))


class SlimStore:
    """Thread-safe embedded SQLite store for memories and multi-turn chat history."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        legacy_memory_db: Path | str | None = "auto",
        home_dir: Path | None = None,
        ov_url: str | None = None,
        enable_background_embed: bool | None = None,
    ) -> None:
        from services.hud.slim_memory_hub import SlimMemoryHub

        root = _default_data_root()
        self.db_path = Path(db_path) if db_path else (root / "hud" / "jarvis_slim.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._closed = False
        self._fts_mode = "none"
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self.hub = SlimMemoryHub(
            self,
            home_dir=home_dir,
            ov_url=ov_url,
            enable_background_embed=enable_background_embed,
        )
        leg = (root / "memory" / "memory.db") if legacy_memory_db == "auto" else (Path(legacy_memory_db) if legacy_memory_db else None)
        if leg and leg.is_file():
            self._import_legacy_memories(leg)

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL DEFAULT 'fact',
                    text TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, id);")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS turns_archive (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_turns_archive_time ON turns_archive(created_at);")
            existing_cols = {r[1] for r in cur.execute("PRAGMA table_info(memories)").fetchall()}
            for col_name, col_ddl in (
                ("salience", "REAL NOT NULL DEFAULT 0.5"),
                ("access_count", "INTEGER NOT NULL DEFAULT 0"),
                ("last_accessed_at", "REAL NOT NULL DEFAULT 0.0"),
                ("event_date", "TEXT NOT NULL DEFAULT ''"),
                ("superseded_by", "TEXT NOT NULL DEFAULT ''"),
                ("consolidated", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in existing_cols:
                    cur.execute(f"ALTER TABLE memories ADD COLUMN {col_name} {col_ddl};")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            # Prefer FTS5 trigram (handles CJK >=3 chars + ASCII), fallback to unicode61
            for tokenizer, label in (("trigram", "trigram"), ("unicode61", "unicode61")):
                try:
                    cur.execute(
                        f"""
                        CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts
                        USING fts5(mem_id UNINDEXED, kind, text, tokenize='{tokenizer}');
                        """
                    )
                    self._fts_mode = label
                    break
                except sqlite3.OperationalError:
                    continue
            self._conn.commit()

    def _import_legacy_memories(self, legacy_path: Path) -> None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = 'legacy_memory_imported'").fetchone()
            if row:
                return
        imported = 0
        try:
            src = sqlite3.connect(f"file:{legacy_path}?mode=ro", uri=True)
            src.row_factory = sqlite3.Row
            tables = {
                r[0]
                for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            for tbl in ("memories", "memory_items", "entries", "items"):
                if tbl not in tables:
                    continue
                cols = {r[1] for r in src.execute(f"PRAGMA table_info({tbl})").fetchall()}
                txt_col = next((c for c in ("text", "content", "value", "summary") if c in cols), None)
                if not txt_col:
                    continue
                kind_col = next((c for c in ("kind", "category", "type") if c in cols), None)
                q = f"SELECT {txt_col} AS t" + (f", {kind_col} AS k" if kind_col else "") + f" FROM {tbl} LIMIT 500"
                for r in src.execute(q).fetchall():
                    txt = str(r["t"] or "").strip()
                    kind = str(r["k"] if kind_col and r["k"] else "legacy").strip() or "legacy"
                    if txt:
                        self.save_memory(txt, kind=kind)
                        imported += 1
            src.close()
        except Exception:
            pass
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('legacy_memory_imported', ?)",
                (str(imported),),
            )
            self._conn.commit()

    def save_memory(
        self,
        text: str,
        kind: str = "fact",
        *,
        salience: float | None = None,
        event_date: str | None = None,
        _skip_hub_hook: bool = False,
    ) -> dict[str, Any]:
        clean = (text or "").strip()
        if not clean:
            return {"ok": False, "error": "记忆内容不能为空"}
        clean_kind = (kind or "fact").strip()[:48] or "fact"
        now = time.time()
        default_sal = {
            "fact": 0.88, "preference": 0.90, "user": 0.92, "family": 0.90,
            "project": 0.86, "server": 0.86, "episode": 0.82, "auto_fact": 0.76, "dialogue": 0.35,
        }.get(clean_kind, 0.65)
        eff_sal = float(salience) if salience is not None else default_sal
        eff_date = (event_date or time.strftime("%Y-%m-%d", time.localtime(now))).strip()[:10]
        dedup = False
        with self._lock:
            existing = self._conn.execute(
                "SELECT id FROM memories WHERE text = ? AND superseded_by = '' LIMIT 1", (clean,)
            ).fetchone()
            if existing:
                mid = str(existing["id"])
                self._conn.execute(
                    "UPDATE memories SET kind = ?, salience = MAX(salience, ?), updated_at = ? WHERE id = ?",
                    (clean_kind, eff_sal, now, mid),
                )
                self._conn.commit()
                dedup = True
            else:
                mid = f"mem_{uuid.uuid4().hex[:12]}"
                self._conn.execute(
                    "INSERT INTO memories(id, kind, text, created_at, updated_at, salience, event_date) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (mid, clean_kind, clean, now, now, eff_sal, eff_date),
                )
                if self._fts_mode != "none":
                    self._conn.execute(
                        "INSERT INTO memories_fts(mem_id, kind, text) VALUES (?, ?, ?)",
                        (mid, clean_kind, clean),
                    )
                self._conn.commit()
        if not _skip_hub_hook and hasattr(self, "hub"):
            self.hub.on_memory_saved(mid, clean, clean_kind)
        if dedup:
            return {"ok": True, "id": mid, "deduplicated": True, "kind": clean_kind}
        return {"ok": True, "id": mid, "kind": clean_kind}

    def search_memory(self, query: str, limit: int = 10, *, hybrid: bool = True) -> list[dict[str, Any]]:
        q = (query or "").strip()
        lim = max(1, min(50, int(limit or 10)))
        results: list[dict[str, Any]] = []
        seen: set[str] = set()

        with self._lock:
            if not q:
                rows = self._conn.execute(
                    "SELECT id, kind, text, updated_at, salience, access_count, event_date FROM memories WHERE superseded_by = '' ORDER BY salience DESC, updated_at DESC LIMIT ?",
                    (lim,),
                ).fetchall()
                return [dict(r) for r in rows]

            # 1. Try FTS5 match first when query has >= 3 chars (trigram) or word tokens
            if self._fts_mode != "none" and len(q) >= 3:
                safe_q = '"' + q.replace('"', '""') + '"'
                try:
                    fts_rows = self._conn.execute(
                        """
                        SELECT m.id, m.kind, m.text, m.updated_at, m.salience, m.access_count, m.event_date
                        FROM memories_fts f
                        JOIN memories m ON m.id = f.mem_id
                        WHERE memories_fts MATCH ? AND m.superseded_by = ''
                        ORDER BY rank, m.updated_at DESC
                        LIMIT ?
                        """,
                        (safe_q, lim),
                    ).fetchall()
                    for r in fts_rows:
                        d = dict(r)
                        seen.add(d["id"])
                        results.append(d)
                except sqlite3.OperationalError:
                    pass

            # 2. Substring / multi-keyword fallback (handles 1-2 char CJK terms like "密码", "端口")
            if len(results) < lim:
                terms = [t for t in re.split(r"\s+", q) if t] or [q]
                clauses = " OR ".join(["text LIKE ? OR kind LIKE ?"] * len(terms))
                params: list[Any] = []
                for t in terms:
                    pat = f"%{t}%"
                    params.extend([pat, pat])
                params.append(lim * 2)
                like_rows = self._conn.execute(
                    f"SELECT id, kind, text, updated_at, salience, access_count, event_date FROM memories WHERE superseded_by = '' AND ({clauses}) ORDER BY salience DESC, updated_at DESC LIMIT ?",
                    params,
                ).fetchall()
                for r in like_rows:
                    d = dict(r)
                    if d["id"] not in seen:
                        seen.add(d["id"])
                        results.append(d)
                        if len(results) >= lim:
                            break
        if hybrid and q and hasattr(self, "hub"):
            return self.hub.hybrid_search(q, results, limit=lim)
        return results

    def memory_count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM memories").fetchone()
            return int(row["c"]) if row else 0

    def get_or_create_active_session(self, tab_id: str) -> str:
        """Persist active session_id per tab in SQLite so page refreshes & server restarts keep context!"""
        key = f"active_session:{tab_id}"
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            if row and row["value"]:
                return str(row["value"])
            sid = "hud_main" if tab_id == "default" else f"ses_{uuid.uuid4()}"
            self._conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, sid))
            self._conn.commit()
            return sid

    def rotate_active_session(self, tab_id: str) -> str:
        """Rotate to a fresh session when user explicitly clicks '新建对话' (long-term memories remain!)."""
        key = f"active_session:{tab_id}"
        new_sid = f"ses_{uuid.uuid4()}"
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, new_sid))
            self._conn.commit()
        return new_sid

    def auto_recall(self, user_prompt: str, limit: int = 8) -> list[dict[str, Any]]:
        """Zero-latency (<1ms) automatic memory retrieval injected into every turn without requiring a tool call."""
        raw = (user_prompt or "").strip()
        if not raw:
            return []
        # Strip conversational filler & interrogatives so key nouns/entities match FTS5 & LIKE cleanly
        cleaned = re.sub(
            r"(?:请问|帮我|麻烦|告诉我|查一下|看看|知道|记得|刚才|上次|之前|我们|什么|啥|哪儿|哪里|哪个|哪些|谁|怎么|多少|为什么|是不是|能不能|可以吗|名字|几号|几点|[吗呢呀啊吧，。？！、,.?!:\s])+",
            " ",
            raw,
        ).strip()
        tokens = [t for t in cleaned.split() if len(t) >= 2][:6]
        seen: set[str] = set()
        hits: list[dict[str, Any]] = []

        def _collect(tok: str) -> bool:
            for item in self.search_memory(tok, limit=limit, hybrid=False):
                if item["id"] not in seen:
                    seen.add(item["id"])
                    hits.append(item)
                    if len(hits) >= limit:
                        return True
            return False

        for tok in (tokens or [raw[:24]]):
            if _collect(tok):
                break

        # Secondary CJK 2-char bigram scan for rephrased Chinese queries (e.g. "杭州出差安排" -> "杭州")
        if len(hits) < limit:
            cjk_runs = re.findall(r"[\u4e00-\u9fff]{3,}", cleaned)
            cjk_skip = {"主人", "提到", "历史", "对话", "贾维", "维斯", "今天", "明天", "现在", "一下"}
            sub_grams: list[str] = []
            for run in cjk_runs:
                for i in range(0, min(len(run) - 1, 8)):
                    bg = run[i : i + 2]
                    if bg not in cjk_skip and bg not in sub_grams:
                        sub_grams.append(bg)
            for bg in sub_grams[:6]:
                if _collect(bg):
                    break

        # Single full-sentence semantic RRF pass (`sqlite-vec` KNN + connected `OpenViking` bge-m3)
        if hasattr(self, "hub"):
            hits = self.hub.hybrid_search(cleaned or raw, hits, limit=limit)
            seen = {str(h["id"]) for h in hits}

        # Always include up to 5 recent core user facts/preferences so persona & rules stay fresh
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, kind, text, updated_at FROM memories
                WHERE superseded_by = '' AND kind IN ('preference', 'fact', 'auto_fact', 'user', 'family', 'server', 'project', 'episode')
                ORDER BY updated_at DESC LIMIT 5
                """
            ).fetchall()
            for r in rows:
                d = dict(r)
                if d["id"] not in seen and len(hits) < limit:
                    seen.add(d["id"])
                    hits.append(d)
        # LTP synaptic reinforcement: bump access_count on recalled non-dialogue memories
        reinforce_ids = [str(h["id"]) for h in hits if h.get("kind") != "dialogue"]
        if reinforce_ids:
            now_ts = time.time()
            with self._lock:
                ph = ",".join("?" * len(reinforce_ids))
                self._conn.execute(
                    f"UPDATE memories SET access_count = access_count + 1, last_accessed_at = ? WHERE id IN ({ph})",
                    [now_ts, *reinforce_ids],
                )
                self._conn.commit()
        return hits

    def _auto_extract_from_turn(self, user_text: str, assistant_text: str) -> None:
        """Automatically archive substantive dialogue turns & explicit user facts into long-term FTS5 memory."""
        u = (user_text or "").strip()
        a = (assistant_text or "").strip()
        if len(u) < 4:
            return
        # Skip pure greetings / transient one-word commands
        if re.fullmatch(r"(?:你好|在吗|哈喽|早上好|晚安|谢谢|好的|收到|测试|现在几点|今天几号)[！!。.~？?]*", u):
            return

        # 1. Explicit personal fact / preference / rule markers -> save high-priority `auto_fact`
        fact_markers = (
            "记住", "我是", "我叫", "叫我", "我的", "喜欢", "习惯", "偏爱", "讨厌", "过敏", "以后",
            "家里", "老婆", "媳妇", "老公", "孩子", "女儿", "儿子", "爸", "妈", "猫", "狗",
            "生日", "纪念日", "住在", "地址", "车牌", "公司", "办公", "同事", "朋友", "电话", "手机",
            "出差", "安排", "计划", "明天", "下周", "每月", "每天", "项目", "服务器", "域名", "端口",
            "暗号", "代号", "微信号", "昵称",
        )
        if any(m in u for m in fact_markers):
            summary = f"主人提到：{u[:260]}"
            if len(a) <= 140 and ("已" in a or "好" in a):
                summary = f"主人提到：{u[:200]}（贾维斯记录：{a[:100]}）"
            self.save_memory(summary, kind="auto_fact")
            return

        # 2. Substantive Q&A / task completion -> archive compact episodic note so past conversations are searchable!
        if len(u) >= 5 and len(a) >= 4:
            a_brief = re.sub(r"\s+", " ", a)[:180]
            self.save_memory(f"历史对话：{u[:120]} -> {a_brief}", kind="dialogue")
            # Never delete unconsolidated dialogues! Distill via Micro-Dream first if backlog grows large.
            if self.unconsolidated_dialogue_count() >= 140:
                try:
                    from services.hud.dream_engine import run_micro_dream
                    run_micro_dream(self, force_digest_all=False)
                except Exception:
                    pass
            else:
                self.prune_consolidated_dialogues(keep_recent=300)

    def append_turn(self, session_id: str, user_text: str, assistant_text: str, *, extract_memory: bool = True) -> None:
        u = (user_text or "").strip()
        a = (assistant_text or "").strip()
        if not session_id or not u or not a:
            return
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT INTO turns(session_id, role, content, created_at) VALUES (?, 'user', ?, ?)",
                (session_id, u, now),
            )
            self._conn.execute(
                "INSERT INTO turns(session_id, role, content, created_at) VALUES (?, 'assistant', ?, ?)",
                (session_id, a, now + 0.001),
            )
            # Move overflowing working turns into cold `turns_archive` before trimming active window
            self._conn.execute(
                """
                INSERT INTO turns_archive(session_id, role, content, created_at)
                SELECT session_id, role, content, created_at FROM turns
                WHERE session_id = ?
                  AND id NOT IN (
                      SELECT id FROM turns WHERE session_id = ? ORDER BY id DESC LIMIT 80
                  )
                """,
                (session_id, session_id),
            )
            self._conn.execute(
                """
                DELETE FROM turns
                WHERE session_id = ?
                  AND id NOT IN (
                      SELECT id FROM turns WHERE session_id = ? ORDER BY id DESC LIMIT 80
                  )
                """,
                (session_id, session_id),
            )
            self._conn.execute(
                """
                DELETE FROM turns_archive
                WHERE id NOT IN (SELECT id FROM turns_archive ORDER BY id DESC LIMIT 50000)
                """
            )
            self._conn.commit()
        if extract_memory:
            try:
                self._auto_extract_from_turn(u, a)
            except Exception:
                pass

    def recent_messages(self, session_id: str, max_turns: int = 10) -> list[dict[str, str]]:
        lim = max(2, min(64, max_turns * 2))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT role, content FROM (
                    SELECT id, role, content FROM turns
                    WHERE session_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                ) ORDER BY id ASC
                """,
                (session_id, lim),
            ).fetchall()
            return [{"role": str(r["role"]), "content": str(r["content"])} for r in rows]

    def recent_subtitle_items(self, session_id: str, limit: int = 40) -> list[dict[str, Any]]:
        lim = max(2, min(80, int(limit or 40)))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT role, content, created_at FROM (
                    SELECT id, role, content, created_at FROM turns
                    WHERE session_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                ) ORDER BY id ASC
                """,
                (session_id, lim),
            ).fetchall()
            return [
                {
                    "who": "you" if str(r["role"]) == "user" else "jarvis",
                    "en": str(r["content"]),
                    "zh": "",
                    "t": float(r["created_at"]),
                }
                for r in rows
            ]

    def clear_session(self, session_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM turns WHERE session_id = ?", (session_id,))
            self._conn.commit()


    def unconsolidated_dialogue_count(self) -> int:
        with self._lock:
            r = self._conn.execute(
                "SELECT COUNT(*) AS c FROM memories WHERE kind = 'dialogue' AND consolidated = 0 AND superseded_by = ''"
            ).fetchone()
            return int(r["c"]) if r else 0

    def list_unconsolidated_dialogues(self, limit: int = 40) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, kind, text, created_at, updated_at, event_date
                FROM memories
                WHERE kind = 'dialogue' AND consolidated = 0 AND superseded_by = ''
                ORDER BY created_at ASC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_active_memories(self, *, exclude_dialogue: bool = True, limit: int = 200) -> list[dict[str, Any]]:
        clause = "AND kind != 'dialogue'" if exclude_dialogue else ""
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT id, kind, text, created_at, updated_at, salience, access_count, event_date
                FROM memories
                WHERE superseded_by = '' {clause}
                ORDER BY updated_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_superseded(self, old_id: str, winner_id: str, *, boost_winner: bool = True) -> None:
        if not old_id or not winner_id or old_id == winner_id:
            return
        with self._lock:
            old_row = self._conn.execute(
                "SELECT access_count, salience FROM memories WHERE id = ?", (old_id,)
            ).fetchone()
            self._conn.execute(
                "UPDATE memories SET superseded_by = ?, updated_at = ? WHERE id = ?",
                (winner_id, time.time(), old_id),
            )
            if self._fts_mode != "none":
                self._conn.execute("DELETE FROM memories_fts WHERE mem_id = ?", (old_id,))
            if boost_winner and old_row:
                add_acc = int(old_row["access_count"] or 0)
                self._conn.execute(
                    "UPDATE memories SET access_count = access_count + ?, salience = MIN(1.0, MAX(salience, ? + 0.05)) WHERE id = ?",
                    (add_acc, float(old_row["salience"] or 0.5), winner_id),
                )
            self._conn.commit()

    def delete_memory(self, mem_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM memories WHERE id = ?", (mem_id,))
            if self._fts_mode != "none":
                self._conn.execute("DELETE FROM memories_fts WHERE mem_id = ?", (mem_id,))
            self._conn.commit()

    def mark_dialogues_consolidated(self, mem_ids: list[str]) -> None:
        if not mem_ids:
            return
        with self._lock:
            ph = ",".join("?" * len(mem_ids))
            self._conn.execute(f"UPDATE memories SET consolidated = 1 WHERE id IN ({ph})", mem_ids)
            self._conn.commit()

    def prune_consolidated_dialogues(self, keep_recent: int = 260) -> int:
        """Trim ONLY already-consolidated raw dialogue rows beyond `keep_recent`."""
        with self._lock:
            old_ids = [
                str(r["id"])
                for r in self._conn.execute(
                    """
                    SELECT id FROM memories
                    WHERE kind = 'dialogue' AND consolidated = 1
                    ORDER BY updated_at DESC LIMIT -1 OFFSET ?
                    """,
                    (keep_recent,),
                ).fetchall()
            ]
            if not old_ids:
                return 0
            ph = ",".join("?" * len(old_ids))
            self._conn.execute(f"DELETE FROM memories WHERE id IN ({ph})", old_ids)
            if self._fts_mode != "none":
                self._conn.execute(f"DELETE FROM memories_fts WHERE mem_id IN ({ph})", old_ids)
            self._conn.commit()
            return len(old_ids)

    def dream_status(self) -> dict[str, Any]:
        import json as _json
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = 'dream_stats'").fetchone()
            ep_row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM memories WHERE kind = 'episode' AND superseded_by = ''"
            ).fetchone()
            sup_row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM memories WHERE superseded_by != ''"
            ).fetchone()
            arch_row = self._conn.execute("SELECT COUNT(*) AS c FROM turns_archive").fetchone()
        stats = _json.loads(row["value"]) if (row and row["value"]) else {}
        stats["episodes_total"] = int(ep_row["c"]) if ep_row else 0
        stats["superseded_total"] = int(sup_row["c"]) if sup_row else 0
        stats["archive_turns_total"] = int(arch_row["c"]) if arch_row else 0
        stats["pending_dialogues"] = self.unconsolidated_dialogue_count()
        return stats

    def record_dream_run(
        self,
        *,
        episodes_added: int,
        facts_added: int,
        conflicts_resolved: int,
        pruned: int,
        used_llm: bool,
        note: str,
        elapsed_ms: int,
    ) -> dict[str, Any]:
        import json as _json
        prev = self.dream_status()
        data = {
            "last_dream_at": time.time(),
            "dream_runs": int(prev.get("dream_runs") or 0) + 1,
            "episodes_added_total": int(prev.get("episodes_added_total") or 0) + episodes_added,
            "facts_added_total": int(prev.get("facts_added_total") or 0) + facts_added,
            "conflicts_resolved_total": int(prev.get("conflicts_resolved_total") or 0) + conflicts_resolved,
            "pruned_total": int(prev.get("pruned_total") or 0) + pruned,
            "last_used_llm": used_llm,
            "last_note": note,
            "last_elapsed_ms": elapsed_ms,
        }
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('dream_stats', ?)",
                (_json.dumps(data, ensure_ascii=False),),
            )
            self._conn.commit()
        return self.dream_status()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            try:
                self._conn.close()
            except Exception:
                pass
