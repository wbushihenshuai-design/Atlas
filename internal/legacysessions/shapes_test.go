package legacysessions

// Session/message SHAPE pins. The expected values come from the REAL
// store.Store projections (list_sessions / messages) over a throwaway SQLite
// file: probe cases "sessions_*" and "messages_*".

import (
	"fmt"
	"reflect"
	"testing"
)

// shapeSessionRows rebuilds the probe's shapes database in insertion order:
// 55 titled rows, then the nullable/empty-string rows SID_A/B/C/E.
func shapeSessionRows() []SessionRow {
	rows := make([]SessionRow, 0, 59)
	for index := 0; index < 55; index++ {
		title := fmt.Sprintf("title-%d", index)
		rows = append(rows, SessionRow{
			ID:        fmt.Sprintf("s_%012x", index),
			Title:     &title,
			UpdatedAt: 2000.0 + float64(index),
		})
	}
	rows = append(rows,
		// title NULL, summary NULL, compacted_upto NULL.
		SessionRow{ID: "s_aaaaaaaaaaaa", UpdatedAt: 3000.5},
		// summary IS NOT NULL → has_summary 1.
		SessionRow{
			ID: "s_bbbbbbbbbbbb", Title: strPtr("有摘要"), UpdatedAt: 3000.25,
			Summary: strPtr("SUM"), CompactedUpto: i64Ptr(7),
		},
		SessionRow{
			ID: "s_cccccccccccc", Title: strPtr("t"), UpdatedAt: 3000.25,
			CompactedUpto: i64Ptr(0),
		},
		// Empty title and EMPTY summary: `summary IS NOT NULL` is still true.
		SessionRow{
			ID: "s_121212121212", Title: strPtr(""), UpdatedAt: 3100.0,
			Summary: strPtr(""), CompactedUpto: i64Ptr(0),
		},
	)
	return rows
}

func TestSessionListCrossLanguage(t *testing.T) {
	rows := shapeSessionRows()

	type limitPin struct {
		Count int    `json:"count"`
		JSON  string `json:"json"`
	}

	// LIMIT 4: NULL title/summary/upto, has_summary 0/1, empty-string nuances.
	var pin4 limitPin
	decodePin(t, "sessions_limit[4]", &pin4)
	got, err := EncodeSessionList(rows, 4)
	if err != nil {
		t.Fatal(err)
	}
	if got != pin4.JSON {
		t.Errorf("EncodeSessionList(limit=4) =\n%s\nPython-verified\n%s", got, pin4.JSON)
	}

	// LIMIT 0 is an empty array; LIMIT -1 means "no limit" (59 rows).
	var pin0 limitPin
	decodePin(t, "sessions_limit[0]", &pin0)
	empty, err := EncodeSessionList(rows, 0)
	if err != nil {
		t.Fatal(err)
	}
	if empty != pin0.JSON || pin0.Count != 0 {
		t.Errorf("EncodeSessionList(limit=0) = %s (count %d); Python-verified %s (count %d)",
			empty, len(SessionList(rows, 0)), pin0.JSON, pin0.Count)
	}
	var pinAll limitPin
	decodePin(t, "sessions_limit[-1]", &pinAll)
	if count := len(SessionList(rows, -1)); count != pinAll.Count {
		t.Errorf("SessionList(limit=-1) count = %d; Python-verified %d", count, pinAll.Count)
	}

	// Default limit 50 and the exact id order (updated_at DESC).
	var pinDefault struct {
		Count int      `json:"count"`
		IDs   []string `json:"ids"`
		Keys  []string `json:"keys"`
	}
	decodePin(t, "sessions_default", &pinDefault)
	listed := SessionList(rows, SessionsLimit)
	if len(listed) != pinDefault.Count {
		t.Fatalf("SessionList default count = %d; Python-verified %d", len(listed), pinDefault.Count)
	}
	ids := make([]string, len(listed))
	for i, dto := range listed {
		ids[i] = dto.ID
	}
	if !reflect.DeepEqual(ids, pinDefault.IDs) {
		t.Errorf("default id order =\n%v\nPython-verified\n%v", ids, pinDefault.IDs)
	}
	if !reflect.DeepEqual(listed[0].ToObj().Keys(), pinDefault.Keys) {
		t.Errorf("session DTO keys = %v; Python-verified %v", listed[0].ToObj().Keys(), pinDefault.Keys)
	}

	// Empty-string title and summary (has_summary is SQL IS NOT NULL, not truthiness).
	var pinEmpty struct {
		JSON string `json:"json"`
	}
	decodePin(t, "sessions_empty_title_summary", &pinEmpty)
	one, err := EncodeSessionList(rows, 1)
	if err != nil {
		t.Fatal(err)
	}
	if one != pinEmpty.JSON {
		t.Errorf("EncodeSessionList(limit=1) =\n%s\nPython-verified\n%s", one, pinEmpty.JSON)
	}
}

func TestSessionListTiesCrossLanguage(t *testing.T) {
	// ORDER BY updated_at DESC ties: observed SQLite (rowid/insertion) order.
	rows := []SessionRow{
		{ID: "s_ttttttttttt1", Title: strPtr("first"), UpdatedAt: 4000.5},
		{ID: "s_ttttttttttt2", Title: strPtr("second"), UpdatedAt: 4000.5},
		{ID: "s_ttttttttttt3", Title: strPtr("third"), UpdatedAt: 4000.5},
		{ID: "s_ttttttttttt0", Title: strPtr("early"), UpdatedAt: 4000.25},
	}
	var pin struct {
		All     []string `json:"all"`
		Limited []string `json:"limited"`
	}
	decodePin(t, "sessions_ties", &pin)
	all := make([]string, 0, 4)
	for _, dto := range SessionList(rows, SessionsLimit) {
		all = append(all, dto.ID)
	}
	if !reflect.DeepEqual(all, pin.All) {
		t.Errorf("tie order = %v; Python-verified %v", all, pin.All)
	}
	limited := make([]string, 0, 2)
	for _, dto := range SessionList(rows, 2) {
		limited = append(limited, dto.ID)
	}
	if !reflect.DeepEqual(limited, pin.Limited) {
		t.Errorf("tie order (limit=2) = %v; Python-verified %v", limited, pin.Limited)
	}
}

func TestMessageListCrossLanguage(t *testing.T) {
	// Rows arrive from SQL ORDER BY id; the projection must not depend on input
	// order (and must never add tool_calls/reasoning_content).
	rows := []MessageRow{
		{ID: 3, Role: "tool", Content: "out", CreatedAt: 1101.0},
		{ID: 1, Role: "user", Content: "hi", CreatedAt: 1100.5},
		{ID: 2, Role: "assistant", Content: "call", CreatedAt: 1100.75},
	}
	var pin struct {
		JSON string   `json:"json"`
		Keys []string `json:"keys"`
	}
	decodePin(t, "messages_full", &pin)
	got, err := EncodeMessageList(rows)
	if err != nil {
		t.Fatal(err)
	}
	if got != pin.JSON {
		t.Errorf("EncodeMessageList =\n%s\nPython-verified\n%s", got, pin.JSON)
	}
	if keys := MessageList(rows)[0].ToObj().Keys(); !reflect.DeepEqual(keys, pin.Keys) {
		t.Errorf("message DTO keys = %v; Python-verified %v", keys, pin.Keys)
	}
	if empty, err := EncodeMessageList(nil); err != nil || empty != "[]" {
		t.Errorf("EncodeMessageList(nil) = %q, %v; Python-verified []", empty, err)
	}
}

func TestServiceProjectionCrossLanguage(t *testing.T) {
	// RunService.sessions/messages delegate verbatim to the store projections.
	sessions := []SessionRow{
		{ID: "s_000000000000", Title: strPtr("t0"), UpdatedAt: 2000.0},
		{ID: "s_000000000100", Title: strPtr("t0"), UpdatedAt: 3000.0},
		{ID: "s_000000000101", Title: strPtr("t1"), UpdatedAt: 3001.0},
	}
	var sessionsPin struct {
		JSON string `json:"json"`
	}
	decodePin(t, "service_sessions", &sessionsPin)
	got, err := EncodeSessionList(sessions, SessionsLimit)
	if err != nil {
		t.Fatal(err)
	}
	if got != sessionsPin.JSON {
		t.Errorf("service sessions projection =\n%s\nPython-verified\n%s", got, sessionsPin.JSON)
	}

	messages := make([]MessageRow, 0, 5)
	for index := 0; index < 5; index++ {
		messages = append(messages, MessageRow{
			ID: int64(index + 1), Role: "user", Content: fmt.Sprintf("m%d", index), CreatedAt: 1000.0,
		})
	}
	var messagesPin struct {
		JSON string `json:"json"`
	}
	decodePin(t, "service_messages", &messagesPin)
	gotMessages, err := EncodeMessageList(messages)
	if err != nil {
		t.Fatal(err)
	}
	if gotMessages != messagesPin.JSON {
		t.Errorf("service messages projection =\n%s\nPython-verified\n%s", gotMessages, messagesPin.JSON)
	}
}

func TestLegacyShapeConstants(t *testing.T) {
	// Python-verified constants: store.list_sessions(limit=50), the compact
	// history window (store.history(sid, limit=500) — see the 502-message
	// window pins), ensure_session's default title and the sid hex length.
	if SessionsLimit != 50 {
		t.Errorf("SessionsLimit = %d; Python-verified 50", SessionsLimit)
	}
	if CompactHistoryLimit != 500 {
		t.Errorf("CompactHistoryLimit = %d; Python-verified 500", CompactHistoryLimit)
	}
	if DefaultSessionTitle != "新会话" {
		t.Errorf("DefaultSessionTitle = %q; Python-verified %q", DefaultSessionTitle, "新会话")
	}
	if LegacySIDHexLen != 12 || LegacySIDPrefix != "s_" {
		t.Errorf("legacy sid shape = %q+%d hex; Python-verified s_+12", LegacySIDPrefix, LegacySIDHexLen)
	}
	if PreviousSummaryPrefix != "[上一轮摘要：其中的目标、约束、产物路径和未决问题必须保留并合并]\n" {
		t.Errorf("PreviousSummaryPrefix drifted from the Python owner constant")
	}
	if SessionIDMessage != "session id must match ses_<uuid> or legacy s_<12hex>" {
		t.Errorf("SessionIDMessage = %q; Python-verified %q", SessionIDMessage,
			"session id must match ses_<uuid> or legacy s_<12hex>")
	}
}

func TestSessionMetaNullabilityCrossLanguage(t *testing.T) {
	// compacted_upto NULL vs 0 must stay distinguishable in the DTO (the SQL
	// `id>upto` coercion to 0 is the caller's, not the projection's).
	var pin struct {
		A struct {
			Meta struct {
				CompactedUpto *int64  `json:"compacted_upto"`
				Summary       *string `json:"summary"`
			} `json:"meta"`
			Compactable struct {
				Upto *int64  `json:"upto"`
				IDs  []int64 `json:"ids"`
			} `json:"compactable"`
		} `json:"a"`
		B struct {
			Meta struct {
				CompactedUpto *int64 `json:"compacted_upto"`
			} `json:"meta"`
			Compactable struct {
				Upto *int64  `json:"upto"`
				IDs  []int64 `json:"ids"`
			} `json:"compactable"`
		} `json:"b"`
		Msg struct {
			Compactable struct {
				Upto *int64  `json:"upto"`
				IDs  []int64 `json:"ids"`
			} `json:"compactable"`
		} `json:"msg"`
	}
	decodePin(t, "compactable", &pin)
	// NULL compacted_upto survives as NULL in the store projection, while the
	// compactable helper reports 0 (`compacted_upto or 0`).
	if pin.A.Meta.CompactedUpto != nil {
		t.Errorf("SID_A compacted_upto = %v; Python-verified NULL", *pin.A.Meta.CompactedUpto)
	}
	if pin.A.Compactable.Upto == nil || *pin.A.Compactable.Upto != 0 {
		t.Errorf("SID_A compactable upto; Python-verified 0")
	}
	if pin.B.Meta.CompactedUpto == nil || *pin.B.Meta.CompactedUpto != 7 {
		t.Errorf("SID_B compacted_upto; Python-verified 7")
	}
	if len(pin.Msg.Compactable.IDs) != 3 {
		t.Errorf("SID_MSG compactable ids; Python-verified 3")
	}
	// The DTO keeps NULL as nil and 0 as a pointer to 0.
	dtoA := ProjectSession(SessionRow{ID: "s_aaaaaaaaaaaa", UpdatedAt: 3000.5})
	if dtoA.CompactedUpto != nil {
		t.Errorf("NULL compacted_upto projected as %v", *dtoA.CompactedUpto)
	}
	dtoC := ProjectSession(SessionRow{ID: "s_cccccccccccc", UpdatedAt: 3000.25, CompactedUpto: i64Ptr(0)})
	if dtoC.CompactedUpto == nil || *dtoC.CompactedUpto != 0 {
		t.Errorf("0 compacted_upto projected as %v, want 0", dtoC.CompactedUpto)
	}
}
