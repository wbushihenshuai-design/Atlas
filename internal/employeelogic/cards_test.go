package employeelogic

import (
	"reflect"
	"testing"
)

func TestNormalizeCardPatch(t *testing.T) {
	// Python-verified: patch[kind,patch] pins.
	cases := []struct {
		name     string
		kind     string
		patch    map[string]any
		want     []Assignment
		wantCode string
		wantMsg  string
	}{
		{"parallel", "work", map[string]any{"parallel": 5}, []Assignment{{"parallel", int64(5)}}, "", ""},
		{"commands-view", "view", map[string]any{"commands": true}, nil, "CARD_FIELD_FORBIDDEN", "commands can only be enabled for work/review kind employees"},
		{"commands-work", "work", map[string]any{"commands": true}, []Assignment{{"commands_enabled", int64(1)}}, "", ""},
		{"check-review", "review", map[string]any{"check": true}, nil, "CARD_FIELD_FORBIDDEN", "check can only be enabled for view/work kind employees"},
		{"check-view", "view", map[string]any{"check": true}, []Assignment{{"check_enabled", int64(1)}}, "", ""},
		{"bad-kind", "nope", map[string]any{}, nil, "VALIDATION_FAILED", "kind must be one of ('view', 'work', 'review')"},
		{"unknown", "work", map[string]any{"bogus": 1}, nil, "VALIDATION_FAILED", "card API only accepts ('avatar', 'parallel', 'commands', 'check'); got ['bogus']"},
		{"avatar-int", "work", map[string]any{"avatar": 5}, nil, "VALIDATION_FAILED", "avatar must be a string or null"},
		{"avatar-null", "work", map[string]any{"avatar": nil}, []Assignment{{"avatar", nil}}, "", ""},
		{"parallel-bool", "work", map[string]any{"parallel": true}, nil, "VALIDATION_FAILED", "parallel must be an integer in 1..10 or null (default 5)"},
		{"parallel-0", "work", map[string]any{"parallel": 0}, nil, "VALIDATION_FAILED", "parallel must be an integer in 1..10 or null (default 5)"},
		{"commands-int", "work", map[string]any{"commands": 1}, nil, "VALIDATION_FAILED", "commands must be a boolean"},
		{"check-str", "work", map[string]any{"check": "yes"}, nil, "VALIDATION_FAILED", "check must be a boolean"},
		{"combined", "work", map[string]any{"avatar": "x", "parallel": 2, "commands": true, "check": false},
			[]Assignment{{"avatar", "x"}, {"parallel", int64(2)}, {"commands_enabled", int64(1)}, {"check_enabled", int64(0)}}, "", ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := NormalizeCardPatch(tc.kind, tc.patch)
			if tc.wantCode != "" {
				ae, ok := err.(*Error)
				if !ok || ae.Code != tc.wantCode || ae.Message != tc.wantMsg {
					t.Fatalf("err=%v want %s/%s", err, tc.wantCode, tc.wantMsg)
				}
				return
			}
			if err != nil || !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("got %v,%v want %v", got, err, tc.want)
			}
		})
	}
}

func TestNormalizeMCPNames(t *testing.T) {
	// Python-verified: mcp[*] pins.
	if got, err := NormalizeMCPNames(nil); err != nil || !reflect.DeepEqual(got, []string{}) {
		t.Fatalf("nil=%v,%v", got, err)
	}
	if got, err := NormalizeMCPNames("solo"); err != nil || !reflect.DeepEqual(got, []string{"solo"}) {
		t.Fatalf("solo=%v,%v", got, err)
	}
	for _, names := range []any{
		[]any{"a", " b ", "a", "bad name", "c_d", "9x", "_bad", ""},
		[]string{"a", "b", "c", "d"},
	} {
		_, err := NormalizeMCPNames(names)
		ae, ok := err.(*Error)
		if !ok || ae.Code != "VALIDATION_FAILED" || ae.Message != "at most 3 MCP servers per employee" {
			t.Fatalf("names%v err=%v", names, err)
		}
	}
	_, err := NormalizeMCPNames(5)
	if err == nil || err.Error() != "'int' object is not iterable" {
		t.Fatalf("int err=%v", err)
	}
	// dedupe/strip/filter preserving order (under the cap).
	got, err := NormalizeMCPNames([]any{"a", " b ", "a", "bad name", "c_d"})
	if err != nil || !reflect.DeepEqual(got, []string{"a", "b", "c_d"}) {
		t.Fatalf("filter=%v,%v", got, err)
	}
}

func TestValidateDispatchMCP(t *testing.T) {
	// Python-verified: dispatch_mcp[ok]/[outside].
	if got, err := ValidateDispatchMCP([]string{"a", "b"}, []any{"a"}); err != nil || !reflect.DeepEqual(got, []string{"a"}) {
		t.Fatalf("ok=%v,%v", got, err)
	}
	_, err := ValidateDispatchMCP([]string{"a"}, []any{"a", "z"})
	ae, ok := err.(*Error)
	if !ok || ae.Code != "MCP_NOT_ALLOCATED" || ae.Message != "mcp servers not allocated to this employee: ['z']" {
		t.Fatalf("outside err=%v", err)
	}
}

func TestRequireCommandsPermission(t *testing.T) {
	// Python-verified: cmd_perm[*] pins.
	msg := CommandsPermissionError()
	if err := RequireCommandsPermission(true, "work", false); err != nil {
		t.Fatalf("allowed: %v", err)
	}
	for _, tc := range []struct {
		enabled bool
		kind    string
		temp    bool
	}{{true, "view", false}, {false, "work", false}, {true, "work", true}} {
		err := RequireCommandsPermission(tc.enabled, tc.kind, tc.temp)
		ae, ok := err.(*Error)
		if !ok || ae.Code != "COMMANDS_FORBIDDEN" || ae.Message != msg {
			t.Fatalf("%+v err=%v", tc, err)
		}
	}
}

func TestMasterName(t *testing.T) {
	// Python-verified: master_name[*].
	if MasterName("") != "用户" || MasterName("   ") != "用户" || MasterName(" 老板 ") != "老板" {
		t.Fatalf("master_name mismatch")
	}
}
