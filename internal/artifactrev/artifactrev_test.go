package artifactrev

// Cross-language alignment: every "Python-verified" value below was produced
// by running the REAL Python owner on CPython 3.12.10 (windows) from the repo
// root, with no source modification:
//
//   - normalize_path / drive semantics:
//     python -c "from services.artifacts.paths import normalize_path; ..."
//     plus PureWindowsPath(v).drive probes ("a:b"->"a:", "ab:c"->"", "é:x"->"é:").
//   - _etag / _check_conditions / _public_node / _media_type:
//     ArtifactService.__new__(ArtifactService) (skips __init__: no storage)
//     driven with a fake DB returning dict rows — the real methods executed.
//   - put_bytes conditional-write decisions, revisions and tombstone revival:
//     a real ArtifactService on a scratch root under internal/artifactrev/
//     (removed after the probe): put_bytes/delete_path/stat_path executed.
//   - move/copy/delete root+nested guards: real methods on the __new__ instance
//     (guards fire before any storage access; passing guards reached _jail).
//
// Known limits: filesystem-level checks (symlink jail, target.is_dir, blob
// integrity, quota) are effectful and stay in Python; mimetypes.guess_type is
// environment-dependent, so MediaType takes the caller's guess.

import (
	"errors"
	"reflect"
	"strings"
	"testing"
)

const (
	wsID  = "ws_00000000-0000-7000-8000-000000000000"
	runID = "run_00000000-0000-7000-8000-000000000000"
)

func strp(s string) *string { return &s }

func asError(t *testing.T, err error) *Error {
	t.Helper()
	var ae *Error
	if !errors.As(err, &ae) {
		t.Fatalf("expected *artifactrev.Error, got %T: %v", err, err)
	}
	return ae
}

// fakeNodes is the exact node set used in the Python fake-DB probe.
func fakeNodes() []Node {
	mk := func(path, kind string, rev int64, sha string) Node {
		return Node{WorkspaceID: wsID, Path: path, Kind: kind, Revision: rev, SHA256: sha,
			SizeBytes: 3, MediaType: "text/plain", UpdatedByRunID: runID,
			UpdatedAt: "2026-01-01T00:00:00.000Z"}
	}
	return []Node{
		mk(".", "directory", 1, ZeroSHA),
		mk("docs", "directory", 2, ZeroSHA),
		mk("docs/a.txt", "file", 3, strings.Repeat("a", 64)),
		mk("docs/b.txt", "file", 1, strings.Repeat("b", 64)),
		mk("gone.txt", "tombstone", 5, ZeroSHA),
	}
}

func TestNormalizePath(t *testing.T) {
	cases := []struct {
		name      string
		input     string
		allowRoot bool
		want      string // expected normalized path when wantCode == ""
		wantCode  string
		wantMsg   string
	}{
		// Python-verified: normalize_path probes (code, message) tuples.
		{"empty", "", false, "", "VALIDATION_FAILED", "path must be a non-empty UTF-8 string without NUL"},
		{"nul", "a\x00b", false, "", "VALIDATION_FAILED", "path must be a non-empty UTF-8 string without NUL"},
		{"backslash", `\abs`, false, "", "FORBIDDEN", "absolute paths and backslash paths are not allowed"},
		{"drive C", "C:foo", false, "", "FORBIDDEN", "absolute paths and backslash paths are not allowed"},
		{"drive a", "a:b", false, "", "FORBIDDEN", "absolute paths and backslash paths are not allowed"},
		{"drive digit", "1:x", false, "", "FORBIDDEN", "absolute paths and backslash paths are not allowed"},
		{"drive bare", "a:", false, "", "FORBIDDEN", "absolute paths and backslash paths are not allowed"},
		{"drive multibyte", "é:x", false, "", "FORBIDDEN", "absolute paths and backslash paths are not allowed"},
		{"absolute", "/abs", false, "", "FORBIDDEN", "absolute paths and backslash paths are not allowed"},
		{"leading slash", "/a", false, "", "FORBIDDEN", "absolute paths and backslash paths are not allowed"},
		{"double slash", "a//b", false, "", "VALIDATION_FAILED", "path contains invalid separators or control characters"},
		{"tab", "a\tb", false, "", "VALIDATION_FAILED", "path contains invalid separators or control characters"},
		{"unit separator", "a\x1fb", false, "", "VALIDATION_FAILED", "path contains invalid separators or control characters"},
		{"traversal", "a/../b", false, "", "FORBIDDEN", "parent traversal is not allowed"},
		{"bare traversal", "..", false, "", "FORBIDDEN", "parent traversal is not allowed"},
		{"root denied", ".", false, "", "VALIDATION_FAILED", "a file path is required"},
		{"too long ascii", strings.Repeat("a", 1025), false, "", "VALIDATION_FAILED", "normalized path exceeds 1024 UTF-8 bytes"},
		{"too long utf8", strings.Repeat("中", 400), false, "", "VALIDATION_FAILED", "normalized path exceeds 1024 UTF-8 bytes"},
		{"too long utf8 boundary", strings.Repeat("中", 342), false, "", "VALIDATION_FAILED", "normalized path exceeds 1024 UTF-8 bytes"},
		{"dot parts", "a/./b", false, "a/b", "", ""},
		{"leading dot", "./a", false, "a", "", ""},
		{"trailing slash", "a/", false, "a", "", ""},
		{"trailing slash deep", "a/b/", false, "a/b", "", ""},
		{"del allowed", "a\x7fb", false, "a\x7fb", "", ""},
		{"colon not second", "x/y:z", false, "x/y:z", "", ""},
		{"two letter drive", "ab:c", false, "ab:c", "", ""},
		{"colon first", ":x", false, ":x", "", ""},
		{"max ascii", strings.Repeat("a", 1024), false, strings.Repeat("a", 1024), "", ""},
		{"max utf8 boundary", strings.Repeat("中", 341), false, strings.Repeat("中", 341), "", ""},
		{"root allowed", ".", true, ".", "", ""},
		{"dot slash root", "./", true, ".", "", ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := NormalizePath(tc.input, tc.allowRoot)
			if tc.wantCode == "" {
				if err != nil || got != tc.want {
					t.Fatalf("NormalizePath(%q) = %q, %v; want %q, nil", tc.input, got, err, tc.want)
				}
				return
			}
			ae := asError(t, err)
			if ae.Code != tc.wantCode || ae.Message != tc.wantMsg {
				t.Fatalf("NormalizePath(%q) error = %s/%s; want %s/%s", tc.input, ae.Code, ae.Message, tc.wantCode, tc.wantMsg)
			}
		})
	}
}

func TestDescendants(t *testing.T) {
	got := Descendants("a/./b/")
	want := []string{"a", "b"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("Descendants = %v; want %v", got, want)
	}
	if len(Descendants(".")) != 0 {
		t.Fatal("Descendants(.) must be empty")
	}
}

func TestETagCrossLanguage(t *testing.T) {
	nodes := fakeNodes()
	byPath := func(p string) *Node {
		for i := range nodes {
			if nodes[i].Path == p {
				return &nodes[i]
			}
		}
		return nil
	}
	// Python-verified via ArtifactService._etag with a fake DB (CPython 3.12).
	cases := []struct {
		path string
		want string
	}{
		{"docs/a.txt", `"3-` + strings.Repeat("a", 64) + `"`},
		{".", `"1-4589722f3fc703cfa9c13f0aae86b7a1e5396368847d7229213a8aa0d7944f11"`},
		{"docs", `"2-21325728da98a4592863e671c70e1b72bfdfb58af50d06167c69ee10c3c151d7"`},
		{"gone.txt", `"5-` + ZeroSHA + `"`}, // tombstones use the plain form
	}
	for _, tc := range cases {
		if got := ETag(byPath(tc.path), nodes); got != tc.want {
			t.Errorf("ETag(%s) = %s; Python-verified %s", tc.path, got, tc.want)
		}
	}
}

func TestETagRealServiceNodeSet(t *testing.T) {
	// Python-verified via a REAL ArtifactService (scratch store): after
	// put_bytes("docs/a.txt", b"world") at rev 2 and put_bytes("new.txt", b"x")
	// at rev 1, stat_path(".") / stat_path("docs") returned these ETags.
	const shaWorld = "486ea46224d1bb4fb680f34f7c9ad96a8f24ec88be73ea8e5a6c65260e9cb8a7"
	const shaX = "2d711642b726b04401627ca9fbac32f5c8530fb1903cc4db02258717921a4881"
	mk := func(path, kind string, rev int64, sha string) Node {
		return Node{WorkspaceID: wsID, Path: path, Kind: kind, Revision: rev, SHA256: sha}
	}
	nodes := []Node{
		mk(".", "directory", 1, ZeroSHA),
		mk("docs", "directory", 1, ZeroSHA),
		mk("docs/a.txt", "file", 2, shaWorld),
		mk("new.txt", "file", 1, shaX),
	}
	if got, want := ETag(&nodes[0], nodes), `"1-cc5987d8275e8d4b87d8ebbbbac213090155faa00701772c54bb182aaa9f0c55"`; got != want {
		t.Errorf("root ETag = %s; Python-verified %s", got, want)
	}
	if got, want := ETag(&nodes[1], nodes), `"1-88e72e958e6d306b5205c504a93b763c9e3a404990801bb926182a0808749aa5"`; got != want {
		t.Errorf("docs ETag = %s; Python-verified %s", got, want)
	}
}

func TestCheckConditionsCrossLanguage(t *testing.T) {
	nodes := fakeNodes()
	file := &nodes[2]
	tomb := &nodes[4]
	fileETag := `"3-` + strings.Repeat("a", 64) + `"`
	tombETag := `"5-` + ZeroSHA + `"`
	cases := []struct {
		name            string
		current         *Node
		ifMatch         *string
		ifNoneMatch     *string
		requireMatch    bool
		forbidOverwrite bool
		wantCode        string // "" means OK
		wantMsg         string
		wantCurrentETag string // details.current.etag when present
		wantCurrentRev  int64
	}{
		// Python-verified: svc._check_conditions outcomes (fake DB probe).
		{"live match", file, strp(fileETag), nil, false, false, "", "", "", 0},
		{"live mismatch", file, strp(`"9-x"`), nil, false, false, "REVISION_CONFLICT", "ETag does not match the current revision", fileETag, 3},
		{"live none-match star", file, nil, strp("*"), false, false, "REVISION_CONFLICT", "destination already exists", fileETag, 3},
		{"live bogus none-match", file, nil, strp("abc"), false, false, "VALIDATION_FAILED", "only If-None-Match: * is supported", "", 0},
		{"live require missing", file, nil, nil, true, false, "PRECONDITION_REQUIRED", "If-Match is required for this operation", "", 0},
		{"live forbid overwrite", file, nil, nil, false, true, "REVISION_CONFLICT", "destination already exists", fileETag, 3},
		{"absent with if-match", nil, strp(fileETag), nil, false, false, "REVISION_CONFLICT", "If-Match does not match a live workspace path", "", 0},
		{"absent no headers", nil, nil, nil, false, false, "", "", "", 0},
		{"tombstone own etag passes", tomb, strp(tombETag), nil, false, false, "", "", "", 0},
		{"tombstone other etag", tomb, strp(`"1-x"`), nil, false, false, "REVISION_CONFLICT", "If-Match does not match a live workspace path", "", 0},
		{"tombstone none-match star", tomb, nil, strp("*"), false, false, "", "", "", 0},
		{"empty string if-match", file, strp(""), nil, false, false, "REVISION_CONFLICT", "ETag does not match the current revision", fileETag, 3},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			err := CheckConditions(tc.current, nodes, tc.ifMatch, tc.ifNoneMatch, tc.requireMatch, tc.forbidOverwrite)
			if tc.wantCode == "" {
				if err != nil {
					t.Fatalf("expected OK, got %v", err)
				}
				return
			}
			ae := asError(t, err)
			if ae.Code != tc.wantCode || ae.Message != tc.wantMsg {
				t.Fatalf("error = %s/%s; Python-verified %s/%s", ae.Code, ae.Message, tc.wantCode, tc.wantMsg)
			}
			if tc.wantCurrentETag != "" {
				cur, ok := ae.Details["current"].(map[string]any)
				if !ok {
					t.Fatalf("details.current missing: %v", ae.Details)
				}
				if cur["etag"] != tc.wantCurrentETag || cur["revision"] != tc.wantCurrentRev {
					t.Fatalf("details.current = %v; want etag %s rev %d", cur, tc.wantCurrentETag, tc.wantCurrentRev)
				}
			}
		})
	}
}

func TestCheckWriteCrossLanguage(t *testing.T) {
	// Python-verified with a REAL ArtifactService.put_bytes on a scratch store:
	// sha256("hello")=2cf24dba…, sha256("world")=486ea462…, sha256("x")=2d711642…,
	// sha256("y")=a1fce436…; revisions and error tuples below are the live outputs.
	const shaHello = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
	const shaWorld = "486ea46224d1bb4fb680f34f7c9ad96a8f24ec88be73ea8e5a6c65260e9cb8a7"
	const shaX = "2d711642b726b04401627ca9fbac32f5c8530fb1903cc4db02258717921a4881"
	const shaY = "a1fce4363854ff888cff4b8e7875d600c2682390412a8cf79b37d0b11148b0fa"
	live := &Node{WorkspaceID: wsID, Path: "docs/a.txt", Kind: "file", Revision: 1, SHA256: shaHello,
		SizeBytes: 5, MediaType: "text/plain", UpdatedByRunID: runID, UpdatedAt: "2026-01-01T00:00:00.000Z"}
	nodes := []Node{*live}
	etag1 := `"1-` + shaHello + `"`
	etag2 := `"2-` + shaWorld + `"`

	// New file: OK, revision 1.
	if err := CheckWrite(nil, nil, nil, nil); err != nil {
		t.Fatalf("new file write must pass: %v", err)
	}
	if got := NextRevision(nil); got != 1 {
		t.Fatalf("NextRevision(nil) = %d; Python-verified 1", got)
	}
	// Overwrite without If-Match.
	err := CheckWrite(live, nodes, nil, nil)
	ae := asError(t, err)
	if ae.Code != "REVISION_CONFLICT" || ae.Message != "overwriting a file requires If-Match" {
		t.Fatalf("overwrite guard = %s/%s; Python-verified REVISION_CONFLICT/overwriting a file requires If-Match", ae.Code, ae.Message)
	}
	// Overwrite with wrong If-Match.
	ae = asError(t, CheckWrite(live, nodes, strp(`"99-x"`), nil))
	if ae.Code != "REVISION_CONFLICT" || ae.Message != "ETag does not match the current revision" {
		t.Fatalf("wrong if-match = %s/%s", ae.Code, ae.Message)
	}
	// Overwrite with matching If-Match: OK, revision 2.
	if err := CheckWrite(live, nodes, strp(etag1), nil); err != nil {
		t.Fatalf("matching if-match must pass: %v", err)
	}
	live2 := &Node{WorkspaceID: wsID, Path: "docs/a.txt", Kind: "file", Revision: 2, SHA256: shaWorld}
	if got := NextRevision(live); got != 2 {
		t.Fatalf("NextRevision(rev1) = %d; Python-verified 2", got)
	}
	// If-None-Match: * on a live file (even with a matching If-Match).
	ae = asError(t, CheckWrite(live2, []Node{*live2}, strp(etag2), strp("*")))
	if ae.Code != "REVISION_CONFLICT" || ae.Message != "destination already exists" {
		t.Fatalf("inm* on live = %s/%s", ae.Code, ae.Message)
	}
	// Bogus If-None-Match syntax.
	ae = asError(t, CheckWrite(live2, []Node{*live2}, nil, strp("abc")))
	if ae.Code != "VALIDATION_FAILED" || ae.Message != "only If-None-Match: * is supported" {
		t.Fatalf("bogus inm = %s/%s", ae.Code, ae.Message)
	}
	// Absent path with an If-Match.
	ae = asError(t, CheckWrite(nil, nil, strp(etag1), nil))
	if ae.Code != "REVISION_CONFLICT" || ae.Message != "If-Match does not match a live workspace path" {
		t.Fatalf("absent+if-match = %s/%s", ae.Code, ae.Message)
	}
	// Absent path with If-None-Match: *: OK, revision 1 (sha256("x") pinned).
	if err := CheckWrite(nil, nil, nil, strp("*")); err != nil {
		t.Fatalf("new path inm* must pass: %v", err)
	}
	if got := ETag(&Node{Kind: "file", Revision: 1, SHA256: shaX}, nil); got != `"1-`+shaX+`"` {
		t.Fatalf("new.txt etag = %s", got)
	}
	// Tombstone revival: delete_path produced tombstone rev 2; recreating
	// WITHOUT If-Match succeeded at revision 3 (Python-verified live).
	tomb := &Node{WorkspaceID: wsID, Path: "new.txt", Kind: "tombstone", Revision: 2, SHA256: ZeroSHA}
	if err := CheckWrite(tomb, []Node{*tomb}, nil, nil); err != nil {
		t.Fatalf("tombstone revival must pass without If-Match: %v", err)
	}
	if got := NextRevision(tomb); got != 3 {
		t.Fatalf("NextRevision(tombstone rev2) = %d; Python-verified 3", got)
	}
	if got := ETag(&Node{Kind: "file", Revision: 3, SHA256: shaY}, nil); got != `"3-`+shaY+`"` {
		t.Fatalf("revived etag = %s", got)
	}
}

func TestPublicNodeCrossLanguage(t *testing.T) {
	nodes := fakeNodes()
	file := &nodes[2]
	dir := &nodes[1]
	// Python-verified: json.dumps(svc._public_node(db, row), sort_keys=True).
	wantFile := map[string]any{
		"workspace_id": wsID, "path": "docs/a.txt", "media_type": "text/plain",
		"size_bytes": int64(3), "sha256": strings.Repeat("a", 64), "revision": int64(3),
		"etag":              `"3-` + strings.Repeat("a", 64) + `"`,
		"updated_by_run_id": runID, "updated_at": "2026-01-01T00:00:00.000Z",
	}
	if got := PublicNode(file, nodes); !reflect.DeepEqual(got, wantFile) {
		t.Fatalf("PublicNode(file) = %v; Python-verified %v", got, wantFile)
	}
	wantDir := map[string]any{
		"workspace_id": wsID, "path": "docs", "kind": "directory", "revision": int64(2),
		"etag":              `"2-21325728da98a4592863e671c70e1b72bfdfb58af50d06167c69ee10c3c151d7"`,
		"updated_by_run_id": runID, "updated_at": "2026-01-01T00:00:00.000Z",
	}
	if got := PublicNode(dir, nodes); !reflect.DeepEqual(got, wantDir) {
		t.Fatalf("PublicNode(dir) = %v; Python-verified %v", got, wantDir)
	}
}

func TestMediaTypeCrossLanguage(t *testing.T) {
	// Python-verified: _media_type("a.txt", value) outcomes.
	if got, err := MediaType("text/plain", ""); err != nil || got != "text/plain" {
		t.Fatalf("supplied media = %q, %v", got, err)
	}
	for _, bad := range []string{"TEXT/plain", "text/plain; charset=utf-8", "text", "text/", "/plain", "text/pl ain"} {
		_, err := MediaType(bad, "")
		ae := asError(t, err)
		if ae.Code != "VALIDATION_FAILED" || ae.Message != "media_type must be a lowercase type/subtype without parameters" {
			t.Fatalf("MediaType(%q) = %s/%s", bad, ae.Code, ae.Message)
		}
	}
	// Python-verified: _media_type("a.unknownext", None) -> application/octet-stream;
	// _media_type("a.txt", "") -> text/plain (guess supplied by the caller in Go).
	if got, err := MediaType("", ""); err != nil || got != "application/octet-stream" {
		t.Fatalf("fallback = %q, %v", got, err)
	}
	if got, err := MediaType("", "text/plain"); err != nil || got != "text/plain" {
		t.Fatalf("empty supplied uses guess = %q, %v", got, err)
	}
}

func TestValidateIDs(t *testing.T) {
	// Python-verified messages via real put_bytes with bad identifiers.
	ae := asError(t, ValidateRunID("run_bad"))
	if ae.Code != "VALIDATION_FAILED" || ae.Message != "run_id must be a contract run identifier" {
		t.Fatalf("run id error = %s/%s", ae.Code, ae.Message)
	}
	ae = asError(t, ValidateWorkspaceID("ws_bad"))
	if ae.Code != "VALIDATION_FAILED" || ae.Message != "workspace_id must be a contract workspace identifier" {
		t.Fatalf("workspace id error = %s/%s", ae.Code, ae.Message)
	}
	if err := ValidateRunID(runID); err != nil {
		t.Fatalf("valid run id rejected: %v", err)
	}
	if err := ValidateWorkspaceID(wsID); err != nil {
		t.Fatalf("valid workspace id rejected: %v", err)
	}
	if err := ValidateArtifactID("art_00000000-0000-7000-8000-000000000000"); err != nil {
		t.Fatalf("valid artifact id rejected: %v", err)
	}
	ae = asError(t, ValidateArtifactID("art_bad"))
	if ae.Code != "VALIDATION_FAILED" || ae.Message != "invalid artifact_id" {
		t.Fatalf("artifact id error = %s/%s", ae.Code, ae.Message)
	}
}

func TestPathGuardsCrossLanguage(t *testing.T) {
	// Python-verified: real move_path/copy_path/delete_path guards (they fire
	// before storage access); non-root/non-nested shapes passed the guard.
	moveMsg := "move requires non-root, non-nested source and destination"
	for _, pair := range [][2]string{{".", "x"}, {"a", "."}, {"a", "a/b"}} {
		ae := asError(t, ValidateMovePaths(pair[0], pair[1]))
		if ae.Code != "VALIDATION_FAILED" || ae.Message != moveMsg {
			t.Fatalf("move(%q,%q) = %s/%s", pair[0], pair[1], ae.Code, ae.Message)
		}
	}
	for _, pair := range [][2]string{{"a", "b"}, {"a", "ab/c"}} {
		if err := ValidateMovePaths(pair[0], pair[1]); err != nil {
			t.Fatalf("move(%q,%q) must pass the guard: %v", pair[0], pair[1], err)
		}
	}
	ae := asError(t, ValidateCopySource("."))
	if ae.Code != "VALIDATION_FAILED" || ae.Message != "copying the workspace root is not supported" {
		t.Fatalf("copy root = %s/%s", ae.Code, ae.Message)
	}
	if err := ValidateCopySource("a"); err != nil {
		t.Fatalf("copy non-root must pass: %v", err)
	}
	ae = asError(t, ValidateDeleteTarget("."))
	if ae.Code != "FORBIDDEN" || ae.Message != "deleting the workspace root is not allowed" {
		t.Fatalf("delete root = %s/%s", ae.Code, ae.Message)
	}
	if err := ValidateDeleteTarget("a"); err != nil {
		t.Fatalf("delete non-root must pass: %v", err)
	}
}

func TestLive(t *testing.T) {
	if Live(nil) {
		t.Fatal("nil is not live")
	}
	if Live(&Node{Kind: "tombstone"}) {
		t.Fatal("tombstone is not live")
	}
	if !Live(&Node{Kind: "file"}) || !Live(&Node{Kind: "directory"}) {
		t.Fatal("file/directory must be live")
	}
}
