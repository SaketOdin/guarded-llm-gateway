"""``GatewayUpstream``: the guardrails ``Upstream`` port, implemented as an HTTP call to llm-gateway.

The guard's proxy calls ``create_message(body)`` with the already-scanned request and expects an
Anthropic-shaped message back. Per-request facts the port signature has no room for (which app is
calling, the trace id, what the gateway said in its headers, how a failure should be reported) travel
in a ``ContextVar`` that ``GatewayGuardedProxy`` sets around each request.
"""

from __future__ import annotations

import json
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import httpx
from lgr.llm.claude import UpstreamError

from guarded_gateway.config import ResolvedRoute
from guarded_gateway.metrics import GATEWAY_LATENCY, GATEWAY_REQUESTS
from guarded_gateway.translate import to_gateway_request

PASSTHROUGH_HEADERS = ("x-gateway-cache", "x-gateway-provider", "x-gateway-provider-latency-ms")


@dataclass
class GatewayFailure:
    """How a failed gateway call is reported to the app (see the design's error table)."""

    status: int
    error_type: str
    message: str
    retry_after: str | None = None
    gateway_request_id: str | None = None


@dataclass
class CallContext:
    app_id: str
    session_id: str = ""
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    gateway_called: bool = False
    gateway_headers: dict[str, str] = field(default_factory=dict)
    failure: GatewayFailure | None = None
    unscanned_attachments: int = 0
    tools_removed: list[str] = field(default_factory=list)

    def extra_headers(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self.unscanned_attachments:
            out["x-gg-unscanned-attachments"] = str(self.unscanned_attachments)
        if self.tools_removed:
            out["x-gg-tools-removed"] = ",".join(self.tools_removed)[:500]
        return out


CURRENT: ContextVar[CallContext | None] = ContextVar("gg_call_context", default=None)

# Gateway status -> (status the app sees, error type the app sees). Configuration faults on the
# guard's side become 502 so they are never mistaken for the caller's own mistake.
_STATUS_MAP: dict[int, tuple[int, str | None]] = {
    401: (502, "gateway_misconfigured"),
    403: (502, "gateway_misconfigured"),
    422: (502, "gateway_contract_error"),  # schema rejected: a translator bug, caught by the contract test
    400: (400, None),  # e.g. unknown model alias: the caller's to fix
    413: (413, None),
    402: (402, None),  # keep the gateway's budget_exceeded_error
    429: (429, None),  # keep rate_limit_error + Retry-After
    503: (503, None),  # keep overloaded_error
}


def map_gateway_error(status: int, body: Any, headers: httpx.Headers) -> GatewayFailure:
    err = body.get("error", {}) if isinstance(body, dict) else {}
    gw_type = str(err.get("type") or "api_error")
    message = str(err.get("message") or f"gateway returned HTTP {status}")
    app_status, app_type = _STATUS_MAP.get(status, (502, "gateway_error"))
    request_id = (body.get("request_id") if isinstance(body, dict) else None) or headers.get("x-request-id")
    return GatewayFailure(
        status=app_status,
        error_type=app_type or gw_type,
        message=f"gateway: {message}",
        retry_after=headers.get("retry-after"),
        gateway_request_id=request_id,
    )


class GatewayUpstream:
    """Calls ``POST {gateway}/v1/messages`` with the calling app's own gateway key."""

    def __init__(self, routes: dict[str, ResolvedRoute], *, default_max_tokens: int = 16000,
                 timeout_s: float = 60.0, client: httpx.AsyncClient | None = None) -> None:
        self.routes = routes
        self.default_max_tokens = default_max_tokens
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(timeout_s, connect=5.0))

    def route_for(self, app_id: str) -> ResolvedRoute:
        route = self.routes.get(app_id) or self.routes.get("default")
        if route is None:  # load_routes guarantees every policy app is mapped; this is a safety net
            raise UpstreamError(502, f"no gateway route for app '{app_id}'")
        return route

    def _build(self, body: dict[str, Any], ctx: CallContext, *, stream: bool) -> tuple[ResolvedRoute, dict[str, Any]]:
        route = self.route_for(ctx.app_id)
        try:
            request = to_gateway_request(body, default_model=route.model, default_max_tokens=self.default_max_tokens,
                                         trace_id=ctx.trace_id, app_id=ctx.app_id, session_id=ctx.session_id,
                                         stream=stream)
        except ValueError as exc:  # UnsupportedRequest / InvalidRequest after scanning rewrote the body
            ctx.failure = GatewayFailure(400, "invalid_request_error", str(exc))
            raise UpstreamError(400, str(exc)) from exc
        return route, request

    async def open_stream(self, body: dict[str, Any], ctx: CallContext) -> httpx.Response:
        """Start a streamed gateway call. Returns the open 200 response (caller must ``aclose`` it);
        any failure before the first byte sets ``ctx.failure`` and raises ``UpstreamError``."""
        route, request = self._build(body, ctx, stream=True)
        ctx.gateway_called = True
        t0 = time.perf_counter()
        try:
            resp = await self._client.send(self._client.build_request(
                "POST", f"{route.gateway_url}/v1/messages", json=request,
                headers={"x-api-key": route.api_key, "x-request-id": ctx.trace_id}), stream=True)
        except httpx.TimeoutException as exc:
            GATEWAY_REQUESTS.labels(ctx.app_id, "timeout").inc()
            ctx.failure = GatewayFailure(502, "gateway_unavailable", "gateway timed out")
            raise UpstreamError(502, "gateway timed out") from exc
        except httpx.HTTPError as exc:
            GATEWAY_REQUESTS.labels(ctx.app_id, "unreachable").inc()
            ctx.failure = GatewayFailure(502, "gateway_unavailable", f"gateway unreachable: {type(exc).__name__}")
            raise UpstreamError(502, "gateway unreachable") from exc
        finally:  # time to response headers (the gateway sends them once the provider answered)
            GATEWAY_LATENCY.labels(ctx.app_id).observe(time.perf_counter() - t0)
        if "x-request-id" in resp.headers:
            ctx.gateway_headers["x-gateway-request-id"] = resp.headers["x-request-id"]
        if resp.status_code != 200:
            raw = await resp.aread()
            await resp.aclose()
            try:
                data = json.loads(raw)
            except ValueError:
                data = None
            failure = map_gateway_error(resp.status_code, data, resp.headers)
            ctx.failure = failure
            GATEWAY_REQUESTS.labels(ctx.app_id, f"http_{resp.status_code}").inc()
            raise UpstreamError(failure.status, failure.message)
        GATEWAY_REQUESTS.labels(ctx.app_id, "ok").inc()
        return resp

    async def create_message(self, body: dict[str, Any]) -> dict[str, Any]:
        ctx = CURRENT.get() or CallContext(app_id="default")
        route, request = self._build(body, ctx, stream=False)
        ctx.gateway_called = True
        t0 = time.perf_counter()
        try:
            resp = await self._client.post(
                f"{route.gateway_url}/v1/messages",
                json=request,
                headers={"x-api-key": route.api_key, "x-request-id": ctx.trace_id},
            )
        except httpx.TimeoutException as exc:
            GATEWAY_REQUESTS.labels(ctx.app_id, "timeout").inc()
            ctx.failure = GatewayFailure(502, "gateway_unavailable", "gateway timed out")
            raise UpstreamError(502, "gateway timed out") from exc
        except httpx.HTTPError as exc:
            GATEWAY_REQUESTS.labels(ctx.app_id, "unreachable").inc()
            ctx.failure = GatewayFailure(502, "gateway_unavailable", f"gateway unreachable: {type(exc).__name__}")
            raise UpstreamError(502, "gateway unreachable") from exc
        finally:
            GATEWAY_LATENCY.labels(ctx.app_id).observe(time.perf_counter() - t0)

        ctx.gateway_headers = {h: resp.headers[h] for h in PASSTHROUGH_HEADERS if h in resp.headers}
        if "x-request-id" in resp.headers:
            ctx.gateway_headers["x-gateway-request-id"] = resp.headers["x-request-id"]
        try:
            data = resp.json()
        except ValueError:
            data = None
        if resp.status_code != 200 or not isinstance(data, dict):
            failure = map_gateway_error(resp.status_code, data, resp.headers)
            ctx.failure = failure
            GATEWAY_REQUESTS.labels(ctx.app_id, f"http_{resp.status_code}").inc()
            raise UpstreamError(failure.status, failure.message)
        GATEWAY_REQUESTS.labels(ctx.app_id, "ok").inc()
        gw = data.get("gateway") or {}
        if gw.get("request_id"):
            ctx.gateway_headers["x-gateway-request-id"] = str(gw["request_id"])
        return data

    async def aclose(self) -> None:
        await self._client.aclose()
