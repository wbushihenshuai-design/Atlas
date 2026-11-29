// Package artifactpreview is the Go port of the pure preview-descriptor and
// preview/download grant logic in services/documents/preview.py, complementing
// internal/artifactrev and internal/artifactstorage for the artifacts owner's
// preview/download routes (services/artifacts/router.py).
//
// Mirrored Python behaviour (every pinned value comes from running the REAL
// owner through testdata/probe_artifactpreview.py; see artifactpreview_test.go):
//
//   - models.py ArtifactRef.from_value / validate: the grant's binding input,
//     including the str()/int() coercions, the field read order (created_at
//     first), the ARTIFACT_REF_INVALID messages and the "Invalid ArtifactRef: …"
//     wrapper texts.
//   - preview.py _assert_previewable (DOCX/PPTX/XLSX/PDF allowlist; HTML/SVG and
//     every other media type are download-only), _b64encode/_b64decode (Python's
//     URL-safe alphabet with ignored non-alphabet characters, appended padding
//     and the Incorrect-padding errors), PreviewAuthorizer.__init__/issue/
//     authorize (HMAC-SHA256 token, canonical `json.dumps(sort_keys=True,
//     separators=(",",":"), ensure_ascii=True)` claims, TTL window checks,
//     binding comparison, single-use nonce store), and preview_descriptor().
//   - The token payload is byte-for-byte reproducible: canonical claim JSON,
//     unpadded URL-safe base64 and the HMAC signature are pinned against tokens
//     the real authorizer produced (clock and nonce are injected, exactly like
//     Python's `clock`/nonce_store seams).
//
// Structured error codes and messages mirror services/documents/errors.py
// DocumentError/PreviewAuthorizationError (ARTIFACT_REF_INVALID,
// PREVIEW_MEDIA_TYPE_UNSUPPORTED, PREVIEW_GRANT_INVALID, PREVIEW_TOKEN_INVALID,
// PREVIEW_BINDING_MISMATCH, PREVIEW_TOKEN_EXPIRED, PREVIEW_NONCE_REPLAYED). The
// Error type is internal/artifactrev's struct (single source of truth, as in
// internal/artifactstorage); details are unused by this owner.
//
// NOT duplicated (deliberate): ETag/If-Match/revision/comparison logic, path
// normalization/descendant rules and the workspace-file projections stay in
// internal/artifactrev; the artifact row → ArtifactRef DTO projection and blob
// integrity/quota/size guards stay in internal/artifactstorage (ArtifactRow,
// ArtifactRefDTO are reused here). Host storage reads, byte sniffing
// (services/documents/security.py), signing configuration and the HTTP status
// mapping (_ERROR_STATUS in services/artifacts/router.py) stay with the Python
// owners; this package is side-effect free apart from the in-memory nonce store.
//
// Known divergences (documented, not silently "fixed"):
//   - Only scalars (str/int/bool/float/None) are str()/int()-coerced in
//     RefFromValue. Python would also str()-coerce a list/dict to its repr; such
//     inputs yield ARTIFACT_REF_INVALID here (containers are never valid ref
//     fields).
//   - int() results beyond int64 are clamped to MaxInt64/MinInt64 (Python ints
//     are arbitrary precision). Validation and the TTL subtraction use big.Int so
//     the clamped outcomes match the exact Python decisions.
//   - RefFromValue accepts a Ref or a map[string]any (the `_artifact_ref` DTO
//     shape); artifacts table rows are accepted via RefFromRow (reusing
//     artifactstorage.ArtifactRefDTO). Arbitrary Python objects with attributes
//     have no Go analogue and yield the pinned ARTIFACT_REF_INVALID text.
//   - preview_descriptor projects `sheets` from a dict as SORTED keys: Python
//     dicts keep insertion order, which a Go map cannot represent.
//   - The descriptor returns (map, error) so an unhashable `kind` (list/dict)
//     raises the pinned Python TypeError instead of being silently treated as
//     non-Office.
//   - Claims are decoded with json.Decoder.UseNumber so JSON `3` and `3.0`
//     remain distinguishable exactly like Python's int/float split (Python
//     json.loads accepts NaN/Infinity literals; Go's decoder rejects them).
//   - The process-local nonce store is the port of _SingleUseNonces (prune by
//     expiry, replay detection); a shared atomic store for replicas remains a
//     deployment concern, as documented in Python.
package artifactpreview

import (
	"bytes"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"math/big"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"
	"unicode/utf16"
	"unicode/utf8"

	"atlas/internal/artifactrev"
	"atlas/internal/artifactstorage"
)

// Error is internal/artifactrev's structured contract error (single source of
// truth), carrying the documents owner's codes for the preview surface.
type Error = artifactrev.Error

// Document/artifacts MIME constants (services/documents/security.py).
const (
	DocxMime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
	PptxMime = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
	XlsxMime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
	PdfMime  = "application/pdf"
)

// Grant constants mirror services/documents/preview.py.
const (
	DefaultAudience = "atlas.documents.preview"
	DefaultTTL      = 300
	MinTTL          = 1
	MaxTTL          = 3600
	MinSecretBytes  = 32
	MaxTokenRunes   = 8192

	// PurposePreview grants inline preview (Office/PDF only); PurposeDownload is
	// the attachment grant and is not media-gated.
	PurposePreview  = "preview"
	PurposeDownload = "download"

	// AuthorizationNote is the descriptor's fixed authorization string.
	AuthorizationNote = "signed_expiring_single_use_grant_required"
)

var (
	artifactIDRE  = regexp.MustCompile(`^art_[0-9a-f-]{36}$`)
	sha256RE      = regexp.MustCompile(`^[0-9a-f]{64}$`)
	workspaceIDRE = regexp.MustCompile(`^ws_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	runIDRE       = regexp.MustCompile(`^run_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	mediaTypeRE   = regexp.MustCompile(`^[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+$`)

	supportedMimes = map[string]struct{}{
		DocxMime: {}, PptxMime: {}, XlsxMime: {}, PdfMime: {},
	}
	grantPurposes = map[string]struct{}{PurposePreview: {}, PurposeDownload: {}}
	officeKinds   = map[string]struct{}{"docx": {}, "pptx": {}, "xlsx": {}}
)

// Ref mirrors services/documents/models.py ArtifactRef: the frozen ArtifactRef
// contract adapted from a mapping or storage object.
type Ref struct {
	ArtifactID     string
	WorkspaceID    string
	URI            string
	MediaType      string
	SizeBytes      int64
	SHA256         string
	Revision       int64
	CreatedByRunID string
	CreatedAt      string
}

// ToDict mirrors ArtifactRef.to_dict (field order is semantic only; Go maps are
// unordered, JSON object equality is what matters).
func (r Ref) ToDict() map[string]any {
	return map[string]any{
		"artifact_id": r.ArtifactID, "workspace_id": r.WorkspaceID, "uri": r.URI,
		"media_type": r.MediaType, "size_bytes": r.SizeBytes, "sha256": r.SHA256,
		"revision": r.Revision, "created_by_run_id": r.CreatedByRunID,
		"created_at": r.CreatedAt,
	}
}

func refInvalid(message string) error {
	return &Error{Code: "ARTIFACT_REF_INVALID", Message: message}
}

func refInvalidWrapped(reason string) error {
	return refInvalid("Invalid ArtifactRef: " + reason)
}

// RefFromValue mirrors ArtifactRef.from_value: a Ref is validated as-is; a
// map[string]any is str()/int()-coerced in the owner's field read order
// (created_at first, then artifact_id, workspace_id, uri, media_type,
// size_bytes, sha256, revision, created_by_run_id) and then validated. Missing
// map keys mirror Python's KeyError repr, wrong scalars mirror the str()/int()
// TypeError/ValueError texts (see package docs for the container divergence).
func RefFromValue(value any) (Ref, error) {
	switch v := value.(type) {
	case Ref:
		if err := v.Validate(); err != nil {
			return Ref{}, err
		}
		return v, nil
	case map[string]any:
		return refFromMap(v)
	default:
		// Python: getattr(value, "created_at") → AttributeError, wrapped.
		return Ref{}, refInvalidWrapped(fmt.Sprintf("'%s' object has no attribute 'created_at'",
			pyTypeName(value)))
	}
}

// RefFromRow builds a Ref from an artifacts table row, reusing
// internal/artifactstorage's ArtifactRefDTO projection (the exact dict the
// artifacts owner feeds to ArtifactRef.from_value) instead of re-deriving it.
func RefFromRow(row artifactstorage.ArtifactRow) (Ref, error) {
	return RefFromMap(artifactstorage.ArtifactRefDTO(row))
}

// RefFromMap coerces and validates the artifact DTO mapping.
func RefFromMap(m map[string]any) (Ref, error) {
	return refFromMap(m)
}

func refFromMap(m map[string]any) (Ref, error) {
	field := func(name string) (any, error) {
		v, ok := m[name]
		if !ok {
			// Python KeyError(name) renders as repr(name): 'created_at'
			return nil, refInvalidWrapped("'" + name + "'")
		}
		return v, nil
	}
	createdAtRaw, err := field("created_at")
	if err != nil {
		return Ref{}, err
	}
	createdAt, err := pyStr(createdAtRaw)
	if err != nil {
		return Ref{}, err
	}
	artifactID, err := pyStrField(field, "artifact_id")
	if err != nil {
		return Ref{}, err
	}
	workspaceID, err := pyStrField(field, "workspace_id")
	if err != nil {
		return Ref{}, err
	}
	uri, err := pyStrField(field, "uri")
	if err != nil {
		return Ref{}, err
	}
	mediaType, err := pyStrField(field, "media_type")
	if err != nil {
		return Ref{}, err
	}
	sizeRaw, err := field("size_bytes")
	if err != nil {
		return Ref{}, err
	}
	sizeBytes, err := pyInt(sizeRaw)
	if err != nil {
		return Ref{}, err
	}
	sha256Value, err := pyStrField(field, "sha256")
	if err != nil {
		return Ref{}, err
	}
	revisionRaw, err := field("revision")
	if err != nil {
		return Ref{}, err
	}
	revision, err := pyInt(revisionRaw)
	if err != nil {
		return Ref{}, err
	}
	createdByRunID, err := pyStrField(field, "created_by_run_id")
	if err != nil {
		return Ref{}, err
	}
	ref := Ref{
		ArtifactID: artifactID, WorkspaceID: workspaceID, URI: uri, MediaType: mediaType,
		SizeBytes: sizeBytes, SHA256: sha256Value, Revision: revision,
		CreatedByRunID: createdByRunID, CreatedAt: createdAt,
	}
	if err := ref.Validate(); err != nil {
		return Ref{}, err
	}
	return ref, nil
}

func pyStrField(field func(string) (any, error), name string) (string, error) {
	raw, err := field(name)
	if err != nil {
		return "", err
	}
	return pyStr(raw)
}

// Validate mirrors ArtifactRef.validate: same check order, messages and
// ARTIFACT_REF_INVALID code.
func (r Ref) Validate() error {
	if !artifactIDRE.MatchString(r.ArtifactID) {
		return refInvalid("Invalid artifact_id")
	}
	if r.URI != "artifact://"+r.ArtifactID {
		return refInvalid("Artifact URI does not match artifact_id")
	}
	if !workspaceIDRE.MatchString(r.WorkspaceID) || !runIDRE.MatchString(r.CreatedByRunID) {
		return refInvalid("Workspace/run identity is invalid")
	}
	if !sha256RE.MatchString(r.SHA256) {
		return refInvalid("Artifact sha256 must be lowercase hex")
	}
	if r.SizeBytes < 0 || r.Revision < 1 || !mediaTypeRE.MatchString(r.MediaType) {
		return refInvalid("Invalid ArtifactRef metadata")
	}
	if r.CreatedAt == "" {
		return refInvalid("Artifact created_at is required")
	}
	return nil
}

// IsPreviewable reports whether the media type is in the DOCX/PPTX/XLSX/PDF
// allowlist (G0 #5: HTML/SVG and everything else is download-only).
func IsPreviewable(mediaType string) bool {
	_, ok := supportedMimes[mediaType]
	return ok
}

// AssertPreviewable mirrors _assert_previewable.
func AssertPreviewable(ref Ref) error {
	if !IsPreviewable(ref.MediaType) {
		return &Error{Code: "PREVIEW_MEDIA_TYPE_UNSUPPORTED",
			Message: "This media type is download-only; preview grants are limited to DOCX/PPTX/XLSX/PDF"}
	}
	return nil
}

// Descriptor mirrors preview_descriptor(): safe metadata only. Authorization is a
// separate operation, and the descriptor never carries bytes or host paths.
// Returns an error only for the unhashable-kind TypeError Python raises.
func Descriptor(ref Ref, validation map[string]any) (map[string]any, error) {
	kind := validation["kind"]
	requiresLibreOffice, err := kindInOfficeSet(kind)
	if err != nil {
		return nil, err
	}
	sheets, err := pythonListOrEmpty(validation["sheets"])
	if err != nil {
		return nil, err
	}
	return map[string]any{
		"artifact_id":  ref.ArtifactID,
		"workspace_id": ref.WorkspaceID,
		"media_type":   ref.MediaType,
		"sha256":       ref.SHA256,
		"revision":     ref.Revision,
		"size_bytes":   ref.SizeBytes,
		"kind":         kind,
		"page_count":   validation["page_count"],
		"slide_count":  validation["slide_count"],
		"sheets":       sheets,
		"requires_libreoffice_for_visual_preview": requiresLibreOffice,
		"authorization": AuthorizationNote,
	}, nil
}

// kindInOfficeSet mirrors `kind in {"docx", "pptx", "xlsx"}`: Python raises
// TypeError for unhashable kinds (list/dict); scalars simply miss the set.
func kindInOfficeSet(kind any) (bool, error) {
	switch v := kind.(type) {
	case string:
		_, ok := officeKinds[v]
		return ok, nil
	case nil:
		return false, nil
	case []any:
		return false, fmt.Errorf("TypeError: unhashable type: 'list'")
	case map[string]any:
		return false, fmt.Errorf("TypeError: unhashable type: 'dict'")
	case float64:
		// Python's json decoder yields int for integral numbers; 5 is hashable
		// and simply misses the office-kind set.
		return false, nil
	default:
		return false, nil
	}
}

// pythonListOrEmpty mirrors `list(value.get("sheets") or [])`: falsy → empty
// list, strings iterate by code point, lists are copied, dicts contribute their
// keys (sorted — see package docs), other values raise TypeError.
func pythonListOrEmpty(value any) ([]any, error) {
	if !pyTruthy(value) {
		return []any{}, nil
	}
	switch v := value.(type) {
	case []any:
		return append([]any{}, v...), nil
	case string:
		runes := []rune(v)
		out := make([]any, 0, len(runes))
		for _, r := range runes {
			out = append(out, string(r))
		}
		return out, nil
	case map[string]any:
		keys := make([]string, 0, len(v))
		for k := range v {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		out := make([]any, 0, len(keys))
		for _, k := range keys {
			out = append(out, k)
		}
		return out, nil
	default:
		return nil, fmt.Errorf("TypeError: '%s' object is not iterable", pyTypeName(value))
	}
}

// SingleUseNonces mirrors _SingleUseNonces: a process-local replay guard that
// prunes entries whose expiry is not in the future before consuming a nonce.
type SingleUseNonces struct {
	mu    sync.Mutex
	items map[string]int64
}

// NewSingleUseNonces returns an empty store.
func NewSingleUseNonces() *SingleUseNonces {
	return &SingleUseNonces{items: map[string]int64{}}
}

// Consume records nonce→expiresAt or raises PREVIEW_NONCE_REPLAYED.
func (s *SingleUseNonces) Consume(nonce string, expiresAt, now int64) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	pruned := make(map[string]int64, len(s.items))
	for key, expiry := range s.items {
		if expiry > now {
			pruned[key] = expiry
		}
	}
	s.items = pruned
	if _, seen := s.items[nonce]; seen {
		return &Error{Code: "PREVIEW_NONCE_REPLAYED", Message: "Preview token was already used"}
	}
	s.items[nonce] = expiresAt
	return nil
}

// Option configures an Authorizer (Python's keyword-only constructor seams).
type Option func(*Authorizer)

// WithClock injects the wall clock in float seconds (Python clock=time.time).
func WithClock(clock func() float64) Option {
	return func(a *Authorizer) { a.clock = clock }
}

// WithAudience overrides the token audience.
func WithAudience(audience string) Option {
	return func(a *Authorizer) { a.audience = audience }
}

// WithNonceSource injects the nonce generator (Python secrets.token_urlsafe(18)).
func WithNonceSource(nonce func() string) Option {
	return func(a *Authorizer) { a.noncesSource = nonce }
}

// WithNonceStore injects a shared nonce store (Python nonce_store=...).
func WithNonceStore(store *SingleUseNonces) Option {
	return func(a *Authorizer) { a.store = store }
}

// Authorizer mirrors PreviewAuthorizer: HMAC-SHA256 signed, expiring, single-use
// grants; no public URL and no unauthenticated download is created.
type Authorizer struct {
	secret       []byte
	ttlSeconds   int64
	audience     string
	clock        func() float64
	noncesSource func() string
	store        *SingleUseNonces
}

// New mirrors PreviewAuthorizer.__init__ including its plain ValueError guards
// (a secret of at least 32 bytes, a TTL within [1, 3600]).
func New(secret []byte, ttlSeconds int, opts ...Option) (*Authorizer, error) {
	if len(secret) < MinSecretBytes {
		return nil, fmt.Errorf("Preview signing secret must contain at least 32 random bytes")
	}
	if ttlSeconds < MinTTL || ttlSeconds > MaxTTL {
		return nil, fmt.Errorf("Preview TTL must be between 1 and 3600 seconds")
	}
	a := &Authorizer{
		secret:       append([]byte{}, secret...),
		ttlSeconds:   int64(ttlSeconds),
		audience:     DefaultAudience,
		clock:        func() float64 { return float64(time.Now().UnixNano()) / 1e9 },
		noncesSource: randomNonce,
		store:        NewSingleUseNonces(),
	}
	for _, opt := range opts {
		opt(a)
	}
	return a, nil
}

// TTLSeconds exposes the configured TTL.
func (a *Authorizer) TTLSeconds() int64 { return a.ttlSeconds }

// Audience exposes the configured audience.
func (a *Authorizer) Audience() string { return a.audience }

// Issue mirrors PreviewAuthorizer.issue: purpose validation, the preview media
// gate, the principal requirement and the signed grant. purpose defaults to
// "preview" exactly like the Python keyword default.
func (a *Authorizer) Issue(ref Ref, principalID string, purpose ...string) (map[string]any, error) {
	grantPurpose, err := resolvePurpose(purpose)
	if err != nil {
		return nil, err
	}
	if grantPurpose == PurposePreview {
		if err := AssertPreviewable(ref); err != nil {
			return nil, err
		}
	}
	if principalID == "" {
		return nil, &Error{Code: "PREVIEW_GRANT_INVALID",
			Message: "A principal and a valid purpose are required"}
	}
	now := int64(a.clock())
	expiresAt := now + a.ttlSeconds
	claims := a.claimValues(ref, principalID, grantPurpose, now, expiresAt, a.noncesSource())
	encoded := encodeBase64URL(marshalClaims(claims))
	token := encoded + "." + a.signature(encoded)
	return map[string]any{
		"token":      token,
		"token_type": "Bearer",
		"expires_at": expiresAt,
		"expires_in": a.ttlSeconds,
		"audience":   a.audience,
		"purpose":    grantPurpose,
	}, nil
}

// Authorize mirrors PreviewAuthorizer.authorize. The order of checks is part of
// the contract: purpose, preview media gate, token syntax, signature, claims
// decode, claim key set, binding, timestamps/TTL, nonce, then single-use
// consumption.
func (a *Authorizer) Authorize(token string, ref Ref, principalID string, purpose ...string) (map[string]any, error) {
	grantPurpose, err := resolvePurpose(purpose)
	if err != nil {
		return nil, err
	}
	if grantPurpose == PurposePreview {
		if err := AssertPreviewable(ref); err != nil {
			return nil, err
		}
	}
	if utf8.RuneCountInString(token) > MaxTokenRunes {
		return nil, malformedToken()
	}
	parts := strings.Split(token, ".")
	if len(parts) != 2 {
		return nil, malformedToken()
	}
	encoded, signature := parts[0], parts[1]
	if !isASCII(encoded) {
		// Python: self._signature(encoded) → payload.encode("ascii") raises
		// UnicodeEncodeError (an uncaught ValueError subclass).
		return nil, &unicodeEncodeError{value: encoded}
	}
	if !isASCII(signature) {
		// Python: hmac.compare_digest(str, str) raises TypeError here.
		return nil, fmt.Errorf("TypeError: comparing strings with non-ASCII characters is not supported")
	}
	if !hmac.Equal([]byte(signature), []byte(a.signature(encoded))) {
		return nil, &Error{Code: "PREVIEW_TOKEN_INVALID",
			Message: "Preview token signature is invalid"}
	}
	claimsJSON, err := decodeBase64URL(encoded)
	if err != nil {
		return nil, malformedToken()
	}
	if !utf8.Valid(claimsJSON) {
		return nil, malformedClaims()
	}
	decoded, err := decodeClaims(claimsJSON)
	if err != nil {
		return nil, malformedClaims()
	}
	claims, isObject := decoded.(map[string]any)
	if !isObject {
		// Python: `not isinstance(claims, dict)` → "Unexpected preview claims".
		return nil, unexpectedClaims()
	}
	expectedKeys := []string{
		"artifact_id", "revision", "workspace_id", "principal_id", "purpose",
		"audience", "sha256", "iat", "exp", "nonce",
	}
	if len(claims) != len(expectedKeys) {
		return nil, unexpectedClaims()
	}
	for _, key := range expectedKeys {
		if _, ok := claims[key]; !ok {
			return nil, unexpectedClaims()
		}
	}
	bindings := []struct {
		key   string
		value string
	}{
		{"artifact_id", ref.ArtifactID},
		{"workspace_id", ref.WorkspaceID},
		{"principal_id", principalID},
		{"purpose", grantPurpose},
		{"audience", a.audience},
		{"sha256", ref.SHA256},
	}
	for _, binding := range bindings {
		claimValue, ok := claims[binding.key].(string)
		if !ok || claimValue != binding.value {
			return nil, bindingMismatch()
		}
	}
	revision, ok := pyNumber(claims["revision"])
	if !ok || revision != float64(ref.Revision) {
		return nil, bindingMismatch()
	}
	iat, ok := claimInt(claims["iat"])
	if !ok {
		return nil, invalidTimestamps()
	}
	exp, ok := claimInt(claims["exp"])
	if !ok {
		return nil, invalidTimestamps()
	}
	now := int64(a.clock())
	if exp <= now || iat > now+30 || exp <= iat {
		return nil, &Error{Code: "PREVIEW_TOKEN_EXPIRED",
			Message: "Preview token is expired or not yet valid"}
	}
	diff := new(big.Int).Sub(big.NewInt(exp), big.NewInt(iat))
	if diff.Cmp(big.NewInt(a.ttlSeconds)) > 0 {
		return nil, &Error{Code: "PREVIEW_TOKEN_INVALID",
			Message: "Preview token exceeds configured TTL"}
	}
	nonce, ok := claims["nonce"].(string)
	if !ok || nonce == "" {
		return nil, &Error{Code: "PREVIEW_TOKEN_INVALID", Message: "Preview nonce is missing"}
	}
	if err := a.store.Consume(nonce, exp, now); err != nil {
		return nil, err
	}
	return claims, nil
}

func (a *Authorizer) signature(payload string) string {
	mac := hmac.New(sha256.New, a.secret)
	mac.Write([]byte(payload))
	return encodeBase64URL(mac.Sum(nil))
}

// claimsOrder is the grant's claim set. marshalClaims emits it in the canonical
// form Python produces with json.dumps(..., sort_keys=True,
// separators=(",", ":"), ensure_ascii=True).
type claimsOrder struct {
	artifactID  string
	audience    string
	revision    int64
	principalID string
	purpose     string
	sha256      string
	workspaceID string
	iat         int64
	exp         int64
	nonce       string
}

func (a *Authorizer) claimValues(ref Ref, principalID, purpose string, now, expiresAt int64,
	nonce string) claimsOrder {
	return claimsOrder{
		artifactID: ref.ArtifactID, audience: a.audience, revision: ref.Revision,
		principalID: principalID, purpose: purpose, sha256: ref.SHA256,
		workspaceID: ref.WorkspaceID, iat: now, exp: expiresAt, nonce: nonce,
	}
}

// marshalClaims emits the canonical claims JSON: keys sorted
// (artifact_id, audience, exp, iat, nonce, principal_id, purpose, revision,
// sha256, workspace_id), separators (",", ":"), ensure_ascii=True.
func marshalClaims(c claimsOrder) []byte {
	var b strings.Builder
	b.WriteString(`{"artifact_id":`)
	writeJSONString(&b, c.artifactID)
	b.WriteString(`,"audience":`)
	writeJSONString(&b, c.audience)
	b.WriteString(`,"exp":`)
	b.WriteString(strconv.FormatInt(c.exp, 10))
	b.WriteString(`,"iat":`)
	b.WriteString(strconv.FormatInt(c.iat, 10))
	b.WriteString(`,"nonce":`)
	writeJSONString(&b, c.nonce)
	b.WriteString(`,"principal_id":`)
	writeJSONString(&b, c.principalID)
	b.WriteString(`,"purpose":`)
	writeJSONString(&b, c.purpose)
	b.WriteString(`,"revision":`)
	b.WriteString(strconv.FormatInt(c.revision, 10))
	b.WriteString(`,"sha256":`)
	writeJSONString(&b, c.sha256)
	b.WriteString(`,"workspace_id":`)
	writeJSONString(&b, c.workspaceID)
	b.WriteString(`}`)
	return []byte(b.String())
}

// writeJSONString mirrors CPython's C JSON string encoder with ensure_ascii=True:
// " and \ escaped, \b \f \n \r \t short escapes, everything outside 0x20..0x7e
// (including DEL) as lowercase \uXXXX, non-BMP as a lowercase surrogate pair.
func writeJSONString(b *strings.Builder, s string) {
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
			if r >= 0x20 && r <= 0x7e {
				b.WriteRune(r)
				continue
			}
			if r <= 0xffff {
				fmt.Fprintf(b, `\u%04x`, r)
				continue
			}
			high, low := utf16.EncodeRune(r)
			fmt.Fprintf(b, `\u%04x\u%04x`, high, low)
		}
	}
	b.WriteByte('"')
}

// encodeBase64URL mirrors _b64encode: URL-safe base64 without "=" padding.
func encodeBase64URL(data []byte) string {
	return base64.RawURLEncoding.EncodeToString(data)
}

// decodeBase64URL mirrors _b64decode: lenient binascii semantics (non-alphabet
// characters are discarded, missing padding is appended, characters after the
// first padding run are ignored, data-character counts of 1 mod 4 and
// incomplete padding are errors). Non-ASCII input is rejected (Python's
// url-safe decoder encodes the str to ASCII first).
func decodeBase64URL(value string) ([]byte, error) {
	if !isASCII(value) {
		return nil, errNonASCII
	}
	padded := value + strings.Repeat("=", (4-len(value)%4)%4)
	out := make([]byte, 0, len(padded)/4*3)
	var quad [4]byte
	quadPos, padding := 0, 0
	for i := 0; i < len(padded); i++ {
		ch := padded[i]
		if padding > 0 && ch != '=' {
			continue // Python ignores everything after the padding run starts
		}
		if ch == '=' {
			if quadPos == 1 {
				return nil, errPadding
			}
			padding++
			continue
		}
		v, ok := base64Value(ch)
		if !ok {
			continue // discarded like binascii's non-strict mode
		}
		quad[quadPos] = v
		quadPos++
		if quadPos == 4 {
			out = append(out, quad[0]<<2|quad[1]>>4, quad[1]<<4|quad[2]>>2, quad[2]<<6|quad[3])
			quadPos = 0
		}
	}
	switch quadPos {
	case 0:
		return out, nil
	case 1:
		return nil, errPadding
	case 2:
		if padding < 2 {
			return nil, errPadding
		}
		out = append(out, quad[0]<<2|quad[1]>>4)
	case 3:
		if padding < 1 {
			return nil, errPadding
		}
		out = append(out, quad[0]<<2|quad[1]>>4, quad[1]<<4|quad[2]>>2)
	}
	return out, nil
}

func base64Value(ch byte) (byte, bool) {
	switch {
	case ch >= 'A' && ch <= 'Z':
		return ch - 'A', true
	case ch >= 'a' && ch <= 'z':
		return ch - 'a' + 26, true
	case ch >= '0' && ch <= '9':
		return ch - '0' + 52, true
	case ch == '-' || ch == '+':
		return 62, true
	case ch == '_' || ch == '/':
		return 63, true
	}
	return 0, false
}

var (
	errNonASCII = fmt.Errorf("non-ASCII base64 input")
	errPadding  = fmt.Errorf("incorrect padding")
)

// decodeClaims mirrors `json.loads(b64decode(encoded).decode("utf-8"))` with
// numbers preserved lexically (UseNumber) so JSON ints and floats stay
// distinguishable, and trailing data rejected like json.loads. The decoded value
// is returned as-is: a non-object (e.g. a JSON list) is the caller's
// "Unexpected preview claims" branch, not a decode failure.
func decodeClaims(data []byte) (any, error) {
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return nil, err
	}
	if _, err := decoder.Token(); err != io.EOF {
		return nil, fmt.Errorf("trailing data")
	}
	if claims, ok := value.(map[string]any); ok {
		return normalizeClaims(claims), nil
	}
	return value, nil
}

// normalizeClaims converts json.Number values to the Python-equivalent int64 or
// float64 so callers see plain numbers (mirroring the dict json.loads returns).
func normalizeClaims(claims map[string]any) map[string]any {
	for key, value := range claims {
		number, ok := value.(json.Number)
		if !ok {
			continue
		}
		if intValue, ok := claimInt(number); ok && !numberIsFloat(number.String()) {
			claims[key] = intValue
			continue
		}
		if floatValue, err := number.Float64(); err == nil {
			claims[key] = floatValue
			continue
		}
		claims[key] = number.String()
	}
	return claims
}

// claimInt mirrors `isinstance(x, int)`: JSON integer literals and booleans
// qualify (Python bool is an int subclass); floats/strings/containers do not.
// Values beyond int64 are clamped (see package docs).
func claimInt(value any) (int64, bool) {
	switch v := value.(type) {
	case int64:
		return v, true
	case bool:
		if v {
			return 1, true
		}
		return 0, true
	case json.Number:
		if numberIsFloat(v.String()) {
			return 0, false
		}
		parsed, err := strconv.ParseInt(v.String(), 10, 64)
		if err != nil {
			if strings.HasPrefix(v.String(), "-") {
				return math.MinInt64, true
			}
			return math.MaxInt64, true
		}
		return parsed, true
	default:
		return 0, false
	}
}

// pyNumber mirrors Python numeric equality across int/float/bool: `3.0 == 3` and
// `True == 1` are both true.
func pyNumber(value any) (float64, bool) {
	switch v := value.(type) {
	case float64:
		return v, true
	case int64:
		return float64(v), true
	case bool:
		if v {
			return 1, true
		}
		return 0, true
	case json.Number:
		parsed, err := v.Float64()
		if err != nil {
			return 0, false
		}
		return parsed, true
	default:
		return 0, false
	}
}

func numberIsFloat(literal string) bool {
	return strings.ContainsAny(literal, ".eE")
}

// resolvePurpose mirrors the `purpose="preview"` default and the
// _GRANT_PURPOSES membership check.
func resolvePurpose(purpose []string) (string, error) {
	value := PurposePreview
	if len(purpose) > 0 {
		value = purpose[0]
	}
	if _, ok := grantPurposes[value]; !ok {
		return "", &Error{Code: "PREVIEW_GRANT_INVALID", Message: "Unknown grant purpose"}
	}
	return value, nil
}

func malformedToken() error {
	return &Error{Code: "PREVIEW_TOKEN_INVALID", Message: "Malformed preview token"}
}

func malformedClaims() error {
	return &Error{Code: "PREVIEW_TOKEN_INVALID", Message: "Malformed preview claims"}
}

func unexpectedClaims() error {
	return &Error{Code: "PREVIEW_TOKEN_INVALID", Message: "Unexpected preview claims"}
}

func invalidTimestamps() error {
	return &Error{Code: "PREVIEW_TOKEN_INVALID", Message: "Invalid preview token timestamps"}
}

func bindingMismatch() error {
	return &Error{Code: "PREVIEW_BINDING_MISMATCH", Message: "Preview token binding does not match"}
}

// unicodeEncodeError carries CPython's UnicodeEncodeError text for a non-ASCII
// base64 part (uncaught in Python, so a plain Go error here).
type unicodeEncodeError struct{ value string }

func (e *unicodeEncodeError) Error() string {
	for i, r := range e.value {
		if r <= 0x7f {
			continue
		}
		return fmt.Sprintf("UnicodeEncodeError: 'ascii' codec can't encode character '\\x%x' "+
			"in position %d: ordinal not in range(128)", r, i)
	}
	return "UnicodeEncodeError: 'ascii' codec can't encode characters: ordinal not in range(128)"
}

// randomNonce mirrors secrets.token_urlsafe(18): 18 random bytes, URL-safe
// base64, padding stripped. crypto/rand.Read never fails (it always fills the
// buffer), so there is no error branch to surface here.
func randomNonce() string {
	buf := make([]byte, 18)
	_, _ = rand.Read(buf)
	return encodeBase64URL(buf)
}

func isASCII(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] > 0x7f {
			return false
		}
	}
	return true
}

// pyStr mirrors str() for JSON-derived scalars (see package docs for containers).
func pyStr(value any) (string, error) {
	switch v := value.(type) {
	case string:
		return v, nil
	case bool:
		if v {
			return "True", nil
		}
		return "False", nil
	case nil:
		return "None", nil
	case float64:
		// JSON integral numbers are Python ints; non-integral (or huge) values
		// use Python's float repr. See package docs.
		if v == math.Trunc(v) && math.Abs(v) < 1e18 {
			return strconv.FormatInt(int64(v), 10), nil
		}
		return pyFloatStr(v), nil
	case int:
		return strconv.Itoa(v), nil
	case int64:
		return strconv.FormatInt(v, 10), nil
	default:
		return "", refInvalidWrapped(fmt.Sprintf("str() of %T is not supported", value))
	}
}

// pyFloatStr mirrors Python str(float) for non-integral values.
func pyFloatStr(v float64) string {
	switch {
	case math.IsNaN(v):
		return "nan"
	case math.IsInf(v, 1):
		return "inf"
	case math.IsInf(v, -1):
		return "-inf"
	}
	text := strconv.FormatFloat(v, 'g', -1, 64)
	if !strings.ContainsAny(text, ".eE") {
		text += ".0"
	}
	return text
}

// pyInt mirrors int() for JSON-derived scalars: bool → 1/0, floats truncate
// toward zero, strings use CPython's base-10 grammar (Unicode whitespace,
// optional sign, underscores between digits, Unicode Nd digits), and
// None/list/dict raise TypeError with the CPython text.
func pyInt(value any) (int64, error) {
	switch v := value.(type) {
	case int:
		return int64(v), nil
	case int64:
		return v, nil
	case bool:
		if v {
			return 1, nil
		}
		return 0, nil
	case float64:
		switch {
		case math.IsNaN(v):
			return 0, refInvalidWrapped("cannot convert float NaN to integer")
		case math.IsInf(v, 1):
			return 0, refInvalidWrapped("cannot convert float infinity to integer")
		case math.IsInf(v, -1):
			return 0, refInvalidWrapped("cannot convert float infinity to integer")
		}
		if v > float64(math.MaxInt64) {
			return math.MaxInt64, nil
		}
		if v < float64(math.MinInt64) {
			return math.MinInt64, nil
		}
		return int64(v), nil
	case string:
		parsed, ok := parsePythonInt(v)
		if !ok {
			return 0, refInvalidWrapped("invalid literal for int() with base 10: " + pyStrRepr(v))
		}
		return parsed, nil
	default:
		return 0, refInvalidWrapped(fmt.Sprintf(
			"int() argument must be a string, a bytes-like object or a real number, not '%s'",
			pyTypeName(value)))
	}
}

// parsePythonInt parses the CPython int(str) base-10 subset. Overflow clamps to
// +/-MaxInt64 (see package docs).
func parsePythonInt(s string) (int64, bool) {
	t := strings.TrimFunc(s, func(r rune) bool {
		return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f)
	})
	negative := false
	if t != "" && (t[0] == '+' || t[0] == '-') {
		negative = t[0] == '-'
		t = t[1:]
	}
	if t == "" {
		return 0, false
	}
	var value int64
	overflow := false
	prevDigit, sawDigit := false, false
	for _, r := range t {
		if r == '_' {
			if !prevDigit {
				return 0, false
			}
			prevDigit = false
			continue
		}
		digit, ok := unicodeDigitValue(r)
		if !ok {
			return 0, false
		}
		sawDigit, prevDigit = true, true
		if !overflow {
			if value > (math.MaxInt64-int64(digit))/10 {
				overflow = true
				value = math.MaxInt64
			} else {
				value = value*10 + int64(digit)
			}
		}
	}
	if !sawDigit || !prevDigit {
		return 0, false
	}
	if overflow {
		if negative {
			return math.MinInt64, true
		}
		return math.MaxInt64, true
	}
	if negative {
		value = -value
	}
	return value, true
}

// unicodeDigitValue returns the decimal value of a Unicode Nd rune.
func unicodeDigitValue(r rune) (int, bool) {
	if r >= '0' && r <= '9' {
		return int(r - '0'), true
	}
	if !unicode.IsDigit(r) {
		return 0, false
	}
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

// pyTruthy mirrors Python bool() for JSON-derived values.
func pyTruthy(value any) bool {
	switch v := value.(type) {
	case nil:
		return false
	case bool:
		return v
	case string:
		return v != ""
	case float64:
		return v != 0
	case []any:
		return len(v) > 0
	case map[string]any:
		return len(v) > 0
	default:
		return true
	}
}

// pyTypeName maps a JSON-derived Go value to the Python type name used in
// CPython exception text (integral float64 → "int": Python's json decoder).
func pyTypeName(value any) string {
	switch v := value.(type) {
	case nil:
		return "NoneType"
	case bool:
		return "bool"
	case string:
		return "str"
	case float64:
		if v == math.Trunc(v) {
			return "int"
		}
		return "float"
	case []any:
		return "list"
	case map[string]any:
		return "dict"
	default:
		return fmt.Sprintf("%T", v)
	}
}

// pyStrRepr mirrors CPython unicode_repr for the int() ValueError text.
func pyStrRepr(s string) string {
	quote := byte('\'')
	if strings.ContainsRune(s, '\'') && !strings.ContainsRune(s, '"') {
		quote = '"'
	}
	var b strings.Builder
	b.WriteByte(quote)
	for _, r := range s {
		switch {
		case r == rune(quote) || r == '\\':
			b.WriteByte('\\')
			b.WriteRune(r)
		case r == '\n':
			b.WriteString(`\n`)
		case r == '\r':
			b.WriteString(`\r`)
		case r == '\t':
			b.WriteString(`\t`)
		case !unicode.IsPrint(r):
			if r < 0x100 {
				fmt.Fprintf(&b, `\x%02x`, r)
			} else if r < 0x10000 {
				fmt.Fprintf(&b, `\u%04x`, r)
			} else {
				fmt.Fprintf(&b, `\U%08x`, r)
			}
		default:
			b.WriteRune(r)
		}
	}
	b.WriteByte(quote)
	return b.String()
}
