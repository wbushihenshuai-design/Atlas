"""Cross-language probe for internal/memorycandidates (candidate approval pure logic).

Run from the repo root:  python internal/memorycandidates/testdata/probe_memorycandidates.py

Executes the REAL owner code in services/memory/service.py + repository.py +
models.py with only I/O replaced IN-MEMORY (no source file is modified):
  - SQLiteMemoryRepository runs on a throwaway ":memory:" SQLite db.
  - The embedding adapter is a fake (SimpleNamespace: real EmbeddingProfile +
    zero vectors); candidate propose/correct/approve/reject never need a real
    model, and approve's vector insert accepts finite zero vectors.
  - service.utc_now / repository.utc_now are frozen to
    "2026-01-02T03:04:05.123456Z"; new_candidate_id / new_memory_id are replaced
    by a deterministic counter (reset per scenario).
  - Candidate rows for listing order are inserted through the REAL
    repository.propose_candidate with controlled created_at/status/owner values.

Each case prints one JSON line {"case", "out"}; the literal outputs are hardcoded
as alignment pins in internal/memorycandidates/memorycandidates_test.go.
"""
from __future__ import annotations

import json
import platform
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

import services.memory.service as svc_mod  # noqa: E402
import services.memory.repository as repo_mod  # noqa: E402
from services.memory.errors import MemoryError  # noqa: E402
from services.memory.models import (  # noqa: E402
    CandidateMemory, EmbeddingProfile, Principal, RequestContext, content_sha256,
)
from services.memory.repository import SQLiteMemoryRepository  # noqa: E402
from services.memory.service import MemoryService  # noqa: E402

FROZEN_ISO = "2026-01-02T03:04:05.123456Z"
svc_mod.utc_now = lambda: FROZEN_ISO
repo_mod.utc_now = lambda: FROZEN_ISO


class Ids:
    def __init__(self):
        self.n = 0

    def reset(self):
        self.n = 0

    def candidate(self):
        self.n += 1
        return f"cand_{self.n:04d}"

    def memory(self):
        self.n += 1
        return f"mem_{self.n:04d}"


ids = Ids()
svc_mod.new_candidate_id = ids.candidate
repo_mod.new_candidate_id = ids.candidate
svc_mod.new_memory_id = ids.memory

PROFILE = EmbeddingProfile(profile_id="emb_probe", model="m", model_revision="r1",
                           tokenizer_revision="t1", dimensions=4)
ADAPTER = types.SimpleNamespace(profile=PROFILE,
                                embed=lambda texts: [np.zeros(4, dtype=np.float32) for _ in texts])


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def err(exc: MemoryError):
    return {"status": exc.status_code, "code": exc.code, "message": exc.message,
            "retryable": exc.retryable}


def ctx(ws="ws_probe", principal="p_probe", run_id="run_probe"):
    return RequestContext(workspace_id=ws,
                          principal=Principal(principal_id=principal,
                                              scopes=frozenset({"memory:read", "memory:write"})),
                          request_id="req_probe", run_id=run_id)


def fresh():
    ids.reset()
    repo = SQLiteMemoryRepository(":memory:")
    return repo, MemoryService(repo, ADAPTER)


def propose(svc, text="hello", kind="fact", ws="ws_probe", principal="p_probe",
            session_id=None, source_run_id=None, run_id="run_probe"):
    return svc.propose_candidate(ctx(ws, principal, run_id), workspace_id=ws, kind=kind,
                                 text=text, session_id=session_id, source_run_id=source_run_id)


def propose_cases():
    out = {}
    repo, svc = fresh()
    c = propose(svc, text="  e\u0301 café  ", session_id="s_1")
    out["nfc_keeps_whitespace"] = c.to_dict()
    c2 = propose(svc, text="plain", source_run_id="run_explicit")
    out["explicit_source_run"] = {k: c2.to_dict()[k] for k in ("source_run_id", "candidate_id")}
    for key, text in [("empty", ""), ("spaces", " \t\n"), ("sep_control", "\u001c"),
                      ("max_ok", "x" * 32768), ("too_long", "x" * 32769)]:
        try:
            c3 = propose(svc, text=text)
            out[key] = {"ok": True, "len": len(c3.text), "status": c3.status, "revision": c3.revision}
        except MemoryError as exc:
            out[key] = {"ok": False, "err": err(exc)}
    # CandidateMemory has NO __post_init__: an invalid kind proposes fine and
    # only fails at approve (MemoryRecord validation). Pinned quirk.
    c4 = propose(svc, text="bogus kind", kind="not_a_kind")
    out["invalid_kind_proposes"] = {k: c4.to_dict()[k] for k in ("kind", "status", "revision")}
    raw = CandidateMemory(candidate_id="cand_raw", workspace_id="ws", owner_principal_id="p",
                          session_id=None, source_run_id=None, kind="weird", text="t",
                          status="not_a_status", revision=0, created_at="x", updated_at="y")
    out["dataclass_unvalidated"] = {"kind": raw.kind, "status": raw.status, "revision": raw.revision}
    return out


def correct_cases():
    out = {}
    repo, svc = fresh()
    c = propose(svc, text="original")
    cid = c.candidate_id
    fixed = svc.correct_candidate(ctx(), cid, text="  new e\u0301  ", expected_revision=1)
    out["ok"] = fixed.to_dict()
    try:
        svc.correct_candidate(ctx(), cid, text="again", expected_revision=99)
        out["stale"] = {"raised": False}
    except MemoryError as exc:
        out["stale"] = {"raised": True, "err": err(exc)}
    # normalize BEFORE the revision guard: invalid text + stale -> VALIDATION_FAILED
    try:
        svc.correct_candidate(ctx(), cid, text="   ", expected_revision=99)
        out["invalid_text_stale_order"] = {"raised": False}
    except MemoryError as exc:
        out["invalid_text_stale_order"] = {"raised": True, "err": err(exc)}
    svc.approve_candidate(ctx(), cid, expected_revision=2)
    try:
        svc.correct_candidate(ctx(), cid, text="post approve", expected_revision=3)
        out["after_promote"] = {"raised": False}
    except MemoryError as exc:
        out["after_promote"] = {"raised": True, "err": err(exc)}
    repo2, svc2 = fresh()
    c2 = propose(svc2)
    svc2.reject_candidate(ctx(), c2.candidate_id, expected_revision=1)
    try:
        svc2.correct_candidate(ctx(), c2.candidate_id, text="post reject", expected_revision=2)
        out["after_reject"] = {"raised": False}
    except MemoryError as exc:
        out["after_reject"] = {"raised": True, "err": err(exc)}
    return out


def approve_cases():
    out = {}
    repo, svc = fresh()
    c = propose(svc, text="  café e\u0301  ", kind="preference", session_id="s_9")
    cid = c.candidate_id
    record = svc.approve_candidate(ctx(), cid, expected_revision=1)
    out["ok"] = {"record": record.to_dict(), "candidate": repo.get_candidate(cid).to_dict(),
                 "sha_matches_models": record.embedding.content_sha256 == content_sha256(c.text)}
    c2 = propose(svc, text="workspace visible")
    rec2 = svc.approve_candidate(ctx(), c2.candidate_id, expected_revision=1, visibility="workspace")
    out["visibility_workspace"] = rec2.visibility
    c_stale = propose(svc, text="truly stale")
    try:
        svc.approve_candidate(ctx(), c_stale.candidate_id, expected_revision=99)
        out["stale_revision"] = {"raised": False}
    except MemoryError as exc:
        out["stale_revision"] = {"raised": True, "err": err(exc)}
    try:
        svc.approve_candidate(ctx(), cid, expected_revision=2)
        out["already_promoted"] = {"raised": False}
    except MemoryError as exc:
        out["already_promoted"] = {"raised": True, "err": err(exc)}
    # invalid kind: propose succeeded, approve fails BEFORE promotion.
    # NOTE: this is a BARE ValueError (MemoryRecord.__post_init__ outside the
    # service try/except); router._errors converts it to 400 VALIDATION_FAILED.
    bad = propose(svc, text="bad kind", kind="not_a_kind")
    try:
        svc.approve_candidate(ctx(), bad.candidate_id, expected_revision=1)
        out["invalid_kind"] = {"raised": False}
    except MemoryError as exc:
        out["invalid_kind"] = {"raised": True, "err": err(exc),
                               "candidate": repo.get_candidate(bad.candidate_id).to_dict()}
    except ValueError as exc:
        out["invalid_kind"] = {"raised": True, "bare_value_error": str(exc),
                               "router_envelope": err(MemoryError("VALIDATION_FAILED", str(exc), status_code=400)),
                               "candidate": repo.get_candidate(bad.candidate_id).to_dict()}
    c3 = propose(svc, text="bad visibility")
    try:
        svc.approve_candidate(ctx(), c3.candidate_id, expected_revision=1, visibility="public")
        out["invalid_visibility"] = {"raised": False}
    except MemoryError as exc:
        out["invalid_visibility"] = {"raised": True, "err": err(exc),
                                     "candidate_status": repo.get_candidate(c3.candidate_id).status}
    except ValueError as exc:
        out["invalid_visibility"] = {"raised": True, "bare_value_error": str(exc),
                                     "candidate_status": repo.get_candidate(c3.candidate_id).status}
    # rejected candidate -> approve uses the SERVICE message
    c4 = propose(svc, text="rejected first")
    svc.reject_candidate(ctx(), c4.candidate_id, expected_revision=1)
    try:
        svc.approve_candidate(ctx(), c4.candidate_id, expected_revision=2)
        out["after_reject"] = {"raised": False}
    except MemoryError as exc:
        out["after_reject"] = {"raised": True, "err": err(exc)}
    # _candidate lookup guards: foreign workspace / foreign owner -> NOT_FOUND
    c5 = propose(svc, text="guarded")
    try:
        svc.approve_candidate(ctx(ws="ws_other"), c5.candidate_id, expected_revision=1)
        out["foreign_workspace"] = {"raised": False}
    except MemoryError as exc:
        out["foreign_workspace"] = {"raised": True, "err": err(exc)}
    try:
        svc.approve_candidate(ctx(principal="p_other"), c5.candidate_id, expected_revision=1)
        out["foreign_owner"] = {"raised": False}
    except MemoryError as exc:
        out["foreign_owner"] = {"raised": True, "err": err(exc)}
    try:
        svc.approve_candidate(ctx(), "cand_absent", expected_revision=1)
        out["absent"] = {"raised": False}
    except MemoryError as exc:
        out["absent"] = {"raised": True, "err": err(exc)}
    return out


def reject_cases():
    out = {}
    repo, svc = fresh()
    c = propose(svc)
    cid = c.candidate_id
    svc.reject_candidate(ctx(), cid, expected_revision=1)
    out["ok"] = repo.get_candidate(cid).to_dict()
    try:
        svc.reject_candidate(ctx(), cid, expected_revision=2)
        out["already_rejected"] = {"raised": False}
    except MemoryError as exc:
        out["already_rejected"] = {"raised": True, "err": err(exc)}
    c2 = propose(svc, text="stale reject")
    try:
        svc.reject_candidate(ctx(), c2.candidate_id, expected_revision=99)
        out["stale"] = {"raised": False}
    except MemoryError as exc:
        out["stale"] = {"raised": True, "err": err(exc)}
    c3 = propose(svc, text="promoted first")
    svc.approve_candidate(ctx(), c3.candidate_id, expected_revision=1)
    try:
        svc.reject_candidate(ctx(), c3.candidate_id, expected_revision=2)
        out["after_promote"] = {"raised": False}
    except MemoryError as exc:
        out["after_promote"] = {"raised": True, "err": err(exc)}
    return out


def forget_cases():
    out = {}
    repo, svc = fresh()
    c = propose(svc)
    svc.forget_candidate(ctx(), c.candidate_id)
    out["ok_absent_after"] = repo.get_candidate(c.candidate_id) is None
    try:
        svc.forget_candidate(ctx(), "cand_absent")
        out["absent"] = {"raised": False}
    except MemoryError as exc:
        out["absent"] = {"raised": True, "err": err(exc)}
    c2 = propose(svc)
    try:
        svc.forget_candidate(ctx(principal="p_other"), c2.candidate_id)
        out["foreign_owner"] = {"raised": False}
    except MemoryError as exc:
        out["foreign_owner"] = {"raised": True, "err": err(exc)}
    out["foreign_owner_still_present"] = repo.get_candidate(c2.candidate_id) is not None
    return out


def mk_candidate(cid, ws="ws_probe", owner="p_probe", status="proposed",
                 created="2026-01-01T00:00:00Z", kind="fact", text="t"):
    return CandidateMemory(candidate_id=cid, workspace_id=ws, owner_principal_id=owner,
                           session_id=None, source_run_id=None, kind=kind, text=text,
                           status=status, revision=1, created_at=created, updated_at=created)


def list_cases():
    repo, svc = fresh()
    rows = [
        mk_candidate("cand_b", created="2026-01-01T00:00:00Z"),
        mk_candidate("cand_a", created="2026-01-01T00:00:00Z"),
        mk_candidate("cand_c", created="2026-01-02T00:00:00Z"),
        mk_candidate("cand_d", status="promoted", created="2025-12-31T00:00:00Z"),
        mk_candidate("cand_e", status="rejected", created="2026-01-03T00:00:00Z"),
        mk_candidate("cand_f", ws="ws_other", created="2026-01-01T00:00:00Z"),
        mk_candidate("cand_g", owner="p_other", created="2026-01-01T00:00:00Z"),
    ]
    for c in rows:
        repo.propose_candidate(c)
    return {
        "repo_default": [c.candidate_id for c in repo.list_candidates("ws_probe")],
        "repo_history": [c.candidate_id for c in repo.list_candidates("ws_probe", include_history=True)],
        "service_owner_filter": [c.candidate_id for c in svc.list_candidates(ctx(), "ws_probe")],
        "service_other_principal": [c.candidate_id for c in svc.list_candidates(ctx(principal="p_other"), "ws_probe")],
        "first_dict": repo.list_candidates("ws_probe")[0].to_dict(),
    }


def reflect_cases():
    out = {}
    repo, svc = fresh()
    items = [f"obs {i}" for i in range(100)]
    got = svc.reflect(ctx(), items, workspace_id="ws_probe")
    out["100_ok"] = {"count": len(got), "first": got[0].text, "last": got[-1].text,
                     "source_run_ids": sorted({c.source_run_id for c in got})}
    try:
        svc.reflect(ctx(), items + ["one more"], workspace_id="ws_probe")
        out["101"] = {"raised": False}
    except MemoryError as exc:
        out["101"] = {"raised": True, "err": err(exc)}
    try:
        svc.reflect(ctx(), ["   "] * 101, workspace_id="ws_probe")
        out["101_all_blank"] = {"raised": False}
    except MemoryError as exc:
        out["101_all_blank"] = {"raised": True, "err": err(exc)}
    repo2, svc2 = fresh()
    filtered = svc2.reflect(ctx(), ["", "  ", "\u001c", "ok", " é ", "\u001cx\u001f"],
                            workspace_id="ws_probe")
    out["strip_filter"] = [c.text for c in filtered]
    # >32768 observation passes the strip filter, fails propose; earlier
    # candidates are ALREADY inserted (partial side effect, pinned).
    repo3, svc3 = fresh()
    try:
        svc3.reflect(ctx(), ["first ok", "x" * 32769], workspace_id="ws_probe")
        out["partial_side_effect"] = {"raised": False}
    except MemoryError as exc:
        out["partial_side_effect"] = {
            "raised": True, "err": err(exc),
            "persisted": [c.text for c in repo3.list_candidates("ws_probe")],
        }
    return out


def sha_cases():
    out = {}
    for text in ["hello", "e\u0301", "中文☕", "  padded  "]:
        out[text] = content_sha256(text)
    try:
        content_sha256("   ")
        out["blank"] = {"raised": False}
    except ValueError as exc:
        out["blank"] = {"raised": True, "err": str(exc)}
    return out


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform,
                    "numpy": np.__version__, "frozen_iso": FROZEN_ISO})
    emit("propose", propose_cases())
    emit("correct", correct_cases())
    emit("approve", approve_cases())
    emit("reject", reject_cases())
    emit("forget", forget_cases())
    emit("list", list_cases())
    emit("reflect", reflect_cases())
    emit("sha", sha_cases())


if __name__ == "__main__":
    main()
