"""Stateless web owner: SSRF-safe fetch + pluggable search (Wave 1, P04).

Platform-agnostic. Replaces the v1 NOT_IMPLEMENTED fetch_url/web_search by being
injected as owner callbacks into the tools LegacyAdapter. Unlike the legacy
root tools.py fetch, this enforces SSRF/size/redirect policy per
contracts/compatibility.md #12/#13 and does not hard-bind to r.jina.ai.

No real network is required for the unit tests: the httpx client and the DNS
resolver are injectable. Real-provider search reliability is a runtime
acceptance item, not claimed here.
"""
from __future__ import annotations

import html as _html
import re
from typing import Any, Callable, Optional
from urllib.parse import quote, urljoin

import httpx

from services.web.guard import (
    ParsedUrl,
    WebError,
    resolve_public_ip,
    validate_url_syntax,
)

_DEFAULT_MAX_BYTES = 2 * 1024 * 1024
_REDIRECT_CODES = {301, 302, 303, 307, 308}
_SCRIPT_STYLE = re.compile(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>")
_TAG = re.compile(r"(?s)<[^>]+>")
_TITLE = re.compile(r"(?is)<title[^>]*>(.*?)</title>")
_WS = re.compile(r"\s+")


def _html_to_text(raw: bytes, content_type: str, max_chars: int) -> tuple[str, str, bool]:
    charset = "utf-8"
    match = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    if match:
        charset = match.group(1)
    try:
        text = raw.decode(charset, errors="replace")
    except (LookupError, UnicodeError):
        text = raw.decode("utf-8", errors="replace")
    title_match = _TITLE.search(text)
    title = _WS.sub(" ", _html.unescape(title_match.group(1))).strip() if title_match else ""
    body = _SCRIPT_STYLE.sub(" ", text)
    body = _TAG.sub(" ", body)
    body = _html.unescape(body)
    body = _WS.sub(" ", body).strip()
    truncated = len(body) > max_chars
    return title, body[:max_chars], truncated


class DuckDuckGoHtmlProvider:
    """Keyless default search provider. Swappable; not a hard dependency."""

    name = "duckduckgo-html"
    _RESULT = re.compile(
        r'(?is)<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>')
    _SNIPPET = re.compile(r'(?is)<a[^>]+class="result__snippet"[^>]*>(.*?)</a>')

    def search_url(self, query: str) -> str:
        return "https://html.duckduckgo.com/html/?q=" + quote(query)

    def parse(self, text: str, max_results: int) -> list[dict[str, str]]:
        snippets = self._SNIPPET.findall(text)
        results: list[dict[str, str]] = []
        for index, (href, title_html) in enumerate(self._RESULT.findall(text)):
            url = _html.unescape(href)
            if url.startswith("//"):
                url = "https:" + url
            # DDG wraps targets in /l/?uddg=<encoded>; unwrap to the real URL.
            if "uddg=" in url:
                from urllib.parse import parse_qs, urlsplit
                qs = parse_qs(urlsplit(url).query)
                if qs.get("uddg"):
                    url = qs["uddg"][0]
            if not url.startswith("http"):
                continue
            title = _WS.sub(" ", _html.unescape(_TAG.sub(" ", title_html))).strip()
            snippet = ""
            if index < len(snippets):
                snippet = _WS.sub(" ", _html.unescape(_TAG.sub(" ", snippets[index]))).strip()
            results.append({"title": title, "url": url, "snippet": snippet})
            if len(results) >= max_results:
                break
        return results


class WebService:
    def __init__(self, *, client: Optional[httpx.Client] = None,
                 resolver: Optional[Callable[[str], list[str]]] = None,
                 max_bytes: int = _DEFAULT_MAX_BYTES, max_redirects: int = 5,
                 timeout: float = 25.0, search_provider: Optional[Any] = None):
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(timeout, connect=5.0), follow_redirects=False, trust_env=False)
        self._owns_client = client is None
        self._resolver = resolver
        self._max_bytes = max_bytes
        self._max_redirects = max_redirects
        self._search = search_provider or DuckDuckGoHtmlProvider()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _pinned_request(self, parsed: ParsedUrl, ip: str) -> httpx.Request:
        host_literal = f"[{ip}]" if ":" in ip else ip
        url = f"{parsed.scheme}://{host_literal}:{parsed.port}{parsed.path}"
        default = 443 if parsed.scheme == "https" else 80
        host_header = (f"[{parsed.host}]" if ":" in parsed.host else parsed.host)
        if parsed.port != default:
            host_header += f":{parsed.port}"
        headers = {"Host": host_header, "User-Agent": "atlas-web/0.1"}
        extensions = {"sni_hostname": parsed.host} if parsed.scheme == "https" else {}
        return httpx.Request("GET", url, headers=headers, extensions=extensions)

    def _safe_get(self, url: str) -> tuple[bytes, int, str, str]:
        current = validate_url_syntax(url)
        for _ in range(self._max_redirects + 1):
            ip = resolve_public_ip(current.host, self._resolver)
            request = self._pinned_request(current, ip)
            try:
                response = self._client.send(request, stream=True)
            except httpx.HTTPError:
                raise WebError("UPSTREAM_UNAVAILABLE", "web request failed", retryable=True) from None
            try:
                if response.status_code in _REDIRECT_CODES:
                    location = response.headers.get("location")
                    if not location:
                        raise WebError("UPSTREAM_UNAVAILABLE", "redirect without Location")
                    base = current.origin + current.path
                    current = validate_url_syntax(urljoin(base, location))
                    continue
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    chunks.append(chunk)
                    total += len(chunk)
                    if total >= self._max_bytes:
                        break
                body = b"".join(chunks)[: self._max_bytes]
                content_type = response.headers.get("content-type", "")
                return body, response.status_code, content_type, current.origin + current.path
            finally:
                response.close()
        raise WebError("UPSTREAM_UNAVAILABLE", "too many redirects", retryable=False)

    def fetch_url(self, *, url: str, max_chars: int = 4000) -> dict[str, Any]:
        max_chars = max(1, min(int(max_chars), 100000))
        body, status, content_type, final_url = self._safe_get(url)
        if status >= 400:
            raise WebError("UPSTREAM_UNAVAILABLE", f"upstream returned HTTP {status}",
                           retryable=status in (408, 429, 500, 502, 503, 504))
        title, content, truncated = _html_to_text(body, content_type, max_chars)
        output = {"url": final_url, "status": status, "title": title,
                  "content": content, "truncated": truncated, "bytes": len(body)}
        text = f"HTTP {status}  {final_url}\ntitle: {title}\n\n{content}"
        return {"output": output, "text": text}

    def web_search(self, *, query: str, max_results: int = 5) -> dict[str, Any]:
        query = (query or "").strip()
        if not query:
            raise WebError("VALIDATION_FAILED", "query must be non-empty")
        max_results = max(1, min(int(max_results), 20))
        url = self._search.search_url(query)
        body, status, content_type, _ = self._safe_get(url)
        if status != 200:
            raise WebError("SEARCH_UNAVAILABLE",
                           f"search provider returned HTTP {status}; retry later or use fetch_url on a known site",
                           retryable=True)
        text = body.decode("utf-8", errors="replace")
        results = self._search.parse(text, max_results)
        if not results:
            raise WebError("SEARCH_UNAVAILABLE",
                           "no results parsed (provider may be rate-limiting or changed layout); "
                           "retry later or use fetch_url on a known site", retryable=True)
        lines = [f"- {r['title']}\n  {r['url']}\n  {r['snippet']}" for r in results]
        return {"output": {"query": query, "provider": self._search.name, "results": results},
                "text": "\n".join(lines)}
