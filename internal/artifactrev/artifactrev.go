// Package artifactrev is the Go port of the pure decision logic in
// services/artifacts/paths.py (normalize_path/descendants) and
// services/artifacts/service.py (_live/_etag/_public_node/_check_conditions,
// the put_bytes conditional-write guards, revision computation, _media_type
// validation and the contract identifier/path guards).
//
// Structured error codes and messages mirror services/artifacts/models.py
// ArtifactError exactly (VALIDATION_FAILED / FORBIDDEN / PRECONDITION_REQUIRED /
// REVISION_CONFLICT). Filesystem-level checks (symlink jail, blob integrity,
// quota aggregation, atomic writes) are effectful and stay with the Python
// owner until its full migration; this package is side-effect free.
//
// Cross-language alignment: every pinned test value was produced by running
// the real Python functions (see artifactrev_test.go header for the probes).
package artifactrev

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"regexp"
	"sort"
	"strings"
	"unicode/utf8"
)

// ZeroSHA mirrors service.py _ZERO_SHA (directory/tombstone placeholder hash).
const ZeroSHA = "0000000000000000000000000000000000000000000000000000000000000000"

// Error mirrors services/artifacts/models.py ArtifactError.
type Error struct {
	Code      string
	Message   string
	Retryable bool
	Details   map[string]any
}

func (e *Error) Error() string { return e.Message }

// Node mirrors the artifact owner's `nodes` row (the fields the pure logic
// reads). Kind is "file", "directory" or "tombstone".
type Node struct {
	WorkspaceID    string
	Path           string
	Kind           string
	Revision       int64
	ArtifactID     string
	SHA256         string
	SizeBytes      int64
	MediaType      string
	UpdatedByRunID string
	UpdatedAt      string
}

var (
	workspaceRE  = regexp.MustCompile(`^ws_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	runRE        = regexp.MustCompile(`^run_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	artifactIDRE = regexp.MustCompile(`^art_[0-9a-f-]{36}$`)
	mediaTypeRE  = regexp.MustCompile(`^[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+$`)
)

// NormalizePath mirrors paths.py normalize_path (same check order, codes and
// messages). Inputs are assumed valid UTF-8 (Go strings decoded from JSON
// always are); Python str carrying lone surrogates would fail its UTF-8 length
// check with an uncaught UnicodeEncodeError — not mirrored.
func NormalizePath(value string, allowRoot bool) (string, error) {
	if value == "" || strings.ContainsRune(value, 0) {
		return "", &Error{Code: "VALIDATION_FAILED", Message: "path must be a non-empty UTF-8 string without NUL"}
	}
	if strings.Contains(value, `\`) || hasWindowsDrive(value) || strings.HasPrefix(value, "/") {
		return "", &Error{Code: "FORBIDDEN", Message: "absolute paths and backslash paths are not allowed"}
	}
	if strings.Contains(value, "//") || hasControlRune(value) {
		return "", &Error{Code: "VALIDATION_FAILED", Message: "path contains invalid separators or control characters"}
	}
	parts := make([]string, 0, 4)
	for _, part := range strings.Split(value, "/") {
		if part == ".." {
			return "", &Error{Code: "FORBIDDEN", Message: "parent traversal is not allowed"}
		}
		if part == "" || part == "." {
			continue
		}
		parts = append(parts, part)
	}
	normalized := strings.Join(parts, "/")
	if normalized == "" {
		normalized = "."
	}
	if len(normalized) > 1024 { // len() counts UTF-8 bytes, like len(value.encode("utf-8"))
		return "", &Error{Code: "VALIDATION_FAILED", Message: "normalized path exceeds 1024 UTF-8 bytes"}
	}
	if normalized == "." && !allowRoot {
		return "", &Error{Code: "VALIDATION_FAILED", Message: "a file path is required"}
	}
	return normalized, nil
}

// hasWindowsDrive mirrors PureWindowsPath(value).drive for backslash-free,
// non-absolute inputs: ntpath.splitdrive reports a drive iff the SECOND
// character is ':' (rune-wise, e.g. "a:b", "1:x", "é:x"; not "ab:c", ":x",
// "x/y:z"). Verified against CPython 3.12.
func hasWindowsDrive(value string) bool {
	_, size := utf8.DecodeRuneInString(value)
	return len(value) > size && value[size] == ':'
}

func hasControlRune(value string) bool {
	for _, r := range value {
		if r < 32 {
			return true
		}
	}
	return false
}

// Descendants mirrors paths.py descendants: slash parts minus "" and ".".
func Descendants(path string) []string {
	var out []string
	for _, part := range strings.Split(path, "/") {
		if part != "" && part != "." {
			out = append(out, part)
		}
	}
	return out
}

// Live mirrors service.py _live.
func Live(n *Node) bool {
	return n != nil && (n.Kind == "file" || n.Kind == "directory")
}

// NextRevision mirrors the put_bytes/_ensure_directory_nodes/_destination_plan
// rule: 1 for an absent path, else current revision + 1 (tombstones included —
// a tombstone at revision 2 is recreated at revision 3, verified live).
func NextRevision(current *Node) int64 {
	if current == nil {
		return 1
	}
	return current.Revision + 1
}

// ETag mirrors service.py _etag. workspaceNodes must be ALL nodes of the
// workspace (the _nodes query); directory manifests filter/sort them here.
// Non-directories (files AND tombstones) use the plain "revision-sha256" form.
func ETag(n *Node, workspaceNodes []Node) string {
	if n.Kind != "directory" {
		return fmt.Sprintf("\"%d-%s\"", n.Revision, n.SHA256)
	}
	prefix := n.Path + "/"
	if n.Path == "." {
		prefix = "."
	}
	var manifest []string
	for _, child := range workspaceNodes {
		if child.Path == n.Path || (child.Kind != "file" && child.Kind != "directory") {
			continue
		}
		if n.Path == "." || strings.HasPrefix(child.Path, prefix) {
			manifest = append(manifest, fmt.Sprintf("%s\x00%s\x00%d\x00%s",
				child.Path, child.Kind, child.Revision, child.SHA256))
		}
	}
	// Python sorted() orders by code point; for valid UTF-8 byte order matches.
	sort.Strings(manifest)
	sum := sha256.Sum256([]byte(strings.Join(manifest, "\n")))
	return fmt.Sprintf("\"%d-%s\"", n.Revision, hex.EncodeToString(sum[:]))
}

// PublicNode mirrors service.py _public_node: files expose the WorkspaceFile
// fields (no kind); directories expose kind but no media/sha/size fields.
func PublicNode(n *Node, workspaceNodes []Node) map[string]any {
	etag := ETag(n, workspaceNodes)
	if n.Kind == "file" {
		return map[string]any{
			"workspace_id": n.WorkspaceID, "path": n.Path, "media_type": n.MediaType,
			"size_bytes": n.SizeBytes, "sha256": n.SHA256, "revision": n.Revision,
			"etag": etag, "updated_by_run_id": n.UpdatedByRunID, "updated_at": n.UpdatedAt,
		}
	}
	return map[string]any{
		"workspace_id": n.WorkspaceID, "path": n.Path, "kind": n.Kind,
		"revision": n.Revision, "etag": etag,
		"updated_by_run_id": n.UpdatedByRunID, "updated_at": n.UpdatedAt,
	}
}

// CheckConditions mirrors service.py _check_conditions exactly, including the
// tombstone quirk: a non-live row whose If-Match equals its own (tombstone)
// ETag passes. ifMatch/ifNoneMatch are nil for an absent header; an empty
// string is a PRESENT header and never equals a real ETag (verified).
func CheckConditions(current *Node, workspaceNodes []Node, ifMatch, ifNoneMatch *string,
	requireMatch, forbidOverwrite bool) error {
	if ifNoneMatch != nil && *ifNoneMatch != "*" {
		return &Error{Code: "VALIDATION_FAILED", Message: "only If-None-Match: * is supported"}
	}
	if requireMatch && ifMatch == nil {
		return &Error{Code: "PRECONDITION_REQUIRED", Message: "If-Match is required for this operation"}
	}
	if Live(current) {
		if (ifNoneMatch != nil && *ifNoneMatch == "*") || (forbidOverwrite && current != nil) {
			return &Error{Code: "REVISION_CONFLICT", Message: "destination already exists",
				Details: map[string]any{"current": PublicNode(current, workspaceNodes)}}
		}
		if ifMatch != nil && *ifMatch != ETag(current, workspaceNodes) {
			return &Error{Code: "REVISION_CONFLICT", Message: "ETag does not match the current revision",
				Details: map[string]any{"current": PublicNode(current, workspaceNodes)}}
		}
	} else if ifMatch != nil {
		if current == nil || *ifMatch != ETag(current, workspaceNodes) {
			return &Error{Code: "REVISION_CONFLICT", Message: "If-Match does not match a live workspace path"}
		}
	}
	return nil
}

// CheckWrite mirrors the pure conditional-write guards of put_bytes
// (service.py): the If-None-Match syntax check, the "overwriting a file
// requires If-Match" guard, then _check_conditions. Size/quota/FS checks are
// effectful and remain with the Python owner.
func CheckWrite(current *Node, workspaceNodes []Node, ifMatch, ifNoneMatch *string) error {
	if ifNoneMatch != nil && *ifNoneMatch != "*" {
		return &Error{Code: "VALIDATION_FAILED", Message: "only If-None-Match: * is supported"}
	}
	if Live(current) && ifMatch == nil {
		return &Error{Code: "REVISION_CONFLICT", Message: "overwriting a file requires If-Match",
			Details: map[string]any{"current": PublicNode(current, workspaceNodes)}}
	}
	return CheckConditions(current, workspaceNodes, ifMatch, ifNoneMatch, false, false)
}

// MediaType mirrors service.py _media_type validation. Extension guessing
// (mimetypes.guess_type) is environment-dependent and stays with the caller:
// pass its result as guessed ("" when none). supplied wins; empty values fall
// back to guessed, then application/octet-stream.
func MediaType(supplied, guessed string) (string, error) {
	value := supplied
	if value == "" {
		value = guessed
	}
	if value == "" {
		value = "application/octet-stream"
	}
	if !mediaTypeRE.MatchString(value) {
		return "", &Error{Code: "VALIDATION_FAILED",
			Message: "media_type must be a lowercase type/subtype without parameters"}
	}
	return value, nil
}

// ValidateWorkspaceID mirrors service.py _validate_workspace.
func ValidateWorkspaceID(workspaceID string) error {
	if !workspaceRE.MatchString(workspaceID) {
		return &Error{Code: "VALIDATION_FAILED", Message: "workspace_id must be a contract workspace identifier"}
	}
	return nil
}

// ValidateRunID mirrors service.py _validate_run.
func ValidateRunID(runID string) error {
	if !runRE.MatchString(runID) {
		return &Error{Code: "VALIDATION_FAILED", Message: "run_id must be a contract run identifier"}
	}
	return nil
}

// ValidateArtifactID mirrors the get_artifact identifier check.
func ValidateArtifactID(artifactID string) error {
	if !artifactIDRE.MatchString(artifactID) {
		return &Error{Code: "VALIDATION_FAILED", Message: "invalid artifact_id"}
	}
	return nil
}

// ValidateMovePaths mirrors the move_path guard on NORMALIZED paths:
// non-root, non-nested (dst under src+"/"); sibling prefixes like "ab/c"
// against src "a" are allowed (verified).
func ValidateMovePaths(src, dst string) error {
	if src == "." || dst == "." || strings.HasPrefix(dst, src+"/") {
		return &Error{Code: "VALIDATION_FAILED", Message: "move requires non-root, non-nested source and destination"}
	}
	return nil
}

// ValidateCopySource mirrors the copy_path root guard on a NORMALIZED path.
func ValidateCopySource(src string) error {
	if src == "." {
		return &Error{Code: "VALIDATION_FAILED", Message: "copying the workspace root is not supported"}
	}
	return nil
}

// ValidateDeleteTarget mirrors the delete_path root guard on a NORMALIZED path.
func ValidateDeleteTarget(path string) error {
	if path == "." {
		return &Error{Code: "FORBIDDEN", Message: "deleting the workspace root is not allowed"}
	}
	return nil
}
