package webservices

import "strings"

// urljoin: a faithful port of CPython 3.12 urllib.parse.urljoin for the owner's
// redirect base (`current.origin + current.path`) and Location header values.
//
// The owner calls urljoin(base, location) and then re-validates the result, so the
// RESULT STRING matters (it becomes the next hop's final URL and Host header).
// Go's (*url.URL).ResolveReference was measured against the real owner over a
// 6x36 corpus and differs in four reachable ways — it re-escapes raw spaces and
// backslashes, preserves "//" inside a merged relative path where Python removes
// empty segments, normalizes the scheme case of an absolute reference, and keeps
// the base fragment for a "//" reference — so the Python algorithm is ported
// instead of delegated.
//
// Mirrored details: leading WHATWG C0-control-or-space strip, \t\r\n removal, the
// scheme grammar (first char ASCII alpha, lowercased on match) with the default
// scheme inherited from the base, netloc splitting at the earliest of /?#, the
// 3.12 rfc3986 merge (empty segments filtered between the joined head and tail,
// "." skipped, ".." popping, trailing "."/".." adds the directory slash, empty
// result becomes "/"), and ;params handling for http/https (both are in
// uses_params) in urlunparse/urlunsplit.
//
// Residual notes: only scheme-in-uses_relative/uses_netloc/uses_params semantics
// for http/https are modelled; any other reference scheme makes urljoin return
// the reference unchanged (the owner's `scheme != bscheme` branch), which is the
// only other reachable path. urljoin("", x) == x and urljoin(base, "") == base are
// mirrored (including the base fragment).

type splitParts struct {
	scheme   string
	netloc   string
	path     string
	query    string
	fragment string
}

type parseParts struct {
	scheme   string
	netloc   string
	path     string
	params   string
	query    string
	fragment string
}

// pyURLLStrip mirrors the WHATWG C0-control-or-space lstrip urlsplit applies.
func pyURLLStrip(s string) string {
	i := 0
	for i < len(s) && s[i] <= 0x20 {
		i++
	}
	return s[i:]
}

// pyRemoveUnsafe mirrors CPython's _UNSAFE_URL_BYTES_TO_REMOVE = \t \r \n.
func pyRemoveUnsafe(s string) string {
	return strings.Map(func(r rune) rune {
		if r == '\t' || r == '\r' || r == '\n' {
			return -1
		}
		return r
	}, s)
}

func isSchemeChar(c rune) bool {
	return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
		c == '+' || c == '-' || c == '.'
}

// pyURLSplit mirrors urlsplit(url, scheme=defaultScheme, allow_fragments=True).
func pyURLSplit(raw, defaultScheme string) splitParts {
	u := pyRemoveUnsafe(pyURLLStrip(raw))
	defaultScheme = pyRemoveUnsafe(pyURLLStrip(defaultScheme))
	parts := splitParts{scheme: defaultScheme}
	if i := strings.IndexByte(u, ':'); i > 0 && u[0] < 0x80 && isASCIIAlpha(u[0]) {
		ok := true
		for _, c := range u[:i] {
			if !isSchemeChar(c) {
				ok = false
				break
			}
		}
		if ok {
			parts.scheme = strings.ToLower(u[:i])
			u = u[i+1:]
		}
	}
	if strings.HasPrefix(u, "//") {
		parts.netloc, u = splitNetloc(u, 2)
	}
	if i := strings.IndexByte(u, '#'); i >= 0 {
		parts.fragment = u[i+1:]
		u = u[:i]
	}
	if i := strings.IndexByte(u, '?'); i >= 0 {
		parts.query = u[i+1:]
		u = u[:i]
	}
	parts.path = u
	return parts
}

func isASCIIAlpha(c byte) bool {
	return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')
}

// splitNetloc mirrors _splitnetloc: the netloc ends at the earliest of /?#.
func splitNetloc(u string, start int) (netloc, rest string) {
	delim := len(u)
	for _, c := range []byte{'/', '?', '#'} {
		if i := strings.IndexByte(u[start:], c); i >= 0 && start+i < delim {
			delim = start + i
		}
	}
	return u[start:delim], u[delim:]
}

// pyURLParse mirrors urlparse (urlsplit + the ;params split for http/https).
func pyURLParse(raw, defaultScheme string) parseParts {
	s := pyURLSplit(raw, defaultScheme)
	p := parseParts{
		scheme: s.scheme, netloc: s.netloc, path: s.path,
		query: s.query, fragment: s.fragment,
	}
	if (s.scheme == "http" || s.scheme == "https") && strings.Contains(s.path, ";") {
		p.path, p.params = splitParams(s.path)
	}
	return p
}

// splitParams mirrors _splitparams.
func splitParams(path string) (string, string) {
	var i int
	if strings.Contains(path, "/") {
		i = strings.IndexByte(path[strings.LastIndexByte(path, '/'):], ';')
		if i < 0 {
			return path, ""
		}
		i += strings.LastIndexByte(path, '/')
	} else {
		i = strings.IndexByte(path, ';')
	}
	return path[:i], path[i+1:]
}

// pyURLUnparse mirrors urlunparse(urlunsplit(...)) for http/https.
func pyURLUnparse(p parseParts) string {
	path := p.path
	if p.params != "" {
		path = path + ";" + p.params
	}
	return pyURLUnsplit(p.scheme, p.netloc, path, p.query, p.fragment)
}

// pyURLUnsplit mirrors urlunsplit.
func pyURLUnsplit(scheme, netloc, path, query, fragment string) string {
	switch {
	case netloc != "":
		if path != "" && path[0] != '/' {
			path = "/" + path
		}
		path = "//" + netloc + path
	case strings.HasPrefix(path, "//"):
		path = "//" + path
	case scheme != "" && usesNetloc(scheme) && (path == "" || path[0] == '/'):
		path = "//" + path
	}
	out := path
	if scheme != "" {
		out = scheme + ":" + out
	}
	if query != "" {
		out += "?" + query
	}
	if fragment != "" {
		out += "#" + fragment
	}
	return out
}

func usesNetloc(scheme string) bool { return scheme == "http" || scheme == "https" }

// JoinURL mirrors urllib.parse.urljoin(base, url).
func JoinURL(base, rawurl string) string {
	if base == "" {
		return rawurl
	}
	if rawurl == "" {
		return base
	}
	b := pyURLParse(base, "")
	u := pyURLParse(rawurl, b.scheme)
	if u.scheme != b.scheme || !usesNetloc(u.scheme) {
		return rawurl
	}
	if u.netloc != "" {
		return pyURLUnparse(u)
	}
	netloc := b.netloc
	if u.path == "" && u.params == "" {
		path, params := b.path, b.params
		query := u.query
		if query == "" {
			query = b.query
		}
		return pyURLUnparse(parseParts{scheme: u.scheme, netloc: netloc, path: path,
			params: params, query: query, fragment: u.fragment})
	}
	baseParts := strings.Split(b.path, "/")
	if baseParts[len(baseParts)-1] != "" {
		baseParts = baseParts[:len(baseParts)-1]
	}
	var segments []string
	if strings.HasPrefix(u.path, "/") {
		segments = strings.Split(u.path, "/")
	} else {
		segments = append(append([]string{}, baseParts...), strings.Split(u.path, "/")...)
		if len(segments) > 2 {
			mid := make([]string, 0, len(segments)-2)
			for _, seg := range segments[1 : len(segments)-1] {
				if seg != "" {
					mid = append(mid, seg)
				}
			}
			merged := append([]string{segments[0]}, mid...)
			segments = append(merged, segments[len(segments)-1])
		}
	}
	resolved := make([]string, 0, len(segments))
	for _, seg := range segments {
		switch seg {
		case "..":
			if len(resolved) > 0 {
				resolved = resolved[:len(resolved)-1]
			}
		case ".":
			// skipped
		default:
			resolved = append(resolved, seg)
		}
	}
	if last := segments[len(segments)-1]; last == "." || last == ".." {
		resolved = append(resolved, "")
	}
	path := strings.Join(resolved, "/")
	if path == "" {
		path = "/"
	}
	return pyURLUnparse(parseParts{scheme: u.scheme, netloc: netloc, path: path,
		params: u.params, query: u.query, fragment: u.fragment})
}
