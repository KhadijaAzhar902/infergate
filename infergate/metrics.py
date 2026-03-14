"""In-process Prometheus-style metrics (counters + latency histogram)."""

import threading
from collections import defaultdict

BUCKETS = (50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000)


def _esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests: dict[tuple[str, str, str], int] = defaultdict(int)
        self.tokens: dict[tuple[str, str], int] = defaultdict(int)
        self.cost: dict[str, float] = defaultdict(float)
        self.cache_hits = 0
        self.guard_blocks = 0
        self.hist: dict[str, list[int]] = defaultdict(lambda: [0] * (len(BUCKETS) + 1))
        self.hist_sum: dict[str, float] = defaultdict(float)

    def observe(
        self,
        model: str,
        provider: str,
        status: int,
        latency_ms: float,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
        cached: bool,
    ) -> None:
        with self._lock:
            self.requests[(model, provider or "none", str(status))] += 1
            self.tokens[(model, "prompt")] += prompt_tokens
            self.tokens[(model, "completion")] += completion_tokens
            self.cost[model] += cost_usd
            self.cache_hits += int(cached)
            idx = next((i for i, b in enumerate(BUCKETS) if latency_ms <= b), len(BUCKETS))
            self.hist[model][idx] += 1
            self.hist_sum[model] += latency_ms

    def render(self, gauges: list[tuple[str, dict[str, str], float]] | None = None) -> str:
        def line(name: str, labels: dict[str, str], value: float | int | str) -> str:
            lab = ",".join(f'{k}="{_esc(v)}"' for k, v in labels.items())
            return f"{name}{{{lab}}} {value}" if lab else f"{name} {value}"

        out: list[str] = []
        with self._lock:
            out.append("# TYPE infergate_requests_total counter")
            for (m, p, s), n in sorted(self.requests.items()):
                out.append(
                    line("infergate_requests_total", {"model": m, "provider": p, "status": s}, n)
                )
            out.append("# TYPE infergate_tokens_total counter")
            for (m, kind), n in sorted(self.tokens.items()):
                out.append(line("infergate_tokens_total", {"model": m, "type": kind}, n))
            out.append("# TYPE infergate_cost_usd_total counter")
            for m, c in sorted(self.cost.items()):
                out.append(line("infergate_cost_usd_total", {"model": m}, f"{c:.8f}"))
            out.append("# TYPE infergate_cache_hits_total counter")
            out.append(line("infergate_cache_hits_total", {}, self.cache_hits))
            out.append("# TYPE infergate_request_duration_ms histogram")
            for m, counts in sorted(self.hist.items()):
                cum = 0
                for bound, n in zip(BUCKETS, counts, strict=False):
                    cum += n
                    out.append(
                        line(
                            "infergate_request_duration_ms_bucket",
                            {"model": m, "le": str(bound)},
                            cum,
                        )
                    )
                cum += counts[-1]
                out.append(
                    line("infergate_request_duration_ms_bucket", {"model": m, "le": "+Inf"}, cum)
                )
                out.append(
                    line(
                        "infergate_request_duration_ms_sum", {"model": m}, f"{self.hist_sum[m]:.3f}"
                    )
                )
                out.append(line("infergate_request_duration_ms_count", {"model": m}, cum))
        for name in sorted({g[0] for g in gauges or []}):
            out.append(f"# TYPE {name} gauge")
            out.extend(line(n, lab, v) for n, lab, v in gauges or [] if n == name)
        return "\n".join(out) + "\n"
