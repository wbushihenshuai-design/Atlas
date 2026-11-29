// Package webservices is the Go port of the pure web fetch/search logic in
// services/web/service.py (owner `web`, contracts/compatibility.md #12/#13).
//
// The split from the sibling ports is deliberate:
//   - internal/webguard owns guard.py: URL syntax acceptance, the IP denylist,
//     DNS all-answer validation and IP pinning semantics. This package CALLS
//     webguard.ValidateURLSyntax / webguard.ResolvePublicIP and never re-implements
//     them; webguard's *Error is reused as this package's Error (single source of
//     truth for the WebError envelope).
//   - this package owns service.py's HTTP-shaped decisions: the IP-pinned request
//     projection, the manual redirect loop (5 hops, re-validated every hop), the
//     byte cap, the HTTP status → retryable mapping, the max_chars/max_results
//     clamps, the fetch/search output dicts + rendered text, and HTML→text
//     extraction. httpx clients/timeouts/connection pooling and DNS itself stay
//     with the caller (no network in this package: Transport and Resolver are
//     injected, exactly like the owner's injectable httpx client/resolver).
//
// Mirrored Python behaviours (every pin in pins_test.go comes from running the
// REAL owner through testdata/probe_webservices.py on CPython 3.12.10 + httpx
// 0.28.1; two consecutive runs byte-match):
//
//   - _html_to_text: `charset=([\w-]+)` case-insensitive extraction (Python \w =
//     Unicode letters+numbers+underscore; re.I also folds U+017F LATIN SMALL
//     LETTER LONG S to "s", verified), raw.decode(charset, errors="replace") with
//     the LookupError → utf-8 fallback, <title> first match, (?is) script/style/
//     noscript removal with its exact backreference rules, text truncation by
//     CODE POINTS, html.unescape then Unicode-whitespace collapse + strip.
//   - html.unescape: the CPython _charref regex semantics (named references,
//     longest-prefix fallback, numeric remaps/drops, surrogate and >U+10FFFF →
//     U+FFFD) driven by tables generated from the same CPython (testdata/
//     gen_tables.py) instead of approximating HTML5 with a foreign entity table.
//   - DuckDuckGoHtmlProvider: search_url quote() semantics (safe="/", UTF-8
//     percent-encoding, uppercase hex), the two (?is) result/snippet regexes with
//     their attribute-order quirk (class="result__a" must precede href), protocol-
//     relative hrefs, /l/?uddg= unwrapping via parse_qs (keep_blank_values=False,
//     "+" → space, utf-8 errors="replace") and the "must start with http" filter.
//   - WebService._pinned_request: scheme://[ip]:port<path+query> with always-
//     explicit port, Host header (bracketed IPv6, ":port" only when non-default),
//     User-Agent "atlas-web/0.1" and the sni_hostname extension for https.
//   - WebService._safe_get: redirect codes {301,302,303,307,308}; missing/empty
//     Location → UPSTREAM_UNAVAILABLE "redirect without Location"; base =
//     origin+path and urljoin for the next hop; every hop re-validated through
//     webguard; max_redirects+1 attempts then "too many redirects"; transport
//     errors → retryable UPSTREAM_UNAVAILABLE "web request failed"; body capped at
//     max_bytes (stop reading once total >= cap, then slice).
//   - fetch_url: max_chars = max(1, min(int, 100000)); status >= 400 →
//     UPSTREAM_UNAVAILABLE "upstream returned HTTP N" with retryable only for
//     {408,429,500,502,503,504}; output dict keys/order and the
//     "HTTP {status}  {url}\ntitle: {title}\n\n{content}" text.
//   - web_search: query = (query or "").strip() with empty → VALIDATION_FAILED;
//     max_results = max(1, min(int, 20)); non-200 → retryable SEARCH_UNAVAILABLE
//     with the provider status; empty parse → retryable SEARCH_UNAVAILABLE; output
//     envelope {query, provider, results} and the "- title\n  url\n  snippet" text.
//
// Known divergences (documented, not silently "fixed"):
//   - Decoding is limited to the single-byte/UTF-8 codecs this package implements
//     (utf-8 family, ascii family, iso-8859-1 family, windows-1252/cp1252,
//     iso-8859-15). A content-type charset that CPython KNOWS but this package
//     does not implement (gbk, shift_jis, utf-16, …) takes the utf-8 fallback
//     path here, while Python decodes it; the probe emits one such case in
//     htmlToTextUnsupported (skipped, not pinned). Names CPython does NOT know
//     (LookupError) fall back to utf-8 in both.
//   - URL strings that Go's net/url rejects but Python's urlsplit accepts (e.g. a
//     raw "%zz" escape in the path) are rejected by webguard.ValidateURLSyntax
//     with "invalid URL"; that acceptance boundary belongs to webguard and is
//     unchanged here. Likewise the explicit port "0": guard.py's
//     `parts.port or default` treats 0 as falsy and ACCEPTS it as the scheme
//     default (80/443), while webguard rejects it with "invalid port". Both are
//     inherited webguard boundaries, reported rather than silently re-decided in
//     this package.
//   - Response headers are modelled as a single value per (case-insensitive) name;
//     httpx Headers can carry duplicates and .get returns the first.
//   - MaxBytes <= 0 is treated as 0 (Python slices with a negative bound would
//     drop bytes from the end; the value is not reachable through the owner's
//     constructor default). max_chars < 0 is mirrored exactly (Python
//     body[:negative] semantics).
//   - httpx client construction, timeouts (25s/5s connect), trust_env,
//     connection reuse and close() ownership stay with the caller; this port is
//     pure and performs no I/O.
//   - Python's `int(max_chars)`/`int(max_results)` accept floats and numeric
//     strings; Go's typed int64 parameters put that conversion at the caller.
//   - `parsed.host` uses str.lower() in Python; Go uses strings.ToLower, which
//     differs only for the Greek final-sigma context (a hostname ending in a
//     capital sigma), unreachable in practice.
package webservices

import (
	"fmt"
	"net/url"
	"strconv"
	"strings"

	"atlas/internal/webguard"
)

// Error is internal/webguard's structured WebError (single source of truth:
// guard.py defines WebError, webguard already ports it).
type Error = webguard.Error

// Owner defaults (service.py).
const (
	// DefaultMaxBytes is _DEFAULT_MAX_BYTES: 2 MiB of raw response bytes.
	DefaultMaxBytes = 2 * 1024 * 1024
	// DefaultMaxRedirects is the WebService(max_redirects=5) default.
	DefaultMaxRedirects = 5
	// MaxCharsLimit / MinMaxChars mirror `max(1, min(int(max_chars), 100000))`.
	MaxCharsLimit = 100000
	// MaxResultsLimit / MinMaxResults mirror `max(1, min(int(max_results), 20))`.
	MaxResultsLimit = 20
	// UserAgent is the pinned request's User-Agent header value.
	UserAgent = "atlas-web/0.1"
)

func newErr(code, message string, retryable bool) *Error {
	return &Error{Code: code, Message: message, Retryable: retryable}
}

// ParsedURL projects guard.py ParsedUrl: scheme/host/port already validated and
// defaulted, Path as sent on the request line (path + query; the fragment is
// dropped, exactly like the owner).
type ParsedURL struct {
	Scheme string
	Host   string
	Port   int
	Path   string
}

// Origin mirrors ParsedUrl.origin: default port elided, IPv6 bracketed.
func (p ParsedURL) Origin() string {
	host := p.Host
	if strings.Contains(host, ":") {
		host = "[" + host + "]"
	}
	if p.Port != p.defaultPort() {
		host += ":" + strconv.Itoa(p.Port)
	}
	return p.Scheme + "://" + host
}

// URL mirrors `current.origin + current.path`.
func (p ParsedURL) URL() string { return p.Origin() + p.Path }

func (p ParsedURL) defaultPort() int {
	if p.Scheme == "https" {
		return 443
	}
	return 80
}

// ParseURL mirrors guard.validate_url_syntax's PROJECTION only: the acceptance
// decision is webguard.ValidateURLSyntax's (scheme/userinfo/host/port/control
// characters), then the parsed components take Python's urlsplit shape —
// lowercased scheme and hostname, default-filled port, raw path+query.
func ParseURL(raw string) (ParsedURL, error) {
	u, err := webguard.ValidateURLSyntax(raw)
	if err != nil {
		return ParsedURL{}, err
	}
	p := ParsedURL{
		Scheme: strings.ToLower(u.Scheme),
		Host:   strings.ToLower(u.Hostname()),
		Port:   portOf(u),
		Path:   rawPath(u),
	}
	if p.Path == "" {
		p.Path = "/"
	}
	if u.RawQuery != "" {
		p.Path += "?" + u.RawQuery
	}
	return p, nil
}

func portOf(u *url.URL) int {
	if port := u.Port(); port != "" {
		if n, err := strconv.Atoi(port); err == nil {
			return n
		}
	}
	if strings.EqualFold(u.Scheme, "https") {
		return 443
	}
	return 80
}

// rawPath returns the path exactly as it appeared in the URL string: Go keeps the
// original spelling in RawPath precisely when re-escaping would differ, and
// urlsplit does not unescape at all.
func rawPath(u *url.URL) string {
	if u.RawPath != "" {
		return u.RawPath
	}
	return u.EscapedPath()
}

// Request is the IP-pinned GET the caller must perform (an httpx.Request in the
// owner). Headers carries the exact Host/User-Agent pair; SNIHostname is the
// https TLS server name (httpx extensions={"sni_hostname": ...}) and empty for
// http.
type Request struct {
	URL         string
	Headers     map[string]string
	SNIHostname string
}

// PinnedRequest mirrors _pinned_request: the URL uses the validated IP (always
// with an explicit port), the Host header keeps the original host and the SNI
// name stays the original hostname.
func PinnedRequest(parsed ParsedURL, ip string) Request {
	literal := ip
	if strings.Contains(ip, ":") {
		literal = "[" + ip + "]"
	}
	req := Request{
		URL: fmt.Sprintf("%s://%s:%d%s", parsed.Scheme, literal, parsed.Port, parsed.Path),
		Headers: map[string]string{
			"Host":       hostHeader(parsed),
			"User-Agent": UserAgent,
		},
	}
	if parsed.Scheme == "https" {
		req.SNIHostname = parsed.Host
	}
	return req
}

func hostHeader(parsed ParsedURL) string {
	host := parsed.Host
	if strings.Contains(host, ":") {
		host = "[" + host + "]"
	}
	if parsed.Port != parsed.defaultPort() {
		host += ":" + strconv.Itoa(parsed.Port)
	}
	return host
}

// Response is the transport answer. Chunks is the analogue of
// httpx.Response.iter_bytes() granularity; the redirect/cap loop stops consuming
// it exactly where the owner stops iterating.
type Response struct {
	StatusCode int
	Header     map[string]string
	Chunks     [][]byte
	// Close mirrors `finally: response.close()`; nil is a no-op.
	Close func()
}

// Transport performs the pinned request. The owner's httpx.Client.send is the
// production implementation; tests inject scripted responses (no network).
type Transport interface {
	Send(Request) (Response, error)
}

// GetResult is the _safe_get return tuple.
type GetResult struct {
	Body        []byte
	Status      int
	ContentType string
	FinalURL    string
}

// Fetcher mirrors WebService's fetch/search state (no client, no clock). Build it
// with NewFetcher to get the owner's defaults: a zero-value Fetcher has
// MaxBytes 0 (empty bodies) and MaxRedirects 0 (one hop), which the owner cannot
// express because its constructor always fills them in.
type Fetcher struct {
	Transport    Transport
	Resolver     webguard.Resolver
	MaxBytes     int64
	MaxRedirects int
	Search       SearchProvider
}

// NewFetcher returns a Fetcher with the owner's defaults (2 MiB cap, 5 redirects,
// DuckDuckGo HTML provider) and a nil Resolver (webguard's system resolver).
func NewFetcher(t Transport) *Fetcher {
	return &Fetcher{
		Transport:    t,
		MaxBytes:     DefaultMaxBytes,
		MaxRedirects: DefaultMaxRedirects,
		Search:       DuckDuckGo{},
	}
}

var redirectCodes = map[int]bool{301: true, 302: true, 303: true, 307: true, 308: true}

// SafeGet mirrors _safe_get: validate, resolve+pin, send, follow redirects with
// re-validation, cap the body, and return (body, status, content-type, final URL).
func (f *Fetcher) SafeGet(rawURL string) (GetResult, error) {
	current, err := ParseURL(rawURL)
	if err != nil {
		return GetResult{}, err
	}
	for i := 0; i <= f.MaxRedirects; i++ {
		body, status, contentType, location, err := f.hop(current)
		if err != nil {
			return GetResult{}, err
		}
		if !redirectCodes[status] {
			return GetResult{
				Body: body, Status: status, ContentType: contentType,
				FinalURL: current.URL(),
			}, nil
		}
		if location == "" {
			return GetResult{}, newErr("UPSTREAM_UNAVAILABLE", "redirect without Location", false)
		}
		next, err := ParseURL(JoinURL(current.URL(), location))
		if err != nil {
			return GetResult{}, err
		}
		current = next
	}
	return GetResult{}, newErr("UPSTREAM_UNAVAILABLE", "too many redirects", false)
}

// hop performs one request: resolve → pin → send → read (or report the redirect
// target). The response is always closed before returning.
func (f *Fetcher) hop(current ParsedURL) (body []byte, status int, contentType, location string, err error) {
	if f.Transport == nil {
		return nil, 0, "", "", newErr("UPSTREAM_UNAVAILABLE", "web request failed", true)
	}
	ip, err := webguard.ResolvePublicIP(current.Host, f.Resolver)
	if err != nil {
		return nil, 0, "", "", err
	}
	resp, err := f.Transport.Send(PinnedRequest(current, ip))
	if err != nil {
		return nil, 0, "", "", newErr("UPSTREAM_UNAVAILABLE", "web request failed", true)
	}
	if resp.Close != nil {
		defer resp.Close()
	}
	if redirectCodes[resp.StatusCode] {
		return nil, resp.StatusCode, "", headerGet(resp.Header, "location"), nil
	}
	var buf []byte
	total := 0
	for _, chunk := range resp.Chunks {
		buf = append(buf, chunk...)
		total += len(chunk)
		if int64(total) >= f.MaxBytes {
			break
		}
	}
	if f.MaxBytes <= 0 {
		// Python slices with the cap; a negative bound would drop bytes from the
		// END there. Treated as an empty body here (documented divergence; the
		// owner's constructor default is 2 MiB).
		buf = nil
	} else if int64(len(buf)) > f.MaxBytes {
		buf = buf[:f.MaxBytes]
	}
	return buf, resp.StatusCode, headerGet(resp.Header, "content-type"), "", nil
}

// headerGet mirrors httpx Headers.get (case-insensitive, first value).
func headerGet(h map[string]string, key string) string {
	if h == nil {
		return ""
	}
	if v, ok := h[key]; ok {
		return v
	}
	for k, v := range h {
		if strings.EqualFold(k, key) {
			return v
		}
	}
	return ""
}

var retryableStatus = map[int]bool{408: true, 429: true, 500: true, 502: true, 503: true, 504: true}

// FetchOutput is the owner's fetch_url output dict.
type FetchOutput struct {
	URL       string
	Status    int
	Title     string
	Content   string
	Truncated bool
	Bytes     int64
}

// ToDict mirrors the output dict key order/values.
func (o FetchOutput) ToDict() map[string]any {
	return map[string]any{
		"url": o.URL, "status": o.Status, "title": o.Title,
		"content": o.Content, "truncated": o.Truncated, "bytes": o.Bytes,
	}
}

// Fetch is fetch_url's {"output", "text"} pair.
type Fetch struct {
	Output FetchOutput
	Text   string
}

// FetchURL mirrors fetch_url.
func (f *Fetcher) FetchURL(rawURL string, maxChars int64) (Fetch, error) {
	maxChars = clampMaxChars(maxChars)
	got, err := f.SafeGet(rawURL)
	if err != nil {
		return Fetch{}, err
	}
	if got.Status >= 400 {
		return Fetch{}, newErr("UPSTREAM_UNAVAILABLE",
			fmt.Sprintf("upstream returned HTTP %d", got.Status), retryableStatus[got.Status])
	}
	title, content, truncated := HTMLToText(got.Body, got.ContentType, int(maxChars))
	out := FetchOutput{
		URL: got.FinalURL, Status: got.Status, Title: title,
		Content: content, Truncated: truncated, Bytes: int64(len(got.Body)),
	}
	return Fetch{
		Output: out,
		Text:   fmt.Sprintf("HTTP %d  %s\ntitle: %s\n\n%s", got.Status, got.FinalURL, title, content),
	}, nil
}

// SearchHit is one parsed search result.
type SearchHit struct {
	Title   string
	URL     string
	Snippet string
}

// SearchOutput is web_search's output dict.
type SearchOutput struct {
	Query    string
	Provider string
	Results  []SearchHit
}

// ToDict mirrors the output dict (results in provider order).
func (o SearchOutput) ToDict() map[string]any {
	items := make([]any, 0, len(o.Results))
	for _, r := range o.Results {
		items = append(items, map[string]any{
			"title": r.Title, "url": r.URL, "snippet": r.Snippet,
		})
	}
	return map[string]any{"query": o.Query, "provider": o.Provider, "results": items}
}

// Search is web_search's {"output", "text"} pair.
type Search struct {
	Output SearchOutput
	Text   string
}

// SearchProvider mirrors the owner's pluggable provider protocol. There is no
// ranking step in the owner: results keep the provider's document order and are
// merely truncated to max_results.
type SearchProvider interface {
	Name() string
	SearchURL(query string) string
	Parse(text string, maxResults int) []SearchHit
}

// WebSearch mirrors web_search.
func (f *Fetcher) WebSearch(query string, maxResults int64) (Search, error) {
	query = pyStrip(query)
	if query == "" {
		return Search{}, newErr("VALIDATION_FAILED", "query must be non-empty", false)
	}
	maxResults = clampMaxResults(maxResults)
	provider := f.Search
	if provider == nil {
		provider = DuckDuckGo{}
	}
	got, err := f.SafeGet(provider.SearchURL(query))
	if err != nil {
		return Search{}, err
	}
	if got.Status != 200 {
		return Search{}, newErr("SEARCH_UNAVAILABLE",
			fmt.Sprintf("search provider returned HTTP %d; retry later or use fetch_url on a known site", got.Status),
			true)
	}
	text := DecodeUTF8Replace(got.Body)
	hits := provider.Parse(text, int(maxResults))
	if len(hits) == 0 {
		return Search{}, newErr("SEARCH_UNAVAILABLE",
			"no results parsed (provider may be rate-limiting or changed layout); "+
				"retry later or use fetch_url on a known site", true)
	}
	lines := make([]string, 0, len(hits))
	for _, r := range hits {
		lines = append(lines, fmt.Sprintf("- %s\n  %s\n  %s", r.Title, r.URL, r.Snippet))
	}
	return Search{
		Output: SearchOutput{Query: query, Provider: provider.Name(), Results: hits},
		Text:   strings.Join(lines, "\n"),
	}, nil
}

func clampMaxChars(v int64) int64 {
	if v < 1 {
		return 1
	}
	if v > MaxCharsLimit {
		return MaxCharsLimit
	}
	return v
}

func clampMaxResults(v int64) int64 {
	if v < 1 {
		return 1
	}
	if v > MaxResultsLimit {
		return MaxResultsLimit
	}
	return v
}
