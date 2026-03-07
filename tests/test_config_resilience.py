import pytest

from infergate.config import parse_config
from infergate.resilience import CircuitBreaker, HealthStats

GOOD = """
[[providers]]
name = "a"
type = "mock"
[[providers]]
name = "b"
type = "openai"
base_url = "https://api.example.com/v1"
api_key_env = "B_KEY"
[[models]]
alias = "smart"
strategy = "weighted"
targets = [
  {provider = "a", model = "m1", weight = 3},
  {provider = "b", model = "m2", input_per_mtok = 5},
]
"""


def test_valid_config_and_defaults():
    cfg = parse_config(GOOD)
    assert cfg.gateway.max_attempts == 3 and cfg.guardrails.redact_pii
    assert cfg.models[0].targets[0].weight == 3 and cfg.models[0].strategy == "weighted"


@pytest.mark.parametrize(
    "mutation,fragment",
    [
        (
            lambda t: t.replace('provider = "a", model', 'provider = "zzz", model'),
            "unknown provider",
        ),
        (lambda t: t.replace('name = "b"', 'name = "a"'), "unique"),
        (
            lambda t: t.replace('base_url = "https://api.example.com/v1"', 'base_url = "ftp://x"'),
            "http",
        ),
        (lambda t: t.replace('strategy = "weighted"', 'strategy = "magic"'), "strategy"),
        (lambda t: t.replace("weight = 3", "weight = 0"), "weight"),
        (
            lambda t: t + '[[models]]\nalias = "smart"\ntargets = [{provider="a", model="x"}]',
            "aliases must be unique",
        ),
        (lambda t: "not = [valid", "invalid TOML"),
        (
            lambda t: t.replace(
                'type = "openai"\nbase_url = "https://api.example.com/v1"', 'type = "openai"'
            ),
            "base_url",
        ),
    ],
)
def test_invalid_configs_rejected(mutation, fragment):
    with pytest.raises(ValueError, match=fragment):
        parse_config(mutation(GOOD))


def test_api_key_comes_from_environment(monkeypatch):
    monkeypatch.setenv("B_KEY", "secret")
    assert parse_config(GOOD).providers[1].api_key() == "secret"
    assert parse_config(GOOD).providers[0].api_key() == ""


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


def test_breaker_opens_half_opens_and_recovers():
    clock = Clock()
    b = CircuitBreaker(failure_threshold=3, recovery_s=10, clock=clock)
    assert b.state == "closed" and b.allow()
    for _ in range(3):
        b.record_failure()
    assert b.state == "open" and not b.allow()
    clock.t = 11
    assert b.state == "half_open"
    assert b.allow() and not b.allow()  # a single probe at a time
    b.record_failure()  # failed probe re-opens
    assert b.state == "open"
    clock.t = 25
    assert b.allow()
    b.record_success()
    assert b.state == "closed" and b.failures == 0


def test_success_resets_consecutive_failures():
    b = CircuitBreaker(failure_threshold=3)
    b.record_failure()
    b.record_failure()
    b.record_success()
    b.record_failure()
    assert b.state == "closed"


def test_health_stats_ewma_and_success_rate():
    h = HealthStats()
    h.record(True, 100)
    h.record(True, 200)
    assert h.ewma_latency_ms == pytest.approx(120)
    h.record(False, error="boom")
    assert h.errors == 1 and h.last_error == "boom" and h.success_rate == pytest.approx(2 / 3)
