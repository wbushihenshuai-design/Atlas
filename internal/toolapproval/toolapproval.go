// Package toolapproval is the Go port of the pure tool approval-ref logic in
// services/tools/service.py: the action-hash/fingerprint binding (_action_hash,
// _fingerprint), single-approval reuse on issue (_issue_approval), the
// approval_required / APPROVAL_INVALID decision matrix (_check_approval), the
// approve/deny/status lifecycle (approve, deny, approval_status) and the
// pending/approved/consumed/denied projection shapes (_approval_projection).
//
// It is COMPLEMENTARY to internal/toolslogic, which already ports
// models._validate_approval_ref + ToolCall.__post_init__/from_dict (the
// contract-shape validation), service._approval_required and
// service._side_effecting. Nothing of that is repeated here: Call/Spec/Error,
// ParseRFC3339, PublicError and ApprovalRequired are imported from
// internal/toolslogic, and the canonical JSON encoder
// (json.dumps(ensure_ascii=False, sort_keys=True, separators=(",",":"))) is
// imported from internal/gatewaylogic rather than re-derived.
//
// What stays with the caller: the asyncio.Lock around execute/approve/deny, the
// process/sandbox/filesystem execution of the approved tool, HTTP routing,
// result_for's full ToolResult projection (call_id/run_id/timestamps/attempt),
// and the run side of the approval handshake. Store itself is pure in-memory
// state: it performs no I/O, and the clock plus the apr_ id generator are
// injected so every token is byte-reproducible.
//
// Structural errors mirror models.ToolError and router._ERROR_STATUS:
// UNAUTHENTICATED/VALIDATION_FAILED/FORBIDDEN come from toolslogic;
// NOT_FOUND → 404, APPROVAL_INVALID → 422, APPROVAL_REQUIRED → 500 (it is not
// an HTTP error in Python either: the router returns a 200 ToolResult whose
// status is "approval_required" and whose error code is APPROVAL_REQUIRED).
//
// Known divergences (documented, not silently "fixed"):
//   - Clock reads: Python calls datetime.now(timezone.utc) once for the expiry
//     base and again inside utc_now() for created_at. With a frozen injected
//     clock both reads return the same instant (the probe/pins rely on that);
//     with a real clock Go reports the same instant for both fields instead of
//     differing by microseconds.
//   - Call.Tool is map[string]string (as in toolslogic.FromDict, which drops
//     non-string tool values); Python hashes the raw dict, so a tool dict with a
//     non-string value would hash differently. Unreachable through the contract
//     (ToolSelectionModel name+version are strings); documented for honesty.
//   - _check_approval computes str(approval["approved_by"]).startswith("usr_")
//     and hashes approval["approval_id"] into a set. Go mirrors str() for scalars
//     and returns "" for containers; both are observably equivalent here because
//     no container repr starts with "usr_", and Python would raise TypeError on a
//     non-hashable approval_id (only reachable by forging a Call past
//     models._validate_approval_ref, which the probe does not do).
//   - The action hash is computed lazily, at the same point Python's `and` chain
//     reaches it (after the six-key set and the workspace match), so an invalid
//     ref fails closed as APPROVAL_INVALID even when the arguments could not be
//     serialized (pinned by check[unserializable_args]). When the ref IS fully
//     valid and the arguments still cannot be serialized, Python lets TypeError
//     escape execute() (an unhandled 500) while CheckApproval returns the encoder
//     error; both refuse to execute the tool.
//   - Record.Tool/Arguments are deep-copied on issue and on projection, like
//     copy.deepcopy in Python. Go maps are reference types, so copying is
//     load-bearing: a caller mutating the input arguments must not mutate the
//     stored approval binding.
//   - formatMillis mirrors isoformat(timespec="milliseconds") only for years
//     1..9999; Python raises ValueError outside that range, Go widens the year
//     field. Unreachable from injected TTLs.
package toolapproval

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"regexp"
	"strings"
	"time"

	"atlas/internal/gatewaylogic"
	"atlas/internal/toolslogic"
)

// Approval record statuses (service.py literals).
const (
	StatusPending  = "pending"
	StatusApproved = "approved"
	StatusDenied   = "denied"
	StatusConsumed = "consumed"
)

// Outcome statuses returned to the tool executor.
const (
	ResultApprovalRequired = "approval_required"
	ResultFailed           = "failed"
)

// Legacy text payloads (service.py verbatim).
const (
	TextApprovalRequired = "ERROR: 该工具调用需要真人审批"
	TextApprovalInvalid  = "ERROR: 审批无效、过期、已使用或动作已变化"
)

// approvalFields mirrors service._check_approval's local `fields` set and
// models._APPROVAL_FIELDS (the exact ApprovalRef key set).
var approvalFields = []string{
	"approval_id", "workspace_id", "action_sha256", "approved_by", "approved_at", "expires_at",
}

// userPrincipalRe mirrors service._USR_PATTERN (approve()'s human-only guard).
var userPrincipalRe = regexp.MustCompile(`^usr_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

// Outcome is the approval-relevant half of models.ToolResult as produced by
// result_for: status/text/error plus the effect envelope. The remaining
// ToolResult fields (call_id, run_id, started_at/finished_at, attempt,
// replayed, truncation) are caller state.
type Outcome struct {
	Status        string
	Text          string
	Error         *toolslogic.Error
	EffectOutcome string
	RetrySafe     bool
}

// Record is one server-side approval (service._approvals value).
// ApprovedBy/ApprovedAt are `any` so Python None is representable (nil).
type Record struct {
	ApprovalID   string
	WorkspaceID  string
	ActionSHA256 string
	Tool         map[string]any
	Arguments    map[string]any
	Status       string
	CreatedAt    string
	ExpiresAt    string
	ApprovedBy   any
	ApprovedAt   any
}

// Store mirrors the approval half of ToolService: _approvals plus
// _used_approvals. Map iteration order is preserved (Python dict order) so the
// pending-reuse scan returns the SAME record Python returns.
type Store struct {
	ttlSeconds int64
	now        func() time.Time
	newID      func(prefix string) string
	records    map[string]*Record
	order      []string
	used       map[string]struct{}
}

// NewStore mirrors ToolService.__init__'s approval state. ttlSeconds is
// approval_ttl_seconds (the "approval_ttl_seconds must be positive" ValueError is
// a plain error, not a contract code). now/newID may be nil for wall clock /
// crypto/rand UUIDv4; tests inject frozen values.
func NewStore(ttlSeconds int64, now func() time.Time, newID func(prefix string) string) (*Store, error) {
	if ttlSeconds < 1 {
		return nil, fmt.Errorf("approval_ttl_seconds must be positive")
	}
	if now == nil {
		now = func() time.Time { return time.Now().UTC() }
	}
	s := &Store{
		ttlSeconds: ttlSeconds, now: now, newID: newID,
		records: map[string]*Record{}, used: map[string]struct{}{},
	}
	if s.newID == nil {
		s.newID = defaultNewID
	}
	return s, nil
}

// defaultNewID mirrors models.new_id: "{prefix}_{uuid4}".
func defaultNewID(prefix string) string {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		// crypto/rand failure cannot be handled here; keep the id well-formed.
		return prefix + "_00000000-0000-0000-0000-000000000000"
	}
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	h := hex.EncodeToString(b[:])
	return fmt.Sprintf("%s_%s-%s-%s-%s-%s", prefix, h[0:8], h[8:12], h[12:16], h[16:20], h[20:32])
}

// ActionHash mirrors service._action_hash: SHA-256 over the canonical JSON of
// {"workspace_id","tool","arguments"}.
func ActionHash(call toolslogic.Call) (string, error) {
	return canonicalHash(map[string]any{
		"workspace_id": call.WorkspaceID,
		"tool":         toolMap(call.Tool),
		"arguments":    call.Arguments,
	})
}

// Fingerprint mirrors service._fingerprint: SHA-256 over the canonical JSON of
// {"run_id","workspace_id","tool","arguments"} (the idempotency binding).
func Fingerprint(call toolslogic.Call) (string, error) {
	return canonicalHash(map[string]any{
		"run_id":       call.RunID,
		"workspace_id": call.WorkspaceID,
		"tool":         toolMap(call.Tool),
		"arguments":    call.Arguments,
	})
}

func canonicalHash(value map[string]any) (string, error) {
	canonical, err := gatewaylogic.CanonicalJSON(value)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256([]byte(canonical))
	return hex.EncodeToString(sum[:]), nil
}

func toolMap(tool map[string]string) map[string]any {
	out := make(map[string]any, len(tool))
	for key, value := range tool {
		out[key] = value
	}
	return out
}

// Issue mirrors _issue_approval: reuse the first pending approval for the same
// workspace+action that has not expired (Python dict order), else create one.
// Returns the projection (8 keys for pending).
func (s *Store) Issue(call toolslogic.Call) (map[string]any, error) {
	actionSHA, err := ActionHash(call)
	if err != nil {
		return nil, err
	}
	now := s.now()
	for _, id := range s.order {
		record := s.records[id]
		if record.Status != StatusPending || record.WorkspaceID != call.WorkspaceID ||
			record.ActionSHA256 != actionSHA {
			continue
		}
		expiresAt, err := parseTime(record.ExpiresAt)
		if err != nil {
			return nil, err // Python propagates _parse_time here (not caught)
		}
		if expiresAt.After(now) {
			return record.Projection(), nil
		}
	}
	record := &Record{
		ApprovalID: s.newID("apr"), WorkspaceID: call.WorkspaceID,
		ActionSHA256: actionSHA, Tool: copyToolMap(call.Tool), Arguments: copyJSONMap(call.Arguments),
		Status: StatusPending, CreatedAt: formatMillis(now),
		ExpiresAt: formatMillis(now.Add(time.Duration(s.ttlSeconds) * time.Second)),
	}
	s.records[record.ApprovalID] = record
	s.order = append(s.order, record.ApprovalID)
	return record.Projection(), nil
}

// Projection mirrors _approval_projection: eight base keys; approved/consumed
// additionally expose the approver identity and timestamp (the additive fix the
// run owner polls to rebuild an ApprovalRef). pending/denied keep the base shape.
func (r *Record) Projection() map[string]any {
	projection := map[string]any{
		"approval_id":   r.ApprovalID,
		"workspace_id":  r.WorkspaceID,
		"action_sha256": r.ActionSHA256,
		"tool":          copyAnyMap(r.Tool),
		"arguments":     copyJSONMap(r.Arguments),
		"status":        r.Status,
		"created_at":    r.CreatedAt,
		"expires_at":    r.ExpiresAt,
	}
	if r.Status == StatusApproved || r.Status == StatusConsumed {
		projection["approved_by"] = r.ApprovedBy
		projection["approved_at"] = r.ApprovedAt
	}
	return projection
}

// CheckApproval mirrors _check_approval: nil means "no approval gate, proceed".
// A non-nil Outcome is the result_for(...) the tool service returns instead of
// executing: status "approval_required" (fresh pending approval, details carry
// approval_id/action_sha256/workspace_id/expires_at) or status "failed" with
// APPROVAL_INVALID (expired, reused, forged, mismatched, denied or unparseable).
//
// policy is ToolService.approval_policy; ApprovalRequired is toolslogic's port
// (not repeated here).
func (s *Store) CheckApproval(call toolslogic.Call, spec toolslogic.Spec,
	policy func(toolslogic.Call, toolslogic.Spec) bool) (*Outcome, error) {
	if !toolslogic.ApprovalRequired(call, spec, policy) {
		return nil, nil
	}
	approval := call.ApprovalRef
	if approval == nil {
		pending, err := s.Issue(call)
		if err != nil {
			return nil, err
		}
		return &Outcome{
			Status: ResultApprovalRequired,
			Text:   TextApprovalRequired,
			Error: &toolslogic.Error{
				Code: "APPROVAL_REQUIRED", Message: "a single-action human approval is required",
				Details: map[string]any{
					"approval_id": pending["approval_id"], "action_sha256": pending["action_sha256"],
					"workspace_id": pending["workspace_id"], "expires_at": pending["expires_at"],
				},
				EffectOutcome: "none",
			},
			EffectOutcome: "none",
		}, nil
	}
	approvalID := pyStr(approval["approval_id"])
	// Python evaluates the `and` chain left to right, so the action hash is only
	// computed once the key set AND the workspace match. Pinned by
	// check[unserializable_args]: arguments json.dumps cannot serialize still
	// fail closed with APPROVAL_INVALID instead of raising TypeError.
	valid := pyKeySetEquals(approval, approvalFields)
	if valid {
		valid = pyEquals(approval["workspace_id"], call.WorkspaceID)
	}
	if valid {
		actionSHA, hashErr := ActionHash(call)
		if hashErr != nil {
			return nil, hashErr
		}
		valid = pyEquals(approval["action_sha256"], actionSHA)
	}
	if valid {
		valid = strings.HasPrefix(pyStr(approval["approved_by"]), "usr_") && !s.isUsed(approvalID)
	}
	if valid && pyStr(call.Principal["kind"]) == "service" {
		valid = !pyEquals(approval["approved_by"], call.Principal["principal_id"])
	}
	var record *Record
	if valid {
		record = s.records[approvalID]
	}
	if valid {
		valid = record != nil && record.Status == StatusApproved &&
			pyEquals(record.WorkspaceID, approval["workspace_id"]) &&
			pyEquals(record.ActionSHA256, approval["action_sha256"]) &&
			pyEquals(record.ApprovedBy, approval["approved_by"]) &&
			pyEquals(record.ApprovedAt, approval["approved_at"]) &&
			pyEquals(record.ExpiresAt, approval["expires_at"])
	}
	if valid {
		approvedAt, approvedErr := parseTime(approval["approved_at"])
		expiresAt, expiresErr := parseTime(approval["expires_at"])
		valid = approvedErr == nil && expiresErr == nil &&
			!approvedAt.After(expiresAt) && s.now().Before(expiresAt)
	}
	if !valid {
		return &Outcome{
			Status: ResultFailed, Text: TextApprovalInvalid,
			Error: &toolslogic.Error{
				Code:          "APPROVAL_INVALID",
				Message:       "approval is expired, reused, or bound to a different action",
				EffectOutcome: "none",
			},
			EffectOutcome: "none",
		}, nil
	}
	s.used[approvalID] = struct{}{}
	record.Status = StatusConsumed
	return nil, nil
}

// Approve mirrors ToolService.approve: single-action human approval. approvedBy
// must be an authenticated user principal; the record must still be pending and
// unexpired. Returns the six-key ApprovalRef the run owner uses verbatim.
func (s *Store) Approve(approvalID, approvedBy string) (map[string]any, error) {
	record, ok := s.records[approvalID]
	if !ok {
		return nil, newToolError("NOT_FOUND", "approval does not exist")
	}
	if !userPrincipalRe.MatchString(approvedBy) {
		return nil, newToolError("APPROVAL_INVALID", "only a user principal may approve a tool action")
	}
	if record.Status != StatusPending {
		return nil, newToolError("APPROVAL_INVALID", "approval is not pending")
	}
	expiresAt, err := parseTime(record.ExpiresAt)
	if err != nil {
		return nil, err
	}
	if !s.now().Before(expiresAt) {
		return nil, newToolError("APPROVAL_INVALID", "approval request has expired")
	}
	record.Status = StatusApproved
	record.ApprovedBy = approvedBy
	record.ApprovedAt = formatMillis(s.now())
	return map[string]any{
		"approval_id": approvalID, "workspace_id": record.WorkspaceID,
		"action_sha256": record.ActionSHA256, "approved_by": approvedBy,
		"approved_at": record.ApprovedAt, "expires_at": record.ExpiresAt,
	}, nil
}

// Deny mirrors ToolService.deny: pending and approved records may be denied;
// denied/consumed records may not.
func (s *Store) Deny(approvalID string) (map[string]any, error) {
	record, ok := s.records[approvalID]
	if !ok {
		return nil, newToolError("NOT_FOUND", "approval does not exist")
	}
	if record.Status != StatusPending && record.Status != StatusApproved {
		return nil, newToolError("APPROVAL_INVALID", "approval can no longer be denied")
	}
	record.Status = StatusDenied
	return map[string]any{"approval_id": approvalID, "status": StatusDenied}, nil
}

// Status mirrors ToolService.approval_status: the full projection.
func (s *Store) Status(approvalID string) (map[string]any, error) {
	record, ok := s.records[approvalID]
	if !ok {
		return nil, newToolError("NOT_FOUND", "approval does not exist")
	}
	return record.Projection(), nil
}

func (s *Store) isUsed(approvalID string) bool {
	_, ok := s.used[approvalID]
	return ok
}

func newToolError(code, message string) *toolslogic.Error {
	return &toolslogic.Error{Code: code, Message: message, EffectOutcome: "none"}
}

// parseTime mirrors service._parse_time: any non-string or malformed value
// becomes VALIDATION_FAILED "deadline_at and approval timestamps must be RFC
// 3339 UTC" (the owner re-raises every parse failure under one message).
func parseTime(value any) (time.Time, error) {
	text, ok := value.(string)
	if !ok {
		return time.Time{}, newToolError("VALIDATION_FAILED", "deadline_at and approval timestamps must be RFC 3339 UTC")
	}
	parsed, err := toolslogic.ParseRFC3339(text)
	if err != nil {
		return time.Time{}, newToolError("VALIDATION_FAILED", "deadline_at and approval timestamps must be RFC 3339 UTC")
	}
	return parsed, nil
}

// formatMillis mirrors models.utc_now's wire format:
// isoformat(timespec="milliseconds") on an aware UTC datetime, then +00:00 → Z.
func formatMillis(t time.Time) string {
	return t.UTC().Format("2006-01-02T15:04:05.000") + "Z"
}

// pyStr mirrors Python str() for the scalar values that can appear in an
// approval ref. Containers return "" (Python repr of a container never starts
// with "usr_", so the human-approver guard observes the same rejection).
func pyStr(value any) string {
	switch v := value.(type) {
	case nil:
		return "None"
	case string:
		return v
	case bool:
		if v {
			return "True"
		}
		return "False"
	case int64:
		return fmt.Sprintf("%d", v)
	case int:
		return fmt.Sprintf("%d", v)
	case float64:
		return fmt.Sprintf("%v", v)
	default:
		return ""
	}
}

// pyEquals mirrors Python == for JSON-derived scalars (None never equals a
// string; 1 == True == 1.0 numerically).
func pyEquals(a, b any) bool {
	if a == nil || b == nil {
		return a == nil && b == nil
	}
	if as, ok := a.(string); ok {
		bs, ok := b.(string)
		return ok && as == bs
	}
	if ab, ok := a.(bool); ok {
		if bb, ok := b.(bool); ok {
			return ab == bb
		}
	}
	if an, ok := numeric(a); ok {
		if bn, ok := numeric(b); ok {
			return an == bn
		}
		return false
	}
	return false
}

func numeric(value any) (float64, bool) {
	switch v := value.(type) {
	case int64:
		return float64(v), true
	case int:
		return float64(v), true
	case float64:
		return v, true
	case bool:
		if v {
			return 1, true
		}
		return 0, true
	}
	return 0, false
}

// pyKeySetEquals mirrors `set(value) == fields` (exact key set, no extra keys).
func pyKeySetEquals(value map[string]any, fields []string) bool {
	if len(value) != len(fields) {
		return false
	}
	for _, field := range fields {
		if _, ok := value[field]; !ok {
			return false
		}
	}
	return true
}

func copyToolMap(tool map[string]string) map[string]any {
	out := make(map[string]any, len(tool))
	for key, value := range tool {
		out[key] = value
	}
	return out
}

func copyAnyMap(value map[string]any) map[string]any {
	out := make(map[string]any, len(value))
	for key, item := range value {
		out[key] = copyJSON(item)
	}
	return out
}

// copyJSONMap mirrors copy.deepcopy for a JSON-shaped object.
func copyJSONMap(value map[string]any) map[string]any {
	out := make(map[string]any, len(value))
	for key, item := range value {
		out[key] = copyJSON(item)
	}
	return out
}

func copyJSON(value any) any {
	switch v := value.(type) {
	case map[string]any:
		return copyJSONMap(v)
	case []any:
		out := make([]any, len(v))
		for i, item := range v {
			out[i] = copyJSON(item)
		}
		return out
	default:
		return value
	}
}
