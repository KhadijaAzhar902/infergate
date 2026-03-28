# InferGate — Multi-LLM Gateway & Model Orchestration Platform

InferGate is a self-hosted gateway that sits between your applications and your LLM providers. Clients speak one OpenAI-compatible API; InferGate decides *which* provider and model serves each request, retries and fails over when a provider misbehaves, caches deterministic answers, enforces per-key rate limits and budgets, redacts PII before prompts leave your network, and records latency, tokens and cost for every call. An operations console shows it all live.

![Overview](docs/screenshots/01-overview.png)

## Problem statement

Teams that call LLM APIs directly end up with the same fragile pattern repeated in every service: hard-coded provider SDKs, no fallback when a provider has an outage or rate-limits you, no central view of cost, API keys copied everywhere, and prompts containing customer data sent unfiltered. Swapping a model means redeploying every client. InferGate centralises that: applications keep one stable endpoint and a model *alias* (`smart`, `cheap`); routing, resilience, policy and observability live in one place you control.

## Features

| Area | What it does | Module |
|---|---|---|
| OpenAI-compatible API | `POST /v1/chat/completions` (JSON and SSE streaming), `GET /v1/models`; works with existing OpenAI clients by changing the base URL | `app.py`, `schemas.py` |
| Providers | OpenAI-compatible (OpenAI, Ollama, vLLM, LM Studio, Groq…), Anthropic Messages API (request/response/stream translation), and a `mock` provider with latency and failure injection | `providers/` |
| Routing strategies | `priority` (ordered failover), `round_robin`, `weighted` (traffic split), `least_latency` (EWMA), `lowest_cost` | `router.py` |
| Resilience | Per-request retries with jittered backoff, automatic failover, per-provider circuit breaker (closed → open → half-open probe), per-request timeout, streaming failover before the first byte | `router.py`, `resilience.py` |
| Caching | Exact-match TTL/LRU cache for deterministic (`temperature: 0`, non-stream) requests, scoped per API key so tenants never share entries | `cache.py` |
| Rate limits & budgets | Token-bucket requests-per-minute per key; monthly USD budget per key; per-key model allow-list | `ratelimit.py`, `keys.py` |
| Guardrails | PII redaction (email, Luhn-valid cards, SSN, AWS/API keys, private keys), prompt-injection heuristics (flag or block), blocked terms, prompt size cap | `guardrails.py` |
| Cost tracking | Per-target price per million tokens → cost per request, per model and per key | `router.py`, `store.py` |
| Observability | Request log (status, provider, attempts, latency, TTFT, tokens, cost, flags), p50/p95/p99 analytics, Prometheus `/metrics`, provider health | `store.py`, `metrics.py` |
| Admin API & console | Keys CRUD, provider health, routes, logs, chaos controls for mock providers, in-browser playground | `app.py`, `static/` |
| CLI | `serve`, `validate`, `keys create/list/revoke` | `cli.py` |

## Architecture

```mermaid
flowchart LR
  APP[Your apps<br/>OpenAI SDK / curl] -->|Bearer ig_...| API
  UI[Operations console] -->|X-Admin-Key| ADM[Admin API]
  subgraph GW[InferGate]
    API[/v1/chat/completions/] --> AUTH[Auth · rate limit · budget]
    AUTH --> GUARD[Guardrails<br/>redact · block]
    GUARD --> CACHE{Cache}
    CACHE -- miss --> ROUTER[Router<br/>strategy · retry · failover]
    ROUTER --> CB[Circuit breakers]
    ROUTER --> LOG[(Request log<br/>background writer)]
    ADM --> LOG
    ADM --> ROUTER
  end
  CB --> P1[OpenAI-compatible]
  CB --> P2[Anthropic]
  CB --> P3[Local / Ollama / vLLM]
  LOG --> DB[(SQLite / PostgreSQL)]
  GW -->|/metrics| PROM[Prometheus]
```

Request path: authenticate → check model scope, rate limit and budget → guardrails → cache → router (ordered targets per strategy; open circuits skipped; retry/failover on retryable errors) → response with `x-infergate-provider`, `x-infergate-attempts`, `x-infergate-cache`, `x-request-id` headers → log written off the hot path by a background batch writer.

## Technology stack

Python 3.11+ (developed and tested on 3.12) · FastAPI + Uvicorn · httpx (async upstream calls, SSE) · Pydantic v2 · SQLAlchemy 2 (SQLite with WAL by default, PostgreSQL via URL) · TOML configuration · vanilla ES-module JavaScript with hand-written SVG charts (no build step, strict CSP) · pytest + anyio · Playwright (headless Chromium) · Ruff · Bandit · pip-audit · Docker/Compose · GitHub Actions.

The dashboard is deliberately framework-free rather than React/Tailwind: it ships inside the Python package, needs no Node toolchain, and runs under `script-src 'self'; style-src 'self'`.

## Installation

```bash
git clone <repo> infergate && cd infergate
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev,e2e]"                           # add ,postgres for PostgreSQL
playwright install chromium                           # only for the browser tests
export INFERGATE_ADMIN_KEY=choose-a-long-random-value
infergate serve --config infergate.example.toml       # http://127.0.0.1:8080
```

The example configuration uses `mock` providers, so it runs with no API keys or network. `requirements.lock` pins the exact runtime versions tested on Python 3.12 (`pip install -r requirements.lock && pip install --no-deps .`). If `INFERGATE_ADMIN_KEY` is unset a random one is generated and printed at startup.

Create a client key and call the gateway:

```bash
infergate keys create --name my-app --rpm 120 --budget 25 --models smart cheap
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer ig_..." -H "Content-Type: application/json" \
  -d '{"model":"smart","messages":[{"role":"user","content":"Hello"}]}'
```

With the OpenAI Python SDK: `OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="ig_...")`.

Docker: `INFERGATE_ADMIN_KEY=... docker compose up --build` (see [Known limitations](#known-limitations)).

## Configuration

One TOML file (see [infergate.example.toml](infergate.example.toml), validate with `infergate validate FILE`). Secrets are never in the file: each provider names an environment variable (`api_key_env`).

```toml
[[providers]]
name = "openai"
type = "openai"                      # any OpenAI-compatible server
base_url = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"

[[providers]]
name = "claude"
type = "anthropic"
api_key_env = "ANTHROPIC_API_KEY"

[[models]]
alias = "smart"                       # what clients request
strategy = "priority"                 # priority | round_robin | weighted | least_latency | lowest_cost
targets = [
  { provider = "claude", model = "<upstream model id>", input_per_mtok = 3.0, output_per_mtok = 15.0 },
  { provider = "openai", model = "<upstream model id>", input_per_mtok = 2.5, output_per_mtok = 10.0 },
]
```

Environment: `INFERGATE_CONFIG`, `INFERGATE_DATABASE_URL`, `INFERGATE_ADMIN_KEY`. Prices are yours to maintain — InferGate does not ship a price list.

## API

| Endpoint | Auth | Purpose |
|---|---|---|
| `POST /v1/chat/completions` | client key | chat completion; `stream: true` for SSE |
| `GET /v1/models` | client key | aliases the key may use |
| `GET /health` | none | liveness |
| `GET /metrics` | admin | Prometheus metrics |
| `GET /admin/overview?window=60` | admin | stats, provider health, cache |
| `GET /admin/models` | admin | routes, targets, prices, circuit state |
| `GET /admin/logs?model=&provider=&status=ok|error` | admin | request log |
| `GET/POST /admin/keys`, `DELETE /admin/keys/{id}` | admin | key management (secret shown once) |
| `POST /admin/providers/{name}/chaos` | admin | inject latency/failures (mock providers only) |
| `POST /admin/cache/clear` | admin | clear the response cache |

Admin auth is `X-Admin-Key: …` or `Authorization: Bearer <admin key>`. Interactive docs: `/admin/docs`. Errors use the OpenAI shape `{"error": {"message", "type", "code"}}`: `401` bad key, `402` budget exhausted, `403` model not allowed, `404` unknown model, `413` body too large, `422` invalid request, `429` rate limited (with `Retry-After`), `400` guardrail, `502` all providers failed.

## CLI

```bash
infergate validate infergate.toml
infergate serve --config infergate.toml --host 0.0.0.0 --port 8080
infergate keys create --name data-team --rpm 300 --budget 100 --models smart
infergate keys list
infergate keys revoke 3
```

## Operations console

Open `http://127.0.0.1:8080/`, paste the admin key and press **Connect**. Views: Overview (KPIs, traffic, latency, spend, provider health), Providers (circuit state, EWMA latency, chaos sliders for mock providers), Routes, Requests (filterable log), Playground (streaming chat through the real pipeline) and API keys. Screenshots below were captured from the running application by `scripts/capture_screenshots.py`.

| | |
|---|---|
| ![Providers](docs/screenshots/02-providers.png) | ![Routes](docs/screenshots/03-routes.png) |
| ![Requests](docs/screenshots/04-requests.png) | ![Playground](docs/screenshots/05-playground.png) |
| ![Keys](docs/screenshots/06-keys.png) | ![Mobile](docs/screenshots/07-mobile.png) |

## Testing

```bash
pytest                         # all 126 tests (unit, API, security, load, browser)
pytest -m "not e2e and not slow"
pytest -m e2e                  # headless Chromium console tests
ruff check . && ruff format --check .
bandit -r infergate -c pyproject.toml
pip-audit --skip-editable
python scripts/loadtest.py 3000 100 0.3     # requests, concurrency, primary failure rate
```

Coverage by area: providers against fake upstreams (`httpx.MockTransport`: header/body translation, 4xx vs 5xx mapping, malformed payloads, timeouts, SSE parsing); every routing strategy, failover, circuit breaker and streaming failover; config validation; rate limiter, cache and guardrails; keys, budgets, revocation and the batch log writer; the full API (auth, scoping, limits, caching, streaming, guardrails, admin); security (upstream error text never reaches clients, admin/client key separation, bounded metric labels, secrets not stored in plaintext, CORS off, traversal); and 8 real-browser tests (key gate, simulated traffic, streaming playground, chaos → failover → open circuit, log filters, key lifecycle, hostile content inert under CSP, mobile layout).

Load test (in-process, mock providers at 5 ms, load generator sharing the same Python process — a conservative figure): with a primary that fails 30 % of the time, 3,000 requests at concurrency 100 all returned 200 at ≈160 req/s (p95 ≈ 0.8 s) with every request logged. Total primary outage is masked by the secondary.

## Security considerations

- **Keys:** client keys are 192-bit random secrets, stored only as SHA-256 hashes plus a display prefix; shown once at creation. Revocation is immediate in-process. Admin and client credentials are separate and never interchangeable. Admin comparison is constant-time.
- **Upstream credentials** come from environment variables, never appear in config, logs, responses or the admin API.
- **Error hygiene:** upstream response bodies are logged for operators but never returned to clients (`all_providers_failed` and mid-stream errors are generic).
- **Prompts:** PII redaction is on by default and applied before any upstream call; prompt text is **not** stored unless `store_prompt_preview = true` (first 200 chars, post-redaction).
- **Cache isolation:** cache keys include the API-key identity; only deterministic requests are cached.
- **Abuse limits:** body size cap, message-count cap, rate limit and budget per key, bounded rate-limiter memory, bounded Prometheus label set (unknown model names are bucketed as `(unknown)`).
- **Browser:** strict CSP (no inline script/style), `nosniff`, `X-Frame-Options: DENY`, `Cache-Control: no-store`; the console builds DOM with `textContent` only. CORS is off.
- **Scans (last run):** Bandit — no findings; pip-audit — no known vulnerabilities (after upgrading pip itself in the dev venv).
- **Container:** non-root user, healthcheck, bound to `127.0.0.1` in Compose.

## Known limitations

- **Docker was never built or run.** Docker Desktop was not running during development and was deliberately left alone; the `Dockerfile`/Compose files parse and follow standard patterns, but the first real build will be the CI `docker` job. The package itself *was* installed from a clean Python 3.12 virtualenv and smoke-tested over HTTP (`infergate validate`, `keys create`, `serve`, a chat request, the console and the admin API).
- **PostgreSQL is untested.** Models use portable SQLAlchemy types and a `postgres` extra exists; only SQLite was exercised.
- **The GitHub Actions workflow has not run**, and the 3.11 leg of its matrix has not been exercised (development used 3.12).
- **Real providers are tested against fakes, not live APIs.** The OpenAI-compatible and Anthropic adapters were validated with hand-written fixtures shaped like the documented APIs; no live or paid API was called. Expect small differences against live services (e.g. tool calls, vision content and provider-specific parameters are passed through for OpenAI-compatible upstreams but are not translated for Anthropic).
- **Single process.** Rate limits, the cache, circuit breakers, auth cache and the monthly spend accumulator are in memory; running several workers or replicas multiplies limits and desynchronises breakers and budgets. A shared store (e.g. Redis) is future work.
- **Request logs are written asynchronously**: up to 50,000 entries queue in memory and are shed (counted, not blocked) beyond that; a hard crash can lose the most recent unwritten entries. Budget enforcement uses in-memory spend and so can overshoot by the cost of in-flight requests.
- Token counts come from the provider when reported, otherwise a ~4 chars/token estimate. Cost depends on the prices you configure.
- Chat completions only: no embeddings, images, audio or the Responses API. Tool/function-call fields pass through to OpenAI-compatible upstreams but are not interpreted.
- PII detection is regex-based (no names or addresses); injection detection is a heuristic, not a defence against determined attacks.
- No user accounts or roles: one admin key controls the console.
- Model routes and providers come from the config file and need a restart to change.

## Roadmap

- Redis-backed shared rate limits, cache and breaker state for multi-replica deployments.
- Hot-reload of config and runtime route editing from the console.
- Semantic (embedding-based) caching and request-level A/B / shadow routing between models.
- Embeddings and tool-calling translation for non-OpenAI providers; native Gemini/Bedrock adapters.
- Per-key spend alerts, webhook/Slack notifications on circuit trips, OpenTelemetry traces.
- Roles and SSO for the console; audit log of admin actions.
- Published container image and Helm chart once the Docker path is verified in CI.

## License

MIT — see [LICENSE](LICENSE).
