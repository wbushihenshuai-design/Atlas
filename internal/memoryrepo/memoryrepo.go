// Package memoryrepo is the Go port of the memory repository's PURE projection
// logic in services/memory/repository.py plus the read-path ACL/Filters
// decisions of services/memory/service.py and the models.py record/candidate
// to_dict shapes:
//
//   - row→DTO projection: _row_to_record (embedding profile lookup by
//     embedding_profile_id, then MemoryRecord.__post_init__ validation in owner
//     order: normalize_text, kind/visibility, revision, created_at/updated_at/
//     expires_at timestamps) and _row_to_candidate (NO validation);
//   - the ordered to_dict projections of MemoryRecord (+ Embedding = profile
//     dict then content_sha256 and status), CandidateMemory and the
//     MemoryFilters envelope;
//   - list_records' workspace filter (it has NO ORDER BY — see below);
//   - ACL decisions: Principal.has_scope, _context (workspace match + scope),
//     _can_read (_can_read is workspace-scoped, visibility-based and
//     owner-based) and _readable_record's "absent == forbidden" NOT_FOUND;
//     _filtered_records' kinds/session/expiry gates;
//   - create_record's idempotency decisions (replay/conflict/orphaned row),
//     update_record's/delete_record's rowcount guards with the owner's default
//     messages, and delete_record's ordered purge steps;
//   - _insert_record's storage shape: the 15-column binding order (which is also
//     the candidate→record promotion SHAPE the repository writes), plus the FTS
//     row and the vector-index key;
//   - _load_profiles' definition_json row→EmbeddingProfile projection;
//   - _create_schema's supported-version gate and health() projection;
//   - keyword_scores' FTS MATCH phrase construction (double-quote doubling).
//
// Deliberately NOT duplicated (sibling owners keep them):
//   - internal/memorylogic: normalize_text (imported: NormalizeText), cosine
//     search, keyword rank→score transform (best/min/1/(1+rank-best)), hybrid
//     fusion, semantic gating and hit ranking. MatchPhrase only builds the FTS
//     phrase repository.keyword_scores interpolates BEFORE ranking.
//   - internal/memorycandidates: the candidate state machine (propose/correct/
//     approve/reject/forget guards, revision bumps, content_sha256, reflection
//     bounds, candidate listing order). RowToCandidate/E candidate views reuse
//     its Candidate type so there is one frozen candidate struct.
//   - internal/memoryprofile: EmbeddingProfile validation/derive_id/to_dict,
//     register_profile immutability and profile_progress. The profile VIEW is
//     reused; this package only adds the definition_json→profile ROW loader.
//   - SQLite itself: DDL, FTS5 bm25 MATCH, vector BLOB IO, transactions,
//     _storage_errors' sqlite3.Error→StorageFailure wrapping (the caller maps
//     its own driver errors), uuid/time (utc_now is the caller's clock).
//
// Known divergences (documented, not silently "fixed"):
//   - list_records has no ORDER BY; in the pinned case SQLite returned the
//     memory_records_workspace index order (owner, kind, session_id, rowid), NOT
//     insertion order. ListRecords therefore preserves the CALLER's row order
//     and only filters: the caller owns the SELECT and its plan. Pins compare
//     membership, and the observed order is recorded in the probe output.
//   - parse_time is mirrored for the RFC 3339 forms the owner produces/accepts
//     (T or space separator, explicit offset/Z, optional fraction). CPython
//     fromisoformat additionally accepts basic formats ("20260102") and
//     date-only values (then rejecting the naive datetime) and rejects others;
//     the ValueError texts are mirrored ("timestamps must include a timezone",
//     "Invalid isoformat string: '...'").
//   - The definition_json loader runs Go's encoding/json, so a malformed
//     definition reports a Go error rather than CPython's JSONDecodeError text,
//     and with several unknown keywords the reported one is the
//     lexicographically first (Go maps are unordered; Python reports the first
//     in definition order).
//   - dimensions is int64: a definition_json with a non-integral number or a
//     bool is rejected here (Python accepts 4.5/True into __post_init__, see
//     memoryprofile's documented divergence).
//   - update_record's `get_record` re-read inside the guard is the caller's
//     lookup; UpdateGuard receives whether the row is present.
package memoryrepo

import (
	"encoding/json"
	"fmt"
	"sort"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"atlas/internal/memorycandidates"
	"atlas/internal/memorylogic"
	"atlas/internal/memoryprofile"
)

// Error is re-exported from memorylogic (single source of truth: the
// services/memory/errors.py MemoryError contract envelope).
type Error = memorylogic.Error

// Memory kind / visibility / status values (models.py Literals).
const (
	KindFact       = "fact"
	KindPreference = "preference"
	KindTask       = "task"
	KindEpisode    = "episode"

	VisibilityPrincipal = "principal"
	VisibilityWorkspace = "workspace"

	StatusProposed = "proposed"
	StatusPromoted = "promoted"
	StatusRejected = "rejected"

	EmbeddingStatusPending = "pending"
	EmbeddingStatusReady   = "ready"
	EmbeddingStatusFailed  = "failed"

	// SchemaVersion is the only schema version _create_schema writes.
	SchemaVersion = 1
)

func forbidden(message string) *Error {
	return &Error{StatusCode: 403, Code: "FORBIDDEN", Message: message}
}

func notFound(message string) *Error {
	return &Error{StatusCode: 404, Code: "NOT_FOUND", Message: message}
}

func revisionConflict(message string) *Error {
	return &Error{StatusCode: 409, Code: "REVISION_CONFLICT", Message: message}
}

func idempotencyConflict() *Error {
	return &Error{StatusCode: 409, Code: "IDEMPOTENCY_CONFLICT",
		Message: "Idempotency-Key was already used with a different request"}
}

func storageFailure(message string) *Error {
	return &Error{StatusCode: 500, Code: "STORAGE_FAILURE", Message: message, Retryable: true}
}

// PythonError mirrors a BARE CPython exception raised by the owner projections
// (KeyError for an unknown embedding profile, ValueError for MemoryRecord
// validation, TypeError for a bad definition_json call). Kind is the exception
// class, Message str(exc); these are not structured contract errors.
type PythonError struct {
	Kind    string
	Message string
}

// Error renders "<Kind>: <Message>".
func (e *PythonError) Error() string { return e.Kind + ": " + e.Message }

func valueError(message string) *PythonError {
	return &PythonError{Kind: "ValueError", Message: message}
}

// pythonStrip mirrors str.strip(): Unicode whitespace PLUS U+001C..U+001F.
func pythonStrip(text string) string {
	return strings.TrimFunc(text, func(r rune) bool {
		return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f)
	})
}

// pyStrRepr mirrors CPython unicode_repr for the timestamps/keys that reach the
// error texts (single quotes unless the value contains ' and no ").
func pyStrRepr(s string) string {
	quote := byte('\'')
	if strings.ContainsRune(s, '\'') && !strings.ContainsRune(s, '"') {
		quote = '"'
	}
	var sb strings.Builder
	sb.WriteByte(quote)
	for _, r := range s {
		switch {
		case r == rune(quote) || r == '\\':
			sb.WriteByte('\\')
			sb.WriteRune(r)
		case r == '\n':
			sb.WriteString(`\n`)
		case r == '\r':
			sb.WriteString(`\r`)
		case r == '\t':
			sb.WriteString(`\t`)
		case !unicode.IsPrint(r):
			if r < 0x100 {
				fmt.Fprintf(&sb, `\x%02x`, r)
			} else if r < 0x10000 {
				fmt.Fprintf(&sb, `\u%04x`, r)
			} else {
				fmt.Fprintf(&sb, `\U%08x`, r)
			}
		default:
			sb.WriteRune(r)
		}
	}
	sb.WriteByte(quote)
	return sb.String()
}

// ParseTimestamp mirrors models.parse_time: an explicit timezone is mandatory,
// the value must be ISO 8601, and the result is normalised to UTC. The Go port
// accepts the RFC 3339 forms the owner writes and reads (T or space separator,
// offset or Z, optional fractional seconds).
func ParseTimestamp(value *string) (time.Time, bool, error) {
	if value == nil {
		return time.Time{}, false, nil
	}
	text := *value
	if separator := strings.IndexByte(text, ' '); separator > 0 {
		text = text[:separator] + "T" + text[separator+1:]
	}
	parsed, err := time.Parse(time.RFC3339Nano, text)
	if err != nil {
		// CPython's fromisoformat accepts a NAIVE datetime and parse_time then
		// rejects it with its own message; mirror that branch before falling back
		// to the "Invalid isoformat string" text.
		if _, naiveErr := time.Parse("2006-01-02T15:04:05.999999999", text); naiveErr == nil {
			return time.Time{}, false, valueError("timestamps must include a timezone")
		}
		return time.Time{}, false, valueError("Invalid isoformat string: " + pyStrRepr(*value))
	}
	return parsed.UTC(), true, nil
}

// Embedding mirrors models.Embedding: the immutable profile, the content hash
// and the backfill status.
type Embedding struct {
	Profile       memoryprofile.EmbeddingProfile
	ContentSHA256 string
	Status        string
}

// EmbeddingView is Embedding.to_dict: profile.to_dict() fields first, then
// content_sha256 and status.
type EmbeddingView struct {
	memoryprofile.ProfileView
	ContentSHA256 string `json:"content_sha256"`
	Status        string `json:"status"`
}

// View returns the ordered projection.
func (e Embedding) View() EmbeddingView {
	return EmbeddingView{ProfileView: e.Profile.View(), ContentSHA256: e.ContentSHA256, Status: e.Status}
}

// Record mirrors models.MemoryRecord (validated). It is the repository's row
// projection, not a write command.
type Record struct {
	MemoryID         string
	WorkspaceID      string
	OwnerPrincipalID string
	SessionID        *string
	SourceRunID      *string
	Kind             string
	Text             string
	Visibility       string
	Revision         int64
	Embedding        Embedding
	CreatedAt        string
	UpdatedAt        string
	ExpiresAt        *string
}

// RecordView is MemoryRecord.to_dict in insertion order, so json.Marshal
// reproduces the Python dict.
type RecordView struct {
	MemoryID         string        `json:"memory_id"`
	WorkspaceID      string        `json:"workspace_id"`
	OwnerPrincipalID string        `json:"owner_principal_id"`
	SessionID        *string       `json:"session_id"`
	SourceRunID      *string       `json:"source_run_id"`
	Kind             string        `json:"kind"`
	Text             string        `json:"text"`
	Visibility       string        `json:"visibility"`
	Revision         int64         `json:"revision"`
	Embedding        EmbeddingView `json:"embedding"`
	CreatedAt        string        `json:"created_at"`
	UpdatedAt        string        `json:"updated_at"`
	ExpiresAt        *string       `json:"expires_at"`
}

// View returns the ordered to_dict projection.
func (r Record) View() RecordView {
	return RecordView{
		MemoryID: r.MemoryID, WorkspaceID: r.WorkspaceID, OwnerPrincipalID: r.OwnerPrincipalID,
		SessionID: r.SessionID, SourceRunID: r.SourceRunID, Kind: r.Kind, Text: r.Text,
		Visibility: r.Visibility, Revision: r.Revision, Embedding: r.Embedding.View(),
		CreatedAt: r.CreatedAt, UpdatedAt: r.UpdatedAt, ExpiresAt: r.ExpiresAt,
	}
}

// RecordRow is one memory_records row as SQLite returns it (NULL → nil).
type RecordRow struct {
	MemoryID           string
	WorkspaceID        string
	OwnerPrincipalID   string
	SessionID          *string
	SourceRunID        *string
	Kind               string
	Text               string
	Visibility         string
	Revision           int64
	EmbeddingProfileID string
	EmbeddingStatus    string
	ContentSHA256      string
	CreatedAt          string
	UpdatedAt          string
	ExpiresAt          *string
}

// RowToRecord mirrors _row_to_record: the embedding profile is looked up by
// embedding_profile_id (an unknown id raises KeyError, like the Python dict
// index), then MemoryRecord.__post_init__ validates in owner order —
// normalize_text (empty/over-long text), kind/visibility, revision, then the
// three timestamps. The stored text is NOT replaced by the NFC form (the owner
// discards normalize_text's return value).
func RowToRecord(row RecordRow, profiles map[string]memoryprofile.EmbeddingProfile) (Record, error) {
	profile, present := profiles[row.EmbeddingProfileID]
	if !present {
		return Record{}, &PythonError{Kind: "KeyError", Message: pyStrRepr(row.EmbeddingProfileID)}
	}
	if _, err := memorylogic.NormalizeText(row.Text); err != nil {
		return Record{}, valueError(err.Error())
	}
	if !validKind(row.Kind) || !validVisibility(row.Visibility) {
		return Record{}, valueError("invalid memory kind or visibility")
	}
	if row.Revision < 1 {
		return Record{}, valueError("revision must be positive")
	}
	for _, value := range []*string{&row.CreatedAt, &row.UpdatedAt, row.ExpiresAt} {
		if _, _, err := ParseTimestamp(value); err != nil {
			return Record{}, err
		}
	}
	return Record{
		MemoryID: row.MemoryID, WorkspaceID: row.WorkspaceID,
		OwnerPrincipalID: row.OwnerPrincipalID, SessionID: row.SessionID,
		SourceRunID: row.SourceRunID, Kind: row.Kind, Text: row.Text,
		Visibility: row.Visibility, Revision: row.Revision,
		Embedding: Embedding{Profile: profile, ContentSHA256: row.ContentSHA256,
			Status: row.EmbeddingStatus},
		CreatedAt: row.CreatedAt, UpdatedAt: row.UpdatedAt, ExpiresAt: row.ExpiresAt,
	}, nil
}

func validKind(kind string) bool {
	switch kind {
	case KindFact, KindPreference, KindTask, KindEpisode:
		return true
	}
	return false
}

func validVisibility(visibility string) bool {
	return visibility == VisibilityPrincipal || visibility == VisibilityWorkspace
}

// CandidateRow is one memory_candidates row.
type CandidateRow struct {
	CandidateID      string
	WorkspaceID      string
	OwnerPrincipalID string
	SessionID        *string
	SourceRunID      *string
	Kind             string
	Text             string
	Status           string
	Revision         int64
	CreatedAt        string
	UpdatedAt        string
}

// RowToCandidate mirrors _row_to_candidate: CandidateMemory has NO
// __post_init__, so a raw row projects without any validation (kind/status/
// revision are whatever the column holds). The candidate struct is
// memorycandidates.Candidate so the state machine and the projection agree.
func RowToCandidate(row CandidateRow) memorycandidates.Candidate {
	return memorycandidates.Candidate{
		CandidateID: row.CandidateID, WorkspaceID: row.WorkspaceID,
		OwnerPrincipalID: row.OwnerPrincipalID, SessionID: row.SessionID,
		SourceRunID: row.SourceRunID, Kind: row.Kind, Text: row.Text,
		Status: row.Status, Revision: row.Revision,
		CreatedAt: row.CreatedAt, UpdatedAt: row.UpdatedAt,
	}
}

// CandidateView is CandidateMemory.to_dict in insertion order.
type CandidateView struct {
	CandidateID      string  `json:"candidate_id"`
	WorkspaceID      string  `json:"workspace_id"`
	OwnerPrincipalID string  `json:"owner_principal_id"`
	SessionID        *string `json:"session_id"`
	SourceRunID      *string `json:"source_run_id"`
	Kind             string  `json:"kind"`
	Text             string  `json:"text"`
	Status           string  `json:"status"`
	Revision         int64   `json:"revision"`
	CreatedAt        string  `json:"created_at"`
	UpdatedAt        string  `json:"updated_at"`
}

// View returns the ordered projection of a candidate.
func (row CandidateRow) View() CandidateView {
	return CandidateView{
		CandidateID: row.CandidateID, WorkspaceID: row.WorkspaceID,
		OwnerPrincipalID: row.OwnerPrincipalID, SessionID: row.SessionID,
		SourceRunID: row.SourceRunID, Kind: row.Kind, Text: row.Text,
		Status: row.Status, Revision: row.Revision,
		CreatedAt: row.CreatedAt, UpdatedAt: row.UpdatedAt,
	}
}

// ViewOf returns the ordered projection of a candidate owned by
// internal/memorycandidates.
func ViewOf(candidate memorycandidates.Candidate) CandidateView {
	return CandidateRow{
		CandidateID: candidate.CandidateID, WorkspaceID: candidate.WorkspaceID,
		OwnerPrincipalID: candidate.OwnerPrincipalID, SessionID: candidate.SessionID,
		SourceRunID: candidate.SourceRunID, Kind: candidate.Kind, Text: candidate.Text,
		Status: candidate.Status, Revision: candidate.Revision,
		CreatedAt: candidate.CreatedAt, UpdatedAt: candidate.UpdatedAt,
	}.View()
}

// Filters mirrors models.MemoryFilters (include_expired is frozen to false).
type Filters struct {
	Kinds     []string
	SessionID *string
}

// FiltersView is MemoryFilters.to_dict: kinds SORTED, then session_id and the
// frozen include_expired=false.
type FiltersView struct {
	Kinds          []string `json:"kinds"`
	SessionID      *string  `json:"session_id"`
	IncludeExpired bool     `json:"include_expired"`
}

// View returns the ordered projection (kinds sorted like Python sorted()).
func (f Filters) View() FiltersView {
	kinds := make([]string, len(f.Kinds))
	copy(kinds, f.Kinds)
	sort.Strings(kinds)
	if kinds == nil {
		kinds = []string{}
	}
	return FiltersView{Kinds: kinds, SessionID: f.SessionID, IncludeExpired: false}
}

// ListRecords mirrors repository.list_records: project only the rows of
// workspace_id, in the caller's row order (the SQL has no ORDER BY — see the
// package doc). Projection failures surface exactly like the comprehension's.
func ListRecords(rows []RecordRow, profiles map[string]memoryprofile.EmbeddingProfile,
	workspaceID string) ([]Record, error) {
	out := []Record{}
	for _, row := range rows {
		if row.WorkspaceID != workspaceID {
			continue
		}
		record, err := RowToRecord(row, profiles)
		if err != nil {
			return nil, err
		}
		out = append(out, record)
	}
	return out, nil
}

// Context is the RequestContext subset the memory ACL decisions use.
type Context struct {
	WorkspaceID string
	PrincipalID string
	Scopes      []string
}

// HasScope mirrors Principal.has_scope: the exact scope or the namespace
// wildcard "ns:*" ("memory" alone is NOT enough; the namespace is the part
// before the first ':').
func HasScope(scopes []string, required string) bool {
	for _, scope := range scopes {
		if scope == required {
			return true
		}
	}
	namespace, _, hasNamespace := strings.Cut(required, ":")
	if !hasNamespace {
		namespace = required
	}
	wildcard := namespace + ":*"
	for _, scope := range scopes {
		if scope == wildcard {
			return true
		}
	}
	return false
}

// RequireContext mirrors MemoryService._context: the request context workspace
// must match the addressed workspace, and the principal must hold the scope.
// The workspace check runs first.
func RequireContext(ctx Context, workspaceID, scope string) error {
	if ctx.WorkspaceID != workspaceID {
		return forbidden("request context and memory workspace differ")
	}
	if !HasScope(ctx.Scopes, scope) {
		return forbidden("required scope: " + scope)
	}
	return nil
}

// CanRead mirrors MemoryService._can_read: same workspace AND (workspace
// visibility OR the caller owns the record).
func CanRead(ctx Context, record Record) bool {
	if record.WorkspaceID != ctx.WorkspaceID {
		return false
	}
	return record.Visibility == VisibilityWorkspace || record.OwnerPrincipalID == ctx.PrincipalID
}

// ReadableRecord mirrors _readable_record's guard: an absent or unreadable
// record is NOT_FOUND "memory not found" (cross-principal access is
// indistinguishable from absence). The scope check (_context) is the caller's
// and runs first in get_memory.
func ReadableRecord(ctx Context, record *Record) error {
	if record == nil || !CanRead(ctx, *record) {
		return notFound("memory not found")
	}
	return nil
}

// FilteredRecords mirrors MemoryService._filtered_records: unreadable records,
// kind filters (an EMPTY kinds list is no filter), the session filter (nil
// means no filter) and expiry (expires_at <= now is dropped, nil never expires)
// are applied in the owner's order, preserving the caller's row order.
func FilteredRecords(ctx Context, records []Record, filters Filters, now time.Time) ([]Record, error) {
	out := []Record{}
	for _, record := range records {
		if !CanRead(ctx, record) {
			continue
		}
		if len(filters.Kinds) > 0 && !containsKind(filters.Kinds, record.Kind) {
			continue
		}
		if filters.SessionID != nil && (record.SessionID == nil || *record.SessionID != *filters.SessionID) {
			continue
		}
		expires, present, err := ParseTimestamp(record.ExpiresAt)
		if err != nil {
			return nil, err
		}
		if present && !expires.After(now) {
			continue
		}
		out = append(out, record)
	}
	return out, nil
}

func containsKind(kinds []string, kind string) bool {
	for _, candidate := range kinds {
		if candidate == kind {
			return true
		}
	}
	return false
}

// IdempotencyRow is one memory_idempotency row.
type IdempotencyRow struct {
	WorkspaceID      string
	OwnerPrincipalID string
	IdempotencyKey   string
	RequestHash      string
	MemoryID         string
}

// CreateDecision mirrors the replay branch of create_record: Replay=true means
// the caller returns the ORIGINAL record (whose presence it must then confirm
// with LookupOriginal); Replay=false means INSERT a new record and, when a key
// was supplied, the idempotency row.
type CreateDecision struct {
	Replay   bool
	MemoryID string
}

// DecideCreate mirrors the idempotency head of create_record. previous is the
// row already loaded for (workspace_id, owner_principal_id, idempotency_key) or
// nil when the key was absent/never used. A used key with a different
// request_hash is IDEMPOTENCY_CONFLICT (409); the same hash replays.
func DecideCreate(previous *IdempotencyRow, requestHash string) (CreateDecision, error) {
	if previous == nil {
		return CreateDecision{}, nil
	}
	if previous.RequestHash != requestHash {
		return CreateDecision{}, idempotencyConflict()
	}
	return CreateDecision{Replay: true, MemoryID: previous.MemoryID}, nil
}

// LookupOriginal mirrors the `row is None` guard after a replay decision: the
// original idempotent memory was deleted or forgotten.
func LookupOriginal(recordPresent bool) error {
	if !recordPresent {
		return notFound("the original idempotent memory was deleted or forgotten")
	}
	return nil
}

// UpdateGuard mirrors update_record's rowcount guard: a lost conditional UPDATE
// means the row is gone (NOT_FOUND) or the expected revision is stale
// (REVISION_CONFLICT), both with the owner's DEFAULT messages.
func UpdateGuard(recordPresent bool) error {
	if !recordPresent {
		return notFound("memory not found")
	}
	return revisionConflict("memory revision does not match If-Match")
}

// DeleteGuard mirrors delete_record: an absent row is NOT_FOUND first, then an
// expected_revision mismatch is REVISION_CONFLICT (nil expected skips the check).
func DeleteGuard(present bool, currentRevision int64, expectedRevision *int64) error {
	if !present {
		return notFound("memory not found")
	}
	if expectedRevision != nil && currentRevision != *expectedRevision {
		return revisionConflict("memory revision does not match If-Match")
	}
	return nil
}

// DeleteSteps is delete_record's purge order: FTS first, then every vector
// profile (the index deletes by memory_id), then the idempotency rows, then the
// record itself. The steps are all-or-nothing in the owner (one transaction).
var DeleteSteps = []string{"memory_fts", "memory_embeddings", "memory_idempotency", "memory_records"}

// DeletePlan returns the ordered tables the caller must purge.
func DeletePlan() []string {
	out := make([]string, len(DeleteSteps))
	copy(out, DeleteSteps)
	return out
}

// VectorKey is the (workspace_id, profile_id, memory_id, revision,
// content_sha256) tuple the vector index upserts/deletes by.
type VectorKey struct {
	WorkspaceID   string
	ProfileID     string
	MemoryID      string
	Revision      int64
	ContentSHA256 string
}

// VectorKeyOf returns the vector-index key of a record.
func VectorKeyOf(record Record) VectorKey {
	return VectorKey{
		WorkspaceID: record.WorkspaceID, ProfileID: record.Embedding.Profile.ProfileID,
		MemoryID: record.MemoryID, Revision: record.Revision,
		ContentSHA256: record.Embedding.ContentSHA256,
	}
}

// InsertColumns mirrors the 15 values _insert_record binds, in the SQL column
// order (which is also the memory_records schema order): memory_id,
// workspace_id, owner_principal_id, session_id, source_run_id, kind, text,
// visibility, revision, embedding_profile_id, embedding_status,
// content_sha256, created_at, updated_at, expires_at.
//
// This is the candidate→record promotion SHAPE the repository writes; the
// promotion DECISION (guards, revision bump, content hash) stays in
// internal/memorycandidates.
func InsertColumns(record Record) []any {
	return []any{
		record.MemoryID, record.WorkspaceID, record.OwnerPrincipalID,
		record.SessionID, record.SourceRunID, record.Kind, record.Text,
		record.Visibility, record.Revision, record.Embedding.Profile.ProfileID,
		record.Embedding.Status, record.Embedding.ContentSHA256,
		record.CreatedAt, record.UpdatedAt, record.ExpiresAt,
	}
}

// FTSStep mirrors the memory_fts row _insert_record writes.
func FTSStep(record Record) (memoryID, text string) { return record.MemoryID, record.Text }

// CandidateColumns mirrors the 11 values propose_candidate binds, in the
// memory_candidates column order: candidate_id, workspace_id,
// owner_principal_id, session_id, source_run_id, kind, text, status, revision,
// created_at, updated_at.
func CandidateColumns(candidate memorycandidates.Candidate) []any {
	return []any{
		candidate.CandidateID, candidate.WorkspaceID, candidate.OwnerPrincipalID,
		candidate.SessionID, candidate.SourceRunID, candidate.Kind, candidate.Text,
		candidate.Status, candidate.Revision, candidate.CreatedAt, candidate.UpdatedAt,
	}
}

// SchemaVersionSupported mirrors _create_schema's `version not in (0, 1)` gate;
// a fresh database (user_version 0) is accepted and upgraded to 1.
func SchemaVersionSupported(version int64) error {
	if version == 0 || version == SchemaVersion {
		return nil
	}
	return storageFailure(fmt.Sprintf("unsupported memory schema version: %d", version))
}

// HealthView is repository.health(): {"ok", "schema_version"} — ok is TRUE only
// for version 1, so a never-migrated database reports ok=false.
type HealthView struct {
	OK            bool  `json:"ok"`
	SchemaVersion int64 `json:"schema_version"`
}

// Health projects the schema version like repository.health().
func Health(version int64) HealthView {
	return HealthView{OK: version == SchemaVersion, SchemaVersion: version}
}

// MatchPhrase mirrors the FTS MATCH construction in keyword_scores: the stripped
// query must be at least 3 CHARACTERS, and every '"' is doubled inside one
// quoted phrase (avoids FTS operator injection and preserves Chinese trigram
// semantics). The second result is false when the query is too short, i.e. when
// keyword_scores returns {} before touching FTS.
func MatchPhrase(query string) (string, bool) {
	stripped := pythonStrip(query)
	if utf8.RuneCountInString(stripped) < 3 {
		return "", false
	}
	return `"` + strings.ReplaceAll(stripped, `"`, `""`) + `"`, true
}

// KeywordScore mirrors the rank→score transform keyword_scores applies to the
// FTS5 bm25 ranks: score = 1 / (1 + rank - min(rank)). The MATCH itself (and
// therefore the ranks) is the caller's SQL.
func KeywordScore(rank, bestRank float64) float64 { return 1.0 / (1.0 + rank - bestRank) }

// ProfileFromDefinition mirrors _load_profiles' row projection
// `EmbeddingProfile(**json.loads(definition_json))`: unknown keyword →
// TypeError, missing required keyword → TypeError (Python's plural/serial-comma
// wording), then the profile's own __post_init__ validation.
func ProfileFromDefinition(definitionJSON string) (memoryprofile.EmbeddingProfile, error) {
	var object map[string]any
	decoder := json.NewDecoder(strings.NewReader(definitionJSON))
	decoder.UseNumber()
	if err := decoder.Decode(&object); err != nil {
		return memoryprofile.EmbeddingProfile{}, err
	}
	known := []string{"profile_id", "model", "model_revision", "tokenizer_revision",
		"dimensions", "normalization", "distance"}
	required := []string{"profile_id", "model", "model_revision", "tokenizer_revision", "dimensions"}
	unknown := []string{}
	for key := range object {
		if !containsString(known, key) {
			unknown = append(unknown, key)
		}
	}
	if len(unknown) > 0 {
		sort.Strings(unknown)
		return memoryprofile.EmbeddingProfile{}, &PythonError{Kind: "TypeError",
			Message: fmt.Sprintf("EmbeddingProfile.__init__() got an unexpected keyword argument '%s'", unknown[0])}
	}
	missing := []string{}
	for _, key := range required {
		if _, present := object[key]; !present {
			missing = append(missing, key)
		}
	}
	if len(missing) > 0 {
		return memoryprofile.EmbeddingProfile{}, &PythonError{Kind: "TypeError",
			Message: "EmbeddingProfile.__init__() " + missingArguments(missing)}
	}
	profileID, err := stringKeyword(object, "profile_id")
	if err != nil {
		return memoryprofile.EmbeddingProfile{}, err
	}
	model, err := stringKeyword(object, "model")
	if err != nil {
		return memoryprofile.EmbeddingProfile{}, err
	}
	modelRevision, err := stringKeyword(object, "model_revision")
	if err != nil {
		return memoryprofile.EmbeddingProfile{}, err
	}
	tokenizerRevision, err := stringKeyword(object, "tokenizer_revision")
	if err != nil {
		return memoryprofile.EmbeddingProfile{}, err
	}
	dimensions, err := dimensionsKeyword(object)
	if err != nil {
		return memoryprofile.EmbeddingProfile{}, err
	}
	normalization := memoryprofile.DefaultNormalization
	if value, present := object["normalization"]; present {
		text, ok := value.(string)
		if !ok {
			return memoryprofile.EmbeddingProfile{}, expectedString(value)
		}
		normalization = text
	}
	distance := memoryprofile.DefaultDistance
	if value, present := object["distance"]; present {
		text, ok := value.(string)
		if !ok {
			return memoryprofile.EmbeddingProfile{}, expectedString(value)
		}
		distance = text
	}
	profile := memoryprofile.EmbeddingProfile{
		ProfileID: profileID, Model: model, ModelRevision: modelRevision,
		TokenizerRevision: tokenizerRevision, Dimensions: dimensions,
		Normalization: normalization, Distance: distance,
	}
	if err := memoryprofile.ValidateProfile(profile); err != nil {
		return memoryprofile.EmbeddingProfile{}, valueError(err.Error())
	}
	return profile, nil
}

func containsString(values []string, want string) bool {
	for _, value := range values {
		if value == want {
			return true
		}
	}
	return false
}

// missingArguments renders CPython's call-argument error wording.
func missingArguments(missing []string) string {
	quoted := make([]string, len(missing))
	for i, name := range missing {
		quoted[i] = "'" + name + "'"
	}
	switch len(quoted) {
	case 1:
		return "missing 1 required positional argument: " + quoted[0]
	case 2:
		return "missing 2 required positional arguments: " + quoted[0] + " and " + quoted[1]
	default:
		return fmt.Sprintf("missing %d required positional arguments: %s, and %s",
			len(quoted), strings.Join(quoted[:len(quoted)-1], ", "), quoted[len(quoted)-1])
	}
}

func expectedString(value any) error {
	return &PythonError{Kind: "TypeError",
		Message: fmt.Sprintf("expected string or bytes-like object, got '%s'", pyValueTypeName(value))}
}

func pyValueTypeName(value any) string {
	switch value.(type) {
	case nil:
		return "NoneType"
	case bool:
		return "bool"
	case json.Number:
		return "int"
	case float64:
		return "float"
	case string:
		return "str"
	case []any:
		return "list"
	case map[string]any:
		return "dict"
	}
	return fmt.Sprintf("%T", value)
}

func stringKeyword(object map[string]any, key string) (string, error) {
	value, present := object[key]
	if !present {
		return "", nil
	}
	text, ok := value.(string)
	if !ok {
		return "", expectedString(value)
	}
	return text, nil
}

// dimensionsKeyword mirrors the dataclass' int-typed field. Non-integral or
// boolean JSON values are rejected (documented divergence from Python's
// untyped acceptance).
func dimensionsKeyword(object map[string]any) (int64, error) {
	value, present := object["dimensions"]
	if !present {
		return 0, nil
	}
	switch v := value.(type) {
	case json.Number:
		if parsed, err := v.Int64(); err == nil {
			return parsed, nil
		}
		if parsed, err := v.Float64(); err == nil && parsed == float64(int64(parsed)) {
			return int64(parsed), nil
		}
		return 0, &PythonError{Kind: "TypeError",
			Message: "memoryrepo: dimensions must be an integer (documented divergence)"}
	case float64:
		if v == float64(int64(v)) {
			return int64(v), nil
		}
		return 0, &PythonError{Kind: "TypeError",
			Message: "memoryrepo: dimensions must be an integer (documented divergence)"}
	}
	return 0, &PythonError{Kind: "TypeError",
		Message: fmt.Sprintf("memoryrepo: dimensions must be an integer, got '%s'", pyValueTypeName(value))}
}

// ProjectRecord mirrors repository.get_record's row→record step: an absent row
// (nil) projects to a nil record with no error.
func ProjectRecord(row *RecordRow, profiles map[string]memoryprofile.EmbeddingProfile) (*Record, error) {
	if row == nil {
		return nil, nil
	}
	record, err := RowToRecord(*row, profiles)
	if err != nil {
		return nil, err
	}
	return &record, nil
}

// ProjectCandidate mirrors repository.get_candidate: an absent row (nil)
// projects to nil.
func ProjectCandidate(row *CandidateRow) *memorycandidates.Candidate {
	if row == nil {
		return nil
	}
	candidate := RowToCandidate(*row)
	return &candidate
}
