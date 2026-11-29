"""Cross-language probe for internal/gatewaylogic (Go port of gateway idempotency
+ rate-limit pure logic).

Run from the repo root:  python internal/gatewaylogic/testdata/probe_gatewaylogic.py
(the committed output is probe_gatewaylogic.out.jsonl; reruns must be byte-equal)

Executes the REAL owner code on CPython 3.12.10 (win32), no source modified, no
network, no live service:
  - services/gateway/idempotency.py: fingerprint_payload (real json.dumps +
    hashlib pipeline), IdempotencyStore.begin/complete/abort with an INJECTED
    clock (the store's own `clock=` argument), replay_response /
    in_flight_response (real JSONResponse objects: status_code, decoded body,
    headers).
  - services/gateway/ratelimit.py: TokenBucket.consume with an INJECTED clock
    (the bucket's own `clock=` argument) and RateLimiter.check. RateLimiter
    constructs its buckets without passing a clock, so for the limiter cases the
    module attribute ratelimit.TokenBucket is replaced IN-MEMORY by a subclass
    that only forwards the frozen clock to the REAL TokenBucket.__init__: all
    refill/consume/limiter logic still runs unmodified.
  - services/gateway/errors.py: rate_limited / conflict (the two decisions this
    owner makes) - status/code/message/retryable/headers.

Each case prints one JSON line {"case", "out"}; the literal outputs are hardcoded
as alignment pins in internal/gatewaylogic/*_test.go. Infinity/NaN appear as the
JSON Infinity/NaN literals (Python json default), matching math.Inf/math.NaN.
"""
from __future__ import annotations

import datetime as dt
import json
import platform
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import services.gateway.ratelimit as ratelimit  # noqa: E402
from services.gateway.errors import conflict, rate_limited  # noqa: E402
from services.gateway.idempotency import (  # noqa: E402
    IdempotencyStore,
    fingerprint_payload,
    in_flight_response,
    replay_response,
)


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


class Frozen:
    """Mutable frozen clock (float seconds); t is the injected time."""

    def __init__(self, t=1000.0):
        self.t = t

    def monotonic(self):
        return self.t

    def time(self):
        return self.t


FROZEN = Frozen()
RealBucket = ratelimit.TokenBucket
RealLimiter = ratelimit.RateLimiter


class FrozenBucket(RealBucket):
    """REAL TokenBucket with only the clock injected (limiter cases)."""

    def __init__(self, capacity, refill_per_sec, *, clock=None):
        super().__init__(capacity, refill_per_sec, clock=FROZEN.monotonic)


# RateLimiter.check resolves TokenBucket from the module globals at call time.
ratelimit.TokenBucket = FrozenBucket


# ----------------------------------------------------------------- framing
RUN = "run_019b0000-0000-7000-8000-00000000000a"
REQ = "req_019b0000-0000-7000-8000-000000000002"
REQ2 = "req_ffffffff-ffff-4fff-8fff-ffffffffffff"

BODY_RUN = {
    "run_id": RUN,
    "workspace_id": "ws_019b0000-0000-7000-8000-000000000001",
    "messages": [{"role": "user", "content": "你好"}],
    "budget": {"max_tokens": 4096, "max_elapsed_ms": 60000},
    "idempotency_key": "test-run-key-0001",
    "request_id": REQ,
}


def store(ttl=10, start=1000.0):
    clock = [start]
    return IdempotencyStore(ttl_sec=ttl, clock=lambda: clock[0]), clock


def record_fields(record):
    if record is None:
        return None
    return {
        "fingerprint": record.fingerprint,
        "state": record.state,
        "status_code": record.status_code,
        "body": record.body,
        "operation_id": record.operation_id,
        "created_at": record.created_at,
        "expires_at": record.expires_at,
    }


def response_fields(response):
    body = response.body
    return {
        "status_code": response.status_code,
        "content": json.loads(body),
        "headers": dict(response.headers),
    }


SCOPE = ("usr_019b0000-0000-7000-8000-0000000000aa", "POST", "/api/v1/runs", "test-run-key-0001")


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform})

    # ---------------------------------------------------- fingerprint_payload
    emit("fp_run_body", fingerprint_payload("POST", "/api/v1/runs", body=BODY_RUN))
    emit("fp_run_body_fresh_request_id",
         fingerprint_payload("POST", "/api/v1/runs",
                             body={**BODY_RUN, "request_id": REQ2}))
    emit("fp_run_body_dict_order",
         fingerprint_payload("POST", "/api/v1/runs",
                             body={"workspace_id": BODY_RUN["workspace_id"],
                                   "run_id": BODY_RUN["run_id"],
                                   "idempotency_key": BODY_RUN["idempotency_key"],
                                   "budget": {"max_elapsed_ms": 60000, "max_tokens": 4096},
                                   "messages": BODY_RUN["messages"]}))
    emit("fp_nested_body_order",
         fingerprint_payload("POST", "/api/v1/runs",
                             body={"a": {"x": 1, "y": [{"p": 1, "q": 2}]},
                                   "b": [{"z": True}, {"w": None}]}))
    emit("fp_nested_body_order_reordered",
         fingerprint_payload("POST", "/api/v1/runs",
                             body={"b": [{"z": True}, {"w": None}],
                                   "a": {"y": [{"p": 1, "q": 2}], "x": 1}}))
    emit("fp_query_none", fingerprint_payload("POST", "/api/v1/runs", body={"a": 1}))
    emit("fp_query_empty", fingerprint_payload("POST", "/api/v1/runs", query={}, body={"a": 1}))
    emit("fp_query_values",
         fingerprint_payload("GET", "/api/v1/artifacts/{artifact_id}",
                             query={"preview": "true", "cursor": None, "limit": "10"}))
    emit("fp_list_body",
         fingerprint_payload("POST", "/api/v1/tools:execute", body=[{"a": 1}, {"request_id": REQ}]))
    emit("fp_list_body_no_request_id",
         fingerprint_payload("POST", "/api/v1/tools:execute", body=[{"a": 1}, {}]))
    emit("fp_body_none", fingerprint_payload("DELETE", "/api/v1/runs/{run_id}/cancel", body=None))
    emit("fp_body_string", fingerprint_payload("POST", "/webhook/wecom", body="raw"))
    emit("fp_body_int", fingerprint_payload("POST", "/webhook/wecom", body=42))
    emit("fp_body_float", fingerprint_payload("POST", "/webhook/wecom", body=42.0))
    emit("fp_body_bool", fingerprint_payload("POST", "/webhook/wecom", body=False))
    emit("fp_body_empty_dict", fingerprint_payload("POST", "/api/v1/runs", body={}))
    emit("fp_body_only_request_id",
         fingerprint_payload("POST", "/api/v1/runs", body={"request_id": REQ}))
    emit("fp_method_lowercase", fingerprint_payload("post", "/api/v1/runs", body={"a": 1}))
    emit("fp_method_mixedcase", fingerprint_payload("PoSt", "/api/v1/runs", body={"a": 1}))
    emit("fp_parent_run_route",
         fingerprint_payload("POST", "/api/v1/runs/{parent_run_id}/children",
                             body={"parent_run_id": RUN, "child": 1},
                             query={"note": "子 run"}))
    emit("fp_unicode_raw",
         fingerprint_payload("POST", "/api/v1/memories",
                             body={"正文": "中文 🎉", "Z": "uppercase", "é": "accent"}))
    emit("fp_key_codepoint_sort",
         fingerprint_payload("POST", "/api/v1/memories",
                             body={"a": 1, "é": 2, "Z": 3, "中": 4, "\x7f": 5, "A": 6}))
    emit("fp_control_chars",
         fingerprint_payload("POST", "/api/v1/memories",
                             body={"s": "\u0000\u0001\b\f\n\r\t\u001a\u001f\u007f"}))
    emit("fp_quote_backslash",
         fingerprint_payload("POST", "/api/v1/memories", body={"s": 'he said "hi" \\ end /'}))
    emit("fp_line_separators",
         fingerprint_payload("POST", "/api/v1/memories", body={"s": "a\u2028b\u2029c"}))
    emit("fp_numbers",
         fingerprint_payload("POST", "/api/v1/runs",
                             body={"i": 1, "f": 1.0, "zero": 0.0, "neg_zero": -0.0,
                                   "small": 0.1, "big": 1e16, "boundary15": 1e15,
                                   "tiny": 1e-5, "t4": 1e-4, "third": 1 / 3,
                                   "pi": 3.141592653589793, "neg": -123.456,
                                   "max": 1.7976931348623157e308}))
    emit("fp_int_vs_float",
         [fingerprint_payload("POST", "/api/v1/runs", body={"a": 1}),
          fingerprint_payload("POST", "/api/v1/runs", body={"a": 1.0})])
    emit("fp_special_floats",
         fingerprint_payload("POST", "/api/v1/runs",
                             body={"nan": float("nan"), "inf": float("inf"),
                                   "ninf": float("-inf")}))
    emit("fp_deep_nesting",
         fingerprint_payload("POST", "/api/v1/runs",
                             body={"l1": {"l2": {"l3": {"l4": {"l5": [{"l6": "end"}]}}}}}))

    WHEN = dt.datetime(2026, 1, 2, 3, 4, 5, 123000, tzinfo=dt.timezone.utc)
    emit("fp_default_str_datetime",
         fingerprint_payload("PUT", "/api/v1/documents/{document_id}:generate",
                             body={"when": WHEN, "n": 1}))
    emit("fp_str_datetime", str(WHEN))

    # Documented divergences: values the Go port rejects on purpose.
    emit("fp_big_int_2p70",
         fingerprint_payload("POST", "/api/v1/runs", body={"n": 2 ** 70}))
    try:
        fingerprint_payload("POST", "/api/v1/runs", body={"s": "\ud800"})
        emit("fp_lone_surrogate", "no-error")
    except UnicodeEncodeError as exc:
        emit("fp_lone_surrogate", {"type": type(exc).__name__})
    emit("fp_non_ascii_method_python",
         fingerprint_payload("ß", "/api/v1/runs", body={"a": 1}))
    emit("fp_non_ascii_method_upper", "ß".upper())

    # Python-verified repr sweep for the float formatter.
    sweep = [0.0, -0.0, 1.0, -1.0, 0.1, 1 / 3, 2 / 3, 1e-5, 1e-4, 1e-7, 1.2e-8,
             1e6, 1e15, 1e16, 1e17, 1e21, 1e22, 1e-320, 5e-324,
             1.7976931348623157e308, -1.7976931348623157e308, 123.456, -123.456,
             1.5e16, 9999999999999998.0, 1234567890123456.0, 0.0001234, 2.5, -2.5,
             3.141592653589793, 2.718281828459045, 9.999999999999999e22]
    rng = random.Random(20260102)
    sweep += [rng.uniform(-1e6, 1e6) for _ in range(12)]
    sweep += [rng.uniform(-1e-9, 1e-9) for _ in range(6)]
    emit("fp_float_sweep", [repr(v) for v in sweep])

    # -------------------------------------------------------- IdempotencyStore
    s, clock = store(ttl=10, start=1000.0)
    outcome, record = s.begin(SCOPE, "fp-A", operation_id=RUN)
    emit("id_new", {"outcome": outcome, "record": record_fields(record), "live": len(s._records)})
    s.complete(SCOPE, 202, {"run_id": RUN, "events_url": "x"})
    outcome, record = s.begin(SCOPE, "fp-A")
    emit("id_replay", {"outcome": outcome, "record": record_fields(record), "live": len(s._records)})

    s, clock = store(ttl=10, start=1000.0)
    s.begin(SCOPE, "fp-A")
    outcome, record = s.begin(SCOPE, "fp-B")
    emit("id_reused", {"outcome": outcome, "record": record_fields(record), "live": len(s._records)})

    s, clock = store(ttl=10, start=1000.0)
    s.begin(SCOPE, "fp-A", operation_id=RUN)
    outcome, record = s.begin(SCOPE, "fp-A", operation_id=RUN)
    emit("id_in_flight", {"outcome": outcome, "record": record_fields(record),
                          "live": len(s._records)})

    s, clock = store(ttl=10, start=1000.0)
    s.begin(SCOPE, "fp-A")
    s.abort(SCOPE)
    emit("id_abort_then_live", {"live": len(s._records)})
    outcome, record = s.begin(SCOPE, "fp-A")
    emit("id_abort_then_begin", {"outcome": outcome, "record": record_fields(record)})

    s, clock = store(ttl=10, start=1000.0)
    s.begin(SCOPE, "fp-A")
    s.complete(SCOPE, 202, {"run_id": RUN})
    s.abort(SCOPE)
    outcome, record = s.begin(SCOPE, "fp-A")
    emit("id_abort_keeps_complete", {"outcome": outcome, "record": record_fields(record)})

    s, clock = store(ttl=10, start=1000.0)
    s.begin(SCOPE, "fp-A")
    s.complete(SCOPE, 202, {"run_id": RUN})
    clock[0] = 1009.999
    emit("id_ttl_before_expiry", {"outcome": s.begin(SCOPE, "fp-A")[0]})
    clock[0] = 1010.0
    emit("id_ttl_at_expiry", {"outcome": s.begin(SCOPE, "fp-A")[0], "live": len(s._records)})

    s, clock = store(ttl=10, start=1000.0)
    other = ("usr_2", "POST", "/api/v1/tools:execute", "tool-key-0001")
    third = ("usr_3", "GET", "/api/v1/runs/{run_id}", "key-0000003")
    for scope in (SCOPE, other, third):
        s.begin(scope, "fp-" + scope[0])
    emit("id_purge_three_live", {"live": len(s._records)})
    clock[0] = 1010.0
    outcome, _ = s.begin(SCOPE, "fp-A")
    emit("id_purge_lazy", {"outcome": outcome, "live": len(s._records)})

    s, clock = store(ttl=10, start=1000.0)
    s.complete(("usr_9", "POST", "/api/v1/runs", "missing-0"), 200, {"a": 1})
    s.abort(("usr_9", "POST", "/api/v1/runs", "missing-0"))
    emit("id_missing_scope_noop", {"live": len(s._records)})

    s, clock = store(ttl=10, start=1000.0)
    scope_a = ("usr_1", "POST", "/api/v1/runs", "test-run-key-0001")
    scope_b = ("usr_2", "POST", "/api/v1/runs", "test-run-key-0001")
    emit("id_scope_principal_a", {"outcome": s.begin(scope_a, "fp-A")[0]})
    emit("id_scope_principal_b", {"outcome": s.begin(scope_b, "fp-A")[0],
                                  "live": len(s._records)})

    s, clock = store(ttl=10, start=1000.0)
    s.begin(SCOPE, "fp-A")
    emit("id_operation_id_none", {"record": record_fields(s._records[SCOPE])})

    s, clock = store(ttl=10, start=1000.0)
    s.begin(SCOPE, "fp-A", operation_id="")
    emit("id_operation_id_empty", {"record": record_fields(s._records[SCOPE])})

    # -------------------------------------------------- replay/in-flight shaping
    s, clock = store(ttl=10, start=1000.0)
    s.begin(SCOPE, "fp-A", operation_id=RUN)
    s.complete(SCOPE, 202, {"run_id": RUN, "events_url": "https://gw/events"})
    emit("rs_replay_dict", response_fields(replay_response(s._records[SCOPE], REQ)))

    s, clock = store(ttl=10, start=1000.0)
    s.begin(SCOPE, "fp-A")
    s.complete(SCOPE, 200, [1, 2, 3])
    emit("rs_replay_list", response_fields(replay_response(s._records[SCOPE], REQ)))

    s, clock = store(ttl=10, start=1000.0)
    s.begin(SCOPE, "fp-A")
    s.complete(SCOPE, 0, {"run_id": RUN})
    emit("rs_replay_status_zero", response_fields(replay_response(s._records[SCOPE], REQ)))

    s, clock = store(ttl=10, start=1000.0)
    s.begin(SCOPE, "fp-A")
    s.complete(SCOPE, 204, None)
    emit("rs_replay_body_none", response_fields(replay_response(s._records[SCOPE], REQ)))

    s, clock = store(ttl=10, start=1000.0)
    s.begin(SCOPE, "fp-A")
    s.complete(SCOPE, 200, {"run_id": RUN, "meta": {"nested": [1, 2]}, "replayed": False})
    emit("rs_replay_overwrites_replayed",
         response_fields(replay_response(s._records[SCOPE], REQ)))

    emit("rs_in_flight_run_id",
         response_fields(in_flight_response(RUN, REQ)))
    emit("rs_in_flight_none_id",
         response_fields(in_flight_response(None, REQ)))
    emit("rs_in_flight_empty_id",
         response_fields(in_flight_response("", REQ)))
    emit("rs_in_flight_call_field",
         response_fields(in_flight_response("call_019b0000-0000-7000-8000-00000000000c",
                                            REQ, id_field="call_id")))

    # -------------------------------------------------------------- errors.py
    for name, seconds in (("er_rate_limited_1000", 1000.0),
                          ("er_rate_limited_half", 0.5),
                          ("er_rate_limited_zero", 0.0),
                          ("er_rate_limited_negative", -5.0),
                          ("er_rate_limited_1_999", 1.999),
                          ("er_rate_limited_2_001", 2.001)):
        error = rate_limited(seconds)
        emit(name, {"status_code": error.status_code, "code": error.code,
                    "message": error.message, "retryable": error.retryable,
                    "headers": error.headers})
    conflict_error = conflict("Idempotency-Key reused with a different request",
                              code="IDEMPOTENCY_KEY_REUSED")
    emit("er_conflict_reused", {"status_code": conflict_error.status_code,
                                "code": conflict_error.code,
                                "message": conflict_error.message,
                                "retryable": conflict_error.retryable,
                                "headers": conflict_error.headers})

    retry_sweep = [0.0, 0.5, 1.0, 1.5, 1.999, 2.0, 2.001, 1000.0, -0.4, -5.0,
                   0.001, 3599.5, 86_399.0001]
    emit("er_retry_after_sweep",
         [rate_limited(v).headers["Retry-After"] for v in retry_sweep])

    # -------------------------------------------------------------- ratelimit
    def bucket(capacity, refill, t=1000.0):
        FROZEN.t = t
        return RealBucket(capacity, refill, clock=FROZEN.monotonic)

    def bucket_state(b):
        return {"capacity": b.capacity, "refill": b.refill_per_sec,
                "tokens": b._tokens, "last": b._last}

    b = bucket(2, 0.001)
    seq = [b.consume(), b.consume(), b.consume()]
    emit("rl_capacity2_exhaust", {"results": seq, "state": bucket_state(b)})

    b = bucket(1, 1.0)
    first = b.consume()
    FROZEN.t = 1001.0
    second = b.consume()
    emit("rl_refill_exact_boundary", {"results": [first, second], "state": bucket_state(b)})

    b = bucket(1, 0.4)
    first = b.consume()
    FROZEN.t = 1000.5
    second = b.consume()
    emit("rl_partial_refill", {"results": [first, second], "state": bucket_state(b)})

    b = bucket(0.5, 0.0)
    emit("rl_clamp_low", {"init": bucket_state(b), "consume": b.consume(),
                          "state": bucket_state(b)})

    b = bucket(-3, -7)
    emit("rl_clamp_negative", {"init": bucket_state(b), "consume": b.consume(),
                               "state": bucket_state(b)})

    b = bucket(float("nan"), float("nan"))
    emit("rl_nan_clamp", {"init": bucket_state(b), "consume": b.consume(),
                          "state": bucket_state(b)})

    b = bucket(float("inf"), 2.0)
    emit("rl_inf_capacity", {"init": bucket_state(b),
                             "results": [b.consume(), b.consume()],
                             "state": bucket_state(b)})

    b = bucket(1, 1.0)
    b.consume()
    FROZEN.t = 999.5
    emit("rl_clock_rewind", {"consume": b.consume(), "state": bucket_state(b)})

    b = bucket(3, 2.0)
    b.consume()
    FROZEN.t = 1100.0
    emit("rl_idle_capped_at_capacity", {"consume": b.consume(), "state": bucket_state(b)})

    b = bucket(1, 10000)
    first = b.consume()
    FROZEN.t = 1000.0001
    emit("rl_fast_refill", {"results": [first, b.consume()], "state": bucket_state(b)})

    b = bucket(1, 0.5)
    first = b.consume()
    retry = b.consume()
    FROZEN.t = 1000.0 + retry
    emit("rl_retry_boundary",
         {"first": first, "retry": retry, "after_retry": b.consume(),
          "state": bucket_state(b)})

    b = bucket(1.5, 1.0)
    emit("rl_fractional_capacity", {"results": [b.consume(), b.consume(), b.consume()],
                                    "state": bucket_state(b)})

    b = bucket(2, 0.001)
    b.consume()
    FROZEN.t = 1000.25
    b.consume()
    FROZEN.t = 1000.25
    emit("rl_same_instant", {"consume": b.consume(), "state": bucket_state(b)})

    FROZEN.t = 500.0
    limiter = RealLimiter(2, 0.001)
    emit("rl_limiter_init", {"capacity": limiter.capacity,
                             "refill": limiter.refill_per_sec,
                             "buckets": len(limiter._buckets)})
    emit("rl_limiter_p1", {"check": limiter.check("usr_1"), "buckets": len(limiter._buckets)})
    emit("rl_limiter_p1_again", {"check": limiter.check("usr_1"),
                                 "buckets": len(limiter._buckets)})
    emit("rl_limiter_p1_exhausted", {"check": limiter.check("usr_1"),
                                     "buckets": len(limiter._buckets)})
    emit("rl_limiter_p2_independent", {"check": limiter.check("usr_2"),
                                       "buckets": len(limiter._buckets)})
    FROZEN.t = 502.0
    emit("rl_limiter_refill", {"check": limiter.check("usr_1"),
                               "buckets": len(limiter._buckets)})

    FROZEN.t = 700.0
    clamped = RealLimiter(0.5, 0.0)
    emit("rl_limiter_raw_attrs", {"capacity": clamped.capacity,
                                  "refill": clamped.refill_per_sec})
    emit("rl_limiter_clamped_bucket", {"check": clamped.check("svc_x"),
                                       "bucket": bucket_state(clamped._buckets["svc_x"])})


if __name__ == "__main__":
    main()