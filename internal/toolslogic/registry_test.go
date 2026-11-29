package toolslogic

// Cross-language alignment for registry.py: the full build_specs() data is
// compared as canonical JSON (sort_keys, ensure_ascii=False, compact
// separators — Go's encoding/json sorts map keys and SetEscapeHTML(false)
// matches Python's non-escaping), and resolution/duplicate behavior is pinned
// from the REAL ToolRegistry on CPython 3.12.10 win32.

import (
	"bytes"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"
)

func specToDict(s Spec) map[string]any {
	return map[string]any{
		"name": s.Name, "version": s.Version, "owner": s.Owner, "description": s.Description,
		"input_schema": s.InputSchema, "output_schema": s.OutputSchema,
		"risk": s.Risk, "idempotency": s.Idempotency, "timeout_ms": s.TimeoutMs,
		"permissions": s.Permissions, "approval": s.Approval, "legacy": s.Legacy,
	}
}

func canonicalJSON(t *testing.T, v any) string {
	t.Helper()
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(v); err != nil {
		t.Fatalf("canonicalJSON: %v", err)
	}
	return strings.TrimSuffix(buf.String(), "\n")
}

func TestBuildSpecsCrossLanguage(t *testing.T) {
	// Python-verified probe spec[*] / registry_names: all 17 specs, verbatim
	// descriptions, schemas, timeouts, permissions, approval and legacy flags.
	specs := BuildSpecs()
	if len(specs) != len(specJSONPins) {
		t.Fatalf("BuildSpecs len = %d; Python-verified %d", len(specs), len(specJSONPins))
	}
	names := make([]string, 0, len(specs))
	for _, s := range specs {
		names = append(names, s.Name)
		want, ok := specJSONPins[s.Name]
		if !ok {
			t.Errorf("BuildSpecs has unverified spec %q", s.Name)
			continue
		}
		if got := canonicalJSON(t, specToDict(s)); got != want {
			t.Errorf("spec %s JSON mismatch:\n Go: %s\n Py: %s", s.Name, got, want)
		}
	}
	if !reflect.DeepEqual(names, registryNamesPin) {
		t.Errorf("BuildSpecs order = %v; Python-verified %v", names, registryNamesPin)
	}
}

func TestRegistryResolutionCrossLanguage(t *testing.T) {
	// Python-verified probe reg_get_* / reg_multi_*: name+major keying, exact
	// version requirement, NOT_FOUND messages.
	s1 := BuildSpecs()[0]
	s2 := s1
	s2.Version = "2.0.0"
	for _, tc := range regPins {
		var reg *Registry
		var err error
		if tc.multiMajor {
			reg, err = NewRegistry([]Spec{s1, s2})
		} else {
			reg, err = NewRegistry(nil)
		}
		if err != nil {
			t.Fatalf("%s: %v", tc.name, err)
		}
		version := tc.version
		if version == "" {
			version = "1.0.0" // Python Get default
		}
		spec, err := reg.Get(tc.tool, version)
		if tc.ok {
			if err != nil || spec.Version != tc.gotVersion {
				t.Errorf("%s = %s,%v; Python-verified %s", tc.name, spec.Version, err, tc.gotVersion)
			}
			continue
		}
		checkError(t, tc.name, err, tc.code, tc.message, false, "none", nil)
	}
}

func TestRegistryDuplicateCrossLanguage(t *testing.T) {
	// Python-verified probe reg_duplicate: bare ValueError text.
	s1 := BuildSpecs()[0]
	_, err := NewRegistry([]Spec{s1, s1})
	if err == nil || err.Error() != regDuplicatePin {
		t.Errorf("NewRegistry duplicate err = %v; Python-verified %q", err, regDuplicatePin)
	}
	var te *Error
	if errors.As(err, &te) {
		t.Errorf("duplicate error is structured %v; Python-verified bare ValueError", err)
	}
}

func TestRegistryListOrderCrossLanguage(t *testing.T) {
	reg, err := NewRegistry(nil)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	names := make([]string, 0, len(reg.List()))
	for _, s := range reg.List() {
		names = append(names, s.Name)
	}
	if !reflect.DeepEqual(names, registryNamesPin) {
		t.Errorf("Registry.List order = %v; Python-verified insertion order %v", names, registryNamesPin)
	}
}
