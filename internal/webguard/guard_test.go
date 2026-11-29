package webguard

import (
	"errors"
	"testing"
)

func TestIPIsPublic(t *testing.T) {
	public := []string{"93.184.216.34", "8.8.8.8", "1.1.1.1", "2606:2800:220:1:248:1893:25c8:1946"}
	for _, ip := range public {
		if !IPIsPublic(ip) {
			t.Errorf("expected public: %s", ip)
		}
	}
	nonPublic := []string{
		"127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1",
		"169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1", "240.0.0.1",
		"255.255.255.255", "192.0.2.1", "198.51.100.1", "203.0.113.1", "198.18.0.1",
		"::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1",
	}
	for _, ip := range nonPublic {
		if IPIsPublic(ip) {
			t.Errorf("expected non-public: %s", ip)
		}
	}
}

func TestValidateURLSyntaxValid(t *testing.T) {
	u, err := ValidateURLSyntax("https://example.com/a?b=1")
	if err != nil {
		t.Fatal(err)
	}
	if u.Scheme != "https" || u.Hostname() != "example.com" {
		t.Errorf("bad parse: %+v", u)
	}
}

func TestValidateURLSyntaxRejected(t *testing.T) {
	bad := []string{
		"ftp://example.com/", "file:///etc/passwd", "gopher://x/",
		"http://user:pass@example.com/", "http://@example.com/",
		"http://", "https://example.com:99999/", "http://exa mple.com/",
		"http://example.com/\x00", "",
	}
	for _, raw := range bad {
		_, err := ValidateURLSyntax(raw)
		var ge *Error
		if !errors.As(err, &ge) || ge.Code != "VALIDATION_FAILED" {
			t.Errorf("expected VALIDATION_FAILED for %q, got %v", raw, err)
		}
	}
}

func TestResolvePublicIPLiteral(t *testing.T) {
	ip, err := ResolvePublicIP("93.184.216.34", nil)
	if err != nil || ip != "93.184.216.34" {
		t.Errorf("got %s %v", ip, err)
	}
	_, err = ResolvePublicIP("127.0.0.1", nil)
	var ge *Error
	if !errors.As(err, &ge) || ge.Code != "FORBIDDEN" {
		t.Errorf("expected FORBIDDEN, got %v", err)
	}
}

func TestResolvePublicIPHostname(t *testing.T) {
	ok := func(string) ([]string, error) { return []string{"93.184.216.34"}, nil }
	ip, err := ResolvePublicIP("example.com", ok)
	if err != nil || ip != "93.184.216.34" {
		t.Errorf("got %s %v", ip, err)
	}

	mixed := func(string) ([]string, error) { return []string{"93.184.216.34", "10.0.0.1"}, nil }
	_, err = ResolvePublicIP("example.com", mixed)
	var ge *Error
	if !errors.As(err, &ge) || ge.Code != "FORBIDDEN" {
		t.Errorf("expected FORBIDDEN for mixed answers, got %v", err)
	}

	fail := func(string) ([]string, error) { return nil, errors.New("dns") }
	_, err = ResolvePublicIP("nope.invalid", fail)
	if !errors.As(err, &ge) || ge.Code != "UPSTREAM_UNAVAILABLE" || !ge.Retryable {
		t.Errorf("expected retryable UPSTREAM_UNAVAILABLE, got %v", err)
	}

	empty := func(string) ([]string, error) { return []string{}, nil }
	_, err = ResolvePublicIP("empty.invalid", empty)
	if !errors.As(err, &ge) || !ge.Retryable {
		t.Errorf("expected retryable error for empty answers, got %v", err)
	}
}
