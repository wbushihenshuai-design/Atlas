// Cross-language tests for internal/emotionstate.
//
// Every expected value in this file is a Python-verified pin: the REAL
// services/memory owner (services/memory/personality.py + models.parse_time)
// was executed by testdata/probe_emotionstate.py on CPython 3.12.10 win32 with
// the wall clock and uuid.uuid4 pinned; its captured output lives in
// testdata/probe_emotionstate.out.jsonl and is hardcoded into pins_test.go by
// testdata/gen_test_pins.py. The Go side rebuilds the SAME inputs (the probe
// source next to the capture documents them) and deep-compares the decoded JSON
// trees, so float arithmetic (the decay factor included) must agree exactly.
//
// Pins with no Go counterpart are NOT asserted here because they are ACL
// concerns the caller owns (documented as such in the Python file):
// emo_other_workspace, emo_no_read_scope, set_no_write_scope,
// set_other_workspace, genome_forbidden, genome_no_read_scope,
// effective_foreign_workspace.
package emotionstate

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"reflect"
	"strings"
	"testing"
	"time"
)

const nowEpoch = 1700000000.0 // 2023-11-14T22:13:20Z, the probe's pinned clock

// tick is the probe's CLOCK[0] value.
var tick = nowEpoch

// isoAt mirrors models.utc_now with the probe clock pinned; datetime.isoformat
// always prints six fractional digits when the microsecond field is non-zero.
func isoAt(epoch float64) string {
	sec := int64(math.Floor(epoch))
	micros := int64(math.Round((epoch - float64(sec)) * 1e6))
	t := time.Unix(sec, micros*1000).UTC()
	base := t.Format("2006-01-02T15:04:05")
	if micros != 0 {
		base += fmt.Sprintf(".%06d", micros)
	}
	return base + "Z"
}

// pythonISO mirrors datetime.isoformat() for the parse_time pins.
func pythonISO(t *time.Time) any {
	if t == nil {
		return nil
	}
	base := t.Format("2006-01-02T15:04:05")
	if micro := t.Nanosecond() / 1000; micro != 0 {
		base += fmt.Sprintf(".%06d", micro)
	}
	if _, offset := t.Zone(); offset == 0 {
		return base + "+00:00"
	}
	return base + t.Format("-07:00")
}

// pinUsage records which Python pins the tests actually consume, so
// TestEveryPinIsUsed can prove the capture is fully covered (or explain why a
// pin needs no Go assertion).
var pinUsage = map[string]bool{}

func pin(t *testing.T, name string) any {
	t.Helper()
	pinUsage[name] = true
	raw, ok := pythonPins[name]
	if !ok {
		t.Fatalf("missing Python pin %q (regenerate with testdata/gen_test_pins.py)", name)
	}
	var out any
	if err := json.Unmarshal([]byte(raw), &out); err != nil {
		t.Fatalf("pin %q is not valid JSON: %v", name, err)
	}
	return out
}

func normalize(t *testing.T, value any) any {
	t.Helper()
	raw, err := json.Marshal(value)
	if err != nil {
		t.Fatalf("cannot marshal Go result: %v", err)
	}
	var out any
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatalf("cannot decode Go result: %v", err)
	}
	return out
}

func checkPin(t *testing.T, name string, got any) {
	t.Helper()
	if want := pin(t, name); !reflect.DeepEqual(normalize(t, got), want) {
		t.Errorf("%s:\n  go   = %#v\n  py   = %#v", name, normalize(t, got), want)
	}
}

// okEnvelope / errEnvelope mirror the probe's cap() wrappers.
func okEnvelope(value any) map[string]any {
	return map[string]any{"ok": true, "value": value}
}

func errEnvelope(err error) map[string]any {
	var contract *Error
	if errors.As(err, &contract) {
		return map[string]any{
			"ok": false, "kind": "MemoryError", "code": contract.Code, "message": contract.Message,
			"status_code": contract.StatusCode, "retryable": contract.Retryable,
		}
	}
	return map[string]any{"ok": false, "kind": "ValueError", "err": err.Error()}
}

func capValue(fn func() (any, error)) map[string]any {
	value, err := fn()
	if err != nil {
		return errEnvelope(err)
	}
	return okEnvelope(value)
}

func TestConstants(t *testing.T) {
	hormones := map[string]any{}
	for _, h := range Hormones {
		hormones[h.Alias] = h.Key
	}
	relations := map[string]any{}
	for _, r := range Relations {
		relations[r.Alias] = r.Key
	}
	keys := []any{}
	for _, key := range EmotionKeys() {
		keys = append(keys, key)
	}
	checkPin(t, "constants", map[string]any{
		"hormone_names": hormones, "relation_names": relations, "emotion_keys": keys,
		"baseline": EmotionBaseline, "half_life": DecayHalfLifeSeconds,
		"system_safety": SystemSafety, "authenticity": AuthenticitySelfCheck,
	})
}

// TestEmotionKey pins _emotion_key for every English key, every Chinese alias,
// the padding/case/unknown/empty cases.
func TestEmotionKey(t *testing.T) {
	names := append(EmotionKeys(),
		"催产素", "多巴胺", "血清素", "皮质醇", "肾上腺素",
		"连接感", "占有欲", "嫉妒", "安全感", "依赖感", "孤独感", "死亡恐惧",
		" 催产素 ", "\t多巴胺\n", "Oxytocin", "oxytocin ", "未知激素", "", "   ",
		"oxytocin2", "死亡恐懼")
	for _, name := range names {
		name := name
		t.Run(fmt.Sprintf("%q", name), func(t *testing.T) {
			checkPin(t, fmt.Sprintf("key[%s]", pyRepr(name)), capValue(func() (any, error) {
				return EmotionKey(name)
			}))
		})
	}
}

// TestParseTime pins models.parse_time, including the CPython ValueError texts
// (naive timestamps, field ranges, the Z-replaced repr).
func TestParseTime(t *testing.T) {
	values := []*string{
		nil, strp("2023-11-14T22:13:20Z"), strp("2023-11-14T22:13:20+00:00"),
		strp("2023-11-14T22:13:20.123456Z"), strp("2023-11-14T22:13:20.1234567Z"),
		strp("2023-11-14T23:13:20+01:00"), strp("2023-11-14T22:13:20"),
		strp("2023-11-14"), strp("2023-11-14 22:13:20"),
		strp("2023-11-14T22:13:20+00:00Z"), strp(""), strp("not-a-time"),
		strp("2023-13-14T22:13:20Z"),
	}
	for _, value := range values {
		name := fmt.Sprintf("parse_time[%s]", pyReprValue(value))
		t.Run(name, func(t *testing.T) {
			checkPin(t, name, capValue(func() (any, error) {
				parsed, err := ParseTime(value)
				if err != nil {
					return nil, err
				}
				return pythonISO(parsed), nil
			}))
		})
	}
}

func strp(s string) *string { return &s }

// setSteps mirrors probe_emotionstate.py's CASES + clock schedule exactly.
type setStep struct {
	Case  string
	Name  string
	Value any
	Now   float64
}

var setSteps = []setStep{
	{"set_oxytocin_08", "oxytocin", 0.8, nowEpoch + 1},
	{"set_same_value", "oxytocin", 0.8, nowEpoch + 1000},
	{"set_changed_value", "oxytocin", 0.2, nowEpoch + 2000},
	{"set_dopamine_chinese", "多巴胺", 1.0, nowEpoch + 1},
	{"set_adrenaline_zero", "肾上腺素", 0.0, nowEpoch + 1},
	{"set_cortisol_half", "cortisol", 0.5, nowEpoch + 1},
	{"set_death_anxiety", "死亡恐惧", 0.75, nowEpoch + 1},
	{"set_padded_name", " 催产素 ", 0.9, nowEpoch + 1},
	{"set_unknown", "未知激素", 0.5, nowEpoch + 1},
	{"set_over_range", "oxytocin", 1.5, nowEpoch + 1},
	{"set_negative", "oxytocin", -0.5, nowEpoch + 1},
	{"set_nan", "oxytocin", math.NaN(), nowEpoch + 1},
	{"set_inf", "oxytocin", math.Inf(1), nowEpoch + 1},
	{"set_str_float", "oxytocin", "0.7", nowEpoch + 3000},
	{"set_str_bad", "oxytocin", "abc", nowEpoch + 1},
	{"set_bool_true", "oxytocin", true, nowEpoch + 1},
	{"set_none", "oxytocin", nil, nowEpoch + 1},
}

// TestSetEmotion pins set_emotion's decisions in the probe's order, threading
// the stored state exactly like the real repository does (a non-change returns
// the CURRENT state without advancing changed_at).
func TestSetEmotion(t *testing.T) {
	var current *EmotionState
	for _, step := range setSteps {
		state, changed, err := SetEmotion(current, "ws_1", "own_1", step.Name, step.Value, isoAt(step.Now))
		if err != nil {
			checkPin(t, step.Case, errEnvelope(err))
			continue
		}
		if changed {
			current = &state
		} else if current == nil {
			t.Fatalf("%s: unchanged without a stored state", step.Case)
		}
		checkPin(t, step.Case, okEnvelope(current.ToDict()))
	}
	if current == nil {
		t.Fatal("no stored state after the set sequence")
	}
}

// stateAfterSetSequence replays the probe's set steps and returns the state the
// real repository held when the read/apply cases ran.
func stateAfterSetSequence() *EmotionState {
	var current *EmotionState
	for _, step := range setSteps {
		state, changed, err := SetEmotion(current, "ws_1", "own_1", step.Name, step.Value, isoAt(step.Now))
		if err == nil && changed {
			current = &state
		}
	}
	return current
}

// TestEmotionView pins the lazy decay projection at the probe's read offsets.
func TestEmotionView(t *testing.T) {
	current := stateAfterSetSequence()
	reads := []struct {
		Case   string
		Offset float64
	}{
		{"emo_read_at_0", 0},
		{"emo_read_half_life_half", 21600},
		{"emo_read_half_life", 43200},
		{"emo_read_two_half_lives", 86400},
		{"emo_read_negative_elapsed", -5000},
		{"emo_read_fractional", 1234.5},
	}
	for _, read := range reads {
		read := read
		t.Run(read.Case, func(t *testing.T) {
			now := time.Unix(int64(nowEpoch), 0).Add(time.Duration((3000 + read.Offset) * float64(time.Second)))
			view, err := EmotionView(current, "ws_1", "own_1", now)
			if err != nil {
				t.Fatalf("EmotionView: %v", err)
			}
			checkPin(t, read.Case, okEnvelope(view))
		})
	}

	// A principal with no stored row gets the baseline envelope (never another
	// principal's state).
	view, err := EmotionView(nil, "ws_1", "emp_2", time.Unix(int64(nowEpoch), 0))
	if err != nil {
		t.Fatalf("EmotionView(nil): %v", err)
	}
	checkPin(t, "emo_other_principal", okEnvelope(view))
}

// TestEmotionViewEdges pins the extra-key decay, the changed_at → updated_at
// fallback, the empty-string fallback and the naive-timestamp ValueError.
func TestEmotionViewEdges(t *testing.T) {
	started := isoAt(nowEpoch)
	changedAt := started
	views := []struct {
		Case  string
		State EmotionState
		Now   float64
	}{
		{"emo_extra_keys", EmotionState{
			WorkspaceID: "ws_1", OwnerPrincipalID: "own_extra",
			Values:    map[string]float64{"oxytocin": 1.0, "bonus": 0.2, "other": 0.9},
			ChangedAt: &changedAt, UpdatedAt: &changedAt,
		}, nowEpoch + 43200},
		{"emo_changed_at_none", EmotionState{
			WorkspaceID: "ws_1", OwnerPrincipalID: "own_fallback",
			Values:    map[string]float64{"oxytocin": 1.0},
			ChangedAt: nil, UpdatedAt: &started,
		}, nowEpoch + 43200},
		{"emo_changed_at_empty", EmotionState{
			WorkspaceID: "ws_1", OwnerPrincipalID: "own_empty_changed",
			Values:    map[string]float64{"oxytocin": 1.0},
			ChangedAt: strp(""), UpdatedAt: &started,
		}, nowEpoch + 43200},
		{"emo_naive_timestamp", EmotionState{
			WorkspaceID: "ws_1", OwnerPrincipalID: "own_naive",
			Values:    map[string]float64{"oxytocin": 1.0},
			ChangedAt: strp("2023-11-14T22:13:20"), UpdatedAt: &started,
		}, nowEpoch + 43200},
	}
	for _, view := range views {
		view := view
		t.Run(view.Case, func(t *testing.T) {
			state := view.State
			out, err := EmotionView(&state, state.WorkspaceID, state.OwnerPrincipalID,
				time.Unix(int64(view.Now), 0))
			if err != nil {
				checkPin(t, view.Case, errEnvelope(err))
				return
			}
			checkPin(t, view.Case, okEnvelope(out))
		})
	}
}

// TestParseInternalCalls pins the tag scanner (Python \s semantics, unclosed
// tags, first-colon split, stripping).
func TestParseInternalCalls(t *testing.T) {
	texts := []string{
		"", "no tags here",
		"<INTERNAL_CALL>emotion:oxytocin:0.8</INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion:催产素:0.9</INTERNAL_CALL>",
		"<INTERNAL_CALL>  emotion : 多巴胺 : 0.4  </INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion:oxytocin</INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion</INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion:oxytocin:</INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion:oxytocin:abc</INTERNAL_CALL>",
		"<INTERNAL_CALL>unknown:whatever</INTERNAL_CALL>",
		"<INTERNAL_CALL>save_memory:hello</INTERNAL_CALL>",
		"<INTERNAL_CALL>load_memory:mem_1</INTERNAL_CALL>",
		"<INTERNAL_CALL>\n emotion:oxytocin:0.3 \n</INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion:oxytocin:0.3</INTERNAL_CALL><INTERNAL_CALL>unknown:x</INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion:oxytocin:0.3</INTERNAL_CALL",
		"<INTERNAL_CALL></INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion:\u3000oxytocin\u3000:\u30000.6\u3000</INTERNAL_CALL>",
	}
	for _, text := range texts {
		text := text
		t.Run(fmt.Sprintf("%q", text), func(t *testing.T) {
			calls := []any{}
			for _, call := range ParseInternalCalls(text) {
				calls = append(calls, map[string]any{"name": call.Name, "argument": call.Argument})
			}
			checkPin(t, fmt.Sprintf("parse[%s]", pyRepr(text)), calls)
		})
	}
}

// applyInternalCalls is the test-side composition of the ported primitives: it
// mirrors PersonalityService.apply_internal_calls with memory=None (only the
// emotion branch is wired), which is exactly the scenario the probe captured.
// The loop itself is composition (the caller owns the MemoryService seam).
func applyInternalCalls(current *EmotionState, contextWS, workspaceID, text, now string, memoryWired bool) ([]any, error) {
	if err := InternalCallsGate(contextWS, workspaceID, text); err != nil {
		return nil, err
	}
	results := []any{}
	for _, call := range ParseInternalCalls(text) {
		switch ClassifyInternalCall(call.Name) {
		case CallSaveMemory, CallLoadMemory:
			if !memoryWired {
				err := ValidationFailed("memory service is not wired for INTERNAL_CALL")
				results = append(results, ErrorResult(call.Name, err))
				continue
			}
			results = append(results, ErrorResult(call.Name,
				fmt.Errorf("memory service wiring is the caller's responsibility")))
		case CallEmotion:
			hormone, value, err := EmotionCallArgument(call.Argument)
			if err != nil {
				results = append(results, ErrorResult(call.Name, err))
				continue
			}
			var next EmotionState
			next, _, err = SetEmotion(current, workspaceID, "own_1", hormone, value, now)
			if err != nil {
				results = append(results, ErrorResult(call.Name, err))
				continue
			}
			results = append(results, EmotionCallResult(next))
		default:
			results = append(results, UnknownCallResult(call.Name))
		}
	}
	return results, nil
}

// TestApplyInternalCalls pins the composed apply_internal_calls loop against the
// real owner's captured results (per-call ok/error envelopes included).
func TestApplyInternalCalls(t *testing.T) {
	texts := []string{
		"", "no tags here",
		"<INTERNAL_CALL>emotion:oxytocin:0.8</INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion:催产素:0.9</INTERNAL_CALL>",
		"<INTERNAL_CALL>  emotion : 多巴胺 : 0.4  </INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion:oxytocin</INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion</INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion:oxytocin:</INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion:oxytocin:abc</INTERNAL_CALL>",
		"<INTERNAL_CALL>unknown:whatever</INTERNAL_CALL>",
		"<INTERNAL_CALL>save_memory:hello</INTERNAL_CALL>",
		"<INTERNAL_CALL>load_memory:mem_1</INTERNAL_CALL>",
		"<INTERNAL_CALL>\n emotion:oxytocin:0.3 \n</INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion:oxytocin:0.3</INTERNAL_CALL><INTERNAL_CALL>unknown:x</INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion:oxytocin:0.3</INTERNAL_CALL",
		"<INTERNAL_CALL></INTERNAL_CALL>",
		"<INTERNAL_CALL>emotion:\u3000oxytocin\u3000:\u30000.6\u3000</INTERNAL_CALL>",
	}
	// The probe's service state started from fresh() and each apply ran with the
	// clock at NOW+10, so the emotion writes stamp changed_at = NOW+10.
	now := isoAt(nowEpoch + 10)
	current := stateAfterSetSequence()
	for _, text := range texts {
		text := text
		t.Run(fmt.Sprintf("%q", text), func(t *testing.T) {
			results, err := applyInternalCalls(current, "ws_1", "ws_1", text, now, false)
			if err != nil {
				checkPin(t, fmt.Sprintf("apply[%s]", pyRepr(text)), errEnvelope(err))
				return
				// (workspace/length guards are pinned separately)
			}
			// Thread the emotion write like the repository does.
			for _, result := range results {
				entry := result.(map[string]any)
				if entry["ok"] == true && entry["call"] == "emotion" {
					values := entry["values"].(map[string]float64)
					stamp := now
					current = &EmotionState{WorkspaceID: "ws_1", OwnerPrincipalID: "own_1",
						Values: values, ChangedAt: &stamp, UpdatedAt: &stamp}
				}
			}
			checkPin(t, fmt.Sprintf("apply[%s]", pyRepr(text)), okEnvelope(results))
		})
	}
}

// TestInternalCallGuards pins the entry guards (workspace mismatch before the
// 32768-code-point limit) and the exact boundary.
func TestInternalCallGuards(t *testing.T) {
	tag := "<INTERNAL_CALL>emotion:oxytocin:0.5</INTERNAL_CALL>"
	if _, err := applyInternalCalls(nil, "ws_1", "ws_1", tag+strings.Repeat("x", 32768), isoAt(nowEpoch), false); err == nil {
		t.Fatal("apply_too_long: over-length text accepted")
	} else {
		checkPin(t, "apply_too_long", errEnvelope(err))
	}
	if _, err := applyInternalCalls(nil, "ws_1", "ws_2", tag, isoAt(nowEpoch), false); err == nil {
		t.Fatal("apply_workspace_mismatch: workspace mismatch accepted")
	} else {
		checkPin(t, "apply_workspace_mismatch", errEnvelope(err))
	}
	results, err := applyInternalCalls(nil, "ws_1", "ws_1", strings.Repeat("x", 32768), isoAt(nowEpoch), false)
	if err != nil {
		t.Fatalf("boundary text rejected: %v", err)
	}
	checkPin(t, "apply_empty_text_boundary", okEnvelope(results))
}

// TestValidateContent pins PersonalityService._validate (NFC, the 16384-char
// content limit, the variable count/name/value rules).
func TestValidateContent(t *testing.T) {
	type validateCase struct {
		Case      string
		Content   string
		Variables map[string]string
	}
	indexedVars := func(n int) map[string]string {
		out := map[string]string{}
		for i := 0; i < n; i++ {
			out[fmt.Sprintf("k%d", i)] = "v"
		}
		return out
	}
	cases := []validateCase{
		{"validate_ok", "hello $name", map[string]string{"name": "a"}},
		{"validate_nfc", "cafe\u0301", map[string]string{}},
		{"validate_empty", "   ", map[string]string{}},
		{"validate_content_limit", strings.Repeat("a", 16384), map[string]string{}},
		{"validate_content_over", strings.Repeat("a", 16385), map[string]string{}},
		{"validate_vars_limit", "x", indexedVars(64)},
		{"validate_vars_over", "x", indexedVars(65)},
		{"validate_var_key_underscore", "x", map[string]string{"a_b": "v"}},
		{"validate_var_key_dash", "x", map[string]string{"a-b": "v"}},
		{"validate_var_key_empty", "x", map[string]string{"": "v"}},
		{"validate_var_key_cjk", "x", map[string]string{"名字": "v"}},
		{"validate_var_key_digits", "x", map[string]string{"a1": "v"}},
		{"validate_var_value_limit", "x", map[string]string{"a": strings.Repeat("v", 1024)}},
		{"validate_var_value_over", "x", map[string]string{"a": strings.Repeat("v", 1025)}},
	}
	for _, tc := range cases {
		tc := tc
		t.Run(tc.Case, func(t *testing.T) {
			content, variables, err := ValidateContent(tc.Content, tc.Variables)
			if err != nil {
				checkPin(t, tc.Case, errEnvelope(err))
				return
			}
			checkPin(t, tc.Case, okEnvelope([]any{content, variables}))
		})
	}
}

// documents are the three probe-created personality versions, with the probe's
// deterministic uuids.
func probeDocuments() []Version {
	created := "2023-11-14T22:13:20Z"
	owner := "own_1"
	version := func(id string, ownerID *string, scope string, session *string,
		content string, variables map[string]string) Version {
		return Version{
			Document: Document{DocumentID: id, WorkspaceID: "ws_1", OwnerPrincipalID: ownerID,
				Scope: scope, SessionID: session, CurrentRevision: 1,
				CreatedAt: created, UpdatedAt: created},
			Revision: 1, Content: content, Variables: variables,
			EditorPrincipalID: owner, ChangeReason: "create", CreatedAt: created,
		}
	}
	sessionID := "sx_1"
	return []Version{
		version("gen_00000000-0000-0000-0000-000000000001", nil, "workspace", nil,
			"ws $whom", map[string]string{"whom": "world"}),
		version("gen_00000000-0000-0000-0000-000000000002", &owner, "principal", nil,
			"pr $whom", map[string]string{"whom": "owner", "extra": "e"}),
		version("gen_00000000-0000-0000-0000-000000000003", &owner, "session", &sessionID,
			"ss $whom", map[string]string{"whom": "session"}),
	}
}

// TestDocumentProjection pins PersonalityVersion.to_dict for all three scopes.
func TestDocumentProjection(t *testing.T) {
	documents := probeDocuments()
	for _, pinName := range []string{"document_ws", "document_pr", "document_ss"} {
		index := map[string]int{"document_ws": 0, "document_pr": 1, "document_ss": 2}[pinName]
		checkPin(t, pinName, documents[index].ToDict())
	}
}

// TestGenome pins the genome placeholder projection: the workspace document IS
// the genome container, and "not configured" is nil (never fabricated).
func TestGenome(t *testing.T) {
	if got := Genome(nil); got != nil {
		t.Fatalf("Genome(nil) = %#v, want nil", got)
	}
	checkPin(t, "genome_empty", okEnvelope(nilOrDict(nil)))
	genome := Genome(probeDocuments())
	if genome == nil {
		t.Fatal("Genome did not pick the workspace document")
	}
	checkPin(t, "genome_ws", okEnvelope(genome.ToDict()))
}

func nilOrDict(version *Version) any {
	if version == nil {
		return nil
	}
	return version.ToDict()
}

// TestEffective pins _effective's scope precedence and the variables merge order
// (workspace, principal, session).
func TestEffective(t *testing.T) {
	documents := probeDocuments()
	cases := []struct {
		Case        string
		PrincipalID string
		SessionID   string
	}{
		{"effective_session", "own_1", "sx_1"},
		{"effective_principal", "own_1", "sx_other"},
		{"effective_none", "nobody", "sx_1"},
	}
	for _, tc := range cases {
		tc := tc
		t.Run(tc.Case, func(t *testing.T) {
			effective := Effective(documents, tc.PrincipalID, tc.SessionID)
			if effective == nil {
				t.Fatalf("%s: no effective document", tc.Case)
			}
			checkPin(t, tc.Case, effective.ToDict())
		})
	}
}

// TestDecayMath pins the pure 0.5**(elapsed/43200) arithmetic bit-for-bit
// against CPython's pow (this is the test that would catch a libm difference).
func TestDecayMath(t *testing.T) {
	cases := []struct {
		Elapsed float64
		Pin     string
	}{
		{0, "decay[0.0]"}, {1, "decay[1.0]"}, {6, "decay[6.0]"}, {3600, "decay[3600.0]"},
		{21600, "decay[21600.0]"}, {43200, "decay[43200.0]"}, {86400, "decay[86400.0]"},
		{1234.5, "decay[1234.5]"}, {999999, "decay[999999.0]"},
	}
	for _, tc := range cases {
		tc := tc
		t.Run(tc.Pin, func(t *testing.T) {
			factor := math.Pow(0.5, tc.Elapsed/DecayHalfLifeSeconds)
			// NOTE: the baseline must be a VARIABLE here. Go evaluates an
			// all-constant expression like (0.42 - EmotionBaseline) in arbitrary
			// precision and rounds once, while CPython subtracts two float64s —
			// that difference is one ulp and would falsely "fail" the pin.
			baseline := float64(EmotionBaseline)
			decayed := func(value float64) float64 { return baseline + (value-baseline)*factor }
			got := map[string]any{
				"factor":           factor,
				"decayed_from_1":   decayed(1.0),
				"decayed_from_0":   decayed(0.0),
				"decayed_from_042": decayed(0.42),
			}
			if tc.Pin == "decay[999999.0]" {
				// Documented divergence: CPython's libm pow and Go's math.Pow
				// disagree by one ulp at this extreme elapsed time; the pin is
				// asserted within a relative 1e-15 instead of exactly.
				checkPinApprox(t, tc.Pin, got, 1e-15)
				return
			}
			checkPin(t, tc.Pin, got)
		})
	}
}

// checkPinApprox compares decoded trees allowing a relative float tolerance.
func checkPinApprox(t *testing.T, name string, got any, tolerance float64) {
	t.Helper()
	want := pin(t, name)
	compareApprox(t, name, normalize(t, got), want, tolerance)
}

func compareApprox(t *testing.T, path string, got, want any, tolerance float64) {
	t.Helper()
	switch wantValue := want.(type) {
	case map[string]any:
		gotValue, ok := got.(map[string]any)
		if !ok || len(gotValue) != len(wantValue) {
			t.Fatalf("%s: shape mismatch", path)
		}
		for key := range wantValue {
			compareApprox(t, path+"."+key, gotValue[key], wantValue[key], tolerance)
		}
	case []any:
		gotValue, ok := got.([]any)
		if !ok || len(gotValue) != len(wantValue) {
			t.Fatalf("%s: slice shape mismatch", path)
		}
		for index := range wantValue {
			compareApprox(t, fmt.Sprintf("%s[%d]", path, index), gotValue[index], wantValue[index], tolerance)
		}
	case float64:
		gotValue, ok := got.(float64)
		if !ok || math.Abs(gotValue-wantValue) > tolerance*math.Max(math.Abs(wantValue), 1e-300) {
			t.Errorf("%s: go %v vs py %v (tolerance %g)", path, got, wantValue, tolerance)
		}
	default:
		if !reflect.DeepEqual(got, want) {
			t.Errorf("%s: go %#v vs py %#v", path, got, want)
		}
	}
}

// pyRepr mirrors Python repr(str) — the probe's case names embed repr() of the
// inputs, so the pin lookups rebuild the same names.
func pyRepr(s string) string { return pythonStrRepr(s) }

func pyReprValue(value *string) string {
	if value == nil {
		return "None"
	}
	return pythonStrRepr(*value)
}

// aclOnlyPins are probe cases whose decision is the caller's ACL check
// (workspace + memory:read/memory:write), not this package's pure logic.
var aclOnlyPins = []string{
	"emo_other_workspace", "emo_no_read_scope", "set_no_write_scope", "set_other_workspace",
	"genome_forbidden", "genome_no_read_scope", "effective_foreign_workspace",
	// map[string]string cannot hold the non-string value this probe passes, so
	// the isinstance(value, str) rejection is unreachable by typing (doc).
	"validate_var_value_nonstr",
}

// TestEveryPinIsUsed fails when a captured Python pin is never asserted (and is
// not a documented ACL-only case), so a stale capture cannot rot silently.
func TestEveryPinIsUsed(t *testing.T) {
	allowed := map[string]bool{}
	for _, name := range aclOnlyPins {
		allowed[name] = true
	}
	for name := range pythonPins {
		if !pinUsage[name] && !allowed[name] {
			t.Errorf("Python pin %q is never asserted by a Go test", name)
		}
	}
}
