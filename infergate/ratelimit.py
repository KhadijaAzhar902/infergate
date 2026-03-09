"""Per-key token-bucket rate limiting."""

import time
from collections.abc import Callable
from dataclasses import dataclass

from infergate.errors import RateLimited


@dataclass
class _Bucket:
    tokens: float
    updated: float


class RateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic, max_keys: int = 10_000):
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}
        self._max_keys = max_keys

    def acquire(self, key: str, rpm: int) -> None:
        """Consume one request token or raise ``RateLimited`` with a Retry-After hint."""
        now = self._clock()
        rate = rpm / 60.0
        b = self._buckets.get(key)
        if b is None:
            if len(self._buckets) >= self._max_keys:  # bound memory under key churn
                self._buckets.pop(next(iter(self._buckets)))
            b = self._buckets[key] = _Bucket(float(rpm), now)
        b.tokens = min(float(rpm), b.tokens + (now - b.updated) * rate)
        b.updated = now
        if b.tokens < 1:
            raise RateLimited(
                f"rate limit of {rpm} requests/minute exceeded", retry_after=(1 - b.tokens) / rate
            )
        b.tokens -= 1

    def remaining(self, key: str, rpm: int) -> int:
        b = self._buckets.get(key)
        return rpm if b is None else int(min(float(rpm), b.tokens))
