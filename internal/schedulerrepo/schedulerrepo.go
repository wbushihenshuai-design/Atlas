// Package schedulerrepo is the Go port of the scheduler READ-side pure logic in
// services/scheduler/repository.py and services/scheduler/service.py that
// internal/schedulerstore and internal/schedulerlogic do not already cover.
//
// Ported here (the projection / selection half):
//   - _schedule: schedules row -> DTO, i.e. spec_json JSON decode back into the
//     ScheduleSpec projection plus the enabled INTEGER -> bool coercion.
//   - ScheduleSpec.to_dict/from_dict: the ordered 13-key spec projection, the
//     compact ensure_ascii=True spec_json write shape (create_schedule's INSERT
//     payload) and the from_dict(**value) dataclass error texts (unexpected /
//     missing keyword arguments).
//   - _occurrence: occurrences row -> DTO (cancel_requested INTEGER -> bool,
//     derived scheduled_at = iso_time(scheduled_for)) and its ordered JSON shape.
//   - list_schedules ordering (ORDER BY created_at, schedule_id).
//   - get_schedule / get_occurrence NOT_FOUND guards (the message is the bare id).
//   - the due-selection loop of service.recover()/poll(): iterate list_schedules
//     order, call enqueue_due per schedule, keep only planned results, and abort
//     the whole pass on the first error (a MISSED_RANGE_TOO_LARGE cron stops the
//     remaining schedules).
//   - _dispatch's claim limit max(0, max_concurrency - active).
//   - SchedulerService.board(): the merged schedule projection (schedule_id,
//     enabled, then spec.to_dict() order, next_run_at as null for +inf),
//     the occurrence list and the state Counter.
//   - repository.health(): {ok, schema_version, schedules, occurrences, outbox_pending}.
//   - recover_running and cancel_missed_queued_side_effects row SELECTION order
//     (the per-row state decisions stay in schedulerstore).
//   - list_events' row -> envelope DTO (json.loads).
//
// Deliberately NOT re-ported (single source of truth elsewhere): the occurrence
// state machine (claim/succeed/fail/cancel/waiting/retry/interrupted,
// enqueue_due's G0 decision, list_occurrences ordering + state/limit guards,
// list_events rowid ordering + limit guard, mark_events_published) is already in
// internal/schedulerstore; cron parsing, next_cron_after, initial_next, due_plan,
// parse_time/timestamp/iso_time and the ScheduleSpec validation live in
// internal/schedulerlogic. Those are imported and reused: Error and RouterStatus
// are aliases, Occurrence/EventRow/EnqueueDueResult are schedulerstore types,
// ISOTime/ValidateSpec/DuePlan come from schedulerlogic, and the ordered JSON
// encoder (runevents.Obj + EncodeJSON) is shared with internal/runevents.
// SQLite queries, transactions, uuid generation and time.time() stay with the
// caller: clocks are injected (float64 epoch seconds) and ids are passed in.
//
// Structured errors mirror models.SchedulerError (Code + Message) with the same
// router mapping (404 when the code ends NOT_FOUND, else 409, ValueError → 422);
// the ScheduleSpec.from_dict TypeError texts are returned as plain errors
// (422 INVALID_REQUEST), exactly like the bare Python ValueErrors in
// schedulerstore.
//
// Known divergences (documented, not silently "fixed"):
//   - ScheduleSpec.from_dict(**value) performs no type coercion, so Python
//     accepts interval_seconds=True (bool is int) and interval_seconds=1.5. The
//     typed Spec (IntervalSeconds *int64) cannot carry either and rejects them
//     (documented divergence, pinned as such).
//   - fromisoformat validates calendar fields before raising, so
//     once_at="2026-13-01T00:00:00Z" raises ValueError "month must be in 1..12";
//     schedulerlogic.ParseTime reports "Invalid isoformat string: ..." for every
//     unparseable form (pinned divergence, both raise).
//   - The payload object is decoded into an order-preserving value
//     (runevents.Obj / []any / json.Number / scalars) and re-serialized per target
//     (ensure_ascii=True for spec_json, False for the DTO), exactly like the
//     owner's json.loads → json.dumps round trip. Owner-produced compact spec_json
//     therefore round trips byte for byte, while a foreign payload's whitespace
//     and escape spelling are normalized (Python would normalize them too).
//   - SpecJSON mirrors ensure_ascii=True (the storage contract); the DTO JSON
//     (ToObj/OccurrenceJSON/Board) mirrors Starlette's ensure_ascii=False,
//     separators=(",",":") response serialization. Owned by runevents.EncodeJSON.
//   - recover_running's SELECT has no ORDER BY; the observed SQLite plan scans
//     occurrences_claim_idx(state, scheduled_for), so the pinned order is
//     scheduled_for ASC. Go preserves the caller's row order instead (the
//     ordering is a query-plan artifact, not a contract).
//   - cancel_missed_queued_side_effects' ORDER BY scheduled_for has no second
//     key; ties keep the caller's (rowid) order — pinned, not contracted.
//   - Board's counts is collections.Counter over the LIMITED occurrence list, so
//     it is first-seen order and only covers the returned page (pinned).
//   - health()'s occurrences dict comes from SQLite's GROUP BY state; the pinned
//     order is the observed index order, not a contract — Health takes the
//     ordered pairs from the caller.
//   - Python reads time.time() per call site; the port injects one now.
package schedulerrepo

import (
	"encoding/json"
	"fmt"
	"math"
	"sort"
	"strings"

	"atlas/internal/runevents"
	"atlas/internal/schedulerlogic"
	"atlas/internal/schedulerstore"
)

// Error/Spec-independent aliases: the scheduler error envelope is single-sourced
// in schedulerlogic (models.SchedulerError).
type (
	Error = schedulerlogic.Error
)

// RouterStatus is re-exported for router._http_error.
var RouterStatus = schedulerlogic.RouterStatus

// RawJSON is a value already serialized as JSON (spliced verbatim into an ordered
// DTO). It lets a caller hand in spec_json bytes without decoding them.
type RawJSON string

// Spec is the full models.ScheduleSpec projection. The scheduling half is
// converted to schedulerlogic.Spec for validation/due math (LogicSpec); this
// type adds the repository-binding fields that schedulerlogic deliberately omits
// and keeps the None-vs-empty distinction Python's to_dict exposes.
//
// Payload holds the DECODED payload value (dataclass default: an empty object)
// with JSON order intact — runevents.Obj for objects, []any for arrays,
// json.Number for numbers (an integer stays an integer), plus string/bool/nil.
// That lets the same value be re-serialized in either ensure_ascii mode, exactly
// like the owner's json.loads → json.dumps round trip.
type Spec struct {
	Name            string
	Handler         string
	Kind            string
	TimezoneName    *string // nil = None
	Payload         any     // decoded, order-preserving JSON value ({} by default)
	ReadOnly        *bool   // nil = None; the dataclass default is false
	OnceAt          *string // nil = None
	IntervalSeconds *int64  // nil = None
	Cron            *string
	StartAt         *string
	TimeoutSeconds  *float64 // nil = None; the dataclass default is 30.0
	WorkspaceID     *string
	PrincipalID     *string
}

func strDeref(p *string) string {
	if p == nil {
		return ""
	}
	return *p
}

func strPtr(s string) *string { return &s }

// DefaultSpec mirrors the ScheduleSpec dataclass defaults for the four required
// fields (payload {}, read_only false, timeout_seconds 30.0, everything else
// None). SpecFromJSON applies them itself; this constructor is for callers that
// build a Spec programmatically.
func DefaultSpec(name, handler, kind, timezoneName string) Spec {
	return Spec{
		Name: name, Handler: handler, Kind: kind, TimezoneName: strPtr(timezoneName),
		Payload: runevents.Obj{}, ReadOnly: boolPtr(false), TimeoutSeconds: floatPtr(30.0),
	}
}

// LogicSpec projects the scheduling half for schedulerlogic (IntervalSeconds uses
// the package's 0-for-None convention).
func (s Spec) LogicSpec() schedulerlogic.Spec {
	out := schedulerlogic.Spec{
		Name: s.Name, Handler: s.Handler, Kind: s.Kind,
		TimezoneName: strDeref(s.TimezoneName),
		OnceAt:       strDeref(s.OnceAt),
		Cron:         strDeref(s.Cron),
		StartAt:      strDeref(s.StartAt),
	}
	if s.IntervalSeconds != nil {
		out.IntervalSeconds = *s.IntervalSeconds
	}
	if s.TimeoutSeconds != nil {
		out.TimeoutSeconds = *s.TimeoutSeconds
	}
	return out
}

// ToObj mirrors ScheduleSpec.to_dict (13 keys, dataclass field order).
func (s Spec) ToObj() runevents.Obj {
	return runevents.Obj{
		{Key: "name", Value: s.Name},
		{Key: "handler", Value: s.Handler},
		{Key: "kind", Value: s.Kind},
		{Key: "timezone_name", Value: nilIfStr(s.TimezoneName)},
		{Key: "payload", Value: s.Payload},
		{Key: "read_only", Value: nilIfBool(s.ReadOnly)},
		{Key: "once_at", Value: nilIfStr(s.OnceAt)},
		{Key: "interval_seconds", Value: nilIfInt(s.IntervalSeconds)},
		{Key: "cron", Value: nilIfStr(s.Cron)},
		{Key: "start_at", Value: nilIfStr(s.StartAt)},
		{Key: "timeout_seconds", Value: nilIfFloat(s.TimeoutSeconds)},
		{Key: "workspace_id", Value: nilIfStr(s.WorkspaceID)},
		{Key: "principal_id", Value: nilIfStr(s.PrincipalID)},
	}
}

func nilIfStr(p *string) any {
	if p == nil {
		return nil
	}
	return *p
}

func nilIfBool(p *bool) any {
	if p == nil {
		return nil
	}
	return *p
}

func nilIfInt(p *int64) any {
	if p == nil {
		return nil
	}
	return *p
}

func nilIfFloat(p *float64) any {
	if p == nil {
		return nil
	}
	return *p
}

// SpecJSON mirrors json.dumps(spec.to_dict(), separators=(",", ":")) with the
// default ensure_ascii=True — the exact bytes create_schedule stores in
// spec_json. The payload is spliced verbatim (see the package doc).
func SpecJSON(spec Spec) (string, error) {
	return encodeOrderedASCII(spec.ToObj())
}

// DTOJSON mirrors Starlette's JSONResponse serialization of an ordered DTO:
// json.dumps(value, ensure_ascii=False, separators=(",", ":")).
func DTOJSON(obj runevents.Obj) (string, error) {
	return encodeOrdered(obj)
}

// DTOValueJSON serializes one decoded JSON value (runevents.Obj / []any /
// json.Number / scalar) with the same ensure_ascii=False response rules.
func DTOValueJSON(value any) (string, error) {
	return appendValue(value, false)
}

func encodeOrdered(obj runevents.Obj) (string, error) {
	var b strings.Builder
	if err := appendOrdered(&b, obj, false); err != nil {
		return "", err
	}
	return b.String(), nil
}

func encodeOrderedASCII(obj runevents.Obj) (string, error) {
	var b strings.Builder
	if err := appendOrdered(&b, obj, true); err != nil {
		return "", err
	}
	return b.String(), nil
}

func appendOrdered(b *strings.Builder, obj runevents.Obj, ascii bool) error {
	b.WriteByte('{')
	for i, field := range obj {
		if i > 0 {
			b.WriteByte(',')
		}
		key, err := appendScalar(field.Key, ascii)
		if err != nil {
			return err
		}
		b.WriteString(key)
		b.WriteByte(':')
		value, err := appendValue(field.Value, ascii)
		if err != nil {
			return fmt.Errorf("field %q: %w", field.Key, err)
		}
		b.WriteString(value)
	}
	b.WriteByte('}')
	return nil
}

func appendValue(value any, ascii bool) (string, error) {
	switch v := value.(type) {
	case runevents.Obj:
		var b strings.Builder
		if err := appendOrdered(&b, v, ascii); err != nil {
			return "", err
		}
		return b.String(), nil
	case RawJSON:
		if v == "" {
			return "null", nil
		}
		return string(v), nil
	case json.Number:
		return string(v), nil
	case []string:
		var b strings.Builder
		b.WriteByte('[')
		for i, item := range v {
			if i > 0 {
				b.WriteByte(',')
			}
			encoded, err := appendScalar(item, ascii)
			if err != nil {
				return "", err
			}
			b.WriteString(encoded)
		}
		b.WriteByte(']')
		return b.String(), nil
	case []any:
		var b strings.Builder
		b.WriteByte('[')
		for i, item := range v {
			if i > 0 {
				b.WriteByte(',')
			}
			encoded, err := appendValue(item, ascii)
			if err != nil {
				return "", err
			}
			b.WriteString(encoded)
		}
		b.WriteByte(']')
		return b.String(), nil
	default:
		return appendScalar(value, ascii)
	}
}

// appendScalar encodes one JSON scalar: strings honor the ensure_ascii flag,
// everything else (nil/bool/int/float) goes through runevents.EncodeJSON so the
// CPython repr(float) formatting is shared with the rest of the migration.
func appendScalar(value any, ascii bool) (string, error) {
	if s, ok := value.(string); ok && ascii {
		return pyASCIIString(s), nil
	}
	return runevents.EncodeJSON(value)
}

// pyASCIIString mirrors CPython's json string escaping with ensure_ascii=True
// (the storage contract for spec_json): short escapes for " \ \b \f \n \r \t,
// lower-case \uXXXX for everything outside 0x20..0x7E (DEL and U+2028/9
// included), surrogate pairs above the BMP.
func pyASCIIString(s string) string {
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
			switch {
			case r < 0x20 || r > 0x7e:
				if r > 0xFFFF {
					r -= 0x10000
					fmt.Fprintf(&b, `\u%04x\u%04x`, 0xD800+(r>>10), 0xDC00+(r&0x3FF))
				} else {
					fmt.Fprintf(&b, `\u%04x`, r)
				}
			default:
				b.WriteRune(r)
			}
		}
	}
	b.WriteByte('"')
	return b.String()
}

// ---- ScheduleSpec.from_dict ----

var specFields = []string{
	"name", "handler", "kind", "timezone_name", "payload", "read_only", "once_at",
	"interval_seconds", "cron", "start_at", "timeout_seconds", "workspace_id", "principal_id",
}

var specRequired = []string{"name", "handler", "kind", "timezone_name"}

// SpecFromDict mirrors ScheduleSpec.from_dict(value) = cls(**value) followed by
// __post_init__: unexpected/missing keyword arguments raise the dataclass
// TypeError texts, then schedulerlogic.ValidateSpec runs the owner's checks in
// the owner's order. Keys are visited in JSON object order (the probe pins the
// first unknown key, exactly like CPython's **kwargs).
func SpecFromDict(value map[string]any) (Spec, error) {
	// Ordered variant: callers with decoded maps get sorted-key diagnostics.
	keys := make([]string, 0, len(value))
	for key := range value {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	raw := make(map[string]json.RawMessage, len(value))
	for key, item := range value {
		encoded, err := runevents.EncodeJSON(item)
		if err != nil {
			return Spec{}, err
		}
		raw[key] = json.RawMessage(encoded)
	}
	return specFromOrdered(keys, raw)
}

// SpecFromJSON mirrors json.loads(spec_json) followed by ScheduleSpec.from_dict.
func SpecFromJSON(text string) (Spec, error) {
	keys, raw, err := orderedObject(text)
	if err != nil {
		return Spec{}, err
	}
	return specFromOrdered(keys, raw)
}

// orderedObject decodes a JSON object keeping key order (CPython dict order) and
// each value's raw bytes.
func orderedObject(text string) ([]string, map[string]json.RawMessage, error) {
	decoder := json.NewDecoder(strings.NewReader(text))
	token, err := decoder.Token()
	if err != nil {
		return nil, nil, err
	}
	delim, ok := token.(json.Delim)
	if !ok || delim != '{' {
		return nil, nil, fmt.Errorf("argument after ** must be a mapping, not %s", rawTypeName(json.RawMessage(text)))
	}
	keys := make([]string, 0, 8)
	raw := make(map[string]json.RawMessage, 8)
	for decoder.More() {
		keyToken, err := decoder.Token()
		if err != nil {
			return nil, nil, err
		}
		key, ok := keyToken.(string)
		if !ok {
			return nil, nil, fmt.Errorf("JSON object keys must be strings")
		}
		var value json.RawMessage
		if err := decoder.Decode(&value); err != nil {
			return nil, nil, err
		}
		keys = append(keys, key)
		raw[key] = value
	}
	return keys, raw, nil
}

func specFromOrdered(keys []string, raw map[string]json.RawMessage) (Spec, error) {
	known := map[string]bool{}
	for _, field := range specFields {
		known[field] = true
	}
	for _, key := range keys {
		if !known[key] {
			return Spec{}, fmt.Errorf("ScheduleSpec.__init__() got an unexpected keyword argument %s", pyRepr(key))
		}
	}
	var missing []string
	for _, field := range specRequired {
		if _, ok := raw[field]; !ok {
			missing = append(missing, field)
		}
	}
	if len(missing) > 0 {
		return Spec{}, fmt.Errorf("ScheduleSpec.__init__() %s", missingArgsMessage(missing))
	}
	spec := Spec{Payload: runevents.Obj{}}
	var err error
	if spec.Name, err = optString(raw["name"], "name"); err != nil {
		return Spec{}, err
	}
	if spec.Handler, err = optString(raw["handler"], "handler"); err != nil {
		return Spec{}, err
	}
	if spec.Kind, err = optString(raw["kind"], "kind"); err != nil {
		return Spec{}, err
	}
	if spec.TimezoneName, err = stringField(raw["timezone_name"], "timezone_name"); err != nil {
		return Spec{}, err
	}
	if payload, ok := raw["payload"]; ok {
		decoded, err := decodeOrderedJSON(payload)
		if err != nil {
			return Spec{}, fmt.Errorf("ScheduleSpec payload is not valid JSON: %w", err)
		}
		spec.Payload = decoded
	}
	if spec.ReadOnly, err = boolField(raw["read_only"], "read_only"); err != nil {
		return Spec{}, err
	}
	if _, ok := raw["read_only"]; !ok {
		spec.ReadOnly = boolPtr(false) // dataclass default
	}
	if spec.OnceAt, err = stringField(raw["once_at"], "once_at"); err != nil {
		return Spec{}, err
	}
	if spec.IntervalSeconds, err = intervalField(raw["interval_seconds"]); err != nil {
		return Spec{}, err
	}
	if spec.Cron, err = stringField(raw["cron"], "cron"); err != nil {
		return Spec{}, err
	}
	if spec.StartAt, err = stringField(raw["start_at"], "start_at"); err != nil {
		return Spec{}, err
	}
	if spec.TimeoutSeconds, err = floatField(raw["timeout_seconds"], "<="); err != nil {
		return Spec{}, err
	}
	if _, ok := raw["timeout_seconds"]; !ok {
		spec.TimeoutSeconds = floatPtr(30.0) // dataclass default
	}
	if spec.WorkspaceID, err = stringField(raw["workspace_id"], "workspace_id"); err != nil {
		return Spec{}, err
	}
	if spec.PrincipalID, err = stringField(raw["principal_id"], "principal_id"); err != nil {
		return Spec{}, err
	}
	if err := validateSpec(spec); err != nil {
		return Spec{}, err
	}
	return spec, nil
}

// decodeOrderedJSON decodes a JSON value keeping object key order (CPython dict
// order) and number literals (json.Number), so re-serialization can reproduce
// either ensure_ascii mode.
func decodeOrderedJSON(text json.RawMessage) (any, error) {
	decoder := json.NewDecoder(strings.NewReader(string(text)))
	decoder.UseNumber()
	return decodeOrderedValue(decoder)
}

func decodeOrderedValue(decoder *json.Decoder) (any, error) {
	token, err := decoder.Token()
	if err != nil {
		return nil, err
	}
	delim, ok := token.(json.Delim)
	if !ok {
		return token, nil // string / json.Number / bool / nil
	}
	switch delim {
	case '{':
		obj := runevents.Obj{}
		for decoder.More() {
			keyToken, err := decoder.Token()
			if err != nil {
				return nil, err
			}
			key, ok := keyToken.(string)
			if !ok {
				return nil, fmt.Errorf("JSON object keys must be strings")
			}
			value, err := decodeOrderedValue(decoder)
			if err != nil {
				return nil, err
			}
			obj = append(obj, runevents.Field{Key: key, Value: value})
		}
		_, err = decoder.Token() // '}'
		return obj, err
	case '[':
		items := []any{}
		for decoder.More() {
			value, err := decodeOrderedValue(decoder)
			if err != nil {
				return nil, err
			}
			items = append(items, value)
		}
		_, err = decoder.Token() // ']'
		return items, err
	default:
		return nil, fmt.Errorf("unexpected JSON delimiter %v", delim)
	}
}

func floatPtr(f float64) *float64 { return &f }

func boolPtr(b bool) *bool { return &b }

// missingArgsMessage mirrors the dataclass __init__ TypeError body: one item is
// "missing 1 required positional argument: 'x'", two are "…'a' and 'b'", three
// or more use the Oxford comma "…'a', 'b', and 'c'".
func missingArgsMessage(missing []string) string {
	quoted := make([]string, len(missing))
	for i, field := range missing {
		quoted[i] = pyRepr(field)
	}
	noun := "argument"
	if len(missing) > 1 {
		noun = "arguments"
	}
	var joined string
	switch len(missing) {
	case 1:
		joined = quoted[0]
	case 2:
		joined = quoted[0] + " and " + quoted[1]
	default:
		joined = strings.Join(quoted[:len(quoted)-1], ", ") + ", and " + quoted[len(quoted)-1]
	}
	return fmt.Sprintf("missing %d required positional %s: %s", len(missing), noun, joined)
}

func pyRepr(s string) string { return "'" + s + "'" }

func rawTypeName(raw json.RawMessage) string {
	text := strings.TrimSpace(string(raw))
	switch {
	case text == "" || text == "null":
		return "NoneType"
	case text == "true" || text == "false":
		return "bool"
	case strings.HasPrefix(text, `"`):
		return "str"
	case strings.HasPrefix(text, "["):
		return "list"
	case strings.HasPrefix(text, "{"):
		return "dict"
	case strings.ContainsAny(text, ".eE") && !strings.HasPrefix(text, "0x"):
		return "float"
	default:
		return "int"
	}
}

// optString mirrors a dataclass string field: null becomes "" (Python None then
// fails the owner's truthiness check with the same message).
func optString(raw json.RawMessage, field string) (string, error) {
	if len(raw) == 0 || strings.TrimSpace(string(raw)) == "null" {
		return "", nil
	}
	var value string
	if err := json.Unmarshal(raw, &value); err != nil {
		return "", fmt.Errorf("ScheduleSpec field %q must be a string, got %s", field, rawTypeName(raw))
	}
	return value, nil
}

func stringField(raw json.RawMessage, field string) (*string, error) {
	if len(raw) == 0 || strings.TrimSpace(string(raw)) == "null" {
		return nil, nil
	}
	var value string
	if err := json.Unmarshal(raw, &value); err != nil {
		// The owner's ZoneInfo/ZipPath type error text (pinned for timezone_name).
		if field == "timezone_name" {
			return nil, fmt.Errorf("expected str, bytes or os.PathLike object, not %s", pyTypeName(raw))
		}
		return nil, fmt.Errorf("ScheduleSpec field %q must be a string, got %s", field, rawTypeName(raw))
	}
	return &value, nil
}

func boolField(raw json.RawMessage, field string) (*bool, error) {
	if len(raw) == 0 || strings.TrimSpace(string(raw)) == "null" {
		return nil, nil
	}
	var value bool
	if err := json.Unmarshal(raw, &value); err != nil {
		return nil, fmt.Errorf("ScheduleSpec field %q must be a boolean, got %s", field, rawTypeName(raw))
	}
	return &value, nil
}

// intervalField mirrors the `interval_seconds < 1` comparison: a JSON string
// raises CPython's TypeError verbatim; a bool/float is accepted by Python (bool
// is int) but unrepresentable in the typed port (documented divergence).
func intervalField(raw json.RawMessage) (*int64, error) {
	if len(raw) == 0 || strings.TrimSpace(string(raw)) == "null" {
		return nil, nil
	}
	var value int64
	if err := json.Unmarshal(raw, &value); err != nil {
		switch rawTypeName(raw) {
		case "str":
			return nil, fmt.Errorf("'<' not supported between instances of 'str' and 'int'")
		case "bool":
			return nil, fmt.Errorf("interval_seconds must be an integer (Python accepts bool): %s", string(raw))
		case "float":
			return nil, fmt.Errorf("interval_seconds must be an integer (Python accepts fractional floats): %s", string(raw))
		default:
			return nil, fmt.Errorf("ScheduleSpec field %q must be an integer, got %s", "interval_seconds", rawTypeName(raw))
		}
	}
	return &value, nil
}

// floatField mirrors `timeout_seconds <= 0`: null and strings raise CPython's
// TypeError verbatim (the operator differs, hence the op argument).
func floatField(raw json.RawMessage, op string) (*float64, error) {
	if len(raw) == 0 {
		return nil, nil
	}
	text := strings.TrimSpace(string(raw))
	if text == "null" {
		return nil, fmt.Errorf("'%s' not supported between instances of 'NoneType' and 'int'", op)
	}
	var value float64
	if err := json.Unmarshal(raw, &value); err != nil {
		return nil, fmt.Errorf("'%s' not supported between instances of '%s' and 'int'", op, rawTypeName(raw))
	}
	return &value, nil
}

func pyTypeName(raw json.RawMessage) string {
	switch rawTypeName(raw) {
	case "NoneType":
		return "NoneType"
	case "str":
		return "str"
	case "bool":
		return "bool"
	case "float":
		return "float"
	case "list":
		return "list"
	case "dict":
		return "dict"
	default:
		return "int"
	}
}

// validateSpec mirrors ScheduleSpec.__post_init__ order: nil timezone and nil
// timeout are the two TypeErrors Python raises before its own checks run; the
// rest is schedulerlogic.ValidateSpec (the single source of truth for the
// scheduling checks and their messages).
func validateSpec(spec Spec) error {
	if spec.TimezoneName == nil {
		// ZipPath(None): raised before the ZoneInfo lookup.
		return fmt.Errorf("expected str, bytes or os.PathLike object, not NoneType")
	}
	if spec.TimeoutSeconds == nil {
		return fmt.Errorf("'<=' not supported between instances of 'NoneType' and 'int'")
	}
	return schedulerlogic.ValidateSpec(spec.LogicSpec())
}

// ---- row -> DTO projections ----

// ScheduleRow mirrors one schedules row (SQLite column order).
type ScheduleRow struct {
	ScheduleID string
	SpecJSON   string
	NextRunAt  float64
	Enabled    int64 // INTEGER column; the DTO exposes bool
	CreatedAt  float64
	UpdatedAt  float64
}

// Schedule is the _schedule projection.
type Schedule struct {
	ScheduleID string
	Spec       Spec
	NextRunAt  float64
	Enabled    bool
	CreatedAt  float64
	UpdatedAt  float64
}

// ProjectSchedule mirrors repository._schedule: nil row -> nil, spec_json ->
// ScheduleSpec.from_dict, enabled INTEGER -> bool. The dict order is
// (schedule_id, next_run_at, enabled, created_at, updated_at, spec): Python pops
// spec_json and re-inserts it under "spec", which appends it at the END.
func ProjectSchedule(row *ScheduleRow) (*Schedule, error) {
	if row == nil {
		return nil, nil
	}
	spec, err := SpecFromJSON(row.SpecJSON)
	if err != nil {
		return nil, err
	}
	return &Schedule{
		ScheduleID: row.ScheduleID, Spec: spec, NextRunAt: row.NextRunAt,
		Enabled: row.Enabled != 0, CreatedAt: row.CreatedAt, UpdatedAt: row.UpdatedAt,
	}, nil
}

// ToObj mirrors the _schedule dict (see ProjectSchedule for the key order).
func (s Schedule) ToObj() runevents.Obj {
	return runevents.Obj{
		{Key: "schedule_id", Value: s.ScheduleID},
		{Key: "next_run_at", Value: s.NextRunAt},
		{Key: "enabled", Value: s.Enabled},
		{Key: "created_at", Value: s.CreatedAt},
		{Key: "updated_at", Value: s.UpdatedAt},
		{Key: "spec", Value: s.Spec.ToObj()},
	}
}

// OccurrenceRow mirrors one occurrences row: nullable columns are pointers
// (nil = SQL NULL), cancel_requested is the raw INTEGER column.
type OccurrenceRow struct {
	OccurrenceID    string
	ScheduleID      string
	ScheduledFor    float64
	State           string
	Attempt         int64
	CancelRequested int64
	Output          string
	ErrorCode       *string
	ErrorMessage    *string
	CreatedAt       float64
	StartedAt       *float64
	FinishedAt      *float64
	UpdatedAt       float64
	RequestID       *string
}

// ProjectOccurrence mirrors repository._occurrence: nil row -> nil,
// cancel_requested INTEGER -> bool, and the derived
// scheduled_at = iso_time(scheduled_for) (which can fail exactly like the owner's
// datetime conversion). The projected struct is schedulerstore's Occurrence so
// there is ONE occurrence DTO in the migration.
func ProjectOccurrence(row *OccurrenceRow) (*schedulerstore.Occurrence, error) {
	if row == nil {
		return nil, nil
	}
	occurrence := &schedulerstore.Occurrence{
		OccurrenceID: row.OccurrenceID, ScheduleID: row.ScheduleID,
		ScheduledFor: row.ScheduledFor, State: row.State, Attempt: row.Attempt,
		CancelRequested: row.CancelRequested != 0, Output: row.Output,
		ErrorCode: row.ErrorCode, ErrorMessage: row.ErrorMessage,
		CreatedAt: row.CreatedAt, StartedAt: row.StartedAt, FinishedAt: row.FinishedAt,
		UpdatedAt: row.UpdatedAt, RequestID: row.RequestID,
	}
	if _, err := occurrence.ScheduledAt(); err != nil {
		return nil, err
	}
	return occurrence, nil
}

// OccurrenceObj mirrors the _occurrence dict: the row columns in order, with
// scheduled_at appended LAST (it is assigned after dict(row)). It returns an
// ordered DTO over schedulerstore's Occurrence (one occurrence DTO for the whole
// migration; a method cannot be added to a foreign type).
func OccurrenceObj(o schedulerstore.Occurrence) (runevents.Obj, error) {
	scheduledAt, err := o.ScheduledAt()
	if err != nil {
		return nil, err
	}
	return runevents.Obj{
		{Key: "occurrence_id", Value: o.OccurrenceID},
		{Key: "schedule_id", Value: o.ScheduleID},
		{Key: "scheduled_for", Value: o.ScheduledFor},
		{Key: "state", Value: o.State},
		{Key: "attempt", Value: o.Attempt},
		{Key: "cancel_requested", Value: o.CancelRequested},
		{Key: "output", Value: o.Output},
		{Key: "error_code", Value: nilIfStr(o.ErrorCode)},
		{Key: "error_message", Value: nilIfStr(o.ErrorMessage)},
		{Key: "created_at", Value: o.CreatedAt},
		{Key: "started_at", Value: nilIfFloat(o.StartedAt)},
		{Key: "finished_at", Value: nilIfFloat(o.FinishedAt)},
		{Key: "updated_at", Value: o.UpdatedAt},
		{Key: "request_id", Value: nilIfStr(o.RequestID)},
		{Key: "scheduled_at", Value: scheduledAt},
	}, nil
}

// OccurrenceJSON is the response serialization of the occurrence DTO.
func OccurrenceJSON(o schedulerstore.Occurrence) (string, error) {
	obj, err := OccurrenceObj(o)
	if err != nil {
		return "", err
	}
	return DTOJSON(obj)
}

// ---- listing / ordering ----

// ListSchedules mirrors list_schedules: ORDER BY created_at, schedule_id, then
// project every row (a bad spec_json fails the whole list, like the owner).
func ListSchedules(rows []ScheduleRow) ([]Schedule, error) {
	ordered := make([]ScheduleRow, len(rows))
	copy(ordered, rows)
	sort.SliceStable(ordered, func(i, j int) bool {
		if ordered[i].CreatedAt != ordered[j].CreatedAt {
			return ordered[i].CreatedAt < ordered[j].CreatedAt
		}
		return ordered[i].ScheduleID < ordered[j].ScheduleID
	})
	out := make([]Schedule, 0, len(ordered))
	for i := range ordered {
		schedule, err := ProjectSchedule(&ordered[i])
		if err != nil {
			return nil, err
		}
		out = append(out, *schedule)
	}
	return out, nil
}

// RecoverSelection mirrors recover_running's SELECT-then-mark loop: the caller
// passes the running rows in the order the SELECT returned them; each row is
// marked interrupted through schedulerstore.MarkInterrupted (single source of
// truth for the row transition) and only rows whose UPDATE changed are returned.
// The caller keeps the returned events (one per interrupted row).
func RecoverSelection(rows []schedulerstore.Occurrence, now float64) ([]string, []*schedulerstore.EventPlan) {
	ids := []string{}
	var events []*schedulerstore.EventPlan
	for i := range rows {
		if rows[i].State != schedulerstore.Running {
			continue
		}
		changed, event := schedulerstore.MarkInterrupted(&rows[i], nil, now)
		if changed {
			ids = append(ids, rows[i].OccurrenceID)
			events = append(events, event)
		}
	}
	return ids, events
}

// MissedQueuedOrder mirrors cancel_missed_queued_side_effects' SELECT:
// WHERE state='queued' ORDER BY scheduled_for (no second key). Ties keep the
// caller's row order (stable sort); the per-row decision (schedule missing or
// read_only → skip) stays in schedulerstore.CancelMissedQueued.
func MissedQueuedOrder(rows []schedulerstore.Occurrence) []schedulerstore.Occurrence {
	out := make([]schedulerstore.Occurrence, 0, len(rows))
	for _, row := range rows {
		if row.State == schedulerstore.Queued {
			out = append(out, row)
		}
	}
	sort.SliceStable(out, func(i, j int) bool { return out[i].ScheduledFor < out[j].ScheduledFor })
	return out
}

// ---- get-by-id guards ----

// ScheduleNotFound mirrors SchedulerError("SCHEDULE_NOT_FOUND", schedule_id):
// the message is the bare id.
func ScheduleNotFound(scheduleID string) *Error {
	return &Error{Code: "SCHEDULE_NOT_FOUND", Message: scheduleID}
}

// OccurrenceNotFound mirrors SchedulerError("OCCURRENCE_NOT_FOUND", occurrence_id).
func OccurrenceNotFound(occurrenceID string) *Error {
	return &Error{Code: "OCCURRENCE_NOT_FOUND", Message: occurrenceID}
}

// ---- due selection ----

// DueSource supplies the two lookups the repository performs inside its own
// transaction: the occurrence already sitting at the LATEST due timestamp, and
// the caller-generated ids for a fresh insert.
//
// Existing is called with the due_plan latest timestamp (the value the owner's
// SELECT ... WHERE schedule_id=? AND scheduled_for=? binds). PlanDue computes it
// through schedulerlogic.DuePlan, so the port and schedulerstore.EnqueueDue share
// one due-plan implementation.
type DueSource interface {
	Existing(scheduleID string, latest float64) *schedulerstore.Occurrence
	NewIDs(scheduleID string) (occurrenceID, requestID string)
}

// DueItem is one planned result of the recover/poll pass.
type DueItem struct {
	ScheduleID string
	Name       string
	Result     schedulerstore.EnqueueDueResult
}

// PlanDue mirrors the loop shared by SchedulerService.recover() and poll():
// schedules in list_schedules order, enqueue_due per schedule, keep only the
// truthy (planned) results, and stop the whole pass on the first error — the
// owner lets the exception escape, so schedules after the failure are not
// visited while the writes already made stay committed. The returned partial
// list is additive observability (Python loses it).
//
// A disabled schedule is skipped before any due math, exactly like enqueue_due's
// `if not schedule["enabled"]: return None`. The pre-pass due_plan below is the
// same pure schedulerlogic.DuePlan EnqueueDue runs (called twice, once for the
// existing-row lookup key); NewIDs is drawn once per visited enabled schedule,
// which is one uuid-pair per schedule rather than per insert (ids are opaque
// uuids, so this is not observable in the projection).
func PlanDue(schedules []Schedule, now float64, recovery bool, source DueSource) ([]DueItem, error) {
	items := []DueItem{}
	for _, schedule := range schedules {
		if !schedule.Enabled {
			continue
		}
		plan, err := schedulerlogic.DuePlan(schedule.Spec.LogicSpec(), schedule.NextRunAt, now)
		if err != nil {
			return items, err
		}
		var existing *schedulerstore.Occurrence
		if plan.Count > 0 && plan.HasLatest {
			existing = source.Existing(schedule.ScheduleID, plan.Latest)
		}
		occurrenceID, requestID := source.NewIDs(schedule.ScheduleID)
		result, err := schedulerstore.EnqueueDue(schedulerstore.EnqueueDueInput{
			ScheduleID:      schedule.ScheduleID,
			Spec:            schedule.Spec.LogicSpec(),
			ReadOnly:        schedule.Spec.ReadOnly != nil && *schedule.Spec.ReadOnly,
			Enabled:         schedule.Enabled,
			NextRunAt:       schedule.NextRunAt,
			Now:             now,
			Recovery:        recovery,
			Existing:        existing,
			NewOccurrenceID: occurrenceID,
			NewRequestID:    requestID,
		})
		if err != nil {
			return items, err
		}
		if result.Planned {
			items = append(items, DueItem{ScheduleID: schedule.ScheduleID, Name: schedule.Spec.Name, Result: result})
		}
	}
	return items, nil
}

// DispatchLimit mirrors _dispatch's claim_queued(max(0, max_concurrency-active)).
func DispatchLimit(active, maxConcurrency int) int {
	return max(0, maxConcurrency-active)
}

// ---- board / health ----

// Board mirrors SchedulerService.board: every schedule in list_schedules order
// merged as {schedule_id, enabled, **spec.to_dict(), next_run_at, created_at,
// updated_at} with +inf next_run_at rendered as null, then the occurrence page
// (list_occurrences ordering + limit guard, delegated to schedulerstore) and the
// collections.Counter state counts over THAT page (first-seen order).
func Board(schedules []Schedule, occurrences []schedulerstore.Occurrence, limit int) (runevents.Obj, error) {
	page, err := schedulerstore.ListOccurrences(occurrences, "", "", limit)
	if err != nil {
		return nil, err
	}
	rows := make([]any, 0, len(schedules))
	for _, schedule := range schedules {
		nextRun, err := nextRunISO(schedule.NextRunAt)
		if err != nil {
			return nil, err
		}
		row := runevents.Obj{
			{Key: "schedule_id", Value: schedule.ScheduleID},
			{Key: "enabled", Value: schedule.Enabled},
		}
		for _, field := range schedule.Spec.ToObj() {
			row = append(row, field)
		}
		row = append(row,
			runevents.Field{Key: "next_run_at", Value: nextRun},
			runevents.Field{Key: "created_at", Value: schedule.CreatedAt},
			runevents.Field{Key: "updated_at", Value: schedule.UpdatedAt})
		rows = append(rows, row)
	}
	occurrenceRows := make([]any, 0, len(page))
	for i := range page {
		obj, err := OccurrenceObj(page[i])
		if err != nil {
			return nil, err
		}
		occurrenceRows = append(occurrenceRows, obj)
	}
	counts, err := CountStates(page)
	if err != nil {
		return nil, err
	}
	return runevents.Obj{
		{Key: "schedules", Value: rows},
		{Key: "occurrences", Value: occurrenceRows},
		{Key: "counts", Value: counts},
	}, nil
}

func nextRunISO(value float64) (any, error) {
	if math.IsInf(value, 0) {
		return nil, nil
	}
	iso, err := schedulerlogic.ISOTime(value)
	if err != nil {
		return nil, err
	}
	return iso, nil
}

// CountStates mirrors dict(Counter(item["state"] for item in occurrences)):
// first-seen state order, integer counts.
func CountStates(occurrences []schedulerstore.Occurrence) (runevents.Obj, error) {
	obj := runevents.Obj{}
	index := map[string]int{}
	for _, occurrence := range occurrences {
		position, seen := index[occurrence.State]
		if !seen {
			index[occurrence.State] = len(obj)
			obj = append(obj, runevents.Field{Key: occurrence.State, Value: int64(1)})
			continue
		}
		obj[position].Value = obj[position].Value.(int64) + 1
	}
	return obj, nil
}

// StateCount is one GROUP BY state pair of repository.health().
type StateCount struct {
	State string
	Count int64
}

// Health mirrors repository.health(): {ok: true, schema_version, schedules,
// occurrences (the GROUP BY pairs in the caller's row order), outbox_pending}.
func Health(scheduleCount int64, stateCounts []StateCount, outboxPending int64) runevents.Obj {
	occurrences := runevents.Obj{}
	for _, pair := range stateCounts {
		occurrences = append(occurrences, runevents.Field{Key: pair.State, Value: pair.Count})
	}
	return runevents.Obj{
		{Key: "ok", Value: true},
		{Key: "schema_version", Value: int64(2)},
		{Key: "schedules", Value: scheduleCount},
		{Key: "occurrences", Value: occurrences},
		{Key: "outbox_pending", Value: outboxPending},
	}
}

// ---- event DTO ----

// EventDTO mirrors list_events' row -> envelope projection: json.loads(
// envelope_json). Numbers decode as json.Number so integers stay exact (the
// envelope's seq/schema_version are ints). Key order is not preserved (Go maps);
// the envelope's own byte order is schedulerstore's EnvelopeJSON contract.
func EventDTO(envelopeJSON string) (map[string]any, error) {
	decoder := json.NewDecoder(strings.NewReader(envelopeJSON))
	decoder.UseNumber()
	var value map[string]any
	if err := decoder.Decode(&value); err != nil {
		return nil, err
	}
	return value, nil
}
