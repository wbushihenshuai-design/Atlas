package toolslogic

// Cross-language alignment for the sandbox denylist port: every pin in
// pins_test.go was produced by the REAL services/tools/sandbox.py
// dangerous_command_reason (and CPython shlex/unicodedata/str.lower) on
// CPython 3.12.10 win32 via testdata/probe_toolslogic.py (two consecutive runs
// byte-match). The NFKC/lower tables come from the same unicodedata 15.0.0
// (testdata/gen_tables.py); the shlex state machine mirrors Lib/shlex.py for
// the owner's exact lexer configuration.

import (
	"reflect"
	"testing"
)

func TestDangerousCommandReasonCrossLanguage(t *testing.T) {
	// Python-verified probe deny[*]: the full pipeline (NFKC → lower → $IFS /
	// $'...' subs → shlex → compact/squashed regexes) over a 100-command corpus
	// including fullwidth/math-bold obfuscation, IFS variants, quote folding,
	// escape-space, punctuation tokens, NUL/whitespace guards and the
	// last-resort obfuscated-rm regex. "" pins Python None.
	for _, tc := range denyPins {
		if got := DangerousCommandReason(tc.cmd); got != tc.reason {
			t.Errorf("DangerousCommandReason(%q) = %q; Python-verified %q", tc.cmd, got, tc.reason)
		}
	}
}

func TestNFKCLowerCrossLanguage(t *testing.T) {
	// Python-verified probe norm[*]: unicodedata.normalize("NFKC", s) and
	// .lower() intermediates — fullwidth forms, ligatures, enclosed CJK,
	// Hangul, combining marks, İ expansion, titlecase ǅ, and the Greek
	// final-sigma contexts (including the dual-property U+02B0/U+0345 and
	// case-ignorable punctuation/Cf/ZWJ/U+055F).
	for _, tc := range normPins {
		if got := nfkc(tc.in); got != tc.nfkc {
			t.Errorf("nfkc(%q) = %q; Python-verified %q", tc.in, got, tc.nfkc)
		}
		if got := pyLower(nfkc(tc.in)); got != tc.lower {
			t.Errorf("pyLower(nfkc(%q)) = %q; Python-verified %q", tc.in, got, tc.lower)
		}
	}
}

func TestShlexCrossLanguage(t *testing.T) {
	// Python-verified probe shlex[*]: the owner's exact lexer (posix=True,
	// punctuation_chars=";&|", whitespace_split=True, commenters=""). Error
	// cases pin both ValueError texts and the str.split() fallback tokens.
	for _, tc := range shlexPins {
		tokens, err := shlexTokens(tc.in)
		if tokens == nil {
			tokens = []string{}
		}
		if tc.ok {
			if err != nil || !reflect.DeepEqual(tokens, tc.tokens) {
				t.Errorf("shlexTokens(%q) = %v,%v; Python-verified %v", tc.in, tokens, err, tc.tokens)
			}
			continue
		}
		if err == nil || err.Error() != tc.err {
			t.Errorf("shlexTokens(%q) err = %v; Python-verified %q", tc.in, err, tc.err)
		}
		if got := pySplit(tc.in); !reflect.DeepEqual(got, tc.split) {
			t.Errorf("pySplit(%q) = %v; Python-verified fallback %v", tc.in, got, tc.split)
		}
	}
}

func TestShellGuardCrossLanguage(t *testing.T) {
	// The run_shell envelope: DANGEROUS_COMMAND (403) with the owner's details.
	for _, tc := range denyPins {
		err := ShellGuard(tc.cmd)
		if tc.reason == "" {
			if err != nil {
				t.Errorf("ShellGuard(%q) err = %v; Python-verified pass", tc.cmd, err)
			}
			continue
		}
		checkError(t, "ShellGuard("+tc.cmd+")", err, "DANGEROUS_COMMAND",
			"command matched the supplemental dangerous-command denylist", false, "none",
			map[string]any{"reason": tc.reason, "blacklist_is_security_boundary": false})
		if te := asToolError(t, err); te.HTTPStatus() != 403 {
			t.Errorf("ShellGuard(%q) status = %d; router-verified 403", tc.cmd, te.HTTPStatus())
		}
	}
}

func TestValidatePythonCodeCrossLanguage(t *testing.T) {
	// Python-verified probe pycode[*]: invalid codes call the REAL run_python
	// (raises before execution); valid codes pin the guard expression.
	for _, tc := range pycodePins {
		err := ValidatePythonCode(tc.code)
		if tc.ok {
			if err != nil {
				t.Errorf("ValidatePythonCode(%q) err = %v; Python-verified ok", tc.code, err)
			}
			continue
		}
		checkError(t, "ValidatePythonCode", err, tc.code2, tc.message, false, "none", nil)
	}
}
