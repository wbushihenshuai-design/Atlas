package toolslogic

// Cross-language alignment for legacy.validate_arguments: pins produced by the
// REAL function against the REAL registry.build_specs() schemas (plus custom
// ToolSpecs for enum/range/minLength edges) on CPython 3.12.10 win32 via
// testdata/probe_toolslogic.py. Argument pairs preserve Python dict insertion
// order — args_read_order1/order2 pin that multi-error precedence follows it.

import "testing"

// customSpec mirrors the probe's custom() ToolSpec factory.
func customSpec(props map[string]any) Spec {
	return Spec{
		Name: "custom", Version: "1.0.0", Owner: "tools",
		InputSchema: map[string]any{
			"type": "object", "additionalProperties": false,
			"properties": props, "required": []string{},
		},
		OutputSchema: map[string]any{"type": "object"},
		Risk:         "read", Idempotency: "idempotent",
		TimeoutMs:   map[string]int64{"default": 10000, "maximum": 30000},
		Permissions: map[string]any{"required_scopes": []string{}, "workspace": "none"},
		Approval:    "never",
	}
}

func TestValidateArgumentsCrossLanguage(t *testing.T) {
	reg, err := NewRegistry(nil)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	for _, tc := range argsPins {
		var spec Spec
		if tc.tool != "" {
			spec, err = reg.Get(tc.tool, "1.0.0")
			if err != nil {
				t.Fatalf("%s: %v", tc.name, err)
			}
		} else {
			spec = customSpec(tc.props)
		}
		err := ValidateArguments(spec, NewArgs(tc.args...))
		if tc.ok {
			if err != nil {
				t.Errorf("%s err = %v; Python-verified ok", tc.name, err)
			}
			continue
		}
		checkError(t, tc.name, err, tc.code, tc.message, tc.retryable, tc.effectOutcome, tc.details)
	}
}
