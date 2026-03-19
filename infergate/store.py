"""Request-log persistence and analytics queries."""

import math
import queue
import sys
import threading
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.orm import sessionmaker

from infergate.db import RequestLog, utcnow

MAX_ROWS = 100_000


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(len(s) - 1, max(0, math.ceil(q * len(s)) - 1))]


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


class LogStore:
    """Request logs are written by one background thread in batches, so the request path never
    waits on (or fails because of) the database. Reads call ``flush()`` first."""

    BATCH = 200

    def __init__(self, sessions: sessionmaker, max_queue: int = 50_000):
        self.sessions = sessions
        self._q: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=max_queue)
        self.dropped = 0
        self.write_errors = 0
        self._thread = threading.Thread(target=self._writer, name="log-writer", daemon=True)
        self._thread.start()

    _DEFAULTS: dict[str, Any] = {
        "key_id": None, "provider": "", "upstream_model": "", "error": None, "ttft_ms": None,
        "latency_ms": 0.0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0,
        "attempts": 0, "cached": False, "stream": False, "flags": [], "preview": None,
    }  # fmt: skip

    def record(self, **fields: Any) -> None:
        # Every row carries the same keys so a batch can use a single executemany insert.
        row = {**self._DEFAULTS, "ts": utcnow(), **fields}
        try:
            self._q.put_nowait(row)
        except queue.Full:  # shed load instead of blocking user traffic
            self.dropped += 1

    def _writer(self) -> None:
        stop = False
        while not stop:
            gets, batch = 1, []
            item = self._q.get()
            if item is None:
                stop = True
            else:
                batch.append(item)
            while not stop and len(batch) < self.BATCH:
                try:
                    nxt = self._q.get_nowait()
                except queue.Empty:
                    break
                gets += 1
                if nxt is None:
                    stop = True
                else:
                    batch.append(nxt)
            if batch:
                try:
                    with self.sessions() as db:
                        db.execute(insert(RequestLog), batch)  # one executemany per batch
                        db.commit()
                except Exception as exc:  # never let logging kill the writer
                    self.write_errors += len(batch)
                    print(
                        f"infergate: failed to write {len(batch)} log rows: {exc}", file=sys.stderr
                    )
            for _ in range(gets):  # one task_done per get, so flush() can join the queue
                self._q.task_done()

    def flush(self) -> None:
        self._q.join()

    def close(self) -> None:
        self._q.put(None)
        self._thread.join(timeout=10)

    def recent(
        self,
        limit: int = 100,
        model: str | None = None,
        provider: str | None = None,
        status: str | None = None,
        key_id: int | None = None,
    ) -> list[dict[str, Any]]:
        self.flush()
        q = select(RequestLog).order_by(RequestLog.id.desc()).limit(min(max(limit, 1), 500))
        if model:
            q = q.where(RequestLog.model == model)
        if provider:
            q = q.where(RequestLog.provider == provider)
        if key_id is not None:
            q = q.where(RequestLog.key_id == key_id)
        if status == "error":
            q = q.where(RequestLog.status >= 400)
        elif status == "ok":
            q = q.where(RequestLog.status < 400)
        with self.sessions() as db:
            rows = list(db.scalars(q))
        return [
            {
                "id": r.id,
                "ts": _aware(r.ts).isoformat(),
                "key_id": r.key_id,
                "model": r.model,
                "provider": r.provider,
                "upstream_model": r.upstream_model,
                "status": r.status,
                "error": r.error,
                "latency_ms": round(r.latency_ms, 1),
                "ttft_ms": None if r.ttft_ms is None else round(r.ttft_ms, 1),
                "prompt_tokens": r.prompt_tokens,
                "completion_tokens": r.completion_tokens,
                "cost_usd": r.cost_usd,
                "attempts": r.attempts,
                "cached": r.cached,
                "stream": r.stream,
                "flags": r.flags,
                "preview": r.preview,
            }
            for r in rows
        ]

    def stats(self, window_minutes: int = 60, buckets: int = 30) -> dict[str, Any]:
        self.flush()
        window_minutes = min(max(window_minutes, 1), 60 * 24 * 30)
        now = datetime.now(UTC)
        start = now - timedelta(minutes=window_minutes)
        with self.sessions() as db:
            rows = list(
                db.execute(
                    select(
                        RequestLog.ts,
                        RequestLog.model,
                        RequestLog.provider,
                        RequestLog.status,
                        RequestLog.latency_ms,
                        RequestLog.ttft_ms,
                        RequestLog.prompt_tokens,
                        RequestLog.completion_tokens,
                        RequestLog.cost_usd,
                        RequestLog.cached,
                        RequestLog.attempts,
                    )
                    .where(RequestLog.ts >= start)
                    .order_by(RequestLog.ts)
                    .limit(MAX_ROWS)
                )
            )
        span = (window_minutes * 60) / buckets
        series: list[dict[str, Any]] = [
            {
                "t": (start + timedelta(seconds=i * span)).isoformat(),
                "requests": 0,
                "errors": 0,
                "cost": 0.0,
            }
            for i in range(buckets)
        ]
        lat_by: dict[str, list[float]] = defaultdict(list)
        per_model: dict[str, dict[str, Any]] = defaultdict(lambda: defaultdict(float))
        per_provider: dict[str, dict[str, Any]] = defaultdict(lambda: defaultdict(float))
        statuses: dict[str, int] = defaultdict(int)
        all_lat: list[float] = []
        ttfts: list[float] = []
        totals: dict[str, float] = defaultdict(float)
        for ts, model, provider, status, lat, ttft, pt, ct, cost, cached, attempts in rows:
            idx = min(buckets - 1, max(0, int((_aware(ts) - start).total_seconds() // span)))
            err = status >= 400
            series[idx]["requests"] += 1
            series[idx]["errors"] += int(err)
            series[idx]["cost"] += cost
            totals["requests"] += 1
            totals["errors"] += int(err)
            totals["cached"] += int(cached)
            totals["prompt"] += pt
            totals["completion"] += ct
            totals["cost"] += cost
            totals["failovers"] += int(attempts > 1)
            statuses[str(status)] += 1
            if not cached and not err:
                all_lat.append(lat)
                lat_by[model].append(lat)
            if ttft is not None:
                ttfts.append(ttft)
            for bucket, name in ((per_model, model), (per_provider, provider or "(none)")):
                b = bucket[name]
                b["requests"] += 1
                b["errors"] += int(err)
                b["cost"] += cost
                b["tokens"] += pt + ct
        n = totals["requests"]
        for s in series:
            s["cost"] = round(s["cost"], 6)
        return {
            "window_minutes": window_minutes,
            "totals": {
                "requests": int(n),
                "errors": int(totals["errors"]),
                "error_rate": round(totals["errors"] / n, 4) if n else 0.0,
                "cache_hit_rate": round(totals["cached"] / n, 4) if n else 0.0,
                "failovers": int(totals["failovers"]),
                "prompt_tokens": int(totals["prompt"]),
                "completion_tokens": int(totals["completion"]),
                "cost_usd": round(totals["cost"], 6),
                "latency_p50_ms": round(percentile(all_lat, 0.5), 1),
                "latency_p95_ms": round(percentile(all_lat, 0.95), 1),
                "latency_p99_ms": round(percentile(all_lat, 0.99), 1),
                "ttft_avg_ms": round(sum(ttfts) / len(ttfts), 1) if ttfts else None,
            },
            "series": series,
            "status_codes": dict(sorted(statuses.items())),
            "by_model": [
                {
                    "model": m,
                    **{k: (round(v, 6) if k == "cost" else int(v)) for k, v in d.items()},
                    "latency_p95_ms": round(percentile(lat_by[m], 0.95), 1),
                }
                for m, d in sorted(per_model.items(), key=lambda kv: -kv[1]["requests"])
            ],
            "by_provider": [
                {
                    "provider": p,
                    **{k: (round(v, 6) if k == "cost" else int(v)) for k, v in d.items()},
                }
                for p, d in sorted(per_provider.items(), key=lambda kv: -kv[1]["requests"])
            ],
        }
