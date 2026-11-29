package desktop

import (
	"errors"
	"testing"
)

func TestApprovalRequirement(t *testing.T) {
	cases := []struct {
		kind string
		args map[string]any
		want string
	}{
		{"screenshot", map[string]any{}, "never"},
		{"wait", map[string]any{}, "never"},
		{"click", map[string]any{}, "policy"},
		{"type", map[string]any{"text": "hi"}, "policy"},
		{"launch", map[string]any{}, "policy"},
		{"click", map[string]any{"intent": "submit"}, "always"},
		{"type", map[string]any{"intent": "credential"}, "always"},
		{"click", map[string]any{"delete": true}, "always"},
		{"launch", map[string]any{"send": true}, "always"},
		{"click", map[string]any{"delete": false}, "policy"},
	}
	for _, c := range cases {
		if got := ApprovalRequirement(c.kind, c.args); got != c.want {
			t.Errorf("ApprovalRequirement(%q,%v)=%s want %s", c.kind, c.args, got, c.want)
		}
	}
}

func TestCapabilityX11Full(t *testing.T) {
	if err := AssertCapability("atspi_xtest", "click", nil); err != nil {
		t.Errorf("x11 click: %v", err)
	}
	if err := AssertCapability("atspi_xtest", "enumerate", nil); err != nil {
		t.Errorf("x11 enumerate: %v", err)
	}
}

func TestCapabilityPortalLimited(t *testing.T) {
	if err := AssertCapability("xdg_portal", "screenshot", nil); err != nil {
		t.Errorf("portal screenshot: %v", err)
	}
	for _, kind := range []string{"enumerate", "launch"} {
		err := AssertCapability("xdg_portal", kind, nil)
		var de *Error
		if !errors.As(err, &de) || de.Code != "FEATURE_DISABLED" {
			t.Errorf("portal %s: expected FEATURE_DISABLED, got %v", kind, err)
		}
	}
}

func TestCapabilityProbeOverride(t *testing.T) {
	err := AssertCapability("xdg_portal", "click", map[string]bool{"screenshot": true})
	var de *Error
	if !errors.As(err, &de) || de.Code != "FEATURE_DISABLED" {
		t.Errorf("expected FEATURE_DISABLED with restricted probe, got %v", err)
	}
}
