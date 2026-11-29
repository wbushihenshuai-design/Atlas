// Package gatewayauth is the Go port of services/gateway/auth.py (G0 #1/#14).
//
// Single-tenant bearer authentication with loopback-safe defaults: loopback may
// pass without a token when allowed; any presented Bearer token must match
// (constant-time), even on loopback; non-loopback always needs the configured
// token (unconfigured => deny). The client-supplied principal is never trusted.
package gatewayauth

import (
	"crypto/subtle"
	"strings"
)

// Error is a structured auth error mirroring the Python gateway error codes.
type Error struct {
	Code    string
	Message string
}

func (e *Error) Error() string { return e.Message }

// Principal is the authenticated identity (derived from auth, never the client).
type Principal struct {
	PrincipalID string
	Kind        string
	Scopes      []string
}

// HasScope reports whether the principal holds scope (or the "*" wildcard).
func (p Principal) HasScope(scope string) bool {
	for _, s := range p.Scopes {
		if s == scope || s == "*" {
			return true
		}
	}
	return false
}

// IsLoopback matches the Python loopback set/prefix.
func IsLoopback(host string) bool {
	return host == "127.0.0.1" || host == "::1" || host == "localhost" || strings.HasPrefix(host, "127.")
}

// Config carries the gateway auth policy + tenant principal.
type Config struct {
	Token           string
	TokenConfigured bool
	AllowLoopback   bool
	Tenant          Principal
}

// Authenticate applies the bearer/loopback policy and returns the tenant principal.
func Authenticate(host, authorization string, cfg Config) (Principal, error) {
	if authorization != "" {
		scheme, value, _ := strings.Cut(authorization, " ")
		if !strings.EqualFold(scheme, "bearer") || strings.TrimSpace(value) == "" {
			return Principal{}, &Error{Code: "UNAUTHENTICATED", Message: "Authorization must be a Bearer token"}
		}
		if !cfg.TokenConfigured {
			return Principal{}, &Error{Code: "UNAUTHENTICATED", Message: "gateway token is not configured"}
		}
		if subtle.ConstantTimeCompare([]byte(strings.TrimSpace(value)), []byte(cfg.Token)) != 1 {
			return Principal{}, &Error{Code: "UNAUTHENTICATED", Message: "invalid bearer token"}
		}
		return cfg.Tenant, nil
	}
	if IsLoopback(host) && cfg.AllowLoopback {
		return cfg.Tenant, nil
	}
	return Principal{}, &Error{Code: "UNAUTHENTICATED", Message: "a bearer token is required for non-loopback access"}
}

// RequireScope returns FORBIDDEN when the principal lacks the scope.
func RequireScope(p Principal, scope string) error {
	if !p.HasScope(scope) {
		return &Error{Code: "FORBIDDEN", Message: "principal lacks a required scope"}
	}
	return nil
}
