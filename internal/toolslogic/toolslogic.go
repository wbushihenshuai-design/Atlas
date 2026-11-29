// Package toolslogic is the Go port of the pure tools validation/policy logic
// in services/tools/models.py (ToolError, parse_rfc3339, ToolCall.__post_init__
// / _validate_principal / _validate_approval_ref / from_dict, public_error),
// services/tools/legacy.py (validate_arguments + _validate_alias_pairs),
// services/tools/registry.py (build_specs data, duplicate name+major detection,
// name@version resolution), services/tools/sandbox.py (dangerous_command_reason
// denylist, run_python code validation, the DANGEROUS_COMMAND envelope) and
// services/tools/service.py (_check_scopes, _approval_required, _side_effecting).
//
// Only the pure decisions are ported. Process execution, asyncio, approval
// issuance/consumption state, idempotency records, fingerprints and HTTP
// routing stay with the caller. None of the ported functions reads a clock.
// Error codes/messages mirror models.ToolError; HTTPStatus mirrors router.py
// _ERROR_STATUS (unknown codes → 500).
//
// Known divergences (documented, not silently "fixed"):
//   - Python isinstance checks on untyped JSON values: Go's Call is typed
//     (int64 timeout/attempt, string ids). FromDict mirrors the observable
//     ToolError rejections for bool/float timeout_ms/attempt and non-object
//     arguments/principal/approval_ref. Truthy NON-STRING ids/keys/tool values
//     raise an uncaught TypeError in Python (not a ToolError); Go rejects them
//     with the contract identifier / invalid tool name messages instead. Falsy
//     non-strings (None/0/"") match Python's `or ""` normalization exactly.
//   - ParseRFC3339 covers the fromisoformat common subset verified against
//     CPython 3.12 (same layouts as internal/runbudget); exotic ISO forms (week
//     dates, ordinal dates, lowercase 't') are not mirrored. Sub-µs fractions
//     are truncated like datetime.
//   - validate_arguments iterates arguments in INSERTION order (Python dict);
//     Args preserves that order so multi-error precedence matches. A plain Go
//     map would randomize it.
//   - int==float enum/range comparisons widen int64 to float64; Python compares
//     exactly at arbitrary precision. Diverges only beyond 2^53, unreachable
//     through the registered schemas' small bounds.
//   - Python int is arbitrary precision; Call.TimeoutMs/Attempt are int64.
//   - ToolSpec has no __post_init__ validation in Python; Spec is a data holder.
//   - dangerous_command_reason's NFKC/lower/shlex pipeline is ported with
//     tables generated from the same CPython unicodedata (testdata/gen_tables.py);
//     see sandbox.go for the shlex state machine and residual divergences.
package toolslogic

import (
	"regexp"
	"sort"
	"strings"
	"time"
)

// Error mirrors services/tools/models.py ToolError (contract envelope).
// LegacyText "" stands for Python None; EffectOutcome defaults to "none"
// ("unknown" marks an ambiguous failure whose side effects cannot be ruled out).
type Error struct {
	Code          string
	Message       string
	Retryable     bool
	Details       map[string]any
	LegacyText    string
	EffectOutcome string
}

func (e *Error) Error() string { return e.Message }

func newError(code, message string) *Error {
	return &Error{Code: code, Message: message, EffectOutcome: "none"}
}

// errorStatus mirrors router.py _ERROR_STATUS.
var errorStatus = map[string]int{
	"VALIDATION_FAILED": 400, "SCHEMA_VERSION_UNSUPPORTED": 400,
	"UNAUTHENTICATED": 401, "FORBIDDEN": 403, "FEATURE_DISABLED": 403, "DANGEROUS_COMMAND": 403,
	"NOT_FOUND": 404, "CONFLICT": 409, "REVISION_CONFLICT": 409, "IDEMPOTENCY_KEY_REUSED": 409,
	"APPROVAL_INVALID": 422, "TOOL_OUTCOME_UNKNOWN": 422,
	"DEADLINE_EXCEEDED": 504, "UPSTREAM_TIMEOUT": 504,
	"INTERNAL": 500, "SANDBOX_UNAVAILABLE": 503, "SANDBOX_START_FAILED": 503,
	"NOT_IMPLEMENTED": 503, "UPSTREAM_UNAVAILABLE": 503, "UPSTREAM_INVALID_RESPONSE": 502,
}

// HTTPStatus mirrors router._error_response's status lookup (default 500).
func (e *Error) HTTPStatus() int {
	if s, ok := errorStatus[e.Code]; ok {
		return s
	}
	return 500
}

// parseLayouts covers the fromisoformat subset verified against CPython 3.12
// (same common subset as internal/runbudget; aware forms only). Naive forms are
// detected separately to raise the explicit-offset error.
var parseLayouts = []string{
	"2006-01-02T15:04:05.999999-07:00",
	"2006-01-02T15:04:05-07:00",
	"2006-01-02T15:04:05.999999-0700",
	"2006-01-02T15:04:05-0700",
	"2006-01-02T15:04:05.999999-07",
	"2006-01-02T15:04:05-07",
	"2006-01-02T15:04-07:00",
	"2006-01-02T15:04-0700",
	"2006-01-02T15:04-07",
	"20060102T150405.999999-07:00",
	"20060102T150405-07:00",
	"20060102T150405.999999-0700",
	"20060102T150405-0700",
	"20060102T150405.999999-07",
	"20060102T150405-07",
}

var naiveLayouts = []string{
	"2006-01-02T15:04:05.999999",
	"2006-01-02T15:04:05",
	"2006-01-02T15:04",
	"2006-01-02",
	"20060102T150405.999999",
	"20060102T150405",
	"20060102",
}

// ParseRFC3339 mirrors models.parse_rfc3339: fromisoformat(value.replace("Z",
// "+00:00")), explicit offset required, normalized to UTC, sub-µs fractions
// truncated. Parse failure → VALIDATION_FAILED "timestamp must be an RFC 3339
// UTC string"; naive → "timestamp must carry an explicit UTC offset".
func ParseRFC3339(value string) (time.Time, error) {
	s := strings.ReplaceAll(value, "Z", "+00:00")
	if len(s) >= 11 && s[4] == '-' && s[7] == '-' {
		s = s[:10] + "T" + s[11:]
	}
	if i := strings.IndexAny(s, ".,"); i >= 0 {
		j := i + 1
		for j < len(s) && s[j] >= '0' && s[j] <= '9' {
			j++
		}
		if j-(i+1) > 6 { // datetime keeps at most microseconds
			s = s[:i+7] + s[j:]
		}
		if s[i] == ',' {
			s = s[:i] + "." + s[i+1:]
		}
	}
	for _, layout := range parseLayouts {
		if t, err := time.Parse(layout, s); err == nil {
			return t.UTC(), nil
		}
	}
	for _, layout := range naiveLayouts {
		if _, err := time.Parse(layout, s); err == nil {
			return time.Time{}, newError("VALIDATION_FAILED", "timestamp must carry an explicit UTC offset")
		}
	}
	return time.Time{}, newError("VALIDATION_FAILED", "timestamp must be an RFC 3339 UTC string")
}

// parseRFC3339Any mirrors parse_rfc3339's isinstance(value, str) guard.
func parseRFC3339Any(value any) (time.Time, error) {
	s, ok := value.(string)
	if !ok {
		return time.Time{}, newError("VALIDATION_FAILED", "timestamp must be an RFC 3339 UTC string")
	}
	return ParseRFC3339(s)
}

// Contract identifier grammars (models._ID_PATTERNS and friends).
var (
	callIDRe      = regexp.MustCompile(`^call_[0-9a-f-]{36}$`)
	requestIDRe   = regexp.MustCompile(`^req_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	runIDRe       = regexp.MustCompile(`^run_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	workspaceIDRe = regexp.MustCompile(`^ws_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	principalIDRe = regexp.MustCompile(`^(usr|svc|chn)_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	scopeRe       = regexp.MustCompile(`^[a-z][a-z0-9_.-]*:[a-z][a-z0-9_.*-]*$`)
	approvalIDRe  = regexp.MustCompile(`^apr_[0-9a-f-]{36}$`)
	sha256Re      = regexp.MustCompile(`^[0-9a-f]{64}$`)
	toolNameRe    = regexp.MustCompile(`^[a-z][a-z0-9_]*$`)
	toolVersionRe = regexp.MustCompile(`^[0-9]+\.[0-9]+\.[0-9]+$`)
	idemKeyRe     = regexp.MustCompile(`^[A-Za-z0-9._:-]{8,128}$`)
)

// Call is the validation-relevant shape of models.ToolCall. ApprovalRef nil
// stands for Python None; Arguments/Principal nil stand for a non-dict value
// (rejected like Python's isinstance check). TimeoutMs/Attempt are int64 —
// Python's bool/int isinstance distinction is enforced by FromDict.
type Call struct {
	CallID         string
	RequestID      string
	RunID          string
	WorkspaceID    string
	Principal      map[string]any
	Tool           map[string]string
	Arguments      map[string]any
	IdempotencyKey string
	DeadlineAt     string
	TimeoutMs      int64
	Attempt        int64
	ApprovalRef    map[string]any
}

// pyOrEmpty mirrors Python `value or ""`: strings pass through, everything
// else normalizes to "" (None/0/false are falsy; truthy non-strings raise an
// uncaught TypeError in Python — Go rejects them via the pattern instead,
// documented divergence).
func pyOrEmpty(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	return ""
}

// ValidateCall mirrors ToolCall.__post_init__ in order: contract identifiers,
// tool name/version, arguments/principal objects, principal contract, deadline
// timestamp, approval_ref contract, idempotency key, positive timeout/attempt.
func ValidateCall(c Call) error {
	ids := []struct {
		name  string
		value string
		re    *regexp.Regexp
	}{
		{"call_id", c.CallID, callIDRe},
		{"request_id", c.RequestID, requestIDRe},
		{"run_id", c.RunID, runIDRe},
		{"workspace_id", c.WorkspaceID, workspaceIDRe},
	}
	for _, id := range ids {
		if !id.re.MatchString(id.value) {
			return newError("VALIDATION_FAILED", id.name+" is not a contract identifier")
		}
	}
	if !toolNameRe.MatchString(c.Tool["name"]) {
		return newError("VALIDATION_FAILED", "invalid tool name")
	}
	if !toolVersionRe.MatchString(c.Tool["version"]) {
		return newError("VALIDATION_FAILED", "invalid tool version")
	}
	if c.Arguments == nil || c.Principal == nil {
		return newError("VALIDATION_FAILED", "arguments and principal must be objects")
	}
	if err := validatePrincipal(c.Principal); err != nil {
		return err
	}
	if _, err := ParseRFC3339(c.DeadlineAt); err != nil {
		return err
	}
	if c.ApprovalRef != nil {
		if err := validateApprovalRef(c.ApprovalRef); err != nil {
			return err
		}
	}
	if !idemKeyRe.MatchString(c.IdempotencyKey) {
		return newError("VALIDATION_FAILED", "invalid idempotency key")
	}
	if c.TimeoutMs < 1 {
		return newError("VALIDATION_FAILED", "timeout_ms must be a positive integer")
	}
	if c.Attempt < 1 {
		return newError("VALIDATION_FAILED", "attempt must be a positive integer")
	}
	return nil
}

var principalFields = []string{"principal_id", "kind", "scopes"}

// validatePrincipal mirrors _validate_principal (common.schema.json Principal,
// additionalProperties: false; bare "*" scopes rejected by the grammar).
func validatePrincipal(p map[string]any) error {
	if !keySetEquals(p, principalFields) {
		return newError("VALIDATION_FAILED", "principal fields do not match the contract")
	}
	pid, ok := p["principal_id"].(string)
	if !ok || !principalIDRe.MatchString(pid) {
		return newError("VALIDATION_FAILED", "principal_id is not a contract identifier")
	}
	switch p["kind"] {
	case "user", "service", "channel":
	default:
		return newError("VALIDATION_FAILED", "principal kind is invalid")
	}
	scopes, ok := p["scopes"].([]any)
	if !ok {
		return newError("VALIDATION_FAILED", "principal scopes must be a unique list")
	}
	// len(set(scopes)) != len(scopes): duplicate check with Python == semantics
	// (True == 1 == 1.0 dedupe together). Non-comparable elements (dict/list)
	// raise TypeError in Python set(); Go leaves them to the grammar check
	// below (documented divergence).
	var seen []any
	for _, s := range scopes {
		switch s.(type) {
		case string, bool, int64, float64, nil:
		default:
			continue
		}
		for _, prev := range seen {
			if pyEqual(s, prev) {
				return newError("VALIDATION_FAILED", "principal scopes must be a unique list")
			}
		}
		seen = append(seen, s)
	}
	for _, s := range scopes {
		str, ok := s.(string)
		if !ok || !scopeRe.MatchString(str) {
			return newError("VALIDATION_FAILED", "principal scope does not match the contract grammar")
		}
	}
	return nil
}

var approvalFields = []string{"approval_id", "workspace_id", "action_sha256", "approved_by", "approved_at", "expires_at"}

// validateApprovalRef mirrors _validate_approval_ref.
func validateApprovalRef(a map[string]any) error {
	if !keySetEquals(a, approvalFields) {
		return newError("VALIDATION_FAILED", "approval_ref fields do not match the contract")
	}
	if !approvalIDRe.MatchString(pyOrEmpty(a["approval_id"])) {
		return newError("VALIDATION_FAILED", "approval_id is not a contract identifier")
	}
	if !workspaceIDRe.MatchString(pyOrEmpty(a["workspace_id"])) {
		return newError("VALIDATION_FAILED", "approval workspace_id is not a contract identifier")
	}
	if !sha256Re.MatchString(pyOrEmpty(a["action_sha256"])) {
		return newError("VALIDATION_FAILED", "approval action_sha256 must be lowercase hex")
	}
	if !principalIDRe.MatchString(pyOrEmpty(a["approved_by"])) {
		return newError("VALIDATION_FAILED", "approval approved_by is not a contract identifier")
	}
	if _, err := parseRFC3339Any(a["approved_at"]); err != nil {
		return err
	}
	if _, err := parseRFC3339Any(a["expires_at"]); err != nil {
		return err
	}
	return nil
}

func keySetEquals(m map[string]any, fields []string) bool {
	if len(m) != len(fields) {
		return false
	}
	for _, f := range fields {
		if _, ok := m[f]; !ok {
			return false
		}
	}
	return true
}

// callFields mirrors ToolCall.__dataclass_fields__ (from_dict's contract shape).
var callFields = []string{
	"call_id", "request_id", "run_id", "workspace_id", "principal", "tool",
	"arguments", "idempotency_key", "deadline_at", "timeout_ms", "attempt", "approval_ref",
}

// FromDict mirrors ToolCall.from_dict + the isinstance half of __post_init__:
// exact field set (sorted unknown/missing details), then value typing for the
// JSON-decoded payload (int64 for Python int; bool/float rejected for
// timeout_ms/attempt), then ValidateCall. Callers must decode JSON numbers
// preserving integer-ness (e.g. json.Decoder.UseNumber + conversion).
func FromDict(value map[string]any) (Call, error) {
	if value == nil {
		return Call{}, newError("VALIDATION_FAILED", "ToolCall must be an object")
	}
	unknown, missing := []string{}, []string{}
	for k := range value {
		if !containsStr(callFields, k) {
			unknown = append(unknown, k)
		}
	}
	for _, f := range callFields {
		if _, ok := value[f]; !ok {
			missing = append(missing, f)
		}
	}
	if len(unknown) > 0 || len(missing) > 0 {
		sort.Strings(unknown)
		sort.Strings(missing)
		return Call{}, &Error{
			Code: "VALIDATION_FAILED", Message: "ToolCall fields do not match the contract",
			Details:       map[string]any{"unknown": unknown, "missing": missing},
			EffectOutcome: "none",
		}
	}
	c := Call{
		CallID:         pyOrEmpty(value["call_id"]),
		RequestID:      pyOrEmpty(value["request_id"]),
		RunID:          pyOrEmpty(value["run_id"]),
		WorkspaceID:    pyOrEmpty(value["workspace_id"]),
		IdempotencyKey: pyOrEmpty(value["idempotency_key"]),
		DeadlineAt:     pyOrEmpty(value["deadline_at"]),
	}
	if p, ok := value["principal"].(map[string]any); ok {
		c.Principal = p
	}
	if a, ok := value["arguments"].(map[string]any); ok {
		c.Arguments = a
	}
	if t, ok := value["tool"].(map[string]any); ok {
		c.Tool = map[string]string{}
		for k, v := range t {
			if s, ok := v.(string); ok {
				c.Tool[k] = s
			}
		}
	}
	if c.Tool == nil {
		c.Tool = map[string]string{}
	}
	switch ar := value["approval_ref"].(type) {
	case nil:
		c.ApprovalRef = nil
	case map[string]any:
		c.ApprovalRef = ar
	default:
		c.ApprovalRef = map[string]any{} // non-dict → field-set error like Python
	}
	timeout, err := pyPositiveInt(value["timeout_ms"], "timeout_ms")
	if err != nil {
		return Call{}, err
	}
	c.TimeoutMs = timeout
	attempt, err := pyPositiveInt(value["attempt"], "attempt")
	if err != nil {
		return Call{}, err
	}
	c.Attempt = attempt
	if err := ValidateCall(c); err != nil {
		return Call{}, err
	}
	return c, nil
}

// pyPositiveInt mirrors `not isinstance(v, int) or isinstance(v, bool) or v < 1`.
// Go int64 stands for Python int; bool and float64 are rejected.
func pyPositiveInt(v any, name string) (int64, error) {
	n, ok := v.(int64)
	if !ok || n < 1 {
		return 0, newError("VALIDATION_FAILED", name+" must be a positive integer")
	}
	return n, nil
}

func containsStr(xs []string, s string) bool {
	for _, x := range xs {
		if x == s {
			return true
		}
	}
	return false
}

// PublicError mirrors models.public_error: the contract error projection bound
// to the call's request/run ids; details only when non-empty.
func PublicError(c Call, e *Error) map[string]any {
	result := map[string]any{
		"code": e.Code, "message": e.Message, "retryable": e.Retryable,
		"request_id": c.RequestID, "run_id": c.RunID,
	}
	if len(e.Details) > 0 {
		result["details"] = e.Details
	}
	return result
}

// CheckScopes mirrors service._check_scopes: exact scope matching only (no
// implicit domain:* expansion, no bare super-token). required =
// {"tools:execute"} ∪ spec.permissions.required_scopes.
func CheckScopes(principal map[string]any, spec Spec) error {
	scopes, ok := principal["scopes"].([]any)
	if !ok {
		return newError("UNAUTHENTICATED", "principal scopes are missing")
	}
	for _, s := range scopes {
		if _, ok := s.(string); !ok {
			return newError("UNAUTHENTICATED", "principal scopes are missing")
		}
	}
	kind, _ := principal["kind"].(string)
	pid, _ := principal["principal_id"].(string)
	if (kind != "user" && kind != "service" && kind != "channel") || pid == "" {
		return newError("UNAUTHENTICATED", "principal identity is invalid")
	}
	required := map[string]bool{"tools:execute": true}
	if rs, ok := spec.Permissions["required_scopes"].([]string); ok {
		for _, s := range rs {
			required[s] = true
		}
	}
	have := map[string]bool{}
	for _, s := range scopes {
		have[s.(string)] = true
	}
	for r := range required {
		if !have[r] {
			names := make([]string, 0, len(required))
			for k := range required {
				names = append(names, k)
			}
			sort.Strings(names)
			return &Error{Code: "FORBIDDEN", Message: "principal lacks a required tool scope",
				Details: map[string]any{"required": names}, EffectOutcome: "none"}
		}
	}
	return nil
}

// ApprovalRequired mirrors service._approval_required: "always", or "policy"
// with a non-None policy callback that returns true.
func ApprovalRequired(c Call, spec Spec, policy func(Call, Spec) bool) bool {
	return spec.Approval == "always" ||
		(spec.Approval == "policy" && policy != nil && policy(c, spec))
}

// SideEffecting mirrors service._side_effecting.
func SideEffecting(spec Spec) bool {
	return spec.Risk == "write" || spec.Risk == "destructive" || spec.Risk == "privileged"
}

// ValidatePythonCode mirrors the pure guard of sandbox.run_python: non-empty
// text without NUL (whitespace-only code passes, like Python `not code`).
func ValidatePythonCode(code string) error {
	if code == "" || strings.ContainsRune(code, 0) {
		return newError("VALIDATION_FAILED", "Python code must be non-empty text without NUL")
	}
	return nil
}
