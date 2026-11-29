// Package webguard is the Go port of the SSRF guard (services/web/guard.py).
//
// First strangler-migration piece: platform-agnostic URL/IP policy mirroring the
// Python owner so the Go core can replace it behind the same contract. Automation
// must reject loopback/private/link-local/metadata/CGNAT/reserved targets; DNS
// answers are all validated and the connection is pinned to a validated IP.
package webguard

import (
	"net"
	"net/url"
	"strconv"
	"strings"
	"unicode"
)

// Error is a structured guard error mirroring the Python WebError codes.
type Error struct {
	Code      string
	Message   string
	Retryable bool
}

func (e *Error) Error() string { return e.Message }

func newErr(code, msg string) *Error { return &Error{Code: code, Message: msg} }

var denyV4Nets []*net.IPNet
var globalV6Net *net.IPNet

func init() {
	for _, cidr := range []string{
		"0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
		"169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
		"192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24",
		"203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4", "255.255.255.255/32",
	} {
		_, n, err := net.ParseCIDR(cidr)
		if err != nil {
			panic(err)
		}
		denyV4Nets = append(denyV4Nets, n)
	}
	_, globalV6Net, _ = net.ParseCIDR("2000::/3")
}

// IPIsPublic reports whether ip is a globally routable unicast address.
// IPv4-mapped IPv6 is reduced to IPv4 and checked against the denylist; pure
// IPv6 must sit in global unicast 2000::/3.
func IPIsPublic(ipStr string) bool {
	ip := net.ParseIP(ipStr)
	if ip == nil {
		return false
	}
	if v4 := ip.To4(); v4 != nil {
		for _, n := range denyV4Nets {
			if n.Contains(v4) {
				return false
			}
		}
		return true
	}
	return globalV6Net.Contains(ip)
}

// ValidateURLSyntax checks scheme/userinfo/host/port/control characters.
func ValidateURLSyntax(raw string) (*url.URL, error) {
	if raw == "" || strings.ContainsFunc(raw, func(r rune) bool {
		return r <= 0x1f || r == 0x7f || unicode.IsSpace(r)
	}) {
		return nil, newErr("VALIDATION_FAILED", "url must be a non-empty http(s) URL without control characters")
	}
	u, err := url.Parse(raw)
	if err != nil {
		return nil, newErr("VALIDATION_FAILED", "invalid URL")
	}
	if u.Scheme != "http" && u.Scheme != "https" {
		return nil, newErr("VALIDATION_FAILED", "only http/https URLs are allowed")
	}
	if u.User != nil {
		return nil, newErr("VALIDATION_FAILED", "URLs with embedded credentials are not allowed")
	}
	if u.Hostname() == "" {
		return nil, newErr("VALIDATION_FAILED", "URL must contain a host")
	}
	if port := u.Port(); port != "" {
		p, err := strconv.Atoi(port)
		if err != nil || p < 1 || p > 65535 {
			return nil, newErr("VALIDATION_FAILED", "invalid port")
		}
	}
	return u, nil
}

// Resolver returns the IP answers for a host (injectable for tests).
type Resolver func(host string) ([]string, error)

func defaultResolver(host string) ([]string, error) {
	ips, err := net.LookupIP(host)
	if err != nil {
		return nil, err
	}
	out := make([]string, 0, len(ips))
	for _, ip := range ips {
		out = append(out, ip.String())
	}
	return out, nil
}

// ResolvePublicIP returns a validated public IP for host. It rejects if ANY
// answer is non-public (conservative against multi-answer/rebinding); the caller
// pins the returned IP for the actual connection.
func ResolvePublicIP(host string, resolver Resolver) (string, error) {
	if ip := net.ParseIP(strings.Trim(host, "[]")); ip != nil {
		if !IPIsPublic(ip.String()) {
			return "", newErr("FORBIDDEN", "target address is not a public internet address")
		}
		return ip.String(), nil
	}
	if resolver == nil {
		resolver = defaultResolver
	}
	answers, err := resolver(host)
	if err != nil || len(answers) == 0 {
		e := newErr("UPSTREAM_UNAVAILABLE", "could not resolve host")
		e.Retryable = true
		return "", e
	}
	for _, a := range answers {
		if !IPIsPublic(a) {
			return "", newErr("FORBIDDEN", "target resolves to a non-public address")
		}
	}
	for _, a := range answers {
		if !strings.Contains(a, ":") {
			return a, nil
		}
	}
	return answers[0], nil
}
