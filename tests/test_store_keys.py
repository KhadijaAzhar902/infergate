import threading
from datetime import UTC, datetime, timedelta

import pytest

from infergate.db import init_db, make_engine
from infergate.errors import AuthError, BudgetExceeded, Forbidden
from infergate.keys import KeyService
from infergate.metrics import Metrics
from infergate.store import LogStore, percentile


@pytest.fixture
def sessions(tmp_path):
    return init_db(make_engine(f"sqlite:///{tmp_path / 't.db'}"))


def test_percentile():
    assert percentile([], 0.5) == 0
    assert percentile([5], 0.99) == 5
    assert percentile(list(range(1, 101)), 0.95) == 95


def test_key_lifecycle_and_hashing(sessions):
    ks = KeyService(sessions)
    row, secret = ks.create("ci", rpm=10, allowed_models=["smart"])
    assert secret.startswith("ig_") and row.key_hash != secret and secret not in str(ks.list())
    info = ks.authenticate(secret)
    assert info.name == "ci" and info.rpm == 10
    info.check_model("smart")
    with pytest.raises(Forbidden):
        info.check_model("other")
    assert ks.revoke(row.id) and not ks.revoke(999)
    with pytest.raises(AuthError):
        ks.authenticate(secret)


@pytest.mark.parametrize("bad", ["", "nope", "ig_wrong", "sk-123"])
def test_invalid_secrets_rejected(sessions, bad):
    with pytest.raises(AuthError):
        KeyService(sessions).authenticate(bad)


@pytest.mark.parametrize(
    "kw", [{"name": " "}, {"name": "x", "rpm": 0}, {"name": "x", "monthly_budget_usd": -1}]
)
def test_key_validation(sessions, kw):
    with pytest.raises(ValueError):
        KeyService(sessions).create(**kw)


def log(store, **kw):
    base = dict(
        model="smart",
        provider="a",
        upstream_model="m",
        status=200,
        latency_ms=100.0,
        prompt_tokens=10,
        completion_tokens=20,
        cost_usd=0.01,
        attempts=1,
        cached=False,
        stream=False,
        flags=[],
    )
    store.record(**{**base, **kw})


def test_budget_enforced_from_tracked_spend(sessions):
    ks, store = KeyService(sessions), LogStore(sessions)
    row, secret = ks.create("b", monthly_budget_usd=0.05)
    info = ks.authenticate(secret)
    ks.check_budget(info)
    for _ in range(5):
        ks.add_spend(row.id, 0.01)
        log(store, key_id=row.id)
    with pytest.raises(BudgetExceeded):
        ks.check_budget(info)
    assert ks.list()[0]["spent_this_month_usd"] == pytest.approx(0.05)


def test_spend_is_seeded_from_the_log_after_restart_and_ignores_old_months(sessions):
    ks, store = KeyService(sessions), LogStore(sessions)
    row, _ = ks.create("b", monthly_budget_usd=1)
    log(store, key_id=row.id, cost_usd=0.25)
    log(store, key_id=row.id, ts=datetime.now(UTC) - timedelta(days=62), cost_usd=100)
    store.flush()
    assert KeyService(sessions).spend_this_month(row.id) == pytest.approx(0.25)


def test_revocation_beats_the_auth_cache(sessions):
    ks = KeyService(sessions)
    row, secret = ks.create("c")
    assert ks.authenticate(secret).name == "c" and ks.authenticate(secret).name == "c"  # cached
    ks.revoke(row.id)
    with pytest.raises(AuthError):
        ks.authenticate(secret)


def test_log_writer_batches_flushes_and_survives_failures(sessions, capsys):
    store = LogStore(sessions)
    for i in range(450):
        log(store, latency_ms=float(i))
    store.flush()
    assert len(store.recent(limit=500)) == 450 and store.dropped == 0
    store.record(model=None)  # violates NOT NULL: the batch fails, the writer must survive
    store.flush()
    assert store.write_errors == 1 and "failed to write" in capsys.readouterr().err
    log(store)
    store.flush()
    assert len(store.recent(limit=500)) == 451
    store.close()


def test_full_queue_sheds_load_instead_of_blocking(sessions):
    store = LogStore(sessions, max_queue=1)
    gate = threading.Event()
    orig = store.sessions
    store.sessions = lambda: (gate.wait(5), orig())[1]  # stall the writer
    for _ in range(50):
        log(store)
    assert store.dropped > 0
    gate.set()
    store.flush()


def test_stats_aggregation(sessions):
    store = LogStore(sessions)
    for i in range(10):
        log(store, latency_ms=100 + i * 10)
    log(store, status=502, provider="b", error="boom", latency_ms=5, cost_usd=0)
    log(store, cached=True, latency_ms=1, cost_usd=0)
    log(store, attempts=2, provider="b", model="fast", ttft_ms=30)
    s = store.stats(60)
    t = s["totals"]
    assert t["requests"] == 13 and t["errors"] == 1 and t["failovers"] == 1
    assert t["error_rate"] == pytest.approx(1 / 13, abs=1e-3) and t["cache_hit_rate"] > 0
    assert t["latency_p50_ms"] == 100 or 100 <= t["latency_p50_ms"] <= 200
    assert t["ttft_avg_ms"] == 30
    assert sum(b["requests"] for b in s["series"]) == 13 and len(s["series"]) == 30
    assert {m["model"] for m in s["by_model"]} == {"smart", "fast"}
    assert s["status_codes"] == {"200": 12, "502": 1}
    assert {p["provider"] for p in s["by_provider"]} == {"a", "b"}


def test_recent_filters(sessions):
    store = LogStore(sessions)
    log(store)
    log(store, status=500, provider="b")
    log(store, model="fast")
    assert len(store.recent()) == 3
    assert len(store.recent(status="error")) == 1 and len(store.recent(status="ok")) == 2
    assert len(store.recent(model="fast")) == 1 and len(store.recent(provider="b")) == 1
    assert store.recent(limit=1)[0]["model"] == "fast"  # newest first


def test_empty_stats(sessions):
    s = LogStore(sessions).stats(5)
    assert s["totals"]["requests"] == 0 and s["by_model"] == []


def test_prometheus_rendering():
    m = Metrics()
    m.observe('sm"art', "a", 200, 120, 10, 20, 0.5, False)
    m.observe("smart", "a", 502, 9000, 0, 0, 0, False)
    text = m.render([("infergate_up", {"provider": "a"}, 1)])
    assert 'infergate_requests_total{model="sm\\"art"' in text
    assert 'infergate_request_duration_ms_bucket{model="smart",le="+Inf"} 1' in text
    assert 'infergate_up{provider="a"} 1' in text
