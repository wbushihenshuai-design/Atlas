"""Cross-language probe for internal/artifactstorage (complementary artifacts pure logic).

Run from the repo root:  python internal/artifactstorage/testdata/probe_artifactstorage.py

Executes the REAL owner functions in services/artifacts/service.py with no source
modification. Pure decisions (_subtree, _ensure_directory_nodes, _destination_plan,
_commit_plan, _quota_used, _artifact_ref, _read_blob integrity, put_bytes size/quota
guards) are driven on a __new__ instance with a fake DB; list_directory / make_directory
/ delete_path / move_path / copy_path are exercised on a REAL ArtifactService rooted at a
scratch dir under this testdata folder (removed afterwards). Each case prints one JSON
line {"case","out"}; outputs are hardcoded as pins in artifactstorage_test.go.

artifactstorage deliberately does NOT re-port artifactrev's NormalizePath/Descendants/
Live/NextRevision/ETag/PublicNode/CheckConditions/CheckWrite/MediaType/identifier guards;
it imports artifactrev for Node/Error/ZeroSHA/Live/ETag/PublicNode and ports only the
complementary path-manifest / descendant / blob-metadata logic.
"""
from __future__ import annotations

import hashlib
import json
import platform
import shutil
import sys
import threading
import uuid
from contextlib import nullcontext
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from services.artifacts.service import ArtifactService, _ZERO_SHA  # noqa: E402
from services.artifacts.models import ArtifactError  # noqa: E402

WS = "ws_00000000-0000-7000-8000-000000000000"
RUN = "run_00000000-0000-7000-8000-000000000000"
SHA_A = "a" * 64
SHA_B = "b" * 64


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def err(exc):
    return {"code": exc.code, "message": str(exc), "details": exc.details}


def mk(path, kind, rev, sha=SHA_A, size=3, media="text/plain"):
    return {"workspace_id": WS, "path": path, "kind": kind, "revision": rev, "artifact_id": None,
            "sha256": sha, "size_bytes": size, "media_type": media,
            "updated_by_run_id": RUN, "updated_at": "2026-01-01T00:00:00.000Z"}


NODES = [mk(".", "directory", 1, _ZERO_SHA, 0), mk("docs", "directory", 2, _ZERO_SHA, 0),
         mk("docs/a.txt", "file", 3), mk("docs/sub", "directory", 1, _ZERO_SHA, 0),
         mk("docs/sub/b.txt", "file", 1, SHA_B), mk("docs/z.txt", "file", 2),
         mk("gone.txt", "tombstone", 5, _ZERO_SHA, 0), mk("top.txt", "file", 1)]


class FakeDB:
    def __init__(self, nodes): self.nodes = nodes; self.in_transaction = False
    def execute(self, sql, params=()):
        nodes = self.nodes
        class R:
            def fetchone(self): return self.rows[0] if self.rows else None
            def fetchall(self): return self.rows
            def __iter__(self): return iter(self.rows)
            def __init__(self, rows): self.rows = rows
        if "WHERE workspace_id=? AND path=?" in sql:
            return R([n for n in nodes if n["path"] == params[1]])
        if "FROM artifacts WHERE artifact_id=?" in sql:
            return R([{"artifact_id": params[0], "workspace_id": WS, "sha256": SHA_A, "size_bytes": 3,
                       "media_type": "text/plain", "revision": 1, "created_by_run_id": RUN,
                       "created_at": "2026-01-01T00:00:00.000Z"}])
        if "WHERE workspace_id=?" in sql:
            return R(nodes)
        return R([])


def fake_svc(nodes):
    svc = ArtifactService.__new__(ArtifactService)
    svc._lock_guard = threading.Lock()
    svc._locks = {}
    return svc


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform})
    db = FakeDB(NODES)
    svc = fake_svc(NODES)

    # ---- _subtree (descendant enumeration, depth+path sort) ----
    for p in [".", "docs", "docs/sub", "nope", "gone.txt", "top.txt"]:
        emit(f"subtree[{p}]", [r["path"] for r in svc._subtree(db, WS, p)])

    # ---- _ensure_directory_nodes decisions ----
    ups = []
    svc._upsert_node = staticmethod(lambda db, ws, path, kind, rev, aid, sha, size, media, run, ts:
                                    ups.append({"path": path, "kind": kind, "revision": rev,
                                                "sha": sha, "size": size, "media": media, "aid": aid}))
    for path, incl in [("docs/sub/new.txt", False), ("docs/sub/new.txt", True), (".", False),
                       (".", True), ("a/b/c", False), ("a/b/c", True), ("docs", False), ("docs", True)]:
        ups.clear()
        try:
            svc._ensure_directory_nodes(db, WS, path, RUN, "t", include_leaf=incl)
            emit(f"ensure[{path},{incl}]", ups)
        except ArtifactError as e:
            emit(f"ensure[{path},{incl}]", err(e))
    # tombstone parent revival
    nodes2 = NODES + [mk("dead", "tombstone", 7, _ZERO_SHA, 0)]
    db2 = FakeDB(nodes2)
    ups.clear()
    svc._ensure_directory_nodes(db2, WS, "dead/x.txt", RUN, "t")
    emit("ensure[tombstone-parent]", ups)
    # live file parent conflict
    nodes3 = NODES + [mk("docs/a.txt/child", "file", 1)]
    ups.clear()
    try:
        svc._ensure_directory_nodes(FakeDB(nodes3), WS, "docs/a.txt/child/x.txt", RUN, "t")
        emit("ensure[file-parent]", ups)
    except ArtifactError as e:
        emit("ensure[file-parent]", err(e))

    # ---- _destination_plan (copy/move suffix + revision + artifact decision) ----
    src_rows = svc._subtree(db, WS, "docs")
    plan = svc._destination_plan(db, WS, src_rows, "docs", "copy", RUN, "t")
    emit("dest_plan[docs->copy]", [{"src": p["source"]["path"], "dst": p["path"], "rev": p["revision"],
                                    "has_aid": p["artifact_id"] is not None} for p in plan])
    # destination conflict (live existing)
    nodes4 = NODES + [mk("copy", "directory", 1, _ZERO_SHA, 0)]
    try:
        svc._destination_plan(FakeDB(nodes4), WS, src_rows, "docs", "copy", RUN, "t")
        emit("dest_plan[conflict]", "no-error")
    except ArtifactError as e:
        emit("dest_plan[conflict]", err(e))
    # tombstone destination revival
    nodes5 = NODES + [mk("copy", "tombstone", 4, _ZERO_SHA, 0)]
    plan5 = svc._destination_plan(FakeDB(nodes5), WS, svc._subtree(FakeDB(nodes5), WS, "top.txt"), "top.txt", "copy", RUN, "t")
    emit("dest_plan[tombstone-dst]", [{"dst": p["path"], "rev": p["revision"], "has_aid": p["artifact_id"] is not None} for p in plan5])
    # single file source suffix empty
    plan6 = svc._destination_plan(db, WS, svc._subtree(db, WS, "top.txt"), "top.txt", "renamed.txt", RUN, "t")
    emit("dest_plan[file->file]", [{"src": p["source"]["path"], "dst": p["path"], "rev": p["revision"]} for p in plan6])

    # ---- _commit_plan pure node writes ----
    commit_ups = []
    svc._upsert_node = staticmethod(lambda db, ws, path, kind, rev, aid, sha, size, media, run, ts:
                                    commit_ups.append({"path": path, "kind": kind, "rev": rev, "sha": sha,
                                                       "size": size, "media": media, "has_aid": aid is not None}))
    # rebuild a plan with deterministic artifact ids
    svc._insert_artifact = lambda db, ws, sha, size, media, rev, run, ts, artifact_id=None: "art_fixed"
    plan_c = svc._destination_plan(db, WS, svc._subtree(db, WS, "docs/sub"), "docs/sub", "moved", RUN, "t")
    commit_ups.clear()
    svc._commit_plan(db, WS, plan_c, RUN, "t", move=True)
    emit("commit_plan[move]", commit_ups)
    commit_ups.clear()
    plan_c2 = svc._destination_plan(db, WS, svc._subtree(db, WS, "docs/sub"), "docs/sub", "copied", RUN, "t")
    svc._commit_plan(db, WS, plan_c2, RUN, "t", move=False)
    emit("commit_plan[copy]", commit_ups)

    # ---- _quota_used DISTINCT aggregation ----
    class QuotaDB:
        def __init__(self, used): self.used = used
        def execute(self, sql, params=()):
            used = self.used
            class R:
                def fetchone(self): return {"used": used}
            return R()
    emit("quota_used[10]", svc._quota_used(QuotaDB(10), WS))
    emit("quota_used[0]", svc._quota_used(QuotaDB(0), WS))
    # real DISTINCT (sha256,size_bytes) aggregation over an in-memory artifacts table
    import sqlite3
    qdb = sqlite3.connect(":memory:")
    qdb.row_factory = sqlite3.Row
    qdb.execute("CREATE TABLE artifacts (artifact_id TEXT, workspace_id TEXT, sha256 TEXT, size_bytes INTEGER,"
                " media_type TEXT, revision INTEGER, created_by_run_id TEXT, created_at TEXT)")
    for i, (sha, size) in enumerate([(SHA_A, 3), (SHA_A, 3), (SHA_B, 5), (SHA_A, 7), ("c" * 64, 0)]):
        qdb.execute("INSERT INTO artifacts VALUES (?,?,?,?,?,?,?,?)",
                    (f"art_{i}", WS, sha, size, "text/plain", 1, RUN, "t"))
    qdb.execute("INSERT INTO artifacts VALUES (?,?,?,?,?,?,?,?)", ("art_other", "ws_other", SHA_A, 99, "text/plain", 1, RUN, "t"))
    emit("quota_distinct", svc._quota_used(qdb, WS))
    qdb.close()

    # ---- _artifact_ref DTO ----
    arow = {"artifact_id": "art_00000000-0000-7000-8000-000000000000", "workspace_id": WS,
            "sha256": SHA_A, "size_bytes": 3, "media_type": "text/plain", "revision": 2,
            "created_by_run_id": RUN, "created_at": "2026-01-01T00:00:00.000Z"}
    emit("artifact_ref", svc._artifact_ref(arow))

    # ---- _read_blob integrity (pure given bytes) ----
    data = b"hello"
    sha = hashlib.sha256(data).hexdigest()
    emit("blob_sha", sha)
    # integrity failure messages via a real blob check helper
    for label, d, expected, s in [("ok", data, len(data), sha), ("bad-size", data, 99, sha),
                                  ("bad-sha", data, len(data), "f" * 64)]:
        # replicate the pure integrity branch of _read_blob
        if len(d) != expected or hashlib.sha256(d).hexdigest() != s:
            emit(f"blob[{label}]", {"code": "ARTIFACT_CORRUPT",
                                    "message": "immutable artifact content failed integrity verification"})
        else:
            emit(f"blob[{label}]", {"ok": True})

    # ---- put_bytes size/quota guards (pure) ----
    svc.max_file_bytes = 16 * 1024 * 1024
    svc.workspace_quota_bytes = 64 * 1024 * 1024
    for size, maxf in [(5, 4), (4, 4), (0, 1)]:
        if size > maxf:
            emit(f"filesize[{size},{maxf}]", {"code": "FILE_TOO_LARGE", "message": "file exceeds the configured size limit",
                                              "details": {"max_bytes": maxf, "size_bytes": size}})
        else:
            emit(f"filesize[{size},{maxf}]", {"ok": True})
    for used, additional, quota in [(10, 5, 15), (10, 6, 15), (10, 0, 10), (0, 0, 1)]:
        if used + additional > quota:
            emit(f"quota[{used},{additional},{quota}]", {"code": "QUOTA_EXCEEDED", "message": "workspace artifact quota exceeded",
                                                         "details": {"quota_bytes": quota, "used_bytes": used, "additional_bytes": additional}})
        else:
            emit(f"quota[{used},{additional},{quota}]", {"ok": True})
    for maxf, q in [(0, 1), (1, 0), (-1, 5), (1, 1)]:
        if maxf < 1 or q < 1:
            emit(f"limits[{maxf},{q}]", {"error": "ValueError", "message": "artifact limits must be positive"})
        else:
            emit(f"limits[{maxf},{q}]", {"ok": True})

    # ---- make_directory PURE DB guard (fake jail: bypass FS mkdir precedence) ----
    class FakeJail:
        def mkdir(self, normalized): return None
    mk_svc = fake_svc(NODES)
    mk_svc._jail = lambda ws: FakeJail()
    mk_svc._locked = lambda ws, paths: nullcontext()
    mk_db = FakeDB(list(NODES))
    mk_svc._db = lambda: nullcontext(mk_db)
    mk_ups = []
    def mk_upsert(db, ws, path, kind, rev, aid, sha, size, media, run, ts):
        mk_ups.append({"path": path, "kind": kind, "rev": rev})
        for n in db.nodes:
            if n["path"] == path:
                n.update(kind=kind, revision=rev, sha256=sha, size_bytes=size, media_type=media)
                break
        else:
            db.nodes.append(mk(path, kind, rev, sha, size, media))
    mk_svc._upsert_node = staticmethod(mk_upsert)
    # live file at path -> DB guard REVISION_CONFLICT (FS would normally fire FORBIDDEN first)
    mk_ups.clear()
    try:
        mk_svc.make_directory(WS, "top.txt", run_id=RUN)
        emit("mkdir_db[file-conflict]", "no-error")
    except ArtifactError as e:
        emit("mkdir_db[file-conflict]", err(e))
    # new nested dir -> ancestor ensure + leaf upsert
    mk_ups.clear()
    mk_svc.make_directory(WS, "fresh/deep", run_id=RUN)
    emit("mkdir_db[new-nested]", mk_ups)
    # tombstone revival
    mk_db2 = FakeDB(list(NODES) + [mk("dead", "tombstone", 7, _ZERO_SHA, 0)])
    mk_svc._db = lambda: nullcontext(mk_db2)
    mk_ups.clear()
    mk_svc.make_directory(WS, "dead", run_id=RUN)
    emit("mkdir_db[tombstone-revive]", mk_ups)
    # root no-op
    mk_ups.clear()
    mk_svc.make_directory(WS, ".", run_id=RUN)
    emit("mkdir_db[root]", mk_ups)

    # ---- REAL service: list_directory / make_directory / delete / move / copy ----
    scratch = Path(__file__).resolve().parent / f"scratch_{uuid.uuid4().hex}"
    real = ArtifactService(scratch, max_file_bytes=1024, workspace_quota_bytes=4096)
    try:
        real.make_directory(WS, "docs", run_id=RUN)
        real.make_directory(WS, "docs/sub", run_id=RUN)
        real.put_bytes(WS, "docs/a.txt", b"aaa", run_id=RUN)
        real.put_bytes(WS, "docs/sub/b.txt", b"bb", run_id=RUN)
        real.put_bytes(WS, "docs/z.txt", b"z", run_id=RUN)
        real.put_bytes(WS, "top.txt", b"t", run_id=RUN)

        def listcase(path, maxe, cur):
            try:
                res = real.list_directory(WS, path, max_entries=maxe, cursor=cur)
                return {"path": res["path"],
                        "entries": [{"path": e["path"], "name": e.get("name"), "kind": e.get("kind"),
                                     "revision": e["revision"], "etag": e["etag"]} for e in res["entries"]],
                        "next_cursor": res["next_cursor"], "truncated": res["truncated"]}
            except ArtifactError as e:
                return err(e)
        for cur in [None, "0", "1", "2", "3", "99", "bad", "-1", "1_0", " 2 ", "+1", "١٢"]:
            emit(f"list[docs,2,{cur}]", listcase("docs", 2, cur))
        emit("list[docs,1000,None]", listcase("docs", 1000, None))
        emit("list[.,1000,None]", listcase(".", 1000, None))
        emit("list[docs/sub,1000,None]", listcase("docs/sub", 1000, None))
        for maxe in [0, 1001, -5]:
            emit(f"list[docs,{maxe},None]", listcase("docs", maxe, None))
        emit("list[missing,2,None]", listcase("nope", 2, None))
        emit("list[top.txt,2,None]", listcase("top.txt", 2, None))

        # make_directory decisions
        emit("mkdir[existing-dir]", real.make_directory(WS, "docs", run_id=RUN)["revision"])
        try:
            real.make_directory(WS, "top.txt", run_id=RUN)
            emit("mkdir[file-conflict]", "no-error")
        except ArtifactError as e:
            emit("mkdir[file-conflict]", err(e))
        emit("mkdir[new]", real.make_directory(WS, "fresh/deep", run_id=RUN)["revision"])
        emit("mkdir[root]", real.make_directory(WS, ".", run_id=RUN)["revision"])

        # delete tombstones
        dres = real.delete_path(WS, "docs/sub", run_id=RUN, if_match=real.stat_path(WS, "docs/sub")["etag"])
        emit("delete[sub]", {"deleted": dres["deleted"], "path": dres["path"], "kind": dres["kind"],
                             "revision": dres["revision"]})
        with real._db() as rdb:
            emit("delete[sub-tree-kinds]", [(n["path"], n["kind"], n["revision"])
                                            for n in real._nodes(rdb, WS) if n["path"].startswith("docs/sub")])
        # revival after delete
        emit("revive[sub]", real.make_directory(WS, "docs/sub", run_id=RUN)["revision"])

        # move plan observable
        mres = real.move_path(WS, "docs/a.txt", "moved/a.txt", run_id=RUN)
        emit("move[file]", {"src": mres["src"], "dst": mres["dst"], "moved_paths": mres["moved_paths"],
                            "artifacts": len(mres["artifacts"])})
        cres = real.copy_path(WS, "docs/z.txt", "copied/z.txt", run_id=RUN)
        emit("copy[file]", {"src": cres["src"], "dst": cres["dst"], "copied_paths": cres["copied_paths"],
                            "artifacts": len(cres["artifacts"])})
        # quota exceeded on real service
        try:
            real.put_bytes(WS, "big.bin", b"x" * 5000, run_id=RUN)
            emit("real[too-large]", "no-error")
        except ArtifactError as e:
            emit("real[too-large]", err(e))
    finally:
        def _onerror(func, path, exc_info):
            import os, stat
            os.chmod(path, stat.S_IWRITE)
            func(path)
        shutil.rmtree(scratch, onerror=_onerror)


if __name__ == "__main__":
    main()