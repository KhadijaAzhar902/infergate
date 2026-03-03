"""Provider interface plus shared HTTP/SSE helpers."""

import json
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import Any

import httpx

from infergate.errors import ProviderError, UpstreamRejected
from infergate.schemas import ChatRequest


class Provider(ABC):
    type: str = "base"

    def __init__(self, name: str):
        self.name = name

    @abstractmethod
    async def chat(self, upstream_model: str, req: ChatRequest) -> dict[str, Any]:
        """Return an OpenAI-shaped ``chat.completion`` dict (with ``usage``)."""

    @abstractmethod
    def stream(self, upstream_model: str, req: ChatRequest) -> AsyncIterator[dict[str, Any]]:
        """Yield OpenAI-shaped ``chat.completion.chunk`` dicts; the last may carry ``usage``."""

    async def aclose(self) -> None:  # pragma: no cover - default no-op
        return None


def raise_for_upstream(resp: httpx.Response, provider: str) -> None:
    """Map an HTTP error status to retryable vs. non-retryable gateway errors."""
    if resp.status_code < 400:
        return
    detail = resp.text[:300].replace("\n", " ")
    msg = f"{provider} returned HTTP {resp.status_code}: {detail}"
    # 401/403/404 mean *this* provider is misconfigured; other providers may still work.
    if resp.status_code in (401, 403, 404, 408, 409, 425, 429) or resp.status_code >= 500:
        raise ProviderError(msg, retryable=True, upstream_status=resp.status_code)
    raise UpstreamRejected(msg, resp.status_code)


def wrap_transport_error(exc: Exception, provider: str) -> ProviderError:
    if isinstance(exc, httpx.TimeoutException):
        return ProviderError(f"{provider} timed out", retryable=True)
    return ProviderError(f"{provider} connection failed: {type(exc).__name__}", retryable=True)


async def iter_sse(resp: httpx.Response) -> AsyncIterator[tuple[str | None, str]]:
    """Yield ``(event, data)`` pairs from a server-sent-events response."""
    event: str | None = None
    async for line in resp.aiter_lines():
        if not line:
            event = None
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            yield event, line[5:].strip()


def loads(data: str, provider: str) -> dict[str, Any]:
    try:
        out = json.loads(data)
    except json.JSONDecodeError as exc:
        raise ProviderError(f"{provider} sent invalid JSON", retryable=True) from exc
    if not isinstance(out, dict):
        raise ProviderError(f"{provider} sent an unexpected payload", retryable=True)
    return out
