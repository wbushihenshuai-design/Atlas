// Package memorycandidates is the Go port of the COMPLEMENTARY memory pure
// logic in services/memory/service.py + repository.py that internal/memorylogic
// does not already cover: the candidate approval state machine
// (propose_candidate's normalization + initial proposed/revision=1 values,
// correct_candidate's normalize-then-guard order, approve_candidate's service
// guard + candidate→MemoryRecord promotion rules, reject_candidate's
// repository-only guard, forget_candidate/delete_candidate's not-found guard,
// _candidate's workspace/owner lookup guard), the reflection intake bound
// (reflect's 100-observation cap + raw str.strip filter), candidate listing
// (repository.list_candidates' proposed-only filter + (created_at, candidate_id)
// TEXT ordering, service.list_candidates' owner filter) and
// models.content_sha256.
//
// It deliberately does NOT re-port memorylogic's NormalizeText (imported and
// called), the hybrid weights, cosine/keyword scoring, gating, fusion or hit
// ranking. Error is an alias of memorylogic.Error (the services/memory/errors.py
// MemoryError envelope); the candidate paths raise its ValidationFailed (400
// VALIDATION_FAILED), RevisionConflict (409 REVISION_CONFLICT) and MemoryNotFound
// (404 NOT_FOUND) subclasses, mirrored by the constructors below.
//
// Only the state decisions are ported. SQLite conditional UPDATEs, FTS/vector
// writes, the embedding adapter, uuid generation, scope ACL (_context) and
// utc_now stay with the caller; clocks are injected as ISO strings (now) and
// caller-generated ids are passed in. MemoryRecord's parse_time validation of
// created_at/updated_at is NOT re-ported: the owner always passes utc_now()
// output (valid by construction); a caller injecting arbitrary timestamps must
// pre-validate them (memory's parse_time is not part of memorylogic either).
//
// Known divergences / mirrored quirks (documented, not silently "fixed"):
//   - CandidateMemory has NO __post_init__ validation: kind/status are Literal
//     types enforced only at the router (pydantic) boundary. A service-level
//     propose with an invalid kind SUCCEEDS; the failure surfaces at approve,
//     where MemoryRecord.__post_init__ raises "invalid memory kind or
//     visibility" BEFORE the candidate is promoted (candidate stays proposed).
//     Pinned, not "fixed" by adding propose-time validation.
//   - approve's stale guard message is "candidate is stale or already reviewed"
//     (service pre-check); correct/reject (and approve's concurrent-review race
//     in repository.promote_candidate) use "candidate is stale, absent, or
//     already reviewed". reject has NO service pre-check, so a stale reject
//     reports the repository message. Both are pinned.
//   - correct_candidate normalizes the new text BEFORE the revision guard:
//     invalid text + stale revision → VALIDATION_FAILED, not REVISION_CONFLICT.
//   - The repository race errors (rowcount!=1 under concurrent writers) are
//     unreachable in the pure single-snapshot model after the mirrored guards;
//     they stay with the effectful owner.
//   - reflect filters with RAW str.strip (U+001C..U+001F count as whitespace,
//     like memorylogic's pythonStrip), then each surviving text goes through
//     propose's normalization. A >32768-char observation passes the filter and
//     fails propose; Python has already inserted the earlier candidates when it
//     raises (partial side effects are the effectful owner's concern).
//   - list ordering compares created_at as TEXT (SQL BINARY collation = Go byte
//     order), exactly like SQLite; equal-format UTC ISO strings sort
//     chronologically, mixed formats may not. Ties break by candidate_id.
//   - SessionID/SourceRunID/ExpiresAt use Go pointers (nil = Python None);
//     None and ” stay distinguishable in the promotion mapping.
package memorycandidates

import (
	"crypto/sha256"
	"encoding/hex"
	"sort"
	"strings"
	"unicode"

	"atlas/internal/memorylogic"
)

// Error is re-exported from memorylogic (single source of truth: the
// services/memory/errors.py MemoryError contract envelope).
type Error = memorylogic.Error

// Candidate statuses mirrored from CandidateMemory.status Literal.
const (
	Proposed = "proposed"
	Promoted = "promoted"
	Rejected = "rejected"
)

func validationFailed(message string) *Error {
	return &Error{StatusCode: 400, Code: "VALIDATION_FAILED", Message: message}
}

func notFound(message string) *Error {
	return &Error{StatusCode: 404, Code: "NOT_FOUND", Message: message}
}

func revisionConflict(message string) *Error {
	return &Error{StatusCode: 409, Code: "REVISION_CONFLICT", Message: message}
}

// pythonStrip mirrors str.strip(): Unicode whitespace PLUS U+001C..U+001F
// (same private helper as memorylogic/schedulerlogic).
func pythonStrip(s string) string {
	return strings.TrimFunc(s, func(r rune) bool {
		return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f)
	})
}

// Candidate mirrors one memory_candidates row / models.CandidateMemory.
// CreatedAt/UpdatedAt are ISO TEXT (the ordering domain); nullable columns are
// pointers. Like the Python dataclass, construction performs NO validation.
type Candidate struct {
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

// ProposeInput carries service.propose_candidate's bindings. SourceRunID nil
// resolves to ContextRunID (context.run_id); ids are caller-generated uuids;
// Now is the injected utc_now() ISO string. Scope ACL is the caller's.
type ProposeInput struct {
	CandidateID      string
	WorkspaceID      string
	OwnerPrincipalID string
	SessionID        *string
	SourceRunID      *string
	ContextRunID     *string
	Kind             string
	Text             string
	Now              string
}

// Propose mirrors propose_candidate's pure half: normalize_text inside the
// try/except (ValueError → ValidationFailed with the SAME message), then the
// initial candidate values status="proposed", revision=1,
// created_at=updated_at=now. Kind is NOT validated here (see package doc).
func Propose(in ProposeInput) (Candidate, error) {
	text, err := memorylogic.NormalizeText(in.Text)
	if err != nil {
		return Candidate{}, validationFailed(err.Error())
	}
	sourceRunID := in.SourceRunID
	if sourceRunID == nil {
		sourceRunID = in.ContextRunID
	}
	return Candidate{
		CandidateID: in.CandidateID, WorkspaceID: in.WorkspaceID,
		OwnerPrincipalID: in.OwnerPrincipalID, SessionID: in.SessionID,
		SourceRunID: sourceRunID, Kind: in.Kind, Text: text,
		Status: Proposed, Revision: 1, CreatedAt: in.Now, UpdatedAt: in.Now,
	}, nil
}

// Lookup mirrors service._candidate's not-found guard: absent, foreign
// workspace or foreign owner all raise NOT_FOUND "memory candidate not found"
// (cross-principal access is indistinguishable from absence). The memory:read
// scope check (_context) stays with the caller.
func Lookup(c *Candidate, workspaceID, principalID string) error {
	if c == nil || c.WorkspaceID != workspaceID || c.OwnerPrincipalID != principalID {
		return notFound("memory candidate not found")
	}
	return nil
}

// Correct mirrors correct_candidate: normalize FIRST (ValidationFailed), then
// the repository guard revision==expected AND status=='proposed' (else
// RevisionConflict "candidate is stale, absent, or already reviewed"); the
// updated candidate keeps every other field, revision=candidate.revision+1,
// updated_at=now.
func Correct(c *Candidate, text string, expectedRevision int64, now string) (Candidate, error) {
	normalized, err := memorylogic.NormalizeText(text)
	if err != nil {
		return Candidate{}, validationFailed(err.Error())
	}
	if c.Revision != expectedRevision || c.Status != Proposed {
		return Candidate{}, revisionConflict("candidate is stale, absent, or already reviewed")
	}
	updated := *c
	updated.Text = normalized
	updated.Revision = c.Revision + 1
	updated.UpdatedAt = now
	return updated, nil
}

// Record mirrors the promoted models.MemoryRecord (the memory_records row the
// owner inserts). EmbeddingStatus is always "ready"; ExpiresAt is nil — approve
// never carries an expiry over from the candidate (candidates have none).
type Record struct {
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

// Promotion is approve_candidate's pure result: the post-transition candidate
// (promoted, revision+1) and the record to insert. The embedding vector
// (adapter.embed) and the transactional insert stay with the caller.
type Promotion struct {
	Candidate Candidate
	Record    Record
}

// Approve mirrors approve_candidate + promote_candidate: the SERVICE guard
// (revision!=expected OR status!='proposed' → RevisionConflict "candidate is
// stale or already reviewed"), content_sha256(candidate.text), the
// MemoryRecord construction with its __post_init__ kind/visibility validation
// (bare ValueError → router ValidationFailed; the candidate is NOT promoted on
// failure), then the candidate promotion status='promoted', revision+1.
// visibility defaults to "principal" at the router; the service takes it as-is.
func Approve(c *Candidate, expectedRevision int64, visibility, newMemoryID, profileID, now string) (Promotion, error) {
	if c.Revision != expectedRevision || c.Status != Proposed {
		return Promotion{}, revisionConflict("candidate is stale or already reviewed")
	}
	hash, err := ContentSHA256(c.Text)
	if err != nil {
		return Promotion{}, validationFailed(err.Error())
	}
	if !validKind(c.Kind) || !validVisibility(visibility) {
		return Promotion{}, validationFailed("invalid memory kind or visibility")
	}
	promoted := *c
	promoted.Status = Promoted
	promoted.Revision = c.Revision + 1
	promoted.UpdatedAt = now
	record := Record{
		MemoryID: newMemoryID, WorkspaceID: c.WorkspaceID,
		OwnerPrincipalID: c.OwnerPrincipalID, SessionID: c.SessionID,
		SourceRunID: c.SourceRunID, Kind: c.Kind, Text: c.Text,
		Visibility: visibility, Revision: 1,
		EmbeddingProfileID: profileID, EmbeddingStatus: "ready", ContentSHA256: hash,
		CreatedAt: now, UpdatedAt: now, ExpiresAt: nil,
	}
	return Promotion{Candidate: promoted, Record: record}, nil
}

func validKind(kind string) bool {
	switch kind {
	case "fact", "preference", "task", "episode":
		return true
	}
	return false
}

func validVisibility(visibility string) bool {
	return visibility == "principal" || visibility == "workspace"
}

// Reject mirrors reject_candidate: NO service pre-check — the repository guard
// revision==expected AND status=='proposed' decides (else RevisionConflict
// "candidate is stale, absent, or already reviewed", the repository message);
// success sets status='rejected', revision+1, updated_at=now.
func Reject(c *Candidate, expectedRevision int64, now string) (Candidate, error) {
	if c.Revision != expectedRevision || c.Status != Proposed {
		return Candidate{}, revisionConflict("candidate is stale, absent, or already reviewed")
	}
	updated := *c
	updated.Status = Rejected
	updated.Revision = c.Revision + 1
	updated.UpdatedAt = now
	return updated, nil
}

// Forget mirrors delete_candidate's rowcount guard: an absent row raises
// NOT_FOUND "memory candidate not found". The service calls _candidate first
// (Lookup); the concurrent-delete race between them stays with the owner.
func Forget(present bool) error {
	if !present {
		return notFound("memory candidate not found")
	}
	return nil
}

// Reflect mirrors service.reflect's intake: more than 100 observations →
// ValidationFailed "one reflection run is bounded to 100 candidate
// observations" (checked BEFORE filtering); surviving texts are those with a
// non-empty RAW str.strip, returned unnormalized in input order (each then goes
// through Propose, which normalizes; source_run_id is bound to context.run_id).
func Reflect(observations []string) ([]string, error) {
	if len(observations) > 100 {
		return nil, validationFailed("one reflection run is bounded to 100 candidate observations")
	}
	out := []string{}
	for _, text := range observations {
		if pythonStrip(text) != "" {
			out = append(out, text)
		}
	}
	return out, nil
}

// List mirrors repository.list_candidates: workspace filter, proposed-only
// unless includeHistory, ORDER BY created_at, candidate_id (TEXT ascending).
func List(rows []Candidate, workspaceID string, includeHistory bool) []Candidate {
	out := []Candidate{}
	for _, c := range rows {
		if c.WorkspaceID != workspaceID {
			continue
		}
		if !includeHistory && c.Status != Proposed {
			continue
		}
		out = append(out, c)
	}
	sort.SliceStable(out, func(i, j int) bool {
		if out[i].CreatedAt != out[j].CreatedAt {
			return out[i].CreatedAt < out[j].CreatedAt
		}
		return out[i].CandidateID < out[j].CandidateID
	})
	return out
}

// FilterOwner mirrors service.list_candidates' owner comprehension: only the
// authenticated principal's candidates are listed.
func FilterOwner(rows []Candidate, principalID string) []Candidate {
	out := []Candidate{}
	for _, c := range rows {
		if c.OwnerPrincipalID == principalID {
			out = append(out, c)
		}
	}
	return out
}

// ContentSHA256 mirrors models.content_sha256: sha256 of the NFC-normalized
// UTF-8 text, lower-case hex. The normalize ValueError propagates bare (the
// service layers wrap it into ValidationFailed where the owner does).
func ContentSHA256(text string) (string, error) {
	normalized, err := memorylogic.NormalizeText(text)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256([]byte(normalized))
	return hex.EncodeToString(sum[:]), nil
}
