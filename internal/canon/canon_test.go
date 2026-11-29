package canon

import "testing"

func TestActionSHA256CrossLanguage(t *testing.T) {
	target := map[string]any{"backend": "atspi_xtest", "window_id": "w1", "element_id": "e1"}
	args := map[string]any{"x": 1, "text": "你好"}
	got, err := ActionSHA256(
		"dsk_019b0000-0000-7000-8000-000000000001", target, "click", args,
		"ws_019b0000-0000-7000-8000-000000000002")
	if err != nil {
		t.Fatal(err)
	}
	// Baseline computed by services/desktop/action.py canonical_action_sha256
	// for the identical payload (cross-language alignment).
	want := "f9a0ae57114805e659c2a44f8bc003220a949048b1c43b2faab27ca624ac2463"
	if got != want {
		t.Errorf("cross-language hash mismatch:\n got %s\nwant %s", got, want)
	}
}

func TestCanonicalJSONSortedCompactRawUTF8(t *testing.T) {
	data, err := CanonicalJSON(map[string]any{"b": "你好", "a": 1})
	if err != nil {
		t.Fatal(err)
	}
	if string(data) != `{"a":1,"b":"你好"}` {
		t.Errorf("got %s", data)
	}
}

func TestCanonicalJSONNoHTMLEscape(t *testing.T) {
	data, err := CanonicalJSON(map[string]any{"q": "a<b>&c"})
	if err != nil {
		t.Fatal(err)
	}
	if string(data) != `{"q":"a<b>&c"}` {
		t.Errorf("HTML chars must stay raw, got %s", data)
	}
}
