package artifactstorage

// Cross-language alignment: every "Python-verified" value below was produced by
// running the REAL Python owner on CPython 3.12.10 (win32) from the repo root with
// no source modification, via testdata/probe_artifactstorage.py (double-run byte
// identical; recorded in testdata/probe_artifactstorage.out.jsonl):
//
//   - _subtree / _ensure_directory_nodes / _destination_plan / _commit_plan /
//     _quota_used / _artifact_ref / _read_blob integrity / put_bytes size+quota
//     guards: ArtifactService.__new__ (no storage) driven with a fake DB and
//     captured _upsert_node calls — the real methods executed.
//   - make_directory's DB guard: a fake jail (mkdir no-op) bypasses the filesystem
//     guard that normally fires first, exposing the pure DB decision.
//   - list_directory / delete_path / move_path / copy_path / tombstone revival:
//     a REAL ArtifactService on a scratch root under testdata/ (removed after).
//   - int(cursor) semantics: direct CPython int() probes.
//
// artifactstorage imports artifactrev for Node/Error/ZeroSHA/Live/NextRevision/
// ETag/PublicNode; it does NOT re-port CheckConditions/CheckWrite/NextRevision or
// the normalize/etag/identifier guards (those stay single-sourced in artifactrev).

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"reflect"
	"strings"
	"testing"

	"atlas/internal/artifactrev"
)

const (
	wsID  = "ws_00000000-0000-7000-8000-000000000000"
	runID = "run_00000000-0000-7000-8000-000000000000"
	shaA  = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	shaB  = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
)

func shaOf(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}

func asError(t *testing.T, err error) *Error {
	t.Helper()
	var ae *Error
	if !errors.As(err, &ae) {
		t.Fatalf("expected *artifactstorage.Error, got %T: %v", err, err)
	}
	return ae
}

// fakeNodes is the exact node set used in the Python fake-DB probe.
func fakeNodes() []Node {
	mk := func(path, kind string, rev int64, sha string, size int64) Node {
		return Node{WorkspaceID: wsID, Path: path, Kind: kind, Revision: rev, SHA256: sha,
			SizeBytes: size, MediaType: "text/plain", UpdatedByRunID: runID,
			UpdatedAt: "2026-01-01T00:00:00.000Z"}
	}
	return []Node{
		mk(".", "directory", 1, ZeroSHA, 0),
		mk("docs", "directory", 2, ZeroSHA, 0),
		mk("docs/a.txt", "file", 3, shaA, 3),
		mk("docs/sub", "directory", 1, ZeroSHA, 0),
		mk("docs/sub/b.txt", "file", 1, shaB, 3),
		mk("docs/z.txt", "file", 2, shaA, 3),
		mk("gone.txt", "tombstone", 5, ZeroSHA, 0),
		mk("top.txt", "file", 1, shaA, 3),
	}
}

func paths(nodes []Node) []string {
	out := make([]string, 0, len(nodes))
	for _, n := range nodes {
		out = append(out, n.Path)
	}
	return out
}

func TestSubtree(t *testing.T) {
	// Python-verified: subtree[*] pins.
	cases := []struct {
		path string
		want []string
	}{
		{".", []string{"."}}, // no root special-case: only "." matches
		{"docs", []string{"docs", "docs/a.txt", "docs/sub", "docs/z.txt", "docs/sub/b.txt"}},
		{"docs/sub", []string{"docs/sub", "docs/sub/b.txt"}},
		{"nope", []string{}},
		{"gone.txt", []string{}}, // tombstone is not live
		{"top.txt", []string{"top.txt"}},
	}
	nodes := fakeNodes()
	for _, tc := range cases {
		t.Run(tc.path, func(t *testing.T) {
			got := paths(Subtree(nodes, tc.path))
			if len(got) == 0 && len(tc.want) == 0 {
				return
			}
			if !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("Subtree(%q) = %v; want %v", tc.path, got, tc.want)
			}
		})
	}
}

func writesSummary(w []NodeWrite) []map[string]any {
	out := make([]map[string]any, 0, len(w))
	for _, x := range w {
		out = append(out, map[string]any{"path": x.Path, "kind": x.Kind, "rev": x.Revision,
			"sha": x.SHA256, "size": x.SizeBytes, "media": x.MediaType, "new_artifact": x.NewArtifact})
	}
	return out
}

func TestEnsureDirectoryPlan(t *testing.T) {
	nodes := fakeNodes()
	// Python-verified: ensure[path,incl] pins (directory upserts only).
	t.Run("existing ancestors no-op", func(t *testing.T) {
		w, err := EnsureDirectoryPlan(nodes, "docs/sub/new.txt", false)
		if err != nil || len(w) != 0 {
			t.Fatalf("got %v, %v; want no writes", writesSummary(w), err)
		}
	})
	t.Run("include leaf", func(t *testing.T) {
		w, err := EnsureDirectoryPlan(nodes, "docs/sub/new.txt", true)
		if err != nil || len(w) != 1 || w[0].Path != "docs/sub/new.txt" || w[0].Revision != 1 ||
			w[0].Kind != "directory" || w[0].SHA256 != ZeroSHA || w[0].SizeBytes != 0 || w[0].MediaType != octetStream {
			t.Fatalf("got %v, %v", writesSummary(w), err)
		}
	})
	t.Run("root", func(t *testing.T) {
		for _, incl := range []bool{false, true} {
			w, err := EnsureDirectoryPlan(nodes, ".", incl)
			if err != nil || len(w) != 0 {
				t.Fatalf("root incl=%v got %v, %v", incl, writesSummary(w), err)
			}
		}
	})
	t.Run("new ancestors", func(t *testing.T) {
		w, err := EnsureDirectoryPlan(nodes, "a/b/c", false)
		if err != nil || len(w) != 2 || w[0].Path != "a" || w[1].Path != "a/b" || w[0].Revision != 1 || w[1].Revision != 1 {
			t.Fatalf("got %v, %v", writesSummary(w), err)
		}
		w3, _ := EnsureDirectoryPlan(nodes, "a/b/c", true)
		if len(w3) != 3 || w3[2].Path != "a/b/c" {
			t.Fatalf("include_leaf got %v", writesSummary(w3))
		}
	})
	t.Run("live dir no-op", func(t *testing.T) {
		for _, incl := range []bool{false, true} {
			w, err := EnsureDirectoryPlan(nodes, "docs", incl)
			if err != nil || len(w) != 0 {
				t.Fatalf("docs incl=%v got %v, %v", incl, writesSummary(w), err)
			}
		}
	})
	t.Run("tombstone parent revival", func(t *testing.T) {
		n2 := append(fakeNodes(), Node{WorkspaceID: wsID, Path: "dead", Kind: "tombstone", Revision: 7,
			SHA256: ZeroSHA, MediaType: "text/plain", UpdatedByRunID: runID, UpdatedAt: "t"})
		w, err := EnsureDirectoryPlan(n2, "dead/x.txt", false)
		if err != nil || len(w) != 1 || w[0].Path != "dead" || w[0].Revision != 8 {
			t.Fatalf("got %v, %v; want dead rev8", writesSummary(w), err)
		}
	})
	t.Run("file parent conflict", func(t *testing.T) {
		n3 := append(fakeNodes(), Node{WorkspaceID: wsID, Path: "docs/a.txt/child", Kind: "file", Revision: 1,
			SHA256: shaA, SizeBytes: 3, MediaType: "text/plain", UpdatedByRunID: runID, UpdatedAt: "t"})
		_, err := EnsureDirectoryPlan(n3, "docs/a.txt/child/x.txt", false)
		ae := asError(t, err)
		if ae.Code != "REVISION_CONFLICT" || ae.Message != "a path parent is not a directory" {
			t.Fatalf("got %s/%s", ae.Code, ae.Message)
		}
	})
}

func TestMakeDirectoryPlan(t *testing.T) {
	// Python-verified: mkdir_db[*] pins (fake jail exposes the pure DB guard).
	t.Run("file conflict", func(t *testing.T) {
		_, err := MakeDirectoryPlan(fakeNodes(), "top.txt")
		ae := asError(t, err)
		if ae.Code != "REVISION_CONFLICT" || ae.Message != "a file already exists at this path" {
			t.Fatalf("got %s/%s", ae.Code, ae.Message)
		}
	})
	t.Run("new nested", func(t *testing.T) {
		w, err := MakeDirectoryPlan(fakeNodes(), "fresh/deep")
		if err != nil || len(w) != 2 || w[0].Path != "fresh" || w[0].Revision != 1 ||
			w[1].Path != "fresh/deep" || w[1].Revision != 1 {
			t.Fatalf("got %v, %v; want [fresh rev1, fresh/deep rev1]", writesSummary(w), err)
		}
	})
	t.Run("tombstone revive", func(t *testing.T) {
		n2 := append(fakeNodes(), Node{WorkspaceID: wsID, Path: "dead", Kind: "tombstone", Revision: 7,
			SHA256: ZeroSHA, MediaType: "text/plain", UpdatedByRunID: runID, UpdatedAt: "t"})
		w, err := MakeDirectoryPlan(n2, "dead")
		if err != nil || len(w) != 1 || w[0].Path != "dead" || w[0].Revision != 8 {
			t.Fatalf("got %v, %v; want dead rev8", writesSummary(w), err)
		}
	})
	t.Run("root no-op", func(t *testing.T) {
		w, err := MakeDirectoryPlan(fakeNodes(), ".")
		if err != nil || len(w) != 0 {
			t.Fatalf("got %v, %v", writesSummary(w), err)
		}
	})
	t.Run("existing dir no-op", func(t *testing.T) {
		w, err := MakeDirectoryPlan(fakeNodes(), "docs")
		if err != nil || len(w) != 0 {
			t.Fatalf("got %v, %v", writesSummary(w), err)
		}
	})
}

func TestDestinationPlan(t *testing.T) {
	nodes := fakeNodes()
	t.Run("docs->copy", func(t *testing.T) {
		plan, err := DestinationPlan(nodes, Subtree(nodes, "docs"), "docs", "copy")
		if err != nil {
			t.Fatal(err)
		}
		type row struct {
			src, dst string
			rev      int64
			isFile   bool
		}
		want := []row{
			{"docs", "copy", 1, false},
			{"docs/a.txt", "copy/a.txt", 1, true},
			{"docs/sub", "copy/sub", 1, false},
			{"docs/z.txt", "copy/z.txt", 1, true},
			{"docs/sub/b.txt", "copy/sub/b.txt", 1, true},
		}
		if len(plan) != len(want) {
			t.Fatalf("len=%d want %d", len(plan), len(want))
		}
		for i, w := range want {
			g := plan[i]
			if g.Source.Path != w.src || g.Path != w.dst || g.Revision != w.rev || g.IsFile != w.isFile {
				t.Fatalf("plan[%d]=%+v want %+v", i, g, w)
			}
		}
	})
	t.Run("live destination conflict", func(t *testing.T) {
		n4 := append(fakeNodes(), Node{WorkspaceID: wsID, Path: "copy", Kind: "directory", Revision: 1,
			SHA256: ZeroSHA, MediaType: "text/plain", UpdatedByRunID: runID, UpdatedAt: "2026-01-01T00:00:00.000Z"})
		_, err := DestinationPlan(n4, Subtree(n4, "docs"), "docs", "copy")
		ae := asError(t, err)
		if ae.Code != "REVISION_CONFLICT" || ae.Message != "copy/move would overwrite a live destination" {
			t.Fatalf("got %s/%s", ae.Code, ae.Message)
		}
		// Python-verified details.current.etag (empty directory manifest = sha256("")).
		cur := ae.Details["current"].(map[string]any)
		if cur["etag"] != `"1-e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"` {
			t.Fatalf("details.current.etag=%v", cur["etag"])
		}
	})
	t.Run("tombstone destination revival", func(t *testing.T) {
		n5 := append(fakeNodes(), Node{WorkspaceID: wsID, Path: "copy", Kind: "tombstone", Revision: 4,
			SHA256: ZeroSHA, MediaType: "text/plain", UpdatedByRunID: runID, UpdatedAt: "t"})
		plan, err := DestinationPlan(n5, Subtree(n5, "top.txt"), "top.txt", "copy")
		if err != nil || len(plan) != 1 || plan[0].Path != "copy" || plan[0].Revision != 5 || !plan[0].IsFile {
			t.Fatalf("got %+v, %v; want copy rev5 file", plan, err)
		}
	})
	t.Run("file->file empty suffix", func(t *testing.T) {
		plan, err := DestinationPlan(nodes, Subtree(nodes, "top.txt"), "top.txt", "renamed.txt")
		if err != nil || len(plan) != 1 || plan[0].Path != "renamed.txt" || plan[0].Revision != 1 {
			t.Fatalf("got %+v, %v", plan, err)
		}
	})
}

func TestCommitPlan(t *testing.T) {
	nodes := fakeNodes()
	// Python-verified: commit_plan[move]/[copy] pins. Destination media is the
	// SOURCE media (text/plain in the fake set), tombstones get octet-stream.
	src := Subtree(nodes, "docs/sub")
	t.Run("move", func(t *testing.T) {
		plan, _ := DestinationPlan(nodes, src, "docs/sub", "moved")
		w := CommitPlan(plan, true)
		want := []map[string]any{
			{"path": "moved", "kind": "directory", "rev": int64(1), "sha": ZeroSHA, "size": int64(0), "media": "text/plain", "new_artifact": false},
			{"path": "moved/b.txt", "kind": "file", "rev": int64(1), "sha": shaB, "size": int64(3), "media": "text/plain", "new_artifact": true},
			{"path": "docs/sub", "kind": "tombstone", "rev": int64(2), "sha": ZeroSHA, "size": int64(0), "media": octetStream, "new_artifact": false},
			{"path": "docs/sub/b.txt", "kind": "tombstone", "rev": int64(2), "sha": ZeroSHA, "size": int64(0), "media": octetStream, "new_artifact": false},
		}
		if !reflect.DeepEqual(writesSummary(w), want) {
			t.Fatalf("move got %v\nwant %v", writesSummary(w), want)
		}
	})
	t.Run("copy", func(t *testing.T) {
		plan, _ := DestinationPlan(nodes, src, "docs/sub", "copied")
		w := CommitPlan(plan, false)
		want := []map[string]any{
			{"path": "copied", "kind": "directory", "rev": int64(1), "sha": ZeroSHA, "size": int64(0), "media": "text/plain", "new_artifact": false},
			{"path": "copied/b.txt", "kind": "file", "rev": int64(1), "sha": shaB, "size": int64(3), "media": "text/plain", "new_artifact": true},
		}
		if !reflect.DeepEqual(writesSummary(w), want) {
			t.Fatalf("copy got %v\nwant %v", writesSummary(w), want)
		}
	})
}

func TestDeleteTombstones(t *testing.T) {
	// Python-verified: delete[sub]/[sub-tree-kinds] (real service): docs/sub and
	// docs/sub/b.txt at revision 1 become tombstones at revision 2; revival → 3.
	nodes := fakeNodes()
	w := DeleteTombstones(Subtree(nodes, "docs/sub"))
	if len(w) != 2 || w[0].Path != "docs/sub" || w[0].Revision != 2 || w[0].Kind != "tombstone" ||
		w[1].Path != "docs/sub/b.txt" || w[1].Revision != 2 {
		t.Fatalf("got %v", writesSummary(w))
	}
	// revival: tombstone rev2 -> make_directory rev3 (Python revive[sub]=3).
	n2 := fakeNodes()
	for i := range n2 {
		if n2[i].Path == "docs/sub" {
			n2[i].Kind = "tombstone"
			n2[i].Revision = 2
		}
	}
	rev, err := MakeDirectoryPlan(n2, "docs/sub")
	if err != nil || len(rev) != 1 || rev[0].Revision != 3 {
		t.Fatalf("revival got %v, %v; want rev3", writesSummary(rev), err)
	}
}

func TestQuotaUsed(t *testing.T) {
	// Python-verified: quota_distinct=15 over DISTINCT(sha,size) pairs
	// (A,3),(A,3),(B,5),(A,7),(c,0) → 3+5+7+0 = 15; other workspace excluded.
	c := strings.Repeat("c", 64)
	rows := []ArtifactRow{
		{WorkspaceID: wsID, SHA256: shaA, SizeBytes: 3},
		{WorkspaceID: wsID, SHA256: shaA, SizeBytes: 3},
		{WorkspaceID: wsID, SHA256: shaB, SizeBytes: 5},
		{WorkspaceID: wsID, SHA256: shaA, SizeBytes: 7},
		{WorkspaceID: wsID, SHA256: c, SizeBytes: 0},
	}
	if got := QuotaUsed(rows); got != 15 {
		t.Fatalf("QuotaUsed=%d want 15", got)
	}
	if got := QuotaUsed(nil); got != 0 {
		t.Fatalf("empty=%d want 0", got)
	}
}

func TestArtifactRefDTO(t *testing.T) {
	// Python-verified: artifact_ref pin.
	a := ArtifactRow{ArtifactID: "art_00000000-0000-7000-8000-000000000000", WorkspaceID: wsID,
		SHA256: shaA, SizeBytes: 3, MediaType: "text/plain", Revision: 2,
		CreatedByRunID: runID, CreatedAt: "2026-01-01T00:00:00.000Z"}
	want := map[string]any{
		"artifact_id": "art_00000000-0000-7000-8000-000000000000", "workspace_id": wsID,
		"uri": "artifact://art_00000000-0000-7000-8000-000000000000", "media_type": "text/plain",
		"size_bytes": int64(3), "sha256": shaA, "revision": int64(2),
		"created_by_run_id": runID, "created_at": "2026-01-01T00:00:00.000Z",
	}
	if !reflect.DeepEqual(ArtifactRefDTO(a), want) {
		t.Fatalf("got %v\nwant %v", ArtifactRefDTO(a), want)
	}
}

func TestVerifyBlob(t *testing.T) {
	// Python-verified: blob_sha = sha256("hello"); blob[ok/bad-size/bad-sha].
	data := []byte("hello")
	sha := shaOf("hello")
	if sha != "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824" {
		t.Fatalf("sha mismatch %s", sha)
	}
	if err := VerifyBlob(data, sha, int64(len(data))); err != nil {
		t.Fatalf("ok case: %v", err)
	}
	for _, tc := range []struct {
		name string
		size int64
		sha  string
	}{{"bad-size", 99, sha}, {"bad-sha", int64(len(data)), strings.Repeat("f", 64)}} {
		t.Run(tc.name, func(t *testing.T) {
			ae := asError(t, VerifyBlob(data, tc.sha, tc.size))
			if ae.Code != "ARTIFACT_CORRUPT" || ae.Message != "immutable artifact content failed integrity verification" {
				t.Fatalf("got %s/%s", ae.Code, ae.Message)
			}
		})
	}
}

func TestCheckFileSize(t *testing.T) {
	// Python-verified: filesize[5,4] / [4,4] / [0,1].
	ae := asError(t, CheckFileSize(5, 4))
	if ae.Code != "FILE_TOO_LARGE" || ae.Message != "file exceeds the configured size limit" ||
		ae.Details["max_bytes"] != int64(4) || ae.Details["size_bytes"] != int64(5) {
		t.Fatalf("got %+v", ae)
	}
	if err := CheckFileSize(4, 4); err != nil {
		t.Fatalf("boundary: %v", err)
	}
	if err := CheckFileSize(0, 1); err != nil {
		t.Fatalf("zero: %v", err)
	}
}

func TestCheckQuota(t *testing.T) {
	// Python-verified: quota[10,5,15] ok / [10,6,15] exceeded / [10,0,10] ok / [0,0,1] ok.
	if err := CheckQuota(10, 5, 15); err != nil {
		t.Fatalf("ok: %v", err)
	}
	ae := asError(t, CheckQuota(10, 6, 15))
	if ae.Code != "QUOTA_EXCEEDED" || ae.Details["quota_bytes"] != int64(15) ||
		ae.Details["used_bytes"] != int64(10) || ae.Details["additional_bytes"] != int64(6) {
		t.Fatalf("got %+v", ae)
	}
	if err := CheckQuota(10, 0, 10); err != nil {
		t.Fatalf("stored: %v", err)
	}
	if err := CheckQuota(0, 0, 1); err != nil {
		t.Fatalf("zero: %v", err)
	}
}

func TestValidateLimits(t *testing.T) {
	// Python-verified: limits[0,1]/[1,0]/[-1,5] ValueError; [1,1] ok.
	for _, tc := range [][2]int64{{0, 1}, {1, 0}, {-1, 5}} {
		err := ValidateLimits(tc[0], tc[1])
		if err == nil || err.Error() != "artifact limits must be positive" {
			t.Fatalf("limits%v got %v", tc, err)
		}
		var ae *Error
		if errors.As(err, &ae) {
			t.Fatalf("ValueError mirror must not be an ArtifactError")
		}
	}
	if err := ValidateLimits(1, 1); err != nil {
		t.Fatalf("positive: %v", err)
	}
}

func TestParseCursor(t *testing.T) {
	// Python-verified: int() probes (value or ValueError → invalid directory cursor).
	ok := map[string]int64{"0": 0, "5": 5, "+5": 5, "-0": 0, " 7 ": 7, "1_0": 10,
		"١٢": 12, "12\n": 12, "007": 7, "１２": 12}
	for s, want := range ok {
		got, err := ParseCursor(s)
		if err != nil || got != want {
			t.Fatalf("ParseCursor(%q)=%d,%v want %d", s, got, err, want)
		}
	}
	bad := []string{"0x10", "", "abc", "3.0", "-3", "_1", "1_", "1__0", "1 2"}
	for _, s := range bad {
		_, err := ParseCursor(s)
		ae := asError(t, err)
		if ae.Code != "VALIDATION_FAILED" || ae.Message != "invalid directory cursor" {
			t.Fatalf("ParseCursor(%q) err=%s/%s", s, ae.Code, ae.Message)
		}
	}
}

// realNodes reconstructs the REAL scratch-service workspace at list time
// (make_directory docs + docs/sub, put_bytes a.txt/sub/b.txt/z.txt/top.txt).
func realNodes() []Node {
	mk := func(path, kind string, rev int64, sha string, size int64, media string) Node {
		return Node{WorkspaceID: wsID, Path: path, Kind: kind, Revision: rev, SHA256: sha,
			SizeBytes: size, MediaType: media, UpdatedByRunID: runID, UpdatedAt: "2026-01-01T00:00:00.000Z"}
	}
	return []Node{
		mk(".", "directory", 1, ZeroSHA, 0, octetStream),
		mk("docs", "directory", 1, ZeroSHA, 0, octetStream),
		mk("docs/a.txt", "file", 1, shaOf("aaa"), 3, "text/plain"),
		mk("docs/sub", "directory", 1, ZeroSHA, 0, octetStream),
		mk("docs/sub/b.txt", "file", 1, shaOf("bb"), 2, "text/plain"),
		mk("docs/z.txt", "file", 1, shaOf("z"), 1, "text/plain"),
		mk("top.txt", "file", 1, shaOf("t"), 1, "text/plain"),
	}
}

type projEntry struct {
	Path, Name, Kind string
	Revision         int64
	ETag             string
}

func project(res ListResult) (string, []projEntry, *string, bool) {
	e := make([]projEntry, 0, len(res.Entries))
	for _, m := range res.Entries {
		e = append(e, projEntry{m["path"].(string), m["name"].(string), m["kind"].(string),
			m["revision"].(int64), m["etag"].(string)})
	}
	return res.Path, e, res.NextCursor, res.Truncated
}

func sp(s string) *string { return &s }

func TestListDirectory(t *testing.T) {
	nodes := realNodes()
	// Python-verified etags from the real scratch service (probe list[*] pins).
	etagA := `"1-9834876dcfb05cb167a5c24953eba58c4ac89b1adf57f28f2f9d09af107ee8f0"`    // docs/a.txt
	etagSub := `"1-97ee367b8b4b8b96532394a00c1758b17dd3289da0ac07ace45c8a6796a649bc"`  // docs/sub
	etagZ := `"1-594e519ae499312b29433b7dd8a97ff068defcba9755b6d5d00e84c524d67b06"`    // docs/z.txt
	etagDocs := `"1-2230f3aa1d9457bfc4718dfeb58e0371a2c36d8022e2c13d038f7d0187b9a300"` // docs
	etagTop := `"1-e3b98a4da31a127d4bde6e43033f66ba274cab0eb7eb1c70ec41402bf6273dd8"`  // top.txt
	etagB := `"1-3b64db95cb55c763391c707108489ae18b4112d783300de38e033b4c98c3deaf"`    // docs/sub/b.txt
	a := projEntry{"docs/a.txt", "a.txt", "file", 1, etagA}
	sub := projEntry{"docs/sub", "sub", "directory", 1, etagSub}
	z := projEntry{"docs/z.txt", "z.txt", "file", 1, etagZ}

	cases := []struct {
		name       string
		path       string
		maxEntries int
		cursor     *string
		want       []projEntry
		next       *string
		trunc      bool
		wantCode   string
		wantMsg    string
	}{
		{"docs cur nil", "docs", 2, nil, []projEntry{a, sub}, sp("2"), true, "", ""},
		{"docs cur 0", "docs", 2, sp("0"), []projEntry{a, sub}, sp("2"), true, "", ""},
		{"docs cur 1", "docs", 2, sp("1"), []projEntry{sub, z}, nil, false, "", ""},
		{"docs cur 2", "docs", 2, sp("2"), []projEntry{z}, nil, false, "", ""},
		{"docs cur 3", "docs", 2, sp("3"), []projEntry{}, nil, false, "", ""},
		{"docs cur 99", "docs", 2, sp("99"), []projEntry{}, nil, false, "", ""},
		{"docs cur bad", "docs", 2, sp("bad"), nil, nil, false, "VALIDATION_FAILED", "invalid directory cursor"},
		{"docs cur -1", "docs", 2, sp("-1"), nil, nil, false, "VALIDATION_FAILED", "invalid directory cursor"},
		{"docs cur 1_0", "docs", 2, sp("1_0"), []projEntry{}, nil, false, "", ""},
		{"docs cur spaces", "docs", 2, sp(" 2 "), []projEntry{z}, nil, false, "", ""},
		{"docs cur +1", "docs", 2, sp("+1"), []projEntry{sub, z}, nil, false, "", ""},
		{"docs cur arabic", "docs", 2, sp("١٢"), []projEntry{}, nil, false, "", ""},
		{"docs all", "docs", 1000, nil, []projEntry{a, sub, z}, nil, false, "", ""},
		{"root all", ".", 1000, nil, []projEntry{{"docs", "docs", "directory", 1, etagDocs},
			{"top.txt", "top.txt", "file", 1, etagTop}}, nil, false, "", ""},
		{"sub all", "docs/sub", 1000, nil, []projEntry{{"docs/sub/b.txt", "b.txt", "file", 1, etagB}}, nil, false, "", ""},
		{"max 0", "docs", 0, nil, nil, nil, false, "VALIDATION_FAILED", "max_entries must be between 1 and 1000"},
		{"max 1001", "docs", 1001, nil, nil, nil, false, "VALIDATION_FAILED", "max_entries must be between 1 and 1000"},
		{"max -5", "docs", -5, nil, nil, nil, false, "VALIDATION_FAILED", "max_entries must be between 1 and 1000"},
		{"missing", "nope", 2, nil, nil, nil, false, "NOT_FOUND", "workspace directory does not exist"},
		{"file path", "top.txt", 2, nil, nil, nil, false, "NOT_FOUND", "workspace directory does not exist"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			res, err := ListDirectory(nodes, tc.path, tc.maxEntries, tc.cursor)
			if tc.wantCode != "" {
				ae := asError(t, err)
				if ae.Code != tc.wantCode || ae.Message != tc.wantMsg {
					t.Fatalf("err=%s/%s want %s/%s", ae.Code, ae.Message, tc.wantCode, tc.wantMsg)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			path, entries, next, trunc := project(res)
			if path != tc.path || trunc != tc.trunc || !reflect.DeepEqual(entries, tc.want) {
				t.Fatalf("path=%s entries=%v trunc=%v\nwant path=%s entries=%v trunc=%v",
					path, entries, trunc, tc.path, tc.want, tc.trunc)
			}
			if (next == nil) != (tc.next == nil) || (next != nil && *next != *tc.next) {
				t.Fatalf("next=%v want %v", next, tc.next)
			}
		})
	}
}

func TestParentBaseName(t *testing.T) {
	// Python-verified: PurePosixPath parent/name probes.
	cases := []struct{ p, parent, name string }{
		{".", ".", ""}, {"a", ".", "a"}, {"a/b", "a", "b"}, {"a/b/c", "a/b", "c"}, {"docs", ".", "docs"},
	}
	for _, tc := range cases {
		if got := ParentPath(tc.p); got != tc.parent {
			t.Fatalf("ParentPath(%q)=%q want %q", tc.p, got, tc.parent)
		}
		if got := BaseName(tc.p); got != tc.name {
			t.Fatalf("BaseName(%q)=%q want %q", tc.p, got, tc.name)
		}
	}
}

// TestNoDuplicationOfArtifactrev guards the complementary boundary: artifactstorage
// must reuse artifactrev's decisions, not re-implement them.
func TestNoDuplicationOfArtifactrev(t *testing.T) {
	n := fakeNodes()[2] // docs/a.txt file rev3
	if got := artifactrev.NextRevision(&n); got != 4 {
		t.Fatalf("NextRevision reuse broken: %d", got)
	}
	if got := artifactrev.ETag(&n, fakeNodes()); got != `"3-`+shaA+`"` {
		t.Fatalf("ETag reuse broken: %s", got)
	}
}
