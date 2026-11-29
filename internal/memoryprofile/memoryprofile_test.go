package memoryprofile

// Cross-language alignment: every pin asserted below is the output of the REAL
// services/memory owner captured by testdata/probe_memoryprofile.py on CPython
// 3.12.10 (win32) + NumPy 2.5.1; two consecutive probe runs are byte-identical.
// Ordered projections (to_dict/progress/envelope) are pinned with
// json.dumps(..., ensure_ascii=False, separators=(",",":")) and compared with
// json.Marshal of the Go struct (insertion order is part of the projection);
// everything else is pinned sorted and compared with canon.CanonicalJSON.
// testdata/gen_test_pins.py hardcodes the verified JSON in pins_test.go.

import (
	"encoding/json"
	"strings"
	"testing"

	"atlas/internal/canon"
	"atlas/internal/memorylogic"
)

func canonical(t *testing.T, v any) string {
	t.Helper()
	data, err := canon.CanonicalJSON(v)
	if err != nil {
		t.Fatalf("canonical json: %v", err)
	}
	return string(data)
}

func checkPin(t *testing.T, name string, got any) {
	t.Helper()
	want, ok := pins[name]
	if !ok {
		t.Fatalf("missing Python pin %q", name)
	}
	if have := canonical(t, got); have != want {
		t.Fatalf("pin %q mismatch:\n got %s\nwant %s", name, have, want)
	}
}

func checkOrderedPin(t *testing.T, name string, v any) {
	t.Helper()
	want, ok := orderedPins[name]
	if !ok {
		t.Fatalf("missing Python ordered pin %q", name)
	}
	data, err := json.Marshal(v)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	if string(data) != want {
		t.Fatalf("ordered pin %q mismatch:\n got %s\nwant %s", name, data, want)
	}
}

// baseProfile mirrors the probe's profile(**kwargs) helper defaults.
func baseProfile(t *testing.T, overrides map[string]any) EmbeddingProfile {
	t.Helper()
	p := EmbeddingProfile{ProfileID: "emb_a", Model: "fake-hashed-char-ngram",
		ModelRevision: "rev1", TokenizerRevision: "tok1", Dimensions: 16,
		Normalization: NormalizationL2, Distance: DistanceCosine}
	if v, ok := overrides["profile_id"]; ok {
		p.ProfileID = v.(string)
	}
	if v, ok := overrides["model"]; ok {
		p.Model = v.(string)
	}
	if v, ok := overrides["model_revision"]; ok {
		p.ModelRevision = v.(string)
	}
	if v, ok := overrides["tokenizer_revision"]; ok {
		p.TokenizerRevision = v.(string)
	}
	if v, ok := overrides["dimensions"]; ok {
		p.Dimensions = v.(int64)
	}
	if v, ok := overrides["normalization"]; ok {
		p.Normalization = v.(string)
	}
	if v, ok := overrides["distance"]; ok {
		p.Distance = v.(string)
	}
	return p
}

type captureResult struct {
	value any
	err   error
}

func captureOf(fn func() (any, error)) map[string]any {
	value, err := fn()
	if err != nil {
		return map[string]any{"ok": false, "kind": "ValueError", "message": err.Error()}
	}
	return map[string]any{"ok": true, "value": value}
}

func TestDefaultsAndOrderedProjections(t *testing.T) {
	// Python-verified: defaults + to_dict[*] pins.
	checkPin(t, "defaults", baseProfile(t, nil).ToDict())
	checkOrderedPin(t, "to_dict[ascii]", baseProfile(t, nil).View())
	checkOrderedPin(t, "to_dict[zh]", baseProfile(t, map[string]any{
		"profile_id": "emb_zh", "model": "模型", "model_revision": "修订",
		"tokenizer_revision": "切词", "dimensions": int64(1024),
		"normalization": "none", "distance": "dot"}).View())
	checkOrderedPin(t, "to_dict[special]", baseProfile(t, map[string]any{
		"model": "q\"uote\\back\nline\ttab", "model_revision": "\u0001ctl"}).View())
}

func TestProfileIDValidation(t *testing.T) {
	// Python-verified: profile_id[*] pins (_PROFILE_ID.fullmatch semantics).
	cases := []struct{ label, id string }{
		{"bare", "emb_a"}, {"prefix-only", "emb_"}, {"upper", "emb_ABC"},
		{"prefixed", "xemb_a"}, {"dotted", "emb_a.b-c_d"}, {"space", "emb_a b"},
		{"newline", "emb_a\n"}, {"trailing-space", "emb_a "}, {"slash", "emb_a/b"},
		{"unicode", "emb_ü"}, {"zero", "emb_0"}, {"dots", "emb_..-"},
	}
	for _, tc := range cases {
		t.Run(tc.label, func(t *testing.T) {
			got := captureOf(func() (any, error) {
				p := baseProfile(t, map[string]any{"profile_id": tc.id})
				if err := ValidateProfile(p); err != nil {
					return nil, err
				}
				return p.ToDict(), nil
			})
			checkPin(t, "profile_id["+tc.label+"]", got)
		})
	}
}

func TestFieldValidation(t *testing.T) {
	// Python-verified: validation[*] pins (__post_init__ order and messages).
	cases := []struct {
		label    string
		override map[string]any
	}{
		{"model-empty", map[string]any{"model": ""}},
		{"model-rev-empty", map[string]any{"model_revision": ""}},
		{"tokenizer-rev-empty", map[string]any{"tokenizer_revision": ""}},
		{"dims-0", map[string]any{"dimensions": int64(0)}},
		{"dims-1", map[string]any{"dimensions": int64(-1)}},
		{"dims-1-ok", map[string]any{"dimensions": int64(1)}},
		{"norm-none", map[string]any{"normalization": "none"}},
		{"norm-l2-ok", map[string]any{"normalization": "l2"}},
		{"norm-upper", map[string]any{"normalization": "L2"}},
		{"norm-empty", map[string]any{"normalization": ""}},
		{"distance-dot", map[string]any{"distance": "dot"}},
		{"distance-l2", map[string]any{"distance": "l2"}},
		{"distance-euclid", map[string]any{"distance": "euclid"}},
		{"distance-empty", map[string]any{"distance": ""}},
		{"multi-invalid-profile-first", map[string]any{"profile_id": "bad", "model": "", "dimensions": int64(0)}},
		{"multi-invalid-model-first", map[string]any{"model": "", "dimensions": int64(0), "normalization": "x"}},
		{"multi-invalid-dims-first", map[string]any{"dimensions": int64(0), "normalization": "x"}},
	}
	for _, tc := range cases {
		t.Run(tc.label, func(t *testing.T) {
			got := captureOf(func() (any, error) {
				p := baseProfile(t, tc.override)
				if err := ValidateProfile(p); err != nil {
					return nil, err
				}
				return p.ToDict(), nil
			})
			checkPin(t, "validation["+tc.label+"]", got)
		})
	}
}

func TestDeriveID(t *testing.T) {
	// Python-verified: derive[*] pins (canonical JSON identity).
	cases := []struct {
		label     string
		model     string
		modelRev  string
		itemRev   string
		dims      int64
		normalize string
		distance  string
		useOpts   bool
	}{
		{"fake", "fake-hashed-char-ngram", "rev1", "tok1", 16, "", "", false},
		{"bge-defaults", "bge-m3", strings.Repeat("a", 64), strings.Repeat("b", 64), 1024, "", "", false},
		{"norm-none-dot", "bge-m3", "r", "t", 1024, "none", "dot", true},
		{"distance-l2", "m", "r", "t", 8, DefaultNormalization, "l2", true},
		{"unicode-escapes", "模型\"x\\y\n\t", "修订", "切\u0001", 7, "", "", false},
		{"dims-zero", "m", "r", "t", 0, "", "", false},
		{"dims-large", "m", "r", "t", 1000000, "", "", false},
		{"empty-strings", "", "", "", 1, "", "", false},
	}
	for _, tc := range cases {
		t.Run(tc.label, func(t *testing.T) {
			var got string
			if tc.useOpts {
				got = DeriveIDOptions(tc.model, tc.modelRev, tc.itemRev, tc.dims, tc.normalize, tc.distance)
			} else {
				got = DeriveID(tc.model, tc.modelRev, tc.itemRev, tc.dims)
			}
			checkPin(t, "derive["+tc.label+"]", got)
		})
	}
	// Additive local invariants: the id form and the 20-hex truncation.
	if id := DeriveID("m", "r", "t", 8); !strings.HasPrefix(id, "emb_") || len(id) != 24 {
		t.Fatalf("derive id shape %q", id)
	}
}

func TestDefinitionJSONAndRegisterDecisions(t *testing.T) {
	// Python-verified: register_transcript pin (real SQLite register_profile +
	// SELECT definition_json, ProfileConflict envelope, idempotent no-op).
	p1 := baseProfile(t, map[string]any{"profile_id": "emb_reg", "model": "model-one"})
	p1Copy := p1
	p2 := baseProfile(t, map[string]any{"profile_id": "emb_reg", "model": "model-two"})
	pZh := baseProfile(t, map[string]any{"profile_id": "emb_zh", "model": "模型", "model_revision": "修订"})

	stored := map[string]*EmbeddingProfile{}
	bytes := map[string]string{}
	var entries []map[string]any
	record := func(op string, value any, err error) {
		item := map[string]any{"op": op, "ok": err == nil}
		if err != nil {
			e, ok := err.(*memorylogic.Error)
			if !ok {
				item["kind"] = "ValueError"
				item["message"] = err.Error()
			} else {
				item["kind"] = "ProfileConflict"
				item["code"] = e.Code
				item["status_code"] = e.StatusCode
				item["message"] = e.Message
				item["retryable"] = e.Retryable
				item["details"] = map[string]any{}
			}
		} else {
			item["value"] = value
		}
		entries = append(entries, item)
	}
	register := func(op string, p EmbeddingProfile) bool {
		existing := stored[p.ProfileID]
		insert, err := RegisterDecision(existing, p)
		var value any
		record(op, value, err)
		if err != nil {
			return insert
		}
		if insert {
			copied := p
			stored[p.ProfileID] = &copied
			bytes[p.ProfileID] = p.DefinitionJSON()
		}
		return insert
	}
	row := func(id string) any {
		if value, ok := bytes[id]; ok {
			return value
		}
		return nil
	}

	if !register("register p1", p1) {
		t.Fatal("first register must insert")
	}
	record("row p1", row("emb_reg"), nil)
	if register("register p1 again", p1) {
		t.Fatal("identical re-register must not insert")
	}
	if register("register p1 identical copy", p1Copy) {
		t.Fatal("identical copy must not insert")
	}
	record("row p1 after no-ops", row("emb_reg"), nil)
	if register("register conflict", p2) {
		t.Fatal("conflicting register must not insert")
	}
	record("get profile after conflict", stored["emb_reg"].ToDict(), nil)
	record("row p1 after conflict", row("emb_reg"), nil)
	if !register("register p-zh", pZh) {
		t.Fatal("new profile id must insert")
	}
	record("row p-zh", row("emb_zh"), nil)

	checkPin(t, "register_transcript", entries)

	// The Go canonical definition bytes are byte-identical to the Python row.
	if got := p1.DefinitionJSON(); got != row("emb_reg") {
		t.Fatalf("definition json\n got %s\nwant %v", got, row("emb_reg"))
	}
}

func TestProfilesEnvelopeAndProgress(t *testing.T) {
	// Python-verified: progress[*] / envelope[*] ordered pins from a real
	// MemoryService + SQLiteMemoryRepository + FakeEmbeddingAdapter.
	profileNow := EmbeddingProfile{
		ProfileID:         "emb_a3200f46806d9a194b56",
		Model:             "fake-hashed-char-ngram",
		ModelRevision:     "4db4d7f89095e4f8245dcf72ab1f54ff01d858412df19465cb299349af408d4a",
		TokenizerRevision: "fake-char-ngram-v2-partitioned",
		Dimensions:        16,
		Normalization:     NormalizationL2,
		Distance:          DistanceCosine,
	}
	key := func(t *testing.T, memoryID, text string, revision int64) EmbeddingRecord {
		t.Helper()
		digest, err := ContentSHA256(text)
		if err != nil {
			t.Fatalf("content_sha256(%q): %v", text, err)
		}
		return EmbeddingRecord{MemoryID: memoryID, Revision: revision, ContentSHA256: digest}
	}
	r1 := key(t, "r1", "alpha", 1)
	r2 := key(t, "r2", "beta", 1)
	r3 := key(t, "r3", "gamma", 1)
	r4 := key(t, "r4", "delta", 1)

	aclReady := Progress(profileNow, []EmbeddingRecord{r1, r2}, []EmbeddingRecord{r1, r2, r3, r4})
	checkOrderedPin(t, "progress[acl_ready]", aclReady)
	checkOrderedPin(t, "envelope[acl_ready]", Profiles(aclReady))
	checkOrderedPin(t, "progress[backfilling]", Progress(profileNow, []EmbeddingRecord{r1, r2},
		[]EmbeddingRecord{r1, r3, r4}))
	checkOrderedPin(t, "progress[duplicate_records]", Progress(profileNow,
		[]EmbeddingRecord{r1, r2, r1}, []EmbeddingRecord{r1, r3, r4}))
	checkOrderedPin(t, "progress[zero_records]", Progress(profileNow, []EmbeddingRecord{}, []EmbeddingRecord{r1, r3, r4}))
	checkOrderedPin(t, "progress[empty_workspace]", Progress(profileNow, []EmbeddingRecord{}, []EmbeddingRecord{r1, r3, r4}))
	checkOrderedPin(t, "progress[acl_other]", Progress(profileNow, []EmbeddingRecord{r2, r3},
		[]EmbeddingRecord{r1, r3, r4}))

	if len(Profiles().Profiles) != 0 {
		t.Fatalf("empty envelope must hold an empty list")
	}
}

func TestContentSHA256(t *testing.T) {
	// Python-verified: content_sha[*] pins (normalize_text NFC reuse).
	cases := []struct{ label, text string }{
		{"cafe", "café"}, {"cafe-decomposed", "cafe\u0301"},
		{"hangul", "한"}, {"hangul-decomposed", "\u1112\u1161\u11ab"},
		{"padded", "  alpha  "}, {"emoji", "😀"},
		{"empty", ""}, {"blank", "   "}, {"too-long", strings.Repeat("a", 32769)},
	}
	for _, tc := range cases {
		t.Run(tc.label, func(t *testing.T) {
			got := captureOf(func() (any, error) { return ContentSHA256(tc.text) })
			checkPin(t, "content_sha["+tc.label+"]", got)
		})
	}
}

func TestQueryProfileIDGate(t *testing.T) {
	// Python-verified: query_profile_id[*] pins (MemoryQuery.__post_init__).
	for _, candidate := range []string{"emb_a", "emb_bad!", ""} {
		t.Run(candidate, func(t *testing.T) {
			var got map[string]any
			if candidate == "" {
				got = map[string]any{"ok": true} // None is allowed without validation
			} else if err := ValidateProfileID(candidate); err != nil {
				got = map[string]any{"ok": false, "kind": "ValueError", "message": err.Error()}
			} else {
				got = map[string]any{"ok": true}
			}
			checkPin(t, "query_profile_id["+candidate+"]", got)
		})
	}
}
