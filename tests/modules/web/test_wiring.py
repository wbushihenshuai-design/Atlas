"""Boundary integration: web owner injected into LegacyAdapter replaces NOT_IMPLEMENTED.

Replicates deploy/compose/tools_artifacts_app.py wiring at the tools boundary
(no HTTP server, no real network). Proves the v1 tool path now executes and that
SSRF surfaces as the structured FORBIDDEN code, not a generic upstream failure.
"""
from __future__ import annotations

import threading

import httpx
import pytest

from services.artifacts.service import ArtifactService
from services.tools.legacy import LegacyAdapter
from services.tools.models import ToolCall, ToolError
from services.tools.registry import ToolRegistry
from services.tools.sandbox import ProcessSandbox
from services.web import WebError, WebService

WS = "ws_019b0000-0000-7000-8000-000000000002"
RUN = "run_019b0000-0000-7000-8000-000000000003"
USR = "usr_019b0000-0000-7000-8000-000000000005"


def _web(fn):
    def wrapper(*, workspace_id, run_id, principal, **kwargs):
        try:
            return fn(**kwargs)
        except WebError as exc:
            raise ToolError(exc.code, exc.message, retryable=exc.retryable) from None
    return wrapper


def make_adapter(tmp_path, handler, dns, *, wire=True):
    artifacts = ArtifactService(tmp_path / "store")
    client = httpx.Client(transport=httpx.MockTransport(handler),
                          follow_redirects=False, trust_env=False)
    web = WebService(client=client, resolver=lambda h: dns.get(h, []))
    kwargs = {"fetch_url": _web(web.fetch_url), "web_search": _web(web.web_search)} if wire else {}
    return LegacyAdapter(artifacts, ProcessSandbox(), **kwargs)


def make_call(name, args):
    return ToolCall.create(name=name, arguments=args, workspace_id=WS, run_id=RUN,
                           principal={"principal_id": USR, "kind": "user",
                                      "scopes": ["tools:execute", "web:read"]},
                           timeout_ms=25000)


def execute(adapter, name, args):
    spec = ToolRegistry().get(name)
    return adapter.execute(make_call(name, args), spec,
                           timeout_ms=25000, cancel_event=threading.Event())


def test_unwired_still_not_implemented(tmp_path):
    adapter = make_adapter(tmp_path, lambda r: httpx.Response(200), {}, wire=False)
    with pytest.raises(ToolError) as exc:
        execute(adapter, "fetch_url", {"url": "https://example.com/"})
    assert exc.value.code == "NOT_IMPLEMENTED"


def test_fetch_url_wired_succeeds(tmp_path):
    adapter = make_adapter(tmp_path,
                           lambda r: httpx.Response(200, html="<title>OK</title><p>body text</p>"),
                           {"example.com": ["93.184.216.34"]})
    result = execute(adapter, "fetch_url", {"url": "https://example.com/"})
    assert result.status == "succeeded"
    assert result.output["title"] == "OK"
    assert "body text" in result.output["content"]


def test_fetch_url_ssrf_maps_forbidden(tmp_path):
    adapter = make_adapter(tmp_path, lambda r: httpx.Response(200), {})
    with pytest.raises(ToolError) as exc:
        execute(adapter, "fetch_url", {"url": "http://127.0.0.1/"})
    assert exc.value.code == "FORBIDDEN"


def test_web_search_wired_succeeds(tmp_path):
    html = ('<a rel="nofollow" class="result__a" href="https://example.org/p">T</a>'
            '<a class="result__snippet" href="#">s</a>')
    adapter = make_adapter(tmp_path, lambda r: httpx.Response(200, html=html),
                           {"html.duckduckgo.com": ["93.184.216.34"]})
    result = execute(adapter, "web_search", {"query": "example"})
    assert result.status == "succeeded"
    assert result.output["results"][0]["url"] == "https://example.org/p"
