"""FastAPI application: OpenAI-compatible gateway endpoints plus the admin API and dashboard."""

import hmac
import json
import secrets
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from infergate import __version__
from infergate.cache import ResponseCache, cache_key, cacheable
from infergate.config import AppConfig, Env, ProviderConfig
from infergate.db import init_db, make_engine
from infergate.errors import (
    AuthError,
    Forbidden,
    GatewayError,
    ProviderError,
    RateLimited,
)
from infergate.guardrails import Guardrails
from infergate.keys import ANONYMOUS, KeyInfo, KeyService
from infergate.metrics import Metrics
from infergate.providers.anthropic import AnthropicProvider
from infergate.providers.base import Provider
from infergate.providers.mock import MockProvider
from infergate.providers.openai_compat import OpenAICompatProvider
from infergate.ratelimit import RateLimiter
from infergate.router import Outcome, Router
from infergate.schemas import ChatRequest
from infergate.store import LogStore

STATIC = Path(__file__).resolve().parent / "static"
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"
)


def build_provider(p: ProviderConfig) -> Provider:
    if p.type == "mock":
        return MockProvider(p.name, p.latency_ms, p.failure_rate)
    if p.type == "anthropic":
        return AnthropicProvider(
            p.name, p.base_url or "https://api.anthropic.com", p.api_key(), timeout=p.timeout
        )
    return OpenAICompatProvider(p.name, p.base_url, p.api_key(), timeout=p.timeout)


def error_body(message: str, code: str, type_: str = "invalid_request_error") -> dict[str, Any]:
    return {"error": {"message": message, "type": type_, "code": code}}


class ChaosBody(BaseModel):
    latency_ms: float | None = Field(None, ge=0, le=60_000)
    failure_rate: float | None = Field(None, ge=0, le=1)


class KeyBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    rpm: int = Field(60, ge=1, le=100_000)
    monthly_budget_usd: float | None = Field(None, ge=0)
    allowed_models: list[str] = []


def create_app(
    cfg: AppConfig,
    env: Env | None = None,
    providers: dict[str, Provider] | None = None,
) -> FastAPI:
    env = env or Env()
    engine = make_engine(env.database_url)
    sessions = init_db(engine)
    provs = providers or {p.name: build_provider(p) for p in cfg.providers}
    router = Router(cfg, provs)
    keys, store = KeyService(sessions), LogStore(sessions)
    limiter = RateLimiter()
    cache = ResponseCache(cfg.gateway.cache_ttl_seconds, cfg.gateway.cache_max_entries)
    guard = Guardrails(cfg.guardrails)
    metrics = Metrics()
    admin_key = env.admin_key or secrets.token_urlsafe(24)
    started = time.time()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        for p in provs.values():
            await p.aclose()
        store.close()  # flush queued request logs

    app = FastAPI(
        title="InferGate",
        version=__version__,
        lifespan=lifespan,
        docs_url="/admin/docs",
        openapi_url="/admin/openapi.json",
    )
    app.state.admin_key = admin_key
    app.state.admin_key_generated = not env.admin_key
    app.state.router, app.state.keys, app.state.store = router, keys, store
    app.state.cache, app.state.limiter = cache, limiter

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        if not request.url.path.startswith("/admin/docs"):
            response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(GatewayError)
    async def gateway_error(_: Request, exc: GatewayError):
        headers = {}
        if isinstance(exc, RateLimited):
            headers["Retry-After"] = str(max(1, int(exc.retry_after + 0.999)))
        return JSONResponse(
            error_body(exc.message, exc.code, "gateway_error"), exc.status, headers=headers
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(x) for x in first.get("loc", []) if x != "body")
        return JSONResponse(
            error_body(f"{loc}: {first.get('msg', 'invalid request')}", "invalid_request"), 422
        )

    # ---------------- auth helpers ----------------
    def bearer(authorization: str | None) -> str:
        if authorization and authorization.lower().startswith("bearer "):
            return authorization[7:].strip()
        return ""

    async def client_auth(authorization: str | None) -> KeyInfo:
        if not cfg.gateway.require_auth:
            return KeyInfo(None, ANONYMOUS, cfg.gateway.default_rpm, None, ())
        secret = bearer(authorization)
        if not secret:
            raise AuthError("missing API key: send 'Authorization: Bearer <key>'")
        return await run_in_threadpool(keys.authenticate, secret)

    def admin_auth(x_admin_key: str | None, authorization: str | None) -> None:
        supplied = x_admin_key or bearer(authorization)
        if not supplied or not hmac.compare_digest(supplied, admin_key):
            raise AuthError("missing or invalid admin key")

    async def read_body(request: Request) -> bytes:
        limit = cfg.gateway.max_body_kb * 1024
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            raise GatewayErrorTooLarge(limit)
        buf = bytearray()
        async for chunk in request.stream():
            buf += chunk
            if len(buf) > limit:
                raise GatewayErrorTooLarge(limit)
        return bytes(buf)

    # ---------------- gateway ----------------
    @app.get("/health")
    async def health():
        return {"status": "ok", "version": __version__, "uptime_s": int(time.time() - started)}

    @app.get("/v1/models")
    async def list_models(authorization: str | None = Header(None)):
        info = await client_auth(authorization)
        return {
            "object": "list",
            "data": [
                {"id": a, "object": "model", "created": int(started), "owned_by": "infergate"}
                for a in router.routes
                if not info.allowed_models or a in info.allowed_models
            ],
        }

    def log_request(info: KeyInfo, req: ChatRequest, status: int, out: Outcome, **extra: Any):
        fields = dict(
            key_id=info.id,
            model=req.model if req.model in router.routes else "(unknown)",  # bounded label set
            provider=out.provider,
            upstream_model=out.upstream_model,
            status=status,
            error=(extra.pop("error", None) or "")[:500] or None,
            latency_ms=out.latency_ms,
            ttft_ms=out.ttft_ms,
            prompt_tokens=out.usage.prompt_tokens,
            completion_tokens=out.usage.completion_tokens,
            cost_usd=out.cost_usd,
            attempts=out.attempts,
            cached=extra.pop("cached", False),
            stream=req.stream,
            flags=extra.pop("flags", []),
            preview=extra.pop("preview", None),
        )
        metrics.observe(
            fields["model"],
            fields["provider"],
            status,
            fields["latency_ms"],
            fields["prompt_tokens"],
            fields["completion_tokens"],
            fields["cost_usd"],
            fields["cached"],
        )
        keys.add_spend(info.id, fields["cost_usd"])
        store.record(**fields)

    def headers_for(
        out: Outcome, request_id: str, info: KeyInfo, cache_state: str
    ) -> dict[str, str]:
        h = {
            "x-request-id": request_id,
            "x-infergate-cache": cache_state,
            "x-ratelimit-remaining": str(limiter.remaining(info.name + str(info.id), info.rpm)),
        }
        if out.provider:
            h["x-infergate-provider"] = out.provider
            h["x-infergate-upstream-model"] = out.upstream_model
            h["x-infergate-attempts"] = str(out.attempts)
        return h

    @app.post("/v1/chat/completions")
    async def chat(request: Request, authorization: str | None = Header(None)):
        request_id = "req_" + uuid.uuid4().hex[:16]
        t0 = time.perf_counter()
        info = await client_auth(authorization)
        try:
            req = ChatRequest.model_validate_json(await read_body(request))
        except ValidationError as exc:
            first = exc.errors()[0]
            loc = ".".join(str(x) for x in first["loc"])
            return JSONResponse(error_body(f"{loc}: {first['msg']}", "invalid_request"), 422)
        out, flags, preview = Outcome(), [], None
        try:
            info.check_model(req.model)
            router.route(req.model)
            limiter.acquire(info.name + str(info.id), info.rpm)
            await run_in_threadpool(keys.check_budget, info)
            checked = guard.check(req)
            req_up, flags = checked.request, checked.flags
            if cfg.gateway.store_prompt_preview:
                preview = req_up.prompt_text()[:200]
            ckey = (
                cache_key(info.name + str(info.id), req_up)
                if cache.enabled and cacheable(req_up)
                else None
            )
            if ckey and (hit := cache.get(ckey)):
                out.usage = type(out.usage)(
                    prompt_tokens=hit["usage"]["prompt_tokens"],
                    completion_tokens=hit["usage"]["completion_tokens"],
                )
                out.latency_ms = (time.perf_counter() - t0) * 1000
                log_request(info, req, 200, out, cached=True, flags=flags, preview=preview)
                return JSONResponse(hit, headers=headers_for(out, request_id, info, "hit"))
            if req.stream:
                return await stream_response(req_up, req, info, out, request_id, flags, preview, t0)
            out = await router.complete(req_up)
            if out.response is None:  # defensive: router contract guarantees a response
                raise ProviderError("provider returned no response")
            out.response["model"] = req.model  # clients see the alias they asked for
            if ckey:
                cache.put(ckey, out.response)
            log_request(info, req, 200, out, flags=flags, preview=preview)
            return JSONResponse(out.response, headers=headers_for(out, request_id, info, "miss"))
        except GatewayError as exc:
            out.latency_ms = out.latency_ms or (time.perf_counter() - t0) * 1000
            log_request(
                info,
                req,
                exc.status,
                out,
                error=exc.detail or exc.message,
                flags=flags,
                preview=preview,
            )
            raise

    async def stream_response(
        req_up: ChatRequest,
        req: ChatRequest,
        info: KeyInfo,
        out: Outcome,
        request_id: str,
        flags: list[str],
        preview: str | None,
        t0: float,
    ):
        gen = router.stream(req_up, out)
        try:
            first = await anext(gen)  # failover happens here, before any bytes are sent
        except StopAsyncIteration:
            first = None
        except GatewayError as exc:
            out.latency_ms = (time.perf_counter() - t0) * 1000
            log_request(
                info,
                req,
                exc.status,
                out,
                error=exc.detail or exc.message,
                flags=flags,
                preview=preview,
            )
            raise

        async def body() -> AsyncIterator[bytes]:
            status, error = 200, None
            try:
                if first is not None:
                    first["model"] = req.model
                    yield f"data: {json.dumps(first)}\n\n".encode()
                async for c in gen:
                    c["model"] = req.model
                    yield f"data: {json.dumps(c)}\n\n".encode()
                yield b"data: [DONE]\n\n"
            except GatewayError as exc:  # mid-stream failure: tell the client in-band
                status, error = 502, exc.detail or exc.message
                shown = (
                    "the upstream provider failed mid-stream"
                    if isinstance(exc, ProviderError)
                    else exc.message
                )
                payload = error_body(shown, exc.code, "upstream_error")
                yield f"data: {json.dumps(payload)}\n\n".encode()
            finally:
                out.latency_ms = (time.perf_counter() - t0) * 1000
                log_request(info, req, status, out, error=error, flags=flags, preview=preview)

        h = headers_for(out, request_id, info, "bypass")
        h["cache-control"] = "no-store"
        return StreamingResponse(body(), media_type="text/event-stream", headers=h)

    # ---------------- admin ----------------
    def overview_payload(window: int) -> dict[str, Any]:
        return {
            "version": __version__,
            "uptime_s": int(time.time() - started),
            "stats": store.stats(window),
            "providers": router.snapshot(),
            "cache": cache.stats(),
            "guardrails": {
                "redact_pii": cfg.guardrails.redact_pii,
                "block_injection": cfg.guardrails.block_injection,
                "blocked_terms": len(cfg.guardrails.blocked_terms),
            },
            "auth_required": cfg.gateway.require_auth,
        }

    @app.get("/admin/overview")
    async def overview(
        window: int = 60,
        x_admin_key: str | None = Header(None),
        authorization: str | None = Header(None),
    ):
        admin_auth(x_admin_key, authorization)
        return await run_in_threadpool(overview_payload, window)

    @app.get("/admin/models")
    async def admin_models(
        x_admin_key: str | None = Header(None), authorization: str | None = Header(None)
    ):
        admin_auth(x_admin_key, authorization)
        return [
            {
                "alias": r.cfg.alias,
                "strategy": r.cfg.strategy,
                "description": r.cfg.description,
                "targets": [
                    {
                        "provider": t.cfg.provider,
                        "model": t.cfg.model,
                        "weight": t.cfg.weight,
                        "input_per_mtok": t.cfg.input_per_mtok,
                        "output_per_mtok": t.cfg.output_per_mtok,
                        "circuit": t.breaker.state,
                    }
                    for t in r.targets
                ],
            }
            for r in router.routes.values()
        ]

    @app.post("/admin/providers/{name}/chaos")
    async def chaos(
        name: str,
        body: ChaosBody,
        x_admin_key: str | None = Header(None),
        authorization: str | None = Header(None),
    ):
        admin_auth(x_admin_key, authorization)
        p = provs.get(name)
        if not isinstance(p, MockProvider):
            raise Forbidden("chaos controls are only available for mock providers")
        p.set_chaos(body.latency_ms, body.failure_rate)
        return {"name": name, "latency_ms": p.latency_ms, "failure_rate": p.failure_rate}

    @app.get("/admin/logs")
    async def logs(
        limit: int = 100,
        model: str | None = None,
        provider: str | None = None,
        status: str | None = None,
        x_admin_key: str | None = Header(None),
        authorization: str | None = Header(None),
    ):
        admin_auth(x_admin_key, authorization)
        return await run_in_threadpool(store.recent, limit, model, provider, status)

    @app.get("/admin/keys")
    async def list_keys(
        x_admin_key: str | None = Header(None), authorization: str | None = Header(None)
    ):
        admin_auth(x_admin_key, authorization)
        return await run_in_threadpool(keys.list)

    @app.post("/admin/keys", status_code=201)
    async def create_key(
        body: KeyBody,
        x_admin_key: str | None = Header(None),
        authorization: str | None = Header(None),
    ):
        admin_auth(x_admin_key, authorization)
        unknown = [m for m in body.allowed_models if m not in router.routes]
        if unknown:
            return JSONResponse(
                error_body(f"unknown models: {', '.join(unknown)}", "invalid_request"), 422
            )
        row, secret = await run_in_threadpool(
            keys.create, body.name, body.rpm, body.monthly_budget_usd, body.allowed_models
        )
        return {
            "id": row.id,
            "name": row.name,
            "prefix": row.prefix,
            "key": secret,
            "note": "store this key now; it cannot be shown again",
        }

    @app.delete("/admin/keys/{key_id}", status_code=204)
    async def revoke_key(
        key_id: int,
        x_admin_key: str | None = Header(None),
        authorization: str | None = Header(None),
    ):
        admin_auth(x_admin_key, authorization)
        if not await run_in_threadpool(keys.revoke, key_id):
            return JSONResponse(error_body("key not found", "not_found"), 404)

    @app.post("/admin/cache/clear")
    async def clear_cache(
        x_admin_key: str | None = Header(None), authorization: str | None = Header(None)
    ):
        admin_auth(x_admin_key, authorization)
        return {"cleared": cache.clear()}

    @app.get("/metrics", response_class=PlainTextResponse)
    async def prometheus(
        x_admin_key: str | None = Header(None), authorization: str | None = Header(None)
    ):
        admin_auth(x_admin_key, authorization)
        gauges = [
            ("infergate_circuit_open", {"provider": p["name"]}, int(p["circuit"] == "open"))
            for p in router.snapshot()
        ]
        return metrics.render(gauges)

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC / "index.html")

    if STATIC.exists():
        app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


class GatewayErrorTooLarge(GatewayError):
    status = 413
    code = "request_too_large"

    def __init__(self, limit: int):
        super().__init__(f"request body exceeds {limit // 1024} KB")
