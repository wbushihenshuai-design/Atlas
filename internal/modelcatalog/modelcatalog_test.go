package modelcatalog

// Cross-language alignment: every "Python-verified" value below was produced by
// running the REAL Python owner on CPython 3.12.10 (win32) from the repo root,
// with no source modification and no network:
//
//	python internal/modelcatalog/testdata/probe_modelcatalog.py
//
//   - ProviderConfig.public_dict / /api/v1/provider / /health/ready: the real
//     services.model.service.create_app routes driven in-process.
//   - ModelGateway.list_models: a real ModelGateway with an INJECTED stub client
//     (no httpx I/O) whose canned status/text/json payloads are recorded, so the
//     URL, headers, ModelGatewayError text/status_code/body and the id filter are
//     all the owner's own code paths.
//   - /api/v1/models envelope: the real route endpoint with a recording gateway.
//
// The literal outputs (testdata/probe_modelcatalog.out.jsonl, two consecutive
// runs byte-identical) are hardcoded below; case names match the probe's "case"
// fields. Probe cases not pinned here: "python" (environment banner), "consts"
// (media-type constants of the other package) and "d30_json_error" (httpx's
// response.json() decoding — the Go caller decodes JSON before calling
// DiscoverModels).
//
// The additive ModelCatalogEntry projection (TestCatalogEntriesAdditive) has NO
// Python counterpart; its shape is pinned from contracts/ADDITIVE-WAVE1.md §5 and
// web/src/api/types.ts ModelCatalogEntry + web/src/api/normalize.ts
// normalizeModelCatalog (documented as contract-derived, not Python-derived).

import (
	"encoding/json"
	"errors"
	"reflect"
	"testing"

	"atlas/internal/modelroute"
)

// baseConfig is the probe's BASE ProviderConfig (Python-verified fields).
func baseConfig() modelroute.ProviderConfig {
	return modelroute.ProviderConfig{
		ProviderID:      "prov_base",
		BaseURL:         "http://127.0.0.1:9/v1",
		Model:           "base-model",
		APIKey:          "sk-base",
		ReasoningEffort: "medium",
		TimeoutSec:      123.0,
	}
}

func boolPtr(b bool) *bool { return &b }

func TestProviderPublicCrossLanguage(t *testing.T) {
	cases := []struct {
		name    string
		config  modelroute.ProviderConfig
		want    map[string]any
		wantKey []string
	}{
		{"p1_public_dict_default", func() modelroute.ProviderConfig {
			c := baseConfig()
			c.APIKey = ""
			c.ReasoningEffort = ""
			return c
		}(), map[string]any{
			"provider_id": "prov_base", "base_url": "http://127.0.0.1:9/v1",
			"model": "base-model", "reasoning_effort": nil, "has_key": false,
		}, nil},
		// Python p2 pins reasoning_effort "" (a present-but-empty value); Go ""
		// cannot distinguish None from "" and normalizes to null, matching the
		// only real construction path (provider_from_env's `... or None`).
		{"p2_public_dict_empty_reasoning", func() modelroute.ProviderConfig {
			c := baseConfig()
			c.ReasoningEffort = ""
			return c
		}(), map[string]any{
			"provider_id": "prov_base", "base_url": "http://127.0.0.1:9/v1",
			"model": "base-model", "reasoning_effort": nil, "has_key": true,
		}, nil},
		{"p3_public_dict_full", baseConfig(), map[string]any{
			"provider_id": "prov_base", "base_url": "http://127.0.0.1:9/v1",
			"model": "base-model", "reasoning_effort": "medium", "has_key": true,
		}, nil},
		{"p4_public_dict_key_set", baseConfig(), nil,
			[]string{"base_url", "has_key", "model", "provider_id", "reasoning_effort"}},
		{"p5_public_dict_model_only", modelroute.ProviderConfig{
			ProviderID: "default", BaseURL: "http://127.0.0.1:9/v1", Model: "",
		}, map[string]any{
			"provider_id": "default", "base_url": "http://127.0.0.1:9/v1",
			"model": "", "reasoning_effort": nil, "has_key": false,
		}, nil},
	}
	for _, tc := range cases {
		got := ProviderPublic(tc.config)
		if tc.wantKey != nil {
			keys := make([]string, 0, len(got))
			for k := range got {
				keys = append(keys, k)
			}
			// p4 pins sorted Python keys; compare as a set, then sorted.
			if len(got) != len(tc.wantKey) {
				t.Fatalf("%s: key count %d; Python-verified %d (%v)", tc.name, len(got), len(tc.wantKey), keys)
			}
			for _, k := range tc.wantKey {
				if _, ok := got[k]; !ok {
					t.Errorf("%s: missing key %q; Python-verified keys %v", tc.name, k, tc.wantKey)
				}
			}
			continue
		}
		if !reflect.DeepEqual(got, tc.want) {
			t.Errorf("%s: got %#v; Python-verified %#v", tc.name, got, tc.want)
		}
		if _, present := got["timeout_sec"]; present {
			t.Errorf("%s: public_dict must not expose timeout_sec", tc.name)
		}
		if _, present := got["api_key"]; present {
			t.Errorf("%s: public_dict must never expose api_key", tc.name)
		}
	}
}

func TestReadyStatusCrossLanguage(t *testing.T) {
	configured := ReadyStatus(baseConfig())
	wantConfigured := map[string]any{
		"status": "ok", "service": "model",
		"provider": map[string]any{
			"provider_id": "prov_base", "base_url": "http://127.0.0.1:9/v1",
			"model": "base-model", "reasoning_effort": "medium", "has_key": true,
		},
	}
	if !reflect.DeepEqual(configured, wantConfigured) {
		t.Errorf("r2_ready_configured: got %#v; Python-verified %#v", configured, wantConfigured)
	}

	unconfiguredConfig := baseConfig()
	unconfiguredConfig.Model = ""
	unconfigured := ReadyStatus(unconfiguredConfig)
	if unconfigured["status"] != "not_configured" {
		t.Errorf("r3_ready_unconfigured: status %v; Python-verified %q", unconfigured["status"], "not_configured")
	}
	if provider, ok := unconfigured["provider"].(map[string]any); !ok || provider["model"] != "" {
		t.Errorf("r3_ready_unconfigured: provider/model = %#v; Python-verified \"\"", unconfigured["provider"])
	}

	whitespaceConfig := baseConfig()
	whitespaceConfig.Model = " "
	if got := ReadyStatus(whitespaceConfig)["status"]; got != "ok" {
		t.Errorf("r4_ready_whitespace_model: status %v; Python-verified %q", got, "ok")
	}
}

func TestModelsURLAndHeadersCrossLanguage(t *testing.T) {
	if got := ModelsURL(baseConfig()); got != "http://127.0.0.1:9/v1/models" {
		t.Errorf("d1 url = %q; Python-verified %q", got, "http://127.0.0.1:9/v1/models")
	}
	trailing := baseConfig()
	trailing.BaseURL = "http://x/v1////"
	if got := ModelsURL(trailing); got != "http://x/v1/models" {
		t.Errorf("d26 trailing-slash url = %q; Python-verified %q", got, "http://x/v1/models")
	}
	if got := ModelsHeaders(baseConfig()); !reflect.DeepEqual(got, map[string]string{
		"Authorization": "Bearer sk-base"}) {
		t.Errorf("d1 headers = %#v; Python-verified Bearer sk-base", got)
	}
	keyless := baseConfig()
	keyless.APIKey = ""
	if got := ModelsHeaders(keyless); len(got) != 0 {
		t.Errorf("d25 keyless headers = %#v; Python-verified {}", got)
	}
}

func TestModelIDsCrossLanguage(t *testing.T) {
	data := func(items ...any) any {
		return map[string]any{"data": items}
	}
	type tc struct {
		name    string
		payload any
		want    []any
		wantErr string // exact Python exception text
	}
	cases := []tc{
		{"d1_two_ids", data(map[string]any{"id": "a"}, map[string]any{"id": "b"}),
			[]any{"a", "b"}, ""},
		{"d2_no_data_key", map[string]any{"object": "list"}, []any{}, ""},
		{"d3_empty_data", data(), []any{}, ""},
		{"d4_data_none", map[string]any{"data": nil}, nil,
			"TypeError: 'NoneType' object is not iterable"},
		{"d5_data_empty_dict", map[string]any{"data": map[string]any{}}, []any{}, ""},
		{"d6_data_dict_values", map[string]any{"data": map[string]any{"x": map[string]any{"id": "y"}}},
			nil, "AttributeError: 'str' object has no attribute 'get'"},
		{"d7_data_str", map[string]any{"data": "ab"}, nil,
			"AttributeError: 'str' object has no attribute 'get'"},
		{"d8_id_empty_str", data(map[string]any{"id": ""}), []any{}, ""},
		{"d9_id_zero", data(map[string]any{"id": float64(0)}), []any{}, ""},
		{"d10_id_false", data(map[string]any{"id": false}), []any{}, ""},
		{"d11_id_none", data(map[string]any{"id": nil}), []any{}, ""},
		{"d12_id_empty_list", data(map[string]any{"id": []any{}}), []any{}, ""},
		{"d13_id_empty_dict", data(map[string]any{"id": map[string]any{}}), []any{}, ""},
		{"d14_id_number", data(map[string]any{"id": float64(5)}), []any{float64(5)}, ""},
		{"d15_id_missing", data(map[string]any{"id": "x"}, map[string]any{}), []any{"x"}, ""},
		{"d16_item_none", data(nil), nil,
			"AttributeError: 'NoneType' object has no attribute 'get'"},
		{"d17_item_str", data("s"), nil,
			"AttributeError: 'str' object has no attribute 'get'"},
		{"d18_item_int", data(float64(5)), nil,
			"AttributeError: 'int' object has no attribute 'get'"},
		{"d19_payload_list", []any{map[string]any{"id": "a"}}, nil,
			"AttributeError: 'list' object has no attribute 'get'"},
		{"d20_payload_str", "abc", nil,
			"AttributeError: 'str' object has no attribute 'get'"},
		{"d21_payload_none", nil, nil,
			"AttributeError: 'NoneType' object has no attribute 'get'"},
		{"d24_duplicate_ids", data(map[string]any{"id": "a"}, map[string]any{"id": "a"}),
			[]any{"a", "a"}, ""},
		{"d27_unicode_id", data(map[string]any{"id": "é"}), []any{"é"}, ""},
		{"d28_truthy_dict_id", data(map[string]any{"id": map[string]any{"k": float64(1)}}),
			[]any{map[string]any{"k": float64(1)}}, ""},
		{"d29_truthy_list_id", data(map[string]any{"id": []any{float64(1)}}),
			[]any{[]any{float64(1)}}, ""},
	}
	for _, tc := range cases {
		got, err := ModelIDs(tc.payload)
		if tc.wantErr != "" {
			if err == nil || err.Error() != tc.wantErr {
				t.Errorf("%s: err = %v; Python-verified %q", tc.name, err, tc.wantErr)
			}
			continue
		}
		if err != nil {
			t.Errorf("%s: unexpected error %v", tc.name, err)
			continue
		}
		if !reflect.DeepEqual(got, tc.want) {
			t.Errorf("%s: ids = %#v; Python-verified %#v", tc.name, got, tc.want)
		}
	}
}

func TestDiscoveryErrorCrossLanguage(t *testing.T) {
	body2500 := func(fill string) string {
		out := make([]rune, 0, 2500)
		for i := 0; i < 2500; i++ {
			out = append(out, []rune(fill)[0])
		}
		return string(out)
	}
	type tc struct {
		name       string
		status     int
		text       string
		wantMsg    string
		wantStatus int
		wantBody   string
		wantRunes  int
	}
	cases := []tc{
		{"d22_status_404", 404, "nope",
			"Model discovery failed with HTTP 404", 404, "nope", 4},
		{"d23_status_500_long_body", 500, body2500("x"),
			"Model discovery failed with HTTP 500", 500, "", 2000},
		{"d31_status_500_unicode_body", 503, body2500("é"),
			"Model discovery failed with HTTP 503", 503, "", 2000},
		{"d32_status_500_astral_body", 503, body2500("😀"),
			"Model discovery failed with HTTP 503", 503, "", 2000},
	}
	for _, tc := range cases {
		ids, err := DiscoverModels(tc.status, tc.text, map[string]any{"data": []any{}})
		if ids != nil {
			t.Errorf("%s: ids must be nil on failure, got %#v", tc.name, ids)
		}
		var de *DiscoveryError
		if !errors.As(err, &de) {
			t.Fatalf("%s: expected *DiscoveryError, got %T: %v", tc.name, err, err)
		}
		if de.Message != tc.wantMsg || de.StatusCode != tc.wantStatus {
			t.Errorf("%s: message/status = (%q, %d); Python-verified (%q, %d)",
				tc.name, de.Message, de.StatusCode, tc.wantMsg, tc.wantStatus)
		}
		if tc.wantBody != "" && de.Body != tc.wantBody {
			t.Errorf("%s: body = %q; Python-verified %q", tc.name, de.Body, tc.wantBody)
		}
		if got := len([]rune(de.Body)); got != tc.wantRunes {
			t.Errorf("%s: body rune length = %d; Python-verified %d", tc.name, got, tc.wantRunes)
		}
	}

	// A 200 response with a well-formed payload returns the ids unchanged.
	ids, err := DiscoverModels(200, "", map[string]any{"data": []any{map[string]any{"id": "a"}}})
	if err != nil || !reflect.DeepEqual(ids, []any{"a"}) {
		t.Errorf("200 discovery: ids/err = %#v/%v; Python-verified [\"a\"]/nil", ids, err)
	}

	// The Python error text never carries the truncated body; only the field does.
	_, err = DiscoverModels(404, "nope", nil)
	if err.Error() != "Model discovery failed with HTTP 404" {
		t.Errorf("error text = %q; Python-verified %q", err.Error(),
			"Model discovery failed with HTTP 404")
	}
}

func TestModelsEnvelopeCrossLanguage(t *testing.T) {
	cases := []struct {
		name string
		ids  []any
		want string // exact JSON; Go marshals map keys sorted
	}{
		{"m1_envelope_strings", []any{"a", "b"}, `{"data":[{"id":"a"},{"id":"b"}]}`},
		{"m2_envelope_empty", []any{}, `{"data":[]}`},
		{"m3_envelope_number_id", []any{float64(5)}, `{"data":[{"id":5}]}`},
		{"m4_envelope_duplicates", []any{"a", "a"}, `{"data":[{"id":"a"},{"id":"a"}]}`},
		{"m5_envelope_unicode_id", []any{"é"}, `{"data":[{"id":"é"}]}`},
	}
	for _, tc := range cases {
		raw, err := json.Marshal(ModelsEnvelope(tc.ids))
		if err != nil {
			t.Fatalf("%s: marshal: %v", tc.name, err)
		}
		if string(raw) != tc.want {
			t.Errorf("%s: %s; Python-verified %s", tc.name, raw, tc.want)
		}
	}
}

// TestCatalogEntriesAdditive pins the ADDITIVE ModelCatalogEntry projection.
// There is no Python owner for it (Wave-2 contract adjudication); the expected
// values follow contracts/ADDITIVE-WAVE1.md §5 and the web contract declarations:
//   - web/src/api/types.ts ModelCatalogEntry field names + capability/effort sets
//   - web/src/api/normalize.ts: unknown → ""/0/[]; available defaults true;
//     provider falls back to "unknown"; vocabulary filtered, never invented.
func TestCatalogEntriesAdditive(t *testing.T) {
	meta := map[string]EntryMeta{
		"dumate-lite": {
			DisplayName:      "DuMate Lite",
			ContextWindow:    128000,
			MaxOutputTokens:  8192,
			ReasoningEfforts: []string{"low", "bogus", "high", "low"},
			Capabilities:     []string{"text", "vision", "telepathy"},
			Available:        boolPtr(false),
		},
		"glm-5": {ReasoningEfforts: []string{"medium"}},
	}
	ids := []any{"dumate-lite", "glm-5", "unknown-model", float64(5), "dumate-lite"}

	entries := CatalogEntries(ids, "prov_base", meta)
	if len(entries) != len(ids) {
		t.Fatalf("entry count = %d; want %d (one per discovered id, duplicates kept)",
			len(entries), len(ids))
	}
	first := entries[0].(map[string]any)
	wantFirst := map[string]any{
		"id": "dumate-lite", "name": "dumate-lite", "provider": "prov_base",
		"display_name": "DuMate Lite", "context_window": int64(128000),
		"max_output_tokens": int64(8192),
		"reasoning_efforts": []string{"low", "high", "low"}, // order preserved, bogus filtered
		"capabilities":      []string{"text", "vision"},
		"available":         false,
	}
	if !reflect.DeepEqual(first, wantFirst) {
		t.Errorf("entry[0] = %#v; want %#v", first, wantFirst)
	}

	second := entries[1].(map[string]any)
	if second["display_name"] != "glm-5" || second["context_window"] != int64(0) ||
		second["max_output_tokens"] != int64(0) || second["available"] != true {
		t.Errorf("entry[1] honest-empty defaults wrong: %#v", second)
	}
	if !reflect.DeepEqual(second["reasoning_efforts"], []string{"medium"}) ||
		!reflect.DeepEqual(second["capabilities"], []string{}) {
		t.Errorf("entry[1] vocabulary = %#v/%#v; want [medium]/[]",
			second["reasoning_efforts"], second["capabilities"])
	}

	third := entries[2].(map[string]any)
	if third["provider"] != "prov_base" || third["display_name"] != "unknown-model" {
		t.Errorf("entry[2] defaults wrong: %#v", third)
	}
	if !reflect.DeepEqual(third["reasoning_efforts"], []string{}) {
		t.Errorf("entry[2] reasoning_efforts = %#v; want []", third["reasoning_efforts"])
	}

	// Non-string upstream ids keep the minimal shape (no fabricated name).
	if got := entries[3].(map[string]any); !reflect.DeepEqual(got, map[string]any{"id": float64(5)}) {
		t.Errorf("non-string id entry = %#v; want minimal {\"id\":5}", got)
	}
	if !reflect.DeepEqual(entries[4], entries[0]) {
		t.Errorf("duplicate id entry differs: %#v vs %#v", entries[4], entries[0])
	}

	// Empty provider_id falls back to the UI normalizer's "unknown".
	noProvider := CatalogEntries([]any{"m"}, "", nil)[0].(map[string]any)
	if noProvider["provider"] != "unknown" || noProvider["available"] != true {
		t.Errorf("empty provider fallback wrong: %#v", noProvider)
	}

	// The envelope is the same {"data": [...]} shape and JSON-encodes empty
	// vocabularies as [] (never null).
	raw, err := json.Marshal(CatalogEnvelope([]any{"m1"}, "prov_base", map[string]EntryMeta{
		"m1": {DisplayName: "M One", ContextWindow: 1000, MaxOutputTokens: 10},
	}))
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	wantJSON := `{"data":[{"available":true,"capabilities":[],"context_window":1000,` +
		`"display_name":"M One","id":"m1","max_output_tokens":10,"name":"m1",` +
		`"provider":"prov_base","reasoning_efforts":[]}]}`
	if string(raw) != wantJSON {
		t.Errorf("catalog envelope JSON:\n got %s\nwant %s", raw, wantJSON)
	}
}

// TestAdditiveProjectionIsAdditiveOverMinimalEnvelope guards the backward
// compatibility promise: every additive entry still carries the upstream id, and
// a catalog built with no metadata degrades to name==id with honest empties.
func TestAdditiveProjectionIsAdditiveOverMinimalEnvelope(t *testing.T) {
	for _, id := range []any{"a", 5.0, map[string]any{"k": 1.0}, []any{"x"}} {
		entries := CatalogEntries([]any{id}, "p", nil)
		entry := entries[0].(map[string]any)
		if !reflect.DeepEqual(entry["id"], id) {
			t.Errorf("id %#v lost in projection: %#v", id, entry)
		}
		if _, isString := id.(string); !isString {
			// Non-string ids: the minimal owner shape is preserved verbatim.
			if !reflect.DeepEqual(entry, map[string]any{"id": id}) {
				t.Errorf("non-string id %#v produced %#v; want minimal shape", id, entry)
			}
		}
	}
}
