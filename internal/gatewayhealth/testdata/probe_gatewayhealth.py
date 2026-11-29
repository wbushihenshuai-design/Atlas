"""Cross-language probe for internal/gatewayhealth (gateway health/ready aggregation).

Run from the repo root:

    python internal/gatewayhealth/testdata/probe_gatewayhealth.py \
        > internal/gatewayhealth/testdata/probe_gatewayhealth.out.jsonl

Executes the REAL owner code in services/gateway/health.py — no source file is
modified and nothing outside internal/ is written:

  - ``_probe`` (the private coroutine behind check_upstreams) with a real
    httpx.AsyncClient over ``httpx.MockTransport`` and a SCRIPTED
    ``time.monotonic`` (module-attribute substitution), so the latency
    arithmetic ``round((monotonic() - started) * 1000, 2)`` and the legacy
    ``404 -> /status`` fallback decision are driven deterministically. The
    fallback's remaining budget is observable as the second request's
    ``extensions["timeout"]["connect"]``;
  - ``check_upstreams`` end to end (real ``GatewayConfig.upstreams()`` order,
    empty-upstreams short circuit, per-probe client + transport_factory, asyncio
    gather) plus its request log;
  - ``ready_payload`` / ``status_payload`` status aggregation with ``utc_now_iso``
    frozen to 2026-01-02T03:04:05Z;
  - ``utc_now_iso`` itself (a fixed ``datetime`` subclass replaces the module's
    ``datetime`` binding, so the real strftime runs);
  - the <= 500ms budget arithmetic ``ready_timeout_ms / 1000.0`` and the
    service.py ``503 if payload["status"] == "not_ready" else 200`` mapping;
  - ``dict(results)``'s duplicate-name semantics (the exact expression
    check_upstreams evaluates).

No socket is opened (MockTransport only), no wall clock is read, no uuid/env is
used; two consecutive runs are byte-identical.

Each case prints one JSON line {"case", "out"}; the literal outputs are the
alignment pins hardcoded in internal/gatewayhealth/*_test.go (generated into
pins_test.go by testdata/gen_test_pins.py). Order-sensitive payloads are emitted
as the exact response bytes
``json.dumps(..., ensure_ascii=False, separators=(",", ":"))``, which is what the
Go side renders with runevents.EncodeJSON.
"""
from __future__ import annotations

import asyncio
import json
import random
import sys
import types
from datetime import datetime as datetime_mod
from datetime import timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

import services.gateway.health as health_mod  # noqa: E402
from services.gateway.config import GatewayConfig  # noqa: E402
from services.gateway.health import (  # noqa: E402
    LEGACY_UPSTREAM_NAME,
    _probe,
    check_upstreams,
    ready_payload,
    status_payload,
)

FROZEN_ISO = "2026-01-02T03:04:05Z"
REAL_UTC_NOW_ISO = health_mod.utc_now_iso


class Clock:
    """Scripted time.monotonic(); raises when the probe reads more than scripted."""

    def __init__(self):
        self.values = []
        self.calls = 0

    def set(self, *values):
        self.values = list(values)
        self.calls = 0
        return self

    def monotonic(self):
        if self.calls >= len(self.values):
            raise AssertionError(
                f"monotonic() called {self.calls + 1}x, only {len(self.values)} scripted")
        value = self.values[self.calls]
        self.calls += 1
        return value


clock = Clock()
health_mod.time = types.SimpleNamespace(monotonic=clock.monotonic)
health_mod.utc_now_iso = lambda: FROZEN_ISO


def dump(value):
    """The frozen response bytes: ensure_ascii=False, compact separators."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False, sort_keys=True))


def route_handler(routes, log=None, base_url=None):
    """MockTransport handler over {path: status_code | exception instance}."""
    requests = [] if log is None else log

    async def handler(request):
        timeout = request.extensions.get("timeout") or {}
        requests.append({"url": base_url, "path": request.url.path,
                         "connect": timeout.get("connect"), "read": timeout.get("read")})
        outcome = routes.get(request.url.path)
        if isinstance(outcome, Exception):
            raise outcome
        return httpx.Response(200 if outcome is None else outcome)

    return handler, requests


def make_client(routes, base_url=None):
    handler, requests = route_handler(routes, base_url=base_url)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), requests


def run_probe(name, url, timeout_sec, routes, readings):
    """Drive the real _probe once with a scripted clock.

    Returns (result, failure, requests, monotonic_calls).
    """
    clock.set(*readings)
    client, requests = make_client(routes)
    calls = 0

    async def run():
        nonlocal calls
        try:
            return await _probe(client, name, url, timeout_sec)
        finally:
            calls = clock.calls
            await client.aclose()

    try:
        result = asyncio.run(run())
        return result, None, requests, calls
    except Exception as exc:  # noqa: BLE001 - failures are recorded as data
        return None, {"raised": type(exc).__name__, "message": str(exc)}, requests, clock.calls


# ------------------------------------------------------------------- latency
# Curated deltas in SECONDS (the probe measures `now - started`), including exact
# binary ties (0.000125 -> 0.125ms, 0.000375 -> 0.375ms), ties that are really
# below/above the decimal midpoint, negative clock anomalies and the 500ms edge.
DELTAS = [
    0.0, 0.000001, 0.000125, 0.000375, 0.000499999, 0.0005, 0.000504, 0.000505,
    0.001, 0.00805, 0.009995, 0.009999999, 0.0123456789, 0.1, 0.123456789,
    0.499999999, 0.5, 0.5000000009, 0.9999, 1.0, 12.3456789, 499.9999, 500.0,
    -1e-9, -0.000125, -0.0005, -0.49, -12.345, 1e-12,
]


def case_latency_deltas():
    latencies = []
    for delta in DELTAS:
        result, failure, requests, calls = run_probe(
            "run", "http://run.local", 0.5, {"/health/live": 200}, (1000.0, 1000.0 + delta))
        assert failure is None, (delta, failure)
        assert calls == 2, (delta, calls, requests)
        latencies.append(result[1]["latency_ms"])
    emit("latency_deltas", {"deltas": DELTAS, "latencies": latencies})


def case_latency_sweep():
    generator = random.Random(20260102)
    deltas = [generator.uniform(-1.0, 600.0) for _ in range(200)]
    latencies = []
    for delta in deltas:
        result, failure, _, _ = run_probe(
            "model", "http://model.local", 0.5, {"/health/live": 200}, (17.25, 17.25 + delta))
        assert failure is None
        latencies.append(result[1]["latency_ms"])
    emit("latency_sweep", {"deltas": deltas, "latencies": latencies})


# -------------------------------------------------------------- status mapping
PROBE_SCENARIOS = {
    # label: (upstream name, routed status/exception, scripted readings)
    "ok_200": ("run", 200, (5.0, 5.012345)),
    "created_201": ("run", 201, (5.0, 5.004)),
    "no_content_204": ("run", 204, (5.0, 5.0)),
    "not_found_v1": ("run", 404, (5.0, 5.25)),
    "server_error_500": ("run", 500, (5.0, 5.4999)),
    "redirect_307": ("model", 307, (5.0, 5.0001)),
    "connect_error": ("run", httpx.ConnectError("refused"), (5.0, 5.1)),
    "read_timeout": ("run", httpx.ReadTimeout("slow"), (5.0, 5.3)),
    "connect_timeout": ("run", httpx.ConnectTimeout("slow"), (5.0, 5.2)),
    "asyncio_timeout": ("run", asyncio.TimeoutError(), (5.0, 5.4)),
    "pool_timeout": ("run", httpx.PoolTimeout("busy"), (5.0, 5.05)),
    "write_error": ("run", httpx.WriteError("gone"), (5.0, 5.0)),
}


def case_probe_results():
    out = {}
    for label, (name, outcome, readings) in PROBE_SCENARIOS.items():
        routes = {"/health/live": outcome}
        result, failure, requests, calls = run_probe(name, "http://up.local", 0.5, routes, readings)
        out[label] = {
            "failure": failure,
            "check": None if result is None else dump(result[1]),
            "name": None if result is None else result[0],
            "requests": [request["path"] for request in requests],
            "calls": calls,
        }
    emit("probe_results", out)


def case_probe_non_http_exception():
    """A non-httpx exception escapes _probe (and therefore gather/check_upstreams)."""
    clock.set(5.0)
    client, requests = make_client({"/health/live": RuntimeError("unexpected")})
    calls = 0

    async def run():
        nonlocal calls
        try:
            return await _probe(client, "run", "http://up.local", 0.5)
        finally:
            calls = clock.calls
            await client.aclose()

    kind = message = None
    try:
        asyncio.run(run())
    except Exception as exc:  # noqa: BLE001
        kind, message = type(exc).__name__, str(exc)
    emit("probe_non_http_exception", {
        "raised": kind, "message": message,
        "requests": [request["path"] for request in requests], "calls": calls,
    })


# ------------------------------------------------------------ legacy fallback
def case_legacy_fallback():
    scenarios = {
        # remaining = (started + timeout) - now; the gate is a STRICT > 0.01 on the
        # float subtraction, so 10.5-10.49 is 0.009999999999999787 (no fallback)
        # while 10.5-10.489 is 0.010999999999999232 (fallback).
        "legacy_404_fallback_ok": ("legacy", 0.5, {"/health/live": 404, "/status": 200},
                                   (10.0, 10.489, 10.6)),
        "legacy_404_fallback_status_404": ("legacy", 0.5, {"/health/live": 404, "/status": 404},
                                           (10.0, 10.489, 10.6)),
        "legacy_404_fallback_status_500": ("legacy", 0.5, {"/health/live": 404, "/status": 500},
                                           (10.0, 10.489, 10.6)),
        "legacy_404_fallback_connect_error": ("legacy", 0.5,
                                              {"/health/live": 404,
                                               "/status": httpx.ConnectError("refused")},
                                              (10.0, 10.489, 10.6)),
        "legacy_404_no_budget_exact_boundary": ("legacy", 0.5,
                                                {"/health/live": 404, "/status": 200},
                                                (10.0, 10.49, 10.6)),
        "legacy_404_no_budget_past_deadline": ("legacy", 0.5,
                                               {"/health/live": 404, "/status": 200},
                                               (10.0, 10.51, 10.6)),
        "legacy_404_zero_timeout": ("legacy", 0.0, {"/health/live": 404, "/status": 200},
                                    (10.0, 10.0, 10.0)),
        "v1_404_no_fallback": ("run", 0.5, {"/health/live": 404, "/status": 200},
                               (10.0, 10.2, 10.3)),
        "case_sensitive_name": ("Legacy", 0.5, {"/health/live": 404, "/status": 200},
                                (10.0, 10.2, 10.3)),
        "legacy_200_no_fallback": ("legacy", 0.5, {"/health/live": 200, "/status": 200},
                                   (10.0, 10.2, 10.3)),
        "legacy_non_404_no_fallback": ("legacy", 0.5, {"/health/live": 502, "/status": 200},
                                       (10.0, 10.2, 10.3)),
    }
    out = {}
    for label, (name, timeout_sec, routes, readings) in scenarios.items():
        result, failure, requests, calls = run_probe(name, "http://up.local", timeout_sec, routes, readings)
        out[label] = {
            "failure": failure,
            "check": None if result is None else dump(result[1]),
            "requests": requests,
            "calls": calls,
            "remaining": (10.0 + timeout_sec) - readings[1] if len(readings) > 1 else None,
        }
    emit("legacy_fallback", out)
    assert LEGACY_UPSTREAM_NAME == "legacy"


# ---------------------------------------------------------- ready aggregation
def probe_checks():
    """Real _probe outputs, one per shape, used as ready/status inputs."""
    ok_check = run_probe("legacy", "http://legacy.local", 0.5, {"/health/live": 200},
                         (1.0, 1.012345))[0][1]
    error_check = run_probe("run", "http://run.local", 0.5, {"/health/live": 500},
                            (2.0, 2.25))[0][1]
    timeout_check = run_probe("model", "http://model.local", 0.5,
                              {"/health/live": httpx.ReadTimeout("t")}, (3.0, 3.5))[0][1]
    return ok_check, error_check, timeout_check


def case_ready():
    ok_check, error_check, timeout_check = probe_checks()
    scenarios = {
        "ok_all": ({"legacy": ok_check, "run": ok_check}, None),
        "ok_single": ({"run": ok_check}, None),
        "degraded_mixed": ({"legacy": ok_check, "run": ok_check, "model": error_check}, None),
        "not_ready_all": ({"legacy": error_check, "run": timeout_check}, None),
        "not_ready_single": ({"model": timeout_check}, None),
        "empty_checks": ({}, None),
        "empty_checks_config_error": ({}, "invalid gateway configuration"),
        "checks_discarded_on_config_error": ({"legacy": ok_check}, "bad config: rate_capacity"),
        "status_order_preserved": ({"model": ok_check, "legacy": ok_check, "run": error_check}, None),
    }
    out = {}
    for label, (checks, config_error) in scenarios.items():
        payload = ready_payload(None, checks, config_error)
        out[label] = {
            "payload": dump(payload),
            "status_code": 503 if payload["status"] == "not_ready" else 200,
            "checks_is_input": payload["checks"] is checks,
        }
    emit("ready", out)


def case_status():
    ok_check, error_check, timeout_check = probe_checks()
    cfg = GatewayConfig(
        legacy_url="http://legacy.local/", run_url="http://run.local", model_url="http://model.local",
        tools_url="http://tools.local", memory_url="http://memory.local",
        artifacts_url="http://artifacts.local", skills_url="http://skills.local",
        voice_url="http://voice.local", replay_window_seconds=3600, replay_capacity=10000,
    )
    scenarios = {
        "ok_all": {"legacy": ok_check, "run": ok_check, "model": ok_check},
        "degraded_mixed": {"legacy": ok_check, "run": error_check},
        "degraded_all": {"legacy": timeout_check, "run": error_check},
        "empty": {},
    }
    out = {}
    for label, checks in scenarios.items():
        out[label] = {"payload": dump(status_payload(cfg, checks))}
    emit("status", out)


# ------------------------------------------------------------------- timestamp
class FixedDatetime(datetime_mod):
    fixed = None

    @classmethod
    def now(cls, tz=None):
        return cls.fixed


def case_time():
    real = health_mod.datetime
    values = [
        datetime_mod(2026, 1, 2, 3, 4, 5, 678901, tzinfo=timezone.utc),
        datetime_mod(2024, 2, 29, 23, 59, 59, 999999, tzinfo=timezone.utc),
        datetime_mod(2026, 12, 31, 0, 0, 0, tzinfo=timezone.utc),
        datetime_mod(1970, 1, 1, 0, 0, 0, tzinfo=timezone.utc),
        datetime_mod(2000, 1, 1, 0, 0, 0, 1, tzinfo=timezone.utc),
        datetime_mod(9999, 12, 31, 23, 59, 59, 500000, tzinfo=timezone.utc),
        datetime_mod(5, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
    ]
    out = []
    try:
        for value in values:
            FixedDatetime.fixed = value
            health_mod.datetime = FixedDatetime
            out.append({"spec": value.isoformat(), "iso": REAL_UTC_NOW_ISO()})
    finally:
        health_mod.datetime = real
    emit("time", out)


# --------------------------------------------------------------- config/plan
FULL_CONFIG_KWARGS = dict(
    legacy_url="http://127.0.0.1:8100/", run_url="http://127.0.0.1:8102",
    model_url="http://127.0.0.1:8111", tools_url="http://127.0.0.1:8103",
    memory_url="http://127.0.0.1:8104", artifacts_url="http://127.0.0.1:8105/",
    skills_url="http://skills.local", voice_url="http://voice.local",
    employees_url="http://employees.local",
)


def case_upstreams_plan():
    full = GatewayConfig(**FULL_CONFIG_KWARGS)
    empty = GatewayConfig(
        legacy_url="", run_url="", model_url="", tools_url="", memory_url="",
        artifacts_url="", skills_url="", voice_url="", employees_url="",
    )
    emit("upstreams_plan", {
        "full_upstreams": list(full.upstreams().items()),
        "full_plan": [[name, url] for name, url in full.upstreams().items()],
        "full_ready_timeout_sec": full.ready_timeout_ms / 1000.0,
        "empty_upstreams": list(empty.upstreams().items()),
        "employees_excluded": "employees" not in full.upstreams(),
        "skills_voice_excluded": ("skills" not in full.upstreams()) and ("voice" not in full.upstreams()),
    })


def case_budget_arithmetic():
    out = {}
    for ready_timeout_ms in (1, 2, 3, 7, 99, 100, 250, 333, 499, 500):
        cfg = GatewayConfig(ready_timeout_ms=ready_timeout_ms)
        out[str(ready_timeout_ms)] = cfg.ready_timeout_ms / 1000.0
    emit("budget_arithmetic", out)


# ------------------------------------------------------- check_upstreams live
def case_check_upstreams_live():
    cfg = GatewayConfig(
        legacy_url="http://legacy.local/", run_url="http://run.local", model_url="http://model.local",
        tools_url="", memory_url="", artifacts_url="",
    )
    requests = []

    def transport_factory(url):
        def handler(request):
            timeout = (request.extensions.get("timeout") or {}).get("connect")
            requests.append({"url": url, "path": request.url.path, "connect": timeout})
            if url == "http://legacy.local":
                if request.url.path == "/health/live":
                    return httpx.Response(404)
                return httpx.Response(200)
            if url == "http://run.local":
                return httpx.Response(200)
            return httpx.Response(503)

        return httpx.MockTransport(handler)

    # gather order == probe order == upstreams() order; MockTransport never yields
    # control back to the loop, so each probe consumes its two readings before the
    # next task runs: start/latency, start/latency, ... (legacy also reads the
    # fallback remaining between its two requests).
    clock.set(0.0, 0.0100, 0.02, 0.04, 0.1, 0.11, 0.2)
    result = asyncio.run(check_upstreams(cfg, transport_factory=transport_factory))
    emit("check_upstreams_live", {
        "payload": dump(result),
        "names": list(result),
        "requests": requests,
        "calls": clock.calls,
    })


def case_check_upstreams_empty():
    empty = GatewayConfig(
        legacy_url="", run_url="", model_url="", tools_url="", memory_url="", artifacts_url="",
        skills_url="http://skills.local", voice_url="http://voice.local",
    )

    def transport_factory(url):  # must never be called
        raise AssertionError(f"transport_factory called for {url}")

    clock.set()  # no clock reading is allowed either
    result = asyncio.run(check_upstreams(empty, transport_factory=transport_factory))
    emit("check_upstreams_empty", {"payload": dump(result), "calls": clock.calls})


def case_aggregate_duplicates():
    # the exact expression check_upstreams evaluates: dict(results)
    pairs = [("a", 1), ("b", 2), ("a", 3), ("c", 4), ("b", 5)]
    emit("aggregate_duplicates", {"input": pairs, "payload": dump(dict(pairs))})


def main():
    case_latency_deltas()
    case_latency_sweep()
    case_probe_results()
    case_probe_non_http_exception()
    case_legacy_fallback()
    case_ready()
    case_status()
    case_time()
    case_upstreams_plan()
    case_budget_arithmetic()
    case_check_upstreams_live()
    case_check_upstreams_empty()
    case_aggregate_duplicates()


if __name__ == "__main__":
    main()