"""Circuit breaker and per-provider health statistics."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field


class CircuitBreaker:
    """Closed -> open after N consecutive failures -> half-open after a cool-down (one probe)."""

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.failure_threshold = failure_threshold
        self.recovery_s = recovery_s
        self._clock = clock
        self.failures = 0
        self.opened_at: float | None = None
        self._probe_in_flight = False

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        if self._clock() - self.opened_at >= self.recovery_s:
            return "half_open"
        return "open"

    def allow(self) -> bool:
        s = self.state
        if s == "closed":
            return True
        if s == "half_open" and not self._probe_in_flight:
            self._probe_in_flight = True  # exactly one trial request at a time
            return True
        return False

    def record_success(self) -> None:
        self.failures, self.opened_at, self._probe_in_flight = 0, None, False

    def record_failure(self) -> None:
        self._probe_in_flight = False
        self.failures += 1
        if self.opened_at is not None or self.failures >= self.failure_threshold:
            self.opened_at = self._clock()  # (re)open and restart the cool-down

    def release_probe(self) -> None:
        """A probe ended without a verdict (e.g. client error); allow another."""
        self._probe_in_flight = False


@dataclass
class HealthStats:
    """Rolling provider stats used for least-latency routing and the dashboard."""

    alpha: float = 0.2
    ewma_latency_ms: float | None = None
    requests: int = 0
    errors: int = 0
    last_error: str | None = None
    recent: list[bool] = field(default_factory=list)

    def record(self, ok: bool, latency_ms: float | None = None, error: str | None = None) -> None:
        self.requests += 1
        self.recent = (self.recent + [ok])[-50:]
        if ok and latency_ms is not None:
            prev = self.ewma_latency_ms
            self.ewma_latency_ms = (
                latency_ms if prev is None else prev + self.alpha * (latency_ms - prev)
            )
        if not ok:
            self.errors += 1
            self.last_error = error

    @property
    def success_rate(self) -> float:
        return sum(self.recent) / len(self.recent) if self.recent else 1.0
