"""Stateless web owner (fetch/search + SSRF policy). See services/web/README.md."""
from services.web.guard import WebError, ip_is_public, resolve_public_ip, validate_url_syntax
from services.web.service import DuckDuckGoHtmlProvider, WebService

__all__ = [
    "WebError",
    "WebService",
    "DuckDuckGoHtmlProvider",
    "ip_is_public",
    "resolve_public_ip",
    "validate_url_syntax",
]
