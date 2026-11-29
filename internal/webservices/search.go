package webservices

// DuckDuckGoHtmlProvider: the owner's keyless default search provider
// (services/web/service.py DuckDuckGoHtmlProvider) plus the urllib.parse helpers
// its parse step depends on (quote, urlsplit().query, parse_qs, unquote_plus).
//
// Mirrored decisions:
//   - search_url: "https://html.duckduckgo.com/html/?q=" + quote(query) with
//     quote's default safe="/": the always-safe set is ASCII letters, digits and
//     "_.-~"; everything else is UTF-8 percent-encoded with UPPERCASE hex
//     (space → %20, not +).
//   - parse: the two (?is) regexes, in the owner's exact attribute order —
//     class="result__a" must appear BEFORE href="…" on the same tag (a tag written
//     href-then-class does not match; pinned), and class="result__snippet" needs no
//     href. Snippets are paired with results by MATCH INDEX, not by document
//     adjacency. The href is html-unescaped, protocol-relative "//…" becomes
//     "https:…", a "/l/?uddg=" wrapper is unwrapped through parse_qs (first value
//     only, blank values dropped, "+" → space, "%XX" decoded as UTF-8
//     errors="replace"), and anything not starting with "http" is skipped.
//   - No ranking: results keep the provider's document order and stop once
//     len(results) >= max_results.
//
// Residual note: Go's regexp matches the same leftmost-first/lazy semantics as
// Python's re for these patterns (no backreferences or lookarounds are involved).
// A href containing bytes that are not valid UTF-8 cannot come from a Python str;
// they are carried through byte-for-byte here.

import (
	"regexp"
	"strings"
)

var (
	// (?is)<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>
	ddgResultRE = regexp.MustCompile(`(?is)<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>`)
	// (?is)<a[^>]+class="result__snippet"[^>]*>(.*?)</a>
	ddgSnippetRE = regexp.MustCompile(`(?is)<a[^>]+class="result__snippet"[^>]*>(.*?)</a>`)
)

// DuckDuckGo mirrors DuckDuckGoHtmlProvider.
type DuckDuckGo struct{}

// Name mirrors the provider's `name` attribute.
func (DuckDuckGo) Name() string { return "duckduckgo-html" }

// SearchURL mirrors search_url.
func (DuckDuckGo) SearchURL(query string) string {
	return "https://html.duckduckgo.com/html/?q=" + Quote(query)
}

// Parse mirrors parse.
func (DuckDuckGo) Parse(text string, maxResults int) []SearchHit {
	matches := ddgResultRE.FindAllStringSubmatch(text, -1)
	snippets := ddgSnippetRE.FindAllStringSubmatch(text, -1)
	results := make([]SearchHit, 0, len(matches))
	for index, m := range matches {
		url := Unescape(m[1])
		if strings.HasPrefix(url, "//") {
			url = "https:" + url
		}
		if strings.Contains(url, "uddg=") {
			if values := parseQS(pyURLSplit(url, "").query); len(values["uddg"]) > 0 {
				url = values["uddg"][0]
			}
		}
		if !strings.HasPrefix(url, "http") {
			continue
		}
		title := pyStrip(collapseSpace(Unescape(tagRE.ReplaceAllString(m[2], " "))))
		snippet := ""
		if index < len(snippets) {
			snippet = pyStrip(collapseSpace(Unescape(tagRE.ReplaceAllString(snippets[index][1], " "))))
		}
		results = append(results, SearchHit{Title: title, URL: url, Snippet: snippet})
		if len(results) >= maxResults {
			break
		}
	}
	return results
}

// quoteSafe mirrors urllib.parse._ALWAYS_SAFE plus the default safe="/".
const quoteSafe = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-~"

// Quote mirrors urllib.parse.quote(string) with the default safe="/".
func Quote(s string) string {
	if s == "" {
		return s
	}
	var sb strings.Builder
	sb.Grow(len(s))
	const upperHex = "0123456789ABCDEF"
	for _, b := range []byte(s) {
		if b < 0x80 && strings.IndexByte(quoteSafe+"/", b) >= 0 {
			sb.WriteByte(b)
			continue
		}
		sb.WriteByte('%')
		sb.WriteByte(upperHex[b>>4])
		sb.WriteByte(upperHex[b&0xf])
	}
	return sb.String()
}

// unquoteToBytes mirrors urllib.parse._unquote_impl's percent decoding: "%XX"
// with two hex digits becomes the byte, everything else (including a lone "%")
// survives verbatim.
func unquoteToBytes(s string) []byte {
	if s == "" {
		return []byte{}
	}
	if !strings.Contains(s, "%") {
		return []byte(s)
	}
	out := make([]byte, 0, len(s))
	for i := 0; i < len(s); i++ {
		if s[i] == '%' && i+2 < len(s) {
			hi, okHi := hexValue(s[i+1])
			lo, okLo := hexValue(s[i+2])
			if okHi && okLo {
				out = append(out, hi<<4|lo)
				i += 2
				continue
			}
		}
		out = append(out, s[i])
	}
	return out
}

func hexValue(c byte) (byte, bool) {
	switch {
	case c >= '0' && c <= '9':
		return c - '0', true
	case c >= 'a' && c <= 'f':
		return c - 'a' + 10, true
	case c >= 'A' && c <= 'F':
		return c - 'A' + 10, true
	}
	return 0, false
}

// unquote mirrors urllib.parse.unquote's default (utf-8, errors="replace").
func unquote(s string) string {
	if !strings.Contains(s, "%") {
		return s
	}
	return DecodeUTF8Replace(unquoteToBytes(s))
}

// unquotePlus mirrors urllib.parse.unquote_plus.
func unquotePlus(s string) string {
	return unquote(strings.ReplaceAll(s, "+", " "))
}

// parseQS mirrors urllib.parse.parse_qs with the owner's defaults
// (keep_blank_values=False, separator="&", encoding utf-8, errors replace).
func parseQS(qs string) map[string][]string {
	out := map[string][]string{}
	if qs == "" {
		return out
	}
	for _, field := range strings.Split(qs, "&") {
		if field == "" {
			continue
		}
		name, value, found := strings.Cut(field, "=")
		if !found || value == "" {
			continue
		}
		name = unquotePlus(name)
		out[name] = append(out[name], unquotePlus(value))
	}
	return out
}
