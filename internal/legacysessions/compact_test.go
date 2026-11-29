package legacysessions

// Compaction aggregation pins. Every case runs the REAL RunService.compact
// (probe cases "compact:<name>"): the payload/old/cutoff/history-after values
// were produced by the Python owner over a throwaway SQLite file, with a fake
// model seam. `used` was summed with the real execution.estimate_tokens.

import (
	"encoding/json"
	"fmt"
	"reflect"
	"testing"
)

type compactPin struct {
	Compactable struct {
		Upto   *int64  `json:"upto"`
		IDs    []int64 `json:"ids"`
		Count  *int    `json:"count"`
		First  *int64  `json:"first"`
		Last   *int64  `json:"last"`
		Digest string  `json:"digest"`
	} `json:"compactable"`
	MetaAfter struct {
		CompactedUpto *int64  `json:"compacted_upto"`
		Summary       *string `json:"summary"`
	} `json:"meta_after"`
	Used            int             `json:"used"`
	Payload         string          `json:"payload"`
	PayloadRecorded string          `json:"payload_recorded"`
	Old             json.RawMessage `json:"old"`
	HistoryBefore   json.RawMessage `json:"history_before"`
	HistoryAfter    json.RawMessage `json:"history_after"`
}

type digestPin struct {
	Count    int             `json:"count"`
	Digest   string          `json:"digest"`
	First    json.RawMessage `json:"first"`
	Last     json.RawMessage `json:"last"`
	Contents []string        `json:"contents"`
}

// plainFixture mirrors probe populate_plain(store, count): ids 1..count, role
// alternating user/assistant, content u<id>.
func plainFixture(count int) (history []ChatMessage, ids []int64) {
	history = make([]ChatMessage, 0, count)
	ids = make([]int64, 0, count)
	for index := 1; index <= count; index++ {
		role := "user"
		if index%2 == 0 {
			role = "assistant"
		}
		history = append(history, ChatMessage{"role": role, "content": fmt.Sprintf("u%d", index)})
		ids = append(ids, int64(index))
	}
	return history, ids
}

// windowFixture mirrors probe populate_window(total): history is the newest
// `limit` messages of the id list (store.history(sid, limit=500)).
func windowFixture(total, limit int) (history []ChatMessage, ids []int64) {
	ids = make([]int64, 0, total)
	for index := 1; index <= total; index++ {
		ids = append(ids, int64(index))
	}
	start := total - limit
	if start < 0 {
		start = 0
	}
	for index := start + 1; index <= total; index++ {
		history = append(history, ChatMessage{"role": "user", "content": fmt.Sprintf("m%d", index)})
	}
	return history, ids
}

func toolCallsFixture() ([]ChatMessage, []int64) {
	history := []ChatMessage{
		{"role": "user", "content": "hi"},
		{"role": "assistant", "content": "call", "tool_calls": []any{
			map[string]any{"id": "call_1", "type": "function",
				"function": map[string]any{"name": "ls", "arguments": "{}"}},
		}},
		{"role": "tool", "content": "out", "tool_call_id": "call_1", "name": "ls"},
		{"role": "user", "content": "again"},
		{"role": "assistant", "content": "ok"},
		{"role": "user", "content": "last"},
	}
	ids := []int64{1, 2, 3, 4, 5, 6}
	return history, ids
}

// historyAfter simulates the store's `WHERE id>?` filter using the pairing the
// store guarantees: history is the newest len(ids) messages of the id list.
func historyAfter(in CompactInput, cutoff int64) []ChatMessage {
	offset := len(in.CompactableIDs) - len(in.History)
	var out []ChatMessage
	for index, message := range in.History {
		if in.CompactableIDs[offset+index] > cutoff {
			out = append(out, message)
		}
	}
	return out
}

func asChatListOrNil(messages []ChatMessage) []any {
	if len(messages) == 0 {
		return nil
	}
	return asChatList(messages)
}

// assertCompactPlan runs PlanCompaction and checks every pinned consequence of
// the aggregation against caseName's probe record.
func assertCompactPlan(t *testing.T, caseName string, in CompactInput, summary string) (CompactPlan, compactPin) {
	t.Helper()
	var pin compactPin
	decodePin(t, caseName, &pin)

	plan := PlanCompaction(in)

	var payload struct {
		Compacted bool    `json:"compacted"`
		Summary   *string `json:"summary"`
		CompactAt int     `json:"compact_at"`
	}
	if err := json.Unmarshal([]byte(pin.Payload), &payload); err != nil {
		t.Fatalf("%s: payload pin does not decode: %v", caseName, err)
	}
	if plan.Compacted != payload.Compacted {
		t.Errorf("%s: Compacted = %v; Python-verified %v", caseName, plan.Compacted, payload.Compacted)
	}
	if plan.CompactAt != payload.CompactAt {
		t.Errorf("%s: CompactAt = %d; Python-verified %d", caseName, plan.CompactAt, payload.CompactAt)
	}
	if plan.Used != pin.Used {
		t.Errorf("%s: Used = %d; Python-verified %d", caseName, plan.Used, pin.Used)
	}

	// The frozen response body, byte for byte (including the null summary of the
	// not-compacted early returns).
	encoded, err := EncodeCompactResponse(plan, summary)
	if err != nil {
		t.Fatal(err)
	}
	if encoded != pin.Payload {
		t.Errorf("%s: response =\n%s\nPython-verified\n%s", caseName, encoded, pin.Payload)
	}
	if recorded, err := EncodeCompactResponse(plan, "[PINNED-SUMMARY]"); err != nil {
		t.Fatal(err)
	} else if recorded != pin.PayloadRecorded {
		t.Errorf("%s: recorded-run response =\n%s\nPython-verified\n%s", caseName, recorded, pin.PayloadRecorded)
	}

	// The exact `old` list handed to the summarizer (digest-mode cases pin it in
	// the caller instead).
	if pinOld, ok := pinMessageArray(t, pin.Old); ok {
		if len(pinOld) != len(plan.ToSummarize) {
			t.Errorf("%s: ToSummarize len = %d; Python-verified %d", caseName, len(plan.ToSummarize), len(pinOld))
		} else if !reflect.DeepEqual(emptyToNil(asChatListOrNil(plan.ToSummarize)), emptyToNil(pinOld)) {
			t.Errorf("%s: ToSummarize =\n%v\nPython-verified\n%v", caseName,
				asChatListOrNil(plan.ToSummarize), pinOld)
		}
	}

	// The compacted_upto cutoff (only written when compacted).
	if plan.Compacted {
		if pin.MetaAfter.CompactedUpto == nil || *pin.MetaAfter.CompactedUpto != plan.Cutoff {
			t.Errorf("%s: Cutoff = %d; Python-verified %v", caseName, plan.Cutoff, pin.MetaAfter.CompactedUpto)
		}
	} else if plan.Cutoff != 0 {
		t.Errorf("%s: Cutoff = %d for a not-compacted plan; Python never computes one", caseName, plan.Cutoff)
	}

	// history_before must be the same window the owner read.
	if want, ok := pinMessageArray(t, pin.HistoryBefore); ok {
		if !reflect.DeepEqual(emptyToNil(asChatListOrNil(in.History)), emptyToNil(want)) {
			t.Errorf("%s: history window does not match the probe fixture", caseName)
		}
	}

	// history_after: the store's `id>cutoff` filter applied to the fixture.
	if want, ok := pinMessageArray(t, pin.HistoryAfter); ok {
		if !reflect.DeepEqual(emptyToNil(asChatListOrNil(historyAfter(in, plan.Cutoff))), emptyToNil(want)) {
			t.Errorf("%s: history after cutoff =\n%v\nPython-verified\n%v", caseName,
				asChatListOrNil(historyAfter(in, plan.Cutoff)), want)
		}
	}
	return plan, pin
}

func TestCompactGatesCrossLanguage(t *testing.T) {
	history, ids := plainFixture(6)

	// Token gate: used (6) <= compact_at (100) → no compaction, summary null.
	plan, _ := assertCompactPlan(t, "compact:tokens_gate", CompactInput{
		History: history, CompactableIDs: ids, CompactAt: 100, KeepRecent: 2,
	}, "[PINNED-SUMMARY OK]")
	if plan.Compacted || plan.ToSummarize != nil || plan.IncludesPreviousSummary {
		t.Errorf("tokens gate: plan = %+v; Python-verified no compaction", plan)
	}

	// Size gate: len(history) 6 <= keep_recent+1 (11) → no compaction.
	plan, _ = assertCompactPlan(t, "compact:count_gate", CompactInput{
		History: history, CompactableIDs: ids, CompactAt: 1, KeepRecent: 10,
	}, "[PINNED-SUMMARY OK]")
	if plan.Compacted {
		t.Errorf("count gate compacted; Python-verified no compaction")
	}

	// No session row at all: history [] → used 0 → token gate (0 <= 1).
	plan, _ = assertCompactPlan(t, "compact:missing_session", CompactInput{
		CompactAt: 1, KeepRecent: 2,
	}, "[PINNED-SUMMARY OK]")
	if plan.Compacted || plan.Used != 0 || plan.HistoryCount != 0 {
		t.Errorf("missing session plan = %+v; Python-verified empty, not compacted", plan)
	}
}

func TestCompactHappyPathCrossLanguage(t *testing.T) {
	history, ids := plainFixture(6)
	plan, pin := assertCompactPlan(t, "compact:happy", CompactInput{
		History: history, CompactableIDs: ids, CompactAt: 3, KeepRecent: 2,
	}, "[PINNED-SUMMARY OK]")
	if !plan.Compacted || plan.IncludesPreviousSummary {
		t.Errorf("happy plan = %+v (must compact without a carry-forward header)", plan)
	}
	if plan.Cutoff != 4 || plan.Used != 6 || plan.HistoryCount != 6 {
		t.Errorf("happy cutoff/used/count = %d/%d/%d; Python-verified 4/6/6",
			plan.Cutoff, plan.Used, plan.HistoryCount)
	}
	if !reflect.DeepEqual(plan.KeepIDs, []int64{5, 6}) {
		t.Errorf("happy KeepIDs = %v; Python-verified [5 6] (ids[-keep_recent:])", plan.KeepIDs)
	}
	if pin.MetaAfter.Summary == nil || *pin.MetaAfter.Summary != "[PINNED-SUMMARY]" {
		t.Errorf("pin sanity: meta_after summary = %v", pin.MetaAfter.Summary)
	}
}

func TestCompactKeepRecentZeroCrossLanguage(t *testing.T) {
	history, ids := plainFixture(4)
	plan, _ := assertCompactPlan(t, "compact:keep_zero", CompactInput{
		History: history, CompactableIDs: ids, CompactAt: 1, KeepRecent: 0,
	}, "[PINNED-SUMMARY OK]")
	// keep_recent falsy → keep_ids empty → every history message is summarized
	// and the cutoff is the newest id.
	if len(plan.KeepIDs) != 0 {
		t.Errorf("KeepIDs = %v; Python-verified empty (falsy keep_recent)", plan.KeepIDs)
	}
	if plan.Cutoff != 4 || len(plan.ToSummarize) != 4 {
		t.Errorf("keep_zero cutoff/old = %d/%d; Python-verified 4/4", plan.Cutoff, len(plan.ToSummarize))
	}
}

func TestCompactKeepRecentNegativeCrossLanguage(t *testing.T) {
	history, ids := plainFixture(4)
	plan, _ := assertCompactPlan(t, "compact:keep_negative", CompactInput{
		History: history, CompactableIDs: ids, CompactAt: 1, KeepRecent: -1,
	}, "[PINNED-SUMMARY OK]")
	// Python `ids[-keep_recent:]` with keep_recent=-1 is ids[1:], so only the
	// OLDEST message is compacted and the cutoff is 1.
	if !reflect.DeepEqual(plan.KeepIDs, []int64{2, 3, 4}) {
		t.Errorf("KeepIDs = %v; Python-verified [2 3 4] (ids[1:])", plan.KeepIDs)
	}
	if plan.Cutoff != 1 || len(plan.ToSummarize) != 1 {
		t.Errorf("keep_negative cutoff/old = %d/%d; Python-verified 1/1", plan.Cutoff, len(plan.ToSummarize))
	}
}

func TestCompactPreviousSummaryCrossLanguage(t *testing.T) {
	history := []ChatMessage{
		{"role": "user", "content": "u3"},
		{"role": "assistant", "content": "u4"},
		{"role": "user", "content": "u5"},
		{"role": "assistant", "content": "u6"},
	}
	ids := []int64{3, 4, 5, 6}
	plan, _ := assertCompactPlan(t, "compact:previous_summary", CompactInput{
		History: history, CompactableIDs: ids, CompactAt: 3, KeepRecent: 2,
		PreviousSummary: strPtr("PREV-SUMMARY"),
	}, "[PINNED-SUMMARY OK]")
	if !plan.IncludesPreviousSummary || len(plan.ToSummarize) != 3 {
		t.Fatalf("previous summary not carried forward: %+v", plan)
	}
	first := plan.ToSummarize[0]
	if first["role"] != "system" ||
		first["content"] != PreviousSummaryPrefix+"PREV-SUMMARY" {
		t.Errorf("carry-forward message = %v; Python-verified system + prefix+summary", first)
	}
	// The empty string is falsy too: no header.
	noHeader := PlanCompaction(CompactInput{
		History: history, CompactableIDs: ids, CompactAt: 3, KeepRecent: 2, PreviousSummary: strPtr(""),
	})
	if noHeader.IncludesPreviousSummary || len(noHeader.ToSummarize) != 2 {
		t.Errorf("empty previous summary must be ignored: %+v", noHeader)
	}
}

func TestCompactToolCallsCrossLanguage(t *testing.T) {
	history, ids := toolCallsFixture()
	plan, _ := assertCompactPlan(t, "compact:tool_calls", CompactInput{
		History: history, CompactableIDs: ids, CompactAt: 3, KeepRecent: 2,
	}, "[PINNED-SUMMARY OK]")
	if plan.Used != 9 {
		t.Errorf("Used = %d; Python-verified 9", plan.Used)
	}
	// tool_calls/tool_call_id/name survive the pass-through untouched.
	if _, ok := plan.ToSummarize[1]["tool_calls"]; !ok {
		t.Errorf("tool_calls dropped from the summarizer input")
	}
	if plan.ToSummarize[2]["tool_call_id"] != "call_1" || plan.ToSummarize[2]["name"] != "ls" {
		t.Errorf("tool message fields dropped: %v", plan.ToSummarize[2])
	}
}

func TestCompactWindow500CrossLanguage(t *testing.T) {
	history, ids := windowFixture(502, CompactHistoryLimit)
	if len(history) != CompactHistoryLimit {
		t.Fatalf("history window = %d; owner reads store.history(limit=500)", len(history))
	}
	plan, pin := assertCompactPlan(t, "compact:window_500", CompactInput{
		History: history, CompactableIDs: ids, CompactAt: 1, KeepRecent: 2,
	}, "[PINNED-SUMMARY OK]")

	// THE documented edge case: the id list (502) is longer than the history
	// window (500), so the positional zip pairs the OLDEST ids (1..500) with the
	// newest 500 messages. keep_recent=2 protects ids 501/502, which are not even
	// paired — every paired message (including m501/m502) is summarized and the
	// cutoff is 500, leaving the two newest messages UN-compacted.
	if plan.Cutoff != 500 || len(plan.ToSummarize) != 500 {
		t.Errorf("cutoff/old = %d/%d; Python-verified 500/500", plan.Cutoff, len(plan.ToSummarize))
	}
	if !reflect.DeepEqual(plan.KeepIDs, []int64{501, 502}) {
		t.Errorf("KeepIDs = %v; Python-verified [501 502]", plan.KeepIDs)
	}
	var before digestPin
	if err := json.Unmarshal(pin.HistoryBefore, &before); err != nil {
		t.Fatalf("history_before digest pin does not decode: %v", err)
	}
	if before.Count != len(history) || before.Digest != convoDigest(history) {
		t.Errorf("history window digest = %s (count %d); Python-verified %s (count %d)",
			convoDigest(history), len(history), before.Digest, before.Count)
	}
	var old digestPin
	if err := json.Unmarshal(pin.Old, &old); err != nil {
		t.Fatalf("old digest pin does not decode: %v", err)
	}
	if old.Count != len(plan.ToSummarize) || old.Digest != convoDigest(plan.ToSummarize) {
		t.Errorf("summarizer input digest = %s (count %d); Python-verified %s (count %d)",
			convoDigest(plan.ToSummarize), len(plan.ToSummarize), old.Digest, old.Count)
	}
	var after digestPin
	if err := json.Unmarshal(pin.HistoryAfter, &after); err != nil {
		t.Fatalf("history_after digest pin does not decode: %v", err)
	}
	filtered := historyAfter(CompactInput{History: history, CompactableIDs: ids}, plan.Cutoff)
	contents := make([]string, len(filtered))
	for i, message := range filtered {
		contents[i], _ = message["content"].(string)
	}
	if !reflect.DeepEqual(contents, after.Contents) || convoDigest(filtered) != after.Digest {
		t.Errorf("history after cutoff = %v (%s); Python-verified %v (%s)",
			contents, convoDigest(filtered), after.Contents, after.Digest)
	}
}

func TestCompactWindow500KeepZeroCrossLanguage(t *testing.T) {
	history, ids := windowFixture(502, CompactHistoryLimit)
	plan, pin := assertCompactPlan(t, "compact:window_500_keep_zero", CompactInput{
		History: history, CompactableIDs: ids, CompactAt: 1, KeepRecent: 0,
	}, "[PINNED-SUMMARY OK]")
	// keep_recent=0 → cutoff over ALL ids (502) → nothing survives the watermark.
	if plan.Cutoff != 502 {
		t.Errorf("cutoff = %d; Python-verified 502", plan.Cutoff)
	}
	var after digestPin
	if err := json.Unmarshal(pin.HistoryAfter, &after); err != nil {
		t.Fatalf("history_after digest pin does not decode: %v", err)
	}
	if after.Count != 0 || len(after.Contents) != 0 {
		t.Errorf("history after cutoff = %d rows; Python-verified 0", after.Count)
	}
}

func TestCompactSecondRunNotCompactedCrossLanguage(t *testing.T) {
	// probe "summary_write": after the first compaction the remaining history is
	// u5,u6 (ids 5,6) → len 2 <= keep_recent+1 → no second compaction, and the
	// original message rows are still all present.
	var pin struct {
		MessagesRows string `json:"messages_rows"`
		History      string `json:"history"`
		Meta         struct {
			CompactedUpto *int64  `json:"compacted_upto"`
			Summary       *string `json:"summary"`
		} `json:"meta"`
		SecondCompact string `json:"second_compact"`
	}
	decodePin(t, "summary_write", &pin)
	plan := PlanCompaction(CompactInput{
		History:         []ChatMessage{{"role": "user", "content": "u5"}, {"role": "assistant", "content": "u6"}},
		CompactableIDs:  []int64{5, 6},
		CompactAt:       3,
		KeepRecent:      2,
		PreviousSummary: strPtr("[PINNED-SUMMARY OK]"),
	})
	encoded, err := EncodeCompactResponse(plan, "[PINNED-SUMMARY OK]")
	if err != nil {
		t.Fatal(err)
	}
	if encoded != pin.SecondCompact {
		t.Errorf("second compact = %s; Python-verified %s", encoded, pin.SecondCompact)
	}
	// The legacy message projection still returns every original row.
	rows := make([]MessageRow, 0, 6)
	for index := 1; index <= 6; index++ {
		role := "user"
		if index%2 == 0 {
			role = "assistant"
		}
		rows = append(rows, MessageRow{
			ID: int64(index), Role: role, Content: fmt.Sprintf("u%d", index),
			CreatedAt: 1000.0 + float64(index),
		})
	}
	projected, err := EncodeMessageList(rows)
	if err != nil {
		t.Fatal(err)
	}
	if projected != pin.MessagesRows {
		t.Errorf("messages projection =\n%s\nPython-verified\n%s", projected, pin.MessagesRows)
	}
	if pin.Meta.Summary == nil || *pin.Meta.Summary != "[PINNED-SUMMARY OK]" ||
		pin.Meta.CompactedUpto == nil || *pin.Meta.CompactedUpto != 4 {
		t.Errorf("pin sanity: meta = %+v", pin.Meta)
	}
}

func TestKeepIDsPythonSliceSemantics(t *testing.T) {
	ids := []int64{1, 2, 3, 4, 5, 6}
	cases := []struct {
		name string
		keep int
		want []int64
	}{
		{"zero_is_falsy", 0, nil},
		{"last_two", 2, []int64{5, 6}},
		{"keep_more_than_ids", 10, ids},
		{"negative_one", -1, []int64{2, 3, 4, 5, 6}},
		{"negative_beyond_length", -10, nil},
	}
	for _, testCase := range cases {
		testCase := testCase
		t.Run(testCase.name, func(t *testing.T) {
			if got := keepIDs(ids, testCase.keep); !reflect.DeepEqual(got, testCase.want) {
				t.Errorf("keepIDs(keep=%d) = %v; want %v (Python ids[-keep:])", testCase.keep, got, testCase.want)
			}
		})
	}
	if got := keepIDs([]int64{9}, 2); !reflect.DeepEqual(got, []int64{9}) {
		t.Errorf("keepIDs single = %v; want [9]", got)
	}
}

func TestPlanCompactionOldEmptyDefensive(t *testing.T) {
	// `if not old: return {"compacted": False, ...}` cannot fire in contract
	// (compactable ids ⊇ history), so this exercises the mirrored guard with a
	// contract-violating input: more history messages than compactable ids and
	// every paired id kept.
	plan := PlanCompaction(CompactInput{
		History: []ChatMessage{
			{"role": "user", "content": "xxxx"},
			{"role": "user", "content": "xxxx"},
			{"role": "user", "content": "xxxx"},
		},
		CompactableIDs: []int64{1},
		CompactAt:      0,
		KeepRecent:     1,
	})
	if plan.Compacted {
		t.Errorf("defensive old-empty guard did not fire: %+v", plan)
	}
	if plan.Used == 0 || plan.HistoryCount != 3 {
		t.Errorf("gates must have passed before the guard: used=%d count=%d", plan.Used, plan.HistoryCount)
	}
}
