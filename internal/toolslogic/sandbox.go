package toolslogic

import (
	"errors"
	"regexp"
	"strings"
	"unicode"
)

// This file ports services/tools/sandbox.py dangerous_command_reason — the
// supplemental denylist (a UX/defence-in-depth check, NOT a security boundary;
// only bubblewrap is sandboxed). The pipeline is mirrored step for step:
//
//  1. strip/NUL guard → "invalid command"
//  2. NFKC → str.lower() → replace "\\\n" with " "
//  3. re.sub(r"\$\{?ifs\}?", " ") and re.sub(r"\$'([^']*)'", r"\1")
//  4. shlex(posix=True, punctuation_chars=";&|", whitespace_split=True,
//     commenters="") tokenization; ValueError → str.split() fallback
//  5. compact = re.sub(r"[\s\"'`\\]", "") (Python \s = str.isspace())
//  6. fork bomb / mkfs / power / sudo+su / dd / rm / chmod checks
//  7. squashed last-resort obfuscated-rm regex
//
// NFKC and str.lower() use tables generated from the SAME CPython unicodedata
// (testdata/gen_tables.py). str.lower()'s only contextual rule, Greek final
// sigma, is reproduced with the empirically-derived cased/case-ignorable sets
// (CPython checks case-ignorability BEFORE casedness: U+02B0..02C1 are both
// Lowercase and Case_Ignorable and behave as ignorable).
//
// The shlex port below mirrors CPython 3.12 Lib/shlex.py read_token for the
// owner's exact configuration. Residual divergences (documented, not fixed):
//   - shlex whitespace is ASCII ' \t\r\n' ONLY (mirrored); Python str.split()
//     and re \s use the full Unicode isspace set (mirrored via isPySpace,
//     including U+001C..U+001F which unicode.IsSpace lacks).
//   - The owner's squashed regex keeps [a-z0-9_./=+-], so its [;&|] alternative
//     is dead code (separators were already removed); mirrored verbatim, only
//     the ^ anchor can match.
//   - isinstance(command, str) has no Go analogue (typed string).

var (
	ifsRe         = regexp.MustCompile(`\$\{?ifs\}?`)
	dollarQuoteRe = regexp.MustCompile(`\$'([^']*)'`)
	squashedRe    = regexp.MustCompile(`[^a-z0-9_./=+-]`)
	obfuscatedRe  = regexp.MustCompile(`(?:^|[;&|])(?:sudo)?rm(?:-[a-z]*r[a-z]*f|-[a-z]*f[a-z]*r)[a-z]*/`)
)

// isPySpace mirrors Python str.isspace()/re \s: Unicode whitespace PLUS
// U+001C..U+001F (the separator controls unicode.IsSpace does not include).
func isPySpace(r rune) bool {
	return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f)
}

func pythonStrip(s string) string {
	return strings.TrimFunc(s, isPySpace)
}

// pySplit mirrors str.split(): runs of Unicode whitespace, no empty tokens.
func pySplit(s string) []string {
	return strings.FieldsFunc(s, isPySpace)
}

// nfkc mirrors unicodedata.normalize("NFKC", s): full compatibility+canonical
// decomposition, canonical ordering, canonical composition (UAX #15).
func nfkc(input string) string {
	var buf []rune
	for _, r := range input {
		buf = appendCompatDecomp(buf, r)
	}
	canonicalOrder(buf)
	return string(compose(buf))
}

func appendCompatDecomp(buf []rune, r rune) []rune {
	if r >= 0xAC00 && r <= 0xD7A3 { // Hangul syllable: algorithmic L+V(+T)
		s := r - 0xAC00
		buf = append(buf, 0x1100+s/588, 0x1161+(s%588)/28)
		if t := s % 28; t != 0 {
			buf = append(buf, 0x11A7+t)
		}
		return buf
	}
	if d, ok := compatDecomp[r]; ok {
		return append(buf, d...)
	}
	return append(buf, r)
}

// canonicalOrder stable-sorts each run of non-zero combining classes ascending;
// ccc==0 runes act as barriers.
func canonicalOrder(buf []rune) {
	for i := 0; i < len(buf); {
		if combiningClass[buf[i]] == 0 {
			i++
			continue
		}
		j := i
		for j < len(buf) && combiningClass[buf[j]] != 0 {
			j++
		}
		run := buf[i:j]
		for a := 1; a < len(run); a++ {
			for b := a; b > 0 && combiningClass[run[b]] < combiningClass[run[b-1]]; b-- {
				run[b], run[b-1] = run[b-1], run[b]
			}
		}
		i = j
	}
}

// compose applies canonical composition with the UAX #15 blocking rule.
func compose(buf []rune) []rune {
	out := make([]rune, 0, len(buf))
	starter := -1
	for _, r := range buf {
		if starter >= 0 {
			blocked := len(out) > starter+1 && combiningClass[out[len(out)-1]] >= combiningClass[r]
			if !blocked {
				if c, ok := composePair[[2]rune{out[starter], r}]; ok {
					out[starter] = c
					continue
				}
				if c := hangulCompose(out[starter], r); c != 0 {
					out[starter] = c
					continue
				}
			}
		}
		out = append(out, r)
		if combiningClass[r] == 0 {
			starter = len(out) - 1
		}
	}
	return out
}

func hangulCompose(a, b rune) rune {
	if a >= 0x1100 && a <= 0x1112 && b >= 0x1161 && b <= 0x1175 {
		return 0xAC00 + (a-0x1100)*588 + (b-0x1161)*28
	}
	if a >= 0xAC00 && a <= 0xD7A3 && (a-0xAC00)%28 == 0 && b >= 0x11A8 && b <= 0x11C2 {
		return a + (b - 0x11A7)
	}
	return 0
}

// pyLower mirrors str.lower(): the full per-character lowercase mapping plus
// the contextual Greek final-sigma rule (SpecialCasing.txt Final_Sigma).
func pyLower(s string) string {
	rs := []rune(s)
	out := make([]rune, 0, len(rs))
	for i, r := range rs {
		if r == 0x3A3 { // GREEK CAPITAL LETTER SIGMA
			if finalSigma(rs, i) {
				out = append(out, 0x3C2) // ς
			} else {
				out = append(out, 0x3C3) // σ
			}
			continue
		}
		if low, ok := lowerMap[r]; ok {
			out = append(out, low...)
			continue
		}
		out = append(out, r)
	}
	return string(out)
}

// finalSigma mirrors CPython: preceded by a cased character and followed by a
// non-cased character (or end of string), skipping case-ignorable characters
// on BOTH sides. CPython checks ignorability before casedness.
func finalSigma(rs []rune, i int) bool {
	cased := false
	for j := i - 1; j >= 0; j-- {
		if caseIgnorableSet[rs[j]] {
			continue
		}
		cased = casedSet[rs[j]]
		break
	}
	if !cased {
		return false
	}
	for j := i + 1; j < len(rs); j++ {
		if caseIgnorableSet[rs[j]] {
			continue
		}
		return !casedSet[rs[j]]
	}
	return true
}

// shlex configuration constants from CPython Lib/shlex.py for the owner's
// lexer: posix=True, punctuation_chars=";&|", whitespace_split=True,
// commenters="". wordchars = ASCII alnum/_ + the posix Latin-1 supplement list
// + "~-./*?=" minus punctuation_chars (no overlap).
const (
	shlexWhitespace = " \t\r\n"
	shlexQuotes     = "'\""
	shlexPunct      = ";&|"
	shlexEscape     = '\\'
)

var shlexWordchars = func() map[rune]bool {
	m := map[rune]bool{}
	for _, r := range "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" +
		"ßàáâãäåæçèéêëìíîïðñòóôõöøùúûüýþÿÀÁÂÃÄÅÆÇÈÉÊËÌÍÎÏÐÑÒÓÔÕÖØÙÚÛÜÝÞ" + "~-./*?=" {
		m[r] = true
	}
	for _, r := range shlexPunct {
		delete(m, r)
	}
	return m
}()

// shlexTokens mirrors list(shlex.shlex(s, posix=True, punctuation_chars=";&|"))
// with whitespace_split=True and commenters="". It returns the owner's two
// ValueError texts ("No closing quotation", "No escaped character") so the
// caller can fall back to str.split() exactly like dangerous_command_reason.
func shlexTokens(s string) ([]string, error) {
	input := []rune(s)
	pos := 0
	var pushback []rune // _pushback_chars: LIFO
	read := func() rune {
		if n := len(pushback); n > 0 {
			r := pushback[n-1]
			pushback = pushback[:n-1]
			return r
		}
		if pos >= len(input) {
			return -1 // EOF (Python instream.read(1) == "")
		}
		r := input[pos]
		pos++
		return r
	}
	var tokens []string
	for {
		// Each read_token starts in state ' ' (every emit path resets it).
		state := byte(' ')
		var token []rune
		quoted := false
		escapedState := byte(' ')
	loop:
		for {
			nc := read()
			eof := nc < 0
			switch state {
			case ' ':
				switch {
				case eof:
					state = 0
					break loop
				case strings.ContainsRune(shlexWhitespace, nc):
					if len(token) > 0 || quoted {
						break loop
					}
				case nc == shlexEscape:
					escapedState = 'a'
					state = '\\'
				case shlexWordchars[nc]:
					token = append(token, nc)
					state = 'a'
				case strings.ContainsRune(shlexPunct, nc):
					token = append(token, nc)
					state = 'c'
				case strings.ContainsRune(shlexQuotes, nc):
					state = byte(nc) // posix: opening quote not kept
				default: // whitespace_split: any other char starts a word
					token = append(token, nc)
					state = 'a'
				}
			case '\'', '"':
				quoted = true
				if eof {
					return nil, errors.New("No closing quotation")
				}
				switch {
				case nc == rune(state):
					state = 'a' // posix: closing quote not kept
				case nc == shlexEscape && state == '"':
					escapedState = state
					state = '\\'
				default:
					token = append(token, nc)
				}
			case '\\':
				if eof {
					return nil, errors.New("No escaped character")
				}
				// Within quotes only the quote itself and the escape char may
				// be escaped; otherwise the backslash stays literal.
				if (escapedState == '\'' || escapedState == '"') && nc != shlexEscape && nc != rune(escapedState) {
					token = append(token, shlexEscape)
				}
				token = append(token, nc)
				state = escapedState
			case 'a', 'c':
				switch {
				case eof:
					state = 0
					break loop
				case strings.ContainsRune(shlexWhitespace, nc):
					state = ' '
					if len(token) > 0 || quoted {
						break loop
					}
				case state == 'c':
					if strings.ContainsRune(shlexPunct, nc) {
						token = append(token, nc)
					} else {
						if !strings.ContainsRune(shlexWhitespace, nc) {
							pushback = append(pushback, nc)
						}
						state = ' '
						break loop
					}
				case strings.ContainsRune(shlexQuotes, nc):
					state = byte(nc)
				case nc == shlexEscape:
					escapedState = 'a'
					state = '\\'
				case shlexWordchars[nc] || strings.ContainsRune(shlexQuotes, nc) ||
					!strings.ContainsRune(shlexPunct, nc): // whitespace_split
					token = append(token, nc)
				default: // punctuation ends the word; char is pushed back
					pushback = append(pushback, nc)
					state = ' '
					if len(token) > 0 || quoted {
						break loop
					}
				}
			}
		}
		result := string(token)
		if state == 0 { // EOF: emit a final non-empty (or quoted-empty) token
			if result != "" || quoted {
				tokens = append(tokens, result)
			}
			return tokens, nil
		}
		tokens = append(tokens, result)
	}
}

// baseName mirrors token.rsplit("/", 1)[-1].
func baseName(token string) string {
	if i := strings.LastIndexByte(token, '/'); i >= 0 {
		return token[i+1:]
	}
	return token
}

// DangerousCommandReason mirrors sandbox.dangerous_command_reason: returns the
// denylist reason string, or "" when the command passes (Python None).
func DangerousCommandReason(command string) string {
	if pythonStrip(command) == "" || strings.ContainsRune(command, 0) {
		return "invalid command"
	}
	normalized := pyLower(nfkc(command))
	normalized = strings.ReplaceAll(normalized, "\\\n", " ")
	normalized = ifsRe.ReplaceAllString(normalized, " ")
	normalized = dollarQuoteRe.ReplaceAllString(normalized, "${1}")
	tokens, err := shlexTokens(normalized)
	if err != nil {
		tokens = pySplit(normalized)
	}
	compact := strings.Map(func(r rune) rune {
		if isPySpace(r) || r == '"' || r == '\'' || r == '`' || r == '\\' {
			return -1
		}
		return r
	}, normalized)
	if strings.Contains(compact, ":(){") && strings.Contains(compact, ":|:&") {
		return "fork bomb"
	}
	names := make([]string, len(tokens))
	for i, t := range tokens {
		names[i] = baseName(t)
	}
	for _, name := range names {
		if strings.HasPrefix(name, "mkfs") {
			return "filesystem formatting"
		}
	}
	for _, name := range names {
		if name == "shutdown" || name == "reboot" || name == "poweroff" || name == "halt" {
			return "host power state"
		}
	}
	for index, name := range names {
		if name == "sudo" {
			hi := index + 4
			if hi > len(names) {
				hi = len(names)
			}
			for _, w := range names[index+1 : hi] {
				if w == "su" {
					return "privilege elevation"
				}
			}
		}
	}
	for index, name := range names {
		args := tokens[index+1:]
		if name == "dd" {
			for _, arg := range args {
				if strings.HasPrefix(arg, "if=") {
					return "raw device copy"
				}
			}
		}
		if name == "rm" {
			recursive, force, absolute := false, false, false
			for _, arg := range args {
				if arg == "-r" || arg == "--recursive" ||
					(strings.HasPrefix(arg, "-") && !strings.HasPrefix(arg, "--") && strings.Contains(arg[1:], "r")) {
					recursive = true
				}
				if arg == "-f" || arg == "--force" ||
					(strings.HasPrefix(arg, "-") && !strings.HasPrefix(arg, "--") && strings.Contains(arg[1:], "f")) {
					force = true
				}
				if !strings.HasPrefix(arg, "-") && (strings.HasPrefix(arg, "/") || strings.HasPrefix(arg, "~")) {
					absolute = true
				}
			}
			if recursive && force && absolute {
				return "recursive forced deletion from an absolute path"
			}
		}
		if name == "chmod" {
			recursive, absolute, mode := false, false, false
			for _, arg := range args {
				if arg == "-R" || arg == "--recursive" ||
					(strings.HasPrefix(arg, "-") && strings.Contains(arg[1:], "r")) {
					recursive = true
				}
				if !strings.HasPrefix(arg, "-") && strings.HasPrefix(arg, "/") {
					absolute = true
				}
				if arg == "777" || arg == "a+rwx" || arg == "ugo+rwx" {
					mode = true
				}
			}
			if recursive && absolute && mode {
				return "recursive world-writable permissions"
			}
		}
	}
	// Last-resort recognition for quote concatenation shlex did not fold.
	squashed := squashedRe.ReplaceAllString(compact, "")
	if obfuscatedRe.MatchString(squashed) {
		return "obfuscated recursive forced deletion"
	}
	return ""
}

// ShellGuard mirrors the denylist half of sandbox.run_shell: a matched reason
// becomes the DANGEROUS_COMMAND ToolError (403) with the owner's details.
func ShellGuard(command string) error {
	reason := DangerousCommandReason(command)
	if reason == "" {
		return nil
	}
	return &Error{
		Code: "DANGEROUS_COMMAND", Message: "command matched the supplemental dangerous-command denylist",
		Details:       map[string]any{"reason": reason, "blacklist_is_security_boundary": false},
		EffectOutcome: "none",
	}
}
