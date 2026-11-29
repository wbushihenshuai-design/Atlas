"""Web owner fetch/search behaviour. MockTransport + injected DNS; no real network."""
from __future__ import annotations

import httpx
import pytest

from services.web import WebError, WebService


def make_service(handler, dns=None, **kw):
    dns = dns if dns is not None else {"example.com": ["93.184.216.34"]}
    client = httpx.Client(transport=httpx.MockTransport(handler),
                          follow_redirects=False, trust_env=False)
    return WebService(client=client, resolver=lambda h: dns.get(h, []), **kw)


def test_fetch_pins_ip_and_extracts():
    seen = {}

    def handler(request):
        seen["host"] = request.url.host
        seen["host_header"] = request.headers["host"]
        return httpx.Response(200, html="<html><head><title>Hi</title></head>"
                                        "<body><p>Hello world</p></body></html>")

    svc = make_service(handler)
    result = svc.fetch_url(url="https://example.com/page")
    # Connection pinned to the validated IP; Host header keeps the real name.
    assert seen["host"] == "93.184.216.34"
    assert seen["host_header"] == "example.com"
    assert result["output"]["title"] == "Hi"
    assert "Hello world" in result["output"]["content"]
    assert result["output"]["status"] == 200


def test_fetch_max_chars_truncates():
    body = "<p>" + ("x" * 5000) + "</p>"
    svc = make_service(lambda r: httpx.Response(200, html=body))
    out = svc.fetch_url(url="https://example.com/", max_chars=100)["output"]
    assert out["truncated"] is True and len(out["content"]) == 100


def test_fetch_byte_cap():
    big = "a" * (3 * 1024 * 1024)
    svc = make_service(lambda r: httpx.Response(200, text=big,
                                                headers={"content-type": "text/plain"}),
                       max_bytes=1024 * 1024)
    out = svc.fetch_url(url="https://example.com/")["output"]
    assert out["bytes"] <= 1024 * 1024


def test_fetch_redirect_revalidated():
    dns = {"example.com": ["93.184.216.34"], "other.com": ["93.184.216.35"]}

    def handler(request):
        if request.headers["host"] == "example.com":
            return httpx.Response(302, headers={"location": "https://other.com/final"})
        return httpx.Response(200, html="<title>Final</title>")

    svc = make_service(handler, dns=dns)
    out = svc.fetch_url(url="https://example.com/start")["output"]
    assert out["title"] == "Final" and "other.com" in out["url"]


def test_fetch_redirect_to_private_forbidden():
    dns = {"example.com": ["93.184.216.34"], "private.com": ["10.0.0.1"]}
    svc = make_service(lambda r: httpx.Response(302, headers={"location": "http://private.com/x"}),
                       dns=dns)
    with pytest.raises(WebError) as exc:
        svc.fetch_url(url="https://example.com/")
    assert exc.value.code == "FORBIDDEN"


def test_fetch_private_ip_literal_forbidden():
    svc = make_service(lambda r: httpx.Response(200, text="ok"))
    with pytest.raises(WebError) as exc:
        svc.fetch_url(url="http://169.254.169.254/latest/meta-data/")
    assert exc.value.code == "FORBIDDEN"


@pytest.mark.parametrize("status,retry", [(404, False), (503, True), (429, True)])
def test_fetch_http_error(status, retry):
    svc = make_service(lambda r: httpx.Response(status))
    with pytest.raises(WebError) as exc:
        svc.fetch_url(url="https://example.com/")
    assert exc.value.code == "UPSTREAM_UNAVAILABLE" and exc.value.retryable is retry


_DDG_HTML = """
<div class="result">
  <a rel="nofollow" class="result__a"
     href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fpage&amp;rut=x">Example <b>Title</b></a>
  <a class="result__snippet" href="#">A snippet here</a>
</div>
"""


def test_search_parses_results():
    dns = {"html.duckduckgo.com": ["93.184.216.34"]}
    svc = make_service(lambda r: httpx.Response(200, html=_DDG_HTML), dns=dns)
    out = svc.web_search(query="example", max_results=5)["output"]
    assert out["provider"] == "duckduckgo-html"
    assert out["results"][0]["url"] == "https://example.org/page"
    assert "Example" in out["results"][0]["title"]
    assert out["results"][0]["snippet"] == "A snippet here"


@pytest.mark.parametrize("status", [403, 429, 503])
def test_search_provider_error_retryable(status):
    dns = {"html.duckduckgo.com": ["93.184.216.34"]}
    svc = make_service(lambda r: httpx.Response(status), dns=dns)
    with pytest.raises(WebError) as exc:
        svc.web_search(query="x")
    assert exc.value.code == "SEARCH_UNAVAILABLE" and exc.value.retryable is True


def test_search_no_results_retryable():
    dns = {"html.duckduckgo.com": ["93.184.216.34"]}
    svc = make_service(lambda r: httpx.Response(200, html="<html>nothing</html>"), dns=dns)
    with pytest.raises(WebError) as exc:
        svc.web_search(query="x")
    assert exc.value.code == "SEARCH_UNAVAILABLE"


def test_search_empty_query():
    svc = make_service(lambda r: httpx.Response(200))
    with pytest.raises(WebError) as exc:
        svc.web_search(query="   ")
    assert exc.value.code == "VALIDATION_FAILED"
