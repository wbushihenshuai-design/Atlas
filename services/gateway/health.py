"""Health endpoints: /health/live, /health/ready and authenticated /api/v1/status.

Contract (contracts/README.md "Feature flag 与健康检查"):
- live never touches databases or downstreams;
- ready validates own config and probes downstream **/health/live** only
  (recursive /health/ready calls are forbidden), each probe bounded by
  ``ready_timeout_ms`` (<= 500ms);
- /api/v1/status is authenticated capability/version info without SecretRef
  material or absolute host paths.

Legacy compatibility (additive, integration decision 2026-11-22): the frozen
M1 monolith (app.py) exposes /status but no /health/live. The gateway is the
legacy adapter (compatibility.md), so for the **legacy upstream only** a 404
on /health/live falls back to probing /status (200 = ok) within the same
<= 500ms budget. All v1 upstreams keep the uniform /health/live probe with no
fallback, and /health/ready is never called on any downstream.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from services.gateway.config import SCHEMA_VERSION, SERVICE_NAME, SERVICE_VERSION, GatewayConfig
from services.gateway.upstream import SSL_CONTEXT

# The upstreams() dict key identifying the M1 legacy monolith (ATLAS_GATEWAY_LEGACY_URL).
LEGACY_UPSTREAM_NAME = "legacy"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _probe(client: httpx.AsyncClient, name: str, url: str, timeout_sec: float) -> tuple[str, dict[str, Any]]:
    started = time.monotonic()
    deadline = started + timeout_sec
    try:
        response = await client.get(f"{url}/health/live", timeout=timeout_sec)
        if response.status_code == 404 and name == LEGACY_UPSTREAM_NAME:
            # M1 has no /health/live (frozen app.py). Fall back to the legacy
            # readiness projection /status, sharing the same <= 500ms budget.
            remaining = deadline - time.monotonic()
            if remaining > 0.01:
                response = await client.get(f"{url}/status", timeout=remaining)
        latency_ms = round((time.monotonic() - started) * 1000, 2)
        if response.status_code == 200:
            return name, {"status": "ok", "latency_ms": latency_ms}
        return name, {"status": "error", "latency_ms": latency_ms, "error": f"HTTP {response.status_code}"}
    except (httpx.HTTPError, asyncio.TimeoutError) as exc:
        latency_ms = round((time.monotonic() - started) * 1000, 2)
        return name, {"status": "error", "latency_ms": latency_ms, "error": type(exc).__name__}


async def check_upstreams(config: GatewayConfig, *, transport_factory: Any = None) -> dict[str, dict[str, Any]]:
    """Probe every configured upstream's /health/live in parallel, <= ready_timeout_ms each.

    Legacy upstream only: a 404 on /health/live falls back to /status within the
    same per-upstream budget (frozen M1 has no /health/live).
    """
    upstreams = config.upstreams()
    if not upstreams:
        return {}
    timeout_sec = config.ready_timeout_ms / 1000.0

    async def probe(name: str, url: str) -> tuple[str, dict[str, Any]]:
        transport = transport_factory(url) if transport_factory is not None else None
        async with httpx.AsyncClient(
            trust_env=False, verify=SSL_CONTEXT, transport=transport,
        ) as client:
            return await _probe(client, name, url, timeout_sec)

    results = await asyncio.gather(*(probe(name, url) for name, url in upstreams.items()))
    return dict(results)


def ready_payload(config: GatewayConfig, checks: dict[str, dict[str, Any]], config_error: str | None) -> dict[str, Any]:
    if config_error:
        status = "not_ready"
        checks = {"config": {"status": "error", "latency_ms": 0.0, "error": "invalid gateway configuration"}}
    elif checks and all(check["status"] != "ok" for check in checks.values()):
        status = "not_ready"
    elif any(check["status"] != "ok" for check in checks.values()):
        status = "degraded"
    else:
        status = "ok"
    return {
        "status": status,
        "service": SERVICE_NAME,
        "version": SERVICE_VERSION,
        "schema_version": SCHEMA_VERSION,
        "time": utc_now_iso(),
        "checks": checks,
    }


def status_payload(config: GatewayConfig, checks: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Authenticated capability projection (web ServiceStatus shape + upstream summary)."""
    degraded = any(check["status"] != "ok" for check in checks.values())
    return {
        "status": "degraded" if degraded else "ok",
        "service": SERVICE_NAME,
        "version": SERVICE_VERSION,
        "schema_version": SCHEMA_VERSION,
        "time": utc_now_iso(),
        "replay_window_seconds": config.replay_window_seconds,
        "replay_capacity": config.replay_capacity,
        "feature_flags": dict(config.feature_flags),
        "upstreams": {name: check["status"] for name, check in checks.items()},
    }