"""Shared per-app gateway state (config, idempotency records, rate limiter)."""
from __future__ import annotations

from dataclasses import dataclass

from services.gateway.config import GatewayConfig
from services.gateway.idempotency import IdempotencyStore
from services.gateway.ratelimit import RateLimiter


@dataclass
class GatewayState:
    config: GatewayConfig
    config_error: str | None
    idempotency: IdempotencyStore
    limiter: RateLimiter