"""Composition root and ASGI app: ``uvicorn guarded_gateway.app:app``.

Reuses the guardrails service's HTTP API (``lgr.api.router``: guard endpoints, audit and canaries) and
swaps in three parts: the gateway upstream, the gateway-aware proxy and the hourly canary store. Its own
``/v1/messages`` (adds streaming) and ``/metrics`` (aggregates workers) are registered first.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response

from guarded_gateway import __version__
from guarded_gateway.canary import HourlyCanaryStore
from guarded_gateway.config import Settings, get_settings, load_routes, resolve_path
from guarded_gateway.proxy import GatewayGuardedProxy
from guarded_gateway.routes import router as gg_router
from guarded_gateway.upstream import GatewayUpstream
from lgr.api import router as lgr_router
from lgr.config import Settings as LgrSettings
from lgr.container import Container, build_container
from lgr.observability import HTTP_LATENCY, HTTP_REQUESTS, configure_logging, configure_tracing
from lgr.policy import load_policy


def build(settings: Settings, *, lgr_settings: LgrSettings | None = None, env: dict[str, str] | None = None,
          client: httpx.AsyncClient | None = None) -> Container:
    settings.validate_for_prod()
    policy_path = resolve_path(settings.policy_path)
    lgr_settings = lgr_settings or LgrSettings(policy_path=str(policy_path), upstream_provider="echo")
    policies = load_policy(policy_path)
    routes = load_routes(settings, set(policies.apps), env=env)
    upstream = GatewayUpstream(routes, default_max_tokens=settings.default_max_tokens,
                               timeout_s=settings.gateway_timeout_s, client=client)
    container = build_container(lgr_settings, policies=policies, upstream=upstream)
    if settings.canary_scope == "app_hourly":
        container.engine.canaries = HourlyCanaryStore(settings.canary_secret)
    container.proxy = GatewayGuardedProxy(container.engine, upstream)
    return container


def create_app(settings: Settings | None = None, container: Container | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.env)
    container = container or build(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        upstream = container.upstream
        if isinstance(upstream, GatewayUpstream):
            await upstream.aclose()

    app = FastAPI(title="Guarded LLM Gateway", version=__version__, lifespan=lifespan)
    app.state.container = container
    app.include_router(gg_router)  # before lgr's router: same paths, these win
    app.include_router(lgr_router)

    @app.get("/readyz/gateway")
    async def gateway_ready() -> dict[str, Any]:
        """Is every gateway this guard routes to reachable? (Keys are never shown.)"""
        upstream = container.upstream
        assert isinstance(upstream, GatewayUpstream)
        urls = sorted({r.gateway_url for r in upstream.routes.values()})
        status: dict[str, bool] = {}
        async with httpx.AsyncClient(timeout=3.0) as probe:
            for url in urls:
                try:
                    status[url] = (await probe.get(f"{url}/healthz")).status_code == 200
                except httpx.HTTPError:
                    status[url] = False
        return {"ready": all(status.values()), "gateways": status,
                "apps": {a: r.gateway_url for a, r in sorted(upstream.routes.items())}}

    @app.middleware("http")
    async def _metrics(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        t0 = time.perf_counter()
        response = await call_next(request)
        route = request.scope.get("route")
        path = getattr(route, "path", "unmatched")
        HTTP_REQUESTS.labels(path, request.method, str(response.status_code)).inc()
        HTTP_LATENCY.labels(path).observe(time.perf_counter() - t0)
        return response

    if settings.otel_enabled:
        configure_tracing(app, settings.service_name, settings.otel_endpoint)
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

        HTTPXClientInstrumentor().instrument()  # propagates traceparent to the gateway
    return app


_APP: FastAPI | None = None


def __getattr__(name: str) -> Any:
    # Lazy module-level ``app`` (for ``uvicorn guarded_gateway.app:app``) so that importing this module
    # in tests and tools does not require gateway keys in the environment.
    global _APP
    if name == "app":
        if _APP is None:
            _APP = create_app()
        return _APP
    raise AttributeError(name)
