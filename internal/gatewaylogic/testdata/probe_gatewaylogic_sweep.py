"""Supplementary wide-coverage sweep: Go fingerprint vs the REAL Python owner.

Run from the repo root:
    python internal/gatewaylogic/testdata/probe_gatewaylogic_sweep.py > internal/gatewaylogic/testdata/probe_gatewaylogic_sweep.out.jsonl

sweep_test.go (TestSweepCrossLanguage) rebuilds every payload from the tagged
tree below, calls the Go FingerprintPayload, and compares the SHA-256 with the
capture produced by services.gateway.idempotency.fingerprint_payload (real
json.dumps + hashlib; no source modified, no network). Fixed seed 20260102 makes
the capture reproducible. The primary alignment contract is the hardcoded pins
from probe_gatewaylogic.py; this sweep is a wide regression net over nested
dict/list/scalar shapes, Unicode, control characters, ints and floats.

Tagged tree encoding (so Go can rebuild exact Python types - JSON alone cannot
tell int 1 from float 1.0):
    {"t": "none"} | {"t": "bool", "v": ..} | {"t": "int", "v": ..} |
    {"t": "float", "v": ..} | {"t": "str", "v": ..} |
    {"t": "list", "v": [node, ...]} | {"t": "dict", "v": [[key, node], ...]} |
    {"t": "obj", "v": "<str(obj) text>"}   (default=str escape hatch)
"""
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from services.gateway.idempotency import fingerprint_payload  # noqa: E402

rng = random.Random(20260102)

STRINGS = [
    "", "a", "Z", "hello world", "中文", "🎉", "é", "a\u2028b", "a\u2029b",
    "\x00", "\x01\x1f", "\x7f", "\b\f\n\r\t", '"quoted"', "back\\slash", "/slash/",
    "req_019b0000-0000-7000-8000-000000000002", "  spaced  ", "µ/Ω/Δ", "𝄞",
]
KEYS = ["a", "b", "z", "A", "Z", "run_id", "request_id", "正文", "é", "\x7f", "k1", "k2"]
METHODS = ["POST", "post", "PoSt", "GET", "DELETE", "PUT", "PATCH", ""]
ROUTES = ["/api/v1/runs", "/api/v1/runs/{parent_run_id}/children", "/webhook/wecom",
          "/api/v1/tools:execute", "/", "/api/v1/memories", "/api/v1/documents/{document_id}:generate"]
SPECIAL_FLOATS = [0.0, -0.0, 1.0, -1.0, 1e16, 1e15, 1e21, 1e-5, 1e-4, 0.1,
                  1 / 3, 2.718281828459045, 1.7976931348623157e308, 5e-324]


class StrObject:
    def __init__(self, text):
        self.text = text

    def __str__(self):
        return self.text

    def __repr__(self):
        return "<StrObject>"


def rand_float():
    kind = rng.randrange(6)
    if kind == 0:
        return rng.uniform(-1e6, 1e6)
    if kind == 1:
        return rng.uniform(-1.0, 1.0)
    if kind == 2:
        return rng.choice(SPECIAL_FLOATS)
    if kind == 3:
        return rng.uniform(-1e-9, 1e-9)
    if kind == 4:
        return float(rng.randint(-10 ** 9, 10 ** 9))
    return rng.uniform(-1e300, 1e300)


def rand_int():
    return rng.choice([0, 1, -1, rng.randint(-(2 ** 63), 2 ** 63 - 1)])


def rand_scalar():
    kind = rng.randrange(7)
    if kind == 0:
        return {"t": "none"}
    if kind == 1:
        return {"t": "bool", "v": rng.choice([True, False])}
    if kind == 2:
        return {"t": "int", "v": rand_int()}
    if kind == 3:
        return {"t": "float", "v": rand_float()}
    if kind == 4:
        return {"t": "str", "v": rng.choice(STRINGS)}
    if kind == 5:
        return {"t": "obj", "v": rng.choice(STRINGS)}
    return {"t": "str", "v": "".join(rng.choice(STRINGS) for _ in range(rng.randrange(3)))}


def rand_node(depth):
    if depth <= 0 or rng.random() < 0.35:
        return rand_scalar()
    if rng.random() < 0.5:
        return {"t": "list", "v": [rand_node(depth - 1) for _ in range(rng.randrange(4))]}
    keys = rng.sample(KEYS, rng.randrange(min(len(KEYS), 4) + 1))
    return {"t": "dict", "v": [[key, rand_node(depth - 1)] for key in keys]}


def to_py(node):
    kind = node["t"]
    if kind == "none":
        return None
    if kind == "obj":
        return StrObject(node["v"])
    if kind in {"bool", "int", "float", "str"}:
        return node["v"]
    if kind == "list":
        return [to_py(child) for child in node["v"]]
    if kind == "dict":
        return {key: to_py(child) for key, child in node["v"]}
    raise AssertionError(kind)


def main():
    for _ in range(500):
        method = rng.choice(METHODS)
        route = rng.choice(ROUTES)
        query = None if rng.random() < 0.3 else rand_node(2)
        if query is not None and query["t"] != "dict":
            query = {"t": "dict", "v": [["q", query]]}
        body = rand_node(5)
        out = fingerprint_payload(method, route,
                                  query=None if query is None else to_py(query),
                                  body=to_py(body))
        print(json.dumps({"method": method, "route": route, "query": query,
                          "body": body, "fp": out}, ensure_ascii=False))


if __name__ == "__main__":
    main()