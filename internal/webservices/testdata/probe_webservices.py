"""Cross-language probe for internal/webservices (Go port of services/web/service.py).

Run from the repo root:
    python internal/webservices/testdata/probe_webservices.py > internal/webservices/testdata/probe_webservices.out.jsonl

Executes the REAL services/web owner with no source modification and no network:
  - service.py _html_to_text (charset extraction, script/style stripping, tag
    stripping, html.unescape, whitespace collapse, code-point truncation).
  - service.py DuckDuckGoHtmlProvider.search_url / parse (result + snippet
    regexes, protocol-relative hrefs, /l/?uddg= unwrapping, http filter).
  - service.py WebService._safe_get / _pinned_request (IP-pinned URL, Host
    header with default-port elision, SNI extension), redirect policy, size cap,
    content-type passthrough, error codes/retryable flags.
  - service.py fetch_url / web_search envelopes (output keys, text rendering,
    max_chars / max_results clamping, HTTP-status error mapping).
  - guard.py validate_url_syntax projection (scheme/host/port/path/origin) as the
    seam internal/webguard already owns; the acceptance decision itself is NOT
    re-ported (webguard validates).

httpx is driven through httpx.MockTransport and the DNS answers are injected, so
the probe is deterministic (two consecutive runs byte-match). Each line is
{"case", "out"}; gen_test_pins.py turns them into Go alignment pins.
"""
from __future__ import annotations

import html
import json
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from services.web import service as webmod  # noqa: E402
from services.web.guard import WebError, validate_url_syntax  # noqa: E402
from services.web.service import (  # noqa: E402
    DuckDuckGoHtmlProvider, WebService, _html_to_text,
)

PUBLIC = "93.184.216.34"


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def err_out(exc):
    if isinstance(exc, WebError):
        return {"ok": False, "kind": "WebError", "code": exc.code,
                "message": exc.message, "retryable": exc.retryable}
    return {"ok": False, "kind": type(exc).__name__, "err": str(exc)}


emit("env", {"python": sys.version.split()[0], "httpx": httpx.__version__,
             "platform": sys.platform, "default_max_bytes": webmod._DEFAULT_MAX_BYTES,
             "redirect_codes": sorted(webmod._REDIRECT_CODES)})

# ---------------------------------------------------------------- html.unescape
UNESC = [
    "&amp;", "&amp", "&#231;", "&#xE7;", "&#Xe7;", "&#0;", "&#13;", "&#128;",
    "&#150;", "&#1;", "&notit;", "&not", "&notin;", "&ampx", "&#xD800;",
    "&#x110000;", "&#999999999999999999999;", "&lt;&gt;", "&nbsp;", "&nbsp",
    "&NotEqualTilde;", "&fjlig;", "&copy;", "&copy", "&#x1F600;", "&#x7f;",
    "&#x9f;", "&#x10ffff;", "&#xfffe;", "x&y", "&&amp;", "&#x;", "&#;",
    "&#00000000000000000000065;", "&" + "a" * 40 + ";", "&" + ";" * 3,
    "&#x1000000000000;", "&#x00000041;", "&#x00000000000041;", "&#12a;",
    "&#x+41;", "&AMP", "&Amp;", "&amp;amp;", "&nbsp ;", "&", "&&", "&;",
    "&#xd7ff;", "&#xe000;", "&#x80;", "&#127;", "&#9;", "&#10;", "&#11;",
    "a&b&c", "&apos;", "&sect", "&sect;", "&times", "&times;", "&emsp13;",
    "\u00e9&amp;\u00e9", "&" + "z" * 32 + ";", "&" + "z" * 33 + ";",
    "&amp" + ";" * 2, "&#xffff;", "&#xffffd;", "&#xfdd0;",
]
for s in UNESC:
    emit("unescape", [s, html.unescape(s)])
# the full html5 named-reference table (with and without ";" as the dict defines)
for key in sorted(html.entities.html5):
    emit("unescape_table", ["&" + key, html.entities.html5[key]])
# numeric sweep: every code point the invalid-charref/codepoint rules touch
NUMERIC = ([0, 1, 8, 9, 11, 12, 13, 14, 31, 32, 65, 126, 127, 128, 129, 150, 159,
            160, 0xD7FF, 0xD800, 0xDFFF, 0xE000, 0xFDD0, 0xFDEF, 0xFDF0, 0xFFFD,
            0xFFFE, 0xFFFF, 0x10000, 0x1FFFE, 0x10FFFD, 0x10FFFE, 0x10FFFF, 0x110000])
for num in NUMERIC:
    emit("unescape_num", ["&#%d;" % num, "&#x%x;" % num, "&#X%X;" % num,
                          html.unescape("&#%d;" % num), html.unescape("&#x%x;" % num),
                          html.unescape("&#X%X;" % num)])
for num in NUMERIC:
    emit("unescape_raw", ["#%d" % num, "&#%d" % num, html.unescape("&#%d" % num),
                          "#x%x" % num, "&#x%x" % num, html.unescape("&#x%x" % num)])

# ------------------------------------------------------- charset extraction
TYPES = [
    "text/html; charset=utf-8", "text/html; charset=UTF-8", 'text/html; charset="utf-8"',
    "text/html; charset=gbk", "text/html;charset=ISO-8859-1", "charset= x",
    "xx charset= x charset=utf8", "charset=utf-8; charset=gbk", "charſet=utf8",
    "ChArSeT=Cp1252", "text/plain", "", "charset=", "charset=日本語",
    "charset=utf_8", "charset=a.b", "charset=\u00e9", "charset= utf-8 ",
    "text/html; Charset = utf-8", "text/html; charset=utf-16",
]
for ct in TYPES:
    m = webmod.re.search(r"charset=([\w-]+)", ct or "", webmod.re.I)
    emit("charset", [ct, m.group(1) if m else None])

# ------------------------------------------------------------ charset decode
DECODE = [
    ("utf-8", "616263e4b8"), ("utf-8", "fffe"), ("utf-8", "e0e0"),
    ("utf-8", "e4b841"), ("utf-8", "f09f92"), ("utf-8", "61c2"),
    ("utf-8", "eda080"), ("utf-8", "f4908080"), ("utf-8", "c0af"),
    ("utf-8", "e08080"), ("utf-8", "c2a2"), ("utf-8", "f09f9880"),
    ("utf-8", "00"), ("utf-8", ""),
    ("utf8", "e4b8ad"), ("UTF-8", "e4b8ad"),
    ("ascii", "616263e9"), ("ascii", "e9e9"), ("us-ascii", "41e9"),
    ("latin-1", "809f"), ("iso-8859-1", "e9"), ("LATIN1", "ff"),
    ("cp1252", "818d8f909d80"), ("windows-1252", "80"), ("CP1252", "9f"),
    ("iso-8859-15", "a4a6a8b4b8bcbdbe"), ("latin-9", "a4"),
    ("nope", "41"), ("", "41"), ("utf.8", "41"), ("x-user-defined", "41"),
    ("gbk", "d6d0"), ("shift_jis", "93fa"),
]
for name, hexstr in DECODE:
    raw = bytes.fromhex(hexstr)
    try:
        emit("decode", [name, hexstr, {"ok": True, "text": raw.decode(name, errors="replace")}])
    except LookupError as exc:
        emit("decode", [name, hexstr, {"ok": False, "kind": "LookupError", "err": str(exc)}])
    except Exception as exc:  # noqa: BLE001
        emit("decode", [name, hexstr, {"ok": False, "kind": type(exc).__name__, "err": str(exc)}])

# ------------------------------------------------------------- _html_to_text
HTML_CASES = [
    # (name, raw hex, content_type, max_chars)
    ("plain", b"<html><head><title>Hi &amp; bye</title></head><body><p>Hello <b>world</b></p></body></html>",
     "text/html; charset=utf-8", 4000),
    ("upper", b"<TITLE>T &amp; U</TITLE><P>Body</P>", "text/html", 4000),
    ("script_style", b"<head><style>a{b:c}</style></head><script>var x='<p>';</script><noscript>no js</noscript><div>keep</div>", "text/html", 4000),
    ("script_unterminated", b"<script>x<p>tail</p>", "text/html", 4000),
    ("script_space", b"< script >kept</ script >", "text/html", 4000),
    ("script_name_prefix", b"<scriptx>a</script>b", "text/html", 4000),
    ("script_upper_close", b"<SCRIPT>a</SCRIPT>b", "text/html", 4000),
    ("script_attr_close", b"<script a='1'>x</script >tail", "text/html", 4000),
    ("nested_script", b"<script>a<script>b</script>c", "text/html", 4000),
    ("title_attr", b"<title lang='en'>T</title><title>second</title>", "text/html", 4000),
    ("title_unclosed", b"<title>abc", "text/html", 4000),
    ("title_tags", b"<title>a <b>bold</b> c</title>x", "text/html", 4000),
    ("ws", "<p>a\n\tb\r\n\f\v\x1cc\x1f\x85\xa0d\u3000e</p>".encode("utf-8"), "text/html", 4000),
    ("empty", b"", "text/html", 4000),
    ("notags", b"just text &lt;x&gt;", "text/html", 4000),
    ("charset_iso", b"<title>caf\xe9</title><p>d\xe9j\xe0</p>", "text/html; charset=iso-8859-1", 4000),
    ("charset_cp1252", b"<p>\x80\x81x</p>", "text/html; charset=cp1252", 4000),
    ("charset_unknown", b"<p>caf\xc3\xa9</p>", "text/html; charset=nope", 4000),
    ("charset_upper", b"<p>caf\xc3\xa9</p>", "text/html; CHARSET=UTF-8", 4000),
    ("charset_quoted", b"<p>caf\xe9</p>", 'text/html; charset="iso-8859-1"', 4000),
    ("charset_gbk", b"<p>\xd6\xd0</p>", "text/html; charset=gbk", 4000),
    ("trunc", b"<p>abcdefghij</p>", "text/html", 4),
    ("trunc_exact", b"<p>abcd</p>", "text/html", 4),
    ("trunc_wide", b"<p>" + "\u4e2d\u6587\u5b57".encode("utf-8") + b"</p>", "text/html", 2),
    ("trunc_zero", b"<p>abc</p>", "text/html", 0),
    ("entities", b"<p>&amp;&lt;&#65;&#x42;&nbsp;&notit;&#128;</p>", "text/html", 4000),
    ("entity_between", b"<p>a&nbsp;&nbsp;b</p>", "text/html", 4000),
    ("lone_amp", b"<p>a & b</p>", "text/html", 4000),
    ("script_in_title", b"<title><script>x</script>T</title>", "text/html", 4000),
    ("body_only_text", b"no html at all", "application/json", 4000),
    ("lt_gt", b"<p>1 < 2 > 0</p>", "text/html", 4000),
    ("comment", b"<p>a<!-- hi -->b</p>", "text/html", 4000),
]
for name, raw, ct, maxchars in HTML_CASES:
    title, content, truncated = _html_to_text(raw, ct, maxchars)
    emit("html_to_text", [name, raw.hex(), ct, maxchars,
                          {"title": title, "content": content, "truncated": truncated}])

# ------------------------------------------------------------------- quote
for q in ["hello world", "a+b&c=d", "x/y?z", "\u00fc\u00f1\u00ee", "\u65e5\u672c\u8a9e",
          "a%20b", "~._-", "a'b\"c", "a;b,c:d@e", "\x00\x1f", "\U0001f600", "",
          "{}[]|\\^`<>#", "\u00ff", "\ud7ff"]:
    emit("quote", [q, urllib.parse.quote(q)])

# ---------------------------------------------------------- search provider
PROVIDER = DuckDuckGoHtmlProvider()
emit("provider_name", [PROVIDER.name, PROVIDER.search_url("a b&c/d?\u00e9")])

DDG_PAGE = """<html><head><title>ddg</title></head><body>
<a href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa%3Fb%3D1&rut=z" class="result__a">Result <b>One</b></a>
<a class="result__snippet" href="#">Snippet &amp; one</a>
<a class="result__a" href="https://direct.example/b">Second &lt;2&gt;</a>
<a class="result__snippet">  Only   four words </a>
<a href="javascript:void(0)" class="result__a">Bad one</a>
<a class="result__snippet">bad snippet</a>
<a href="https://third.example/c" class="result__a">Third</a>
</body></html>"""

DDG_EDGE = """<a class="result__a" href="https://x.example/q?a=1&amp;b=2">A &amp; B</a>
<a class="result__snippet">S &amp; T</a>
<a class="result__a" href="//proto.example/x">Proto</a>
<a class="result__a" href="https://y.example/l/?uddg=%ff">Bad utf8</a>
<a class="result__a" href="https://z.example/l/?UDDG=https%3A%2F%2Fno.example%2F">Case</a>
<a class="result__a" href="https://w.example/l/?x=1&uddg=">Blank uddg</a>
<a class="result__a" href="https://v.example/l/?uddg=https%3A%2F%2Fa.example%2F1;uddg=https%3A%2F%2Fb.example%2F2">Semi</a>
<a class="result__a" href="https://u.example/l/?uddg=%E4%B8%AD">Unicode</a>
<a class="result__a" href="http://t.example/">No class after</a>
<a href="https://s.example/" class="result__a">Last</a>"""

for page_name, page in [("ddg_page", DDG_PAGE), ("ddg_edge", DDG_EDGE),
                        ("ddg_empty", "<html></html>")]:
    emit("page", [page_name, page])
    for max_results in (1, 2, 5, 20):
        emit("parse", [page_name, max_results,
                       [{"title": r["title"], "url": r["url"], "snippet": r["snippet"]}
                        for r in PROVIDER.parse(page, max_results)]])

# -------------------------------------------------------------- parse_qs mirror
for u in ["https://x/l/?uddg=https%3A%2F%2Fex.com%2Fa%3Fb%3D1",
          "https://x/l/?uddg=a+b", "https://x/l/?uddg=&uddg=second",
          "https://x/l/?x=1&uddg=%zz", "https://x/l/?uddg=%E4%B8%AD",
          "https://x/l/?uddg=%ff", "https://x/l/?uddg", "https://x/l/?uddg=1;uddg=2",
          "https://x/l/", "https://x/l/?UDDG=x", "https://x/l/?uddg=%2B%2b",
          "https://x/l/?a=%zz&uddg=ok", "https://x/l/?uddg=a%00b"]:
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)
    emit("qs", [u, qs.get("uddg")])

# ------------------------------------------------------------------ urljoin
BASES = ["http://example.com/a/b/c", "http://example.com/a/b/c?q=1",
         "http://example.com", "http://example.com/",
         "https://example.com:8443/a/b/", "http://example.com/a/b/c#frag"]
LOCS = ["http://other.com/x", "//other.com/x", "/root", "/root/", "d", "d/",
        "./d", "../d", "../../d", "../../../d", "?q=2", "", "#frag",
        "/a/.//b", "d?x=1#f", "/p;q?x", "//", "/", "..", ".", "d/../e",
        "httpS://x/y", "%2F/x", "/a b", "/a\\\\b", "?q=2#f", "d#f", "../..",
        "/../x", "a//b", "?x=%zz", "./", "..//", "/./", "?a=1&b=2", "x;y"]
for b in BASES:
    for loc in LOCS:
        emit("join", [b, loc, urllib.parse.urljoin(b, loc)])

# ------------------------------------------------------ validate_url_syntax seam
URLS = [
    "http://example.com/a/b?c=1", "HTTP://EXAMPLE.com:8080/x", "https://example.com:443/x",
    "https://example.com:8443", "http://example.com", "http://example.com/",
    "http://example.com/a%2fb", "http://example.com/a b", "http://example.com/p;q?x",
    "http://[::1]:8080/x", "http://[2001:db8::1]/x", "http://user@example.com/",
    "http://example.com:/x", "http://example.com/a?b#c", "http://example.com//",
    "http://example.com/%2f", "http://example.com/../a", "http://ex\u00e4mple.com/x",
]
for u in URLS:
    try:
        p = validate_url_syntax(u)
        emit("url", [u, {"ok": True, "scheme": p.scheme, "host": p.host,
                         "port": p.port, "path": p.path, "origin": p.origin}])
    except Exception as exc:  # noqa: BLE001
        emit("url", [u, err_out(exc)])

# ---------------------------------------------------------------- fetch/search
def make_client(steps, log):
    it = iter(steps)

    def handler(request):
        # Record the httpx-normalized URL components instead of str(url):
        # httpx drops the default port, while the owner's _pinned_request always
        # writes ":port" into the request URL string.
        log.append({
            "scheme": request.url.scheme,
            "host": request.url.host,
            "port": request.url.port or (443 if request.url.scheme == "https" else 80),
            "raw_path": request.url.raw_path.decode("ascii"),
            "method": request.method,
            "host_header": request.headers.get("host"),
            "user_agent": request.headers.get("user-agent"),
            "sni": request.extensions.get("sni_hostname"),
        })
        try:
            step = next(it)
        except StopIteration:  # pragma: no cover - scenario mis-spec
            raise AssertionError("unexpected extra request") from None
        if "error" in step:
            raise getattr(httpx, step["error"])(step.get("msg", "boom"))
        return httpx.Response(step.get("status", 200),
                              headers=step.get("headers", {}),
                              content=bytes.fromhex(step.get("body_hex", "")))

    return httpx.Client(transport=httpx.MockTransport(handler))


def run_scenario(case, *, call, url=None, query=None, max_bytes=2 * 1024 * 1024,
                 max_redirects=5, max_chars=4000, max_results=5,
                 answers=(PUBLIC,), steps=()):
    log = []
    answers = list(answers)

    def resolver(host):
        return answers

    client = make_client(steps, log)
    svc = WebService(client=client, resolver=resolver, max_bytes=max_bytes,
                     max_redirects=max_redirects)
    try:
        if call == "fetch":
            out = svc.fetch_url(url=url, max_chars=max_chars)
            result = {"ok": True, "value": out}
        else:
            out = svc.web_search(query=query, max_results=max_results)
            result = {"ok": True, "value": out}
    except Exception as exc:  # noqa: BLE001
        result = err_out(exc)
    finally:
        client.close()
        svc.close()
    emit(case, {"call": call, "url": url, "query": query,
                "max_bytes": max_bytes, "max_redirects": max_redirects,
                "max_chars": max_chars, "max_results": max_results,
                "answers": answers, "steps": list(steps),
                "requests": log, "result": result})


def step(status=200, headers=None, body=b"", error=None):
    d = {"status": status, "headers": headers or {}, "body_hex": body.hex()}
    if error:
        d["error"] = error
    return d


HTML_OK = b"<html><head><title>T &amp; T</title></head><body><p>Hello web</p></body></html>"

run_scenario("fetch_ok", call="fetch", url="https://example.com/page",
             steps=[step(headers={"content-type": "text/html; charset=utf-8"}, body=HTML_OK)])
run_scenario("fetch_ok_default_port", call="fetch", url="http://example.com:80/a",
             steps=[step(headers={"Content-Type": "text/plain"}, body=b"raw text")])
run_scenario("fetch_ok_nondefault_port", call="fetch", url="http://example.com:8080/a",
             steps=[step(headers={"content-type": "text/plain"}, body=b"x")])
run_scenario("fetch_ipv6_pin", call="fetch", url="https://example.com/v6",
             answers=("2606:2800:220:1:248:1893:25c8:1946",),
             steps=[step(headers={"content-type": "text/plain"}, body=b"v6")])
run_scenario("fetch_ipv6_literal", call="fetch",
             url="http://[2606:2800:220:1:248:1893:25c8:1946]:8080/x?q=1",
             steps=[step(headers={"content-type": "text/plain"}, body=b"v6")])
run_scenario("fetch_empty_body", call="fetch", url="http://example.com/empty",
             steps=[step(status=204, headers={}, body=b"")])
run_scenario("fetch_no_content_type", call="fetch", url="http://example.com/plain",
             steps=[step(body=b"<p>tag</p> &amp;")])
run_scenario("fetch_maxchars_clamp_low", call="fetch", url="http://example.com/",
             max_chars=0, steps=[step(headers={"content-type": "text/html"}, body=b"<p>abcdef</p>")])
run_scenario("fetch_maxchars_clamp_high", call="fetch", url="http://example.com/",
             max_chars=999999, steps=[step(headers={"content-type": "text/html"}, body=b"<p>abcdef</p>")])
run_scenario("fetch_status_404", call="fetch", url="http://example.com/x",
             steps=[step(status=404, body=b"nope")])
run_scenario("fetch_status_429", call="fetch", url="http://example.com/x",
             steps=[step(status=429)])
run_scenario("fetch_status_503", call="fetch", url="http://example.com/x",
             steps=[step(status=503)])
run_scenario("fetch_status_408", call="fetch", url="http://example.com/x",
             steps=[step(status=408)])
run_scenario("fetch_status_400", call="fetch", url="http://example.com/x",
             steps=[step(status=400)])
run_scenario("fetch_size_cap", call="fetch", url="http://example.com/x",
             max_bytes=4, steps=[step(headers={"content-type": "text/plain"}, body=b"0123456789")])
run_scenario("fetch_size_cap_exact", call="fetch", url="http://example.com/x",
             max_bytes=10, steps=[step(headers={"content-type": "text/plain"}, body=b"0123456789")])
run_scenario("fetch_size_cap_html", call="fetch", url="http://example.com/x",
             max_bytes=8, steps=[step(headers={"content-type": "text/html"}, body=HTML_OK)])
run_scenario("fetch_redirect_ok", call="fetch", url="http://example.com/start",
             steps=[step(status=302, headers={"location": "/next"}),
                    step(headers={"content-type": "text/plain"}, body=b"done")])
run_scenario("fetch_redirect_303", call="fetch", url="http://example.com/start",
             steps=[step(status=303, headers={"Location": "http://other.example/x"}),
                    step(headers={"content-type": "text/plain"}, body=b"done")])
run_scenario("fetch_redirect_308", call="fetch", url="http://example.com/a/b",
             steps=[step(status=308, headers={"location": "../c"}),
                    step(headers={"content-type": "text/plain"}, body=b"done")])
run_scenario("fetch_redirect_300", call="fetch", url="http://example.com/start",
             steps=[step(status=300, headers={"location": "/next"}, body=b"multi")])
run_scenario("fetch_redirect_304", call="fetch", url="http://example.com/start",
             steps=[step(status=304, body=b"cached")])
run_scenario("fetch_redirect_no_location", call="fetch", url="http://example.com/start",
             steps=[step(status=302)])
run_scenario("fetch_redirect_empty_location", call="fetch", url="http://example.com/start",
             steps=[step(status=302, headers={"location": ""})])
run_scenario("fetch_redirect_too_many", call="fetch", url="http://example.com/start",
             max_redirects=2,
             steps=[step(status=302, headers={"location": "/r%d" % i}) for i in range(3)])
run_scenario("fetch_redirect_exactly_max", call="fetch", url="http://example.com/start",
             max_redirects=2,
             steps=[step(status=302, headers={"location": "/r1"}),
                    step(status=302, headers={"location": "/r2"}),
                    step(headers={"content-type": "text/plain"}, body=b"ok")])
run_scenario("fetch_redirect_to_private", call="fetch", url="http://example.com/start",
             steps=[step(status=302, headers={"location": "http://127.0.0.1/admin"})])
run_scenario("fetch_redirect_bad_scheme", call="fetch", url="http://example.com/start",
             steps=[step(status=302, headers={"location": "file:///etc/passwd"})])
run_scenario("fetch_redirect_protocol_relative", call="fetch",
             url="https://example.com:8443/start",
             steps=[step(status=302, headers={"location": "//other.example/x"}),
                    step(headers={"content-type": "text/plain"}, body=b"ok")])
run_scenario("fetch_resolver_private", call="fetch", url="http://example.com/x",
             answers=("10.0.0.5",), steps=[])
run_scenario("fetch_resolver_mixed", call="fetch", url="http://example.com/x",
             answers=(PUBLIC, "127.0.0.1"), steps=[])
run_scenario("fetch_resolver_empty", call="fetch", url="http://example.com/x",
             answers=(), steps=[])
run_scenario("fetch_transport_error", call="fetch", url="http://example.com/x",
             steps=[step(error="ConnectError")])
run_scenario("fetch_transport_timeout", call="fetch", url="http://example.com/x",
             steps=[step(error="ReadTimeout")])
run_scenario("fetch_bad_url", call="fetch", url="ftp://example.com/x", steps=[])
run_scenario("fetch_bad_url_port", call="fetch", url="http://example.com:99999/x", steps=[])

DDG_OK = (b"<html><body>"
          b'<a class="result__a" href="https://one.example/1">One</a>'
          b'<a class="result__snippet">First snippet</a>'
          b'<a class="result__a" href="https://two.example/2">Two</a>'
          b'<a class="result__snippet">Second snippet</a>'
          b"</body></html>")
run_scenario("search_ok", call="search", query="  a b  ",
             steps=[step(headers={"content-type": "text/html"}, body=DDG_OK)])
run_scenario("search_max_results", call="search", query="q", max_results=1,
             steps=[step(headers={"content-type": "text/html"}, body=DDG_OK)])
run_scenario("search_max_results_clamp_low", call="search", query="q", max_results=0,
             steps=[step(headers={"content-type": "text/html"}, body=DDG_OK)])
run_scenario("search_max_results_clamp_high", call="search", query="q", max_results=999,
             steps=[step(headers={"content-type": "text/html"}, body=DDG_OK)])
run_scenario("search_empty_query", call="search", query="   ", steps=[])
run_scenario("search_status_500", call="search", query="q",
             steps=[step(status=500, body=b"boom")])
run_scenario("search_status_200_no_results", call="search", query="q",
             steps=[step(headers={"content-type": "text/html"}, body=b"<html></html>")])
run_scenario("search_parse_truncated_body", call="search", query="q", max_bytes=64,
             steps=[step(headers={"content-type": "text/html"}, body=DDG_OK)])
run_scenario("search_redirect", call="search", query="q",
             steps=[step(status=302, headers={"location": "/html/again"}),
                    step(headers={"content-type": "text/html"}, body=DDG_OK)])