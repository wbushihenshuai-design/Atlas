// Package artifactstorage is the Go port of the COMPLEMENTARY artifacts pure
// logic in services/artifacts/service.py that internal/artifactrev does not
// already cover: descendant enumeration (_subtree), directory listing
// (list_directory's pure filter/sort/pagination + cursor parsing), the
// path-manifest write plans (_ensure_directory_nodes, make_directory's DB
// guard, _destination_plan, _commit_plan, delete_path tombstoning) and
// blob-metadata logic (_quota_used DISTINCT aggregation, _artifact_ref DTO,
// _read_blob integrity verification, put_bytes size/quota guards).
//
// It deliberately does NOT re-port artifactrev's NormalizePath / Descendants /
// Live / NextRevision / ETag / PublicNode / CheckConditions / CheckWrite /
// MediaType / identifier+move/copy/delete guards. Those are imported and reused
// (Node/Error/ZeroSHA are aliases; Live/NextRevision/ETag/PublicNode are called),
// so there is a single source of truth for the conditional-write/ETag/revision
// decisions. This package is side-effect free.
//
// Structured error codes/messages mirror services/artifacts/models.py
// ArtifactError exactly. Cross-language alignment: every pinned test value was
// produced by running the REAL Python owner (see artifactstorage_test.go header
// and testdata/probe_artifactstorage.py).
//
// Known divergences (documented, not silently "fixed"):
//   - make_directory: the real owner calls jail.mkdir (filesystem) BEFORE the DB
//     guard, so a live file already present on disk yields FORBIDDEN "directory
//     creation encounters a non-directory or symbolic link" first. MakeDirectoryPlan
//     ports only the DB-level guard (REVISION_CONFLICT "a file already exists at
//     this path"), reachable when the DB row is a live file but the FS path is not.
//   - _destination_plan/_commit_plan insert a fresh artifact row with a random
//     uuid for file destinations. UUID generation is effectful/nondeterministic;
//     the pure plan records NewArtifact=true (a new artifact row is required)
//     rather than a concrete id.
//   - ParseCursor mirrors the CPython int() subset (sign, surrounding Unicode
//     whitespace, underscores between digits, Unicode Nd digits). Values beyond
//     int64 are clamped to MaxInt64 (any offset >= len(rows) yields an empty page,
//     matching Python's arbitrary-precision int for pagination purposes).
//   - Filesystem-level checks (symlink jail, blob availability, atomic writes,
//     journal recovery) and mimetypes guessing stay with the Python owner.
package artifactstorage

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"math"
	"sort"
	"strings"
	"unicode"

	"atlas/internal/artifactrev"
)

// Node/Error/ZeroSHA are re-exported from artifactrev (single source of truth).
type (
	Node  = artifactrev.Node
	Error = artifactrev.Error
)

// ZeroSHA mirrors service.py _ZERO_SHA (directory/tombstone placeholder hash).
const ZeroSHA = artifactrev.ZeroSHA

const octetStream = "application/octet-stream"

// ArtifactRow mirrors the artifacts table row (blob metadata).
type ArtifactRow struct {
	ArtifactID     string
	WorkspaceID    string
	SHA256         string
	SizeBytes      int64
	MediaType      string
	Revision       int64
	CreatedByRunID string
	CreatedAt      string
}

// NodeWrite is a pure node-upsert decision (the values _upsert_node would write).
// NewArtifact marks a file destination that requires a fresh artifact row; the
// concrete artifact_id (a random uuid) is assigned by the effectful owner.
type NodeWrite struct {
	Path        string
	Kind        string
	Revision    int64
	SHA256      string
	SizeBytes   int64
	MediaType   string
	NewArtifact bool
}

// PlanItem mirrors one _destination_plan entry (minus the effectful artifact insert).
type PlanItem struct {
	Source   Node
	Path     string
	Revision int64
	IsFile   bool
}

// ListResult mirrors the pure part of list_directory's return value.
type ListResult struct {
	Path       string
	Entries    []map[string]any
	NextCursor *string
	Truncated  bool
}

func findNode(nodes []Node, path string) *Node {
	for i := range nodes {
		if nodes[i].Path == path {
			return &nodes[i]
		}
	}
	return nil
}

func dirWrite(path string, revision int64) NodeWrite {
	return NodeWrite{Path: path, Kind: "directory", Revision: revision,
		SHA256: ZeroSHA, SizeBytes: 0, MediaType: octetStream}
}

func tombWrite(path string, revision int64) NodeWrite {
	return NodeWrite{Path: path, Kind: "tombstone", Revision: revision,
		SHA256: ZeroSHA, SizeBytes: 0, MediaType: octetStream}
}

// Subtree mirrors service.py _subtree: live rows whose path equals path or starts
// with path+"/", sorted by (slash count, path). NOTE: path "." matches ONLY "."
// (there is no root special-case here, unlike _etag); verified against the owner.
func Subtree(nodes []Node, path string) []Node {
	prefix := path + "/"
	var rows []Node
	for _, n := range nodes {
		if artifactrev.Live(&n) && (n.Path == path || strings.HasPrefix(n.Path, prefix)) {
			rows = append(rows, n)
		}
	}
	sort.SliceStable(rows, func(i, j int) bool {
		ci, cj := strings.Count(rows[i].Path, "/"), strings.Count(rows[j].Path, "/")
		if ci != cj {
			return ci < cj
		}
		return rows[i].Path < rows[j].Path
	})
	return rows
}

// ParentPath mirrors str(PurePosixPath(p).parent) for normalized workspace paths.
func ParentPath(p string) string {
	if p == "." {
		return "."
	}
	if i := strings.LastIndex(p, "/"); i >= 0 {
		return p[:i]
	}
	return "."
}

// BaseName mirrors PurePosixPath(p).name for normalized workspace paths ("." → "").
func BaseName(p string) string {
	if p == "." {
		return ""
	}
	if i := strings.LastIndex(p, "/"); i >= 0 {
		return p[i+1:]
	}
	return p
}

// digitValue returns the decimal value of a Unicode Nd rune (Python int() accepts
// any Nd digit, e.g. Arabic-Indic ١٢ and fullwidth １２ both parse to 12).
func digitValue(r rune) (int, bool) {
	if r >= '0' && r <= '9' {
		return int(r - '0'), true
	}
	if !unicode.IsDigit(r) {
		return 0, false
	}
	// Nd digits live in contiguous 10-rune blocks starting at value 0.
	start := r
	for i := 0; i < 9; i++ {
		if unicode.IsDigit(start - 1) {
			start--
		} else {
			break
		}
	}
	return int(r - start), true
}

func cursorError() *Error {
	return &Error{Code: "VALIDATION_FAILED", Message: "invalid directory cursor"}
}

// ParseCursor mirrors int(cursor) for list_directory: optional sign, surrounding
// Unicode whitespace, underscores BETWEEN digits, Unicode Nd digits. A negative
// result or any malformed literal yields VALIDATION_FAILED "invalid directory
// cursor" (the owner catches TypeError/ValueError and re-raises that code).
func ParseCursor(cursor string) (int64, error) {
	t := strings.TrimFunc(cursor, unicode.IsSpace)
	neg := false
	if len(t) > 0 && (t[0] == '+' || t[0] == '-') {
		neg = t[0] == '-'
		t = t[1:]
	}
	var val int64
	overflow := false
	prevDigit, sawDigit := false, false
	for _, r := range t {
		if r == '_' {
			if !prevDigit {
				return 0, cursorError()
			}
			prevDigit = false
			continue
		}
		d, ok := digitValue(r)
		if !ok {
			return 0, cursorError()
		}
		sawDigit, prevDigit = true, true
		if !overflow {
			if val > (math.MaxInt64-int64(d))/10 {
				overflow = true
				val = math.MaxInt64
			} else {
				val = val*10 + int64(d)
			}
		}
	}
	if !sawDigit || !prevDigit {
		return 0, cursorError()
	}
	if overflow {
		return math.MaxInt64, nil // any huge offset paginates to an empty page
	}
	if neg {
		val = -val
	}
	if val < 0 {
		return 0, cursorError()
	}
	return val, nil
}

// ListDirectory mirrors the pure part of service.py list_directory: max_entries
// and cursor validation, the direct-child filter (live, path != ".",
// PurePosixPath(row.path).parent == PurePosixPath(path)), path sort, pagination
// and entry assembly (public node + name + kind). path must already be normalized
// (allow_root). ETag/PublicNode come from artifactrev (not re-ported).
func ListDirectory(nodes []Node, path string, maxEntries int, cursor *string) (ListResult, error) {
	if maxEntries < 1 || maxEntries > 1000 {
		return ListResult{}, &Error{Code: "VALIDATION_FAILED", Message: "max_entries must be between 1 and 1000"}
	}
	var offset int64
	if cursor != nil {
		o, err := ParseCursor(*cursor)
		if err != nil {
			return ListResult{}, err
		}
		offset = o
	}
	dir := findNode(nodes, path)
	if !artifactrev.Live(dir) || dir.Kind != "directory" {
		return ListResult{}, &Error{Code: "NOT_FOUND", Message: "workspace directory does not exist"}
	}
	var rows []Node
	for _, n := range nodes {
		if artifactrev.Live(&n) && n.Path != "." && ParentPath(n.Path) == path {
			rows = append(rows, n)
		}
	}
	sort.SliceStable(rows, func(i, j int) bool { return rows[i].Path < rows[j].Path })

	start := offset
	if start > int64(len(rows)) {
		start = int64(len(rows))
	}
	end := start + int64(maxEntries)
	if end > int64(len(rows)) {
		end = int64(len(rows))
	}
	entries := make([]map[string]any, 0, end-start)
	for _, row := range rows[start:end] {
		item := artifactrev.PublicNode(&row, nodes)
		item["name"] = BaseName(row.Path)
		item["kind"] = row.Kind
		entries = append(entries, item)
	}
	res := ListResult{Path: path, Entries: entries}
	if start+int64(maxEntries) < int64(len(rows)) {
		next := fmt.Sprintf("%d", offset+int64(maxEntries))
		res.NextCursor = &next
		res.Truncated = true
	}
	return res, nil
}

// EnsureDirectoryPlan mirrors the pure decisions of service.py
// _ensure_directory_nodes: for each ancestor (and the leaf when includeLeaf),
// a live non-directory row is a REVISION_CONFLICT; an absent or tombstone row
// yields a directory upsert (revision 1 when absent, else tombstone revision+1).
// Live directory rows are left untouched. nodes is the workspace node set.
func EnsureDirectoryPlan(nodes []Node, path string, includeLeaf bool) ([]NodeWrite, error) {
	var parts []string
	if path != "." {
		parts = strings.Split(path, "/")
	}
	limit := len(parts)
	if !includeLeaf {
		limit = len(parts) - 1
		if limit < 0 {
			limit = 0
		}
	}
	var writes []NodeWrite
	for i := 0; i < limit; i++ {
		cur := strings.Join(parts[:i+1], "/")
		row := findNode(nodes, cur)
		if artifactrev.Live(row) && row.Kind != "directory" {
			return nil, &Error{Code: "REVISION_CONFLICT", Message: "a path parent is not a directory"}
		}
		if row == nil || row.Kind == "tombstone" {
			writes = append(writes, dirWrite(cur, artifactrev.NextRevision(row)))
		}
	}
	return writes, nil
}

// MakeDirectoryPlan mirrors make_directory's pure DB decisions: a live non-directory
// row is REVISION_CONFLICT "a file already exists at this path"; for a non-root
// absent/tombstone path it ensures the parent ancestors (via the parent+"/x" trick)
// and upserts the leaf directory (revision 1 when absent, else tombstone revision+1).
// The root "." and existing live directories are no-ops. See package docs for the
// filesystem-guard precedence divergence.
func MakeDirectoryPlan(nodes []Node, path string) ([]NodeWrite, error) {
	existing := findNode(nodes, path)
	if artifactrev.Live(existing) && existing.Kind != "directory" {
		return nil, &Error{Code: "REVISION_CONFLICT", Message: "a file already exists at this path"}
	}
	var writes []NodeWrite
	if path != "." && (existing == nil || existing.Kind == "tombstone") {
		anc, err := EnsureDirectoryPlan(nodes, ParentPath(path)+"/x", false)
		if err != nil {
			return nil, err
		}
		writes = append(writes, anc...)
		writes = append(writes, dirWrite(path, artifactrev.NextRevision(existing)))
	}
	return writes, nil
}

// DestinationPlan mirrors the pure part of service.py _destination_plan: map each
// source row to dst + suffix (source.path[len(src):].lstrip("/")), reject a live
// destination (REVISION_CONFLICT with the current public node), and compute the
// destination revision (1 when absent, else existing revision+1 — tombstone revival).
// IsFile records that a fresh artifact row is required (the uuid insert is effectful).
func DestinationPlan(nodes []Node, sourceRows []Node, src, dst string) ([]PlanItem, error) {
	var plan []PlanItem
	for _, source := range sourceRows {
		suffix := strings.TrimLeft(source.Path[len(src):], "/")
		destination := dst
		if suffix != "" {
			destination = dst + "/" + suffix
		}
		existing := findNode(nodes, destination)
		if artifactrev.Live(existing) {
			return nil, &Error{Code: "REVISION_CONFLICT", Message: "copy/move would overwrite a live destination",
				Details: map[string]any{"current": artifactrev.PublicNode(existing, nodes)}}
		}
		plan = append(plan, PlanItem{Source: source, Path: destination,
			Revision: artifactrev.NextRevision(existing), IsFile: source.Kind == "file"})
	}
	return plan, nil
}

// CommitPlan mirrors the pure node writes of service.py _commit_plan: destination
// upserts carry the source kind/sha/size/media and the planned revision (file
// destinations require a new artifact row); for a move, each source path is then
// tombstoned at source revision+1 (ZERO_SHA, size 0, application/octet-stream).
func CommitPlan(plan []PlanItem, move bool) []NodeWrite {
	var writes []NodeWrite
	for _, item := range plan {
		s := item.Source
		writes = append(writes, NodeWrite{Path: item.Path, Kind: s.Kind, Revision: item.Revision,
			SHA256: s.SHA256, SizeBytes: s.SizeBytes, MediaType: s.MediaType, NewArtifact: item.IsFile})
	}
	if move {
		for _, item := range plan {
			writes = append(writes, tombWrite(item.Source.Path, item.Source.Revision+1))
		}
	}
	return writes
}

// DeleteTombstones mirrors delete_path's tombstone loop: every subtree row becomes
// a tombstone at revision+1 (ZERO_SHA, size 0, application/octet-stream).
func DeleteTombstones(subtree []Node) []NodeWrite {
	var writes []NodeWrite
	for _, row := range subtree {
		writes = append(writes, tombWrite(row.Path, row.Revision+1))
	}
	return writes
}

// QuotaUsed mirrors service.py _quota_used: SUM(size_bytes) over DISTINCT
// (sha256, size_bytes) pairs of the workspace's artifacts. The same sha with a
// different size counts separately (the SQL DISTINCT is on the pair); duplicate
// (sha,size) pairs count once. Other workspaces are excluded by the caller.
func QuotaUsed(artifacts []ArtifactRow) int64 {
	type key struct {
		sha  string
		size int64
	}
	seen := make(map[key]bool)
	var sum int64
	for _, a := range artifacts {
		k := key{a.SHA256, a.SizeBytes}
		if !seen[k] {
			seen[k] = true
			sum += a.SizeBytes
		}
	}
	return sum
}

// ArtifactRefDTO mirrors service.py _artifact_ref / models.ArtifactRef.to_dict,
// including the artifact:// URI.
func ArtifactRefDTO(a ArtifactRow) map[string]any {
	return map[string]any{
		"artifact_id": a.ArtifactID, "workspace_id": a.WorkspaceID, "uri": "artifact://" + a.ArtifactID,
		"media_type": a.MediaType, "size_bytes": a.SizeBytes, "sha256": a.SHA256, "revision": a.Revision,
		"created_by_run_id": a.CreatedByRunID, "created_at": a.CreatedAt,
	}
}

// CheckFileSize mirrors put_bytes' FILE_TOO_LARGE guard (size > max_file_bytes).
func CheckFileSize(size, maxFileBytes int64) error {
	if size > maxFileBytes {
		return &Error{Code: "FILE_TOO_LARGE", Message: "file exceeds the configured size limit",
			Details: map[string]any{"max_bytes": maxFileBytes, "size_bytes": size}}
	}
	return nil
}

// CheckQuota mirrors put_bytes' quota decision: additional is 0 when the content
// hash is already stored, else the new byte count; used+additional > quota raises
// QUOTA_EXCEEDED. used comes from QuotaUsed.
func CheckQuota(used, additional, quotaBytes int64) error {
	if used+additional > quotaBytes {
		return &Error{Code: "QUOTA_EXCEEDED", Message: "workspace artifact quota exceeded",
			Details: map[string]any{"quota_bytes": quotaBytes, "used_bytes": used, "additional_bytes": additional}}
	}
	return nil
}

// ValidateLimits mirrors ArtifactService.__init__'s ValueError (a plain error, not
// an ArtifactError): both limits must be positive.
func ValidateLimits(maxFileBytes, workspaceQuotaBytes int64) error {
	if maxFileBytes < 1 || workspaceQuotaBytes < 1 {
		return fmt.Errorf("artifact limits must be positive")
	}
	return nil
}

// VerifyBlob mirrors the PURE integrity branch of service.py _read_blob: the byte
// length must equal expected_size and sha256(data) must equal sha256, else
// ARTIFACT_CORRUPT "immutable artifact content failed integrity verification".
// The filesystem availability check ("...content is unavailable") is effectful and
// stays with the Python owner.
func VerifyBlob(data []byte, sha256Hex string, expectedSize int64) error {
	sum := sha256.Sum256(data)
	if int64(len(data)) != expectedSize || hex.EncodeToString(sum[:]) != sha256Hex {
		return &Error{Code: "ARTIFACT_CORRUPT", Message: "immutable artifact content failed integrity verification"}
	}
	return nil
}
