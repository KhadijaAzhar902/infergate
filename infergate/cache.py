"""Exact-match response cache (TTL + LRU), scoped per API key so tenants never share entries."""

import copy
import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from infergate.schemas import ChatRequest

KEY_FIELDS = ("model", "messages", "temperature", "top_p", "max_tokens", "stop")


def cache_key(scope: str, req: ChatRequest) -> str:
    payload = req.model_dump(mode="json", exclude_none=True, include=set(KEY_FIELDS))
    blob = json.dumps([scope, payload], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def cacheable(req: ChatRequest) -> bool:
    """Only deterministic (temperature 0), non-streaming requests are cached."""
    return not req.stream and req.temperature == 0


class ResponseCache:
    def __init__(self, ttl: float, max_entries: int, clock: Callable[[], float] = time.monotonic):
        self.ttl, self.max_entries, self._clock = ttl, max_entries, clock
        self._data: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    @property
    def enabled(self) -> bool:
        return self.ttl > 0

    def get(self, key: str) -> dict[str, Any] | None:
        entry = self._data.get(key)
        if entry is None or self._clock() - entry[0] > self.ttl:
            if entry is not None:
                del self._data[key]
            self.misses += 1
            return None
        self._data.move_to_end(key)
        self.hits += 1
        return copy.deepcopy(entry[1])

    def put(self, key: str, value: dict[str, Any]) -> None:
        if not self.enabled:
            return
        self._data[key] = (self._clock(), copy.deepcopy(value))
        self._data.move_to_end(key)
        while len(self._data) > self.max_entries:
            self._data.popitem(last=False)

    def clear(self) -> int:
        n = len(self._data)
        self._data.clear()
        return n

    def stats(self) -> dict[str, Any]:
        total = self.hits + self.misses
        return {
            "entries": len(self._data),
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": round(self.hits / total, 3) if total else 0.0,
            "ttl_seconds": self.ttl,
        }
