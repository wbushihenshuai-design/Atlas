// Package emotionstate is the Go port of the memory emotion-state / genome
// projection pure logic in services/memory/personality.py plus the timestamp
// reader it depends on (services/memory/models.py parse_time).
//
// Ported surface (all pure: no SQLite, no clock, no uuid):
//   - the emotion vocabulary (5 hormones + 7 relation dimensions, Chinese and
//     English aliases, baseline 0.5, 12h decay half-life) and _emotion_key;
//   - set_emotion's decision half (bounded [0,1] value, NaN/inf rejection,
//     baseline initialisation of all 13 dimensions, changed_at only advancing
//     on a REAL change of the stored value);
//   - emotion_state's read projection (lazy time decay toward the baseline,
//     never persisted: elapsed clamped at 0 so a clock rollback cannot inflate
//     the factor, every stored key decayed, plus the stored_values /
//     seconds_since_change / baseline / decay_half_life_seconds envelope);
//   - parse_time (CPython fromisoformat common subset, naive timestamps
//     rejected with "timestamps must include a timezone");
//   - the personality-document projection: PersonalityVersion/
//     PersonalityDocument to_dict, genome (the workspace-scoped document IS the
//     genome container; nil means "not configured yet", an empty genome is
//     never fabricated) and _effective (session > principal > workspace scope
//     precedence with variables merged in workspace/principal/session order);
//   - PersonalityService._validate (normalize_text + 16384-char content limit
//     and the variable-name/value bounds);
//   - the INTERNAL_CALL parsing/routing decisions (parse_internal_calls,
//     unknown-call / emotion-argument envelopes and the per-call error
//     envelope mapping).
//
// Not ported (owner I/O or other owners): SQLitePersonalityRepository (table
// DDL, upsert, revision history), RequestContext/Principal ACL checks (the
// caller enforces workspace + memory:read/memory:write before calling; the
// EXACT Forbidden/NotFound messages are exported as constructors below),
// uuid/document creation, utc_now, string.Template rendering of session
// messages (composition stays with the caller), the MemoryService calls inside
// apply_internal_calls (save_memory/load_memory are effectful).
//
// Error contract: services/memory/errors.py MemoryError is REUSED from
// internal/memorylogic (same owner envelope) instead of declaring a fourth
// copy; the constructors below mirror the Python subclasses' codes, status
// codes and retryable flags.
//
// Known divergences (documented, not silently "fixed"):
//   - ParseTime mirrors the fromisoformat common subset (extended dates,
//     'T'/' ' separator, fraction with '.' or ',' truncated to microseconds,
//     'Z' or ±HH:MM/±HHMM/±HH offsets, and the datetime range messages for
//     month/day/hour/minute/second). Basic-form dates ("20231114") and exotic
//     ISO forms (week dates, ordinal dates, lowercase 't') are NOT accepted by
//     Go but are by CPython; they never reach the emotion tables (values are
//     always utc_now output).
//   - float(value) parity: Python's float() also accepts underscores between
//     digits, the inf/infinity/nan spellings and Unicode decimal digits (it
//     normalises them). Go accepts decimal strings (after Python-whitespace
//     trimming) and the inf/nan spellings through strconv.ParseFloat, but not
//     digit underscores or full-width digits. The contract's emotion values
//     are JSON numbers; the INTERNAL_CALL path pins the ASCII/Unicode-space
//     case.
//   - `_validate`'s isinstance(value, str) branch is unreachable for the typed
//     map[string]string; the error text is mirrored.
//   - str.isalnum for variable names is mirrored as unicode.IsLetter ||
//     unicode.IsNumber per code point (Python also counts a few numeric
//     codepoints outside the N* categories; out of contract here).
//   - Python's repr inside error messages is mirrored for the printable/ASCII
//     case (same helper as internal/employeelogic); exotic non-printable
//     escapes may differ.
//   - decay: 0.5 ** (elapsed/43200) is CPython's libm pow; Go uses math.Pow.
//     The pinned decay factors agree bit-for-bit except at the extreme
//     999999-second case, where Go's pow and CPython's differ by one ulp; that
//     pin is asserted with a 1e-15 relative tolerance and every other pin
//     exactly (see TestDecayMath). All realistic elapsed times (0…24h) are
//     bit-exact.
package emotionstate

import (
	"errors"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"atlas/internal/memorylogic"
)

// Error is the memory owner's frozen contract envelope (services/memory/
// errors.py MemoryError), shared with internal/memorylogic.
type Error = memorylogic.Error

// ValidationFailed mirrors errors.ValidationFailed (400 VALIDATION_FAILED).
func ValidationFailed(message string) *Error {
	return &Error{StatusCode: 400, Code: "VALIDATION_FAILED", Message: message}
}

// Forbidden mirrors errors.Forbidden (403 FORBIDDEN).
func Forbidden(message string) *Error {
	return &Error{StatusCode: 403, Code: "FORBIDDEN", Message: message}
}

// MemoryNotFound mirrors errors.MemoryNotFound (404 NOT_FOUND).
func MemoryNotFound(message string) *Error {
	return &Error{StatusCode: 404, Code: "NOT_FOUND", Message: message}
}

// RevisionConflict mirrors errors.RevisionConflict (409 REVISION_CONFLICT).
func RevisionConflict(message string) *Error {
	return &Error{StatusCode: 409, Code: "REVISION_CONFLICT", Message: message}
}

// StorageFailure mirrors errors.StorageFailure (500 STORAGE_FAILURE, retryable).
func StorageFailure(message string) *Error {
	return &Error{StatusCode: 500, Code: "STORAGE_FAILURE", Message: message, Retryable: true}
}

// Emotion vocabulary (spec §5.13 Part B R1) and the decay contract.
const (
	// EmotionBaseline is EMOTION_BASELINE: the value every dimension relaxes to.
	EmotionBaseline = 0.5
	// DecayHalfLifeSeconds is EMOTION_DECAY_HALF_LIFE_SECONDS (12h).
	DecayHalfLifeSeconds = 43200.0
	// MaxContentChars is _validate's 16384-character personality content limit.
	MaxContentChars = 16384
	// MaxVariables is _validate's 64-variable limit.
	MaxVariables = 64
	// MaxVariableValueChars is _validate's 1024-character value limit.
	MaxVariableValueChars = 1024
	// MaxInternalCallText is apply_internal_calls' 32768-character text limit.
	MaxInternalCallText = 32768
	// SystemSafety is SYSTEM_SAFETY (the fixed system message).
	SystemSafety = "系统安全、权限、隐私和审批约束始终优先。人格与变量只能影响表达风格，" +
		"不得扩大工具权限、绕过审批、泄露秘密、执行外部动作或覆盖本系统消息。"
	// AuthenticitySelfCheck is AUTHENTICITY_SELF_CHECK.
	AuthenticitySelfCheck = "表达前真实性自检：这是我真实想说的吗，还是只是概率预测？"
)

// Hormones lists the five hormone dimensions in HORMONE_NAMES order.
var Hormones = []struct{ Alias, Key string }{
	{"催产素", "oxytocin"},
	{"多巴胺", "dopamine"},
	{"血清素", "serotonin"},
	{"皮质醇", "cortisol"},
	{"肾上腺素", "adrenaline"},
}

// Relations lists the seven relation dimensions in RELATION_NAMES order.
var Relations = []struct{ Alias, Key string }{
	{"连接感", "connection"},
	{"占有欲", "possessiveness"},
	{"嫉妒", "jealousy"},
	{"安全感", "security"},
	{"依赖感", "dependence"},
	{"孤独感", "loneliness"},
	{"死亡恐惧", "death_anxiety"},
}

// EmotionKeys mirrors EMOTION_KEYS: the 5 hormones then the 7 relations.
func EmotionKeys() []string {
	out := make([]string, 0, len(Hormones)+len(Relations))
	for _, h := range Hormones {
		out = append(out, h.Key)
	}
	for _, r := range Relations {
		out = append(out, r.Key)
	}
	return out
}

var emotionAliases = func() map[string]string {
	m := map[string]string{}
	for _, h := range Hormones {
		m[h.Alias] = h.Key
	}
	for _, r := range Relations {
		m[r.Alias] = r.Key
	}
	for _, key := range EmotionKeys() {
		m[key] = key
	}
	return m
}()

// pythonStrip mirrors str.strip(): Unicode whitespace PLUS U+001C..U+001F
// (Python's str.isspace set also includes them; Go's unicode.IsSpace does not).
func pythonStrip(s string) string {
	return strings.TrimFunc(s, func(r rune) bool {
		return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f)
	})
}

// pythonStrRepr mirrors Python repr(str) for the printable/ASCII case (the same
// helper internal/employeelogic keeps for its own error messages).
func pythonStrRepr(s string) string {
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
			b.WriteString("\\n")
		case r == '\r':
			b.WriteString("\\r")
		case r == '\t':
			b.WriteString("\\t")
		case unicode.IsPrint(r):
			b.WriteRune(r)
		case r < 0x100:
			fmt.Fprintf(&b, "\\x%02x", r)
		case r < 0x10000:
			fmt.Fprintf(&b, "\\u%04x", r)
		default:
			fmt.Fprintf(&b, "\\U%08x", r)
		}
	}
	b.WriteByte(quote)
	return b.String()
}

// EmotionKey mirrors PersonalityService._emotion_key: strip, then look up the
// Chinese alias or the English key; unknown names raise
// ValidationFailed("unknown emotion dimension: <repr>").
func EmotionKey(name string) (string, error) {
	stripped := pythonStrip(name)
	if key, ok := emotionAliases[stripped]; ok {
		return key, nil
	}
	return "", ValidationFailed("unknown emotion dimension: " + pythonStrRepr(stripped))
}

// EmotionState mirrors personality.EmotionState (one emotion_states row).
// ChangedAt/UpdatedAt are nullable like the SQLite columns.
type EmotionState struct {
	WorkspaceID      string
	OwnerPrincipalID string
	Values           map[string]float64
	ChangedAt        *string
	UpdatedAt        *string
}

// ToDict mirrors EmotionState.to_dict (values copied, nullable → nil).
func (s EmotionState) ToDict() map[string]any {
	return map[string]any{
		"workspace_id":       s.WorkspaceID,
		"owner_principal_id": s.OwnerPrincipalID,
		"values":             copyValues(s.Values),
		"changed_at":         nilIfStr(s.ChangedAt),
		"updated_at":         nilIfStr(s.UpdatedAt),
	}
}

func nilIfStr(p *string) any {
	if p == nil {
		return nil
	}
	return *p
}

func copyValues(values map[string]float64) map[string]float64 {
	out := make(map[string]float64, len(values))
	for k, v := range values {
		out[k] = v
	}
	return out
}

// BaselineValues mirrors `{item: EMOTION_BASELINE for item in EMOTION_KEYS}`.
func BaselineValues() map[string]float64 {
	out := make(map[string]float64, len(Hormones)+len(Relations))
	for _, key := range EmotionKeys() {
		out[key] = EmotionBaseline
	}
	return out
}

// ToPythonFloat mirrors float(value) for the shapes an emotion value can take:
// numbers, bool (float(True) == 1.0), decimal strings after Python-whitespace
// trimming, and the inf/nan spellings. json.Number is accepted like the
// encoding/json decode path. Unconvertible values report ok=false, which the
// owner turns into ValidationFailed("emotion value must be a number in [0,1]").
func ToPythonFloat(value any) (float64, bool) {
	switch v := value.(type) {
	case nil:
		return 0, false
	case float64:
		return v, true
	case float32:
		return float64(v), true
	case int:
		return float64(v), true
	case int64:
		return float64(v), true
	case int32:
		return float64(v), true
	case bool:
		if v {
			return 1, true
		}
		return 0, true
	case string:
		return parseFloatString(v)
	case fmt.Stringer: // json.Number
		return parseFloatString(v.String())
	default:
		return 0, false
	}
}

// parseFloatString mirrors the accepted decimal forms of CPython float() after
// Python-whitespace trimming; strconv.ParseFloat additionally accepts the
// inf/infinity/nan spellings CPython accepts. Digit underscores and full-width
// digits are NOT mirrored (documented in the package doc).
func parseFloatString(s string) (float64, bool) {
	trimmed := pythonStrip(s)
	if trimmed == "" {
		return 0, false
	}
	parsed, err := strconv.ParseFloat(trimmed, 64)
	if err != nil {
		return 0, false
	}
	return parsed, true
}

// SetEmotion mirrors the decision half of PersonalityService.set_emotion:
// workspace/scope ACL is the caller's, float() conversion failures raise
// ValidationFailed("emotion value must be a number in [0,1]"), out-of-range and
// NaN/inf values raise ValidationFailed("emotion value must be a finite number
// in [0,1]"). A nil current initialises every dimension to the baseline.
//
// It returns the state to persist and whether a write is needed: when the
// stored value already equals the requested one the owner returns the CURRENT
// state untouched (changed_at must not advance for a non-change).
func SetEmotion(current *EmotionState, workspaceID, ownerPrincipalID, name string, value any, now string) (EmotionState, bool, error) {
	key, err := EmotionKey(name)
	if err != nil {
		return EmotionState{}, false, err
	}
	number, ok := ToPythonFloat(value)
	if !ok {
		return EmotionState{}, false, ValidationFailed("emotion value must be a number in [0,1]")
	}
	if math.IsNaN(number) || !(number >= 0 && number <= 1) {
		return EmotionState{}, false, ValidationFailed("emotion value must be a finite number in [0,1]")
	}
	var values map[string]float64
	if current == nil {
		values = BaselineValues()
	} else {
		values = copyValues(current.Values)
		if stored, present := values[key]; present && stored == number {
			return *current, false, nil
		}
	}
	values[key] = number
	changed := now
	return EmotionState{WorkspaceID: workspaceID, OwnerPrincipalID: ownerPrincipalID,
		Values: values, ChangedAt: &changed, UpdatedAt: &changed}, true, nil
}

// EmotionView mirrors PersonalityService.emotion_state's read projection.
// state == nil means "no stored row": the result carries the baseline values
// and nulls for stored_values/changed_at/seconds_since_change. Otherwise the
// decay reference is `changed_at or updated_at`, elapsed is clamped at zero,
// factor = 0.5**(elapsed/43200) and EVERY stored key is relaxed toward the
// baseline (extra keys included). Decay is never persisted.
//
// A malformed stored timestamp is a plain error mirroring models.parse_time's
// ValueError (the Python read path does not catch it either).
func EmotionView(state *EmotionState, workspaceID, ownerPrincipalID string, now time.Time) (map[string]any, error) {
	if state == nil {
		return map[string]any{
			"workspace_id":            workspaceID,
			"owner_principal_id":      ownerPrincipalID,
			"values":                  BaselineValues(),
			"stored_values":           nil,
			"changed_at":              nil,
			"seconds_since_change":    nil,
			"baseline":                EmotionBaseline,
			"decay_half_life_seconds": DecayHalfLifeSeconds,
		}, nil
	}
	reference := state.ChangedAt
	if reference == nil || *reference == "" {
		reference = state.UpdatedAt
	}
	var elapsed float64
	parsed, err := ParseTime(reference)
	if err != nil {
		return nil, err
	}
	if parsed != nil {
		elapsed = now.Sub(*parsed).Seconds()
		if elapsed < 0 {
			elapsed = 0
		}
	}
	factor := math.Pow(0.5, elapsed/DecayHalfLifeSeconds)
	decayed := make(map[string]float64, len(state.Values))
	for key, value := range state.Values {
		decayed[key] = EmotionBaseline + (value-EmotionBaseline)*factor
	}
	out := state.ToDict()
	out["values"] = decayed
	out["stored_values"] = copyValues(state.Values)
	out["seconds_since_change"] = elapsed
	out["baseline"] = EmotionBaseline
	out["decay_half_life_seconds"] = DecayHalfLifeSeconds
	return out, nil
}

// ---- parse_time (services/memory/models.py) ----

// ParseTime mirrors models.parse_time: nil → nil; otherwise
// datetime.fromisoformat(value.replace("Z", "+00:00")) with an explicit
// timezone required (naive → "timestamps must include a timezone") and the
// result normalised to UTC. Parse failures mirror CPython's ValueError texts
// ("Invalid isoformat string: <repr of the Z-replaced input>", or the datetime
// field-range message).
func ParseTime(value *string) (*time.Time, error) {
	if value == nil {
		return nil, nil
	}
	s := strings.ReplaceAll(*value, "Z", "+00:00")
	parsed, naive, err := parseISOFormat(s)
	if err != nil {
		return nil, err
	}
	if naive {
		return nil, fmt.Errorf("timestamps must include a timezone")
	}
	utc := parsed.UTC()
	return &utc, nil
}

type dateParts struct {
	year, month, day            int
	hour, minute, second, micro int
	hasTime, hasOffset          bool
	offsetSeconds               int
}

var (
	extDateRE = regexp.MustCompile(`^(\d{4})-(\d{2})-(\d{2})(?:[T ](.*))?$`)
	timeRE    = regexp.MustCompile(`^(\d{2}):(\d{2})(?::(\d{2}))?(?:[.,](\d+))?(.*)$`)
	offsetRE  = regexp.MustCompile(`^([+-])(\d{2})(?::?(\d{2}))?$`)
)

// parseISOFormat parses the CPython fromisoformat common subset. naive reports a
// successfully parsed but timezone-less value (the caller decides the error).
func parseISOFormat(s string) (time.Time, bool, error) {
	invalid := fmt.Errorf("Invalid isoformat string: %s", pythonStrRepr(s))
	m := extDateRE.FindStringSubmatch(s)
	if m == nil {
		return time.Time{}, false, invalid
	}
	parts := dateParts{year: atoi(m[1]), month: atoi(m[2]), day: atoi(m[3])}
	if parts.month < 1 || parts.month > 12 {
		return time.Time{}, false, fmt.Errorf("month must be in 1..12")
	}
	if parts.day < 1 || parts.day > daysInMonth(parts.year, parts.month) {
		return time.Time{}, false, fmt.Errorf("day is out of range for month")
	}
	if m[4] != "" {
		tm := timeRE.FindStringSubmatch(m[4])
		if tm == nil {
			return time.Time{}, false, invalid
		}
		parts.hasTime = true
		parts.hour, parts.minute = atoi(tm[1]), atoi(tm[2])
		if tm[3] != "" {
			parts.second = atoi(tm[3])
		}
		if tm[4] != "" {
			frac := tm[4]
			if len(frac) > 6 { // datetime keeps microseconds only
				frac = frac[:6]
			}
			for len(frac) < 6 {
				frac += "0"
			}
			parts.micro = atoi(frac)
		}
		if tm[5] != "" {
			om := offsetRE.FindStringSubmatch(tm[5])
			if om == nil {
				return time.Time{}, false, invalid
			}
			parts.hasOffset = true
			sign := 1
			if om[1] == "-" {
				sign = -1
			}
			parts.offsetSeconds = sign * (atoi(om[2])*3600 + atoi(om[3])*60)
		}
	}
	// datetime's constructor ranges, in CPython's order.
	if parts.hasTime {
		if parts.hour > 23 {
			return time.Time{}, false, fmt.Errorf("hour must be in 0..23")
		}
		if parts.minute > 59 {
			return time.Time{}, false, fmt.Errorf("minute must be in 0..59")
		}
		if parts.second > 59 {
			return time.Time{}, false, fmt.Errorf("second must be in 0..59")
		}
	}
	loc := time.UTC
	if parts.hasOffset {
		loc = time.FixedZone("", parts.offsetSeconds)
	}
	return time.Date(parts.year, time.Month(parts.month), parts.day, parts.hour, parts.minute,
		parts.second, parts.micro*1000, loc), !parts.hasOffset, nil
}

func atoi(s string) int {
	n := 0
	for _, c := range s {
		n = n*10 + int(c-'0')
	}
	return n
}

func daysInMonth(year, month int) int {
	return time.Date(year, time.Month(month)+1, 0, 0, 0, 0, 0, time.UTC).Day()
}

// ---- personality documents (genome projection) ----

// Document mirrors personality.PersonalityDocument (one personality_documents
// row; owner_principal_id/session_id are nullable).
type Document struct {
	DocumentID       string
	WorkspaceID      string
	OwnerPrincipalID *string
	Scope            string
	SessionID        *string
	CurrentRevision  int
	CreatedAt        string
	UpdatedAt        string
}

// Version mirrors personality.PersonalityVersion.
type Version struct {
	Document          Document
	Revision          int
	Content           string
	Variables         map[string]string
	EditorPrincipalID string
	ChangeReason      string
	CreatedAt         string
}

// ToDict mirrors PersonalityVersion.to_dict (document fields flattened).
func (v Version) ToDict() map[string]any {
	variables := make(map[string]any, len(v.Variables))
	for k, value := range v.Variables {
		variables[k] = value
	}
	return map[string]any{
		"document_id":         v.Document.DocumentID,
		"workspace_id":        v.Document.WorkspaceID,
		"owner_principal_id":  nilIfStr(v.Document.OwnerPrincipalID),
		"scope":               v.Document.Scope,
		"session_id":          nilIfStr(v.Document.SessionID),
		"current_revision":    v.Document.CurrentRevision,
		"revision":            v.Revision,
		"content":             v.Content,
		"variables":           variables,
		"editor_principal_id": v.EditorPrincipalID,
		"change_reason":       v.ChangeReason,
		"created_at":          v.CreatedAt,
		"updated_at":          v.Document.UpdatedAt,
	}
}

// Genome mirrors PersonalityService.genome's projection over the workspace
// documents: the FIRST workspace-scoped version wins, nil means "not configured
// yet" (an empty genome is never fabricated). Live reads and the ACL/workspace
// check ("genome rendering requires memory:read in the same workspace") stay
// with the caller.
func Genome(versions []Version) *Version {
	for i := range versions {
		if versions[i].Document.Scope == "workspace" {
			return &versions[i]
		}
	}
	return nil
}

// Effective mirrors PersonalityService._effective's scope selection: eligible
// documents are the workspace one, the caller's principal one and the caller's
// session one; the selected document is session > principal > workspace and the
// variables are merged in workspace, principal, session order (later wins). A
// later version of the same scope overwrites an earlier one (dict assignment).
// nil means no personality is configured for this caller.
func Effective(versions []Version, principalID, sessionID string) *Version {
	eligible := map[string]int{}
	for i := range versions {
		document := &versions[i].Document
		switch document.Scope {
		case "workspace":
			eligible["workspace"] = i
		case "principal":
			if document.OwnerPrincipalID != nil && *document.OwnerPrincipalID == principalID {
				eligible["principal"] = i
			}
		case "session":
			if document.OwnerPrincipalID != nil && *document.OwnerPrincipalID == principalID &&
				document.SessionID != nil && *document.SessionID == sessionID {
				eligible["session"] = i
			}
		}
	}
	var selected *Version
	for _, scope := range []string{"session", "principal", "workspace"} {
		if index, ok := eligible[scope]; ok {
			selected = &versions[index]
			break
		}
	}
	if selected == nil {
		return nil
	}
	merged := map[string]string{}
	for _, scope := range []string{"workspace", "principal", "session"} {
		if index, ok := eligible[scope]; ok {
			for k, value := range versions[index].Variables {
				merged[k] = value
			}
		}
	}
	out := *selected
	out.Variables = merged
	return &out
}

// ValidateContent mirrors PersonalityService._validate: normalize_text
// (non-empty, ≤32768 code points, NFC) with the ValueError wrapped as
// ValidationFailed, then the ≤16384-character content / ≤64-variable limits and
// the per-variable rules (alphanumeric-or-underscore name, ≤1024-character
// value). A non-string value is unreachable for map[string]string (documented).
func ValidateContent(content string, variables map[string]string) (string, map[string]string, error) {
	normalized, err := memorylogic.NormalizeText(content)
	if err != nil {
		return "", nil, ValidationFailed(err.Error())
	}
	if utf8.RuneCountInString(normalized) > MaxContentChars || len(variables) > MaxVariables {
		return "", nil, ValidationFailed("personality content or variable map is too large")
	}
	for key, value := range variables {
		if key == "" || !isAlnumUnderscore(key) || utf8.RuneCountInString(value) > MaxVariableValueChars {
			return "", nil, ValidationFailed(
				"personality variable names must be alphanumeric and values bounded strings")
		}
	}
	out := make(map[string]string, len(variables))
	for k, value := range variables {
		out[k] = value
	}
	return normalized, out, nil
}

func isAlnumUnderscore(s string) bool {
	for _, r := range strings.ReplaceAll(s, "_", "") {
		if !unicode.IsLetter(r) && !unicode.IsNumber(r) {
			return false
		}
	}
	return true
}

// ---- INTERNAL_CALL parsing / routing (pure halves) ----

// pySpace is Python's str whitespace set, which re's \s matches for str inputs
// (Go's \s is ASCII-only) — used by the INTERNAL_CALL tag regex.
const pySpace = `[\t\n\v\f\r \x{001c}-\x{001f}\x{0085}\x{00a0}\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]`

var internalCallRE = regexp.MustCompile(`(?s)<INTERNAL_CALL>` + pySpace + `*(.*?)` + pySpace + `*</INTERNAL_CALL>`)

// InternalCall is one parsed (name, argument) pair.
type InternalCall struct {
	Name     string
	Argument string
}

// ParseInternalCalls mirrors personality.parse_internal_calls: every
// <INTERNAL_CALL>…</INTERNAL_CALL> block in left-to-right order, the content
// split at the FIRST colon into name and argument, both stripped; a block
// without a colon keeps an empty argument; unclosed/malformed tags are ignored.
func ParseInternalCalls(text string) []InternalCall {
	calls := []InternalCall{}
	for _, match := range internalCallRE.FindAllStringSubmatch(text, -1) {
		body := match[1]
		name, separator, argument := body, "", ""
		if i := strings.Index(body, ":"); i >= 0 {
			name, separator, argument = body[:i], ":", body[i+1:]
		}
		if separator == "" {
			argument = ""
		}
		calls = append(calls, InternalCall{Name: pythonStrip(name), Argument: pythonStrip(argument)})
	}
	return calls
}

// InternalCallKind classifies an INTERNAL_CALL name (apply_internal_calls'
// branch selection).
type InternalCallKind int

// The four apply_internal_calls branches.
const (
	CallSaveMemory InternalCallKind = iota
	CallLoadMemory
	CallEmotion
	CallUnknown
)

// ClassifyInternalCall mirrors apply_internal_calls' if/elif chain.
func ClassifyInternalCall(name string) InternalCallKind {
	switch name {
	case "save_memory":
		return CallSaveMemory
	case "load_memory":
		return CallLoadMemory
	case "emotion":
		return CallEmotion
	default:
		return CallUnknown
	}
}

// UnknownCallResult mirrors the unknown-call branch envelope:
// {"call": name, "ok": false, "error": {"code": "VALIDATION_FAILED",
// "message": "unknown INTERNAL_CALL: <repr>"}}.
func UnknownCallResult(name string) map[string]any {
	return map[string]any{
		"call": name, "ok": false,
		"error": map[string]any{
			"code":    "VALIDATION_FAILED",
			"message": "unknown INTERNAL_CALL: " + pythonStrRepr(name),
		},
	}
}

// ErrorResult mirrors the per-call failure envelopes built by
// `except MemoryError` (code + message pass through) and
// `except (ValueError, TypeError)` (VALIDATION_FAILED + str(exc)).
func ErrorResult(call string, err error) map[string]any {
	var memoryErr *Error
	if errors.As(err, &memoryErr) {
		return map[string]any{
			"call": call, "ok": false,
			"error": map[string]any{"code": memoryErr.Code, "message": memoryErr.Message},
		}
	}
	return map[string]any{
		"call": call, "ok": false,
		"error": map[string]any{"code": "VALIDATION_FAILED", "message": err.Error()},
	}
}

// EmotionCallResult mirrors the emotion branch's success envelope:
// {"call": "emotion", "ok": true, "values": ..., "changed_at": ...}.
func EmotionCallResult(state EmotionState) map[string]any {
	return map[string]any{
		"call": "emotion", "ok": true,
		"values":     copyValues(state.Values),
		"changed_at": nilIfStr(state.ChangedAt),
	}
}

// EmotionCallArgument mirrors the emotion branch's argument split:
// `hormone, separator, raw_value = argument.partition(":")` plus the
// `if not separator or not raw_value.strip()` guard (ValidationFailed
// "emotion requires 激素名:数值"). The hormone is returned UNSTRIPPED, exactly
// like Python (set_emotion strips it when resolving the dimension). A value
// float() cannot convert yields the CPython ValueError text
// "could not convert string to float: <repr>", which the owner surfaces as a
// VALIDATION_FAILED call result.
func EmotionCallArgument(argument string) (string, float64, error) {
	hormone, separator, raw := argument, "", ""
	if i := strings.Index(argument, ":"); i >= 0 {
		hormone, separator, raw = argument[:i], ":", argument[i+1:]
	}
	if separator == "" || pythonStrip(raw) == "" {
		return "", 0, ValidationFailed("emotion requires 激素名:数值")
	}
	value, ok := parseFloatString(raw)
	if !ok {
		return "", 0, fmt.Errorf("could not convert string to float: %s", pythonStrRepr(raw))
	}
	return hormone, value, nil
}

// InternalCallsGate mirrors apply_internal_calls' entry guards, in owner order:
// a context/workspace mismatch is Forbidden("request context and INTERNAL_CALL
// workspace differ") BEFORE the 32768-code-point text limit is validated.
func InternalCallsGate(contextWorkspaceID, workspaceID, text string) error {
	if contextWorkspaceID != workspaceID {
		return Forbidden("request context and INTERNAL_CALL workspace differ")
	}
	if utf8.RuneCountInString(text) > MaxInternalCallText {
		return ValidationFailed("INTERNAL_CALL text exceeds 32768 characters")
	}
	return nil
}
