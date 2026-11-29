"""Single-tenant bearer authentication with loopback-safe defaults (G0 #1/#14).

Policy:
- Loopback clients may pass without a token when ``allow_loopback`` is on
  (the default). They are bound to the configured tenant principal.
- Any presented ``Authorization: Bearer`` token must match the configured
  token, even on loopback; a wrong token is always 401.
- Non-loopback clients always need the configured token. When no token is
  configured, external API access is rejected (unconfigured => deny external
  writes, and reads as well: the safe default).
- ``X-Principal-ID`` from clients is never trusted; the principal is derived
  exclusively from the authentication outcome.

Health endpoints and the static UI shell are exempt (handled in middleware).
"""
from __future__ import annotations

import hmac
from dataclasses import dataclass

from services.gateway.config import GatewayConfig
from services.gateway.errors import forbidden, unauthenticated


@dataclass(frozen=True)
class Principal:
    principal_id: str
    kind: str = "user"
    scopes: frozenset[str] = frozenset()

    def to_dict(self) -> dict[str, object]:
        return {
            "principal_id": self.principal_id,
            "kind": self.kind,
            "scopes": sorted(self.scopes),
        }

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes or "*" in self.scopes


def tenant_principal(config: GatewayConfig) -> Principal:
    return Principal(config.principal_id, "user", frozenset(config.scopes))


def is_loopback(host: str) -> bool:
    return host in {"127.0.0.1", "::1", "localhost"} or host.startswith("127.")


def client_host(scope: dict, trust_proxy_headers: bool) -> str:
    """Resolve the client host from the ASGI scope.

    ``X-Forwarded-For`` is only honoured when explicitly configured; the
    reverse proxy must then strip client-supplied forwarding headers.
    """
    if trust_proxy_headers:
        for key, value in scope.get("headers", []):
            if key == b"x-forwarded-for":
                first = value.decode("latin-1").split(",")[0].strip()
                if first:
                    return first
    client = scope.get("client")
    return client[0] if client else ""


def authenticate(*, host: str, authorization: str | None, config: GatewayConfig) -> Principal:
    if authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() != "bearer" or not value.strip():
            raise unauthenticated("Authorization must be a Bearer token")
        if not config.token_configured:
            raise unauthenticated("gateway token is not configured")
        if not hmac.compare_digest(value.strip(), config.token):
            raise unauthenticated("invalid bearer token")
        return tenant_principal(config)
    if is_loopback(host) and config.allow_loopback:
        return tenant_principal(config)
    raise unauthenticated("a bearer token is required for non-loopback access")


def require_scope(principal: Principal, scope: str) -> None:
    if not principal.has_scope(scope):
        raise forbidden("principal lacks a required scope", details={"required_scope": scope})