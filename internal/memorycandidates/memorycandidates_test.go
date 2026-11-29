package memorycandidates

// Cross-language alignment: every "Python-verified" value below was produced by
// running the REAL services/memory/service.py + repository.py + models.py on
// CPython 3.12.10 (win32, NumPy 2.5.1) from the repo root via
// internal/memorycandidates/testdata/probe_memorycandidates.py (output captured
// in probe_memorycandidates.out.jsonl; two consecutive runs byte-match), with
// no source modification. The probe drives a real SQLiteMemoryRepository on a
// throwaway ":memory:" db with a fake embedding adapter (real EmbeddingProfile
// + zero vectors), utc_now frozen to "2026-01-02T03:04:05.123456Z" and
// deterministic candidate/memory ids.
//
// Mirrored quirks pinned here (documented in the package doc, not "fixed"):
// CandidateMemory has no runtime validation (an invalid kind proposes fine and
// fails only at approve, as a BARE ValueError that router._errors converts to
// 400 VALIDATION_FAILED); approve's stale message differs from correct/reject's
// repository message; correct normalizes BEFORE the revision guard; reflect
// filters with raw str.strip and can leave earlier candidates persisted when a
// later observation fails propose.

import (
	"errors"
	"reflect"
	"strconv"
	"strings"
	"testing"
)

const frozenISO = "2026-01-02T03:04:05.123456Z"

func sp(s string) *string { return &s }

func asMemError(t *testing.T, err error) *Error {
	t.Helper()
	var me *Error
	if !errors.As(err, &me) {
		t.Fatalf("expected *memorycandidates.Error, got %T: %v", err, err)
	}
	return me
}

func checkMemError(t *testing.T, err error, status int, code, message string) {
	t.Helper()
	me := asMemError(t, err)
	if me.StatusCode != status || me.Code != code || me.Message != message || me.Retryable {
		t.Errorf("err = %d/%s/%q retryable=%v; Python-verified %d/%s/%q retryable=false",
			me.StatusCode, me.Code, me.Message, me.Retryable, status, code, message)
	}
}

func proposed(id, text string) *Candidate {
	return &Candidate{
		CandidateID: id, WorkspaceID: "ws_probe", OwnerPrincipalID: "p_probe",
		SourceRunID: sp("run_probe"), Kind: "fact", Text: text,
		Status: Proposed, Revision: 1, CreatedAt: frozenISO, UpdatedAt: frozenISO,
	}
}

func TestProposeCrossLanguage(t *testing.T) {
	// Python-verified probe propose[nfc_keeps_whitespace]: NFC is applied but
	// whitespace is KEPT (normalize_text does not strip the returned text).
	in := ProposeInput{
		CandidateID: "cand_0001", WorkspaceID: "ws_probe", OwnerPrincipalID: "p_probe",
		SessionID: sp("s_1"), ContextRunID: sp("run_probe"), Kind: "fact",
		Text: "  e\u0301 café  ", Now: frozenISO,
	}
	got, err := Propose(in)
	want := Candidate{
		CandidateID: "cand_0001", WorkspaceID: "ws_probe", OwnerPrincipalID: "p_probe",
		SessionID: sp("s_1"), SourceRunID: sp("run_probe"), Kind: "fact",
		Text: "  é café  ", Status: Proposed, Revision: 1, CreatedAt: frozenISO, UpdatedAt: frozenISO,
	}
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Errorf("Propose = %+v,%v; Python-verified %+v", got, err, want)
	}
	// explicit source_run_id wins over context.run_id
	in.SourceRunID = sp("run_explicit")
	in.CandidateID = "cand_0002"
	got, _ = Propose(in)
	if got.SourceRunID == nil || *got.SourceRunID != "run_explicit" {
		t.Errorf("source_run_id = %v; Python-verified run_explicit", got.SourceRunID)
	}
	// Python-verified probe propose[empty|spaces|sep_control|too_long]
	for _, text := range []string{"", " \t\n", "\u001c"} {
		_, err := Propose(ProposeInput{Text: text, Now: frozenISO})
		checkMemError(t, err, 400, "VALIDATION_FAILED", "text must be a non-empty string")
	}
	_, err = Propose(ProposeInput{Text: strings.Repeat("x", 32769), Now: frozenISO})
	checkMemError(t, err, 400, "VALIDATION_FAILED", "text exceeds 32768 characters")
	got, err = Propose(ProposeInput{Text: strings.Repeat("x", 32768), Now: frozenISO})
	if err != nil || got.Status != Proposed || got.Revision != 1 || len(got.Text) != 32768 {
		t.Errorf("Propose(32768) = %v; Python-verified ok proposed revision 1", err)
	}
	// Python-verified probe propose[invalid_kind_proposes]: NO kind validation
	// at propose time (CandidateMemory has no __post_init__).
	got, err = Propose(ProposeInput{Kind: "not_a_kind", Text: "bogus kind", Now: frozenISO})
	if err != nil || got.Kind != "not_a_kind" || got.Status != Proposed || got.Revision != 1 {
		t.Errorf("Propose(invalid kind) = %+v,%v; Python-verified proposed revision 1", got, err)
	}
}

func TestLookupCrossLanguage(t *testing.T) {
	// Python-verified probe approve[foreign_workspace|foreign_owner|absent]:
	// all three are NOT_FOUND "memory candidate not found".
	c := proposed("cand_0001", "guarded")
	if err := Lookup(c, "ws_probe", "p_probe"); err != nil {
		t.Errorf("Lookup(owner) = %v; Python-verified ok", err)
	}
	checkMemError(t, Lookup(nil, "ws_probe", "p_probe"), 404, "NOT_FOUND", "memory candidate not found")
	checkMemError(t, Lookup(c, "ws_other", "p_probe"), 404, "NOT_FOUND", "memory candidate not found")
	checkMemError(t, Lookup(c, "ws_probe", "p_other"), 404, "NOT_FOUND", "memory candidate not found")
}

func TestCorrectCrossLanguage(t *testing.T) {
	// Python-verified probe correct[ok]: revision 1→2, NFC text, updated_at only.
	c := proposed("cand_0001", "original")
	got, err := Correct(c, "  new e\u0301  ", 1, frozenISO)
	if err != nil || got.Text != "  new é  " || got.Revision != 2 || got.UpdatedAt != frozenISO ||
		got.CreatedAt != frozenISO || got.Status != Proposed || got.CandidateID != "cand_0001" {
		t.Errorf("Correct = %+v,%v; Python-verified '  new é  ' revision 2", got, err)
	}
	if c.Revision != 1 || c.Text != "original" {
		t.Error("Correct mutated the input candidate; Python replace() keeps the original")
	}
	// Python-verified probe correct[stale|after_promote|after_reject]
	_, err = Correct(c, "again", 99, frozenISO)
	checkMemError(t, err, 409, "REVISION_CONFLICT", "candidate is stale, absent, or already reviewed")
	promoted := *c
	promoted.Status = Promoted
	promoted.Revision = 3
	_, err = Correct(&promoted, "post approve", 3, frozenISO)
	checkMemError(t, err, 409, "REVISION_CONFLICT", "candidate is stale, absent, or already reviewed")
	rejected := *c
	rejected.Status = Rejected
	rejected.Revision = 2
	_, err = Correct(&rejected, "post reject", 2, frozenISO)
	checkMemError(t, err, 409, "REVISION_CONFLICT", "candidate is stale, absent, or already reviewed")
	// Python-verified probe correct[invalid_text_stale_order]: normalize BEFORE
	// the revision guard → VALIDATION_FAILED even with a stale revision.
	_, err = Correct(c, "   ", 99, frozenISO)
	checkMemError(t, err, 400, "VALIDATION_FAILED", "text must be a non-empty string")
}

func TestApproveCrossLanguage(t *testing.T) {
	// Python-verified probe approve[ok]: full record + promoted candidate.
	c := proposed("cand_0001", "  café é  ")
	c.Kind = "preference"
	c.SessionID = sp("s_9")
	prom, err := Approve(c, 1, "principal", "mem_0002", "emb_probe", frozenISO)
	if err != nil {
		t.Fatal(err)
	}
	wantRecord := Record{
		MemoryID: "mem_0002", WorkspaceID: "ws_probe", OwnerPrincipalID: "p_probe",
		SessionID: sp("s_9"), SourceRunID: sp("run_probe"), Kind: "preference",
		Text: "  café é  ", Visibility: "principal", Revision: 1,
		EmbeddingProfileID: "emb_probe", EmbeddingStatus: "ready",
		ContentSHA256: "1cfeb00b1758b0d70a9bc45c4078d5082a038bf92367b2d4528add82df6642b8",
		CreatedAt:     frozenISO, UpdatedAt: frozenISO, ExpiresAt: nil,
	}
	if !reflect.DeepEqual(prom.Record, wantRecord) {
		t.Errorf("Record = %+v; Python-verified %+v", prom.Record, wantRecord)
	}
	if prom.Candidate.Status != Promoted || prom.Candidate.Revision != 2 || prom.Candidate.UpdatedAt != frozenISO ||
		prom.Candidate.CreatedAt != frozenISO || prom.Candidate.Text != "  café é  " {
		t.Errorf("promoted candidate = %+v; Python-verified promoted revision 2", prom.Candidate)
	}
	if c.Status != Proposed || c.Revision != 1 {
		t.Error("Approve mutated the input candidate; Python dataclasses are frozen")
	}
	// visibility parameter carries through
	prom, err = Approve(proposed("cand_x", "workspace visible"), 1, "workspace", "mem_x", "emb_probe", frozenISO)
	if err != nil || prom.Record.Visibility != "workspace" {
		t.Errorf("visibility = %v,%v; Python-verified workspace", prom.Record.Visibility, err)
	}
	// Python-verified probe approve[stale_revision|already_promoted|after_reject]:
	// the SERVICE message ("candidate is stale or already reviewed").
	_, err = Approve(proposed("cand_s", "truly stale"), 99, "principal", "mem_s", "emb_probe", frozenISO)
	checkMemError(t, err, 409, "REVISION_CONFLICT", "candidate is stale or already reviewed")
	promoted := proposed("cand_p", "already promoted")
	promoted.Status = Promoted
	promoted.Revision = 2
	_, err = Approve(promoted, 2, "principal", "mem_p", "emb_probe", frozenISO)
	checkMemError(t, err, 409, "REVISION_CONFLICT", "candidate is stale or already reviewed")
	rejected := proposed("cand_r", "rejected first")
	rejected.Status = Rejected
	rejected.Revision = 2
	_, err = Approve(rejected, 2, "principal", "mem_r", "emb_probe", frozenISO)
	checkMemError(t, err, 409, "REVISION_CONFLICT", "candidate is stale or already reviewed")
	// Python-verified probe approve[invalid_kind|invalid_visibility]: bare
	// ValueError in Python (router → 400 VALIDATION_FAILED); candidate stays
	// proposed because MemoryRecord validation runs BEFORE promotion.
	bad := proposed("cand_0006", "bad kind")
	bad.Kind = "not_a_kind"
	_, err = Approve(bad, 1, "principal", "mem_b", "emb_probe", frozenISO)
	checkMemError(t, err, 400, "VALIDATION_FAILED", "invalid memory kind or visibility")
	if bad.Status != Proposed || bad.Revision != 1 {
		t.Errorf("invalid-kind candidate = %+v; Python-verified unchanged proposed revision 1", bad)
	}
	_, err = Approve(proposed("cand_v", "bad visibility"), 1, "public", "mem_v", "emb_probe", frozenISO)
	checkMemError(t, err, 400, "VALIDATION_FAILED", "invalid memory kind or visibility")
}

func TestRejectCrossLanguage(t *testing.T) {
	// Python-verified probe reject[ok]: rejected, revision 2.
	c := proposed("cand_0001", "hello")
	got, err := Reject(c, 1, frozenISO)
	if err != nil || got.Status != Rejected || got.Revision != 2 || got.UpdatedAt != frozenISO || got.Text != "hello" {
		t.Errorf("Reject = %+v,%v; Python-verified rejected revision 2", got, err)
	}
	// Python-verified probe reject[stale|already_rejected|after_promote]: the
	// REPOSITORY message — reject has no service pre-check (unlike approve).
	_, err = Reject(c, 99, frozenISO)
	checkMemError(t, err, 409, "REVISION_CONFLICT", "candidate is stale, absent, or already reviewed")
	rejected := *c
	rejected.Status = Rejected
	rejected.Revision = 2
	_, err = Reject(&rejected, 2, frozenISO)
	checkMemError(t, err, 409, "REVISION_CONFLICT", "candidate is stale, absent, or already reviewed")
	promoted := *c
	promoted.Status = Promoted
	promoted.Revision = 2
	_, err = Reject(&promoted, 2, frozenISO)
	checkMemError(t, err, 409, "REVISION_CONFLICT", "candidate is stale, absent, or already reviewed")
}

func TestForgetCrossLanguage(t *testing.T) {
	// Python-verified probe forget[absent|foreign_owner]: NOT_FOUND envelope.
	if err := Forget(true); err != nil {
		t.Errorf("Forget(present) = %v; Python-verified ok", err)
	}
	checkMemError(t, Forget(false), 404, "NOT_FOUND", "memory candidate not found")
}

func TestReflectCrossLanguage(t *testing.T) {
	// Python-verified probe reflect[100_ok|101|101_all_blank|strip_filter].
	items := make([]string, 100)
	for i := range items {
		items[i] = "obs " + strconv.Itoa(i)
	}
	got, err := Reflect(items)
	if err != nil || len(got) != 100 || got[0] != "obs 0" || got[99] != "obs 99" {
		t.Errorf("Reflect(100) = %d items,%v; Python-verified 100 (obs 0..obs 99)", len(got), err)
	}
	_, err = Reflect(append(items, "one more"))
	checkMemError(t, err, 400, "VALIDATION_FAILED", "one reflection run is bounded to 100 candidate observations")
	blank := make([]string, 101)
	for i := range blank {
		blank[i] = "   "
	}
	_, err = Reflect(blank)
	checkMemError(t, err, 400, "VALIDATION_FAILED", "one reflection run is bounded to 100 candidate observations")
	// raw str.strip filter (U+001C/U+001F are whitespace); texts stay RAW
	got, err = Reflect([]string{"", "  ", "\u001c", "ok", " é ", "\u001cx\u001f"})
	if err != nil || !reflect.DeepEqual(got, []string{"ok", " é ", "\u001cx\u001f"}) {
		t.Errorf("Reflect(filter) = %q,%v; Python-verified [ok, ' é ', '\\x1cx\\x1f']", got, err)
	}
	// Python-verified probe reflect[partial_side_effect]: the long observation
	// passes the strip filter and fails Propose; Python persists earlier
	// candidates before raising (effectful owner concern, documented).
	got, err = Reflect([]string{"first ok", strings.Repeat("x", 32769)})
	if err != nil || len(got) != 2 {
		t.Fatalf("Reflect(partial) = %q,%v; Python-verified both texts pass the filter", got, err)
	}
	if _, err := Propose(ProposeInput{Text: got[0], Now: frozenISO}); err != nil {
		t.Errorf("Propose(first) = %v; Python-verified persisted", err)
	}
	_, err = Propose(ProposeInput{Text: got[1], Now: frozenISO})
	checkMemError(t, err, 400, "VALIDATION_FAILED", "text exceeds 32768 characters")
}

func TestListCrossLanguage(t *testing.T) {
	// Python-verified probe list: (created_at, candidate_id) TEXT ordering,
	// proposed-only default, workspace filter, service owner filter.
	mk := func(id, ws, owner, status, created string) Candidate {
		return Candidate{CandidateID: id, WorkspaceID: ws, OwnerPrincipalID: owner,
			Kind: "fact", Text: "t", Status: status, Revision: 1, CreatedAt: created, UpdatedAt: created}
	}
	rows := []Candidate{
		mk("cand_b", "ws_probe", "p_probe", Proposed, "2026-01-01T00:00:00Z"),
		mk("cand_a", "ws_probe", "p_probe", Proposed, "2026-01-01T00:00:00Z"),
		mk("cand_c", "ws_probe", "p_probe", Proposed, "2026-01-02T00:00:00Z"),
		mk("cand_d", "ws_probe", "p_probe", Promoted, "2025-12-31T00:00:00Z"),
		mk("cand_e", "ws_probe", "p_probe", Rejected, "2026-01-03T00:00:00Z"),
		mk("cand_f", "ws_other", "p_probe", Proposed, "2026-01-01T00:00:00Z"),
		mk("cand_g", "ws_probe", "p_other", Proposed, "2026-01-01T00:00:00Z"),
	}
	ids := func(cs []Candidate) []string {
		out := []string{}
		for _, c := range cs {
			out = append(out, c.CandidateID)
		}
		return out
	}
	if got := ids(List(rows, "ws_probe", false)); !reflect.DeepEqual(got, []string{"cand_a", "cand_b", "cand_g", "cand_c"}) {
		t.Errorf("List(default) = %v; Python-verified [cand_a cand_b cand_g cand_c]", got)
	}
	if got := ids(List(rows, "ws_probe", true)); !reflect.DeepEqual(got, []string{"cand_d", "cand_a", "cand_b", "cand_g", "cand_c", "cand_e"}) {
		t.Errorf("List(history) = %v; Python-verified [cand_d cand_a cand_b cand_g cand_c cand_e]", got)
	}
	if got := ids(FilterOwner(List(rows, "ws_probe", false), "p_probe")); !reflect.DeepEqual(got, []string{"cand_a", "cand_b", "cand_c"}) {
		t.Errorf("FilterOwner(p_probe) = %v; Python-verified [cand_a cand_b cand_c]", got)
	}
	if got := ids(FilterOwner(List(rows, "ws_probe", false), "p_other")); !reflect.DeepEqual(got, []string{"cand_g"}) {
		t.Errorf("FilterOwner(p_other) = %v; Python-verified [cand_g]", got)
	}
}

func TestContentSHA256CrossLanguage(t *testing.T) {
	// Python-verified probe sha[*]: models.content_sha256 (NFC then sha256).
	cases := []struct{ text, want string }{
		{"hello", "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"},
		{"e\u0301", "4a99557e4033c3539de2eb65472017cad5f9557f7a0625a09f1c3f6e2ba69c4c"},
		{"中文☕", "ceb07354991b0dbe693ec2382c1504260e3c0a8f8e881567cd427ddc2c2dba74"},
		{"  padded  ", "3d4a55719d2ebc89e0e90d5c6ca663ba4871cb0aa98603cf716bf343db149465"},
	}
	for _, tc := range cases {
		got, err := ContentSHA256(tc.text)
		if err != nil || got != tc.want {
			t.Errorf("ContentSHA256(%q) = %s,%v; Python-verified %s", tc.text, got, err, tc.want)
		}
	}
	_, err := ContentSHA256("   ")
	if err == nil || err.Error() != "text must be a non-empty string" {
		t.Errorf("ContentSHA256(blank) = %v; Python-verified bare ValueError", err)
	}
}
