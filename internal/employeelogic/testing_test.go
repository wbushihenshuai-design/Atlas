package employeelogic

import (
	"reflect"
	"strings"
	"testing"
)

func TestSplitShlex(t *testing.T) {
	// Python-verified: split[cmd,posix] pins (shlex.split) plus extra shlex probes.
	cases := []struct {
		cmd    string
		posix  bool
		want   []string
		errMsg string
	}{
		{"pytest -q", true, []string{"pytest", "-q"}, ""},
		{"pytest -q", false, []string{"pytest", "-q"}, ""},
		{`echo "hello world"`, true, []string{"echo", "hello world"}, ""},
		{`echo "hello world"`, false, []string{"echo", `"hello world"`}, ""},
		{"echo 'hi'", true, []string{"echo", "hi"}, ""},
		{"echo 'hi'", false, []string{"echo", "'hi'"}, ""},
		{`a b\ c`, true, []string{"a", "b c"}, ""},
		{`a b\ c`, false, []string{"a", `b\`, "c"}, ""},
		{`x "unclosed`, true, nil, "No closing quotation"},
		{`x "unclosed`, false, nil, "No closing quotation"},
		{"  ", true, []string{}, ""},
		{"  ", false, []string{}, ""},
		{"a#b", true, []string{"a#b"}, ""},
		{"a#b", false, []string{"a#b"}, ""},
		{"écho café", true, []string{"écho", "café"}, ""},
		{"écho café", false, []string{"écho", "café"}, ""},
		{`cmd 'a'b"c"`, true, []string{"cmd", "abc"}, ""},
		{`cmd 'a'b"c"`, false, []string{"cmd", "'a'", `b"c"`}, ""},
		{"''", true, []string{""}, ""},
		{"''", false, []string{"''"}, ""},
		{`""`, true, []string{""}, ""},
		{`""`, false, []string{`""`}, ""},
		{`a"b"c`, true, []string{"abc"}, ""},
		{`a"b"c`, false, []string{`a"b"c`}, ""},
		{`back\slash "d\q"`, true, []string{"backslash", `d\q`}, ""},
		{`back\slash "d\q"`, false, []string{`back\slash`, `"d\q"`}, ""},
		{`echo a\nb`, true, []string{"echo", "anb"}, ""},
		{`echo a\nb`, false, []string{"echo", `a\nb`}, ""},
	}
	for _, tc := range cases {
		got, err := SplitShlex(tc.cmd, tc.posix)
		if tc.errMsg != "" {
			if err == nil || err.Error() != tc.errMsg {
				t.Fatalf("SplitShlex(%q,%v) err=%v want %q", tc.cmd, tc.posix, err, tc.errMsg)
			}
			continue
		}
		if err != nil {
			t.Fatalf("SplitShlex(%q,%v) err=%v", tc.cmd, tc.posix, err)
		}
		if len(got) == 0 && len(tc.want) == 0 {
			continue
		}
		if !reflect.DeepEqual(got, tc.want) {
			t.Fatalf("SplitShlex(%q,%v)=%q want %q", tc.cmd, tc.posix, got, tc.want)
		}
	}
}

func TestResolveTestCommand(t *testing.T) {
	// Python-verified: resolve[*] pins.
	cases := []struct {
		name           string
		task, handback map[string]any
		want           []string
	}{
		{"task-str", map[string]any{"test_command": "pytest -q"}, nil, []string{"pytest", "-q"}},
		{"task-list", map[string]any{"test_command": []any{"pytest", "-q"}}, nil, []string{"pytest", "-q"}},
		{"handback", nil, map[string]any{"test_command": "echo hi"}, []string{"echo", "hi"}},
		{"task-blank", map[string]any{"test_command": "   "}, map[string]any{"test_command": "echo hi"}, []string{"echo", "hi"}},
		{"none", nil, nil, nil},
		{"task-empty-list", map[string]any{"test_command": []any{}}, map[string]any{"test_command": "echo hi"}, []string{"echo", "hi"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := ResolveTestCommand(tc.task, tc.handback, true)
			if err != nil {
				t.Fatal(err)
			}
			if len(got) == 0 && len(tc.want) == 0 {
				return
			}
			if !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("got %q want %q", got, tc.want)
			}
		})
	}
}

func TestOutputTail(t *testing.T) {
	// Python-verified: tail[*] pins (str.splitlines + last 40).
	mixed := "a\nb\rc\r\nd\ve\ff\x1cg\x1dh\x1ei\u0085j\u2028k\u2029l"
	tail, n := OutputTail(mixed)
	if n != 12 || tail != "a\nb\nc\nd\ne\nf\ng\nh\ni\nj\nk\nl" {
		t.Fatalf("mixed n=%d tail=%q", n, tail)
	}
	if tail, n := OutputTail(""); n != 0 || tail != "" {
		t.Fatalf("empty n=%d tail=%q", n, tail)
	}
	if tail, n := OutputTail("a\n"); n != 1 || tail != "a" {
		t.Fatalf("trail n=%d tail=%q", n, tail)
	}
	var b strings.Builder
	for i := 0; i < 50; i++ {
		if i > 0 {
			b.WriteByte('\n')
		}
		b.WriteString(itoa(i))
	}
	tail, n = OutputTail(b.String())
	if n != 50 || !strings.HasPrefix(tail, "10\n") || !strings.HasSuffix(tail, "\n49") {
		t.Fatalf("50 n=%d tail=%q", n, tail)
	}
}

func itoa(i int) string {
	if i == 0 {
		return "0"
	}
	var d []byte
	for i > 0 {
		d = append([]byte{byte('0' + i%10)}, d...)
		i /= 10
	}
	return string(d)
}

func TestPythonG(t *testing.T) {
	// Python-verified: g[*] pins (format(v,"g")).
	cases := map[float64]string{
		0.25: "0.25", 1: "1", 2.5: "2.5", 30: "30", 20000: "20000", 1e-7: "1e-07",
		1234567: "1.23457e+06", 0.0001: "0.0001", 100000: "100000", 1000000: "1e+06",
		123456.789: "123457", 0.0: "0", 1e20: "1e+20", 999999.5: "1e+06",
	}
	for v, want := range cases {
		if got := pythonG(v); got != want {
			t.Fatalf("pythonG(%v)=%q want %q", v, got, want)
		}
	}
}

func TestRunCheckResults(t *testing.T) {
	// Python-verified: run_check pin (real run_check against a fake subprocess).
	out := "line1\nline2\nline3"
	rc0, rc1 := int64(0), int64(1)
	cases := []struct {
		state   string
		rc      *int64
		timeout float64
		summary string
	}{
		{"passed", &rc0, 30, "测试通过（returncode=0，输出3行）。"},
		{"failed", &rc1, 30, "测试没过（returncode=1，输出3行）。"},
		{"timeout", &rc0, 0, "测试超时被停（0s，输出3行）。"},
		{"stopped", &rc0, 30, "测试按请求停下（输出3行）。"},
	}
	for _, tc := range cases {
		t.Run(tc.state, func(t *testing.T) {
			res, err := BuildCheckResult(tc.state, tc.rc, out, tc.timeout)
			if err != nil {
				t.Fatal(err)
			}
			if res.State != tc.state || res.OutputTail != out || res.Summary != tc.summary {
				t.Fatalf("got %+v want summary %q", res, tc.summary)
			}
		})
	}
	errRes := SpawnErrorResult("FileNotFoundError")
	if errRes.State != "error" || errRes.ReturnCode != nil || errRes.OutputTail != "" ||
		errRes.Summary != "测试命令没起来：FileNotFoundError" {
		t.Fatalf("error result %+v", errRes)
	}
	if StateFromReturncode(0) != "passed" || StateFromReturncode(1) != "failed" {
		t.Fatalf("StateFromReturncode")
	}
	if EmptyArgvError().Error() != "run_check needs a command from the task/worker; the system does not guess one" {
		t.Fatalf("empty argv message")
	}
}
