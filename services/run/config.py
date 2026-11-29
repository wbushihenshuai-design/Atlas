"""Run service configuration (env > JSON file > defaults).

``ATLAS_RUN_CONFIG`` points at a JSON file whose keys are field names;
``ATLAS_RUN_<FIELD>`` overrides individual fields; ``create_app(config=...)``
explicit injection wins over both. Ports/URLs follow the gateway README §3
deployment proposal (run 8102, model 8111, tools 8103, memory 8104).

Secrets are never stored here: the model service owns upstream keys; the run
service only addresses internal endpoints (contracts/README.md SecretRef).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Mapping

SERVICE_NAME = "run"
SERVICE_VERSION = "1.0.0"
SCHEMA_VERSION = 1

# Single-tenant default binding (same constants as gateway/web, INTEGRATION-WAVE).
DEFAULT_WORKSPACE_ID = "ws_019b0000-0000-7000-8000-000000000002"
DEFAULT_PRINCIPAL_ID = "usr_019b0000-0000-7000-8000-000000000005"

_DEFAULT_FLAGS: dict[str, bool] = {
    "reasoning.raw_internal": False,
    "voice.realtime": False,
    "desktop.control": False,
}


def _default_db_path() -> str:
    data = os.environ.get("ATLAS_DATA", str(Path(__file__).resolve().parents[2] / "data"))
    return str(Path(data) / "run.db")


@dataclass
class RunConfig:
    host: str = "127.0.0.1"
    port: int = 8102
    db_path: str = field(default_factory=_default_db_path)

    model_url: str = "http://127.0.0.1:8111"
    # M1 model service (8111) exposes /api/v1/models + /api/v1/chat/stream.
    # The frozen contract paths (/internal/v1/models, /internal/v1/model:generate)
    # are selectable once the model owner exposes them (gateway uses the same
    # configurable-path adaptation, README §3).
    model_catalog_path: str = "/api/v1/models"
    model_generate_path: str = "/api/v1/chat/stream"
    model_provider: str = "model-service"
    tools_url: str = "http://127.0.0.1:8103"
    memory_url: str = "http://127.0.0.1:8104"
    employees_url: str = ""
    # Optional dedicated memory stats route (additive proposal). Empty = derive
    # the owner-reported count from the frozen /internal/v1/embedding-profiles
    # migration.total projection.
    memory_stats_path: str = ""

    workspace_id: str = DEFAULT_WORKSPACE_ID
    principal_id: str = DEFAULT_PRINCIPAL_ID

    upstream_timeout_ms: int = 30_000
    ready_timeout_ms: int = 500
    idempotency_ttl_sec: int = 86_400

    replay_window_seconds: int = 3600
    replay_capacity: int = 10_000
    heartbeat_sec: float = 15.0
    sse_queue_capacity: int = 256
    sse_backpressure_close_sec: float = 5.0

    max_concurrent_runs: int = 8
    cancel_grace_sec: float = 5.0
    approval_poll_sec: float = 0.5

    # Context compaction budget (same formula as the legacy monolith, M1 app.py).
    ctx_window: int = 1_000_000
    reserved_output: int = 131_072
    headroom: int = 16_384
    compact_at: int = 0  # 0 = derive min(0.8*ctx_window, ctx_window-reserved-headroom)
    keep_recent: int = 6

    # Employee dispatch quotas (spec §5.4 B9 conservative defaults, employees README §4).
    dispatch_batch_limit: int = 10
    dispatch_turn_limit: int = 20
    dispatch_max_concurrency: int = 4

    feature_flags: dict[str, bool] = field(default_factory=lambda: dict(_DEFAULT_FLAGS))

    def __post_init__(self) -> None:
        if self.compact_at <= 0:
            pressure = max(1, self.ctx_window - self.reserved_output - self.headroom)
            self.compact_at = min(int(0.8 * self.ctx_window), pressure) or 4000
        if self.ready_timeout_ms > 500:
            raise ValueError("ready_timeout_ms must be <= 500 (contracts/README.md health)")
        if self.replay_capacity < 1 or self.replay_window_seconds < 1:
            raise ValueError("replay window/capacity must be positive")
        if self.max_concurrent_runs < 1:
            raise ValueError("max_concurrent_runs must be positive")
        if not self.workspace_id or not self.principal_id:
            raise ValueError("workspace_id and principal_id must be configured")

    def public_dict(self) -> dict[str, Any]:
        """Status projection: no secrets, no absolute host paths."""
        return {
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "schema_version": SCHEMA_VERSION,
            "replay_window_seconds": self.replay_window_seconds,
            "replay_capacity": self.replay_capacity,
            "heartbeat_sec": self.heartbeat_sec,
            "ctx_window": self.ctx_window,
            "compact_at": self.compact_at,
            "max_concurrent_runs": self.max_concurrent_runs,
            "feature_flags": dict(self.feature_flags),
            "upstreams": {
                "model": bool(self.model_url),
                "tools": bool(self.tools_url),
                "memory": bool(self.memory_url),
                "employees": bool(self.employees_url),
            },
        }

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "RunConfig":
        source: Mapping[str, str] = env if env is not None else os.environ
        values: dict[str, Any] = {}
        config_path = source.get("ATLAS_RUN_CONFIG", "")
        if config_path:
            try:
                loaded = json.loads(Path(config_path).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"ATLAS_RUN_CONFIG is not readable JSON: {type(exc).__name__}") from None
            if not isinstance(loaded, dict):
                raise ValueError("ATLAS_RUN_CONFIG must contain a JSON object")
            values.update(loaded)
        valid = {f.name: f for f in fields(cls)}
        for name, spec in valid.items():
            env_key = f"ATLAS_RUN_{name.upper()}"
            if env_key not in source:
                continue
            raw = source[env_key]
            if name == "feature_flags":
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    raise ValueError(f"{env_key} must be a JSON object") from None
                if not isinstance(parsed, dict) or not all(isinstance(v, bool) for v in parsed.values()):
                    raise ValueError(f"{env_key} must map flag names to booleans")
                values[name] = {**_DEFAULT_FLAGS, **parsed}
            elif spec.type in ("int", int):
                try:
                    values[name] = int(raw)
                except ValueError:
                    raise ValueError(f"{env_key} must be an integer") from None
            elif spec.type in ("float", float):
                try:
                    values[name] = float(raw)
                except ValueError:
                    raise ValueError(f"{env_key} must be a number") from None
            else:
                values[name] = raw
        # Deployment convenience aliases (gateway run.sh parity).
        if "ATLAS_RUN_PORT" not in source and "PORT" in source:
            try:
                values["port"] = int(source["PORT"])
            except ValueError:
                raise ValueError("PORT must be an integer") from None
        if "ATLAS_RUN_HOST" not in source and "HOST" in source:
            values["host"] = source["HOST"]
        unknown = set(values) - set(valid)
        if unknown:
            raise ValueError(f"unknown run config keys: {sorted(unknown)}")
        try:
            return cls(**values)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid run configuration: {exc}") from None
