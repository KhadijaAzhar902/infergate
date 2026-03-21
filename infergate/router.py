"""Model routing: strategy-ordered targets, retries with backoff, failover and circuit breaking."""

import asyncio
import random
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from infergate.config import AppConfig, ModelConfig, TargetConfig
from infergate.errors import AllProvidersFailed, ProviderError, UnknownModel
from infergate.providers.base import Provider
from infergate.resilience import CircuitBreaker, HealthStats
from infergate.schemas import ChatRequest, Usage, estimate_tokens


@dataclass
class Target:
    provider: Provider
    cfg: TargetConfig
    breaker: CircuitBreaker
    stats: HealthStats

    @property
    def price(self) -> float:
        return self.cfg.input_per_mtok + self.cfg.output_per_mtok


@dataclass
class Route:
    cfg: ModelConfig
    targets: list[Target]
    rr: int = 0


@dataclass
class Outcome:
    """Result of a routed call (also used to describe failures in request logs)."""

    provider: str = ""
    upstream_model: str = ""
    attempts: int = 0
    latency_ms: float = 0.0
    ttft_ms: float | None = None
    usage: Usage = field(default_factory=Usage)
    cost_usd: float = 0.0
    errors: list[str] = field(default_factory=list)
    response: dict[str, Any] | None = None


def cost_usd(target: TargetConfig, usage: Usage) -> float:
    return round(
        usage.prompt_tokens * target.input_per_mtok / 1e6
        + usage.completion_tokens * target.output_per_mtok / 1e6,
        8,
    )


def usage_from(data: dict[str, Any], fallback_prompt: str, completion_text: str) -> Usage:
    u = data.get("usage") or {}
    p, c = u.get("prompt_tokens"), u.get("completion_tokens")
    return Usage(
        prompt_tokens=int(p) if isinstance(p, int) else estimate_tokens(fallback_prompt),
        completion_tokens=int(c) if isinstance(c, int) else estimate_tokens(completion_text),
    )


class Router:
    def __init__(
        self,
        cfg: AppConfig,
        providers: dict[str, Provider],
        rng: random.Random | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ):
        self.cfg = cfg
        self.providers = providers
        self.rng = rng or random.Random()  # noqa: S311 - load balancing, not security
        self._sleep = sleep
        g = cfg.gateway
        self.stats: dict[str, HealthStats] = {p: HealthStats() for p in providers}
        self.breakers: dict[str, CircuitBreaker] = {
            p: CircuitBreaker(g.breaker_failures, g.breaker_recovery_s) for p in providers
        }
        self.routes: dict[str, Route] = {
            m.alias: Route(
                m,
                [
                    Target(
                        providers[t.provider], t, self.breakers[t.provider], self.stats[t.provider]
                    )
                    for t in m.targets
                ],
            )
            for m in cfg.models
        }

    def route(self, alias: str) -> Route:
        try:
            return self.routes[alias]
        except KeyError:
            raise UnknownModel(f"model '{alias}' is not configured") from None

    def order(self, route: Route) -> list[Target]:
        """Targets in the order they should be tried, per the route strategy."""
        ts = list(route.targets)
        s = route.cfg.strategy
        if s == "round_robin":
            k = route.rr % len(ts)
            route.rr += 1
            ts = ts[k:] + ts[:k]
        elif s == "weighted":
            # Weighted random permutation: higher weight -> likelier first, rest remain failovers.
            ts.sort(key=lambda t: self.rng.random() ** (1.0 / t.cfg.weight), reverse=True)
        elif s == "least_latency":
            ts.sort(
                key=lambda t: t.stats.ewma_latency_ms if t.stats.ewma_latency_ms is not None else -1
            )
        elif s == "lowest_cost":
            ts.sort(key=lambda t: t.price)
        return ts

    def _candidates(self, route: Route) -> list[Target]:
        ordered = self.order(route)
        open_ = [t for t in ordered if t.breaker.state == "open"]
        usable = [t for t in ordered if t not in open_]
        if not usable:
            raise AllProvidersFailed(
                f"all providers for '{route.cfg.alias}' are unavailable (circuit open)"
            )
        return usable

    async def _backoff(self, attempt: int) -> None:
        base = self.cfg.gateway.retry_backoff_ms / 1000
        if base:
            await self._sleep(min(base * 2**attempt, 5.0) * (0.5 + self.rng.random() / 2))

    async def complete(self, req: ChatRequest) -> Outcome:
        route = self.route(req.model)
        out = Outcome()
        timeout = self.cfg.gateway.request_timeout_s
        for target in self._candidates(route)[: self.cfg.gateway.max_attempts]:
            if not target.breaker.allow():
                continue
            out.attempts += 1
            started = time.perf_counter()
            try:
                async with asyncio.timeout(timeout):
                    data = await target.provider.chat(target.cfg.model, req)
            except (ProviderError, TimeoutError) as exc:
                err = exc if isinstance(exc, ProviderError) else ProviderError("request timed out")
                if not err.retryable:
                    target.breaker.release_probe()
                    out.errors.append(f"{target.provider.name}: {err.message}")
                    raise
                self._fail(target, out, err.message)
                await self._backoff(out.attempts - 1)
                continue
            ms = (time.perf_counter() - started) * 1000
            text = data["choices"][0]["message"].get("content") or ""
            usage = usage_from(data, req.prompt_text(), text)
            target.breaker.record_success()
            target.stats.record(True, ms)
            out.provider, out.upstream_model = target.provider.name, target.cfg.model
            out.latency_ms, out.usage, out.response = ms, usage, data
            out.cost_usd = cost_usd(target.cfg, usage)
            return out
        raise self._failure(route, out)

    async def stream(self, req: ChatRequest, out: Outcome) -> AsyncIterator[dict[str, Any]]:
        """Yield chunks. Failover is only possible before the first chunk reaches the client."""
        route = self.route(req.model)
        timeout = self.cfg.gateway.request_timeout_s
        for target in self._candidates(route)[: self.cfg.gateway.max_attempts]:
            if not target.breaker.allow():
                continue
            out.attempts += 1
            started = time.perf_counter()
            sent, text_parts, final_usage = False, [], None
            try:
                async with asyncio.timeout(timeout):
                    async for c in target.provider.stream(target.cfg.model, req):
                        if not sent:
                            out.ttft_ms = (time.perf_counter() - started) * 1000
                            out.provider, out.upstream_model = (
                                target.provider.name,
                                target.cfg.model,
                            )
                        sent = True
                        for ch in c.get("choices", []):
                            text_parts.append((ch.get("delta") or {}).get("content") or "")
                        final_usage = c.get("usage") or final_usage
                        yield c
            except (ProviderError, TimeoutError) as exc:
                err = exc if isinstance(exc, ProviderError) else ProviderError("request timed out")
                if sent:  # cannot fail over mid-stream; record and surface
                    self._fail(target, out, err.message)
                    raise
                if not err.retryable:
                    target.breaker.release_probe()
                    raise
                self._fail(target, out, err.message)
                await self._backoff(out.attempts - 1)
                continue
            ms = (time.perf_counter() - started) * 1000
            text = "".join(text_parts)
            usage = usage_from({"usage": final_usage}, req.prompt_text(), text)
            target.breaker.record_success()
            target.stats.record(True, ms)
            out.latency_ms, out.usage = ms, usage
            out.cost_usd = cost_usd(target.cfg, usage)
            return
        raise self._failure(route, out)

    def _fail(self, target: Target, out: Outcome, message: str) -> None:
        target.breaker.record_failure()
        target.stats.record(False, error=message)
        out.errors.append(f"{target.provider.name}: {message}")

    @staticmethod
    def _failure(route: Route, out: Outcome) -> AllProvidersFailed:
        """Client message names no upstream output; the detail goes to logs only."""
        detail = "; ".join(out.errors[-3:]) or "no provider was available"
        if not out.attempts:
            msg = f"all providers for '{route.cfg.alias}' are unavailable (circuit open)"
        else:
            msg = f"all providers failed for '{route.cfg.alias}' after {out.attempts} attempt(s)"
        return AllProvidersFailed(msg, detail)

    def snapshot(self) -> list[dict[str, Any]]:
        """Provider health for the dashboard."""
        rows = []
        for name, p in self.providers.items():
            s, b = self.stats[name], self.breakers[name]
            rows.append(
                {
                    "name": name,
                    "type": p.type,
                    "circuit": b.state,
                    "consecutive_failures": b.failures,
                    "requests": s.requests,
                    "errors": s.errors,
                    "success_rate": round(s.success_rate, 3),
                    "ewma_latency_ms": None
                    if s.ewma_latency_ms is None
                    else round(s.ewma_latency_ms, 1),
                    "last_error": s.last_error,
                    "chaos": {"latency_ms": p.latency_ms, "failure_rate": p.failure_rate}
                    if p.type == "mock"
                    else None,
                }
            )
        return rows
