"""Cross-language probe for internal/modelroute (Go port of model selection logic).

Run from the repo root:  python internal/modelroute/testdata/probe_modelroute.py

Executes the REAL owner code:
  - services/model/service.py create_app stream endpoint (per-request model /
    reasoning_effort override, messages/tools `or []`, float(temperature)) via
    create_app(gateway=RecordingGateway(), provider=BASE) and calling the route's
    endpoint coroutine directly (in-process ASGI; no network, no live service).
  - services/model/gateway.py ModelGateway.stream_chat payload/url/headers with
    stream_chat_completions replaced IN-MEMORY by a capturing async generator
    (module attribute substitution inside this probe only; no source modified).

Each case prints one JSON line {"case", "out"}; the literal outputs are hardcoded
as alignment pins in internal/modelroute/modelroute_test.go. Infinity/NaN appear
as JSON Infinity/NaN literals (Python json default) and map to math.Inf/NaN pins.
"""
from __future__ import annotations

import asyncio
import json
import platform
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import services.model.gateway as gw  # noqa: E402
from services.model.gateway import ModelGateway, ProviderConfig  # noqa: E402
from services.model.service import create_app  # noqa: E402

BASE = ProviderConfig(provider_id="prov_base", base_url="http://127.0.0.1:9/v1",
                      model="base-model", api_key="sk-base",
                      reasoning_effort="medium", timeout_sec=123.0)


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def config_dict(c):
    return {"provider_id": c.provider_id, "base_url": c.base_url, "model": c.model,
            "api_key": c.api_key, "reasoning_effort": c.reasoning_effort,
            "timeout_sec": c.timeout_sec}


class RecordingGateway:
    def __init__(self):
        self.calls = []

    async def stream_chat(self, config, messages, tools, *, temperature=0.3):
        self.calls.append({"config": config_dict(config), "messages": messages,
                           "tools": tools, "temperature": temperature})
        yield {"type": "finish", "reason": "stop"}


def stream_case(body, base=BASE):
    rec = RecordingGateway()
    app = create_app(gateway=rec, provider=base)
    route = next(r for r in app.routes if getattr(r, "path", None) == "/api/v1/chat/stream")

    async def drive():
        resp = await route.endpoint(body)
        async for _ in resp.body_iterator:
            pass

    try:
        asyncio.run(drive())
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    return rec.calls[0]


def payload_case(config, messages, tools, temperature=0.3, explicit_temp=False):
    captured = {}

    async def fake_stream(client, url, payload, headers):
        captured.update(url=url, payload=payload, headers=headers,
                        messages_is_same=payload["messages"] is messages,
                        tools_is_same=payload["tools"] is tools)
        return
        yield {}  # noqa: unreachable - makes this an async generator

    original = gw.stream_chat_completions
    gw.stream_chat_completions = fake_stream
    try:
        gateway = ModelGateway(client=object())  # injected client: no httpx I/O
        if explicit_temp:
            async def drive():
                async for _ in gateway.stream_chat(config, messages, tools, temperature=temperature):
                    pass
        else:
            async def drive():
                async for _ in gateway.stream_chat(config, messages, tools):
                    pass
        asyncio.run(drive())
    finally:
        gw.stream_chat_completions = original
    return captured


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform})

    # ---- stream endpoint override decision + input extraction ----
    emit("e1_empty_body", stream_case({}))
    emit("e2_model_strip", stream_case({"model": "  other-model  "}))
    emit("e3_model_blank", stream_case({"model": "   "}))
    emit("e4_model_empty", stream_case({"model": ""}))
    emit("e5_model_none", stream_case({"model": None}))
    emit("e6_model_int", stream_case({"model": 123}))
    emit("e7_model_list", stream_case({"model": ["x"]}))
    emit("e8_reasoning_strip", stream_case({"reasoning_effort": " high "}))
    emit("e9_reasoning_blank", stream_case({"reasoning_effort": "\t\n"}))
    emit("e10_reasoning_none", stream_case({"reasoning_effort": None}))
    emit("e11_reasoning_int", stream_case({"reasoning_effort": 5}))
    emit("e12_both", stream_case({"model": "m2", "reasoning_effort": "low"}))
    emit("e13_base_reasoning_none", stream_case({}, base=__import__("dataclasses").replace(BASE, reasoning_effort=None)))
    emit("e14_none_to_high", stream_case({"reasoning_effort": "high"},
                                         base=__import__("dataclasses").replace(BASE, reasoning_effort=None)))
    emit("e15_temp_float", stream_case({"temperature": 0.9}))
    emit("e16_temp_str", stream_case({"temperature": "0.75"}))
    emit("e17_temp_zero", stream_case({"temperature": 0}))
    emit("e18_temp_false", stream_case({"temperature": False}))
    emit("e19_temp_true", stream_case({"temperature": True}))
    emit("e20_temp_none", stream_case({"temperature": None}))
    emit("e21_temp_bad_str", stream_case({"temperature": "abc"}))
    emit("e22_temp_list", stream_case({"temperature": []}))
    emit("e23_temp_whitespace", stream_case({"temperature": " 0.5 "}))
    emit("e24_temp_underscore", stream_case({"temperature": "1_0.5"}))
    emit("e25_temp_overflow", stream_case({"temperature": "1e999"}))
    emit("e26_temp_underflow", stream_case({"temperature": "1e-999"}))
    emit("e27_temp_hex", stream_case({"temperature": "0x10"}))
    emit("e28_temp_double_underscore", stream_case({"temperature": "1__0"}))
    emit("e29_temp_leading_underscore", stream_case({"temperature": "_1"}))
    emit("e30_temp_trailing_underscore", stream_case({"temperature": "1_"}))
    emit("e31_temp_infinity", stream_case({"temperature": "infinity"}))
    emit("e32_temp_neg_inf", stream_case({"temperature": "-INF"}))
    emit("e33_temp_nan", stream_case({"temperature": "nan"}))
    emit("e34_none_messages_tools", stream_case({"messages": None, "tools": None}))
    emit("e35_messages_tools_passthrough", stream_case(
        {"messages": [{"role": "user", "content": "hi"}], "tools": [{"type": "function"}]}))
    emit("e36_messages_truthy_str", stream_case({"messages": "abc"}))
    emit("e37_empty_dict_falsy", stream_case({"messages": {}, "tools": {}}))
    emit("e38_messages_truthy_dict", stream_case({"messages": {"a": 1}}))
    emit("e39_temp_fullwidth", stream_case({"temperature": "\uff11.\uff15"}))
    emit("e40_model_sep_strip", stream_case({"model": "\x1cm\x1f"}))
    emit("e41_temp_dict", stream_case({"temperature": {}}))
    emit("e42_temp_empty_str", stream_case({"temperature": ""}))
    emit("e43_temp_dot_five", stream_case({"temperature": ".5"}))
    emit("e44_temp_five_dot", stream_case({"temperature": "5."}))
    emit("e45_temp_exp_underscore", stream_case({"temperature": "1e1_0"}))
    emit("e46_temp_underscore_before_dot", stream_case({"temperature": "1_.5"}))
    emit("e47_temp_underscore_after_dot", stream_case({"temperature": "1._5"}))
    emit("e48_temp_inner_space", stream_case({"temperature": "1 2"}))
    emit("e49_temp_nel_strip", stream_case({"temperature": "\x850.5\xa0"}))
    emit("e50_temp_plus", stream_case({"temperature": "+0.25"}))
    emit("e51_temp_quote_repr", stream_case({"temperature": "ab'c"}))
    emit("e52_temp_dquote_repr", stream_case({"temperature": 'say "hi"'}))
    emit("e53_temp_blank_str", stream_case({"temperature": "  "}))
    emit("e54_temp_fullwidth_underscore", stream_case({"temperature": "\uff11_\uff10"}))
    emit("e55_temp_superscript", stream_case({"temperature": "\u00b2"}))
    emit("e56_temp_neg_zero", stream_case({"temperature": "-0.0"}))
    emit("e57_temp_nan_sign", stream_case({"temperature": "-nan"}))
    emit("e58_temp_dot_only", stream_case({"temperature": "."}))
    emit("e59_temp_exp_no_digits", stream_case({"temperature": "1e"}))
    emit("e60_temp_unicode_space", stream_case({"temperature": "\u20030.5\u3000"}))
    emit("e61_full_pipeline", stream_case({
        "model": "  other-model  ", "reasoning_effort": " low ",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {"name": "echo"}}],
        "temperature": "0.75"}))

    # ---- ModelGateway.stream_chat payload / url / headers ----
    msgs = [{"role": "user", "content": "hi"}]
    tools = [{"type": "function", "function": {"name": "echo"}}]
    emit("p1_default", payload_case(BASE, msgs, tools))
    emit("p2_reasoning_none", payload_case(__import__("dataclasses").replace(BASE, reasoning_effort=None), msgs, tools))
    emit("p3_reasoning_empty", payload_case(__import__("dataclasses").replace(BASE, reasoning_effort=""), msgs, tools))
    emit("p4_url_rstrip", payload_case(__import__("dataclasses").replace(BASE, base_url="http://x/v1///"), msgs, tools))
    emit("p5_no_api_key", payload_case(__import__("dataclasses").replace(BASE, api_key=""), msgs, tools))
    emit("p6_temp_zero", payload_case(BASE, msgs, tools, temperature=0.0, explicit_temp=True))
    emit("p7_empty_base_url", payload_case(__import__("dataclasses").replace(BASE, base_url=""), msgs, tools))
    emit("p8_temp_1_5_low", payload_case(__import__("dataclasses").replace(BASE, reasoning_effort="low"),
                                        msgs, tools, temperature=1.5, explicit_temp=True))
    emit("p9_empty_messages_tools", payload_case(BASE, [], []))

    # ---- str.strip() sweep for the override decision ----
    sweep = ["  m  ", "\t\nm\r\v\f", "\x1cm\x1f", "\x85m\xa0", "\u2003m\u3000",
             "\u2028m\u2029", "\x1bm\x1b", "m", "", "   ", "\u00a0", "m n",
             "\u1680m\u202f", "\u200bm", "ｍ"]
    emit("strip_sweep", [{"in": s, "out": s.strip()} for s in sweep])


if __name__ == "__main__":
    main()