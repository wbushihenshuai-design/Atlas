"""Cross-language probe for internal/configlogic (Go port of the gateway config).

Run from the repo root:  python internal/configlogic/testdata/probe_configlogic.py

Executes the REAL owner code (services/gateway/config.py) directly:
  - `_parse_bool` / `_parse_int` / `_parse_float` on the module's private parsers;
  - `GatewayConfig()` defaults and `__post_init__` validation;
  - `GatewayConfig.from_env` precedence (file < env < overrides), unknown-key
    rejection, per-field parsing, scopes/feature_flags coercion;
  - `token_configured` / `wecom_configured` / `upstreams()` / `public_dict()`.

Only the JSON config file is real I/O: it is written to a TemporaryDirectory
under this testdata directory and auto-cleaned (nothing outside internal/ is
touched). The environment mapping is passed explicitly (no os.environ reads), so
the probe is reproducible: two runs are byte-identical.

`ui_path` defaults to `<repo>/ui.html` (an absolute host path); the probe pins
only its basename because the Go port deliberately has no repo-root discovery.
The bearer token is reported as "" or "<redacted>", never its value.

Each case prints one JSON line {"case", "out"}; the literal outputs are
hardcoded as alignment pins in internal/configlogic/*_test.go.
"""
from __future__ import annotations

import json
import os
import platform
import sys
import tempfile
from dataclasses import fields
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TESTDATA = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import services.gateway.config as config_mod  # noqa: E402
from services.gateway.config import GatewayConfig  # noqa: E402

ERROR_PREFIX = "ATLAS_GATEWAY_CONFIG file is unreadable: "


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False, sort_keys=True))


def raised(fn):
    try:
        return {"raised": False, "value": fn()}
    except ValueError as exc:
        return {"raised": True, "kind": "ValueError", "err": str(exc)}
    except TypeError as exc:
        return {"raised": True, "kind": "TypeError", "err": str(exc)}


def snapshot(config):
    """Field-by-field projection; token redacted, ui_path reduced to the basename."""
    out = {}
    for field in fields(GatewayConfig):
        value = getattr(config, field.name)
        if field.name == "token":
            value = "<redacted>" if value else ""
        elif field.name == "ui_path":
            value = os.path.basename(value)
        elif isinstance(value, tuple):
            value = list(value)
        out[field.name] = value
    return out


def parse_cases():
    bools = [True, False, "1", "0", "true", "false", "TRUE", "False", "yes", "no", " on ", " off ",
             "YES", "", "2", 2, 0, 1.5, None, [], ["1"], {}, {"a": 1}, "enable", "t", "\u00a0true\u00a0"]
    ints = [42, "42", " 42 ", "+7", "-7", "0", "1_000", "1.0", 1.5, True, False, None, "", "0x10",
            "１２３", "1 000", [1], "٣"]
    floats = [1.5, 2, "2", " 2.5 ", ".5", "5.", "1e3", "inf", "-Infinity", "nan", "NaN", True,
              None, "", "1_0.5", "0x10", "1e400"]
    out = {}
    for value in bools:
        name = json.dumps(value) if not isinstance(value, float) else repr(value)
        out[f"bool[{name}]"] = raised(lambda value=value: config_mod._parse_bool(value, "flag"))
    for value in ints:
        name = json.dumps(value)
        out[f"int[{name}]"] = raised(lambda value=value: config_mod._parse_int(value, "count"))
    for value in floats:
        name = json.dumps(value) if not isinstance(value, float) else repr(value)
        try:
            parsed = config_mod._parse_float(value, "rate")
            out[f"float[{name}]"] = {"raised": False, "repr": repr(parsed)}
        except ValueError as exc:
            out[f"float[{name}]"] = {"raised": True, "kind": "ValueError", "err": str(exc)}
    return out


def validation_cases():
    cases = {
        "defaults": {},
        "upstream_timeout_zero": {"upstream_timeout_ms": 0},
        "upstream_timeout_negative": {"upstream_timeout_ms": -1},
        "ready_timeout_zero": {"ready_timeout_ms": 0},
        "ready_timeout_500": {"ready_timeout_ms": 500},
        "ready_timeout_501": {"ready_timeout_ms": 501},
        "both_bad": {"upstream_timeout_ms": 0, "ready_timeout_ms": 501},
        "rate_capacity_05": {"rate_capacity": 0.5},
        "rate_capacity_1": {"rate_capacity": 1.0},
        "rate_capacity_zero": {"rate_capacity": 0.0},
        "rate_refill_zero": {"rate_refill_per_sec": 0.0},
        "rate_refill_negative": {"rate_refill_per_sec": -1.0},
        "rate_capacity_nan": {"rate_capacity": float("nan")},
        "rate_refill_nan": {"rate_refill_per_sec": float("nan")},
        "rate_refill_inf": {"rate_refill_per_sec": float("inf")},
    }
    out = {}
    for name, kwargs in cases.items():
        result = raised(lambda kwargs=kwargs: GatewayConfig(**kwargs))
        if not result["raised"]:
            config = GatewayConfig(**kwargs)
            result = {"raised": False, "rate_capacity_repr": repr(config.rate_capacity),
                      "rate_refill_repr": repr(config.rate_refill_per_sec)}
        out[name] = result
    return out


def defaults_case():
    config = GatewayConfig()
    return {
        "snapshot": snapshot(config),
        "scopes": list(config.scopes),
        "feature_flags": config.feature_flags,
        "feature_flag_keys": list(config.feature_flags),
        "ui_path_basename": os.path.basename(config.ui_path),
        "token": config.token,
        "token_configured": config.token_configured,
        "wecom_configured": config.wecom_configured,
        "upstreams": list(config.upstreams().items()),
        "public_dict_keys": list(config.public_dict()),
        "public_dict": config.public_dict(),
    }


def from_env_cases():
    out = {}
    out["empty_env"] = snapshot(GatewayConfig.from_env({}))
    out["empty_overrides"] = snapshot(GatewayConfig.from_env({}, overrides={}))

    out["env_field"] = snapshot(GatewayConfig.from_env({
        "ATLAS_GATEWAY_TOKEN": "tok_env", "ATLAS_GATEWAY_WORKSPACE_ID": "ws_env",
        "ATLAS_GATEWAY_ALLOW_LOOPBACK": "no", "ATLAS_GATEWAY_UPSTREAM_TIMEOUT_MS": " 1500 ",
    }))
    out["env_bool_error"] = raised(lambda: GatewayConfig.from_env({"ATLAS_GATEWAY_ALLOW_LOOPBACK": "2"}))
    out["env_int_error"] = raised(lambda: GatewayConfig.from_env({"ATLAS_GATEWAY_READY_TIMEOUT_MS": "abc"}))
    out["env_float_error"] = raised(lambda: GatewayConfig.from_env({"ATLAS_GATEWAY_RATE_CAPACITY": "x"}))
    out["env_negative_int"] = snapshot(GatewayConfig.from_env({"ATLAS_GATEWAY_REPLAY_CAPACITY": "-5"}))
    out["env_validation"] = raised(lambda: GatewayConfig.from_env({"ATLAS_GATEWAY_READY_TIMEOUT_MS": "501"}))
    out["overrides_win"] = snapshot(GatewayConfig.from_env(
        {"ATLAS_GATEWAY_WORKSPACE_ID": "ws_env"}, overrides={"workspace_id": "ws_override"}))
    out["overrides_bool_native"] = snapshot(GatewayConfig.from_env({}, overrides={"allow_loopback": False}))
    out["overrides_unknown"] = raised(lambda: GatewayConfig.from_env({}, overrides={"bogus": 1}))
    out["env_unknown"] = raised(lambda: GatewayConfig.from_env({"ATLAS_GATEWAY_BOGUS": "1"}))
    out["env_config_key_is_not_unknown"] = snapshot(GatewayConfig.from_env({"ATLAS_GATEWAY_CONFIG": ""}))

    # scopes: the str branch filters empties, the list branch keeps them
    out["scopes_str"] = snapshot(GatewayConfig.from_env({"ATLAS_GATEWAY_SCOPES": " run:read , run:write ,"}))
    out["scopes_list"] = snapshot(GatewayConfig.from_env({}, overrides={"scopes": ["run:read", "", "x"]}))
    out["scopes_empty_str"] = snapshot(GatewayConfig.from_env({"ATLAS_GATEWAY_SCOPES": ""}))
    out["scopes_tuple"] = snapshot(GatewayConfig.from_env({}, overrides={"scopes": ("a", "b")}))
    out["scopes_number"] = raised(lambda: GatewayConfig.from_env({}, overrides={"scopes": 5}))

    # feature_flags
    out["flags_str"] = snapshot(GatewayConfig.from_env({
        "ATLAS_GATEWAY_FEATURE_FLAGS": '{"voice.realtime": true, "zzz": false}'}))
    out["flags_dict"] = snapshot(GatewayConfig.from_env({}, overrides={
        "feature_flags": {"a": True, "b": False}}))
    out["flags_invalid_json"] = raised(lambda: GatewayConfig.from_env(
        {"ATLAS_GATEWAY_FEATURE_FLAGS": "{not json"}))
    out["flags_not_object"] = raised(lambda: GatewayConfig.from_env(
        {"ATLAS_GATEWAY_FEATURE_FLAGS": "[true]"}))
    out["flags_non_bool"] = raised(lambda: GatewayConfig.from_env(
        {"ATLAS_GATEWAY_FEATURE_FLAGS": '{"a": 1}'}))
    out["flags_null_value"] = raised(lambda: GatewayConfig.from_env(
        {"ATLAS_GATEWAY_FEATURE_FLAGS": '{"a": null}'}))
    out["flags_float_bool"] = raised(lambda: GatewayConfig.from_env(
        {"ATLAS_GATEWAY_FEATURE_FLAGS": '{"a": 1.0}'}))
    out["flags_override_merges"] = snapshot(GatewayConfig.from_env(
        {"ATLAS_GATEWAY_FEATURE_FLAGS": '{"a": true}'}, overrides={"feature_flags": {"b": True}}))

    # string-field coercion
    out["string_coercion_int"] = snapshot(GatewayConfig.from_env({}, overrides={"workspace_id": 5}))
    out["string_coercion_bool"] = snapshot(GatewayConfig.from_env({}, overrides={"workspace_id": True}))
    out["string_coercion_null"] = snapshot(GatewayConfig.from_env({}, overrides={"workspace_id": None}))
    out["string_coercion_float"] = snapshot(GatewayConfig.from_env({}, overrides={"rate_capacity": 5}))

    # token / wecom projections
    out["token_configured"] = {
        "empty": GatewayConfig().token_configured,
        "set": GatewayConfig(token="x").token_configured,
        "whitespace": GatewayConfig(token=" ").token_configured,
    }
    out["wecom_configured"] = {
        "none": GatewayConfig().wecom_configured,
        "all": GatewayConfig(wecom_token="t", wecom_encoding_aes_key="k", wecom_corp_id="c").wecom_configured,
        "missing_corp": GatewayConfig(wecom_token="t", wecom_encoding_aes_key="k").wecom_configured,
    }
    out["public_token_hidden"] = "token" in GatewayConfig(token="secret").public_dict()
    return out


def file_cases():
    out = {}
    with tempfile.TemporaryDirectory(dir=str(TESTDATA), prefix=".probe-cfg-") as tmp:
        base = Path(tmp)

        def write(name, payload):
            path = base / name
            path.write_text(
                payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )
            return str(path)

        good = write("good.json", {
            "workspace_id": "ws_file", "scopes": ["run:read", ""],
            "feature_flags": {"file.flag": True}, "rate_capacity": 12.5,
            "replay_capacity": 7, "token": "tok_file",
        })
        out["file_values"] = snapshot(GatewayConfig.from_env({"ATLAS_GATEWAY_CONFIG": good}))
        out["file_then_env"] = snapshot(GatewayConfig.from_env(
            {"ATLAS_GATEWAY_CONFIG": good, "ATLAS_GATEWAY_WORKSPACE_ID": "ws_env"}))
        out["file_then_override"] = snapshot(GatewayConfig.from_env(
            {"ATLAS_GATEWAY_CONFIG": good}, overrides={"replay_capacity": 9}))
        out["file_unknown_key"] = raised(lambda: GatewayConfig.from_env(
            {"ATLAS_GATEWAY_CONFIG": write("unknown.json", {"bogus": 1})}))
        out["file_unknown_plus_env_unknown"] = raised(lambda: GatewayConfig.from_env({
            "ATLAS_GATEWAY_CONFIG": write("unknown2.json", {"bogus": 1}),
            "ATLAS_GATEWAY_BOGUS": "1",
        }))
        out["file_array"] = raised(lambda: GatewayConfig.from_env(
            {"ATLAS_GATEWAY_CONFIG": write("array.json", [1, 2])}))
        out["file_invalid_json"] = raised(lambda: GatewayConfig.from_env(
            {"ATLAS_GATEWAY_CONFIG": write("bad.json", "{oops")}))
        out["file_missing"] = raised(lambda: GatewayConfig.from_env(
            {"ATLAS_GATEWAY_CONFIG": str(base / "nope.json")}))
        out["file_validation"] = raised(lambda: GatewayConfig.from_env(
            {"ATLAS_GATEWAY_CONFIG": write("validation.json", {"ready_timeout_ms": 501})}))
        out["file_empty_string_path"] = snapshot(GatewayConfig.from_env({"ATLAS_GATEWAY_CONFIG": ""}))
        out["file_null_string_field"] = snapshot(GatewayConfig.from_env(
            {"ATLAS_GATEWAY_CONFIG": write("nulls.json", {"workspace_id": None, "skills_url": 5})}))

    for name in ("file_missing", "file_invalid_json"):
        result = out[name]
        if result.get("raised"):
            message = result["err"]
            result["has_prefix"] = message.startswith(ERROR_PREFIX)
            result["err"] = ERROR_PREFIX + "<OSError/JSONDecodeError text: platform-specific>"
    return out


def projection_cases():
    out = {}
    default = GatewayConfig()
    out["upstreams_default"] = list(default.upstreams().items())
    out["upstreams_trailing_slashes"] = list(GatewayConfig(
        legacy_url="http://h:1//", run_url="http://h:2/", model_url="http://h:3",
        tools_url="", memory_url="http://h:5///", artifacts_url="http://h:6/exports/",
    ).upstreams().items())
    out["upstreams_skills_voice_excluded"] = list(GatewayConfig(
        skills_url="http://skills:9", voice_url="http://voice:9").upstreams().items())
    out["public_dict_default"] = GatewayConfig().public_dict()
    out["public_dict_custom"] = GatewayConfig(
        token="secret", workspace_id="ws_public", feature_flags={"b": True, "a": False},
        rate_capacity=2.5, replay_capacity=3,
    ).public_dict()
    out["public_dict_keys_custom"] = list(GatewayConfig(
        token="secret", feature_flags={"b": True, "a": False}).public_dict())
    out["public_dict_has_token"] = "token" in GatewayConfig(token="secret").public_dict()
    out["public_dict_has_ui_path"] = "ui_path" in GatewayConfig().public_dict()
    out["public_dict_feature_flags_is_copy"] = (
        GatewayConfig().public_dict()["feature_flags"] is not GatewayConfig().feature_flags)
    out["constants"] = {
        "SERVICE_NAME": config_mod.SERVICE_NAME,
        "SERVICE_VERSION": config_mod.SERVICE_VERSION,
        "SCHEMA_VERSION": config_mod.SCHEMA_VERSION,
        "DEFAULT_WORKSPACE_ID": config_mod.DEFAULT_WORKSPACE_ID,
        "DEFAULT_PRINCIPAL_ID": config_mod.DEFAULT_PRINCIPAL_ID,
        "DEFAULT_SCOPES": list(config_mod.DEFAULT_SCOPES),
        "DEFAULT_FEATURE_FLAGS": config_mod.DEFAULT_FEATURE_FLAGS,
        "TRUE_VALUES": sorted(config_mod._TRUE_VALUES),
        "FALSE_VALUES": sorted(config_mod._FALSE_VALUES),
    }
    return out


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform})
    emit("constants", projection_cases()["constants"])
    emit("defaults", defaults_case())
    emit("parse", parse_cases())
    emit("validation", validation_cases())
    emit("from_env", from_env_cases())
    emit("file", file_cases())
    emit("projection", {k: v for k, v in projection_cases().items() if k != "constants"})


if __name__ == "__main__":
    main()