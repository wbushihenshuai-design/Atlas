"""Cross-language probe for internal/memorylogic (Go port of memory search math).

Run from the repo root:  python internal/memorylogic/testdata/probe_memorylogic.py

Executes the REAL owner functions with no source modification:
  - services/memory/models.py normalize_text (strip/length/NFC)
  - services/memory/repository.py SqliteBlobVectorIndex.search (exact NumPy
    cosine over float32 BLOBs in an in-memory SQLite database) and
    SQLiteMemoryRepository.keyword_scores (FTS5 trigram bm25 rank transform)
  - services/memory/service.py MemoryService.search (hybrid fusion,
    semantic_min_score gating, ordering) with the deterministic
    FakeEmbeddingAdapter, plus the constructor weight validation.

BLAS thread pools are pinned to 1 before importing numpy (the same reason the
owner's bwrap prefix pins them: per-thread arenas can fail to allocate).
uuid.uuid4 is replaced probe-side with a deterministic counter so the emitted
memory/request ids (and therefore the id tie-break pins) are reproducible; no
owner source is modified.

Each case prints one JSON line {"case", "out"}; the literal outputs are
hardcoded as alignment pins in internal/memorylogic/memorylogic_test.go.
Realistic (non-exact float32) cosine scores are pinned as Python literals and
compared in Go with a documented accumulation-noise tolerance; exact-arithmetic
fixtures are compared bit-for-bit. The pure-edge section pins semantic gating
(NaN excluded, >= threshold inclusive), the max(0.0, x) fusion clamp, the
(-score, id) tie-break and Python negative-limit slicing.
"""
from __future__ import annotations

import os

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

import json
import math
import platform
import sys
import unicodedata
import uuid
from dataclasses import replace
from pathlib import Path

# Probe-side determinism: stable ids for reproducible tie-break pins.
_uuid_counter = iter(range(1, 1 << 30))
uuid.uuid4 = lambda: uuid.UUID(int=next(_uuid_counter))

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from services.memory.embeddings import FakeEmbeddingAdapter  # noqa: E402
from services.memory.errors import MemoryError  # noqa: E402
from services.memory.models import (  # noqa: E402
    Embedding, EmbeddingProfile, MemoryQuery, MemoryRecord, Principal,
    RequestContext, normalize_text,
)
from services.memory.repository import SQLiteMemoryRepository  # noqa: E402
from services.memory.service import MemoryService  # noqa: E402


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def norm_case(text):
    try:
        out = normalize_text(text)
        return {"ok": True, "value": out}
    except ValueError as exc:
        return {"ok": False, "err": str(exc)}


PROFILE = EmbeddingProfile(profile_id="emb_vec", model="m", model_revision="r",
                           tokenizer_revision="t", dimensions=4)


def record(memory_id, text, vector, revision=1, workspace="ws_vec"):
    return MemoryRecord(
        memory_id=memory_id, workspace_id=workspace, owner_principal_id="usr_owner",
        session_id=None, source_run_id=None, kind="fact", text=text,
        visibility="workspace", revision=revision,
        embedding=Embedding(PROFILE, "sha_" + memory_id, "ready"),
        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
    )


def cosine_case(repo, query, rows, candidates, limit, case):
    """rows: list of (memory_id, vector) already upserted; call the REAL search."""
    try:
        matches = repo.vector_index.search(
            workspace_id="ws_vec", profile_id="emb_vec",
            query_vector=np.asarray(query, dtype=np.float32),
            candidate_ids=frozenset(candidates), limit=limit)
        emit(case, {"ok": True, "matches": [[m, s] for m, s in matches]})
    except MemoryError as exc:
        emit(case, {"ok": False, "kind": "MemoryError", "code": exc.code,
                    "message": exc.message, "status": exc.status_code,
                    "retryable": exc.retryable})
    except ValueError as exc:
        emit(case, {"ok": False, "kind": "ValueError", "err": str(exc)})


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform,
                    "numpy": np.__version__, "unicodedata": unicodedata.unidata_version})

    # ---- normalize_text ----
    norm_inputs = [
        "hello world", "  café  ", "cafe\u0301", "\u1112\u1161\u11AB",
        "\u1100\u1161", "\uAC00\u11A8", "a\u0315\u0300", "e\u0301\u0301",
        "ＲＭ", "株式会社", "\u2126", "A\u030A", "\u00C5", "\U0001F600",
        "\u0344", "\u09DC", "\u0929", "\u1100\u1161\u11A8", "\uFFA0\uFFA1",
        "각", "ﬀ", "²", "", "   ", "\u00a0", "\x1c", "\t\n",
        "a\u0300\u0315", "\u01F4", "\u1E08", "\u0041\u030A\u0301",
    ]
    for text in norm_inputs:
        emit(f"norm[{text!r}]", norm_case(text))
    emit("norm_len_32768", {"ok": True, "len": len(normalize_text("a" * 32768))})
    emit("norm_len_32769", norm_case("a" * 32769))
    emit("norm_len_32768_nfc", norm_case("e\u0301" * 16384))  # 32768 chars -> 16384 NFC

    # ---- vector index: exact-arithmetic fixtures (bit-exact pins) ----
    repo = SQLiteMemoryRepository(":memory:")
    repo.register_profile(PROFILE)
    exact_rows = [("m1", [4.0, 3.0]), ("m2", [3.0, 4.0]), ("m3", [-3.0, -4.0]),
                  ("m4", [0.0, 0.0]), ("m5", [1.0, 0.0]), ("m6", [0.0, 1.0])]
    for mid, vec in exact_rows:
        repo.create_record(record(mid, "text " + mid, np.asarray(vec, dtype=np.float32)),
                           np.asarray(vec, dtype=np.float32))
    all_ids = [mid for mid, _ in exact_rows]
    cosine_case(repo, [3.0, 4.0], exact_rows, all_ids, 10, "cos_exact_q34")
    cosine_case(repo, [3.0, 4.0], exact_rows, all_ids, 2, "cos_exact_q34_lim2")
    cosine_case(repo, [3.0, 4.0], exact_rows, all_ids, -1, "cos_exact_q34_limneg")
    cosine_case(repo, [3.0, 4.0], exact_rows, ["m1", "m3"], 10, "cos_exact_candidates")
    cosine_case(repo, [0.0, 0.0], exact_rows, all_ids, 10, "cos_zero_query")
    cosine_case(repo, [3.0, 4.0], exact_rows, [], 10, "cos_empty_candidates")
    cosine_case(repo, [1.0, 2.0, 3.0], exact_rows, all_ids, 10, "cos_dim_mismatch")
    cosine_case(repo, [1.0, 2.0, 3.0], exact_rows, ["m1"], 10, "cos_dim_mismatch_filtered")
    cosine_case(repo, [1.0, float("nan")], exact_rows, all_ids, 10, "cos_nan_query")
    cosine_case(repo, [1.0, float("inf")], exact_rows, all_ids, 10, "cos_inf_query")
    cosine_case(repo, [1e-25, 1e-25], exact_rows, all_ids, 10, "cos_underflow_query")
    cosine_case(repo, [0.1, 0.2], exact_rows, ["m1", "m2"], 10, "cos_f64_rounding")

    # duplicate memory_id across revisions (upsert keeps both rows)
    repo.vector_index.upsert(workspace_id="ws_vec", profile_id="emb_vec", memory_id="m1",
                             revision=2, content_sha256="sha_m1_r2",
                             vector=np.asarray([3.0, 4.0], dtype=np.float32))
    cosine_case(repo, [3.0, 4.0], exact_rows, all_ids, 10, "cos_duplicate_revisions")
    dup = repo.vector_index.search(workspace_id="ws_vec", profile_id="emb_vec",
                                   query_vector=np.asarray([3.0, 4.0], dtype=np.float32),
                                   candidate_ids=frozenset(all_ids), limit=10)
    emit("gate_duplicate", {m: s for m, s in dup if s >= 0.12})
    emit("py_max_nan", max(0.0, float("nan")))

    # integer 3-d fixtures: sqrt(14)/sqrt(77) norms, exact dot
    repo3 = SQLiteMemoryRepository(":memory:")
    p3 = EmbeddingProfile(profile_id="emb_vec3", model="m", model_revision="r",
                          tokenizer_revision="t", dimensions=3)
    repo3.register_profile(p3)
    rows3 = [("a", [1.0, 2.0, 3.0]), ("b", [4.0, 5.0, 6.0]), ("c", [6.0, 5.0, 4.0]),
             ("d", [-1.0, -2.0, -3.0])]
    for mid, vec in rows3:
        r = replace(record(mid, "t", np.asarray(vec, dtype=np.float32)),
                    embedding=Embedding(p3, "sha", "ready"))
        repo3.create_record(r, np.asarray(vec, dtype=np.float32))
    try:
        matches = repo3.vector_index.search(workspace_id="ws_vec", profile_id="emb_vec3",
                                            query_vector=np.asarray([1.0, 2.0, 3.0], dtype=np.float32),
                                            candidate_ids=frozenset(["a", "b", "c", "d"]), limit=10)
        emit("cos_exact_3d", {"ok": True, "matches": [[m, s] for m, s in matches]})
    except MemoryError as exc:
        emit("cos_exact_3d", {"ok": False, "code": exc.code})

    # mixed dimensions: the mismatched row errors only when it is a candidate
    repoM = SQLiteMemoryRepository(":memory:")
    pM = EmbeddingProfile(profile_id="emb_mix", model="m", model_revision="r",
                          tokenizer_revision="t", dimensions=3)
    repoM.register_profile(pM)
    for mid, vec in [("good", [1.0, 2.0, 3.0]), ("bad", [1.0, 2.0])]:
        r = replace(record(mid, "t", np.asarray(vec, dtype=np.float32)),
                    embedding=Embedding(pM, "sha", "ready"))
        repoM.create_record(r, np.asarray(vec, dtype=np.float32))
    for case, cands in [("cos_mix_candidates_good", ["good"]),
                        ("cos_mix_candidates_both", ["good", "bad"])]:
        try:
            matches = repoM.vector_index.search(workspace_id="ws_vec", profile_id="emb_mix",
                                                query_vector=np.asarray([1.0, 2.0, 3.0], dtype=np.float32),
                                                candidate_ids=frozenset(cands), limit=10)
            emit(case, {"ok": True, "matches": [[m, s] for m, s in matches]})
        except MemoryError as exc:
            emit(case, {"ok": False, "kind": "MemoryError", "code": exc.code,
                        "message": exc.message, "status": exc.status_code,
                        "retryable": exc.retryable})

    # ---- realistic float32 vectors (tolerance pins; accumulation noise) ----
    rng = np.random.default_rng(20260101)
    for n in (8, 64, 512):
        q = rng.standard_normal(n).astype(np.float32)
        vs = [rng.standard_normal(n).astype(np.float32) for _ in range(3)]
        rep = SQLiteMemoryRepository(":memory:")
        pn = EmbeddingProfile(profile_id="emb_rand", model="m", model_revision="r",
                              tokenizer_revision="t", dimensions=n)
        rep.register_profile(pn)
        ids = []
        for i, v in enumerate(vs):
            mid = f"r{n}_{i}"
            ids.append(mid)
            r = replace(record(mid, "t", v), embedding=Embedding(pn, "sha", "ready"))
            rep.create_record(r, v)
        matches = rep.vector_index.search(workspace_id="ws_vec", profile_id="emb_rand",
                                          query_vector=q, candidate_ids=frozenset(ids), limit=10)
        emit(f"cos_rand{n}", {"query": q.tolist(),
                              "rows": [[mid, v.tolist()] for mid, v in zip(ids, vs)],
                              "matches": [[m, s] for m, s in matches]})

    # ---- keyword_scores (real FTS5 trigram bm25) ----
    krepo = SQLiteMemoryRepository(":memory:")
    krepo.register_profile(PROFILE)
    ktexts = {"k1": "the cat sat on the mat", "k2": "cats are small animals",
              "k3": "记忆搜索与混合排序", "k4": "the dog ran fast"}
    for mid, text in ktexts.items():
        krepo.create_record(record(mid, text, np.asarray([1.0, 0.0, 0.0, 0.0], dtype=np.float32)),
                            np.asarray([1.0, 0.0, 0.0, 0.0], dtype=np.float32))
    kids = frozenset(ktexts)
    for q in ["cat", "ca", "the", "记忆搜索", "记忆", "cat sat", 'cat" OR "1', "dog ran fast"]:
        scores = krepo.keyword_scores(q, kids)
        stripped = q.strip()
        ranks = {}
        if len(stripped) >= 3:
            match = '"' + stripped.replace('"', '""') + '"'
            rows = krepo._connection.execute(
                "SELECT memory_id, bm25(memory_fts) AS rank FROM memory_fts WHERE memory_fts MATCH ?",
                (match,)).fetchall()
            ranks = {row["memory_id"]: float(row["rank"]) for row in rows}
        emit(f"kw[{q!r}]", {"scores": scores, "ranks": ranks})
    emit("kw_empty_candidates", krepo.keyword_scores("cat", frozenset()))
    rows = krepo._connection.execute(
        "SELECT memory_id, bm25(memory_fts) AS rank FROM memory_fts WHERE memory_fts MATCH ?",
        ('"the"',)).fetchall()
    emit("kw_the_cand_k1", {"scores": krepo.keyword_scores("the", frozenset({"k1"})),
                            "ranks": {row["memory_id"]: float(row["rank"]) for row in rows}})

    # ---- full MemoryService.search with the deterministic fake adapter ----
    adapter = FakeEmbeddingAdapter(dimensions=16, synonyms={"咖啡": ["coffee"]})
    srepo = SQLiteMemoryRepository(":memory:")
    service = MemoryService(srepo, adapter)
    principal = Principal(principal_id="usr_reader", kind="user",
                          scopes=frozenset({"memory:read", "memory:write"}))
    ctx = RequestContext(workspace_id="ws_mem", principal=principal)
    stexts = {"s1": "coffee brewing guide", "s2": "咖啡冲泡指南", "s3": "the cat sat on the mat",
              "s4": "unrelated quantum physics text", "s5": "coffee"}
    kinds = {"s1": "fact", "s2": "fact", "s3": "episode", "s4": "fact", "s5": "preference"}
    for mid, text in stexts.items():
        service.create_memory(ctx, workspace_id="ws_mem", owner_principal_id="usr_reader",
                              kind=kinds[mid], text=text, visibility="workspace")
    # record ids are uuid-based; map them by text for stable pins
    recs = {r.text: r for r in srepo.list_records("ws_mem")}
    emit("service_texts", {mid: {"memory_id": recs[t].memory_id, "kind": recs[t].kind,
                                 "revision": recs[t].revision,
                                 "vector": adapter.embed([t])[0].tolist()}
                           for mid, t in stexts.items()})

    def search_case(case, query, mode="hybrid", limit=5, min_score=0.12, kw=0.4, sw=0.6):
        svc = MemoryService(srepo, adapter, keyword_weight=kw, semantic_weight=sw,
                            semantic_min_score=min_score)
        q = MemoryQuery(workspace_id="ws_mem", query=query, mode=mode, limit=limit)
        result = svc.search(ctx, q)
        candidates = frozenset(r.memory_id for r in srepo.list_records("ws_mem"))
        ranks = {}
        stripped = query.strip()
        if mode in ("keyword", "hybrid") and len(stripped) >= 3:
            match = '"' + stripped.replace('"', '""') + '"'
            rows = srepo._connection.execute(
                "SELECT memory_id, bm25(memory_fts) AS rank FROM memory_fts WHERE memory_fts MATCH ?",
                (match,)).fetchall()
            ranks = {row["memory_id"]: float(row["rank"]) for row in rows if row["memory_id"] in candidates}
        qvec = adapter.embed([query])[0]
        matches = srepo.vector_index.search(workspace_id="ws_mem",
                                            profile_id=adapter.profile.profile_id,
                                            query_vector=qvec, candidate_ids=candidates,
                                            limit=len(candidates))
        emit(case, {"hits": [{"memory_id": h.memory_id, "score": h.score, "kind": h.kind,
                              "revision": h.revision} for h in result.hits],
                    "mode": result.mode, "profile_id": result.embedding_profile_id,
                    "query_vector": qvec.tolist(),
                    "ranks": ranks, "matches": [[m, s] for m, s in matches],
                    "candidates": sorted(candidates)})

    search_case("search_hybrid_coffee", "coffee")
    search_case("search_hybrid_cjk", "咖啡")
    search_case("search_hybrid_cat", "cat")
    search_case("search_keyword_cat", "cat", mode="keyword")
    search_case("search_semantic_cat", "cat", mode="semantic")
    search_case("search_semantic_quantum", "quantum", mode="semantic")
    search_case("search_hybrid_gate09", "coffee", min_score=0.9)
    search_case("search_hybrid_gate0", "coffee", min_score=0.0)
    search_case("search_hybrid_half", "coffee", kw=0.5, sw=0.5)
    search_case("search_hybrid_lim1", "coffee", limit=1)
    search_case("search_hybrid_miss", "zzzznotpresent")
    search_case("search_semantic_gate02", "咖啡", mode="semantic", min_score=0.2)
    search_case("search_semantic_negate", "zzzznotpresent", mode="semantic", min_score=-1.0)
    search_case("search_hybrid_negate", "zzzznotpresent", min_score=-1.0)

    # ---- pure edges: gating NaN/equality, fusion clamp, ordering, slicing ----
    emit("gate_nan", {m: s for m, s in [("x", float("nan")), ("y", 0.5)] if s >= 0.12})
    emit("gate_eq", {m: s for m, s in [("x", 0.12), ("y", math.nextafter(0.12, 0.0))] if s >= 0.12})
    _kw = {"a": 1.0}
    _sem = {"a": float("nan"), "b": -0.25}
    # sorted(): set-union iteration order is hash-seed dependent; values are not.
    emit("hybrid_nan_neg", dict(sorted({m: 0.4 * _kw.get(m, 0.0) + 0.6 * max(0.0, _sem.get(m, 0.0))
                                        for m in _kw.keys() | _sem.keys()}.items())))
    _scores = {"b": 0.5, "a": 0.5, "c": 0.75, "A": 0.5}
    emit("rank_tie", sorted(_scores, key=lambda i: (-_scores[i], i)))
    emit("rank_neg_limit", sorted(_scores, key=lambda i: (-_scores[i], i))[:-1])
    emit("rank_neg_over", sorted(_scores, key=lambda i: (-_scores[i], i))[:-9])

    # ---- constructor weight validation ----
    for kw, sw in [(0.4, 0.6), (0.5, 0.5), (0.0, 1.0), (-0.1, 1.1), (0.4, 0.61),
                   (0.4, 0.6000000001), (0.4, 0.5999999999), (float("nan"), 0.6),
                   (float("inf"), 0.6), (0.4, float("nan"))]:
        try:
            MemoryService(srepo, adapter, keyword_weight=kw, semantic_weight=sw)
            emit(f"weights[{kw},{sw}]", {"ok": True})
        except ValueError as exc:
            emit(f"weights[{kw},{sw}]", {"ok": False, "err": str(exc)})


if __name__ == "__main__":
    main()