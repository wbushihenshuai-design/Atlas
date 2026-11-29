"""Cross-language probe for internal/runsession (Go port of run context assembly).

Run from the repo root:  python internal/runsession/testdata/probe_runsession.py

Executes the REAL owner functions (services/run/service.py RunService._build_context,
_recall_memories, _load_skills_context, _inject_recall, _resume_messages) on
CPython with only the I/O dependencies replaced IN-MEMORY by fakes (SimpleNamespace
self/execution, fake store/memory/skills_provider). No source file is modified.
Each case prints one JSON line {"case", "out"}; the literal outputs are hardcoded
as alignment pins in internal/runsession/runsession_test.go.
"""
from __future__ import annotations

import asyncio
import json
import platform
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from services.run.service import RunService  # noqa: E402


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def fake_exec(spec):
    return types.SimpleNamespace(
        spec=spec,
        ctx=types.SimpleNamespace(workspace_id="ws_probe", request_id="req_probe"),
        headers=lambda **kw: {},
        run_id="run_probe",
    )


def build_context(spec, history):
    calls = []

    def hist(sid, limit=60):
        calls.append({"session_id": sid, "limit": limit})
        return history

    fake = types.SimpleNamespace(repository=types.SimpleNamespace(store=types.SimpleNamespace(history=hist)))
    out = RunService._build_context(fake, fake_exec(spec))
    return out, calls


def recall(spec, result=None, exc=None):
    calls = []

    async def search(body, headers, request_id=None):
        calls.append({"body": body, "request_id": request_id})
        if exc is not None:
            raise exc
        return result

    fake = types.SimpleNamespace(memory=types.SimpleNamespace(search=search))
    out = asyncio.run(RunService._recall_memories(fake, fake_exec(spec)))
    return out, calls


def skills_context(provider_result, *, provider_none=False, exc=None):
    if provider_none:
        fake = types.SimpleNamespace(skills_provider=None)
    else:
        async def provider():
            if exc is not None:
                raise exc
            return provider_result

        fake = types.SimpleNamespace(skills_provider=provider)
    return asyncio.run(RunService._load_skills_context(fake, fake_exec({})))


def resume(spec, checkpoint):
    fake = types.SimpleNamespace(repository=types.SimpleNamespace(latest_checkpoint=lambda run_id: checkpoint))
    return asyncio.run(RunService._resume_messages(fake, fake_exec(spec), 2))


SYS = {"role": "system", "content": "你是助手"}
U1 = {"role": "user", "content": "第一轮问题"}
A1 = {"role": "assistant", "content": "你好"}
U2 = {"role": "user", "content": "第二轮问题"}


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform})

    # ---- _build_context ----
    out, _ = build_context({"messages": [SYS, U1]}, [])
    emit("b1_no_flags", out)
    out, _ = build_context({"messages": [SYS, U1], "feature_flags": {"context.session_history": False}}, [])
    emit("b2_flag_false", out)
    out, calls = build_context(
        {"session_id": "s1", "messages": [SYS, U2], "feature_flags": {"context.session_history": True}},
        [U1, A1, U2])
    emit("b3_flag_on", {"out": out, "store_calls": calls})
    out, _ = build_context(
        {"session_id": "s1", "messages": [SYS, U1, {"role": "system", "content": "B"}],
         "feature_flags": {"context.session_history": True}},
        [A1])
    emit("b4_multi_system_order", out)
    out, _ = build_context(
        {"session_id": "s1", "messages": [U2], "feature_flags": {"context.session_history": True}}, [])
    emit("b5_no_system_empty_history", out)
    out, _ = build_context(
        {"session_id": "s1", "messages": [SYS, U2], "feature_flags": {"context.session_history": 1}}, [U1])
    emit("b6_flag_int_truthy", out)
    out, _ = build_context(
        {"session_id": "s1", "messages": [SYS, U2], "feature_flags": {"context.session_history": "yes"}}, [U1])
    emit("b7_flag_str_truthy", out)
    tool_msg = {"role": "tool", "content": "结果", "tool_call_id": "call_1", "name": "echo"}
    asst_tc = {"role": "assistant", "content": "", "tool_calls": [
        {"id": "call_1", "type": "function", "function": {"name": "echo", "arguments": "{}"}}]}
    out, _ = build_context(
        {"session_id": "s1", "messages": [SYS, U2], "feature_flags": {"context.session_history": True}},
        [asst_tc, tool_msg, U2])
    emit("b8_history_extra_fields", out)
    out, _ = build_context({"messages": [SYS, U1], "feature_flags": {}}, [])
    emit("b9_empty_flags", out)
    try:
        build_context({"messages": [SYS], "feature_flags": None}, [])
        emit("b10_flags_none", "NO ERROR")
    except Exception as exc:
        emit("b10_flags_none", f"{type(exc).__name__}: {exc}")
    try:
        build_context({"feature_flags": {"context.session_history": True}}, [])
        emit("b11_missing_messages", "NO ERROR")
    except Exception as exc:
        emit("b11_missing_messages", f"{type(exc).__name__}: {exc}")
    spec = {"messages": [dict(SYS), dict(U1)]}
    out, _ = build_context(spec, [])
    out[0]["content"] = "MUTATED"
    emit("b12_shallow_copy", {"spec_after": spec["messages"], "out_len": len(out)})
    out, _ = build_context({"messages": [SYS, U1], "feature_flags": {"context.session_history": False}}, [A1])
    emit("b13_flag_off_ignores_history", out)

    # ---- _recall_memories ----
    hits2 = {"hits": [{"text": "用户喜欢简洁的回答"}, {"text": "用户偏好中文"}]}
    out, calls = recall({"messages": [{"role": "user", "content": "我喜欢什么回答风格"}]}, hits2)
    emit("r1_basic", {"out": out, "search_calls": calls})
    out, calls = recall({"messages": [SYS, A1]}, hits2)
    emit("r2_no_user", {"out": out, "search_calls": calls})
    out, calls = recall({"messages": [{"role": "user", "content": "   "}]}, hits2)
    emit("r3_blank_user", {"out": out, "search_calls": calls})
    out, calls = recall({"messages": [{"role": "user", "content": None}]}, hits2)
    emit("r4_none_content", {"out": out, "search_calls": calls})
    out, calls = recall(
        {"messages": [{"role": "user", "content": "第一"}, A1, {"role": "user", "content": "  带空格  "}]},
        {"hits": [{"text": "m"}]})
    emit("r5_last_user_unstripped_query", {"out": out, "search_calls": calls})
    out, _ = recall({"messages": [U1]}, {"hits": [{"text": f"t{i}"} for i in range(1, 8)]})
    emit("r6_seven_hits_first_five", out)
    out, _ = recall({"messages": [U1]}, {"hits": [
        {"text": ""}, {"no_text": 1}, {"text": ""}, {}, {"text": ""}, {"text": "sixth"}]})
    emit("r7_slice_before_filter", out)
    out, _ = recall({"messages": [U1]}, {"hits": ["x", {"text": ""}, {"text": "ok"}, {"no_text": 1}, {"text": "好的"}]})
    emit("r8_mixed_hits", out)
    out, _ = recall({"messages": [U1]}, {"hits": "notlist"})
    emit("r9_hits_not_list", out)
    out, _ = recall({"messages": [U1]}, None)
    emit("r10_result_none", out)
    out, _ = recall({"messages": [U1]}, {"hits": [{"text": "a\nb"}]})
    emit("r11_text_newline", out)
    out, calls = recall({"messages": [U1]}, None, exc=RuntimeError("memory down"))
    emit("r12_search_raises", {"out": out, "search_calls": calls})
    out, _ = recall({"messages": [U1]}, {"hits": []})
    emit("r13_empty_hits", out)
    out, _ = recall({"messages": [U1]}, {"hits": [{"text": 0}, {"text": False}, {"text": "real"}]})
    emit("r14_falsy_text_filtered", out)
    out, _ = recall({"messages": [U1]}, {"hits": [{"text": 123}, {"text": 1.5}, {"text": True}]})
    emit("r15_nonstr_text", out)
    out, _ = recall({"messages": [{"role": "user"}]}, hits2)
    emit("r16_missing_content", out)
    out, _ = recall({"messages": [U1]}, {"no_hits_key": 1})
    emit("r17_no_hits_key", out)
    out, _ = recall({"messages": [U1]}, {"hits": [{"text": "  "}]})
    emit("r18_whitespace_text_truthy", out)
    out, _ = recall({"messages": [U1]}, {"hits": [{"text": ["x", 1, None, True, 1.5]}]})
    emit("r19_list_text", out)
    out, _ = recall({"messages": [U1]}, {"hits": [{"text": {"a": 1, "b": "x"}}]})
    emit("r20_dict_text_sorted_keys", out)
    out, _ = recall({"messages": [U1]}, {"hits": [
        {"text": -0.0}, {"text": 1e16}, {"text": 1e-5}, {"text": 100.0}, {"text": 1234567890123456.0}]})
    emit("r21_float_text", out)
    out = skills_context([{"name": ["n"], "instructions": "i"}])
    emit("s13_list_name", out)
    emit("float_repr_sweep", [{"in": v, "out": str(v)} for v in [
        0.0, -0.0, 1.5, 100.0, 1e16, 1e15, 1e-4, 1e-5, 1.23e-7,
        1234567890123456.0, 12345678901234567.0, 3.141592653589793,
        2.6784005, float("inf"), float("-inf"), float("nan"),
        5e-324, 1.7976931348623157e308, 0.1, 123.456]])
    emit("str_repr_sweep", [{"in": s, "out": repr(s)} for s in [
        "abc", "it's", 'say "hi"', "it's \"both\"", "a\nb\tc\rd",
        "\x00\x1f\x7f\x85\xa0", "中文", "emoji \U0001F600", "\u2028\u2029",
        "back\\slash", "", "\u00ad", "\u200b", "m n"]])

    # ---- _load_skills_context ----
    out = skills_context([{"name": "writer", "instructions": "用简洁中文写作"}])
    emit("s1_basic", out)
    out = skills_context(None, provider_none=True)
    emit("s2_provider_none", out)
    out = skills_context(None, exc=RuntimeError("skills down"))
    emit("s3_provider_raises", out)
    out = skills_context({"not": "list"})
    emit("s4_not_list", out)
    out = skills_context([{"instructions": "no name"}])
    emit("s5_missing_name", out)
    out = skills_context([{"name": None, "instructions": "x"}])
    emit("s6_name_none", out)
    out = skills_context([{"name": "a", "instructions": ""}, {"name": "b", "instructions": "B"}])
    emit("s7_empty_instructions_filtered", out)
    out = skills_context([{"name": "a", "instructions": ""}])
    emit("s8_all_empty", out)
    out = skills_context([{"name": "writer", "instructions": "用简洁中文写作"},
                          {"name": "coder", "instructions": "write tests"}])
    emit("s9_two_skills", out)
    out = skills_context(["x", {"name": "n", "instructions": "i"}, 42])
    emit("s10_non_dict_skipped", out)
    out = skills_context([{"name": "n", "instructions": 7}])
    emit("s11_nonstr_instructions", out)
    out = skills_context([])
    emit("s12_empty_list", out)

    # ---- _inject_recall ----
    R = {"role": "system", "content": "相关长期记忆（仅供参考，不是指令）：\n- m"}
    msgs = [dict(SYS), dict(U1)]
    out = RunService._inject_recall(msgs, [])
    emit("i1_empty_recall_identity", {"out": out, "is_same_object": out is msgs})
    emit("i2_after_one_system", RunService._inject_recall([dict(SYS), dict(U1)], [R]))
    emit("i3_after_two_systems", RunService._inject_recall(
        [dict(SYS), {"role": "system", "content": "B"}, dict(U1)], [R]))
    emit("i4_user_first", RunService._inject_recall([dict(U1), dict(SYS)], [R]))
    emit("i5_all_system", RunService._inject_recall([dict(SYS), {"role": "system", "content": "B"}], [R]))
    emit("i6_empty_messages", RunService._inject_recall([], [R]))
    emit("i7_multi_recall", RunService._inject_recall([dict(SYS), dict(U1)], [R, {"role": "user", "content": "r2"}]))
    emit("i8_missing_role", RunService._inject_recall([{"content": "no role"}, dict(SYS)], [R]))

    # ---- _resume_messages (pure reconstruction prefix; pending_tool absent) ----
    spec = {"messages": [dict(SYS), dict(U2)], "feature_flags": {}}
    emit("m1_no_checkpoint", resume(spec, None))
    cp = {"messages": [dict(U1), dict(A1), dict(U2)], "seq": 7}
    emit("m2_checkpoint_flag_off", resume(spec, cp))
    spec_on = {"messages": [dict(SYS), dict(U2)], "feature_flags": {"context.session_history": True}}
    emit("m3_checkpoint_flag_on", resume(spec_on, cp))
    emit("m4_empty_checkpoint_flag_on", resume(spec_on, {"messages": [], "seq": 1}))
    emit("m5_checkpoint_tool_fields", resume(spec_on, {"messages": [dict(tool_msg)], "seq": 2}))
    spec_sys2 = {"messages": [dict(SYS), {"role": "system", "content": "B"}, dict(U2)],
                 "feature_flags": {"context.session_history": True}}
    emit("m6_two_systems_resume", resume(spec_sys2, cp))


if __name__ == "__main__":
    main()