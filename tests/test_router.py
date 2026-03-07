import random

import pytest

from infergate.config import parse_config
from infergate.errors import AllProvidersFailed, UnknownModel, UpstreamRejected
from infergate.providers.base import Provider
from infergate.providers.mock import MockProvider
from infergate.router import Outcome, Router, cost_usd
from infergate.schemas import ChatRequest, Usage

pytestmark = pytest.mark.anyio


def build(strategy="priority", n=3, prices=(0, 0, 0), weights=(1, 1, 1), **gw):
    targets = ",".join(
        f'{{provider="p{i}", model="m{i}", weight={weights[i]}, '
        f"input_per_mtok={prices[i]}, output_per_mtok={prices[i]}}}"
        for i in range(n)
    )
    providers = "".join(f'[[providers]]\nname="p{i}"\ntype="mock"\n' for i in range(n))
    gwtxt = "[gateway]\nretry_backoff_ms=0\nbreaker_failures=2\n" + "".join(
        f"{k}={v}\n" for k, v in gw.items()
    )
    cfg = parse_config(
        f'{gwtxt}{providers}[[models]]\nalias="m"\nstrategy="{strategy}"\ntargets=[{targets}]'
    )
    provs = {f"p{i}": MockProvider(f"p{i}", latency_ms=0, seed=i) for i in range(n)}
    return Router(cfg, provs, rng=random.Random(7)), provs


def req(text="hi", **kw):
    return ChatRequest(model="m", messages=[{"role": "user", "content": text}], **kw)


async def test_priority_uses_first_target():
    r, _ = build()
    out = await r.complete(req())
    assert out.provider == "p0" and out.attempts == 1 and out.usage.prompt_tokens > 0


async def test_failover_to_next_target_and_records_errors():
    r, provs = build()
    provs["p0"].set_chaos(failure_rate=1)
    out = await r.complete(req())
    assert out.provider == "p1" and out.attempts == 2 and "p0" in out.errors[0]
    assert r.stats["p0"].errors == 1 and r.stats["p1"].requests == 1


async def test_all_fail_raises_with_summary():
    r, provs = build()
    for p in provs.values():
        p.set_chaos(failure_rate=1)
    with pytest.raises(AllProvidersFailed, match="after 3 attempt"):
        await r.complete(req())


async def test_circuit_opens_and_skips_bad_provider():
    r, provs = build(n=2)
    provs["p0"].set_chaos(failure_rate=1)
    for _ in range(2):  # breaker_failures = 2
        await r.complete(req())
    assert r.breakers["p0"].state == "open"
    before = r.stats["p0"].requests
    out = await r.complete(req())
    assert out.provider == "p1" and out.attempts == 1 and r.stats["p0"].requests == before


async def test_all_circuits_open_fails_fast():
    r, provs = build(n=1)
    provs["p0"].set_chaos(failure_rate=1)
    for _ in range(2):
        with pytest.raises(AllProvidersFailed):
            await r.complete(req())
    with pytest.raises(AllProvidersFailed, match="circuit open"):
        await r.complete(req())


async def test_round_robin_rotates():
    r, _ = build("round_robin")
    seen = [(await r.complete(req())).provider for _ in range(6)]
    assert seen == ["p0", "p1", "p2", "p0", "p1", "p2"]


async def test_weighted_distribution_follows_weights():
    r, _ = build("weighted", weights=(8, 1, 1))
    counts = {"p0": 0, "p1": 0, "p2": 0}
    for _ in range(300):
        counts[(await r.complete(req())).provider] += 1
    assert counts["p0"] > 180 and counts["p1"] > 5 and counts["p2"] > 5


async def test_lowest_cost_and_least_latency():
    r, _ = build("lowest_cost", prices=(10, 1, 5))
    assert (await r.complete(req())).provider == "p1"
    r, provs = build("least_latency")
    r.stats["p0"].record(True, 300)
    r.stats["p1"].record(True, 50)
    r.stats["p2"].record(True, 120)
    assert (await r.complete(req())).provider == "p1"


async def test_unknown_model():
    r, _ = build()
    with pytest.raises(UnknownModel):
        await r.complete(ChatRequest(model="nope", messages=[{"role": "user", "content": "x"}]))


class Rejecting(Provider):
    type = "openai"

    async def chat(self, m, r):
        raise UpstreamRejected("bad request", 400)

    async def stream(self, m, r):
        raise UpstreamRejected("bad request", 400)
        yield {}


async def test_client_errors_do_not_fail_over_or_trip_breaker():
    r, provs = build(n=2)
    provs["p0"] = r.routes["m"].targets[0].provider = Rejecting("p0")
    with pytest.raises(UpstreamRejected):
        await r.complete(req())
    assert r.breakers["p0"].failures == 0 and r.stats["p1"].requests == 0


async def test_timeout_triggers_failover():
    r, provs = build(n=2, request_timeout_s=0.05)
    provs["p0"].set_chaos(latency_ms=500)
    out = await r.complete(req())
    assert out.provider == "p1" and "timed out" in out.errors[0]


async def test_streaming_ttft_usage_and_failover_before_first_chunk():
    r, provs = build(n=2)
    provs["p0"].set_chaos(failure_rate=1)
    out = Outcome()
    chunks = [c async for c in r.stream(req("stream me"), out)]
    assert out.provider == "p1" and out.attempts == 2 and out.ttft_ms is not None
    assert "stream me" in "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    assert out.usage.completion_tokens > 0


async def test_stream_all_fail():
    r, provs = build(n=2)
    for p in provs.values():
        p.set_chaos(failure_rate=1)
    with pytest.raises(AllProvidersFailed):
        [c async for c in r.stream(req(), Outcome())]


def test_cost_math():
    cfg = parse_config(
        '[[providers]]\nname="a"\ntype="mock"\n[[models]]\nalias="m"\n'
        'targets=[{provider="a", model="x", input_per_mtok=3, output_per_mtok=15}]'
    )
    assert (
        cost_usd(
            cfg.models[0].targets[0], Usage(prompt_tokens=1_000_000, completion_tokens=100_000)
        )
        == 4.5
    )


def test_snapshot_exposes_health_and_chaos():
    r, _ = build()
    snap = r.snapshot()
    assert snap[0]["circuit"] == "closed" and snap[0]["chaos"]["failure_rate"] == 0
