"""SSRF guard for the stateless web owner (contracts/compatibility.md #12/#13).

Platform-agnostic: pure URL/IP policy, no OS-specific code. The web owner must
REJECT loopback/private/link-local/metadata/CGNAT/reserved targets (the opposite
of the MCP loopback-only guard). DNS answers are validated and the connection is
pinned to a validated IP to close the resolve-then-rebind window; every redirect
hop is re-validated. Error messages never echo credentials or the raw URL query.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urlsplit

# Explicit denylist of non-public IPv4 ranges. Explicit (not relying on
# ipaddress.is_private) so behaviour is stable across Python versions and
# covers CGNAT / metadata / documentation / benchmark / reserved space.
_DENY_V4 = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24",
    "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4", "255.255.255.255/32",
)]
# IPv6: only global unicast 2000::/3 is allowed; everything else (::1, fe80::/10,
# fc00::/7, multicast, IPv4-mapped, etc.) is rejected.
_GLOBAL_V6 = ipaddress.ip_network("2000::/3")

_CONTROL = re.compile(r"[\x00-\x1f\x7f\s]")


class WebError(Exception):
    """Structured web-owner error; the composition maps it to a ToolError code."""

    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True)
class ParsedUrl:
    scheme: str
    host: str
    port: int
    path: str  # path + query + fragment, as sent on the request line

    @property
    def origin(self) -> str:
        default = 443 if self.scheme == "https" else 80
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}" + ("" if self.port == default else f":{self.port}")


def ip_is_public(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return ip_is_public(str(addr.ipv4_mapped))
        return addr in _GLOBAL_V6
    return not any(addr in net for net in _DENY_V4)


def validate_url_syntax(url: str) -> ParsedUrl:
    if not isinstance(url, str) or not url or _CONTROL.search(url):
        raise WebError("VALIDATION_FAILED", "url must be a non-empty http(s) URL without control characters")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise WebError("VALIDATION_FAILED", "only http/https URLs are allowed")
    if parts.username is not None or parts.password is not None:
        raise WebError("VALIDATION_FAILED", "URLs with embedded credentials are not allowed")
    host = parts.hostname
    if not host:
        raise WebError("VALIDATION_FAILED", "URL must contain a host")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise WebError("VALIDATION_FAILED", "invalid port") from None
    if not (1 <= port <= 65535):
        raise WebError("VALIDATION_FAILED", "invalid port")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return ParsedUrl(scheme=parts.scheme, host=host, port=port, path=path)


def _default_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return [info[4][0] for info in infos]


def resolve_public_ip(host: str, resolver: Optional[Callable[[str], list[str]]] = None) -> str:
    """Return a validated public IP for host. Reject if ANY answer is non-public.

    Conservative against multi-answer/rebinding: a hostname that resolves to even
    one private address is refused. The caller pins the returned IP for the actual
    connection so a second, different DNS answer cannot redirect the request.
    """
    # IP literal: validate directly, no DNS.
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        if not ip_is_public(str(literal)):
            raise WebError("FORBIDDEN", "target address is not a public internet address")
        return str(literal)
    resolve = resolver or _default_resolver
    try:
        answers = resolve(host)
    except (socket.gaierror, OSError, UnicodeError):
        raise WebError("UPSTREAM_UNAVAILABLE", "could not resolve host", retryable=True) from None
    if not answers:
        raise WebError("UPSTREAM_UNAVAILABLE", "could not resolve host", retryable=True)
    for ip in answers:
        if not ip_is_public(ip):
            raise WebError("FORBIDDEN", "target resolves to a non-public address")
    # Prefer IPv4 for the pinned connection when available.
    for ip in answers:
        if ":" not in ip:
            return ip
    return answers[0]
