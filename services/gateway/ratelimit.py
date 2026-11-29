"""In-process token-bucket rate limiting (simplified Wave 1 baseline).

One bucket per authenticated principal. Single-tenant deployments therefore
have one effective bucket. Distributed/per-IP limiting and persistent audit
are deferred (see services/gateway/README.md).
"""
from __future__ import annotations

import time
from typing import Callable


class TokenBucket:
    def __init__(
        self,
        capacity: float,
        refill_per_sec: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.capacity = max(1.0, float(capacity))
        self.refill_per_sec = max(1e-6, float(refill_per_sec))
        self._clock = clock
        self._tokens = self.capacity
        self._last = clock()

    def consume(self) -> float:
        """Take one token; return 0 when allowed, else seconds until a token exists."""
        now = self._clock()
        self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.refill_per_sec)
        self._last = now
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return 0.0
        return (1.0 - self._tokens) / self.refill_per_sec


class RateLimiter:
    def __init__(self, capacity: float, refill_per_sec: float) -> None:
        self.capacity = capacity
        self.refill_per_sec = refill_per_sec
        self._buckets: dict[str, TokenBucket] = {}

    def check(self, principal_id: str) -> float:
        bucket = self._buckets.get(principal_id)
        if bucket is None:
            bucket = TokenBucket(self.capacity, self.refill_per_sec)
            self._buckets[principal_id] = bucket
        return bucket.consume()