"""Adapter for any OpenAI-compatible API (OpenAI, Azure-style gateways, Ollama, vLLM, Groq...)."""

from collections.abc import AsyncIterator
from typing import Any

import httpx

from infergate.errors import ProviderError
from infergate.providers.base import (
    Provider,
    iter_sse,
    loads,
    raise_for_upstream,
    wrap_transport_error,
)
from infergate.schemas import ChatRequest


class OpenAICompatProvider(Provider):
    type = "openai"

    def __init__(
        self,
        name: str,
        base_url: str,
        api_key: str = "",
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        super().__init__(name)
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), headers=headers, timeout=timeout, transport=transport
        )

    def _body(self, upstream_model: str, req: ChatRequest, stream: bool) -> dict[str, Any]:
        body = req.model_dump(exclude_none=True, mode="json")
        body["model"] = upstream_model
        body["stream"] = stream
        if stream:
            body["stream_options"] = {"include_usage": True}
        return body

    async def chat(self, upstream_model: str, req: ChatRequest) -> dict[str, Any]:
        try:
            resp = await self.client.post(
                "/chat/completions", json=self._body(upstream_model, req, False)
            )
        except httpx.HTTPError as exc:
            raise wrap_transport_error(exc, self.name) from exc
        raise_for_upstream(resp, self.name)
        try:
            data = resp.json()
            data["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderError(f"{self.name} returned a malformed completion") from exc
        return data

    async def stream(self, upstream_model: str, req: ChatRequest) -> AsyncIterator[dict[str, Any]]:
        try:
            async with self.client.stream(
                "POST", "/chat/completions", json=self._body(upstream_model, req, True)
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    raise_for_upstream(resp, self.name)
                async for _, data in iter_sse(resp):
                    if data == "[DONE]":
                        return
                    yield loads(data, self.name)
        except httpx.HTTPError as exc:
            raise wrap_transport_error(exc, self.name) from exc

    async def aclose(self) -> None:
        await self.client.aclose()
