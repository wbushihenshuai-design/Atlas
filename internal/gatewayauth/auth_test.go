package gatewayauth

import (
	"errors"
	"testing"
)

func tenant() Principal {
	return Principal{PrincipalID: "usr_x", Kind: "user", Scopes: []string{"run:read", "run:write"}}
}

func TestIsLoopback(t *testing.T) {
	for _, h := range []string{"127.0.0.1", "::1", "localhost", "127.5.5.5"} {
		if !IsLoopback(h) {
			t.Errorf("expected loopback: %s", h)
		}
	}
	for _, h := range []string{"10.0.0.1", "203.0.113.7", "example.com", ""} {
		if IsLoopback(h) {
			t.Errorf("expected non-loopback: %s", h)
		}
	}
}

func TestAuthenticateLoopbackAllowed(t *testing.T) {
	cfg := Config{AllowLoopback: true, Tenant: tenant()}
	p, err := Authenticate("127.0.0.1", "", cfg)
	if err != nil || p.PrincipalID != "usr_x" {
		t.Errorf("loopback should pass: %v %v", p, err)
	}
}

func TestAuthenticateNonLoopbackRequiresToken(t *testing.T) {
	cfg := Config{AllowLoopback: true, Tenant: tenant()}
	_, err := Authenticate("203.0.113.7", "", cfg)
	var ae *Error
	if !errors.As(err, &ae) || ae.Code != "UNAUTHENTICATED" {
		t.Errorf("expected UNAUTHENTICATED, got %v", err)
	}
}

func TestAuthenticateValidBearer(t *testing.T) {
	cfg := Config{Token: "secret", TokenConfigured: true, Tenant: tenant()}
	p, err := Authenticate("203.0.113.7", "Bearer secret", cfg)
	if err != nil || p.PrincipalID != "usr_x" {
		t.Errorf("valid bearer should pass: %v %v", p, err)
	}
}

func TestAuthenticateWrongBearer(t *testing.T) {
	cfg := Config{Token: "secret", TokenConfigured: true, AllowLoopback: true, Tenant: tenant()}
	_, err := Authenticate("127.0.0.1", "Bearer wrong", cfg)
	var ae *Error
	if !errors.As(err, &ae) || ae.Code != "UNAUTHENTICATED" {
		t.Errorf("wrong token must 401 even on loopback, got %v", err)
	}
}

func TestAuthenticateBearerUnconfigured(t *testing.T) {
	cfg := Config{TokenConfigured: false, Tenant: tenant()}
	_, err := Authenticate("127.0.0.1", "Bearer anything", cfg)
	var ae *Error
	if !errors.As(err, &ae) || ae.Code != "UNAUTHENTICATED" {
		t.Errorf("expected UNAUTHENTICATED, got %v", err)
	}
}

func TestAuthenticateNonBearerScheme(t *testing.T) {
	cfg := Config{Token: "secret", TokenConfigured: true, Tenant: tenant()}
	_, err := Authenticate("127.0.0.1", "Basic secret", cfg)
	var ae *Error
	if !errors.As(err, &ae) || ae.Code != "UNAUTHENTICATED" {
		t.Errorf("expected UNAUTHENTICATED, got %v", err)
	}
}

func TestHasScopeAndWildcard(t *testing.T) {
	p := tenant()
	if !p.HasScope("run:read") {
		t.Error("expected run:read")
	}
	if p.HasScope("memory:write") {
		t.Error("did not expect memory:write")
	}
	wild := Principal{Scopes: []string{"*"}}
	if !wild.HasScope("anything:goes") {
		t.Error("wildcard should match")
	}
}

func TestRequireScope(t *testing.T) {
	if err := RequireScope(tenant(), "run:read"); err != nil {
		t.Errorf("expected ok, got %v", err)
	}
	err := RequireScope(tenant(), "memory:write")
	var ae *Error
	if !errors.As(err, &ae) || ae.Code != "FORBIDDEN" {
		t.Errorf("expected FORBIDDEN, got %v", err)
	}
}
