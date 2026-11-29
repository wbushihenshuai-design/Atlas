package webservices

// Cross-language alignment tests for the web owner port. Every pin struct below is
// filled by pins_test.go, which testdata/gen_test_pins.py generates from
// testdata/probe_webservices.out.jsonl — the captured output of the REAL
// services/web owner (service.py + guard.py) on CPython 3.12.10 + httpx 0.28.1,
// driven through httpx.MockTransport with injected DNS answers.
//
// The probe's `env` case is not pinned (environment banner: interpreter/httpx
// versions). Two decode cases and one _html_to_text case use CPython codecs this
// port does not implement (gbk, shift_jis); they are recorded in pins_test.go as
// comments (decodeUnsupported / htmlToTextUnsupported) and deliberately excluded
// from the pins — that coverage gap is documented in the package comment.

import (
	"encoding/hex"
	"errors"
	"net/url"
	"reflect"
	"strings"
	"testing"
)

type unescapePin struct{ in, out string }

type charsetPin struct{ contentType, want string }

type decodePin struct {
	name     string
	hex      string
	resolved bool
	text     string
}

type quotePin struct{ in, want string }

type htmlPin struct {
	name        string
	hex         string
	contentType string
	maxChars    int
	title       string
	content     string
	truncated   bool
}

type parsePin struct {
	page       string
	maxResults int
	results    []SearchHit
}

type qsPin struct {
	url    string
	values []string
}

type joinPin struct{ base, ref, want string }

type urlPin struct {
	in        string
	ok        bool
	scheme    string
	host      string
	port      int
	path      string
	origin    string
	code      string
	message   string
	retryable bool
}

type fetchStep struct {
	Status  int
	Headers map[string]string
	BodyHex string
	ErrName string
}

type requestPin struct {
	Scheme     string
	Host       string
	Port       int
	RawPath    string
	HostHeader string
	SNI        string
}

type scenarioPin struct {
	name           string
	call           string
	url            string
	query          string
	maxBytes       int64
	maxRedirects   int
	maxChars       int64
	maxResults     int64
	answers        []string
	steps          []fetchStep
	requests       []requestPin
	ok             bool
	fetch          FetchOutput
	fetchText      string
	searchQuery    string
	searchProvider string
	hits           []SearchHit
	searchText     string
	code           string
	message        string
	retryable      bool
}

func mustHex(t *testing.T, s string) []byte {
	t.Helper()
	b, err := hex.DecodeString(s)
	if err != nil {
		t.Fatalf("bad pin hex %q: %v", s, err)
	}
	return b
}

func checkWebError(t *testing.T, name string, err error, code, message string, retryable bool) {
	t.Helper()
	var we *Error
	if !errors.As(err, &we) {
		t.Fatalf("%s: expected *webguard.Error, got %T: %v", name, err, err)
	}
	if we.Code != code || we.Message != message || we.Retryable != retryable {
		t.Errorf("%s error = {code:%s message:%q retryable:%v}; Python-verified {code:%s message:%q retryable:%v}",
			name, we.Code, we.Message, we.Retryable, code, message, retryable)
	}
}

func TestUnescapeCrossLanguage(t *testing.T) {
	for _, pin := range unescapePins {
		if got := Unescape(pin.in); got != pin.out {
			t.Errorf("Unescape(%q) = %q; Python-verified %q", pin.in, got, pin.out)
		}
	}
}

func TestCharsetCrossLanguage(t *testing.T) {
	for _, pin := range charsetPins {
		if got := charsetOf(pin.contentType); got != pin.want {
			t.Errorf("charsetOf(%q) = %q; Python-verified %q", pin.contentType, got, pin.want)
		}
	}
}

func TestDecodeCrossLanguage(t *testing.T) {
	for _, pin := range decodePins {
		text, resolved := decodeCharset(mustHex(t, pin.hex), pin.name)
		if text != pin.text || resolved != pin.resolved {
			t.Errorf("decodeCharset(%q, %q) = %q,%v; Python-verified %q,%v",
				pin.name, pin.hex, text, resolved, pin.text, pin.resolved)
		}
	}
}

func TestQuoteCrossLanguage(t *testing.T) {
	for _, pin := range quotePins {
		if got := Quote(pin.in); got != pin.want {
			t.Errorf("Quote(%q) = %q; Python-verified %q", pin.in, got, pin.want)
		}
	}
}

func TestProviderCrossLanguage(t *testing.T) {
	p := DuckDuckGo{}
	if got := p.Name(); got != providerName {
		t.Errorf("Name() = %q; Python-verified %q", got, providerName)
	}
	if got := p.SearchURL(providerURLQuery); got != providerURL {
		t.Errorf("SearchURL(%q) = %q; Python-verified %q", providerURLQuery, got, providerURL)
	}
}

func TestHTMLToTextCrossLanguage(t *testing.T) {
	for _, pin := range htmlPins {
		title, content, truncated := HTMLToText(mustHex(t, pin.hex), pin.contentType, pin.maxChars)
		if title != pin.title || content != pin.content || truncated != pin.truncated {
			t.Errorf("HTMLToText(%s) = {%q %q %v}; Python-verified {%q %q %v}",
				pin.name, title, content, truncated, pin.title, pin.content, pin.truncated)
		}
	}
}

func TestParseCrossLanguage(t *testing.T) {
	p := DuckDuckGo{}
	for _, pin := range parsePins {
		page, ok := ddgPages[pin.page]
		if !ok {
			t.Fatalf("missing page fixture %q", pin.page)
		}
		got := p.Parse(page, pin.maxResults)
		if len(got) == 0 && len(pin.results) == 0 {
			continue
		}
		if !reflect.DeepEqual(got, pin.results) {
			t.Errorf("Parse(%s, %d) = %+v; Python-verified %+v", pin.page, pin.maxResults, got, pin.results)
		}
	}
}

func TestParseQSCrossLanguage(t *testing.T) {
	for _, pin := range qsPins {
		got := parseQS(pyURLSplit(pin.url, "").query)["uddg"]
		if pin.values == nil {
			if len(got) != 0 {
				t.Errorf("parse_qs(%q)[uddg] = %v; Python-verified absent", pin.url, got)
			}
			continue
		}
		if !reflect.DeepEqual(got, pin.values) {
			t.Errorf("parse_qs(%q)[uddg] = %v; Python-verified %v", pin.url, got, pin.values)
		}
	}
}

func TestJoinURLCrossLanguage(t *testing.T) {
	for _, pin := range joinPins {
		if got := JoinURL(pin.base, pin.ref); got != pin.want {
			t.Errorf("JoinURL(%q, %q) = %q; Python-verified %q", pin.base, pin.ref, got, pin.want)
		}
	}
}

func TestParseURLCrossLanguage(t *testing.T) {
	for _, pin := range urlPins {
		got, err := ParseURL(pin.in)
		if !pin.ok {
			checkWebError(t, "ParseURL("+pin.in+")", err, pin.code, pin.message, pin.retryable)
			continue
		}
		if err != nil {
			t.Errorf("ParseURL(%q) err = %v; Python-verified ok", pin.in, err)
			continue
		}
		want := ParsedURL{Scheme: pin.scheme, Host: pin.host, Port: pin.port, Path: pin.path}
		if got != want || got.Origin() != pin.origin {
			t.Errorf("ParseURL(%q) = %+v origin %q; Python-verified %+v origin %q",
				pin.in, got, got.Origin(), want, pin.origin)
		}
	}
}

// scriptedTransport replays the probe's MockTransport steps and records the
// requests the port issued, so the pin can assert the IP-pinned projection.
type scriptedTransport struct {
	t     *testing.T
	steps []fetchStep
	log   []Request
}

func (s *scriptedTransport) Send(req Request) (Response, error) {
	s.log = append(s.log, req)
	if len(s.log) > len(s.steps) {
		s.t.Errorf("unexpected extra request #%d: %+v", len(s.log), req)
		return Response{}, errors.New("unexpected request")
	}
	step := s.steps[len(s.log)-1]
	if step.ErrName != "" {
		return Response{}, errors.New("httpx." + step.ErrName)
	}
	body, err := hex.DecodeString(step.BodyHex)
	if err != nil {
		s.t.Fatalf("bad step body hex %q: %v", step.BodyHex, err)
	}
	var chunks [][]byte
	if len(body) > 0 {
		chunks = [][]byte{body}
	}
	return Response{StatusCode: step.Status, Header: step.Headers, Chunks: chunks}, nil
}

func compareRequests(t *testing.T, pin scenarioPin, log []Request) {
	t.Helper()
	if len(log) != len(pin.requests) {
		t.Errorf("%s: %d requests; Python-verified %d", pin.name, len(log), len(pin.requests))
		return
	}
	for i, want := range pin.requests {
		req := log[i]
		u, err := url.Parse(req.URL)
		if err != nil {
			t.Errorf("%s request %d: bad pinned URL %q: %v", pin.name, i, req.URL, err)
			continue
		}
		rawPath := rawPath(u)
		if u.RawQuery != "" {
			rawPath += "?" + u.RawQuery
		}
		got := requestPin{
			Scheme: u.Scheme, Host: u.Hostname(), Port: portOf(u), RawPath: rawPath,
			HostHeader: req.Headers["Host"], SNI: req.SNIHostname,
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("%s request %d = %+v; Python-verified %+v", pin.name, i, got, want)
		}
		if ua := req.Headers["User-Agent"]; ua != UserAgent {
			t.Errorf("%s request %d User-Agent = %q; Python-verified %q", pin.name, i, ua, UserAgent)
		}
	}
}

func TestScenarioCrossLanguage(t *testing.T) {
	for _, pin := range scenarioPins {
		t.Run(pin.name, func(t *testing.T) {
			transport := &scriptedTransport{t: t, steps: pin.steps}
			answers := pin.answers
			f := NewFetcher(transport)
			f.Resolver = func(string) ([]string, error) { return answers, nil }
			f.MaxBytes = pin.maxBytes
			f.MaxRedirects = pin.maxRedirects

			if pin.call == "fetch" {
				got, err := f.FetchURL(pin.url, pin.maxChars)
				compareRequests(t, pin, transport.log)
				if !pin.ok {
					checkWebError(t, pin.name, err, pin.code, pin.message, pin.retryable)
					return
				}
				if err != nil {
					t.Fatalf("%s: unexpected error %v", pin.name, err)
				}
				if got.Output != pin.fetch || got.Text != pin.fetchText {
					t.Errorf("%s = %+v / %q; Python-verified %+v / %q",
						pin.name, got.Output, got.Text, pin.fetch, pin.fetchText)
				}
				return
			}

			got, err := f.WebSearch(pin.query, pin.maxResults)
			compareRequests(t, pin, transport.log)
			if !pin.ok {
				checkWebError(t, pin.name, err, pin.code, pin.message, pin.retryable)
				return
			}
			if err != nil {
				t.Fatalf("%s: unexpected error %v", pin.name, err)
			}
			if got.Output.Query != pin.searchQuery || got.Output.Provider != pin.searchProvider ||
				!reflect.DeepEqual(got.Output.Results, pin.hits) || got.Text != pin.searchText {
				t.Errorf("%s = {query:%q provider:%q results:%+v} / %q; Python-verified "+
					"{query:%q provider:%q results:%+v} / %q",
					pin.name, got.Output.Query, got.Output.Provider, got.Output.Results, got.Text,
					pin.searchQuery, pin.searchProvider, pin.hits, pin.searchText)
			}
		})
	}
}

// TestOutputDictShape pins the output-dict keys (the owner's JSON shape consumed by
// the tools adapter); values are covered by the scenario pins above.
func TestOutputDictShape(t *testing.T) {
	fetch := FetchOutput{URL: "http://x/", Status: 200, Title: "t", Content: "c", Bytes: 1}
	if got, want := keySet(fetch.ToDict()), []string{"bytes", "content", "status", "title", "truncated", "url"}; !reflect.DeepEqual(got, want) {
		t.Errorf("fetch output keys = %v; Python-verified %v", got, want)
	}
	search := SearchOutput{Query: "q", Provider: "p", Results: []SearchHit{{Title: "t", URL: "u", Snippet: "s"}}}
	if got, want := keySet(search.ToDict()), []string{"provider", "query", "results"}; !reflect.DeepEqual(got, want) {
		t.Errorf("search output keys = %v; Python-verified %v", got, want)
	}
	items, ok := search.ToDict()["results"].([]any)
	if !ok || len(items) != 1 {
		t.Fatalf("results projection = %T", search.ToDict()["results"])
	}
	if got, want := keySet(items[0].(map[string]any)), []string{"snippet", "title", "url"}; !reflect.DeepEqual(got, want) {
		t.Errorf("search hit keys = %v; Python-verified %v", got, want)
	}
}

func keySet(m map[string]any) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sortStrings(keys)
	return keys
}

func sortStrings(xs []string) {
	for i := 1; i < len(xs); i++ {
		for j := i; j > 0 && strings.Compare(xs[j], xs[j-1]) < 0; j-- {
			xs[j], xs[j-1] = xs[j-1], xs[j]
		}
	}
}
