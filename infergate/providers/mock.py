"""Deterministic in-process provider for demos, load tests and failure-injection ("chaos")."""

import asyncio
import random
from collections.abc import AsyncIterator
from typing import Any

from infergate.errors import ProviderError
from infergate.providers.base import Provider
from infergate.schemas import ChatRequest, Usage, chunk, completion, estimate_tokens, new_id


class MockProvider(Provider):
    type = "mock"

    def __init__(
        self,
        name: str,
        latency_ms: float = 20.0,
        failure_rate: float = 0.0,
        seed: int | None = None,
    ):
        super().__init__(name)
        self.latency_ms = latency_ms
        self.failure_rate = failure_rate
        self._rng = random.Random(seed)  # noqa: S311 - not security sensitive

    def set_chaos(self, latency_ms: float | None = None, failure_rate: float | None = None) -> None:
        if latency_ms is not None:
            self.latency_ms = max(0.0, latency_ms)
        if failure_rate is not None:
            self.failure_rate = min(1.0, max(0.0, failure_rate))

    def _reply(self, upstream_model: str, req: ChatRequest) -> str:
        last = next((m.text() for m in reversed(req.messages) if m.role == "user"), "")
        return f"[{self.name}/{upstream_model}] You said: {last[:400]}"

    async def _gate(self) -> None:
        await asyncio.sleep(self.latency_ms / 1000)
        if self._rng.random() < self.failure_rate:
            raise ProviderError(
                f"{self.name} simulated failure", retryable=True, upstream_status=503
            )

    async def chat(self, upstream_model: str, req: ChatRequest) -> dict[str, Any]:
        await self._gate()
        text = self._reply(upstream_model, req)
        usage = Usage(
            prompt_tokens=estimate_tokens(req.prompt_text()),
            completion_tokens=estimate_tokens(text),
        )
        return completion(upstream_model, text, usage)

    async def stream(self, upstream_model: str, req: ChatRequest) -> AsyncIterator[dict[str, Any]]:
        await self._gate()
        cid, text = new_id(), self._reply(upstream_model, req)
        yield chunk(upstream_model, cid, {"role": "assistant", "content": ""})
        for word in text.split(" "):
            await asyncio.sleep(min(self.latency_ms, 40) / 4000)
            yield chunk(upstream_model, cid, {"content": word + " "})
        final = chunk(upstream_model, cid, {}, "stop")
        usage = Usage(
            prompt_tokens=estimate_tokens(req.prompt_text()),
            completion_tokens=estimate_tokens(text),
        )
        final["usage"] = {
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "total_tokens": usage.total_tokens,
        }
        yield final
