"""Concurrency checks: failover under load, no lost logs, no database lock errors."""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import loadtest  # noqa: E402

pytestmark = pytest.mark.slow


def test_300_concurrent_requests_with_flaky_primary_all_succeed_and_all_are_logged():
    r = asyncio.run(loadtest.run(300, 60, 0.3))
    assert r["statuses"] == {200: 300}
    assert r["logged"] == 300
    assert r["primary_errors"] > 30  # failover really happened
    assert r["p95_ms"] < 5000


def test_total_primary_outage_is_masked_by_secondary():
    r = asyncio.run(loadtest.run(100, 20, 1.0))
    assert r["statuses"] == {200: 100} and r["logged"] == 100
