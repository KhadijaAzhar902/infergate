"""In-process load test: N concurrent chat requests through the full gateway pipeline.

Usage: python scripts/loadtest.py [requests] [concurrency] [primary_failure_rate]
"""

import asyncio
import sys
import tempfile
import time
from pathlib import Path

import httpx

from infergate.app import create_app
from infergate.config import Env, parse_config
from infergate.providers.mock import MockProvider

CONFIG = """
[gateway]
retry_backoff_ms = 0
breaker_failures = 1000
cache_ttl_seconds = 0
[guardrails]
redact_pii = true
[[providers]]
name = "primary"
type = "mock"
[[providers]]
name = "secondary"
type = "mock"
[[models]]
alias = "m"
strategy = "priority"
targets = [{provider = "primary", model = "a"}, {provider = "secondary", model = "b"}]
"""


async def run(total: int, concurrency: int, failure_rate: float) -> dict:
    cfg = parse_config(CONFIG)
    provs = {
        "primary": MockProvider("primary", latency_ms=5, failure_rate=failure_rate, seed=1),
        "secondary": MockProvider("secondary", latency_ms=5, seed=2),
    }
    tmp = Path(tempfile.mkdtemp())
    env = Env(database_url=f"sqlite:///{tmp / 'load.db'}", admin_key="x", _env_file=None)
    app = create_app(cfg, env, provs)
    _, secret = app.state.keys.create("load", rpm=10_000_000)
    headers = {"Authorization": f"Bearer {secret}"}
    sem = asyncio.Semaphore(concurrency)
    latencies: list[float] = []
    statuses: dict[int, int] = {}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:

        async def one(i: int) -> None:
            async with sem:
                t0 = time.perf_counter()
                r = await c.post(
                    "/v1/chat/completions",
                    json={"model": "m", "messages": [{"role": "user", "content": f"request {i}"}]},
                    headers=headers,
                )
                latencies.append((time.perf_counter() - t0) * 1000)
                statuses[r.status_code] = statuses.get(r.status_code, 0) + 1

        t0 = time.perf_counter()
        await asyncio.gather(*(one(i) for i in range(total)))
        elapsed = time.perf_counter() - t0
    logged = len(app.state.store.recent(limit=500)) if total <= 500 else None
    latencies.sort()
    return {
        "requests": total,
        "concurrency": concurrency,
        "elapsed_s": round(elapsed, 2),
        "rps": round(total / elapsed, 1),
        "p50_ms": round(latencies[len(latencies) // 2], 1),
        "p95_ms": round(latencies[int(len(latencies) * 0.95) - 1], 1),
        "statuses": statuses,
        "logged": logged,
        "primary_errors": app.state.router.stats["primary"].errors,
    }


def main() -> None:
    total = int(sys.argv[1]) if len(sys.argv) > 1 else 500
    conc = int(sys.argv[2]) if len(sys.argv) > 2 else 50
    fail = float(sys.argv[3]) if len(sys.argv) > 3 else 0.3
    print(asyncio.run(run(total, conc, fail)))


if __name__ == "__main__":
    main()
