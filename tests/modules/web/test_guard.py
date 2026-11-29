"""SSRF guard negatives + positives. No real network: resolver is injected."""
from __future__ import annotations

import socket

import pytest

from services.web.guard import (
    WebError,
    ip_is_public,
    resolve_public_ip,
    validate_url_syntax,
)


@pytest.mark.parametrize("ip", ["93.184.216.34", "8.8.8.8", "1.1.1.1", "2606:2800:220:1:248:1893:25c8:1946"])
def test_public_ips_allowed(ip):
    assert ip_is_public(ip) is True


@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1",
    "169.254.169.254",  # cloud metadata
    "100.64.0.1",       # CGNAT / tailnet
    "0.0.0.0", "224.0.0.1", "240.0.0.1", "255.255.255.255",
    "192.0.2.1", "198.51.100.1", "203.0.113.1", "198.18.0.1",
    "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1",
])
def test_non_public_ips_rejected(ip):
    assert ip_is_public(ip) is False


def test_syntax_valid():
    p = validate_url_syntax("https://example.com/a?b=1")
    assert p.scheme == "https" and p.host == "example.com" and p.port == 443
    assert p.path == "/a?b=1"


@pytest.mark.parametrize("url", [
    "ftp://example.com/", "file:///etc/passwd", "gopher://x/",
    "http://user:pass@example.com/", "http://@example.com/",
    "http://", "https://example.com:99999/", "http://exa mple.com/",
    "http://example.com/\x00", "",
])
def test_syntax_rejected(url):
    with pytest.raises(WebError) as exc:
        validate_url_syntax(url)
    assert exc.value.code == "VALIDATION_FAILED"


def test_resolve_ip_literal_public():
    assert resolve_public_ip("93.184.216.34") == "93.184.216.34"


def test_resolve_ip_literal_private_forbidden():
    with pytest.raises(WebError) as exc:
        resolve_public_ip("127.0.0.1")
    assert exc.value.code == "FORBIDDEN"


def test_resolve_hostname_public():
    assert resolve_public_ip("example.com", resolver=lambda h: ["93.184.216.34"]) == "93.184.216.34"


def test_resolve_mixed_answers_forbidden():
    with pytest.raises(WebError) as exc:
        resolve_public_ip("example.com", resolver=lambda h: ["93.184.216.34", "10.0.0.1"])
    assert exc.value.code == "FORBIDDEN"


def test_resolve_private_hostname_forbidden():
    with pytest.raises(WebError) as exc:
        resolve_public_ip("internal.corp", resolver=lambda h: ["192.168.0.10"])
    assert exc.value.code == "FORBIDDEN"


def test_resolve_dns_failure_retryable():
    def boom(h):
        raise socket.gaierror("no such host")
    with pytest.raises(WebError) as exc:
        resolve_public_ip("nope.invalid", resolver=boom)
    assert exc.value.code == "UPSTREAM_UNAVAILABLE" and exc.value.retryable is True


def test_resolve_empty_answers_retryable():
    with pytest.raises(WebError) as exc:
        resolve_public_ip("empty.invalid", resolver=lambda h: [])
    assert exc.value.retryable is True
