package toolslogic

// Supplementary wide-coverage alignment check (the primary contract is the
// hardcoded pins in pins_test.go). Reads the captured output of
// testdata/probe_toolslogic_sweep.py: 3990 seeded-random/mutated shell strings
// compared against the REAL dangerous_command_reason + shlex, and 4000
// wide-Unicode strings compared against unicodedata NFKC + str.lower.
// Regenerate with:
//
//	python internal/toolslogic/testdata/probe_toolslogic_sweep.py > internal/toolslogic/testdata/probe_toolslogic_sweep.out.jsonl
//
// Skipped when the capture is absent so the core suite has no data dependency.

import (
	"bufio"
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

func TestSweepCrossLanguage(t *testing.T) {
	f, err := os.Open("testdata/probe_toolslogic_sweep.out.jsonl")
	if err != nil {
		t.Skip("sweep capture absent; run testdata/probe_toolslogic_sweep.py")
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 1024*1024), 1024*1024)
	n, badReason, badShlex, badNorm := 0, 0, 0, 0
	for sc.Scan() {
		var c struct {
			S      string `json:"s"`
			Reason string `json:"reason"`
			Shlex  struct {
				OK     bool     `json:"ok"`
				Tokens []string `json:"tokens"`
				Err    string   `json:"err"`
				Split  []string `json:"split"`
			} `json:"shlex"`
			Norm  string `json:"norm"`
			NFKC  string `json:"nfkc"`
			Lower string `json:"lower"`
		}
		if err := json.Unmarshal(sc.Bytes(), &c); err != nil {
			t.Fatal(err)
		}
		if c.Norm != "" || c.NFKC != "" || c.Lower != "" {
			if got := nfkc(c.Norm); got != c.NFKC {
				badNorm++
				if badNorm <= 15 {
					t.Errorf("nfkc(%q) Go=%q Py=%q", c.Norm, got, c.NFKC)
				}
			}
			if got := pyLower(c.NFKC); got != c.Lower {
				badNorm++
				if badNorm <= 15 {
					t.Errorf("lower(%q) Go=%q Py=%q", c.NFKC, got, c.Lower)
				}
			}
			continue
		}
		n++
		if got := DangerousCommandReason(c.S); got != c.Reason {
			badReason++
			if badReason <= 25 {
				t.Errorf("reason(%q) Go=%q Py=%q", c.S, got, c.Reason)
			}
		}
		toks, err := shlexTokens(c.S)
		if toks == nil {
			toks = []string{}
		}
		if c.Shlex.OK {
			if err != nil || !reflect.DeepEqual(toks, c.Shlex.Tokens) {
				badShlex++
				if badShlex <= 25 {
					t.Errorf("shlex(%q) Go=%v,%v Py=%v", c.S, toks, err, c.Shlex.Tokens)
				}
			}
		} else {
			if err == nil || err.Error() != c.Shlex.Err {
				badShlex++
				if badShlex <= 25 {
					t.Errorf("shlex(%q) Go err=%v Py err=%q", c.S, err, c.Shlex.Err)
				}
			}
		}
	}
	t.Logf("sweep: %d shell cases (%d reason, %d shlex mismatches), %d norm mismatches", n, badReason, badShlex, badNorm)
}
