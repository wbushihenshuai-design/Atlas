"""Cross-language probe for internal/memoryprofile (embedding-profile pure logic).

Run from the repo root:
    python internal/memoryprofile/testdata/probe_memoryprofile.py

Executes the REAL services/memory owner with no source modification:
  - models.py: EmbeddingProfile.__post_init__ validation, derive_id,
    to_dict, content_sha256, and MemoryQuery's embedding_profile_id check.
  - repository.py: a real in-memory SQLiteMemoryRepository drives
    register_profile (immutability/ProfileConflict + the exact stored
    definition_json bytes read back from the table) and profile_progress
    (status/index_backend/migration counters, dedupe semantics).
  - service.py: a real MemoryService backed by the deterministic
    FakeEmbeddingAdapter drives embedding_profiles (ACL-filtered records,
    the single adapter profile) and the {"profiles": [...]} envelope.

All ids/times/vectors are explicit or deterministic; two consecutive runs are
byte-identical (no clock, no uuid, no RNG). Each case prints one JSON line
{"case","out"}; gen_test_pins.py hardcodes them as Go pins.
"""
from __future__ import annotations

import json
import os
import platform
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from services.memory import embeddings as EMB  # noqa: E402
from services.memory import models as M  # noqa: E402
from services.memory import repository as R  # noqa: E402
from services.memory import service as S  # noqa: E402
from services.memory.errors import MemoryError  # noqa: E402


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def ordered(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def capture(fn):
    try:
        return {"ok": True, "value": fn()}
    except MemoryError as exc:
        return {"ok": False, "kind": type(exc).__name__, "code": exc.code,
                "status_code": exc.status_code, "message": exc.message,
                "retryable": exc.retryable, "details": exc.details}
    except ValueError as exc:
        return {"ok": False, "kind": "ValueError", "message": str(exc)}


def profile(**kwargs):
    base = dict(profile_id="emb_a", model="fake-hashed-char-ngram", model_revision="rev1",
                tokenizer_revision="tok1", dimensions=16)
    base.update(kwargs)
    return M.EmbeddingProfile(**base)


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform, "os_name": os.name})

    emit("defaults", profile().to_dict())

    # ---- to_dict ordering / projections ----
    emit("to_dict[ascii]", ordered(profile().to_dict()))
    emit("to_dict[zh]", ordered(profile(profile_id="emb_zh", model="模型", model_revision="修订",
                                        tokenizer_revision="切词", dimensions=1024,
                                        normalization="none", distance="dot").to_dict()))
    emit("to_dict[special]", ordered(profile(model='q"uote\\back\nline\ttab', model_revision="\u0001ctl").to_dict()))

    # ---- profile_id validation (fullmatch) ----
    profile_ids = [
        ("bare", "emb_a"), ("prefix-only", "emb_"), ("upper", "emb_ABC"),
        ("prefixed", "xemb_a"), ("dotted", "emb_a.b-c_d"), ("space", "emb_a b"),
        ("newline", "emb_a\n"), ("trailing-space", "emb_a "), ("slash", "emb_a/b"),
        ("unicode", "emb_ü"), ("zero", "emb_0"), ("dots", "emb_..-"),
    ]
    for label, candidate in profile_ids:
        emit(f"profile_id[{label}]", capture(lambda c=candidate: profile(profile_id=c).to_dict()))

    # ---- field validation ----
    validations = [
        ("model-empty", {"model": ""}),
        ("model-rev-empty", {"model_revision": ""}),
        ("tokenizer-rev-empty", {"tokenizer_revision": ""}),
        ("dims-0", {"dimensions": 0}),
        ("dims-1", {"dimensions": -1}),
        ("dims-1-ok", {"dimensions": 1}),
        ("norm-none", {"normalization": "none"}),
        ("norm-l2-ok", {"normalization": "l2"}),
        ("norm-upper", {"normalization": "L2"}),
        ("norm-empty", {"normalization": ""}),
        ("distance-dot", {"distance": "dot"}),
        ("distance-l2", {"distance": "l2"}),
        ("distance-euclid", {"distance": "euclid"}),
        ("distance-empty", {"distance": ""}),
        ("multi-invalid-profile-first", {"profile_id": "bad", "model": "", "dimensions": 0}),
        ("multi-invalid-model-first", {"model": "", "dimensions": 0, "normalization": "x"}),
        ("multi-invalid-dims-first", {"dimensions": 0, "normalization": "x"}),
    ]
    for label, kwargs in validations:
        emit(f"validation[{label}]", capture(lambda kw=kwargs: profile(**kw).to_dict()))

    # ---- derive_id (canonical SHA-256 identity) ----
    derives = [
        ("fake", dict(model="fake-hashed-char-ngram", model_revision="rev1",
                      tokenizer_revision="tok1", dimensions=16)),
        ("bge-defaults", dict(model="bge-m3", model_revision="a" * 64,
                              tokenizer_revision="b" * 64, dimensions=1024)),
        ("norm-none-dot", dict(model="bge-m3", model_revision="r", tokenizer_revision="t",
                               dimensions=1024, normalization="none", distance="dot")),
        ("distance-l2", dict(model="m", model_revision="r", tokenizer_revision="t",
                             dimensions=8, distance="l2")),
        ("unicode-escapes", dict(model='模型"x\\y\n\t', model_revision="修订",
                                 tokenizer_revision="切\u0001", dimensions=7)),
        ("dims-zero", dict(model="m", model_revision="r", tokenizer_revision="t", dimensions=0)),
        ("dims-large", dict(model="m", model_revision="r", tokenizer_revision="t", dimensions=1000000)),
        ("empty-strings", dict(model="", model_revision="", tokenizer_revision="", dimensions=1)),
    ]
    for label, kwargs in derives:
        emit(f"derive[{label}]", M.EmbeddingProfile.derive_id(**kwargs))

    # ---- register_profile immutability + stored definition_json bytes ----
    repo = R.SQLiteMemoryRepository(":memory:")
    p1 = profile(profile_id="emb_reg", model="model-one")

    def row_bytes(profile_id):
        row = repo._connection.execute(
            "SELECT definition_json FROM embedding_profiles WHERE profile_id = ?", (profile_id,)
        ).fetchone()
        return None if row is None else row["definition_json"]

    register_steps = []

    def step(name, fn):
        entry = capture(fn)
        entry["op"] = name
        register_steps.append(entry)

    step("register p1", lambda: repo.register_profile(p1))
    step("row p1", lambda: row_bytes("emb_reg"))
    step("register p1 again", lambda: repo.register_profile(p1))
    step("register p1 identical copy", lambda: repo.register_profile(profile(profile_id="emb_reg", model="model-one")))
    step("row p1 after no-ops", lambda: row_bytes("emb_reg"))
    step("register conflict", lambda: repo.register_profile(profile(profile_id="emb_reg", model="model-two")))
    step("get profile after conflict", lambda: repo.get_profile("emb_reg").to_dict())
    step("row p1 after conflict", lambda: row_bytes("emb_reg"))
    step("register p-zh", lambda: repo.register_profile(
        profile(profile_id="emb_zh", model="模型", model_revision="修订")))
    step("row p-zh", lambda: row_bytes("emb_zh"))
    emit("register_transcript", register_steps)

    # ---- profile_progress + embedding_profiles projection ----
    repo = R.SQLiteMemoryRepository(":memory:")
    adapter = EMB.FakeEmbeddingAdapter(dimensions=16)
    service = S.MemoryService(repo, adapter)
    profile_now = adapter.profile
    vector = np.zeros((profile_now.dimensions,), dtype=np.float32)

    def make_record(memory_id, owner, visibility, text, workspace="w1", revision=1):
        return M.MemoryRecord(
            memory_id=memory_id, workspace_id=workspace, owner_principal_id=owner,
            session_id=None, source_run_id=None, kind="fact", text=text, visibility=visibility,
            revision=revision,
            embedding=M.Embedding(profile_now, M.content_sha256(text), "ready"),
            created_at="2024-01-01T00:00:00+00:00", updated_at="2024-01-01T00:00:00+00:00",
        )

    r1 = make_record("r1", "boss", "principal", "alpha")
    r2 = make_record("r2", "other", "workspace", "beta")
    r3 = make_record("r3", "other", "principal", "gamma")
    r4 = make_record("r4", "boss", "principal", "delta", workspace="w2")
    for record in (r1, r2, r3, r4):
        repo.create_record(record, vector)
    context = M.RequestContext(workspace_id="w1",
                               principal=M.Principal("boss", scopes=frozenset({"memory:read"})))

    emit("progress[acl_ready]", ordered(service.embedding_profiles(context, "w1")[0]))
    emit("envelope[acl_ready]", ordered({"profiles": service.embedding_profiles(context, "w1")}))

    repo.vector_index.delete("r2")
    emit("progress[backfilling]", ordered(service.embedding_profiles(context, "w1")[0]))

    emit("progress[duplicate_records]", ordered(
        repo.profile_progress(profile_now, [r1, r2, r1])))
    emit("progress[zero_records]", ordered(repo.profile_progress(profile_now, [])))
    context_empty = M.RequestContext(workspace_id="w-empty",
                                     principal=M.Principal("boss", scopes=frozenset({"memory:read"})))
    emit("progress[empty_workspace]", ordered(service.embedding_profiles(context_empty, "w-empty")[0]))
    context_other = M.RequestContext(workspace_id="w1",
                                     principal=M.Principal("other", scopes=frozenset({"memory:read"})))
    emit("progress[acl_other]", ordered(service.embedding_profiles(context_other, "w1")[0]))

    # ---- content_sha256 (reuses normalize_text/NFC) ----
    for label, text in [("cafe", "café"), ("cafe-decomposed", "cafe\u0301"),
                        ("hangul", "한"), ("hangul-decomposed", "\u1112\u1161\u11ab"),
                        ("padded", "  alpha  "), ("emoji", "😀"),
                        ("empty", ""), ("blank", "   "), ("too-long", "a" * 32769)]:
        emit(f"content_sha[{label}]", capture(lambda t=text: M.content_sha256(t)))

    # ---- MemoryQuery embedding_profile_id validation (the pure profile-id gate) ----
    def validate_query_profile(candidate):
        try:
            M.MemoryQuery(workspace_id="w1", query="q", embedding_profile_id=candidate or None)
            return {"ok": True}
        except ValueError as exc:
            return {"ok": False, "kind": "ValueError", "message": str(exc)}

    for candidate in ["emb_a", "emb_bad!", ""]:
        emit(f"query_profile_id[{candidate}]", validate_query_profile(candidate))


if __name__ == "__main__":
    main()