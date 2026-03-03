"""Adapter translating OpenAI-style chat requests to the Anthropic Messages API and back."""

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
from infergate.schemas import ChatRequest, Usage, chunk, completion, new_id

STOP_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
}
DEFAULT_MAX_TOKENS = 1024


class AnthropicProvider(Provider):
    type = "anthropic"

    def __init__(
        self,
        name: str,
        base_url: str = "https://api.anthropic.com",
        api_key: str = "",
        timeout: float = 60.0,
        version: str = "2023-06-01",
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        super().__init__(name)
        headers = {"anthropic-version": version, "content-type": "application/json"}
        if api_key:
            headers["x-api-key"] = api_key
        self.client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), headers=headers, timeout=timeout, transport=transport
        )

    @staticmethod
    def translate(upstream_model: str, req: ChatRequest, stream: bool) -> dict[str, Any]:
        system = "\n".join(m.text() for m in req.messages if m.role in ("system", "developer"))
        messages = [
            {"role": "assistant" if m.role == "assistant" else "user", "content": m.text()}
            for m in req.messages
            if m.role not in ("system", "developer")
        ]
        body: dict[str, Any] = {
            "model": upstream_model,
            "messages": messages,
            "max_tokens": req.max_tokens or DEFAULT_MAX_TOKENS,
            "stream": stream,
        }
        if system:
            body["system"] = system
        if req.temperature is not None:
            body["temperature"] = min(req.temperature, 1.0)  # Anthropic caps at 1
        if req.top_p is not None:
            body["top_p"] = req.top_p
        if req.stop:
            body["stop_sequences"] = [req.stop] if isinstance(req.stop, str) else req.stop
        return body

    async def chat(self, upstream_model: str, req: ChatRequest) -> dict[str, Any]:
        try:
            resp = await self.client.post(
                "/v1/messages", json=self.translate(upstream_model, req, False)
            )
        except httpx.HTTPError as exc:
            raise wrap_transport_error(exc, self.name) from exc
        raise_for_upstream(resp, self.name)
        try:
            data = resp.json()
            text = "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")
            usage = Usage(
                prompt_tokens=int(data["usage"]["input_tokens"]),
                completion_tokens=int(data["usage"]["output_tokens"]),
            )
            return completion(
                upstream_model,
                text,
                usage,
                STOP_REASONS.get(data.get("stop_reason"), "stop"),
                data.get("id"),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise ProviderError(f"{self.name} returned a malformed message") from exc

    async def stream(self, upstream_model: str, req: ChatRequest) -> AsyncIterator[dict[str, Any]]:
        cid, prompt_tokens, started = new_id(), 0, False
        try:
            async with self.client.stream(
                "POST", "/v1/messages", json=self.translate(upstream_model, req, True)
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    raise_for_upstream(resp, self.name)
                async for event, data in iter_sse(resp):
                    payload = loads(data, self.name)
                    kind = event or payload.get("type")
                    if kind == "message_start":
                        prompt_tokens = int(
                            payload["message"].get("usage", {}).get("input_tokens", 0)
                        )
                        started = True
                        yield chunk(upstream_model, cid, {"role": "assistant", "content": ""})
                    elif (
                        kind == "content_block_delta"
                        and payload["delta"].get("type") == "text_delta"
                    ):
                        yield chunk(upstream_model, cid, {"content": payload["delta"]["text"]})
                    elif kind == "message_delta":
                        out = int(payload.get("usage", {}).get("output_tokens", 0))
                        reason = STOP_REASONS.get(payload["delta"].get("stop_reason"), "stop")
                        final = chunk(upstream_model, cid, {}, reason)
                        final["usage"] = {
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": out,
                            "total_tokens": prompt_tokens + out,
                        }
                        yield final
                    elif kind == "error":
                        raise ProviderError(
                            f"{self.name} stream error: {payload.get('error', {}).get('message')}"
                        )
            if not started:
                raise ProviderError(f"{self.name} closed the stream without a message")
        except httpx.HTTPError as exc:
            raise wrap_transport_error(exc, self.name) from exc

    async def aclose(self) -> None:
        await self.client.aclose()
