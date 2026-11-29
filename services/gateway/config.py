"""Gateway configuration: explicit object, optional JSON file, environment overrides.

Precedence (lowest to highest): dataclass defaults < JSON config file
(``ATLAS_GATEWAY_CONFIG``) < ``ATLAS_GATEWAY_<FIELD>`` environment variables <
explicit ``overrides`` mapping passed to :meth:`GatewayConfig.from_env`.

The bearer token is never logged, never included in ``public_dict`` and never
written to disk by this module (red line: credentials stay in the environment).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Mapping

SERVICE_NAME = "gateway"
SERVICE_VERSION = "0.1.0"
SCHEMA_VERSION = "1"

# Single-tenant defaults aligned with the web workbench client (web/src/api/client.ts).
DEFAULT_WORKSPACE_ID = "ws_019b0000-0000-7000-8000-000000000002"
DEFAULT_PRINCIPAL_ID = "usr_019b0000-0000-7000-8000-000000000005"
DEFAULT_SCOPES: tuple[str, ...] = (
    "run:write",
    "run:read",
    "tools:execute",
    "memory:read",
    "memory:write",
    "artifacts:read",
    "artifacts:write",
    "approval:write",
)
# reasoning:read is deliberately absent: raw reasoning stays internal (open question #3).
DEFAULT_FEATURE_FLAGS: dict[str, bool] = {
    "reasoning.raw_internal": False,
    "voice.realtime": False,
    "desktop.control": False,
}

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}


def _parse_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    raise ValueError(f"{name} must be a boolean (1/0/true/false), got {value!r}")


def _parse_int(value: Any, name: str) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer, got {value!r}") from None


def _parse_float(value: Any, name: str) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number, got {value!r}") from None


@dataclass(frozen=True)
class GatewayConfig:
    """Immutable gateway settings. ``token`` is excluded from repr and public output."""

    token: str = field(default="", repr=False)
    workspace_id: str = DEFAULT_WORKSPACE_ID
    principal_id: str = DEFAULT_PRINCIPAL_ID
    scopes: tuple[str, ...] = DEFAULT_SCOPES
    allow_loopback: bool = True
    trust_proxy_headers: bool = False

    legacy_url: str = "http://127.0.0.1:8100"
    run_url: str = "http://127.0.0.1:8102"
    model_url: str = "http://127.0.0.1:8111"
    tools_url: str = "http://127.0.0.1:8103"
    memory_url: str = "http://127.0.0.1:8104"
    artifacts_url: str = "http://127.0.0.1:8105"
    # Skills management face (owner /internal/v1 routes). Empty by default: the
    # gateway skills router then answers 503 UPSTREAM_UNAVAILABLE (fail-closed).
    skills_url: str = ""
    # Voice read face (owner /internal/v1/voice routes). Empty by default: the
    # gateway voice router then answers 503 UPSTREAM_UNAVAILABLE (fail-closed).
    # Deliberately absent from upstreams(): the frozen ready/status health
    # contract keeps its exact upstream set.
    voice_url: str = ""
    # Employees roster face (owner /api/v1/employees routes). Empty by default:
    # the gateway employees router then answers 503 UPSTREAM_UNAVAILABLE (fail-closed).
    employees_url: str = ""
    # Desktop control face (owner /internal/v1/desktop routes). Empty by default:
    # the gateway desktop router then answers 503 UPSTREAM_UNAVAILABLE (fail-closed).
    # Deliberately absent from upstreams(): the frozen ready/status health contract
    # keeps its exact upstream set (same rule as voice/skills/employees).
    desktop_url: str = ""
    # Browser face (owner /internal/v1/browser routes). Empty by default; the router
    # then answers 503 UPSTREAM_UNAVAILABLE (fail-closed, same rule as desktop).
    browser_url: str = ""
    model_catalog_path: str = "/internal/v1/models"

    upstream_timeout_ms: int = 30_000
    ready_timeout_ms: int = 500
    rate_capacity: float = 60.0
    rate_refill_per_sec: float = 30.0
    idempotency_ttl_sec: int = 86_400
    replay_window_seconds: int = 3_600
    replay_capacity: int = 10_000
    legacy_tools_enabled: bool = True
    # Opt-in (P01): serve legacy /api/sessions|messages from the run v1 store
    # instead of the M1 monolith. Default False preserves frozen legacy behaviour.
    legacy_sessions_v1: bool = False
    # WeCom channel (P16): when all three are set, mount the webhook router. The
    # webhook is exempt from bearer auth — WeCom servers authenticate via the
    # msg_signature crypto layer instead. Secrets come from deployment SecretRef.
    wecom_token: str = ""
    wecom_encoding_aes_key: str = ""
    wecom_corp_id: str = ""
    ui_path: str = str(_REPO_ROOT / "ui.html")
    feature_flags: dict[str, bool] = field(default_factory=lambda: dict(DEFAULT_FEATURE_FLAGS))

    def __post_init__(self) -> None:
        if self.upstream_timeout_ms < 1 or self.ready_timeout_ms < 1:
            raise ValueError("timeout values must be positive milliseconds")
        if self.ready_timeout_ms > 500:
            raise ValueError("ready_timeout_ms must be <= 500 (contract: dependency checks <= 500ms)")
        if self.rate_capacity < 1 or self.rate_refill_per_sec <= 0:
            raise ValueError("rate_capacity must be >= 1 and rate_refill_per_sec > 0")

    @property
    def token_configured(self) -> bool:
        return bool(self.token)

    @property
    def wecom_configured(self) -> bool:
        return bool(self.wecom_token and self.wecom_encoding_aes_key and self.wecom_corp_id)

    def upstreams(self) -> dict[str, str]:
        """Configured (non-empty) upstream base URLs, keyed by service name."""
        pairs = {
            "legacy": self.legacy_url,
            "run": self.run_url,
            "model": self.model_url,
            "tools": self.tools_url,
            "memory": self.memory_url,
            "artifacts": self.artifacts_url,
        }
        return {name: url.rstrip("/") for name, url in pairs.items() if url}

    def public_dict(self) -> dict[str, Any]:
        """Configuration projection safe for authenticated status responses.

        Never contains the token, SecretRef material or absolute host paths.
        """
        return {
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "schema_version": SCHEMA_VERSION,
            "workspace_id": self.workspace_id,
            "allow_loopback": self.allow_loopback,
            "token_configured": self.token_configured,
            "legacy_tools_enabled": self.legacy_tools_enabled,
            "rate_capacity": self.rate_capacity,
            "rate_refill_per_sec": self.rate_refill_per_sec,
            "replay_window_seconds": self.replay_window_seconds,
            "replay_capacity": self.replay_capacity,
            "feature_flags": dict(self.feature_flags),
            "upstreams": sorted(self.upstreams()),
        }

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        overrides: Mapping[str, Any] | None = None,
    ) -> "GatewayConfig":
        env = os.environ if env is None else env
        values: dict[str, Any] = {}

        config_path = env.get("ATLAS_GATEWAY_CONFIG", "")
        if config_path:
            try:
                file_values = json.loads(Path(config_path).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"ATLAS_GATEWAY_CONFIG file is unreadable: {exc}") from None
            if not isinstance(file_values, dict):
                raise ValueError("ATLAS_GATEWAY_CONFIG file must contain a JSON object")
            values.update(file_values)

        known = {f.name: f for f in fields(cls)}
        for name in known:
            env_name = "ATLAS_GATEWAY_" + name.upper()
            if env_name in env:
                values[name] = env[env_name]
        if overrides:
            values.update(overrides)

        unknown = sorted(set(values) - set(known))
        for key in env:
            if key.startswith("ATLAS_GATEWAY_") and key != "ATLAS_GATEWAY_CONFIG":
                field_name = key[len("ATLAS_GATEWAY_"):].lower()
                if field_name not in known:
                    unknown.append(key)
        if unknown:
            raise ValueError(f"unknown gateway config keys: {', '.join(sorted(set(unknown)))}")

        parsed: dict[str, Any] = {}
        for name, raw in values.items():
            if name in {"allow_loopback", "trust_proxy_headers", "legacy_tools_enabled", "legacy_sessions_v1"}:
                parsed[name] = _parse_bool(raw, name)
            elif name in {
                "upstream_timeout_ms", "ready_timeout_ms", "idempotency_ttl_sec",
                "replay_window_seconds", "replay_capacity",
            }:
                parsed[name] = _parse_int(raw, name)
            elif name in {"rate_capacity", "rate_refill_per_sec"}:
                parsed[name] = _parse_float(raw, name)
            elif name == "scopes":
                if isinstance(raw, str):
                    parsed[name] = tuple(s.strip() for s in raw.split(",") if s.strip())
                else:
                    parsed[name] = tuple(str(s) for s in raw)
            elif name == "feature_flags":
                if isinstance(raw, str):
                    try:
                        raw = json.loads(raw)
                    except json.JSONDecodeError:
                        raise ValueError("feature_flags must be a JSON object of booleans") from None
                if not isinstance(raw, dict) or not all(isinstance(v, bool) for v in raw.values()):
                    raise ValueError("feature_flags must be a JSON object of booleans")
                parsed[name] = dict(raw)
            else:
                parsed[name] = str(raw)

        config = cls(**parsed)
        return config