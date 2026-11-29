"""Cross-language probe for internal/modelcatalog (Go port of the model catalog
projection logic in services/model).

Run from the repo root:  python internal/modelcatalog/testdata/probe_modelcatalog.py

Executes the REAL owner code, in-process, with no network and no source change:

  - services/model/gateway.py ProviderConfig.public_dict()
  - services/model/gateway.py ModelGateway.list_models(), driven with an INJECTED
    stub client (object passed as gateway=... / client=...; the stub's async
    get() returns a canned status/text/json payload, so httpx never runs).
    Captures the exact request URL and headers plus the returned ids, the
    ModelGatewayError text/status_code/body, or the uncaught exception text for
    malformed upstream payloads.
  - services/model/service.py create_app(): the real /api/v1/models route
    endpoint (envelope `{"data": [{"id": model} ...]}`), the real
    /api/v1/provider route and the real /health/ready route, driven directly
    in-process with a recording gateway.

Each case prints one JSON line {"case", "out"}; the literal outputs are
hardcoded as alignment pins in internal/modelcatalog/modelcatalog_test.go.

NOT probed (no Python counterpart): the additive ModelCatalogEntry projection
(capabilities/limits/provider) is a Wave-2 contract extension (see
contracts/ADDITIVE-WAVE1.md §5 "models 目录形状：契约赢"), consumed by
web/src/api/normalize.ts normalizeModelCatalog + web/src/api/types.ts
ModelCatalogEntry. Its shape is pinned from those TypeScript declarations,
not from Python.
"""
from __future__ import annotations

import asyncio
import json
import platform
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from services.model.gateway import ModelGateway, ProviderConfig  # noqa: E402
from services.model.openai_stream import ModelGatewayError  # noqa: E402
from services.model.service import create_app  # noqa: E402

BASE = ProviderConfig(provider_id="prov_base", base_url="http://127.0.0.1:9/v1",
                      model="base-model", api_key="sk-base",
                      reasoning_effort="medium", timeout_sec=123.0)


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


class StubResponse:
    def __init__(self, status_code=200, text="", payload=None):
        self.status_code = status_code
        self.text = text
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class StubClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def get(self, url, headers=None):
        self.calls.append({"url": url, "headers": headers})
        return self.response


def discover(config, response):
    client = StubClient(response)
    gateway = ModelGateway(client=client)
    try:
        ids = asyncio.run(gateway.list_models(config))
    except ModelGatewayError as exc:
        return {"request": client.calls[0], "error": f"ModelGatewayError: {exc}",
                "status_code": exc.status_code, "body": exc.body}
    except Exception as exc:  # malformed upstream shape: uncaught in the owner
        return {"request": client.calls[0],
                "raised": f"{type(exc).__name__}: {exc}"}
    return {"request": client.calls[0], "ids": ids}


class RecordingGateway:
    def __init__(self, ids):
        self.ids = ids
        self.configs = []

    async def list_models(self, config):
        self.configs.append(config)
        return self.ids


def models_route(ids):
    rec = RecordingGateway(ids)
    app = create_app(gateway=rec, provider=BASE)
    route = next(r for r in app.routes if getattr(r, "path", None) == "/api/v1/models")
    out = asyncio.run(route.endpoint())
    return {"out": out, "provider_id": rec.configs[0].provider_id}


def provider_route():
    app = create_app(gateway=RecordingGateway([]), provider=BASE)
    route = next(r for r in app.routes if getattr(r, "path", None) == "/api/v1/provider")
    return route.endpoint()


def ready_route(config):
    app = create_app(gateway=RecordingGateway([]), provider=config)
    route = next(r for r in app.routes if getattr(r, "path", None) == "/health/ready")
    return route.endpoint()


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform})

    # ---- ProviderConfig.public_dict ----
    import dataclasses
    emit("p1_public_dict_default", dataclasses.replace(BASE, api_key="", reasoning_effort=None).public_dict())
    emit("p2_public_dict_empty_reasoning",
         dataclasses.replace(BASE, reasoning_effort="").public_dict())
    emit("p3_public_dict_full", BASE.public_dict())
    emit("p4_public_dict_no_timeout_key", sorted(BASE.public_dict().keys()))
    emit("p5_public_dict_model_only",
         ProviderConfig(provider_id="default", base_url="http://127.0.0.1:9/v1",
                        model="").public_dict())

    # ---- /api/v1/provider and /health/ready routes ----
    emit("r1_provider_route", provider_route())
    emit("r2_ready_configured", ready_route(BASE))
    emit("r3_ready_unconfigured", ready_route(dataclasses.replace(BASE, model="")))
    emit("r4_ready_whitespace_model", ready_route(dataclasses.replace(BASE, model=" ")))

    # ---- ModelGateway.list_models: URL, headers, id filter, failure modes ----
    emit("d1_two_ids", discover(BASE, StubResponse(
        200, "", {"data": [{"id": "a"}, {"id": "b"}]})))
    emit("d2_no_data_key", discover(BASE, StubResponse(200, "", {"object": "list"})))
    emit("d3_empty_data", discover(BASE, StubResponse(200, "", {"data": []})))
    emit("d4_data_none", discover(BASE, StubResponse(200, "", {"data": None})))
    emit("d5_data_empty_dict", discover(BASE, StubResponse(200, "", {"data": {}})))
    emit("d6_data_dict_values", discover(BASE, StubResponse(200, "", {"data": {"x": {"id": "y"}}})))
    emit("d7_data_str", discover(BASE, StubResponse(200, "", {"data": "ab"})))
    emit("d8_id_empty_str", discover(BASE, StubResponse(200, "", {"data": [{"id": ""}]})))
    emit("d9_id_zero", discover(BASE, StubResponse(200, "", {"data": [{"id": 0}]})))
    emit("d10_id_false", discover(BASE, StubResponse(200, "", {"data": [{"id": False}]})))
    emit("d11_id_none", discover(BASE, StubResponse(200, "", {"data": [{"id": None}]})))
    emit("d12_id_empty_list", discover(BASE, StubResponse(200, "", {"data": [{"id": []}]})))
    emit("d13_id_empty_dict", discover(BASE, StubResponse(200, "", {"data": [{"id": {}}]})))
    emit("d14_id_number", discover(BASE, StubResponse(200, "", {"data": [{"id": 5}]})))
    emit("d15_id_missing", discover(BASE, StubResponse(200, "", {"data": [{"id": "x"}, {}]})))
    emit("d16_item_none", discover(BASE, StubResponse(200, "", {"data": [None]})))
    emit("d17_item_str", discover(BASE, StubResponse(200, "", {"data": ["s"]})))
    emit("d18_item_int", discover(BASE, StubResponse(200, "", {"data": [5]})))
    emit("d19_payload_list", discover(BASE, StubResponse(200, "", [{"id": "a"}])))
    emit("d20_payload_str", discover(BASE, StubResponse(200, "", "abc")))
    emit("d21_payload_none", discover(BASE, StubResponse(200, "", None)))
    emit("d22_status_404", discover(BASE, StubResponse(404, "nope", None)))
    emit("d23_status_500_long_body", discover(BASE, StubResponse(500, "x" * 2500, None)))
    emit("d24_duplicate_ids", discover(BASE, StubResponse(
        200, "", {"data": [{"id": "a"}, {"id": "a"}]})))
    emit("d25_no_api_key_headers", discover(dataclasses.replace(BASE, api_key=""),
                                            StubResponse(200, "", {"data": []})))
    emit("d26_trailing_slashes", discover(
        dataclasses.replace(BASE, base_url="http://x/v1////"), StubResponse(200, "", {"data": []})))
    emit("d27_unicode_id", discover(BASE, StubResponse(200, "", {"data": [{"id": "\u00e9"}]})))
    emit("d28_truthy_dict_id", discover(BASE, StubResponse(200, "", {"data": [{"id": {"k": 1}}]})))
    emit("d29_truthy_list_id", discover(BASE, StubResponse(200, "", {"data": [{"id": [1]}]})))
    emit("d30_json_error", discover(BASE, StubResponse(200, "", ValueError("bad json"))))
    emit("d31_status_500_unicode_body", discover(BASE, StubResponse(503, "\u00e9" * 2500, None)))
    emit("d32_status_500_astral_body", discover(BASE, StubResponse(503, "\U0001f600" * 2500, None)))

    # ---- /api/v1/models envelope ----
    emit("m1_envelope_strings", models_route(["a", "b"]))
    emit("m2_envelope_empty", models_route([]))
    emit("m3_envelope_number_id", models_route([5]))
    emit("m4_envelope_duplicates", models_route(["a", "a"]))
    emit("m5_envelope_unicode_id", models_route(["\u00e9"]))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        raise