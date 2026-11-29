// Package memoryprofile is the Go port of the memory embedding-profile pure logic
// in services/memory: models.EmbeddingProfile (profile_id/definition validation,
// derive_id canonical SHA-256 identity, to_dict projection, immutable
// normalization/distance fields, content_sha256), repository.register_profile's
// immutability rule (ProfileConflict on a re-bound definition, identical
// re-registration is a no-op) and repository.profile_progress / the
// /internal/v1/embedding-profiles projection (status/index_backend/migration
// counters), plus the {"profiles": [...]} envelope of service.embedding_profiles.
//
// Only pure decisions are ported. SQLite persistence, DDL/FOREIGN KEY, the
// json.dumps definition_json storage write, ONNX/fake adapters, uuid and the wall
// clock stay with the caller: RegisterDecision receives the row already loaded for
// the profile_id (nil when absent) and returns the canonical definition_json bytes
// the writer must store, and Progress receives the caller's records and the
// memory_embeddings keys it read for the profile.
//
// Complementary to internal/memorylogic (COMPLEMENTARY, not duplicated):
//   - normalize_text is reused from memorylogic.NormalizeText (NFC tables
//     included); content_sha256 therefore normalizes exactly like the owner;
//   - search/ranking (KeywordScores/CosineSearch/SearchScores/RankHits), NPC
//     scoring, ACL, expiry and vector math are NOT repeated here.
//
// Known divergences (documented, not silently "fixed"):
//   - Go typed fields cannot carry Python's untyped JSON: dimensions is int64, so
//     EmbeddingProfile(dimensions=True) (accepted by Python: bool < 1 is false) is
//     unreachable; normalization/distance are typed strings, so a non-string value
//     reaches the same "unsupported …" error instead of a TypeError.
//   - DefinitionJSON mirrors json.dumps(definition, ensure_ascii=False,
//     sort_keys=True) for strings/ints: sorted keys, ", "/": " separators, raw
//     UTF-8, short escapes for \b\f\n\r\t, \u00xx for the other C0 controls. It
//     does NOT escape U+2028/U+2029 the way Go's encoding/json does (Python
//     does not escape them with ensure_ascii=False); model names never carry them.
//   - RegisterDecision compares typed profile values. Python compares the stored
//     JSON dict, so a stored "dimensions": 1024.0 equals 1024 (loader keeps float);
//     the Go comparison needs the caller's loader to hand back the typed profile,
//     where 1024.0 == 1024 collapses. The loader itself is not ported.
//   - profile_progress' `total` is len(records) while `ready` counts the
//     intersection of DEDUPED (memory_id, revision, content_sha256) keys, so
//     duplicate records legitimately produce pending > 0 (pinned).
//   - The projection string fields are ASCII today (profile ids are emb_*), but the
//     struct marshals non-ASCII raw, matching json.dumps(ensure_ascii=False).
package memoryprofile

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"strings"

	"atlas/internal/canon"
	"atlas/internal/memorylogic"
)

// EmbeddingProfile values and defaults (models.EmbeddingProfile Literal values).
const (
	NormalizationL2   = "l2"
	NormalizationNone = "none"

	DistanceCosine = "cosine"
	DistanceL2     = "l2"
	DistanceDot    = "dot"

	DefaultNormalization = NormalizationL2
	DefaultDistance      = DistanceCosine

	// IndexBackend is the frozen progress projection backend name.
	IndexBackend = "sqlite_blob_numpy_exact"

	CodeProfileConflict = "EMBEDDING_PROFILE_CONFLICT"
)

// EmbeddingProfile mirrors models.EmbeddingProfile (frozen dataclass).
type EmbeddingProfile struct {
	ProfileID         string
	Model             string
	ModelRevision     string
	TokenizerRevision string
	Dimensions        int64
	Normalization     string
	Distance          string
}

// NewProfile mirrors EmbeddingProfile(...) including __post_init__ validation.
func NewProfile(profileID, model, modelRevision, tokenizerRevision string, dimensions int64,
	normalization, distance string) (EmbeddingProfile, error) {
	profile := EmbeddingProfile{ProfileID: profileID, Model: model, ModelRevision: modelRevision,
		TokenizerRevision: tokenizerRevision, Dimensions: dimensions,
		Normalization: normalization, Distance: distance}
	if err := ValidateProfile(profile); err != nil {
		return EmbeddingProfile{}, err
	}
	return profile, nil
}

// NewProfileDefaults is NewProfile with the dataclass defaults l2/cosine.
func NewProfileDefaults(profileID, model, modelRevision, tokenizerRevision string, dimensions int64) (EmbeddingProfile, error) {
	return NewProfile(profileID, model, modelRevision, tokenizerRevision, dimensions,
		DefaultNormalization, DefaultDistance)
}

// ValidateProfileID mirrors _PROFILE_ID.fullmatch: "emb_" followed by at least one
// of [a-z0-9_.-]. Exactly fullmatch (a trailing newline/space is rejected).
func ValidateProfileID(profileID string) error {
	if !validProfileID(profileID) {
		return fmt.Errorf("invalid embedding profile_id")
	}
	return nil
}

func validProfileID(profileID string) bool {
	const prefix = "emb_"
	if !strings.HasPrefix(profileID, prefix) || len(profileID) == len(prefix) {
		return false
	}
	for i := len(prefix); i < len(profileID); i++ {
		c := profileID[i]
		switch {
		case c >= 'a' && c <= 'z', c >= '0' && c <= '9', c == '.', c == '_', c == '-':
		default:
			return false
		}
	}
	return true
}

// ValidateProfile mirrors EmbeddingProfile.__post_init__ in owner order: profile_id,
// then the required model/revisions, dimensions and the normalization/distance
// enum. The same ValueError texts are returned as plain errors.
func ValidateProfile(p EmbeddingProfile) error {
	if !validProfileID(p.ProfileID) {
		return fmt.Errorf("invalid embedding profile_id")
	}
	if p.Model == "" || p.ModelRevision == "" || p.TokenizerRevision == "" {
		return fmt.Errorf("model and immutable revisions are required")
	}
	if p.Dimensions < 1 {
		return fmt.Errorf("embedding dimensions must be positive")
	}
	if !validNormalization(p.Normalization) || !validDistance(p.Distance) {
		return fmt.Errorf("unsupported embedding normalization or distance")
	}
	return nil
}

func validNormalization(v string) bool { return v == NormalizationL2 || v == NormalizationNone }

func validDistance(v string) bool {
	return v == DistanceCosine || v == DistanceL2 || v == DistanceDot
}

// DeriveID mirrors EmbeddingProfile.derive_id with the dataclass defaults l2/cosine.
func DeriveID(model, modelRevision, tokenizerRevision string, dimensions int64) string {
	return DeriveIDOptions(model, modelRevision, tokenizerRevision, dimensions,
		DefaultNormalization, DefaultDistance)
}

// DeriveIDOptions mirrors derive_id: json.dumps([model, model_revision,
// tokenizer_revision, dimensions, normalization, distance], ensure_ascii=False,
// separators=(",",":")) → UTF-8 → SHA-256 → "emb_" + first 20 hex characters.
// It performs no validation, exactly like the owner.
func DeriveIDOptions(model, modelRevision, tokenizerRevision string, dimensions int64, normalization, distance string) string {
	payload, err := canon.CanonicalJSON([]any{model, modelRevision, tokenizerRevision, dimensions, normalization, distance})
	if err != nil {
		// Only unsupported values (NaN/Inf floats, channels) could fail, and the
		// owner's inputs are strings/int; keep the fallback explicit.
		panic(fmt.Sprintf("memoryprofile.DeriveIDOptions: %v", err))
	}
	sum := sha256.Sum256(payload)
	return "emb_" + hex.EncodeToString(sum[:])[:20]
}

// ToDict mirrors profile.to_dict content (Go maps carry no insertion order; use
// View for the ordered projection).
func (p EmbeddingProfile) ToDict() map[string]any {
	return map[string]any{
		"profile_id": p.ProfileID, "model": p.Model, "model_revision": p.ModelRevision,
		"tokenizer_revision": p.TokenizerRevision, "dimensions": p.Dimensions,
		"normalization": p.Normalization, "distance": p.Distance,
	}
}

// ProfileView is the insertion-ordered to_dict projection (Python dict order), so
// json.Marshal(view) reproduces json.dumps(profile.to_dict(), ensure_ascii=False,
// separators=(",",":")).
type ProfileView struct {
	ProfileID         string `json:"profile_id"`
	Model             string `json:"model"`
	ModelRevision     string `json:"model_revision"`
	TokenizerRevision string `json:"tokenizer_revision"`
	Dimensions        int64  `json:"dimensions"`
	Normalization     string `json:"normalization"`
	Distance          string `json:"distance"`
}

// View returns the ordered to_dict projection.
func (p EmbeddingProfile) View() ProfileView {
	return ProfileView{ProfileID: p.ProfileID, Model: p.Model, ModelRevision: p.ModelRevision,
		TokenizerRevision: p.TokenizerRevision, Dimensions: p.Dimensions,
		Normalization: p.Normalization, Distance: p.Distance}
}

// DefinitionJSON mirrors the bytes register_profile stores:
// json.dumps(profile.to_dict(), ensure_ascii=False, sort_keys=True). The writer
// stores this string (immutability comparison happens on the parsed profile, not on
// these bytes).
func (p EmbeddingProfile) DefinitionJSON() string {
	return `{"dimensions": ` + fmt.Sprintf("%d", p.Dimensions) +
		`, "distance": ` + pyJSONString(p.Distance) +
		`, "model": ` + pyJSONString(p.Model) +
		`, "model_revision": ` + pyJSONString(p.ModelRevision) +
		`, "normalization": ` + pyJSONString(p.Normalization) +
		`, "profile_id": ` + pyJSONString(p.ProfileID) +
		`, "tokenizer_revision": ` + pyJSONString(p.TokenizerRevision) + `}`
}

// pyJSONString mirrors Python json.dumps(..., ensure_ascii=False) string escaping:
// quote/backslash, the five short control escapes, \u00xx for other C0 controls,
// raw UTF-8 otherwise (U+2028/9 stay raw, unlike encoding/json).
func pyJSONString(s string) string {
	var b strings.Builder
	b.WriteByte('"')
	for _, r := range s {
		switch r {
		case '"':
			b.WriteString(`\"`)
		case '\\':
			b.WriteString(`\\`)
		case '\b':
			b.WriteString(`\b`)
		case '\f':
			b.WriteString(`\f`)
		case '\n':
			b.WriteString(`\n`)
		case '\r':
			b.WriteString(`\r`)
		case '\t':
			b.WriteString(`\t`)
		default:
			if r < 0x20 {
				fmt.Fprintf(&b, `\u%04x`, r)
			} else {
				b.WriteRune(r)
			}
		}
	}
	b.WriteByte('"')
	return b.String()
}

func profilesEqual(a, b EmbeddingProfile) bool { return a == b }

// ProfileConflict mirrors errors.ProfileConflict (code, 409, message, empty
// details) using the shared MemoryError envelope from internal/memorylogic.
func ProfileConflict(message string) *memorylogic.Error {
	return &memorylogic.Error{StatusCode: 409, Code: CodeProfileConflict, Message: message,
		Retryable: false, Details: map[string]any{}}
}

// RegisterDecision mirrors repository.register_profile's pure immutability rule.
// existing is the profile row already loaded for p.ProfileID (nil when absent).
// Returns insert=true when the caller must INSERT; insert=false,nil means the
// definition is identical (idempotent no-op); a different definition is
// EMBEDDING_PROFILE_CONFLICT. The definition_json the writer should store is
// p.DefinitionJSON() (byte-pinned against the real SQLite row).
func RegisterDecision(existing *EmbeddingProfile, p EmbeddingProfile) (bool, error) {
	if existing == nil {
		return true, nil
	}
	if !profilesEqual(*existing, p) {
		return false, ProfileConflict("profile_id is already bound to a different immutable definition")
	}
	return false, nil
}

// EmbeddingRecord is the (memory_id, revision, content_sha256) key subset of a
// MemoryRecord / memory_embeddings row that profile_progress compares.
type EmbeddingRecord struct {
	MemoryID      string
	Revision      int64
	ContentSHA256 string
}

// MigrationProgress is the projection's migration counter dict.
type MigrationProgress struct {
	Total   int64 `json:"total"`
	Ready   int64 `json:"ready"`
	Pending int64 `json:"pending"`
}

// ProfileProgress is the ordered profile_progress projection: profile.to_dict()
// fields, then status, index_backend and migration.
type ProfileProgress struct {
	ProfileView
	Status       string            `json:"status"`
	IndexBackend string            `json:"index_backend"`
	Migration    MigrationProgress `json:"migration"`
}

// Progress mirrors repository.profile_progress: expected keys are the DEDUPED
// (memory_id, revision, content_sha256) of the caller's readable records; ready is
// the intersection with the DEDUPED keys present for this profile; total is the
// record COUNT; status is "ready" iff ready == total, else "backfilling".
func Progress(p EmbeddingProfile, records []EmbeddingRecord, readyKeys []EmbeddingRecord) ProfileProgress {
	expected := make(map[EmbeddingRecord]bool, len(records))
	for _, record := range records {
		expected[record] = true
	}
	readySet := make(map[EmbeddingRecord]bool, len(readyKeys))
	for _, key := range readyKeys {
		readySet[key] = true
	}
	var ready int64
	for key := range expected {
		if readySet[key] {
			ready++
		}
	}
	total := int64(len(records))
	status := "backfilling"
	if ready == total {
		status = "ready"
	}
	return ProfileProgress{ProfileView: p.View(), Status: status, IndexBackend: IndexBackend,
		Migration: MigrationProgress{Total: total, Ready: ready, Pending: total - ready}}
}

// ProfilesEnvelope is the /internal/v1/embedding-profiles response envelope
// (service.embedding_profiles always returns the adapter's single profile; the
// helper accepts the caller's list unchanged).
type ProfilesEnvelope struct {
	Profiles []ProfileProgress `json:"profiles"`
}

// Profiles builds the envelope.
func Profiles(views ...ProfileProgress) ProfilesEnvelope {
	if views == nil {
		views = []ProfileProgress{}
	}
	return ProfilesEnvelope{Profiles: views}
}

// ContentSHA256 mirrors models.content_sha256: sha256(NFC(normalize_text(text)))
// hex digest. normalize_text is reused from internal/memorylogic (same NFC tables),
// so the owner's ValueError texts surface unchanged.
func ContentSHA256(text string) (string, error) {
	normalized, err := memorylogic.NormalizeText(text)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256([]byte(normalized))
	return hex.EncodeToString(sum[:]), nil
}
