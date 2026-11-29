package employeelogic

import (
	"errors"
	"fmt"
	"strconv"
	"strings"
)

// shlex configuration mirroring CPython Lib/shlex.py for shlex.split(s, posix):
// whitespace_split=True, commenters="", punctuation_chars="". With no punctuation
// chars the 'c' state and char-pushback branches are unreachable, so the machine
// below is the faithful simplification of read_token for split().
const (
	shlexWhitespace = " \t\r\n"
	shlexQuotes     = "'\""
	shlexEscape     = '\\'
)

var shlexWordchars = func() map[rune]bool {
	m := map[rune]bool{}
	for _, r := range "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" {
		m[r] = true
	}
	return m
}()

var shlexPosixExtra = func() map[rune]bool {
	m := map[rune]bool{}
	for _, r := range "ßàáâãäåæçèéêëìíîïðñòóôõöøùúûüýþÿÀÁÂÃÄÅÆÇÈÉÊËÌÍÎÏÐÑÒÓÔÕÖØÙÚÛÜÝÞ" {
		m[r] = true
	}
	return m
}()

func shlexIsWord(r rune, posix bool) bool {
	return shlexWordchars[r] || (posix && shlexPosixExtra[r])
}

// SplitShlex mirrors shlex.split(s, posix=posix). posix=True is the POSIX owner
// path (os.name != "nt"); posix=False keeps quotes literally (the Windows owner
// path). Returns the owner's ValueError texts "No closing quotation" / "No escaped
// character" as plain errors.
func SplitShlex(s string, posix bool) ([]string, error) {
	input := []rune(s)
	pos := 0
	read := func() rune {
		if pos >= len(input) {
			return -1
		}
		r := input[pos]
		pos++
		return r
	}
	var tokens []string
	for {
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
				if eof {
					state = 0
					break loop
				}
				switch {
				case strings.ContainsRune(shlexWhitespace, nc):
					if len(token) > 0 || (posix && quoted) {
						break loop
					}
				case posix && nc == shlexEscape:
					escapedState = 'a'
					state = '\\'
				case strings.ContainsRune(shlexQuotes, nc):
					if !posix {
						token = append(token, nc)
					}
					state = byte(nc)
				default: // wordchars or whitespace_split fallback (both start a word)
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
					if !posix {
						token = append(token, nc)
						state = ' '
						break loop
					}
					state = 'a'
				case posix && nc == shlexEscape && state == '"':
					escapedState = state
					state = '\\'
				default:
					token = append(token, nc)
				}
			case '\\':
				if eof {
					return nil, errors.New("No escaped character")
				}
				if (escapedState == '\'' || escapedState == '"') && nc != shlexEscape && nc != rune(escapedState) {
					token = append(token, shlexEscape)
				}
				token = append(token, nc)
				state = escapedState
			case 'a':
				if eof {
					state = 0
					break loop
				}
				switch {
				case strings.ContainsRune(shlexWhitespace, nc):
					state = ' '
					if len(token) > 0 || (posix && quoted) {
						break loop
					}
				case posix && strings.ContainsRune(shlexQuotes, nc):
					state = byte(nc)
				case posix && nc == shlexEscape:
					escapedState = 'a'
					state = '\\'
				default:
					token = append(token, nc)
				}
			}
		}
		result := string(token)
		if result == "" && !(posix && quoted) {
			break // EOF (Python None for posix, '' for non-posix)
		}
		tokens = append(tokens, result)
		if state == 0 {
			break
		}
	}
	return tokens, nil
}

// ResolveTestCommand mirrors testing.resolve_test_command (spec §5.4 R11): only
// task/worker supplied commands; no command → nil (never guessed). posix selects
// the shlex.split mode (the owner uses os.name != "nt").
func ResolveTestCommand(task, workerHandback map[string]any, posix bool) ([]string, error) {
	for _, source := range []map[string]any{task, workerHandback} {
		if source == nil {
			continue
		}
		command, ok := source["test_command"]
		if !ok {
			continue
		}
		if s, isStr := command.(string); isStr {
			if strings.TrimSpace(s) != "" {
				return SplitShlex(s, posix)
			}
			continue
		}
		if lst, isList := command.([]any); isList && len(lst) > 0 {
			out := make([]string, len(lst))
			for i, item := range lst {
				out[i] = pythonStr(item)
			}
			return out, nil
		}
		if lst, isList := command.([]string); isList && len(lst) > 0 {
			return append([]string{}, lst...), nil
		}
	}
	return nil, nil
}

func pythonStr(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	return fmt.Sprint(v)
}

// splitLines mirrors Python str.splitlines (boundaries \n \r \r\n \v \f \x1c \x1d
// \x1e \x85 \u2028 \u2029; a trailing boundary does not add an empty line).
func splitLines(s string) []string {
	var lines []string
	var cur strings.Builder
	runes := []rune(s)
	for i := 0; i < len(runes); i++ {
		r := runes[i]
		switch r {
		case '\r':
			lines = append(lines, cur.String())
			cur.Reset()
			if i+1 < len(runes) && runes[i+1] == '\n' {
				i++
			}
		case '\n', '\v', '\f', 0x1c, 0x1d, 0x1e, 0x85, 0x2028, 0x2029:
			lines = append(lines, cur.String())
			cur.Reset()
		default:
			cur.WriteRune(r)
		}
	}
	if cur.Len() > 0 {
		lines = append(lines, cur.String())
	}
	return lines
}

// OutputTail mirrors run_check's output_tail: the last OutputTailLines lines of
// str.splitlines(), joined by "\n"; also returns the total line count.
func OutputTail(text string) (string, int) {
	lines := splitLines(text)
	start := len(lines) - OutputTailLines
	if start < 0 {
		start = 0
	}
	return strings.Join(lines[start:], "\n"), len(lines)
}

// pythonG mirrors Python format(v, "g") (6 significant digits, exponent when
// exp<-4 or exp>=6, trailing zeros stripped). Verified against the probe g[*] pins.
func pythonG(v float64) string {
	return strconv.FormatFloat(v, 'g', 6, 64)
}

// CheckSummary mirrors run_check's summary dict for passed/failed/timeout/stopped.
// The error state has its own spawn-failure summary (SpawnErrorResult).
func CheckSummary(state string, returncode *int64, lineCount int, timeoutSeconds float64) (string, error) {
	switch state {
	case "passed":
		return fmt.Sprintf("测试通过（returncode=0，输出%d行）。", lineCount), nil
	case "failed":
		rc := int64(0)
		if returncode != nil {
			rc = *returncode
		}
		return fmt.Sprintf("测试没过（returncode=%d，输出%d行）。", rc, lineCount), nil
	case "timeout":
		return fmt.Sprintf("测试超时被停（%ss，输出%d行）。", pythonG(timeoutSeconds), lineCount), nil
	case "stopped":
		return fmt.Sprintf("测试按请求停下（输出%d行）。", lineCount), nil
	default:
		return "", fmt.Errorf("no summary for check state %q", state)
	}
}

// CheckResult mirrors run_check's structured result.
type CheckResult struct {
	State      string
	ReturnCode *int64
	OutputTail string
	Summary    string
}

// StateFromReturncode mirrors run_check's completion decision: passed iff rc==0.
func StateFromReturncode(rc int64) string {
	if rc == 0 {
		return "passed"
	}
	return "failed"
}

// BuildCheckResult assembles the pure part of a completed/stopped/timed-out check.
func BuildCheckResult(state string, rc *int64, outputText string, timeoutSeconds float64) (CheckResult, error) {
	tail, lineCount := OutputTail(outputText)
	summary, err := CheckSummary(state, rc, lineCount, timeoutSeconds)
	if err != nil {
		return CheckResult{}, err
	}
	return CheckResult{State: state, ReturnCode: rc, OutputTail: tail, Summary: summary}, nil
}

// SpawnErrorResult mirrors run_check's spawn-failure result (state error).
func SpawnErrorResult(excName string) CheckResult {
	return CheckResult{State: "error", ReturnCode: nil, OutputTail: "",
		Summary: fmt.Sprintf("测试命令没起来：%s", excName)}
}

// EmptyArgvError mirrors run_check's ValueError for an empty command.
func EmptyArgvError() error {
	return errors.New("run_check needs a command from the task/worker; the system does not guess one")
}
