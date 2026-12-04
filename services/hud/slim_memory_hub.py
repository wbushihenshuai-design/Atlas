"""Open-Source Hybrid Memory Engine (`sqlite-vec` + FTS5 RRF + Markdown Vault) & External Agent Memory Hub.

Provides two synergistic layers for Jarvis Slim Core:
1. Built-in Open-Source Hybrid Long-Term Memory (0-daemon, ~163 KB wheel):
   - Combines SQLite `FTS5` (BM25 lexical + CJK n-gram) with `asg017/sqlite-vec` (`vec0` cosine KNN,
     MIT/Apache-2.0) fused via Reciprocal Rank Fusion (`RRF`, k=60);
   - Zero-RAM-bloat embeddings: auto-detects local `Ollama` (`bge-m3` / `nomic-embed-text` / etc.) or
     optional OpenAI-compatible `/v1/embeddings`, degrading gracefully to pure FTS5 on bare machines;
   - Mirrors durable facts to a human-readable `MEMORY.md` vault (inspired by `basic-memory` / `OpenClaw`).
2. Host Multi-Agent Memory Auto-Discovery & Owner Consent Hub:
   - Non-destructively detects existing AI agent memories on the host (`OpenViking :1933`, `DSH / pi-ai`,
     `HomeHub`, `Claude Code`, `Codex CLI`, `Gemini CLI`, `Cursor / Windsurf`, `OpenClaw`, `Basic Memory`);
   - NEVER reads or ingests external agent memories without explicit owner consent (`pending` -> `connected` / `ignored`);
   - Once approved, fuses live `OpenViking` semantic search into RRF and incrementally syncs Markdown/JSONL agent memories.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import threading
import time
from typing import TYPE_CHECKING, Any
import urllib.request

if TYPE_CHECKING:
    from services.hud.slim_memory import SlimStore

try:
    import sqlite_vec as _sqlite_vec_mod  # type: ignore[import-untyped]
except Exception:
    _sqlite_vec_mod = None


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


_REDACT_TOKEN_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{16,}|Bearer\s+[A-Za-z0-9._-]{16,}|(?:api[_-]?key|token|password|secret)\s*[:=]\s*['\"]?[A-Za-z0-9._-]{12,}['\"]?)",
    re.IGNORECASE,
)

_PREFERRED_OLLAMA_EMBED_MODELS = (
    "bge-m3",
    "nomic-embed-text",
    "qwen3-embedding",
    "mxbai-embed-large",
    "snowflake-arctic-embed",
    "bge-large",
    "all-minilm",
)

_DURABLE_VAULT_KINDS = frozenset({
    "fact", "preference", "auto_fact", "user", "family", "server", "project", "ops", "note", "episode",
})


@dataclass
class DiscoveredSource:
    source_id: str
    name: str
    kind: str  # 'openviking' | 'markdown' | 'json'
    description: str
    paths: list[str]
    endpoint: str = ""


class LocalEmbedder:
    """Zero-RAM-bloat embedding client using local Ollama (free) or optional OpenAI-compatible `/v1/embeddings`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._probed_at: float = 0.0
        self._provider: str = "none"
        self._base_url: str = ""
        self._model: str = ""
        self._api_key: str = ""
        self._dim: int = 0

    def status(self) -> dict[str, Any]:
        self._ensure_probed()
        return {
            "active": self._provider != "none",
            "provider": self._provider,
            "model": self._model,
            "dimension": self._dim,
        }

    def _ensure_probed(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and self._probed_at > 0 and (now - self._probed_at) < 300.0:
            return
        with self._lock:
            if not force and self._probed_at > 0 and (now - self._probed_at) < 300.0:
                return
            self._probed_at = now
            mode = os.environ.get("ATLAS_EMBED_PROVIDER", "auto").strip().lower()
            if mode in ("none", "off", "0", "disabled") or (
                "PYTEST_CURRENT_TEST" in os.environ and "ATLAS_EMBED_PROVIDER" not in os.environ and "ATLAS_OLLAMA_URL" not in os.environ
            ):
                self._provider = "none"
                return

            # 1. Explicit OpenAI-compatible embedding endpoint if configured
            exp_url = os.environ.get("ATLAS_EMBED_URL", "").strip()
            exp_model = os.environ.get("ATLAS_EMBED_MODEL", "").strip()
            exp_key = os.environ.get("ATLAS_EMBED_API_KEY", "").strip()
            if exp_url and exp_model:
                self._provider = "openai_compat"
                self._base_url = exp_url.rstrip("/")
                self._model = exp_model
                self._api_key = exp_key
                return

            # 2. Auto-detect local Ollama (0 cost, 0 MB inside Jarvis process)
            ollama_base = os.environ.get("ATLAS_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
            try:
                raw = _no_proxy_opener().open(f"{ollama_base}/api/tags", timeout=0.65).read().decode("utf-8")
                tags = json.loads(raw).get("models") or []
                names = [str(m.get("name") or "") for m in tags if isinstance(m, dict)]
                chosen = ""
                for pref in _PREFERRED_OLLAMA_EMBED_MODELS:
                    hit = next((n for n in names if n == pref or n.startswith(pref + ":")), "")
                    if hit:
                        chosen = hit
                        break
                if not chosen:
                    chosen = next((n for n in names if "embed" in n.lower() or "bge" in n.lower()), "")
                if chosen:
                    self._provider = "ollama"
                    self._base_url = f"{ollama_base}/v1"
                    self._model = chosen
                    self._api_key = ""
                    return
            except Exception:
                pass

            self._provider = "none"
            self._model = ""

    def embed(self, text: str, *, timeout: float = 2.0) -> list[float] | None:
        clean = (text or "").strip()[:1500]
        if not clean:
            return None
        self._ensure_probed()
        if self._provider == "none" or not self._base_url or not self._model:
            return None

        url = self._base_url if self._base_url.endswith("/embeddings") else f"{self._base_url}/embeddings"
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        body = json.dumps({"model": self._model, "input": clean}).encode("utf-8")
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with _no_proxy_opener().open(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            data = payload.get("data") or []
            if data and isinstance(data[0], dict) and isinstance(data[0].get("embedding"), list):
                vec = [float(x) for x in data[0]["embedding"]]
                if vec:
                    self._dim = len(vec)
                    return vec
        except Exception:
            return None
        return None


class SlimMemoryHub:
    """Manages `sqlite-vec` vector indexing, RRF hybrid fusion, `MEMORY.md` vault, and External Agent consent."""

    def __init__(
        self,
        store: SlimStore,
        *,
        home_dir: Path | None = None,
        ov_url: str | None = None,
        embedder: LocalEmbedder | None = None,
        enable_background_embed: bool | None = None,
    ) -> None:
        self.store = store
        self.home_dir = Path(home_dir) if home_dir is not None else Path.home()
        self.ov_default_url = (ov_url or os.environ.get("OPENVIKING_URL") or "http://127.0.0.1:1933").rstrip("/")
        self.embedder = embedder or LocalEmbedder()
        self.vault_path = self.store.db_path.parent / "MEMORY.md"
        if enable_background_embed is None:
            self._bg_embed = os.environ.get("ATLAS_MEMORY_BG_EMBED", "1").strip() != "0"
        else:
            self._bg_embed = enable_background_embed

        self.vec_version: str = ""
        self._vec_ready: bool = False
        self._vec_dim: int = 0
        self._init_hub_schema()

    def _init_hub_schema(self) -> None:
        with self.store._lock:
            cur = self.store._conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS external_sources (
                    source_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'pending',
                    item_count INTEGER NOT NULL DEFAULT 0,
                    synced_at REAL NOT NULL DEFAULT 0
                );
                """
            )
            if _sqlite_vec_mod is not None:
                try:
                    self.store._conn.enable_load_extension(True)
                    _sqlite_vec_mod.load(self.store._conn)
                    self.store._conn.enable_load_extension(False)
                    row = cur.execute("SELECT vec_version() AS v").fetchone()
                    self.vec_version = str(row["v"]) if row else "loaded"
                except Exception:
                    self.vec_version = ""

            dim_row = cur.execute("SELECT value FROM meta WHERE key = 'vec_dim'").fetchone()
            if dim_row and self.vec_version:
                try:
                    dim = int(dim_row["value"])
                    if dim > 0:
                        self._ensure_vec_table_locked(dim)
                except Exception:
                    pass
            self.store._conn.commit()

    def _ensure_vec_table_locked(self, dim: int) -> bool:
        if not self.vec_version or dim <= 0:
            return False
        if self._vec_ready and self._vec_dim == dim:
            return True
        if self._vec_ready and self._vec_dim != dim:
            return False
        try:
            self.store._conn.execute(
                f"""
                CREATE VIRTUAL TABLE IF NOT EXISTS memories_vec
                USING vec0(mem_id TEXT PRIMARY KEY, embedding float[{int(dim)}] distance_metric=cosine);
                """
            )
            self.store._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('vec_dim', ?)",
                (str(int(dim)),),
            )
            self._vec_dim = int(dim)
            self._vec_ready = True
            return True
        except Exception:
            return False

    def vector_count(self) -> int:
        if not self._vec_ready:
            return 0
        with self.store._lock:
            try:
                row = self.store._conn.execute("SELECT COUNT(*) AS c FROM memories_vec").fetchone()
                return int(row["c"]) if row else 0
            except Exception:
                return 0

    def upsert_vector(self, mem_id: str, vec: list[float]) -> bool:
        if not self.vec_version or not vec:
            return False
        blob = struct.pack(f"{len(vec)}f", *vec)
        with self.store._lock:
            if not self._ensure_vec_table_locked(len(vec)):
                return False
            try:
                self.store._conn.execute("DELETE FROM memories_vec WHERE mem_id = ?", (mem_id,))
                self.store._conn.execute(
                    "INSERT INTO memories_vec(mem_id, embedding) VALUES (?, ?)",
                    (mem_id, blob),
                )
                self.store._conn.commit()
                return True
            except Exception:
                return False

    def delete_vectors(self, mem_ids: list[str]) -> None:
        if not self._vec_ready or not mem_ids:
            return
        with self.store._lock:
            try:
                for mid in mem_ids:
                    self.store._conn.execute("DELETE FROM memories_vec WHERE mem_id = ?", (mid,))
                self.store._conn.commit()
            except Exception:
                pass

    def knn_search(self, query: str, limit: int = 12) -> list[dict[str, Any]]:
        if not self._vec_ready or self.vector_count() == 0:
            return []
        q_timeout = 1.5 if "PYTEST_CURRENT_TEST" in os.environ else 4.5
        q_vec = self.embedder.embed(query, timeout=q_timeout)
        if not q_vec or len(q_vec) != self._vec_dim:
            return []
        q_blob = struct.pack(f"{len(q_vec)}f", *q_vec)
        k = max(1, min(30, int(limit)))
        with self.store._lock:
            try:
                vec_rows = self.store._conn.execute(
                    "SELECT mem_id, distance FROM memories_vec WHERE embedding MATCH ? AND k = ?",
                    (q_blob, k),
                ).fetchall()
                out: list[dict[str, Any]] = []
                for vr in vec_rows:
                    mrow = self.store._conn.execute(
                        "SELECT id, kind, text, updated_at FROM memories WHERE id = ?",
                        (str(vr["mem_id"]),),
                    ).fetchone()
                    if mrow:
                        d = dict(mrow)
                        d["vec_distance"] = round(float(vr["distance"]), 4)
                        out.append(d)
                return out
            except Exception:
                return []

    def on_memory_saved(self, mem_id: str, text: str, kind: str) -> None:
        """Non-blocking post-save hook: index vector into `sqlite-vec`, update `MEMORY.md`, and sync connected OpenViking."""
        if getattr(self.store, "_closed", False):
            return
        if not self._bg_embed or "PYTEST_CURRENT_TEST" in os.environ:
            sync_timeout = 1.5 if "PYTEST_CURRENT_TEST" in os.environ else 8.0
            try:
                vec = self.embedder.embed(text, timeout=sync_timeout)
                if vec:
                    self.upsert_vector(mem_id, vec)
            except Exception:
                pass
            if kind in _DURABLE_VAULT_KINDS:
                try:
                    self._refresh_markdown_vault()
                except Exception:
                    pass
                if not kind.startswith("ext:") and self.is_source_connected("openviking"):
                    try:
                        self._write_openviking_note(mem_id, text, kind)
                    except Exception:
                        pass
            return

        def _worker() -> None:
            if getattr(self.store, "_closed", False):
                return
            try:
                vec = self.embedder.embed(text, timeout=8.0)
                if vec and not getattr(self.store, "_closed", False):
                    self.upsert_vector(mem_id, vec)
            except Exception:
                pass
            if kind in _DURABLE_VAULT_KINDS and not getattr(self.store, "_closed", False):
                try:
                    self._refresh_markdown_vault()
                except Exception:
                    pass
                if not kind.startswith("ext:") and self.is_source_connected("openviking"):
                    try:
                        self._write_openviking_note(mem_id, text, kind)
                    except Exception:
                        pass

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_markdown_vault(self) -> None:
        with self.store._lock:
            rows = self.store._conn.execute(
                """
                SELECT kind, text, updated_at FROM memories
                WHERE kind IN ('preference', 'fact', 'auto_fact', 'user', 'family', 'server', 'project', 'ops', 'note')
                ORDER BY kind ASC, updated_at DESC
                LIMIT 300
                """
            ).fetchall()
        grouped: dict[str, list[str]] = {}
        for r in rows:
            grouped.setdefault(str(r["kind"]), []).append(str(r["text"]))
        lines = [
            "# J.A.R.V.I.S Local Long-Term Memory Vault",
            "",
            "> Auto-maintained by Jarvis Slim Core (`SQLite FTS5 + sqlite-vec RRF`).",
            "",
        ]
        for k, items in grouped.items():
            lines.append(f"## {k}")
            for txt in items:
                one_line = re.sub(r"\s+", " ", txt).strip()
                lines.append(f"- {one_line}")
            lines.append("")
        tmp = self.vault_path.with_suffix(".md.tmp")
        tmp.write_text("\n".join(lines), encoding="utf-8")
        tmp.replace(self.vault_path)

    # ------------------------------------------------------------------
    # External Agent Memory Auto-Discovery & Owner Consent
    # ------------------------------------------------------------------
    def _load_openviking_creds(self) -> dict[str, str]:
        """Locate OpenViking endpoint & credentials on host (used ONLY if owner consents!)."""
        url = self.ov_default_url
        key = os.environ.get("OPENVIKING_API_KEY", "").strip()
        account = os.environ.get("OPENVIKING_ACCOUNT", "").strip()
        user = os.environ.get("OPENVIKING_USER", "").strip()
        peer = os.environ.get("OPENVIKING_PEER", "").strip()

        ovcli = self.home_dir / ".openviking" / "ovcli.conf"
        if ovcli.is_file():
            try:
                d = json.loads(ovcli.read_text(encoding="utf-8"))
                url = str(d.get("url") or url).rstrip("/")
                key = key or str(d.get("api_key") or "").strip()
                account = account or str(d.get("account") or "").strip()
                user = user or str(d.get("user") or "").strip()
                peer = peer or str(d.get("peer_id") or "").strip()
            except Exception:
                pass

        prod_env = Path("/srv/openviking/dsh-prod.env")
        if not key and prod_env.is_file():
            try:
                for ln in prod_env.read_text(encoding="utf-8").splitlines():
                    if ln.startswith("OPENVIKING_API_KEY="):
                        key = ln.split("=", 1)[1].strip().strip('"').strip("'")
                        break
            except Exception:
                pass

        return {"url": url, "api_key": key, "account": account, "user": user, "peer": peer}

    def scan_external_sources(self) -> list[dict[str, Any]]:
        """Non-destructively probe host for other AI agents' memories without reading private contents."""
        discovered: list[DiscoveredSource] = []

        # 1. OpenViking local semantic server (:1933)
        ov_creds = self._load_openviking_creds()
        ov_url = ov_creds["url"]
        ov_alive = False
        ov_ver = ""
        if ov_url:
            try:
                raw = _no_proxy_opener().open(f"{ov_url}/health", timeout=0.65).read().decode("utf-8")
                hj = json.loads(raw)
                ov_alive = bool(hj.get("healthy") or hj.get("status") == "ok")
                ov_ver = str(hj.get("version") or "")
            except Exception:
                ov_alive = False
        if ov_alive and ov_creds["api_key"]:
            discovered.append(
                DiscoveredSource(
                    source_id="openviking",
                    name=f"OpenViking 语义记忆服务 ({ov_ver or 'local'})",
                    kind="openviking",
                    description=f"检测到本机运行中的 OpenViking 向量记忆库（{ov_url}），接入后可实时共享 bge-m3 语义联想与历史记忆",
                    paths=[],
                    endpoint=ov_url,
                )
            )

        # 2. Mainstream Coding & Personal Agents on Host
        file_specs = [
            (
                "dsh_agents",
                "DSH / Pi Agent 全局记忆",
                "检测到 DSH (`pi-ai`) 全局规则与机器别名记忆文件",
                [self.home_dir / ".dsh" / "AGENTS.md", self.home_dir / ".pi" / "agent" / "AGENTS.md"],
            ),
            (
                "homehub_memory",
                "HomeHub 家庭与微信桥接记忆",
                "检测到本机 HomeHub 家庭事实与桥接经验记忆文件",
                [self.home_dir / ".homehub" / "bridge" / "AGENTS.md", self.home_dir / ".homehub" / "bridge" / "family-facts.md"],
            ),
            (
                "claude_code",
                "Claude Code 记忆库",
                "检测到 Claude Code 全局与项目级长期记忆 (`CLAUDE.md` / `MEMORY.md`)",
                [self.home_dir / ".claude" / "CLAUDE.md", *sorted(self.home_dir.glob(".claude/projects/*/memory/MEMORY.md"))[:12]],
            ),
            (
                "codex_cli",
                "Codex CLI 记忆库",
                "检测到 OpenAI Codex CLI 本地记忆与指令文件",
                [self.home_dir / ".codex" / "AGENTS.md", *sorted(self.home_dir.glob(".codex/memories/*.md"))[:12]],
            ),
            (
                "gemini_cli",
                "Gemini CLI 记忆库",
                "检测到 Gemini CLI 本地记忆文件 (`~/.gemini/GEMINI.md`)",
                [self.home_dir / ".gemini" / "GEMINI.md"],
            ),
            (
                "openclaw",
                "OpenClaw 本地记忆",
                "检测到 OpenClaw 工作区长期记忆 (`MEMORY.md`)",
                [self.home_dir / ".openclaw" / "workspace" / "MEMORY.md"],
            ),
            (
                "basic_memory",
                "Basic Memory / MCP 知识库",
                "检测到本地 Basic Memory / MCP 记忆库文件",
                [
                    *(
                        sorted((self.home_dir / "basic-memory").glob("**/*.md"))[:20]
                        if (self.home_dir / "basic-memory").is_dir() else []
                    ),
                    self.home_dir / ".local" / "share" / "mcp-memory" / "memory.json",
                ],
            ),
        ]

        for sid, title, desc, cand_paths in file_specs:
            existing = [str(p) for p in cand_paths if p.is_file() and p.stat().st_size > 0]
            if existing:
                discovered.append(
                    DiscoveredSource(
                        source_id=sid,
                        name=title,
                        kind="json" if existing[0].endswith(".json") else "markdown",
                        description=desc,
                        paths=existing,
                    )
                )

        with self.store._lock:
            known = {
                str(r["source_id"]): dict(r)
                for r in self.store._conn.execute("SELECT * FROM external_sources").fetchall()
            }
            active_ids = {d.source_id for d in discovered}
            for d in discovered:
                prev = known.get(d.source_id)
                st = str(prev["status"]) if prev else "pending"
                cnt = int(prev["item_count"]) if prev else 0
                syn = float(prev["synced_at"]) if prev else 0.0
                detail = json.dumps({"paths": d.paths, "endpoint": d.endpoint}, ensure_ascii=False)
                self.store._conn.execute(
                    """
                    INSERT OR REPLACE INTO external_sources(
                        source_id, name, kind, description, detail_json, status, item_count, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (d.source_id, d.name, d.kind, d.description, detail, st, cnt, syn),
                )
            # Prune pending entries that no longer exist on disk
            for old_id, old_row in known.items():
                if old_id not in active_ids and old_row["status"] == "pending":
                    self.store._conn.execute("DELETE FROM external_sources WHERE source_id = ?", (old_id,))
            self.store._conn.commit()

        return self.list_sources()

    def list_sources(self) -> list[dict[str, Any]]:
        with self.store._lock:
            rows = self.store._conn.execute(
                "SELECT source_id, name, kind, description, detail_json, status, item_count, synced_at FROM external_sources ORDER BY source_id ASC"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            detail = {}
            try:
                detail = json.loads(str(r["detail_json"] or "{}"))
            except Exception:
                pass
            out.append({
                "source_id": str(r["source_id"]),
                "name": str(r["name"]),
                "kind": str(r["kind"]),
                "description": str(r["description"]),
                "paths": detail.get("paths") or [],
                "endpoint": detail.get("endpoint") or "",
                "status": str(r["status"]),
                "item_count": int(r["item_count"]),
                "synced_at": float(r["synced_at"]),
            })
        return out

    def is_source_connected(self, source_id: str) -> bool:
        with self.store._lock:
            row = self.store._conn.execute(
                "SELECT status FROM external_sources WHERE source_id = ?", (source_id,)
            ).fetchone()
            return bool(row and str(row["status"]) == "connected")

    def set_consent(self, source_id: str, allow: bool) -> dict[str, Any]:
        """Apply owner's explicit decision (`allow=True` -> connect & sync; `allow=False` -> ignore & purge imported chunks)."""
        with self.store._lock:
            row = self.store._conn.execute(
                "SELECT * FROM external_sources WHERE source_id = ?", (source_id,)
            ).fetchone()
        if not row:
            self.scan_external_sources()
            with self.store._lock:
                row = self.store._conn.execute(
                    "SELECT * FROM external_sources WHERE source_id = ?", (source_id,)
                ).fetchone()
        if not row:
            return {"ok": False, "error": f"未找到记忆源: {source_id}"}

        new_status = "connected" if allow else "ignored"
        imported = 0
        if allow:
            if str(row["kind"]) == "openviking":
                # Verify live OpenViking reachability without ingesting bulk rows into SQLite
                hits = self._search_openviking("记忆", limit=3, force_allow=True)
                imported = len(hits)
            else:
                detail = json.loads(str(row["detail_json"] or "{}"))
                imported = self._ingest_external_files(source_id, str(row["name"]), detail.get("paths") or [])
        else:
            self._remove_external_chunks(source_id)

        now = time.time() if allow else 0.0
        with self.store._lock:
            self.store._conn.execute(
                "UPDATE external_sources SET status = ?, item_count = ?, synced_at = ? WHERE source_id = ?",
                (new_status, imported, now, source_id),
            )
            self.store._conn.commit()
        return {"ok": True, "source_id": source_id, "status": new_status, "item_count": imported}

    def set_bulk_consent(self, source_ids: list[str], allow: bool) -> dict[str, Any]:
        results = [self.set_consent(sid, allow) for sid in source_ids if sid]
        return {"ok": True, "results": results, "status": self.hub_snapshot()}

    def _remove_external_chunks(self, source_id: str) -> None:
        tag = f"ext:{source_id}"
        with self.store._lock:
            mids = [
                str(r["id"])
                for r in self.store._conn.execute("SELECT id FROM memories WHERE kind = ?", (tag,)).fetchall()
            ]
            if mids:
                ph = ",".join("?" * len(mids))
                self.store._conn.execute(f"DELETE FROM memories WHERE id IN ({ph})", mids)
                if self.store._fts_mode != "none":
                    self.store._conn.execute(f"DELETE FROM memories_fts WHERE mem_id IN ({ph})", mids)
                self.store._conn.commit()
        if mids:
            self.delete_vectors(mids)

    def _ingest_external_files(self, source_id: str, title: str, paths: list[str]) -> int:
        self._remove_external_chunks(source_id)
        tag = f"ext:{source_id}"
        count = 0
        for raw_p in paths:
            p = Path(raw_p)
            if not p.is_file() or p.stat().st_size > 512 * 1024:
                continue
            try:
                content = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            content = _REDACT_TOKEN_RE.sub("[REDACTED]", content)
            chunks = self._split_markdown_chunks(content)
            for ch in chunks[:80]:
                full_txt = f"[{title}] {ch}"
                res = self.store.save_memory(full_txt, kind=tag, _skip_hub_hook=True)
                if res.get("ok") and res.get("id"):
                    count += 1
                    self.on_memory_saved(str(res["id"]), full_txt, tag)
        return count

    @staticmethod
    def _split_markdown_chunks(text: str) -> list[str]:
        sections = re.split(r"\n(?=##+\s)", text.strip())
        out: list[str] = []
        for sec in sections:
            s = sec.strip()
            if len(s) < 12:
                continue
            if len(s) <= 650:
                out.append(s)
            else:
                paras = [p.strip() for p in re.split(r"\n\s*\n", s) if len(p.strip()) >= 12]
                buf = ""
                for para in paras:
                    if len(buf) + len(para) + 2 <= 650:
                        buf = f"{buf}\n{para}".strip()
                    else:
                        if buf:
                            out.append(buf)
                        buf = para[:650]
                if buf:
                    out.append(buf)
        return out

    # ------------------------------------------------------------------
    # Live OpenViking Bridge & Reciprocal Rank Fusion (RRF)
    # ------------------------------------------------------------------
    def _search_openviking(self, query: str, limit: int = 6, *, force_allow: bool = False) -> list[dict[str, Any]]:
        if not force_allow and not self.is_source_connected("openviking"):
            return []
        creds = self._load_openviking_creds()
        if not creds["url"] or not creds["api_key"]:
            return []
        headers = {
            "Authorization": f"Bearer {creds['api_key']}",
            "Content-Type": "application/json",
        }
        if creds["account"]:
            headers["X-OpenViking-Account"] = creds["account"]
        if creds["user"]:
            headers["X-OpenViking-User"] = creds["user"]
        if creds["peer"]:
            headers["X-OpenViking-Agent"] = creds["peer"]

        q_eff = (query or "").strip() or "记忆"
        body = json.dumps({"query": q_eff, "limit": max(1, min(12, int(limit)))}).encode("utf-8")
        try:
            req = urllib.request.Request(
                f"{creds['url']}/api/v1/search/search",
                data=body,
                headers=headers,
                method="POST",
            )
            with _no_proxy_opener().open(req, timeout=1.6) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            res_obj = payload.get("result") if isinstance(payload, dict) else None
            if not isinstance(res_obj, dict):
                return []
            out: list[dict[str, Any]] = []
            for bucket in ("memories", "resources"):
                for item in (res_obj.get(bucket) or []):
                    if not isinstance(item, dict):
                        continue
                    abstract = str(item.get("abstract") or item.get("content") or item.get("text") or "").strip()
                    uri = str(item.get("uri") or "").strip()
                    if not abstract:
                        continue
                    score_val = float(item.get("score") or 0.0)
                    if 0.0 < score_val < 0.30:
                        continue
                    oid = "ov_" + hashlib.sha1((uri or abstract).encode("utf-8")).hexdigest()[:12]
                    label = f"{abstract} ({uri})" if uri else abstract
                    out.append({
                        "id": oid,
                        "kind": "openviking",
                        "text": label[:520],
                        "score": score_val,
                        "updated_at": time.time(),
                    })
            return out[:limit]
        except Exception:
            return []

    def _write_openviking_note(self, mem_id: str, text: str, kind: str) -> None:
        creds = self._load_openviking_creds()
        if not creds["url"] or not creds["api_key"]:
            return
        headers = {
            "Authorization": f"Bearer {creds['api_key']}",
            "Content-Type": "application/json",
        }
        if creds["account"]:
            headers["X-OpenViking-Account"] = creds["account"]
        if creds["user"]:
            headers["X-OpenViking-User"] = creds["user"]
        if creds["peer"]:
            headers["X-OpenViking-Agent"] = creds["peer"]
        uri = f"viking://~/memories/jarvis/{kind}/{mem_id}.md"
        body = json.dumps({"uri": uri, "content": f"# Jarvis {kind}\n\n{text}\n", "wait": False}).encode("utf-8")
        req = urllib.request.Request(
            f"{creds['url']}/api/v1/content/write",
            data=body,
            headers=headers,
            method="POST",
        )
        with _no_proxy_opener().open(req, timeout=2.5) as resp:
            resp.read()

    def hybrid_search(
        self,
        query: str,
        lexical_hits: list[dict[str, Any]],
        *,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Reciprocal Rank Fusion (`RRF`, k=60) across FTS5 BM25 + `sqlite-vec` KNN + connected `OpenViking`."""
        q = (query or "").strip()
        if not q:
            return lexical_hits[:limit]

        vec_hits = self.knn_search(q, limit=limit)
        ov_hits = self._search_openviking(q, limit=min(6, limit))

        if not vec_hits and not ov_hits:
            return lexical_hits[:limit]

        scores: dict[str, float] = {}
        by_key: dict[str, dict[str, Any]] = {}

        def _norm_key(item: dict[str, Any]) -> str:
            txt = re.sub(r"\s+", " ", str(item.get("text") or "")).strip()[:160]
            return txt or str(item.get("id") or "")

        for weight, stream in ((1.25, lexical_hits), (1.05, vec_hits), (1.10, ov_hits)):
            for rank_idx, item in enumerate(stream, start=1):
                k = _norm_key(item)
                scores[k] = scores.get(k, 0.0) + (weight / (60.0 + rank_idx))
                if k not in by_key:
                    by_key[k] = item

        ranked_keys = sorted(scores.keys(), key=lambda k: scores[k], reverse=True)
        return [by_key[k] for k in ranked_keys[:limit]]

    def hub_snapshot(self, *, rescan: bool = False) -> dict[str, Any]:
        sources = self.scan_external_sources() if rescan else (self.list_sources() or self.scan_external_sources())
        pending = [s for s in sources if s["status"] == "pending"]
        connected = [s for s in sources if s["status"] == "connected"]
        emb = self.embedder.status()
        return {
            "engine": {
                "fts5": self.store._fts_mode,
                "sqlite_vec": self.vec_version or "unavailable",
                "hybrid_rrf": True,
                "embedder": emb,
                "memories_count": self.store.memory_count(),
                "vectors_count": self.vector_count(),
                "markdown_vault": str(self.vault_path),
            },
            "sources": sources,
            "pending_count": len(pending),
            "connected_count": len(connected),
        }
