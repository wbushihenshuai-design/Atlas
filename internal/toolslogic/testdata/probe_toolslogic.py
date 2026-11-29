"""Cross-language probe for internal/toolslogic (Go port of tools pure logic).

Run from the repo root:  python internal/toolslogic/testdata/probe_toolslogic.py

Executes the REAL owner functions with no source modification:
  - services/tools/sandbox.py dangerous_command_reason (denylist pipeline:
    NFKC + str.lower + $IFS/$'...' subs + shlex + compact/squashed regexes),
    plus the intermediate normalization and shlex tokenization for edge pins,
    and the run_python code guard.
  - services/tools/models.py parse_rfc3339, ToolCall.__post_init__ /
    _validate_principal / _validate_approval_ref, ToolCall.from_dict,
    public_error, ToolError.
  - services/tools/legacy.py validate_arguments (+ _validate_alias_pairs)
    against the REAL registry.build_specs() schemas, plus custom ToolSpecs for
    enum/range/minLength edges the registered schemas do not exercise.
  - services/tools/registry.py ToolRegistry resolution + duplicate detection,
    and the full build_specs() data (compared as canonical JSON in Go).
  - services/tools/service.py _check_scopes / _approval_required /
    _side_effecting (pure halves; called unbound / on a probe-side instance).

Each case prints one JSON line {"case", "out"}; the literal outputs are
hardcoded as alignment pins in the toolslogic tests (gen_test_pins.py).
"""
from __future__ import annotations

import json
import platform
import shlex
import sys
import unicodedata
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from services.tools.models import (  # noqa: E402
    ToolCall, ToolError, ToolSpec, parse_rfc3339, public_error,
)
from services.tools.registry import ToolRegistry, build_specs  # noqa: E402
from services.tools.sandbox import dangerous_command_reason  # noqa: E402
from services.tools.legacy import validate_arguments  # noqa: E402
from services.tools.service import ToolService  # noqa: E402


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def err_out(exc):
    if isinstance(exc, ToolError):
        return {"ok": False, "kind": "ToolError", "code": exc.code, "message": exc.message,
                "retryable": exc.retryable, "details": exc.details,
                "effect_outcome": exc.effect_outcome}
    return {"ok": False, "kind": type(exc).__name__, "err": str(exc)}


# ---- fixed contract identifiers (deterministic pins) ----
WS = "ws_00000000-0000-0000-0000-000000000001"
RUN = "run_00000000-0000-0000-0000-000000000001"
REQ = "req_00000000-0000-0000-0000-000000000001"
CALL = "call_00000000-0000-0000-0000-000000000001"
USR = "usr_00000000-0000-0000-0000-000000000001"
APR = "apr_00000000-0000-0000-0000-000000000001"
SHA = "a" * 64
PRINCIPAL = {"principal_id": USR, "kind": "user", "scopes": ["tools:execute", "artifacts:read"]}
APPROVAL = {"approval_id": APR, "workspace_id": WS, "action_sha256": SHA, "approved_by": USR,
            "approved_at": "2026-01-01T00:00:00Z", "expires_at": "2026-01-01T00:05:00Z"}


def base_call(**kw):
    fields = dict(call_id=CALL, request_id=REQ, run_id=RUN, workspace_id=WS,
                  principal=PRINCIPAL, tool={"name": "read_file", "version": "1.0.0"},
                  arguments={"path": "a.txt"}, idempotency_key=f"{RUN}:{CALL}",
                  deadline_at="2026-01-01T00:00:20Z", timeout_ms=20000, attempt=1,
                  approval_ref=None)
    fields.update(kw)
    return ToolCall(**fields)


def call_case(case, **kw):
    fields = dict(call_id=CALL, request_id=REQ, run_id=RUN, workspace_id=WS,
                  principal=PRINCIPAL, tool={"name": "read_file", "version": "1.0.0"},
                  arguments={"path": "a.txt"}, idempotency_key=f"{RUN}:{CALL}",
                  deadline_at="2026-01-01T00:00:20Z", timeout_ms=20000, attempt=1,
                  approval_ref=None)
    fields.update(kw)
    try:
        ToolCall(**fields)
        emit(case, {"ok": True, "input": fields})
    except ToolError as exc:
        emit(case, {**err_out(exc), "input": fields})


def tokens(s):
    try:
        lexer = shlex.shlex(s, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        lexer.commenters = ""
        return {"ok": True, "tokens": list(lexer)}
    except ValueError as exc:
        return {"ok": False, "err": str(exc), "split": s.split()}


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform,
                    "unicodedata": unicodedata.unidata_version})

    # ---- dangerous_command_reason corpus ----
    commands = [
        "ls -la", "echo hello", "rm -rf /", "rm -r -f /tmp/x", "rm -rf ~", "rm -rf relative",
        "rm -r /x", "rm -f /x", "sudo su", "sudo -u root su", "sudo echo su", "sudo su -",
        "mkfs.ext4 /dev/sda", "/sbin/mkfs -t ext4 /dev/sda", "shutdown -h now", "reboot",
        "dd if=/dev/zero of=/dev/sda", "dd of=/dev/sda", "echo if=x", "dd; echo if=x",
        "chmod -R 777 /var", "chmod -R a+rwx /", "chmod 777 /x", "chmod -r 777 /x",
        ":(){ :|:& };:", ":(){:|:&};:", "rm -rf / # comment", "echo 'rm -rf /'",
        'echo "rm -rf /"', "r'm' -rf /", "rm -rf '/'", "\\rm -rf /", "rm\\ -rf /",
        "rm -rf /x; ls", "ls; rm -rf /x", "RM -RF /", "ｒｍ －ｒｆ ／", "𝐫𝐦 -𝐫𝐟 /",
        "rm$IFS-rf$IFS/", "rm${IFS}-rf${IFS}/", "rm$' -rf /'", "rm$'\\x20-rf /'",
        "rm -rf /x\x00", "", "   ", "rm", "rm -rf", "rm-rf/", "sudorm-rf/", "xrm-rf/",
        "rm -rf /a\nrm -r /b", "echo a\\", "echo 'unclosed", 'echo "unclosed',
        "rm\t-rf\t/", "rm\v-rf\v/", "rm\x1c-rf\x1c/", "rm\xa0-rf\xa0/",
        "sudo su root", "sudo bash su", "sudo su; echo", "poweroff", "halt",
        "dd if=/dev/zero", "chmod --recursive 777 /x", "chmod -R --foo 777 /x",
        "rm --recursive --force /x", "rm -rf --no-preserve-root /", "find / -delete",
        "echo hello | rm -rf /", "cat file && rm -rf /", "rm -fr /", "rm -Rf /",
        # additional edges
        "SUDO SU", "sudo  su", "sudo x y su", "sudo x y z su", "echo su; sudo",
        "echo dd if=x", "echo mkfs", "mkfs", "echo reboot", "myshutdown",
        "ｄｄ ｉｆ＝/dev/zero", "rm\\\n-rf /", "rm$ifs-rf$ifs/", "rm${ifs}-rf${ifs}/",
        "rm -rf / 'unclosed", "rm;-rf;/", "a&&b", "rm '' -rf /", "''", '""',
        "rm -rf/", "r\"m\" -rf /", "echo ':(){' ':|:&'", "chmod -R 777 ~",
        "chmod -R 644 /", "chmod -R ugo+rwx /x", "rm -rf /a\x0bb", "ΣUDO SU",
        "rm -rf /tmp/../../", "sudo\tsu", "rm　-rf　/", "rm -rf /x\x85ls",
    ]
    for c in commands:
        emit(f"deny[{c!r}]", dangerous_command_reason(c))

    # ---- normalization intermediates (NFKC + lower table pins) ----
    norm_inputs = [
        "ｒｍ －ｒｆ ／", "𝐫𝐦 -𝐫𝐟 /", "İstanbul", "ΟΔΟΣ", "ΟΔΟΣ'", "ΟΔΟΣ:", "ΟΔΟΣ·",
        "ΣΣ", "ΑΣΒ", "ΑΣ", "Σ", "aΣ", "aΣb", "aΣΣ", "ǅ", "ẞ", "ﬀ", "²", "㍿", "ｶ",
        "Ⅻ", "ﬁ", "ᾈ", "Ω", "Ω", "ＫＫ", "a\u0300", "ﷺ", "①", "㈱", "ﾠﾡ", "한",
        "각", "Ǵ", "Ḉ", "Ａ\u030A\u0301", "ß", "İ", "ı", "ͅ", "ʰ", "Σʰ", "aΣʰ",
        "aΣʰb", "ʰΣ", "aΣ\u0345", "aΣ\u200d", "aΣ\u200db", "aΣ:", "aΣ:b", "aΣ'",
        "aΣ'b", "aΣ·", "aΣ·b", "aΣΩ", "ΑΣ\u0301", "aΣ\u055f", "aΣ\u055fb",
    ]
    for s in norm_inputs:
        n = unicodedata.normalize("NFKC", s)
        emit(f"norm[{s!r}]", {"nfkc": n, "lower": n.lower()})

    # ---- shlex tokenization pins ----
    token_inputs = [
        "rm -rf /", ":(){ :|:& };:", "a;b|c&d", "a;;b", "a;|b", "echo 'a b' c",
        'echo "a\\"b"', "a\\ b", "rm$IFS-rf", "a&b;", ";&|", "a && b", "echo ''",
        "''", '""', "a'b'c", 'a"b"c', "x\\", "a \x0b b", "rm -rf /x # hi",
        "rm -rf / 'unclosed", "echo 'unclosed", 'echo "unclosed', "rm\xa0-rf\xa0/",
        "rm\x1c-rf\x1c/", "a\\", '"a\\qb"', '"a\\\\b"', "'a\\b'", "r'm' -rf /",
        "rm '' -rf /", "rm;-rf;/", "a&&b", "rm　-rf　/", "echo a b ", "  ", "a b",
        "rm -rf/", "\\rm -rf /", "rm\\ -rf /",
    ]
    for s in token_inputs:
        emit(f"shlex[{s!r}]", tokens(s))

    # ---- run_python code guard ----
    # Invalid codes: call the REAL run_python — it raises before any execution.
    from services.tools.sandbox import ProcessSandbox
    for code in ["", "\x00", "x\x00y"]:
        try:
            ProcessSandbox().run_python(code, workspace=".")
            emit(f"pycode[{code!r}]", {"ok": True})
        except ToolError as exc:
            emit(f"pycode[{code!r}]", err_out(exc))
    # Valid codes: pin the guard expression only (executing is out of scope).
    for code in ["print(1)", "   ", "\t\n"]:
        ok = isinstance(code, str) and bool(code) and "\x00" not in code
        emit(f"pycode[{code!r}]", {"ok": ok})

    # ---- parse_rfc3339 ----
    ts_inputs = ["2026-01-02T03:04:05Z", "2026-01-02T03:04:05+00:00",
                 "2026-01-02T03:04:05.123456789Z", "2026-01-02T03:04:05+08:00",
                 "2026-01-02T03:04:05", "2026-01-02", "not-a-date", "",
                 "2026-01-02 03:04:05+00:00", "20260102T030405Z",
                 "2026-01-02T03:04:05.123456Z", "2026-01-02T03:04:05-05:00"]
    for v in ts_inputs:
        try:
            emit(f"ts[{v!r}]", {"ok": True, "iso": parse_rfc3339(v).isoformat()})
        except ToolError as exc:
            emit(f"ts[{v!r}]", err_out(exc))
    for v in [123, None, True]:
        try:
            parse_rfc3339(v)
            emit(f"ts_nonstr[{v!r}]", {"ok": True})
        except ToolError as exc:
            emit(f"ts_nonstr[{v!r}]", err_out(exc))

    # ---- ToolCall validation ----
    call_case("call_valid")
    call_case("call_approval_valid", approval_ref=APPROVAL)
    call_case("call_bad_call_id", call_id="call_xyz")
    call_case("call_bad_request_id", request_id="req_00000000-0000-0000-0000-00000000000g")
    call_case("call_bad_run_id", run_id="run_123")
    call_case("call_bad_workspace", workspace_id="ws_")
    call_case("call_empty_call_id", call_id="")
    call_case("call_bad_tool_name", tool={"name": "ReadFile", "version": "1.0.0"})
    call_case("call_bad_tool_name2", tool={"name": "read-file", "version": "1.0.0"})
    call_case("call_bad_version", tool={"name": "read_file", "version": "1.0"})
    call_case("call_bad_version2", tool={"name": "read_file", "version": "v1.0.0"})
    call_case("call_args_list", arguments=[])
    call_case("call_principal_list", principal=[])
    call_case("call_principal_extra", principal={**PRINCIPAL, "extra": 1})
    call_case("call_principal_missing", principal={"principal_id": USR, "kind": "user"})
    call_case("call_principal_bad_id", principal={**PRINCIPAL, "principal_id": "usr_123"})
    call_case("call_principal_bad_kind", principal={**PRINCIPAL, "kind": "robot"})
    call_case("call_principal_scopes_str", principal={**PRINCIPAL, "scopes": "tools:execute"})
    call_case("call_principal_scopes_dup", principal={**PRINCIPAL, "scopes": ["tools:execute", "tools:execute"]})
    call_case("call_principal_scopes_dup_cross", principal={**PRINCIPAL, "scopes": [True, 1]})
    call_case("call_principal_scopes_dup_float", principal={**PRINCIPAL, "scopes": [1, 1.0]})
    call_case("call_principal_scope_bad", principal={**PRINCIPAL, "scopes": ["tools"]})
    call_case("call_principal_scope_star", principal={**PRINCIPAL, "scopes": ["*"]})
    call_case("call_principal_scope_wild", principal={**PRINCIPAL, "scopes": ["tools:*"]})
    call_case("call_principal_scope_nonstr", principal={**PRINCIPAL, "scopes": [1]})
    call_case("call_deadline_naive", deadline_at="2026-01-01T00:00:20")
    call_case("call_deadline_bad", deadline_at="tomorrow")
    call_case("call_approval_extra", approval_ref={**APPROVAL, "extra": 1})
    call_case("call_approval_bad_id", approval_ref={**APPROVAL, "approval_id": "apr_123"})
    call_case("call_approval_bad_ws", approval_ref={**APPROVAL, "workspace_id": "ws_123"})
    call_case("call_approval_bad_sha", approval_ref={**APPROVAL, "action_sha256": "A" * 64})
    call_case("call_approval_by_svc", approval_ref={**APPROVAL, "approved_by": "svc_00000000-0000-0000-0000-000000000001"})
    call_case("call_approval_bad_by", approval_ref={**APPROVAL, "approved_by": "usr_123"})
    call_case("call_approval_bad_at", approval_ref={**APPROVAL, "approved_at": "2026-01-01"})
    call_case("call_approval_bad_exp", approval_ref={**APPROVAL, "expires_at": "nope"})
    call_case("call_idem_short", idempotency_key="abc")
    call_case("call_idem_bad_char", idempotency_key="abc def ghi")
    call_case("call_idem_long", idempotency_key="a" * 129)
    call_case("call_idem_ok_128", idempotency_key="a" * 128)
    call_case("call_timeout_zero", timeout_ms=0)
    call_case("call_timeout_neg", timeout_ms=-1)
    call_case("call_timeout_bool", timeout_ms=True)
    call_case("call_timeout_float", timeout_ms=1.5)
    call_case("call_attempt_zero", attempt=0)
    call_case("call_attempt_bool", attempt=False)
    call_case("call_attempt_float", attempt=2.0)

    # ---- from_dict field shape ----
    good = base_call().to_dict()
    for case, mut in [
        ("fromdict_unknown", {**good, "bogus": 1}),
        ("fromdict_missing", {k: v for k, v in good.items() if k != "attempt"}),
        ("fromdict_both", {k: v for k, v in {**good, "zzz": 1}.items() if k != "run_id"}),
    ]:
        try:
            ToolCall.from_dict(mut)
            emit(case, {"ok": True, "input": mut})
        except ToolError as exc:
            emit(case, {**err_out(exc), "input": mut})
    try:
        ToolCall.from_dict([])
        emit("fromdict_nonobj", {"ok": True})
    except ToolError as exc:
        emit("fromdict_nonobj", err_out(exc))

    # ---- public_error projection ----
    c = base_call()
    e = ToolError("FORBIDDEN", "principal lacks a required tool scope",
                  details={"required": ["artifacts:read", "tools:execute"]})
    emit("public_error", public_error(c, e))
    emit("public_error_nodetails", public_error(c, ToolError("NOT_FOUND", "tool is not registered: x")))

    # ---- validate_arguments against REAL specs ----
    reg = ToolRegistry()

    def args_case(case, tool, arguments, version="1.0.0"):
        payload = {"tool": tool, "version": version, "args": [[k, v] for k, v in arguments.items()]}
        try:
            validate_arguments(reg.get(tool, version), arguments)
            emit(case, {**payload, "ok": True})
        except ToolError as exc:
            emit(case, {**payload, **err_out(exc)})

    args_case("args_read_ok", "read_file", {"path": "a.txt"})
    args_case("args_read_full", "read_file", {"path": "a.txt", "start": 1, "lines": 2000})
    args_case("args_read_start0", "read_file", {"path": "a.txt", "start": 0})
    args_case("args_read_lines2001", "read_file", {"path": "a.txt", "lines": 2001})
    args_case("args_read_start_float", "read_file", {"path": "a.txt", "start": 1.0})
    args_case("args_read_start_bool", "read_file", {"path": "a.txt", "start": True})
    args_case("args_read_start_str", "read_file", {"path": "a.txt", "start": "1"})
    args_case("args_read_missing", "read_file", {})
    args_case("args_read_unknown", "read_file", {"path": "a.txt", "bogus": 1})
    args_case("args_read_order1", "read_file", {"path": "a.txt", "start": 0, "lines": 9999})
    args_case("args_read_order2", "read_file", {"path": "a.txt", "lines": 9999, "start": 0})
    args_case("args_read_path_int", "read_file", {"path": 123})
    args_case("args_read_unknown_missing", "read_file", {"bogus": 1})
    args_case("args_write_missing", "write_file", {"path": "a"})
    args_case("args_write_etag_ok", "write_file", {"path": "a", "content": "x", "if_none_match": "*"})
    args_case("args_write_etag_bad", "write_file", {"path": "a", "content": "x", "if_none_match": "y"})
    args_case("args_write_etag_int", "write_file", {"path": "a", "content": "x", "if_none_match": 1})
    args_case("args_edit_v1", "edit_file", {"path": "a", "if_match": "e", "old_string": "o", "new_string": "n"})
    args_case("args_edit_legacy", "edit_file", {"path": "a", "if_match": "e", "old": "o", "new": "n"})
    args_case("args_edit_none", "edit_file", {"path": "a", "if_match": "e"})
    args_case("args_edit_v1_partial", "edit_file", {"path": "a", "if_match": "e", "old_string": "o"})
    args_case("args_edit_legacy_partial", "edit_file", {"path": "a", "if_match": "e", "old": "o"})
    args_case("args_edit_both", "edit_file", {"path": "a", "if_match": "e", "old_string": "o",
                                             "new_string": "n", "old": "o", "new": "n"})
    args_case("args_edit_short", "edit_file", {"path": "a", "if_match": "e", "old_string": "", "new_string": "n"})
    args_case("args_edit_replace_all", "edit_file", {"path": "a", "if_match": "e", "old_string": "o",
                                                     "new_string": "n", "replace_all": True})
    args_case("args_edit_replace_str", "edit_file", {"path": "a", "if_match": "e", "old_string": "o",
                                                     "new_string": "n", "replace_all": "true"})
    args_case("args_list_null", "list_dir", {"cursor": None})
    args_case("args_list_str", "list_dir", {"cursor": "x"})
    args_case("args_list_int", "list_dir", {"cursor": 1})
    args_case("args_list_max_ok", "list_dir", {"max_entries": 1000})
    args_case("args_list_max_bad", "list_dir", {"max_entries": 1001})
    args_case("args_sysinfo_ok", "system_info", {})
    args_case("args_sysinfo_unknown", "system_info", {"x": 1})
    args_case("args_shell_empty", "run_shell", {"command": ""})
    args_case("args_shell_ok", "run_shell", {"command": "ls"})
    args_case("args_memsearch_ok", "memory_search", {"query": "q", "limit": 50})
    args_case("args_memsearch_51", "memory_search", {"query": "q", "limit": 51})
    args_case("args_memsearch_0", "memory_search", {"query": "q", "limit": 0})
    args_case("args_fetch_ok", "fetch_url", {"url": "https://x", "max_chars": 100000})

    # custom specs for edges the registered schemas do not exercise
    def custom(props, required=None):
        return ToolSpec(name="custom", version="1.0.0", owner="tools", description="",
                        input_schema={"type": "object", "additionalProperties": False,
                                      "properties": props, "required": required or []},
                        output_schema={"type": "object"}, risk="read", idempotency="idempotent",
                        timeout_ms={"default": 10000, "maximum": 30000},
                        permissions={"required_scopes": [], "workspace": "none"},
                        approval="never", legacy=None)

    def custom_case(case, props, arguments):
        payload = {"props": props, "args": [[k, v] for k, v in arguments.items()]}
        try:
            validate_arguments(custom(props), arguments)
            emit(case, {**payload, "ok": True})
        except ToolError as exc:
            emit(case, {**payload, **err_out(exc)})

    custom_case("args_enum_bool_int", {"x": {"enum": [1]}}, {"x": True})
    custom_case("args_enum_int_float", {"x": {"enum": [1.0]}}, {"x": 1})
    custom_case("args_enum_float_int", {"x": {"enum": [1]}}, {"x": 1.0})
    custom_case("args_enum_bool_false", {"x": {"enum": [0]}}, {"x": False})
    custom_case("args_enum_bool_str", {"x": {"enum": ["*"]}}, {"x": True})
    custom_case("args_enum_dict", {"x": {"enum": [{"a": 1}]}}, {"x": {"a": 1}})
    custom_case("args_enum_dict_bad", {"x": {"enum": [{"a": 1}]}}, {"x": {"a": 2}})
    custom_case("args_enum_list", {"x": {"enum": [[1, 2]]}}, {"x": [1, 2]})
    custom_case("args_enum_null", {"x": {"enum": [None]}}, {"x": None})
    custom_case("args_range_float", {"x": {"minimum": 1, "maximum": 10}}, {"x": 0.5})
    custom_case("args_range_float_ok", {"x": {"minimum": 1, "maximum": 10}}, {"x": 5.5})
    custom_case("args_range_bool_skip", {"x": {"minimum": 1}}, {"x": True})
    custom_case("args_minlen_unicode", {"x": {"type": "string", "minLength": 2}}, {"x": "é"})
    custom_case("args_minlen_decomposed", {"x": {"type": "string", "minLength": 2}}, {"x": "e\u0301"})
    custom_case("args_no_type", {"x": {"minLength": 1}}, {"x": 5})
    custom_case("args_type_list", {"x": {"type": ["string", "null"]}}, {"x": None})
    custom_case("args_type_list_bad", {"x": {"type": ["string", "null"]}}, {"x": 5})
    custom_case("args_int_float_reject", {"x": {"type": "integer"}}, {"x": 5.0})
    custom_case("args_int_bool_reject", {"x": {"type": "integer"}}, {"x": True})

    # ---- registry ----
    emit("registry_names", [s.name for s in build_specs()])
    for s in build_specs():
        emit(f"spec[{s.name}]", s.to_dict())
    for case, name, version in [
        ("reg_get_ok", "read_file", "1.0.0"),
        ("reg_get_default", "read_file", None),
        ("reg_get_version_mismatch", "read_file", "1.9.9"),
        ("reg_get_major_missing", "read_file", "2.0.0"),
        ("reg_get_unknown", "nope", "1.0.0"),
        ("reg_get_bare_major", "read_file", "1"),
    ]:
        try:
            spec = reg.get(name, version) if version is not None else reg.get(name)
            emit(case, {"ok": True, "name": spec.name, "version": spec.version})
        except ToolError as exc:
            emit(case, err_out(exc))
    try:
        ToolRegistry([build_specs()[0], build_specs()[0]])
        emit("reg_duplicate", {"ok": True})
    except ValueError as exc:
        emit("reg_duplicate", {"ok": False, "kind": "ValueError", "err": str(exc)})
    s1 = build_specs()[0]
    s2 = replace(s1, version="2.0.0")
    reg2 = ToolRegistry([s1, s2])
    for case, version in [("reg_multi_ok2", "2.0.0"), ("reg_multi_mismatch2", "2.5.0"),
                          ("reg_multi_ok1", "1.0.0")]:
        try:
            spec = reg2.get("read_file", version)
            emit(case, {"ok": True, "version": spec.version})
        except ToolError as exc:
            emit(case, err_out(exc))

    # ---- service pure policy halves ----
    def raw_call(principal):
        # Bypass __post_init__ (probe-side construction, no source modification):
        # _check_scopes must be exercised with principals ToolCall would reject.
        c = object.__new__(ToolCall)
        object.__setattr__(c, "principal", principal)
        return c

    def scopes_case(case, principal, tool):
        payload = {"principal": principal, "tool": tool}
        try:
            ToolService._check_scopes(None, raw_call(principal), reg.get(tool))
            emit(case, {**payload, "ok": True})
        except ToolError as exc:
            emit(case, {**payload, **err_out(exc)})

    scopes_case("scopes_ok", PRINCIPAL, "read_file")
    scopes_case("scopes_missing_tools", {**PRINCIPAL, "scopes": ["artifacts:read"]}, "read_file")
    scopes_case("scopes_wildcard", {**PRINCIPAL, "scopes": ["tools:execute", "artifacts:*"]}, "read_file")
    scopes_case("scopes_str", {**PRINCIPAL, "scopes": "tools:execute"}, "read_file")
    scopes_case("scopes_nonstr", {**PRINCIPAL, "scopes": [1]}, "read_file")
    scopes_case("scopes_bad_kind", {**PRINCIPAL, "kind": "robot"}, "read_file")
    scopes_case("scopes_empty_id", {**PRINCIPAL, "principal_id": ""}, "read_file")
    scopes_case("scopes_shell_ok", {"principal_id": USR, "kind": "user", "scopes": ["tools:execute"]}, "run_shell")
    scopes_case("scopes_write_ok", {"principal_id": USR, "kind": "service",
                                    "scopes": ["tools:execute", "artifacts:write"]}, "write_file")

    svc = object.__new__(ToolService)  # probe-side instance; no source modification
    svc.approval_policy = None
    for tool in ["delete_path", "read_file", "write_file"]:
        emit(f"approval_required[{tool},none]",
             ToolService._approval_required(svc, base_call(), reg.get(tool)))
    svc.approval_policy = lambda call, spec: True
    emit("approval_required[write_file,true]",
         ToolService._approval_required(svc, base_call(), reg.get("write_file")))
    svc.approval_policy = lambda call, spec: False
    emit("approval_required[write_file,false]",
         ToolService._approval_required(svc, base_call(), reg.get("write_file")))
    for tool in ["read_file", "write_file", "delete_path", "run_shell", "fetch_url", "system_info"]:
        emit(f"side_effecting[{tool}]", ToolService._side_effecting(reg.get(tool)))

    # ---- router error status map (if fastapi is importable) ----
    try:
        from services.tools.router import _ERROR_STATUS
        emit("router_status", _ERROR_STATUS)
    except ImportError:
        emit("router_status", None)


if __name__ == "__main__":
    main()